import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ["SETTINGS_PATH"] = str(Path(__file__).with_name("settings.example.yaml"))

import deploy  # noqa: E402
from config_schema import ConfigRepository, Settings  # noqa: E402

REPO = "owner/server"
KEY = "a" * 64
OTHER = "b" * 64
SHA = "c" * 40
URL = f"/deploy-config?repository={REPO}"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    script = tmp_path / "deploy config.sh"
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > arguments\n')
    script.chmod(0o700)
    monkeypatch.setattr(
        deploy.settings,
        "config_repositories",
        {
            REPO: ConfigRepository(script=script, webhook_secret=KEY),
            "owner/other": ConfigRepository(script=script, webhook_secret=OTHER),
        },
    )
    with TestClient(deploy.app) as c:
        yield c


def test_runs_only_configured_script_with_exact_revision(client, tmp_path):
    result = client.post(URL, headers=AUTH, json={"commit": SHA})
    assert result.status_code == 200
    assert result.text.splitlines()[-1] == "Deployment completed successfully"
    assert (tmp_path / "arguments").read_text().splitlines() == ["--commit", SHA]
    assert not deploy._deploy_lock(REPO).locked()


def test_config_is_opt_in_and_keys_are_scoped(client, tmp_path):
    for auth in [
        None,
        "Basic " + KEY,
        "Bearer " + deploy.settings.webhook_secret,
        "Bearer " + OTHER,
    ]:
        headers = {"Authorization": auth} if auth else {}
        assert (
            client.post(URL, headers=headers, json={"commit": SHA}).status_code == 401
        )
    for name in ["owner/other", "one-zero-eight/monorepo", "unknown"]:
        r = client.post(
            "/deploy-config",
            params={"repository": name},
            headers=AUTH,
            json={"commit": SHA},
        )
        assert r.status_code == 401
    r = client.post(
        "/deploy?repository=owner/server",
        headers=AUTH,
        json={"image_id": "sha256:abc", "ref": "main"},
    )
    assert r.status_code == 401
    assert not (tmp_path / "arguments").exists()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"commit": "main"},
        {"commit": SHA[:7]},
        {"commit": SHA + "\n"},
        {"commit": "g" * 40},
        {"commit": SHA, "services": ["api"]},
        {"commit": SHA, "script": "/tmp/custom"},
        {"commit": SHA, "ref": "main"},
    ],
)
def test_invalid_config_request_never_executes(client, tmp_path, body):
    assert client.post(URL, headers=AUTH, json=body).status_code == 422
    assert not (tmp_path / "arguments").exists()


def test_script_failure_and_missing_executable(client, tmp_path):
    script = tmp_path / "deploy config.sh"
    script.write_text('#!/bin/sh\necho "Deployment completed successfully"\nexit 23\n')
    r = client.post(URL, headers=AUTH, json={"commit": SHA})
    assert r.text.splitlines()[-1] == "Deployment failed with exit code 23"
    assert not deploy._deploy_lock(REPO).locked()
    script.chmod(0o600)
    assert client.post(URL, headers=AUTH, json={"commit": SHA}).status_code == 503


def test_image_api_keeps_script_and_arguments_separate(client, tmp_path, monkeypatch):
    monkeypatch.setitem(
        deploy.settings.repositories,
        REPO,
        deploy.RepositoryConfig(deploy_script=tmp_path / "deploy config.sh"),
    )
    auth = {"Authorization": f"Bearer {deploy.settings.webhook_secret}"}
    url = f"/deploy?repository={REPO}"
    payload = {"image_id": "sha256:abc", "ref": "main", "services": ["api-1"]}
    output = tmp_path / "arguments"
    for invalid in [{"image_id": "not-an-image"}, {"services": ["--invalid-option"]}]:
        response = client.post(url, headers=auth, json=payload | invalid)
        assert response.status_code == 400
        assert not output.exists()
    result = client.post(url, headers=auth, json=payload)
    assert result.text.splitlines()[-1] == "Deployment completed successfully"
    assert output.read_text().splitlines() == [
        "--image-id",
        "sha256:abc",
        "--service",
        "api-1",
    ]


def test_config_validation():
    assert Settings(webhook_secret=KEY, repositories={}).config_repositories == {}
    with pytest.raises(ValidationError):
        ConfigRepository(script="./relative", webhook_secret=KEY)
    with pytest.raises(ValidationError):
        ConfigRepository(script="/bin/true", webhook_secret="short")
    entry = ConfigRepository(script="/bin/true", webhook_secret=KEY)
    for secret, repos in [(KEY, {REPO: entry}), (OTHER, {REPO: entry, "other": entry})]:
        with pytest.raises(ValidationError, match="dedicated secrets") as error:
            Settings(webhook_secret=secret, repositories={}, config_repositories=repos)
        assert secret not in str(error.value)
