"""Negative-path tests for security refusals shipped in the deployed app.

The existing exporter tests verify the tarball contains the right files;
this module verifies that the *behavior* baked into those files refuses
boot in unsafe configurations:

  - BL3: ``main/settings.py`` raises at import when SECRET_KEY is empty
    or starts with a placeholder prefix (``change-me`` /
    ``django-insecure-``) and DEBUG is False.

The session-scoped extraction fixture renders the template tree once and
reuses it across cases, keeping the suite snappy (~2-3 s instead of
~30 s for one extraction per case).

Subprocess isolation is required for BL3 because importing
``main.settings`` mutates ``sys.modules`` and leaks the JsonEnv read
into the rest of the run; spawning a fresh interpreter per case is
the cleanest way to keep cases independent.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path
from typing import Any, Dict

import pytest

from api.exporter import build_deployed_app_tarball
from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan


# ---------------------------------------------------------------------------
# Shared extraction fixture
# ---------------------------------------------------------------------------


def _extract(buf: io.BytesIO, dest: Path) -> Path:
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        tar.extractall(dest)
    return next(p for p in dest.iterdir() if p.is_dir())


def _make_session_record() -> Dict[str, Any]:
    """Synthesise a minimal saved-workflow record at session scope.

    Mirrors ``conftest.saved_workflow_record`` but is built inline so a
    session-scoped fixture below can consume it (pytest forbids
    session-scoped fixtures from depending on function-scoped ones).
    """
    code = textwrap.dedent(
        '''
        import asyncio
        from typing import Dict, Any

        async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
            """Smoke-test cell."""
            return {"hello": "world"}
        '''
    ).strip()
    cell = WorkflowCell(
        workflow_id="wf-export-test",
        step_number=1,
        name="Test cell",
        description="Smoke test",
        layer=1,
        sublayer_index=1,
        depends_on=[],
        inputs_required=[],
        outputs_produced=["hello"],
        paradigm_tools_used=[],
        generated_code=code,
        status=CellStatus.COMPLETED,
    )
    plan = WorkflowPlan(workflow_id="wf-export-test", cells=[cell])
    return {
        "id": "00000000-0000-0000-0000-000000000abc",
        "user_id": None,
        "name": "Hello World Workflow",
        "description": "A trivial workflow used by exporter tests.",
        "plan": plan.to_dict(),
        "cells": [c.to_dict() for c in plan.cells],
        "attached_files": [
            {"id": 101, "filename": "input_a.pdf", "name": "Input A"},
        ],
        "last_run_at": "2026-05-02T00:00:00+00:00",
        "created_at": "2026-05-01T00:00:00+00:00",
        "updated_at": "2026-05-02T00:00:00+00:00",
    }


@pytest.fixture(scope="session")
def extracted_app_dir(tmp_path_factory) -> Path:
    """Render + extract the deployed-app tarball once for the whole session.

    Rendering exercises the full templater + vendor pipeline, which is
    slow enough that doing it per-test would dominate the suite's
    runtime. Tests that need a tailored ``.env.json`` overwrite the
    file before each subprocess invocation.
    """
    tmp = tmp_path_factory.mktemp("security_refusals")
    _, buf = build_deployed_app_tarball(_make_session_record())
    return _extract(buf, tmp)


# ---------------------------------------------------------------------------
# BL3 — SECRET_KEY refusal at settings import
# ---------------------------------------------------------------------------


def _import_settings(extracted: Path, env_json: dict) -> subprocess.CompletedProcess:
    """Write ``.env.json`` and try to import ``main.settings`` in a subprocess.

    Returns the completed process so callers can inspect ``returncode``,
    ``stdout``, and ``stderr``. ``DOCKER`` is unset so JsonEnv (not
    DockerEnv) reads the file we just wrote.
    """
    (extracted / ".env.json").write_text(json.dumps(env_json))
    proc_env = os.environ.copy()
    proc_env["PYTHONPATH"] = str(extracted)
    proc_env.setdefault("DJANGO_SETTINGS_MODULE", "main.settings")
    proc_env.pop("DOCKER", None)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import main.settings; print(main.settings.SECRET_KEY)",
        ],
        cwd=str(extracted),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_secret_key_empty_with_debug_off_raises(extracted_app_dir: Path) -> None:
    """Empty SECRET_KEY in prod must crash the boot — locks in BL3.

    SECRET_KEY signs sessions and CSRF tokens; a predictable value is a
    remote-takeover vector, so silently falling back in prod is not OK.
    """
    proc = _import_settings(extracted_app_dir, {"secret_key": "", "debug": False})
    assert proc.returncode != 0
    assert "SECRET_KEY must be set" in proc.stderr


def test_secret_key_change_me_prefix_raises(extracted_app_dir: Path) -> None:
    """A ``change-me`` placeholder must crash the boot — locks in BL3.

    Mirrors the example value shipped in ``.env.json.example``. If a
    future edit drops the prefix check, this test fails before users do.
    """
    proc = _import_settings(
        extracted_app_dir, {"secret_key": "change-me-foo", "debug": False}
    )
    assert proc.returncode != 0
    assert "SECRET_KEY must be set" in proc.stderr


def test_secret_key_django_insecure_prefix_raises(extracted_app_dir: Path) -> None:
    """The ``django-insecure-`` prefix must crash in prod — locks in BL3.

    Django's ``startproject`` emits a key with this exact prefix; we
    refuse to ship it to production so accidental copy-paste of the
    scaffolded value cannot leak into a deployed app.
    """
    proc = _import_settings(
        extracted_app_dir, {"secret_key": "django-insecure-bar", "debug": False}
    )
    assert proc.returncode != 0
    assert "SECRET_KEY must be set" in proc.stderr


def test_secret_key_real_value_with_debug_off_succeeds(extracted_app_dir: Path) -> None:
    """A real-looking SECRET_KEY must boot cleanly in prod — positive control.

    Without this assertion, a regression that *always* raises would be
    indistinguishable from one that correctly rejects placeholders.
    """
    proc = _import_settings(
        extracted_app_dir,
        {"secret_key": "actually-random-secret-xyz", "debug": False},
    )
    assert proc.returncode == 0, (
        f"settings import failed unexpectedly:\nstderr={proc.stderr}"
    )
    assert proc.stdout.strip() == "actually-random-secret-xyz"


def test_secret_key_empty_with_debug_on_falls_back(extracted_app_dir: Path) -> None:
    """In DEBUG, an empty SECRET_KEY must fall back to a dev-only constant.

    Local dev should never require the engineer to generate a key just
    to run ``manage.py check``. Locks in the DEBUG-gated fallback so it
    cannot be tightened accidentally.
    """
    proc = _import_settings(extracted_app_dir, {"secret_key": "", "debug": True})
    assert proc.returncode == 0, (
        f"settings import failed unexpectedly:\nstderr={proc.stderr}"
    )
    assert proc.stdout.strip() == "django-insecure-dev-only"


# ---------------------------------------------------------------------------
# Container env compartmentalisation — db must NOT inherit app secrets
# ---------------------------------------------------------------------------


def test_db_service_does_not_inherit_app_env_file(extracted_app_dir: Path) -> None:
    """The db service must not inherit docker-api.env — locks in the
    fix for the secret-leak hygiene item.

    Today's docker-compose mounts the entire app env into Postgres,
    which means the db container has SECRET_KEY, PARADIGM_API_KEY,
    AWS keys, etc. visible in its environment. The new contract: db
    sees POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD only, all
    interpolated via compose's ${VAR} syntax.
    """
    import yaml
    compose = yaml.safe_load((extracted_app_dir / "docker-compose.yml").read_text())
    db = compose["services"]["db"]
    assert "env_file" not in db, (
        "db service still has env_file directive; secrets leak into Postgres container"
    )
    env = db.get("environment") or {}
    if isinstance(env, list):
        keys = {item.split("=", 1)[0] for item in env}
    else:
        keys = set(env.keys())
    assert keys == {"POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"}, (
        f"db.environment has unexpected keys: {keys}"
    )
