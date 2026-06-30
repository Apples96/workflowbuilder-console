"""
Unit tests for application configuration.

Tests the Settings contract: default values, env var overrides, and validation.
"""

import pytest

pytestmark = pytest.mark.unit


class TestSettings:
    """Tests for the Settings configuration class."""

    def _make_settings(self, monkeypatch, **env_vars):
        """Create a fresh Settings instance with the given env vars."""
        # Clear any existing keys that might leak from the real env
        for key in [
            "ANTHROPIC_API_KEY",
            "LIGHTON_API_KEY",
            "DEBUG",
            "HOST",
            "PORT",
            "VERCEL",
            "MAX_CELL_EXECUTION_TIME",
        ]:
            monkeypatch.delenv(key, raising=False)
        # Set requested vars
        for k, v in env_vars.items():
            monkeypatch.setenv(k, v)
        # Import fresh (Settings reads os.getenv in __init__)
        from api.config import Settings

        return Settings()

    def test_defaults(self, monkeypatch):
        """Settings have sensible defaults when no env vars are set."""
        s = self._make_settings(monkeypatch)
        assert s.host == "0.0.0.0"
        assert s.port == 8000
        assert s.debug is False
        assert s.max_cell_execution_time == 600
        assert s.anthropic_api_key == ""

    def test_env_overrides(self, monkeypatch):
        """Settings pick up values from environment variables."""
        s = self._make_settings(
            monkeypatch,
            HOST="127.0.0.1",
            PORT="9000",
            MAX_CELL_EXECUTION_TIME="60",
        )
        assert s.host == "127.0.0.1"
        assert s.port == 9000
        assert s.max_cell_execution_time == 60

    def test_validate_missing_key_raises(self, monkeypatch):
        """validate() raises ValueError when ANTHROPIC_API_KEY is empty."""
        s = self._make_settings(monkeypatch)
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
            s.validate()

    def test_validate_with_key_passes(self, monkeypatch):
        """validate() passes when ANTHROPIC_API_KEY is set."""
        s = self._make_settings(monkeypatch, ANTHROPIC_API_KEY="sk-test")
        s.validate()  # should not raise

    def test_debug_and_vercel_booleans(self, monkeypatch):
        """Boolean flags parse correctly from string env vars."""
        s = self._make_settings(monkeypatch, DEBUG="true", VERCEL="1")
        assert s.debug is True
        assert s.is_vercel is True

    def test_validate_startup_env_missing_anthropic_exits_cleanly(
        self, monkeypatch, capsys
    ):
        """Missing ANTHROPIC_API_KEY at boot must exit(1) with a single line on stderr — no traceback.

        Why: regression guard against the opaque KeyError/traceback in `docker logs`
        reported in issue #29 (Part A). A new operator should be able to fix the
        problem from the message alone.
        """
        from api.config import Settings, validate_startup_env

        # Stripped env: no ANTHROPIC_API_KEY, no LIGHTON_API_KEY.
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
        s = Settings()

        with pytest.raises(SystemExit) as excinfo:
            validate_startup_env(s)

        assert excinfo.value.code == 1
        captured = capsys.readouterr()
        assert "ANTHROPIC_API_KEY" in captured.err
        assert "FATAL" in captured.err
        # No traceback frame markers leaked through.
        assert "Traceback" not in captured.err
        assert 'File "' not in captured.err

    def test_validate_startup_env_missing_lighton_warns_but_does_not_exit(
        self, monkeypatch, caplog
    ):
        """Missing LIGHTON_API_KEY must warn, not exit.

        Why: making it hard-required would break the per-user-key flow where
        the frontend supplies the key via X-Paradigm-Api-Key on each request.
        """
        import logging
        from api.config import Settings, validate_startup_env

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
        s = Settings()

        with caplog.at_level(logging.WARNING, logger="api.config"):
            validate_startup_env(s)  # must not raise SystemExit

        assert any(
            "LIGHTON_API_KEY" in rec.message and rec.levelno == logging.WARNING
            for rec in caplog.records
        ), f"expected one WARNING about LIGHTON_API_KEY, got {caplog.records!r}"

    def test_validate_startup_env_both_keys_present_is_silent(
        self, monkeypatch, capsys, caplog
    ):
        """Happy path must not write to stderr or log warnings.

        Why: every container boot pays the cost of these lines in `docker logs`,
        so noise here is real operational tax.
        """
        import logging
        from api.config import Settings, validate_startup_env

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        monkeypatch.setenv("LIGHTON_API_KEY", "lo-test")
        s = Settings()

        with caplog.at_level(logging.WARNING, logger="api.config"):
            validate_startup_env(s)

        captured = capsys.readouterr()
        assert captured.err == ""
        assert not [
            rec
            for rec in caplog.records
            if rec.levelno >= logging.WARNING and rec.name == "api.config"
        ], f"expected no warnings, got {caplog.records!r}"
