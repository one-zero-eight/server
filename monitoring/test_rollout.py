import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

import sync

HERE = Path(__file__).parent
SHA = "a" * 40


def test_workflow_rollout_contract():
    jobs = yaml.safe_load((HERE.parent / ".github/workflows/deploy.yaml").read_text())[
        "jobs"
    ]
    assert all(j["runs-on"] == "ubuntu-latest" for j in jobs.values())
    for name, previous in (("staging", "validate"), ("production", "staging")):
        assert jobs[name]["environment"] == name
        assert jobs[name]["needs"] == previous
        assert "vars.MONITORING_ROLLOUT" in jobs[name]["if"]
    assert jobs["staging"]["steps"] == jobs["production"]["steps"]
    assert jobs["authorize-internal"]["name"] == "Authorize internal sync"
    assert jobs["authorize-internal"]["needs"] == "production"


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "skipped",
        "failed",
        "stale",
        "pending",
        "fork",
        "pr",
        "wrong_job",
        "branch",
    ],
)
def test_internal_gate(monkeypatch, case):
    run = dict(
        id=45,
        run_attempt=3,
        event="push",
        head_branch="main",
        head_sha=SHA,
        head_repository={"full_name": "one-zero-eight/server"},
        status="completed",
        conclusion="success",
    )
    job = dict(name="Authorize internal sync", conclusion="success")
    if case == "skipped":
        job["conclusion"] = "skipped"
    if case == "failed":
        run["conclusion"] = "failure"
    if case == "stale":
        run["head_sha"] = "b" * 40
    if case == "pending":
        run["status"] = "queued"
    if case == "fork":
        run["head_repository"]["full_name"] = "other/server"
    if case == "pr":
        run["event"] = "pull_request"
    if case == "wrong_job":
        job["name"] = "validate"
    if case == "branch":
        run["head_branch"] = "feature"

    def api(path):
        if path.startswith("workflows/deploy.yaml/runs?"):
            assert f"head_sha={SHA}" in path
            return {"workflow_runs": [run]}
        assert path == "runs/45/attempts/3/jobs"
        return {"jobs": [job]}

    monkeypatch.setattr(sync, "github", api)
    assert sync.approved(SHA) == (case == "ok")


def test_no_poll_on_api_hosts():
    with pytest.raises(RuntimeError, match="Polling"):
        sync.sync("inh-staging", None)


@pytest.mark.parametrize(
    "case",
    ["success", "fake_success", "timeout", "no_key", "http", "branch", "bad_sha"],
)
def test_request(tmp_path, case):
    fake = tmp_path / "curl"
    fake.write_text("""#!/bin/bash
printf '%s\\n' "$@" > arguments
echo '::warning::remote content'
echo 'Deployment completed successfully'
if [[ $CASE = fake_success ]]; then echo 'Deployment failed with exit code 1'; fi
if [[ $CASE = timeout ]]; then exit 28; fi
""")
    fake.chmod(0o700)
    env = dict(
        PATH=str(tmp_path) + ":" + os.environ["PATH"],
        CASE=case,
        GITHUB_REPOSITORY="one-zero-eight/server",
        GITHUB_REF="refs/heads/main",
        GITHUB_SHA=SHA,
        WEBHOOK_SECRET="x" * 48,
        DEPLOYER_URL="https://deployer.invalid/api/",
        DEPLOYER_PROXY="https://proxy.invalid",
    )
    if case == "no_key":
        env["WEBHOOK_SECRET"] = ""
    if case == "http":
        env["DEPLOYER_URL"] = "http://deployer.invalid"
    if case == "branch":
        env["GITHUB_REF"] = "refs/heads/feature"
    if case == "bad_sha":
        env["GITHUB_SHA"] = "main"
    result = subprocess.run(
        ["bash", HERE / "request.sh"],
        text=True,
        capture_output=True,
        env=env,
        cwd=tmp_path,
    )
    assert (result.returncode == 0) == (case == "success")
    assert "::warning::" not in result.stdout + result.stderr
    assert "x" * 48 not in result.stdout + result.stderr
    path = tmp_path / "arguments"
    if case in ("success", "timeout", "fake_success"):
        args = path.read_text().splitlines()
        assert json.loads(args[args.index("--data") + 1]) == {"commit": SHA}
        assert (
            args[-1]
            == "https://deployer.invalid/api/deploy-config?repository=one-zero-eight/server"
        )
        assert args[args.index("--proxy") + 1] == env["DEPLOYER_PROXY"]
        assert "Authorization: Bearer " + env["WEBHOOK_SECRET"] in args
    else:
        assert not path.exists()
