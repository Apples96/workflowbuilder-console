"""HTTP integration tests for the /api/saved-workflows endpoints.

These tests use FastAPI's TestClient against a temporary SQLite DB. The DB
location is overridden via the WORKFLOWS_DB_PATH env var honored by
api.storage.db.get_db_path. No live LightOn / Anthropic calls are needed.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.storage import db as storage_db
from api.storage import saved_workflows as store

# Auth header used by every test that exercises a successful path. The actual
# value is irrelevant — get_paradigm_api_key only checks for presence here.
_AUTH_HEADERS = {"X-Paradigm-Api-Key": "test-key-not-used-against-paradigm"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    """TestClient pointed at an isolated SQLite DB.

    The override env var must be set before importing api.main since the
    schema-init call runs at import time. Isolation guarantee: no test in this
    module ever touches the dev DB at api/data/workflows.db.

    LIGHTON_API_KEY is cleared so auth is exercised via the explicit header
    path — otherwise a developer with a populated .env would see different
    test behavior than CI.
    """
    db_file = tmp_path / "workflows.db"
    monkeypatch.setenv("WORKFLOWS_DB_PATH", str(db_file))
    monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
    storage_db.init_db(db_file)

    # Reload settings so the cleared env var actually takes effect — the
    # module-level singleton would otherwise still hold the developer's key.
    from api import main as api_main
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")

    return TestClient(api_main.app)


def _seed_one(db_path: Path, description: str = "A seeded workflow") -> str:
    summary = store.upsert(
        description=description,
        plan={"id": "p", "cells": [], "shared_context_schema": {}, "status": "completed"},
        cells=[{"id": "c1", "step_number": 1, "name": "S", "status": "completed"}],
        attached_files=[{"id": 1, "filename": "a.pdf"}],
        db_path=db_path,
    )
    return summary["id"]


# ----- auth gating ----------------------------------------------------------

def test_list_requires_api_key(client: TestClient):
    """No header → 401, matching the rest of the /api/* surface."""
    response = client.get("/api/saved-workflows")
    assert response.status_code == 401


def test_get_requires_api_key(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)
    response = client.get(f"/api/saved-workflows/{seeded_id}")
    assert response.status_code == 401


def test_patch_requires_api_key(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)
    response = client.patch(
        f"/api/saved-workflows/{seeded_id}", json={"name": "x"}
    )
    assert response.status_code == 401


def test_delete_requires_api_key(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)
    response = client.delete(f"/api/saved-workflows/{seeded_id}")
    assert response.status_code == 401


# ----- happy path -----------------------------------------------------------

def test_list_saved_workflows_empty(client: TestClient):
    response = client.get("/api/saved-workflows", headers=_AUTH_HEADERS)
    assert response.status_code == 200
    assert response.json() == []


def test_list_after_seeding(client: TestClient, tmp_path: Path):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)

    response = client.get("/api/saved-workflows", headers=_AUTH_HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["id"] == seeded_id
    assert body[0]["name"]
    assert body[0]["description_preview"]


def test_list_pagination_query_params(client: TestClient):
    """limit + offset query params are forwarded to the store."""
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    for i in range(3):
        _seed_one(db_file, description=f"Run {i}")

    page = client.get(
        "/api/saved-workflows?limit=2&offset=0", headers=_AUTH_HEADERS
    ).json()
    assert len(page) == 2

    rest = client.get(
        "/api/saved-workflows?limit=2&offset=2", headers=_AUTH_HEADERS
    ).json()
    assert len(rest) == 1


def test_get_full_record(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file, description="My workflow")

    response = client.get(
        f"/api/saved-workflows/{seeded_id}", headers=_AUTH_HEADERS
    )
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == seeded_id
    assert body["description"] == "My workflow"
    assert body["plan"]["id"] == "p"
    assert body["cells"][0]["id"] == "c1"
    assert body["attached_files"] == [{"id": 1, "filename": "a.pdf"}]


def test_get_missing_returns_404(client: TestClient):
    response = client.get(
        "/api/saved-workflows/does-not-exist", headers=_AUTH_HEADERS
    )
    assert response.status_code == 404


def test_rename_endpoint(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)

    response = client.patch(
        f"/api/saved-workflows/{seeded_id}",
        json={"name": "Renamed workflow"},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Renamed workflow"

    full = client.get(
        f"/api/saved-workflows/{seeded_id}", headers=_AUTH_HEADERS
    ).json()
    assert full["name"] == "Renamed workflow"


def test_rename_missing_returns_404(client: TestClient):
    response = client.patch(
        "/api/saved-workflows/missing",
        json={"name": "x"},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 404


def test_rename_rejects_empty_name(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)

    # Empty string violates the Pydantic min_length=1 → 422.
    response = client.patch(
        f"/api/saved-workflows/{seeded_id}",
        json={"name": ""},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 422


def test_delete_endpoint(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    seeded_id = _seed_one(db_file)

    response = client.delete(
        f"/api/saved-workflows/{seeded_id}", headers=_AUTH_HEADERS
    )
    assert response.status_code == 200
    assert response.json()["success"] is True

    # Confirm gone.
    assert (
        client.get(
            f"/api/saved-workflows/{seeded_id}", headers=_AUTH_HEADERS
        ).status_code
        == 404
    )
    assert (
        client.get("/api/saved-workflows", headers=_AUTH_HEADERS).json() == []
    )


def test_delete_missing_returns_404(client: TestClient):
    response = client.delete(
        "/api/saved-workflows/missing", headers=_AUTH_HEADERS
    )
    assert response.status_code == 404


def test_disable_autosave_header_is_accepted_by_cors(client: TestClient):
    """Smoke test: the CORS preflight should advertise X-Disable-Autosave so the
    eval runner header is not blocked when run from a CORS-checking browser."""
    response = client.options(
        "/api/saved-workflows",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Disable-Autosave",
        },
    )
    # FastAPI/CORS middleware returns 200 with the header listed when allowed.
    assert response.status_code == 200
    allowed = response.headers.get("access-control-allow-headers", "").lower()
    assert "x-disable-autosave" in allowed
