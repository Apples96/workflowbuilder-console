"""HTTP integration tests for POST /api/saved-workflows/{id}/hydrate.

Uses FastAPI's TestClient against an isolated SQLite DB. No live LightOn /
Anthropic calls — the hydrate path does not invoke any LLM by design, and the
"zero LLM calls" assertion is enforced via monkeypatch in the executor test.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from api.storage import db as storage_db
from api.storage import saved_workflows as store

_AUTH_HEADERS = {"X-Paradigm-Api-Key": "test-key-not-used-against-paradigm"}
_HYDRATE_BODY = {"attached_file_ids": [42]}


def _seed_full(
    db_path: Path,
    *,
    description: str = "Hydrate me",
    paradigm_tools_hash: str | None = "saved-hash",
    plan: Dict[str, Any] | None = None,
    cells: List[Dict[str, Any]] | None = None,
) -> str:
    plan = plan or {
        "id": "plan-1",
        "workflow_id": "",
        "description": description,
        "cells": [
            {
                "id": "cell-a",
                "step_number": 1,
                "name": "First",
                "description": "First step",
                "layer": 1,
                "sublayer_index": 1,
                "depends_on": [],
                "inputs_required": [],
                "outputs_produced": ["alpha"],
                "paradigm_tools_used": [],
                "generated_code": "alpha = 1",
                "code_description": "set alpha",
                "success_criteria": None,
                "status": "completed",
                "output": "1",
                "output_variables": {"alpha": 1},
                "execution_time": 0.1,
                "evaluation_score": 1.0,
                "evaluation_attempts": 0,
            }
        ],
        "shared_context_schema": {"alpha": "int"},
        "status": "completed",
    }
    cells = cells or plan["cells"]
    summary = store.upsert(
        description=description,
        plan=plan,
        cells=cells,
        attached_files=[{"id": 42, "filename": "doc.pdf"}],
        paradigm_tools_hash=paradigm_tools_hash,
        db_path=db_path,
    )
    return summary["id"]


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    db_file = tmp_path / "workflows.db"
    monkeypatch.setenv("WORKFLOWS_DB_PATH", str(db_file))
    monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
    storage_db.init_db(db_file)

    from api import main as api_main
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")
    return TestClient(api_main.app)


# ----- auth + 404 + 422 -----------------------------------------------------

def test_hydrate_requires_api_key(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file)
    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate", json=_HYDRATE_BODY
    )
    assert response.status_code == 401


def test_hydrate_missing_id_returns_404(client: TestClient):
    response = client.post(
        "/api/saved-workflows/does-not-exist/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 404


def test_hydrate_rejects_non_list_attached_file_ids(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file)
    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json={"attached_file_ids": "not-a-list"},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 422


# ----- happy path -----------------------------------------------------------

def test_hydrate_returns_fresh_workflow_id_distinct_from_saved_id(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json={"attached_file_ids": [42]},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["saved_workflow_id"] == saved_id
    assert body["workflow_id"]
    assert body["workflow_id"] != saved_id


def test_hydrate_round_trips_plan_and_cells(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    body = response.json()
    saved = store.get(saved_id, db_path=db_file)

    # The saved cell's generated_code must reach the response verbatim.
    assert body["cells"][0]["generated_code"] == saved["cells"][0]["generated_code"]
    assert body["plan"]["shared_context_schema"] == saved["plan"]["shared_context_schema"]


def test_hydrate_resets_cell_status_and_clears_outputs(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    body = response.json()
    cell = body["cells"][0]
    assert cell["status"] == "ready"
    assert cell["output"] is None
    assert cell["execution_time"] is None
    assert cell["error"] is None
    # Saved code is preserved on reset.
    assert cell["generated_code"] == "alpha = 1"


def test_hydrate_stamps_hydrated_at(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)
    before = store.get(saved_id, db_path=db_file)
    assert before["hydrated_at"] is None

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200
    after = store.get(saved_id, db_path=db_file)
    assert after["hydrated_at"] is not None


def test_hydrate_inserts_into_in_memory_store(client: TestClient):
    """Subsequent /api/workflows/{workflow_id}/plan must succeed against the
    fresh id returned by hydrate, proving the executor store was populated."""
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)
    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    workflow_id = response.json()["workflow_id"]

    from api.workflow.core.executor import workflow_executor
    workflow = workflow_executor.get_workflow(workflow_id)
    plan = workflow_executor.get_workflow_plan(workflow_id)
    assert workflow is not None
    assert plan is not None
    assert all(c.use_saved_code is True for c in plan.cells)


# ----- 409 schema_version + tools_hash --------------------------------------

def test_hydrate_409_on_schema_version_mismatch(client: TestClient, monkeypatch):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)

    # Bump the *current* schema version so the saved row appears stale.
    monkeypatch.setattr(storage_db, "CURRENT_SCHEMA_VERSION", 999)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 409
    blockers = response.json()["detail"]["blockers"]
    codes = {b["code"] for b in blockers}
    assert "schema_version_mismatch" in codes
    schema_block = next(b for b in blockers if b["code"] == "schema_version_mismatch")
    assert schema_block["expected"] == 999
    assert schema_block["got"] == 1


def test_hydrate_409_on_tools_hash_mismatch(client: TestClient):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash="saved-abc")

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json={"attached_file_ids": [42], "paradigm_tools_hash": "client-xyz"},
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 409
    blockers = response.json()["detail"]["blockers"]
    codes = {b["code"] for b in blockers}
    assert "paradigm_tools_hash_mismatch" in codes


def test_hydrate_force_true_overrides_blockers_and_returns_warnings(
    client: TestClient, monkeypatch
):
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash="saved-abc")
    monkeypatch.setattr(storage_db, "CURRENT_SCHEMA_VERSION", 999)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json={
            "attached_file_ids": [42],
            "paradigm_tools_hash": "client-xyz",
            "force": True,
        },
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200
    warning_codes = {w["code"] for w in response.json()["warnings"]}
    assert "schema_version_mismatch" in warning_codes
    assert "paradigm_tools_hash_mismatch" in warning_codes


def test_hydrate_legacy_row_warns_then_succeeds(client: TestClient):
    """A pre-MR5 row (no tools hash) hydrates with a legacy warning, no 409."""
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200
    warning_codes = {w["code"] for w in response.json()["warnings"]}
    assert "legacy_tools_hash_missing" in warning_codes


# ----- stale file_id literal scan -------------------------------------------

def test_hydrate_warns_on_hardcoded_stale_file_id(client: TestClient):
    """A cell that references a literal Paradigm file_id absent from the
    request's attached_file_ids should produce a non-blocking warning."""
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    plan = {
        "id": "plan-1",
        "cells": [
            {
                "id": "cell-1",
                "step_number": 1,
                "name": "Stale ref",
                "generated_code": "result = client.search(file_id=12345)",
                "status": "completed",
                "outputs_produced": ["result"],
                "shared_context_schema": {},
                "layer": 1,
                "sublayer_index": 1,
            }
        ],
        "shared_context_schema": {},
        "status": "completed",
    }
    saved_id = _seed_full(
        db_file,
        plan=plan,
        cells=plan["cells"],
        paradigm_tools_hash=None,
    )

    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json={"attached_file_ids": [42]},  # 12345 is not in this list
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200
    warning_codes = {w["code"] for w in response.json()["warnings"]}
    assert "stale_file_id_literal" in warning_codes


# ----- "zero LLM calls" guarantee -------------------------------------------

def test_hydrate_does_not_invoke_planner_or_cell_generator(client: TestClient, monkeypatch):
    """The hydrate endpoint must NOT call WorkflowPlanner.create_plan or
    cell_generator.generate_cell_code. Substitute stand-ins that fail loudly."""
    from api.workflow.cell import planner as planner_mod
    from api.workflow.cell import generator as generator_mod

    async def _fail_create_plan(*args, **kwargs):
        raise AssertionError("WorkflowPlanner.create_plan was called during hydrate")

    async def _fail_generate(*args, **kwargs):
        raise AssertionError("cell_generator.generate_cell_code was called during hydrate")

    monkeypatch.setattr(planner_mod.WorkflowPlanner, "create_plan", _fail_create_plan)
    monkeypatch.setattr(
        generator_mod.CellCodeGenerator, "generate_cell_code", _fail_generate
    )

    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(db_file, paradigm_tools_hash=None)
    response = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert response.status_code == 200


def test_hydrate_then_execute_stream_runs_saved_code_verbatim(
    client: TestClient, monkeypatch
):
    """End-to-end: hydrate → execute-stream must run the saved code without
    invoking the cell generator. Locks in the contract that the executor
    consults ``cell.use_saved_code`` on the hot path."""
    from api.workflow.cell import generator as generator_mod

    async def _fail_generate(*args, **kwargs):
        raise AssertionError(
            "cell_generator.generate_cell_code was called during execute-stream "
            "of a hydrated workflow"
        )

    monkeypatch.setattr(
        generator_mod.CellCodeGenerator, "generate_cell_code", _fail_generate
    )

    runnable_code = (
        "async def execute_cell(context):\n"
        "    return {'output': 'replayed', 'output_variables': {'alpha': 1}}\n"
    )
    plan = {
        "id": "plan-replay",
        "workflow_id": "",
        "description": "Replay me",
        "cells": [
            {
                "id": "cell-replay",
                "step_number": 1,
                "name": "Replay",
                "description": "Replays saved code",
                "layer": 1,
                "sublayer_index": 1,
                "depends_on": [],
                "inputs_required": [],
                "outputs_produced": ["alpha"],
                "paradigm_tools_used": [],
                "generated_code": runnable_code,
                "code_description": "no-op replay",
                "success_criteria": None,
                "status": "completed",
                "output": "replayed",
                "output_variables": {"alpha": 1},
                "execution_time": 0.1,
                "evaluation_score": 1.0,
                "evaluation_attempts": 0,
            }
        ],
        "shared_context_schema": {"alpha": "int"},
        "status": "completed",
    }
    db_file = Path(os.environ["WORKFLOWS_DB_PATH"])
    saved_id = _seed_full(
        db_file, plan=plan, cells=plan["cells"], paradigm_tools_hash=None
    )

    hydrate = client.post(
        f"/api/saved-workflows/{saved_id}/hydrate",
        json=_HYDRATE_BODY,
        headers=_AUTH_HEADERS,
    )
    assert hydrate.status_code == 200, hydrate.text
    workflow_id = hydrate.json()["workflow_id"]

    with client.stream(
        "POST",
        f"/api/workflows/{workflow_id}/execute-stream",
        json={
            "user_input": "replay",
            "attached_file_ids": [42],
            "stream": True,
        },
        headers=_AUTH_HEADERS,
    ) as resp:
        assert resp.status_code == 200
        events = []
        for line in resp.iter_lines():
            if not line or not line.startswith("data: "):
                continue
            events.append(json.loads(line[len("data: "):]))

    types = [e.get("type") for e in events]
    assert "cell_generating" not in types, (
        "cell_generating fired for a hydrated cell — codegen path was not skipped"
    )
    assert any(t == "cell_completed" for t in types), (
        f"workflow did not complete cell — events seen: {types}"
    )


# ----- discover endpoint surfaces canonical hash ----------------------------

def test_discover_endpoint_returns_paradigm_tools_hash(client: TestClient, monkeypatch):
    """The /api/agents/discover response must carry a non-null paradigm_tools_hash
    so the frontend can echo it on /hydrate. Without this field reaching the
    client, the drift gate is silently bypassed on every replay — the hash on
    the saved row would never have a counterpart to compare against.
    """
    from api import main as api_main

    # Force the fallback path so we don't hit the live Paradigm API. The
    # fallback tool surface is deterministic, so its hash is too.
    async def _raise(*args, **kwargs):
        raise RuntimeError("forced fallback for test")

    monkeypatch.setattr(
        api_main.ParadigmClient, "discover_all", _raise, raising=True
    )

    response = client.get("/api/agents/discover", headers=_AUTH_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body.get("paradigm_tools_hash"), (
        "discover endpoint returned no paradigm_tools_hash; client cannot enforce drift"
    )

    # Must equal the canonical server-side hash computed from the same fallback
    # surface, otherwise client and server are computing different fingerprints.
    fallback = api_main._get_fallback_tools()
    expected = api_main.compute_paradigm_tools_hash(fallback)
    assert body["paradigm_tools_hash"] == expected


def test_fallback_tools_hash_is_deterministic():
    """Two calls to _get_fallback_tools must produce the same hash. The
    paradigm_tools_hash must be reproducible across server processes —
    otherwise drift detection produces false positives every restart.
    """
    from api import main as api_main

    a = api_main._get_fallback_tools()
    b = api_main._get_fallback_tools()
    assert a.paradigm_tools_hash is not None
    assert a.paradigm_tools_hash == b.paradigm_tools_hash
