"""Shared fixtures for the eval HTTP-contract tests.

The deploy/info/runtime tests in this directory all need the same setup:
an in-process FastAPI ``TestClient``, an isolated SQLite DB, and clean
``mcp_gateway`` / ``web_gateway`` singletons (their ``_registrations``
dicts and the shared ``executable._COMPILE_CACHE`` are process-wide and
would otherwise leak across tests).
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> Iterator[TestClient]:
    """FastAPI ``TestClient`` with isolated DB and clean gateway singletons.

    Snapshots both ``mcp_gateway._registrations``, ``web_gateway._registrations``
    and ``executable._COMPILE_CACHE`` before the test, clears them, then
    restores them in ``finally``. Any pre-seeded registration a test creates
    is invisible to the next test (and to unrelated tests in sibling
    modules)."""
    db_file = tmp_path / "workflows.db"
    monkeypatch.setenv("WORKFLOWS_DB_PATH", str(db_file))

    from api.storage import db as storage_db
    storage_db.init_db(db_file)

    from api import main as api_main
    from api.workflow import executable as _executable
    from api.workflow import mcp_gateway as _mcp_module
    from api.workflow import web_gateway as _web_module
    from api.workflow.mcp_gateway import mcp_gateway
    from api.workflow.web_gateway import web_gateway

    # Force redis_client to None on both gateway modules. If a developer runs
    # the suite with KV_REST_API_URL/UPSTASH_REDIS_REST_URL set, the gateways'
    # _save_registration would write through to Redis and get_registration
    # would read back across runs — a silent state-leak the in-memory snapshot
    # below cannot prevent.
    monkeypatch.setattr(_mcp_module, "redis_client", None)
    monkeypatch.setattr(_web_module, "redis_client", None)

    saved_mcp = dict(mcp_gateway._registrations)
    saved_web = dict(web_gateway._registrations)
    saved_compile = dict(_executable._COMPILE_CACHE)
    mcp_gateway._registrations.clear()
    web_gateway._registrations.clear()
    _executable._COMPILE_CACHE.clear()
    try:
        yield TestClient(api_main.app)
    finally:
        mcp_gateway._registrations.clear()
        mcp_gateway._registrations.update(saved_mcp)
        web_gateway._registrations.clear()
        web_gateway._registrations.update(saved_web)
        _executable._COMPILE_CACHE.clear()
        _executable._COMPILE_CACHE.update(saved_compile)
