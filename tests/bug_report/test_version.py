"""Version — tries `git rev-parse --short HEAD` once at import-time; falls
back to env var APP_VERSION; falls back to 'unknown'. Cached as module
constant so we don't fork git on every request."""

import subprocess
import pytest

from api.workflow.bug_report import version as version_mod


@pytest.mark.unit
def test_resolves_from_git_when_available(monkeypatch):
    """In a normal checkout, git rev-parse returns a short SHA — must be
    used as the version string."""

    def fake_run(*args, **kwargs):
        class R:
            returncode = 0
            stdout = "abc1234\n"

        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert version_mod._resolve_app_version() == "abc1234"


@pytest.mark.unit
def test_falls_back_to_env_var(monkeypatch):
    """Containerized deploys without .git can set APP_VERSION at build
    time — that fallback must work."""

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("no git")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("APP_VERSION", "build-1.2.3")
    assert version_mod._resolve_app_version() == "build-1.2.3"


@pytest.mark.unit
def test_falls_back_to_unknown(monkeypatch):
    """Last-resort fallback: 'unknown'. Never crash on import."""

    def fake_run(*args, **kwargs):
        raise FileNotFoundError("no git")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.delenv("APP_VERSION", raising=False)
    assert version_mod._resolve_app_version() == "unknown"
