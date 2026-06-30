"""Fixtures for the Playwright browser test suite.

This module is the only place that boots a real ``uvicorn`` subprocess; the rest
of ``tests/`` stays in-process via FastAPI's ``TestClient``. Browser tests are
opt-in: if ``pytest-playwright`` is not installed, ``pytest.importorskip`` below
skips the whole module so backend-only contributors keep a clean ``pytest``
experience.

Why a subprocess: the saved-workflows panel renders against ``index.html`` from
the FastAPI ``GET /`` route, so we need a live HTTP server Chromium can
navigate to. We do not reuse the dev DB at ``api/data/workflows.db`` — every
backend instance is given its own ``WORKFLOWS_DB_PATH`` under tmp.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Tuple

import httpx
import pytest

# Skip the entire browser test suite if pytest-playwright (and therefore
# Playwright itself) is not installed. Keeps `pytest tests/` working in a clean
# Python-only environment.
pytest.importorskip(
    "playwright.sync_api",
    reason="install pytest-playwright + run `playwright install chromium` to enable browser tests",
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# How long to wait for uvicorn to become healthy before declaring failure.
# Cold-start on a slow machine still finishes well under 15s; 30s is the
# generous upper bound that keeps CI from timing out without masking a hang.
_HEALTH_TIMEOUT_S = 30.0


def _free_port() -> int:
    """Bind to port 0 and let the OS pick an unused port for us."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(url: str, timeout: float = _HEALTH_TIMEOUT_S) -> None:
    """Poll the health endpoint until it returns 200 or the timeout elapses."""
    deadline = time.time() + timeout
    last_err: Optional[Exception] = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code == 200:
                return
        except httpx.RequestError as e:
            last_err = e
        time.sleep(0.2)
    raise RuntimeError(f"Backend at {url} never became ready (last error: {last_err})")


@contextmanager
def _start_backend(
    env_overrides: Optional[dict] = None,
    app_target: str = "api.main:app",
) -> Iterator[Tuple[str, Path]]:
    """Boot ``uvicorn`` on a free port. Yields (base_url, db_path).

    ``env_overrides`` lets a fixture customize the subprocess env. Setting a
    value to ``None`` removes the variable entirely.

    ``app_target`` lets a fixture point uvicorn at a wrapper module — the
    no-auth-leak test uses ``tests.browser._no_auth_app:app`` to defeat the
    project ``.env`` override that would otherwise restore ``LIGHTON_API_KEY``.
    """
    port = _free_port()
    db_path = PROJECT_ROOT / "tests" / "browser" / f".test-db-{port}.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    env = dict(os.environ)
    env["WORKFLOWS_DB_PATH"] = str(db_path)
    # Default fallback so unauthenticated browser requests still pass — tests
    # that need a hard 401 surface use the ``_no_auth_app`` shim instead, since
    # the project ``.env`` would otherwise restore the key via override=True.
    env.setdefault("LIGHTON_API_KEY", "browser-test-fallback-key")
    env["PYTHONUNBUFFERED"] = "1"
    if env_overrides:
        for k, v in env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            app_target,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        try:
            _wait_for_health(f"http://127.0.0.1:{port}/health")
        except RuntimeError:
            # Surface uvicorn's stdout to make startup failures debuggable.
            try:
                output = (
                    proc.stdout.read(8192).decode("utf-8", errors="replace")
                    if proc.stdout
                    else ""
                )
            except Exception:
                output = ""
            proc.terminate()
            raise RuntimeError(
                f"uvicorn failed to start on port {port}. stdout:\n{output}"
            )
        yield f"http://127.0.0.1:{port}", db_path
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if db_path.exists():
            db_path.unlink()
        # Tidy up the WAL/SHM sidecars too so re-runs start clean.
        for sidecar in (
            db_path.with_suffix(".sqlite-wal"),
            db_path.with_suffix(".sqlite-shm"),
        ):
            if sidecar.exists():
                sidecar.unlink()


@pytest.fixture(scope="session")
def backend_with_auth() -> Iterator[Tuple[str, Path]]:
    """Default backend: LIGHTON_API_KEY set so unauthenticated browser requests
    fall through to the env fallback and reach the saved-workflows endpoints.
    Most tests use this — they care about UI behavior, not the auth gate."""
    with _start_backend() as result:
        yield result


@pytest.fixture
def backend_without_auth() -> Iterator[Tuple[str, Path]]:
    """Per-test backend booted via the ``_no_auth_app`` shim. The shim clears
    ``settings.lighton_api_key`` after ``api.config`` finishes its own .env
    load, so ``get_paradigm_api_key`` has no fallback and returns 401 on any
    request missing ``X-Paradigm-Api-Key``. Required for B2 regression coverage
    because the project's ``.env`` would otherwise restore the key via
    ``load_dotenv(override=True)``."""
    with _start_backend(
        env_overrides={"LIGHTON_API_KEY": None},
        app_target="tests.browser._no_auth_app:app",
    ) as result:
        yield result


@pytest.fixture
def seed_workflow():
    """Insert a row directly into the test DB. Returns a callable so a single
    test can seed multiple rows with different names / descriptions.

    Bypasses the API on purpose — we want the browser to load a row that
    already exists, not exercise the auto-save path here.
    """

    def _seed(
        db_path: Path,
        *,
        name: Optional[str] = None,
        description: str = "Seeded workflow",
    ) -> str:
        from api.storage import db as storage_db
        from api.storage import saved_workflows as store

        storage_db.init_db(db_path)
        summary = store.upsert(
            description=description,
            plan={
                "id": "p",
                "cells": [],
                "shared_context_schema": {},
                "status": "completed",
            },
            cells=[
                {
                    "id": "c1",
                    "step_number": 1,
                    "name": "Step 1",
                    "description": "Seeded step description",
                    "status": "completed",
                    "layer": 1,
                    "sublayer_index": 1,
                    "display_step": "1.1",
                    "depends_on": [],
                    "inputs_required": [],
                    "outputs_produced": [],
                    "paradigm_tools_used": [],
                }
            ],
            attached_files=[{"id": 1, "filename": "doc.pdf"}],
            db_path=db_path,
        )
        if name is not None and name != summary["name"]:
            store.rename(summary["id"], name, db_path=db_path)
        return summary["id"]

    return _seed


@pytest.fixture
def configured_page(page):
    """Wrap the default Playwright page fixture: pre-populate localStorage so
    ``getApiHeaders()`` sends the X-Paradigm-Api-Key header on every fetch.
    Tests that want the no-key code path use ``page`` directly."""

    def _go(base_url: str, api_key: str = "browser-test-client-key") -> None:
        # add_init_script runs before any page script; this guarantees the
        # localStorage is set before getApiHeaders() reads it on first fetch.
        page.add_init_script(
            f"window.localStorage.setItem('paradigm_api_key', {api_key!r});"
        )
        page.goto(base_url)

    page.go = _go  # type: ignore[attr-defined]
    return page
