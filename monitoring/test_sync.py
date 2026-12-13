"""Use a real local git origin, but never talk to a live Docker daemon."""

import fcntl
import json
import subprocess

import pytest

import sync


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def commit(repo, path, text="changed"):
    dest = repo / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text)
    git(repo, "add", path)
    git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "update",
    )
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    root = tmp_path / "server"
    origin.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    git(origin, "init", "-q", "-b", "main")
    commit(origin, "observable/docker-compose.yaml", "observable")
    commit(origin, "supervisor/docker-compose.yaml", "supervisor")
    commit(origin, ".gitignore", ".env\n")
    git(tmp_path, "clone", "-q", str(origin), str(root))
    monkeypatch.setattr(sync, "ROOT", root)
    monkeypatch.setattr(sync, "ORIGIN", str(origin))
    calls = []
    real_run = sync.run

    def run(*cmd, **opts):
        if cmd[0] == "git":
            return real_run(*cmd, **opts)
        calls.append(cmd)
        if cmd[:2] == ("docker", "compose") and "config" in cmd:
            if opts["stdin"] == "bad":
                raise RuntimeError("Invalid compose")
            if "supervisor" in cmd:
                return json.dumps(
                    {
                        "services": {
                            "loki": {
                                "volumes": [
                                    {
                                        "type": "volume",
                                        "target": "/tmp/loki",
                                        "source": "loki_data",
                                    }
                                ]
                            }
                        },
                        "volumes": {"loki_data": {"name": "supervisor_loki_data"}},
                    }
                )
            return json.dumps(
                {
                    "services": {
                        "promtail": {
                            "environment": {
                                "PROMTAIL_SERVER": sync.socket.gethostname()
                            }
                        }
                    }
                }
            )
        if "inspect" in cmd:
            return "172.19.0.5"
        return "ok"

    monkeypatch.setattr(sync, "run", run)
    monkeypatch.setattr(sync.socket, "gethostname", lambda: "inh-staging")
    return root, origin, calls


def mutations(calls):
    return [cmd for cmd in calls if set(cmd) & {"up", "kill", "restart", "POST"}]


def test_exact_advance_and_idempotent_retry(checkout):
    root, origin, calls = checkout
    env = root / "observable/.env"
    env.write_text("PROMTAIL_SERVER=inh-staging")
    commit(origin, "supervisor/loki/loki-config.yaml")
    target = commit(origin, "observable/promtail/promtail-config.yaml")
    sync.sync("inh-staging", target)
    assert git(root, "rev-parse", "HEAD") == target
    assert env.read_text() == "PROMTAIL_SERVER=inh-staging"
    assert [cmd[-4:] for cmd in mutations(calls)] == [("kill", "-s", "HUP", "promtail")]
    assert all("supervisor" not in cmd for cmd in calls)
    calls.clear()
    sync.sync("inh-staging", target)
    assert not mutations(calls)


def test_poll_only_applies_approved_main(checkout, monkeypatch):
    root, origin, calls = checkout
    monkeypatch.setattr(sync.socket, "gethostname", lambda: "inh-internal")
    target = commit(origin, "supervisor/prometheus/alert_rules.yaml")
    monkeypatch.setattr(sync, "approved", lambda sha: False)
    sync.sync("inh-internal", None)
    assert git(root, "rev-parse", "HEAD") != target
    assert not mutations(calls)
    monkeypatch.setattr(sync, "approved", lambda sha: sha == target)
    sync.sync("inh-internal", None)
    assert git(root, "rev-parse", "HEAD") == target
    assert len(mutations(calls)) == 1
    monkeypatch.setattr(sync, "approved", lambda sha: pytest.fail("already applied"))
    sync.sync("inh-internal", None)
    assert len(mutations(calls)) == 1


def test_internal_checks_persistence_and_reloads_binds(checkout, monkeypatch):
    _, origin, calls = checkout
    monkeypatch.setattr(sync.socket, "gethostname", lambda: "inh-internal")
    commit(origin, "supervisor/loki/loki-config.yaml")
    commit(origin, "supervisor/prometheus/alert_rules.yaml")
    commit(origin, "supervisor/alertmanager/telegram.tmpl")
    target = commit(origin, "observable/docker-compose.yaml")
    sync.sync("inh-internal", target)
    assert ("docker", "volume", "inspect", "supervisor_loki_data") in calls
    assert any("restart" in cmd and cmd[-1] == "loki" for cmd in calls)
    assert {cmd[-1] for cmd in calls if "POST" in cmd} == {
        "http://127.0.0.1:9090/-/reload",
        "http://127.0.0.1:9093/-/reload",
    }
    assert any("observable" in cmd and "up" in cmd and "--wait" in cmd for cmd in calls)


@pytest.mark.parametrize(
    "reason",
    [
        "dirty",
        "stale",
        "branch",
        "diverged",
        "remote",
        "invalid",
        "label",
        "unknown",
        "sha",
    ],
)
def test_rejects_without_updating_checkout(checkout, monkeypatch, reason):
    root, origin, calls = checkout
    target = commit(
        origin,
        "observable/docker-compose.yaml",
        "bad" if reason == "invalid" else "new",
    )
    host = "inh-staging"
    if reason == "dirty":
        (root / "unexpected").touch()
    elif reason == "stale":
        commit(origin, "newer")
    elif reason == "branch":
        git(root, "switch", "-c", "local")
    elif reason == "diverged":
        commit(root, "other")
    elif reason == "remote":
        monkeypatch.setattr(sync, "ORIGIN", "unrelated")
    elif reason == "label":
        host = "inh-production"
    elif reason == "unknown":
        host = "other"
    elif reason == "sha":
        target = "main"
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError):
        sync.sync(host, target)
    assert git(root, "rev-parse", "HEAD") == before
    assert not mutations(calls)


def test_incoming_tracked_file_cannot_overwrite_local_env(checkout):
    root, origin, calls = checkout
    env = root / "observable/.env"
    env.write_text("PROMTAIL_SERVER=inh-staging")
    before = git(root, "rev-parse", "HEAD")
    (origin / "observable/.env").write_text("replacement")
    git(origin, "add", "-f", "observable/.env")
    target = commit(origin, "notes")
    with pytest.raises(RuntimeError, match="git merge"):
        sync.sync("inh-staging", target)
    assert git(root, "rev-parse", "HEAD") == before
    assert env.read_text() == "PROMTAIL_SERVER=inh-staging"
    assert not mutations(calls)


def test_check_only_and_lock(checkout):
    root, origin, calls = checkout
    before = git(root, "rev-parse", "HEAD")
    target = commit(origin, "observable/docker-compose.yaml")
    sync.sync("inh-staging", target, check=True)
    assert git(root, "rev-parse", "HEAD") == before
    assert not (root / ".git/monitoring-applied").exists()
    assert not mutations(calls)
    with (root / ".git/monitoring.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="active"):
            sync.sync("inh-staging", target)


def test_retry_after_failure_past_fast_forward(checkout, monkeypatch):
    root, origin, calls = checkout
    before = git(root, "rev-parse", "HEAD")
    target = commit(origin, "observable/promtail/promtail-config.yaml")
    marker = root / ".git/monitoring-applied"
    with monkeypatch.context() as m:

        def fail(project):
            raise RuntimeError("not ready")

        m.setattr(sync, "ready", fail)
        with pytest.raises(RuntimeError, match="not ready"):
            sync.sync("inh-staging", target)
    assert git(root, "rev-parse", "HEAD") == target
    assert marker.read_text() == before
    calls.clear()
    sync.sync("inh-staging", target)
    assert marker.read_text() == target
    assert any("kill" in cmd for cmd in calls)
