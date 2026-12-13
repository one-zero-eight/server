#!/usr/bin/python3
"""Installed outside the checkout; Python 3.8+, no third-party dependencies."""

import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path("/srv/innohassle/server")
ORIGIN = "https://github.com/one-zero-eight/server.git"
PROJECTS = {
    "inh-staging": ("observable",),
    "inh-production": ("observable",),
    "inh-internal": ("supervisor", "observable"),
}


def run(*args, stdin=None, timeout=90):
    # Don't forward command output (including rendered Compose secrets) to Actions.
    result = subprocess.run(
        args,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        raise RuntimeError(f"{' '.join(args[:3])} failed (exit {result.returncode})")
    return result.stdout.strip()


def clean_main():
    if run("git", "branch", "--show-current") != "main":
        raise RuntimeError("Not on main")
    if run("git", "status", "--porcelain", "--untracked-files=normal"):
        raise RuntimeError("Local changes; reconcile the checkout first")
    if run("git", "remote", "get-url", "origin") != ORIGIN:
        raise RuntimeError("Unexpected origin")


def compose(project, *args, manifest=None):
    folder = ROOT / project
    source = "-" if manifest is not None else folder / "docker-compose.yaml"
    return run(
        "docker",
        "compose",
        "--project-directory",
        str(folder),
        "-p",
        project,
        "-f",
        str(source),
        *args,
        stdin=manifest,
        timeout=300,
    )


def validate(project, host, commit):
    # Render the *incoming* manifest with this host's .env before moving HEAD.
    manifest = run("git", "show", f"{commit}:{project}/docker-compose.yaml")
    data = json.loads(compose(project, "config", "--format", "json", manifest=manifest))
    if project == "observable":
        labels = data["services"]["promtail"]["environment"]
        if labels.get("PROMTAIL_SERVER") != host:
            raise RuntimeError("PROMTAIL_SERVER must match this host")
    else:
        mounts = data["services"]["loki"]["volumes"]
        if not any(
            m.get("type") == "volume"
            and m.get("target") == "/tmp/loki"
            and data["volumes"][m["source"]].get("name") == "supervisor_loki_data"
            and not m.get("read_only")
            for m in mounts
        ):
            raise RuntimeError("Loki data volume missing or changed")
        run("docker", "volume", "inspect", "supervisor_loki_data")


def probe(url, *, reload=False):
    # Local health checks only. Retry readiness, not state-changing requests.
    for _ in range(30):
        try:
            return run(
                "curl",
                "--noproxy",
                "*",
                "-fsS",
                "--max-time",
                "3",
                "-X",
                "POST" if reload else "GET",
                url,
                timeout=5,
            )
        except RuntimeError:
            if reload:
                raise
            time.sleep(2)
    raise RuntimeError(f"Readiness check failed: {url}")


def ready(project):
    if project == "observable":
        cid = compose(project, "ps", "-q", "promtail")
        ip = run(
            "docker",
            "inspect",
            "-f",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            cid,
        )
        probe(f"http://{ip}:9080/ready")
    else:
        for path in ("3100/ready", "9090/-/ready", "9093/-/ready", "3000/api/health"):
            probe("http://127.0.0.1:" + path)


def apply(project, changed):
    if f"{project}/docker-compose.yaml" in changed:
        compose(
            project,
            "up",
            "-d",
            "--no-build",
            "--pull",
            "missing",
            "--wait",
            "--wait-timeout",
            "180",
        )
    # Compose does not notice changes to bind-mounted files.
    if project == "observable":
        if any(f.startswith("observable/promtail/") for f in changed):
            compose(project, "kill", "-s", "HUP", "promtail")
    else:
        if any(f.startswith("supervisor/loki/") for f in changed):
            compose(project, "restart", "-t", "90", "loki")
        for service, port in (("prometheus", 9090), ("alertmanager", 9093)):
            if any(f.startswith(f"supervisor/{service}/") for f in changed):
                probe(f"http://127.0.0.1:{port}/-/ready")
                probe(f"http://127.0.0.1:{port}/-/reload", reload=True)
    ready(project)


def github(path):
    # This public repository needs no GitHub credentials on the internal host.
    url = "https://api.github.com/repos/one-zero-eight/server/actions/" + path
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.load(response)


def approved(commit):
    runs = github(
        f"workflows/deploy.yaml/runs?branch=main&head_sha={commit}&per_page=10"
    )["workflow_runs"]
    # A PR or a run of the old SSH workflow never grants permission to sync.
    run = next((r for r in runs if r["event"] in ("push", "workflow_dispatch")), None)
    if not run or not (
        run["head_branch"] == "main"
        and run["head_sha"] == commit
        and run["head_repository"]["full_name"] == "one-zero-eight/server"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    ):
        return False
    # A validation-only workflow can succeed with its deployment jobs skipped.
    jobs = github(f"runs/{run['id']}/attempts/{run['run_attempt']}/jobs")["jobs"]
    return any(
        j["name"] == "Authorize internal sync" and j["conclusion"] == "success"
        for j in jobs
    )


def sync(host, commit, check=False):
    if commit is None and host != "inh-internal":
        raise RuntimeError("Polling is only allowed on inh-internal")
    if host not in PROJECTS or (
        commit is not None and not re.fullmatch("[0-9a-f]{40}", commit)
    ):
        raise RuntimeError("Invalid host or commit")
    os.chdir(ROOT)
    state = ROOT / ".git" / "monitoring-applied"
    with (ROOT / ".git" / "monitoring.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another monitoring deployment is active") from None
        clean_main()
        head = run("git", "rev-parse", "HEAD")
        run("git", "fetch", "--quiet", "--no-tags", "origin", "refs/heads/main")
        latest = run("git", "rev-parse", "FETCH_HEAD")
        if commit is None:
            if (
                not check
                and head == latest
                and state.exists()
                and state.read_text().strip() == latest
            ):
                return
            if not approved(latest):
                print(f"Waiting for deployment approval of {latest}")
                return
            commit = latest
        if latest != commit:
            raise RuntimeError("Requested commit is not the current origin/main")
        run("git", "merge-base", "--is-ancestor", head, commit)
        # Assume the existing checkout has been applied on initial installation.
        # Persist the baseline before moving HEAD; retry missed reloads on failure.
        base = state.read_text().strip() if state.exists() else head
        if not re.fullmatch("[0-9a-f]{40}", base):
            raise RuntimeError("Invalid deployment state")
        run("git", "merge-base", "--is-ancestor", base, head)
        changed = set()
        for start, end in ((base, head), (head, commit)):
            if start != end:
                changed.update(
                    run(
                        "git", "diff", "--no-renames", "--name-only", start, end
                    ).splitlines()
                )
        for project in PROJECTS[host]:
            validate(project, host, commit)
        print(f"Validated {host}: {head} -> {commit}", flush=True)
        if check:
            for project in PROJECTS[host]:
                ready(project)
            print("Check only; checkout and services unchanged")
            return
        clean_main()
        if not state.exists():
            state.write_text(base)
        if head != commit:
            # Ignored files (e.g. .env) are not reported by git status. Git's
            # default fast-forward would overwrite them if upstream added one.
            run("git", "merge", "--ff-only", "--no-overwrite-ignore", commit)
        clean_main()
        if run("git", "rev-parse", "HEAD") != commit:
            raise RuntimeError("Unexpected revision after fast-forward")
        for project in PROJECTS[host]:
            print(f"Checking {project}", flush=True)
            apply(project, changed)
        tmp = state.with_suffix(".tmp")
        tmp.write_text(commit)
        tmp.replace(state)
        print(f"Monitoring ready at {commit}")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--commit")
    mode.add_argument(
        "--poll", action="store_true", help="Internal timer: require workflow approval"
    )
    parser.add_argument("--check", action="store_true", help="Preflight only")
    args = parser.parse_args()
    try:
        sync(socket.gethostname(), args.commit, args.check)
    except (
        RuntimeError,
        ValueError,
        OSError,
        KeyError,
        subprocess.TimeoutExpired,
    ) as exc:
        sys.exit(f"Monitoring deploy failed: {exc}")


if __name__ == "__main__":
    main()
