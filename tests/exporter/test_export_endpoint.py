"""HTTP-layer tests for the ``/api/saved-workflows/.../export-deployed-app`` endpoint.

The exporter unit tests (``test_builder.py``) cover the tarball pipeline;
this module covers the FastAPI surface around it — auth, the operator
opt-out gate, and the not-found / not-cells branches that the
unit tests can't reach.
"""

from __future__ import annotations

import os
import textwrap
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from api.storage import db as storage_db
from api.storage import saved_workflows as store


_AUTH_HEADERS = {"X-Paradigm-Api-Key": "test-key-not-used-against-paradigm"}


def _seed_runnable_workflow(db_path: Path) -> str:
    """Seed a saved workflow that the exporter would happily build.

    Returns the new workflow id. Cells include ``generated_code`` so the
    builder's "no generated code" guard does not fire — tests that need
    the gate to fire override the cell list explicitly.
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
    cell: Dict[str, Any] = {
        "id": "c1",
        "step_number": 1,
        "name": "Smoke",
        "description": "Smoke cell",
        "layer": 1,
        "sublayer_index": 1,
        "depends_on": [],
        "inputs_required": [],
        "outputs_produced": ["hello"],
        "paradigm_tools_used": [],
        "generated_code": code,
        "status": "completed",
    }
    summary = store.upsert(
        description="Smoke export workflow",
        plan={
            "id": "p1",
            "workflow_id": "wf-x",
            "cells": [cell],
            "shared_context_schema": {},
            "status": "completed",
        },
        cells=[cell],
        attached_files=[{"id": 1, "filename": "a.pdf", "name": "Input A"}],
        db_path=db_path,
    )
    return summary["id"]


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    """TestClient pointed at an isolated SQLite DB.

    Mirrors ``tests/test_saved_workflows_api.py`` so the suite has a
    consistent boot recipe — env-var override before importing
    ``api.main`` (schema init runs at import), LIGHTON_API_KEY cleared
    so auth flows through the explicit header path.
    """
    db_file = tmp_path / "workflows.db"
    monkeypatch.setenv("WORKFLOWS_DB_PATH", str(db_file))
    monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
    storage_db.init_db(db_file)

    from api import main as api_main

    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")
    # Default to "export enabled, not on Vercel" so each test can flip
    # one flag at a time without inheriting state from earlier tests.
    monkeypatch.setattr(api_main.settings, "disable_export_deployed_app", False)
    monkeypatch.setattr(api_main.settings, "is_vercel", False)
    return TestClient(api_main.app)


# ----- DISABLE_EXPORT_DEPLOYED_APP gate -------------------------------------


def test_export_returns_403_when_disabled_via_env(client: TestClient, monkeypatch):
    """The DISABLE_EXPORT_DEPLOYED_APP off-switch must short-circuit to 403.

    Locks in the operator-controlled gate. On a shared/multi-user
    builder, a caller with a valid Paradigm key could otherwise download
    any other user's exported workflow source — so a regression here
    silently re-opens cross-tenant ID enumeration.
    """
    from api import main as api_main

    monkeypatch.setattr(api_main.settings, "disable_export_deployed_app", True)
    response = client.post(
        "/api/saved-workflows/any-id/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 403
    assert "disabled" in response.json()["detail"].lower()


def test_export_403_fires_before_db_lookup(client: TestClient, monkeypatch):
    """The 403 must fire even for a non-existent workflow id.

    Belt-and-braces for the ID-enumeration concern: a 403 that only
    fires *after* the DB read would let a caller distinguish "exists but
    forbidden" from "does not exist" by timing or response shape.
    """
    from api import main as api_main

    monkeypatch.setattr(api_main.settings, "disable_export_deployed_app", True)
    response = client.post(
        "/api/saved-workflows/00000000-deadbeef-0000-000000000000/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 403


def test_export_requires_api_key(client: TestClient):
    """No header → 401, matching the rest of the /api/* surface.

    Auth must gate the export endpoint just like read/write endpoints;
    a regression that drops auth here would let an unauthenticated
    caller download the deployable source.
    """
    response = client.post(
        "/api/saved-workflows/any-id/export-deployed-app",
    )
    assert response.status_code == 401


# ----- not-found / vercel branches ------------------------------------------


def test_export_returns_404_for_missing_workflow(client: TestClient):
    """Unknown workflow id → 404, not 500.

    Distinguishes "you got the id wrong" from "exporter blew up" so
    the engineer can tell user error from server error.
    """
    response = client.post(
        "/api/saved-workflows/00000000-0000-0000-0000-000000000000/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 404


def test_export_returns_503_on_vercel(client: TestClient, monkeypatch):
    """Vercel deployments cannot run the multi-MB build → 503 with guidance.

    Same pattern as ``/workflow/generate-package``. Returning 200 with a
    truncated archive would be far worse than refusing up-front.
    """
    from api import main as api_main

    monkeypatch.setattr(api_main.settings, "is_vercel", True)
    response = client.post(
        "/api/saved-workflows/any-id/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 503
    assert "local" in response.json()["detail"].lower()


# ----- happy path & error scrub ---------------------------------------------


def test_export_happy_path_returns_targz(client: TestClient):
    """A runnable workflow exports as application/gzip with a slug filename.

    Positive control: without this, a regression that always 4xx'd would
    look indistinguishable from one that correctly enforces the gates.
    """
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    workflow_id = _seed_runnable_workflow(db_file)
    response = client.post(
        f"/api/saved-workflows/{workflow_id}/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/gzip"
    disposition = response.headers["content-disposition"]
    assert "deployed-app-" in disposition and ".tar.gz" in disposition
    assert len(response.content) > 0


def test_export_500_message_does_not_leak_exception_repr(
    client: TestClient, monkeypatch
):
    """A 500 from the exporter must not echo ``str(exc)`` back to the client.

    Locks in M2 — the previous ``detail=f"...: {e}"`` wording would leak
    internal paths or stack fragments to anyone with a valid Paradigm
    key. The generic message stays; the real error goes to logs.
    """
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    workflow_id = _seed_runnable_workflow(db_file)

    sentinel = "DO_NOT_LEAK_THIS_INTERNAL_PATH"

    def _boom(_record):
        raise RuntimeError(f"internal failure at /server/secret/{sentinel}")

    # Patch the lazy import inside the endpoint so the real builder is bypassed.
    import api.exporter as exporter_pkg

    monkeypatch.setattr(exporter_pkg, "build_deployed_app_tarball", _boom)
    response = client.post(
        f"/api/saved-workflows/{workflow_id}/export-deployed-app",
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert sentinel not in detail
    assert "see server logs" in detail.lower()
