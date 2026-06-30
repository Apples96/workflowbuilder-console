"""Resolve the app version string used as a tracking tag in bug reports.

Strategy: ``git rev-parse --short HEAD`` → env var ``APP_VERSION`` →
literal ``"unknown"``. Resolved once at import to avoid forking git on
every request."""

import os
import subprocess
from pathlib import Path


def _resolve_app_version() -> str:
    repo_root = Path(__file__).resolve().parents[3]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            timeout=2,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    env_version = os.getenv("APP_VERSION", "").strip()
    if env_version:
        return env_version

    return "unknown"


APP_VERSION: str = _resolve_app_version()
