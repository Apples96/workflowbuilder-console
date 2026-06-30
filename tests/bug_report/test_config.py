"""Config — GitLab env vars surface and defaults stay sane."""

import importlib
import pytest


@pytest.fixture
def reload_settings(monkeypatch):
    """Reload api.config after env mutations so Settings() picks them up.

    Patches `dotenv.load_dotenv` to a no-op during reload — api.config calls
    `load_dotenv(override=True)` at module top-level, which re-reads the
    developer's local .env and clobbers monkeypatched env vars. Without this,
    the test passes on a clean CI runner but fails on any dev machine that
    has GITLAB_TOKEN configured.
    """

    def _reload():
        import dotenv

        monkeypatch.setattr(dotenv, "load_dotenv", lambda **kwargs: None)

        import api.config

        importlib.reload(api.config)
        return api.config.settings

    return _reload


@pytest.mark.unit
def test_gitlab_settings_defaults(monkeypatch, reload_settings):
    """Defaults must point at the canonical self-hosted GitLab project so
    fresh installs work without extra config — only the token must be set."""
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_PROJECT_PATH", raising=False)
    monkeypatch.delenv("GITLAB_BASE_URL", raising=False)

    s = reload_settings()
    assert s.gitlab_token == ""
    assert s.gitlab_project_path == "paradigm/usescases/workflowbuilder"
    assert s.gitlab_base_url == "https://gitlab.lighton.ai"


@pytest.mark.unit
def test_gitlab_settings_env_overrides(monkeypatch, reload_settings):
    """Operators must be able to override every value without code changes
    (different GitLab instance for staging, fork repo for testing, etc.)."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "fork/group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com/")

    s = reload_settings()
    assert s.gitlab_token == "glpat-test"
    assert s.gitlab_project_path == "fork/group/repo"
    assert s.gitlab_base_url == "https://gitlab.example.com"  # trailing slash stripped
