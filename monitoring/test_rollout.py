import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml


HERE = Path(__file__).parent
SHA = "a" * 40


def test_workflow_rollout_contract():
    jobs = yaml.safe_load((HERE.parent / ".github/workflows/deploy.yaml").read_text())[
        "jobs"
    ]
    assert all(j["runs-on"] == "ubuntu-latest" for j in jobs.values())
    assert set(jobs) == {"validate", "staging", "production", "internal"}
    for name, previous, environment in (
        ("staging", "validate", "staging"),
        ("production", "staging", "production"),
        ("internal", "production", "supervisor"),
    ):
        job = jobs[name]
        assert job["environment"] == environment
        assert job["needs"] == previous
        assert "vars.MONITORING_ROLLOUT" in job["if"]
        if name != "staging":
            assert f"needs.{previous}.result == 'success'" in job["if"]
            assert "vars.MONITORING_ROLLOUT == 'all'" in job["if"]
        assert job["steps"] == jobs["staging"]["steps"]
        step = job["steps"][-1]
        assert step["run"] == "bash monitoring/request.sh"
        assert step["env"]["DEPLOYER_URL"] == "${{ secrets.MONITORING_DEPLOYER_URL }}"
        assert (
            step["env"]["WEBHOOK_SECRET"] == "${{ secrets.MONITORING_WEBHOOK_SECRET }}"
        )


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
