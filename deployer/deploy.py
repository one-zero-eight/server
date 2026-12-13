import hmac
import logging
import os
import re
import signal
import shutil
import subprocess
import tarfile
import threading
import time
from collections.abc import Generator, Iterator
from pathlib import Path, PurePath
from queue import Empty, Queue

from anyio import CancelScope, to_thread
from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from config import settings
from config_schema import RepositoryConfig

app = FastAPI(
    servers=[
        {"url": settings.app_root_path, "description": "Current"},
    ],
    root_path=settings.app_root_path,
)
logger = logging.getLogger(__name__)
DEPLOY_LOCKS: dict[str, threading.Lock] = {}
DEPLOY_LOCKS_GUARD = threading.Lock()
IMAGE_ID_PATTERN = re.compile(r"^sha256:[0-9a-fA-F]+$")
SERVICE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
auth_scheme = HTTPBearer(auto_error=False)


class DeploymentResponse(StreamingResponse):
    def __init__(
        self, stream: Generator[str], *, archive: UploadFile | None = None
    ) -> None:
        super().__init__(
            stream,
            media_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self.stream = stream
        self.archive = archive

    def _close(self) -> None:
        try:
            self.stream.close()
        finally:
            # A disconnect while waiting for the lock never enters upload cleanup.
            if self.archive is not None:
                self.archive.file.close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette's threadpool iterator does not close the underlying generator.
            # Wait for streaming to stop before closing it, even under cancellation.
            with CancelScope(shield=True):
                await to_thread.run_sync(self._close)


def validate_webhook_secret(
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
) -> None:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401, detail="Missing or invalid Authorization header."
        )
    if not hmac.compare_digest(credentials.credentials, settings.webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook_secret.")


def _image_arguments(image_id: str, services: list[str]) -> list[str]:
    image = IMAGE_ID_PATTERN.fullmatch(image_id)
    if not image:
        raise HTTPException(
            status_code=400, detail="Invalid image_id format, expected sha256:<hex>."
        )
    arguments = ["--image-id", image.group()]
    for service in services:
        name = SERVICE_NAME_PATTERN.fullmatch(service)
        if not name:
            raise HTTPException(status_code=400, detail="Invalid service name")
        arguments.extend(["--service", name.group()])
    return arguments


def _deploy_lock(repository: str) -> threading.Lock:
    with DEPLOY_LOCKS_GUARD:
        return DEPLOY_LOCKS.setdefault(repository, threading.Lock())


def _acquire_deploy_lock(
    lock: threading.Lock, repository: str
) -> Generator[str, None, bool]:
    deadline = time.monotonic() + settings.deploy_timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield (
                f"\nDeployment timed out after {settings.deploy_timeout_seconds} seconds "
                f"waiting for another {repository} deployment to finish\n"
            )
            return False
        if lock.acquire(timeout=min(settings.heartbeat_interval_seconds, remaining)):
            return True
        yield f"Waiting for another {repository} deployment to finish...\n"


def _stream_process(process: subprocess.Popen[str]) -> Iterator[str]:
    process_stdout = process.stdout
    assert process_stdout is not None
    output: Queue[str | None] = Queue()

    def read_output() -> None:
        for line in process_stdout:
            output.put(line)
        output.put(None)

    threading.Thread(target=read_output, daemon=True).start()
    deadline = time.monotonic() + settings.deploy_timeout_seconds

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_process(process)
            yield f"\nDeployment timed out after {settings.deploy_timeout_seconds} seconds\n"
            return

        try:
            line = output.get(
                timeout=min(settings.heartbeat_interval_seconds, remaining)
            )
        except Empty:
            yield "Deployment is still running...\n"
            continue

        if line is None:
            return
        yield line


def _terminate_process(process: subprocess.Popen[str]) -> None:
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _sanitize_ref(ref: str) -> str:
    return (
        "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in ref).strip("._-")
        or "ref"
    )


def _is_member_path_safe(member_name: str) -> bool:
    member_path = PurePath(member_name)
    return not member_path.is_absolute() and ".." not in member_path.parts


def _get_repository_config(
    repository: str, environment: str | None = None
) -> RepositoryConfig:
    repository_entry = settings.repositories.get(repository)
    if repository_entry is None:
        raise HTTPException(
            status_code=404, detail=f"Repository config not found: {repository}"
        )

    if isinstance(repository_entry, RepositoryConfig):
        return repository_entry

    if environment is None:
        environments = ", ".join(sorted(repository_entry))
        raise HTTPException(
            status_code=400,
            detail=f"environment is required for {repository} (available: {environments})",
        )

    repository_config = repository_entry.get(environment)
    if repository_config is None:
        environments = ", ".join(sorted(repository_entry))
        raise HTTPException(
            status_code=404,
            detail=f"Environment config not found: {environment} for {repository} (available: {environments})",
        )

    return repository_config


def deploy_stream(
    repository: str,
    deploy_script: Path,
    image_id: str,
    ref: str,
    services: list[str],
) -> Generator[str]:
    # Validate before constructing the streaming response, not during iteration.
    return _script_stream(
        repository, deploy_script, _image_arguments(image_id, services), ref
    )


def _script_stream(
    repository: str, script: Path, arguments: list[str], ref: str
) -> Generator[str]:
    # The executable and working directory come exclusively from host settings.
    executable = script.absolute()
    lock = _deploy_lock(repository)
    if not (yield from _acquire_deploy_lock(lock, repository)):
        return
    try:
        process: subprocess.Popen[str] | None = None
        logger.info(
            "Deploy start: repository=%s ref=%s script=%s", repository, ref, executable
        )
        try:
            process = subprocess.Popen(
                [str(executable), *arguments],
                executable=str(executable),
                cwd=executable.parent,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            yield from _stream_process(process)

            return_code = process.wait()
            if return_code != 0:
                yield f"\nDeployment failed with exit code {return_code}\n"
            else:
                yield "\nDeployment completed successfully\n"
        finally:
            if process is not None and process.poll() is None:
                _terminate_process(process)
            logger.info("Deploy finish: repository=%s ref=%s", repository, ref)
    finally:
        lock.release()


def deploy_static_stream(
    repository: str,
    archive: UploadFile,
    target_symlink: Path,
    new_target_dir: Path,
    ref: str,
) -> Generator[str]:
    lock = _deploy_lock(repository)
    if not (yield from _acquire_deploy_lock(lock, repository)):
        archive.file.close()
        return
    try:
        logger.info(
            "Deploy static start: symlink=%s ref=%s target=%s",
            target_symlink,
            ref,
            new_target_dir,
        )
        try:
            yield f"Starting static deploy for ref={ref}\n"
            if new_target_dir.exists() or new_target_dir.is_symlink():
                yield f"Cleaning existing directory: {new_target_dir}\n"
                if new_target_dir.is_dir() and not new_target_dir.is_symlink():
                    shutil.rmtree(new_target_dir)
                else:
                    new_target_dir.unlink()

            yield f"Creating directory: {new_target_dir}\n"
            new_target_dir.mkdir(parents=True, exist_ok=True)

            yield "Extracting archive\n"
            _extract_archive_safely(archive, new_target_dir)

            if target_symlink.exists() and not target_symlink.is_symlink():
                yield f"ERROR: target path exists and is not a symlink: {target_symlink}\n"
                return

            tmp_symlink = target_symlink.parent / f".{target_symlink.name}.tmp-link"
            if tmp_symlink.exists() or tmp_symlink.is_symlink():
                tmp_symlink.unlink()

            link_target = os.path.relpath(new_target_dir, target_symlink.parent)
            yield f"Switching symlink: {target_symlink} -> {link_target}\n"
            os.symlink(link_target, str(tmp_symlink))
            os.replace(str(tmp_symlink), str(target_symlink))
            yield "Static deploy completed successfully\n"
        except tarfile.TarError as exc:
            shutil.rmtree(new_target_dir, ignore_errors=True)
            yield f"ERROR: invalid tar.xz archive: {exc}\n"
        except HTTPException as exc:
            shutil.rmtree(new_target_dir, ignore_errors=True)
            yield f"ERROR: {exc.detail}\n"
        except Exception as exc:
            shutil.rmtree(new_target_dir, ignore_errors=True)
            logger.exception("Static deploy failed")
            yield f"ERROR: unexpected failure: {exc}\n"
        finally:
            archive.file.close()
            logger.info(
                "Deploy static finish: symlink=%s ref=%s target=%s",
                target_symlink,
                ref,
                new_target_dir,
            )
    finally:
        lock.release()


def _extract_archive_safely(archive: UploadFile, destination: Path) -> None:
    with tarfile.open(fileobj=archive.file, mode="r:xz") as tar:
        for member in tar.getmembers():
            if not _is_member_path_safe(member.name):
                raise HTTPException(
                    status_code=400, detail=f"Unsafe archive entry: {member.name}"
                )
            if member.issym() or member.islnk():
                raise HTTPException(
                    status_code=400,
                    detail=f"Links are not allowed in archive: {member.name}",
                )
            if member.isdev():
                raise HTTPException(
                    status_code=400,
                    detail=f"Device files are not allowed in archive: {member.name}",
                )

        tar.extractall(path=destination)


@app.post("/deploy")
def deploy(
    repository: str = Query(...),
    environment: str | None = Query(default=None),
    image_id: str = Body(...),
    ref: str = Body(...),
    services: list[str] = Body(default=[]),
    _: None = Depends(validate_webhook_secret),
) -> StreamingResponse:
    logger.info(
        "Deploy request: repository=%s environment=%s ref=%s services=%s",
        repository,
        environment,
        ref,
        services,
    )

    repository_config = _get_repository_config(repository, environment)
    if repository_config.deploy_script is None:
        raise HTTPException(
            status_code=400,
            detail=f"deploy_script is not configured for {repository}",
        )

    deploy_script = Path(repository_config.deploy_script)
    if not deploy_script.is_file():
        raise HTTPException(
            status_code=404, detail=f"Deploy script not found: {deploy_script}"
        )

    return DeploymentResponse(
        deploy_stream(repository, deploy_script, image_id, ref, services)
    )


class ConfigDeployment(BaseModel, extra="forbid"):
    commit: str = Field(pattern=r"^[0-9a-f]{40}$", min_length=40, max_length=40)


@app.post("/deploy-config")
def deploy_config(
    body: ConfigDeployment,
    repository: str = Query(...),
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
) -> StreamingResponse:
    # Never authorize an infrastructure deployment with the application-wide key.
    entry = settings.config_repositories.get(repository)
    if (
        entry is None
        or credentials is None
        or credentials.scheme.lower() != "bearer"
        or not hmac.compare_digest(
            credentials.credentials.encode(),
            entry.webhook_secret.get_secret_value().encode(),
        )
    ):
        raise HTTPException(
            status_code=401, detail="Invalid config webhook credentials."
        )
    if not entry.script.is_file() or not os.access(entry.script, os.X_OK):
        raise HTTPException(
            status_code=503, detail="Config deploy script is unavailable."
        )
    return DeploymentResponse(
        _script_stream(repository, entry.script, ["--commit", body.commit], body.commit)
    )


@app.post("/deploy-static")
def deploy_static(
    repository: str = Query(...),
    environment: str | None = Query(default=None),
    ref: str = Form(...),
    archive: UploadFile = File(...),
    _: None = Depends(validate_webhook_secret),
) -> StreamingResponse:
    logger.info(
        "Deploy static request: repository=%s environment=%s ref=%s",
        repository,
        environment,
        ref,
    )

    repository_config = _get_repository_config(repository, environment)
    if repository_config.static_dir is None:
        raise HTTPException(
            status_code=400,
            detail=f"static_dir is not configured for {repository}",
        )

    target_symlink = Path(repository_config.static_dir)
    base_parent = target_symlink.parent
    base_parent.mkdir(parents=True, exist_ok=True)
    safe_ref = _sanitize_ref(ref)
    new_target_dir = base_parent / f"{target_symlink.name}-{safe_ref}"

    return DeploymentResponse(
        deploy_static_stream(
            repository=repository,
            archive=archive,
            target_symlink=target_symlink,
            new_target_dir=new_target_dir,
            ref=ref,
        ),
        archive=archive,
    )
