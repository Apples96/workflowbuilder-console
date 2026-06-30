"""HTTP integration tests for POST /api/workflows/build.

The pipeline's dependencies (enhancer, planner, paradigm client, cell executor,
gateways, autosave) are monkey-patched so the test runs deterministically in
milliseconds with no live Anthropic / Paradigm calls. We're pinning the
state machine that external callers (e.g. synthetic-workflow.lighton.ai) see:

  - 202 ack carries workflow_id, phase=enhancing, status_url
  - happy path: status reaches completed with web_url + mcp_url populated
  - phase transitions visible during polling (enhancing -> planning -> ... -> completed)
  - warnings block the build; force=true overrides
  - at-least-one-of validation (no user_input + no files -> 400)
  - description length validation
  - /deploy-status auth gate (re-verify the API-key-hash check didn't regress)
"""

from __future__ import annotations

import io
import time
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from api import main as api_main
from api.workflow import build_pipeline as build_pipeline_module
from api.workflow import deploy_jobs as deploy_jobs_module
from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.integration

_API_KEY = "test-paradigm-key"
_AUTH = {"X-Paradigm-Api-Key": _API_KEY}


@pytest.fixture
def client(monkeypatch):
    """Fresh app + clean global state, mirroring tests/test_run_and_deploy_api.py."""
    monkeypatch.setattr(api_main.settings, "anthropic_api_key", "stub-anthropic-key")
    monkeypatch.setattr(api_main.settings, "lighton_api_key", _API_KEY)
    monkeypatch.setattr(deploy_jobs_module, "redis_client", None)

    deploy_jobs_module.deploy_job_store._jobs.clear()
    api_main.workflow_executor.workflows.clear()
    api_main.workflow_executor.workflow_plans.clear()
    # B4: clear the per-process rate-limit buckets so tests issuing >5 calls
    # in <1s under the same key don't collide with the 5/hour quota.
    api_main._build_rate_limiter._buckets.clear()

    with TestClient(api_main.app) as c:
        yield c


def _install_fake_enhancer(
    monkeypatch, *, questions=None, warnings=None, enhanced="ENHANCED"
):
    class _FakeEnhancer:
        def __init__(self, *_args, **_kwargs):
            pass

        async def enhance_workflow_description(self, raw_description, **_kwargs):
            return {
                "enhanced_description": enhanced,
                "questions": list(questions or []),
                "warnings": list(warnings or []),
                "parallelization_info": {},
            }

    monkeypatch.setattr(build_pipeline_module, "WorkflowEnhancer", _FakeEnhancer)


def _install_fake_planner(monkeypatch, *, num_cells=2, title="Test WF"):
    class _FakePlanner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def create_plan(
            self,
            *,
            description,
            context=None,
            output_example=None,
            available_tools=None,
        ):
            cells = [
                WorkflowCell(
                    id="cell-{}".format(i),
                    workflow_id="",
                    step_number=i + 1,
                    name="c{}".format(i),
                )
                for i in range(num_cells)
            ]
            return WorkflowPlan(id="plan-1", workflow_id="", cells=cells, title=title)

    monkeypatch.setattr(build_pipeline_module, "WorkflowPlanner", _FakePlanner)


def _install_fake_paradigm_client(monkeypatch):
    class _FakeParadigmClient:
        def __init__(self, *, api_key, **_kwargs):
            self.api_key = api_key
            self._next_id = 100

        async def upload_file(
            self, *, file_content, filename, wait_for_embedding=False, **_kwargs
        ):
            fid = self._next_id
            self._next_id += 1
            return {
                "id": fid,
                "filename": filename,
                "bytes": len(file_content),
                "status": "embedded",
            }

        async def get_file_chunks(self, file_id):
            return {"chunks": [{"text": "extracted-{}".format(file_id)}]}

        async def close(self):
            pass

    monkeypatch.setattr(build_pipeline_module, "ParadigmClient", _FakeParadigmClient)


def _install_fake_executor_and_gateways(monkeypatch):
    """Patch CellExecutor + gateways so execute_and_register runs in milliseconds."""

    class _FakeCellExecutor:
        def __init__(self, *_args, **_kwargs):
            pass

        async def execute_workflow_stepwise(
            self, *, plan, user_input, attached_file_ids, workflow_description=""
        ):
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            for c in plan.cells:
                yield {"type": "cell_executing", "cell_id": c.id}
                c.status = CellStatus.COMPLETED
                yield {"type": "cell_completed", "cell_id": c.id}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kwargs):
            async for ev in self.execute_workflow_stepwise(**kwargs):
                yield ev

    monkeypatch.setattr(build_pipeline_module, "CellExecutor", _FakeCellExecutor)

    class _FakeWebReg:
        access_token = "web-tok-xyz"
        workflow_name = "Test WF"
        workflow_description = "A test workflow."

    class _FakeMcpReg:
        bearer_token = "mcp-bearer-xyz"
        tool_name = "test-wf"

    async def _fake_web_register(_workflow_id: str):
        return _FakeWebReg()

    def _fake_mcp_register(_workflow_id: str):
        return _FakeMcpReg()

    monkeypatch.setattr(api_main.web_gateway, "register", _fake_web_register)
    monkeypatch.setattr(api_main.mcp_gateway, "register", _fake_mcp_register)
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kwargs: None)


def _wait_for_terminal(
    client: TestClient, workflow_id: str, timeout_s: float = 5.0
) -> Dict[str, Any]:
    deadline = time.time() + timeout_s
    last_body: Dict[str, Any] = {}
    while time.time() < deadline:
        r = client.get(
            "/api/workflows/{}/deploy-status".format(workflow_id), headers=_AUTH
        )
        if r.status_code == 200:
            last_body = r.json()
            if last_body["status"] in ("completed", "failed"):
                return last_body
        time.sleep(0.05)
    raise AssertionError(
        "deploy-status never reached terminal state within {}s (last body: {})".format(
            timeout_s, last_body
        )
    )


def _multipart(
    description="Build me an X",
    user_input="go",
    files=None,
    output_example_text="",
    output_example_files=None,
    force=None,
):
    """Build the (files, data) tuple TestClient.post wants for multipart posts."""
    file_tuples = []
    for name, content in files or []:
        file_tuples.append(
            ("files", (name, io.BytesIO(content), "application/octet-stream"))
        )
    for name, content in output_example_files or []:
        file_tuples.append(
            (
                "output_example_files",
                (name, io.BytesIO(content), "application/octet-stream"),
            )
        )
    data = {
        "description": description,
        "user_input": user_input,
        "output_example_text": output_example_text,
    }
    if force is not None:
        data["force"] = "true" if force else "false"
    return file_tuples, data


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_build_rejects_missing_description(client):
    """Omitting description must not silently spawn a no-op build job; the
    Form-level required check fires before any async work, so a caller bug
    is caught at the boundary instead of as a confusing enhancer failure."""
    files, data = _multipart()
    data.pop("description")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 422


def test_build_rejects_short_description(client):
    """Sub-10-character descriptions cannot meaningfully describe a workflow;
    the min-length gate prevents noise submissions from burning LLM budget
    in the enhancer for no useful output."""
    files, data = _multipart(description="hi")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 422


def test_build_rejects_no_user_input_and_no_files(client):
    """At-least-one-of rule: blank user_input AND zero files -> 400.

    Reason: the cell executor needs something to chew on; otherwise we'd
    spawn a job that's guaranteed to produce nothing.
    """
    files, data = _multipart(user_input="   ")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "at least one" in r.json()["detail"].lower()


def test_build_rejects_oversized_file(client, monkeypatch):
    """A single file over the per-file cap -> 413, no job spawned.

    The cap is monkey-patched down to 16 bytes so the test stays fast and
    doesn't burn memory allocating a real 200 MB buffer.
    """
    monkeypatch.setattr(api_main, "_BUILD_MAX_FILE_SIZE", 16)
    files, data = _multipart(user_input="go", files=[("big.pdf", b"A" * 32)])
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 413
    assert "per-file" in r.json()["detail"].lower()


def test_build_rejects_too_many_runtime_files(client, monkeypatch):
    """21st runtime file -> 400, no job spawned. Cap is patched down to 2."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_RUNTIME_FILES", 2)
    files, data = _multipart(
        user_input="go",
        files=[("a.pdf", b"x"), ("b.pdf", b"x"), ("c.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "too many runtime files" in r.json()["detail"].lower()


def test_build_rejects_too_many_output_example_files(client, monkeypatch):
    """6th output_example file -> 400. Cap is patched down to 1."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_OUTPUT_EXAMPLE_FILES", 1)
    files, data = _multipart(
        user_input="go",
        output_example_files=[("a.pdf", b"x"), ("b.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "output_example_files" in r.json()["detail"].lower()


def test_build_rejects_oversized_total_body(client, monkeypatch):
    """Cumulative body over the total cap -> 413. Cap is patched down to 24 bytes."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_TOTAL_BYTES", 24)
    files, data = _multipart(
        user_input="go",
        files=[("a.pdf", b"A" * 16), ("b.pdf", b"B" * 16)],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 413
    assert (
        "1gb" in r.json()["detail"].lower() or "total cap" in r.json()["detail"].lower()
    )


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_build_returns_202_with_status_url(client, monkeypatch):
    """The 202 ack must carry workflow_id, phase=enhancing, and a status_url."""
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="please")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    body = r.json()
    assert body["workflow_id"]
    assert body["status"] == "running"
    assert body["phase"] == "enhancing"
    assert body["status_url"] == "/api/workflows/{}/deploy-status".format(
        body["workflow_id"]
    )

    _wait_for_terminal(client, body["workflow_id"])


def test_build_completes_with_web_and_mcp_urls(client, monkeypatch):
    """End-to-end: status reaches completed; web_url + mcp_url populated."""
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch, num_cells=2)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(
        user_input="go",
        files=[("doc1.pdf", b"hello")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    wid = r.json()["workflow_id"]

    final = _wait_for_terminal(client, wid)
    assert final["status"] == "completed"
    assert final["phase"] == "completed"
    assert final["web_url"]
    assert final["mcp_url"]
    assert final["plan_total_cells"] == 2
    assert final["files_total"] == 1
    assert final["files_uploaded"] == 1


def test_build_files_only_no_user_input(client, monkeypatch):
    """Submitting only files (no user_input) is a legitimate workflow shape."""
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="", files=[("doc.pdf", b"x")])
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "completed"


# ---------------------------------------------------------------------------
# Enhancer warning gate
# ---------------------------------------------------------------------------


def test_build_blocks_on_enhancer_warnings(client, monkeypatch):
    """Warnings without force=true must terminate as phase=enhancing, status=failed.

    Reason: skipping this gate makes the warning advisory-only and silently
    wastes planner+executor budget on workflows that will fail later.
    """
    _install_fake_enhancer(monkeypatch, warnings=["doc_search not available"])
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "enhancing"
    assert final["enhancement_warnings"] == ["doc_search not available"]
    assert "force=true" in final["error"].lower() or "force" in final["error"].lower()


def test_build_force_overrides_warnings(client, monkeypatch):
    """force=true must let the pipeline proceed past warnings to completed."""
    _install_fake_enhancer(monkeypatch, warnings=["sticky warning"])
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go", force=True)
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "completed"
    assert final["enhancement_warnings"] == ["sticky warning"]


def test_build_questions_are_advisory_not_blocking(client, monkeypatch):
    """Questions surface on the status response but never block the pipeline."""
    _install_fake_enhancer(monkeypatch, questions=["which workspace?"])
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "completed"
    assert final["enhancement_questions"] == ["which workspace?"]


# ---------------------------------------------------------------------------
# Auth gate (re-verify the SHA-256 hash gate hasn't regressed)
# ---------------------------------------------------------------------------


def test_deploy_status_gate_rejects_other_api_keys(client, monkeypatch):
    """A different X-Paradigm-Api-Key on /deploy-status must 403, even though
    the workflow was created by a /build call (gate is on the trigger key)."""
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    wid = r.json()["workflow_id"]
    _wait_for_terminal(client, wid)

    r2 = client.get(
        "/api/workflows/{}/deploy-status".format(wid),
        headers={"X-Paradigm-Api-Key": "some-other-key"},
    )
    assert r2.status_code == 403


# ---------------------------------------------------------------------------
# Per-call uniqueness
# ---------------------------------------------------------------------------


def test_build_two_calls_produce_distinct_workflow_ids(client, monkeypatch):
    """Spec decision #9: no idempotency in v1 — identical bodies produce
    distinct workflow_ids."""
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files1, data1 = _multipart(user_input="same")
    r1 = client.post("/api/workflows/build", files=files1, data=data1, headers=_AUTH)
    assert r1.status_code == 202
    files2, data2 = _multipart(user_input="same")
    r2 = client.post("/api/workflows/build", files=files2, data=data2, headers=_AUTH)
    assert r2.status_code == 202
    assert r1.json()["workflow_id"] != r2.json()["workflow_id"]

    _wait_for_terminal(client, r1.json()["workflow_id"])
    _wait_for_terminal(client, r2.json()["workflow_id"])


# ---------------------------------------------------------------------------
# Failure injection per phase
# ---------------------------------------------------------------------------


def test_build_fails_in_enhancing_when_enhancer_raises(client, monkeypatch):
    """Enhancer raising -> terminal phase=enhancing, status=failed, non-empty error.

    Reason: pinning the failure-localization contract — callers can branch on
    phase to decide whether to retry, ask the user, or surface differently.
    """

    class _BoomEnhancer:
        def __init__(self, *_a, **_kw):
            pass

        async def enhance_workflow_description(self, *_a, **_kw):
            raise RuntimeError("anthropic blew up")

    monkeypatch.setattr(build_pipeline_module, "WorkflowEnhancer", _BoomEnhancer)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "enhancing"
    assert "anthropic blew up" in (final["error"] or "")


def test_build_fails_in_planning_when_planner_returns_empty_cells(client, monkeypatch):
    """Planner returning zero cells -> phase=planning, status=failed.

    Reason: an empty plan would 202 a workflow that immediately deploys
    nothing — silent footgun. The pipeline must catch this explicitly.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch, num_cells=0)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "planning"
    assert "empty cell" in (final["error"] or "").lower()


def test_build_fails_in_uploading_files_when_paradigm_5xx(client, monkeypatch):
    """ParadigmClient.upload_file raising -> phase=uploading_files, status=failed.

    Reason: partial uploads must be visible (files_uploaded reflects what got
    through); the failure must localize to the upload phase.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    class _PartialParadigmClient:
        def __init__(self, *, api_key, **_kw):
            self.calls = 0

        async def upload_file(
            self, *, file_content, filename, wait_for_embedding=False, **_kw
        ):
            self.calls += 1
            if self.calls >= 2:
                raise RuntimeError("paradigm 503")
            return {
                "id": 1,
                "filename": filename,
                "bytes": len(file_content),
                "status": "embedded",
            }

        async def get_file_chunks(self, file_id):
            return {"chunks": []}

        async def close(self):
            pass

    monkeypatch.setattr(build_pipeline_module, "ParadigmClient", _PartialParadigmClient)

    files, data = _multipart(
        user_input="go",
        files=[("a.pdf", b"x"), ("b.pdf", b"y")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "uploading_files"
    assert final["files_total"] == 2
    assert final["files_uploaded"] == 1
    assert "paradigm 503" in (final["error"] or "")


def test_build_fails_in_executing_when_cell_emits_workflow_failed(client, monkeypatch):
    """Cell executor emitting workflow_failed -> phase=executing, status=failed.

    Reason: guards against the pipeline silently absorbing a cell-level
    crash and advancing to deploying with partial results. The phase
    label lets callers distinguish a cell-logic failure from a planning
    or gateway failure.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch, num_cells=1)
    _install_fake_paradigm_client(monkeypatch)

    class _FailingCellExecutor:
        def __init__(self, *_a, **_kw):
            pass

        async def execute_workflow_stepwise(self, *, plan, **_kw):
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            yield {"type": "workflow_failed", "error": "synthetic boom"}

        async def execute_workflow_parallel(self, **kw):
            async for ev in self.execute_workflow_stepwise(**kw):
                yield ev

    monkeypatch.setattr(build_pipeline_module, "CellExecutor", _FailingCellExecutor)
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kw: None)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "executing"
    assert "synthetic boom" in (final["error"] or "")


def test_build_fails_in_deploying_when_gateway_register_raises(client, monkeypatch):
    """web_gateway.register raising -> phase=deploying, status=failed.

    Reason: execution can succeed but registration can fail independently
    (e.g. a gateway outage). The phase must have advanced past executing
    by then so callers can tell deploy-time failures apart from cell or
    upload failures.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch, num_cells=1)
    _install_fake_paradigm_client(monkeypatch)

    class _OkCellExecutor:
        def __init__(self, *_a, **_kw):
            pass

        async def execute_workflow_stepwise(self, *, plan, **_kw):
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            for c in plan.cells:
                c.status = CellStatus.COMPLETED
                yield {"type": "cell_completed", "cell_id": c.id}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kw):
            async for ev in self.execute_workflow_stepwise(**kw):
                yield ev

    monkeypatch.setattr(build_pipeline_module, "CellExecutor", _OkCellExecutor)

    async def _boom_web_register(_workflow_id: str):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(api_main.web_gateway, "register", _boom_web_register)
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kw: None)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "deploying"
    assert "gateway down" in (final["error"] or "")


def test_build_fails_in_enhancing_when_output_example_chunks_fail(client, monkeypatch):
    """Paradigm refusing the output_example upload -> phase=enhancing, failed.

    Reason (B2): the spec lists this as a required failure-injection test.
    Output-example files extract their chunks BEFORE the planner runs, so
    a paradigm-side refusal at this step is structurally distinct from
    runtime-file upload failure (which fires in phase=uploading_files).
    Callers need to be able to tell the two apart.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    class _NoIdParadigmClient:
        def __init__(self, *, api_key, **_kw):
            self.api_key = api_key

        async def upload_file(
            self, *, file_content, filename, wait_for_embedding=False, **_kw
        ):
            return {"id": None, "filename": filename, "status": "embedded"}

        async def get_file_chunks(self, file_id):
            return {"chunks": []}

        async def close(self):
            pass

    monkeypatch.setattr(build_pipeline_module, "ParadigmClient", _NoIdParadigmClient)

    files, data = _multipart(
        user_input="go",
        output_example_files=[("sample.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "enhancing"
    assert "sample.pdf" in (final["error"] or "")
    assert "no id" in (final["error"] or "").lower()


# ---------------------------------------------------------------------------
# Security hardening: B3 (streaming cap), B4 (rate limit), B5 (no .env fallback)
# ---------------------------------------------------------------------------


def test_build_streaming_cap_aborts_before_buffering_full_file(client, monkeypatch):
    """Per-file 200MB cap must reject DURING the chunked read, not after.

    Reason (B3): pre-fix, ``await upload.read()`` buffered the entire upload
    before the cap fired, letting a 5GB hostile body sit in RAM. This test
    sets a 4-byte cap and a 2-byte chunk size, posts 64 bytes, and asserts
    the route never accumulates the full payload — proxied via the 413.
    """
    monkeypatch.setattr(api_main, "_BUILD_MAX_FILE_SIZE", 4)
    monkeypatch.setattr(api_main, "_BUILD_CHUNK_SIZE", 2)
    files, data = _multipart(user_input="go", files=[("big.pdf", b"A" * 64)])
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 413
    assert "per-file" in r.json()["detail"].lower()


def test_build_rate_limit_blocks_replay_burst(client, monkeypatch):
    """B4: six identical calls under one (api_key, ip) -> sixth returns 429.

    Reason: spec §9 deliberately omits idempotency, so the limiter is the
    only thing standing between a leaked key and Anthropic / Paradigm
    bills scaled by replay count.
    """
    monkeypatch.setattr(api_main._build_rate_limiter, "max_calls", 5)
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    last = None
    for i in range(6):
        files, data = _multipart(user_input="go-{}".format(i))
        last = client.post(
            "/api/workflows/build", files=files, data=data, headers=_AUTH
        )
    assert last is not None
    assert last.status_code == 429
    assert "Retry-After" in last.headers
    assert int(last.headers["Retry-After"]) > 0


def test_build_refuses_missing_api_key_no_env_fallback(client, monkeypatch):
    """B5: settings.lighton_api_key is set, but no header on the request -> 401.

    Reason: the route eventually exec()s LLM-generated Python. Letting any
    network caller hit the chain backed by the server's stored key would
    widen the RCE surface significantly. The explicit-key requirement
    forces the caller to authenticate themselves.
    """
    # Ensure the .env fallback is set so we're really testing the refusal
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "server-stored-key")
    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data)  # no headers
    assert r.status_code == 401
    assert "X-Paradigm-Api-Key" in r.json()["detail"]


def test_build_sanitizes_uploaded_filenames(client, monkeypatch):
    """C4: path-separator and control bytes in upload filename get stripped.

    Reason: filenames flow into Paradigm uploads (no server-side sanitization)
    and into LLM prompt context. The fake paradigm client here lets us
    inspect what the route forwarded.
    """
    captured = []

    class _CapturingParadigmClient:
        def __init__(self, *, api_key, **_kw):
            self.api_key = api_key

        async def upload_file(
            self, *, file_content, filename, wait_for_embedding=False, **_kw
        ):
            captured.append(filename)
            return {"id": 1, "filename": filename, "status": "embedded"}

        async def get_file_chunks(self, file_id):
            return {"chunks": [{"text": "ok"}]}

        async def close(self):
            pass

    monkeypatch.setattr(
        build_pipeline_module, "ParadigmClient", _CapturingParadigmClient
    )
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(
        user_input="go",
        files=[("..\\..\\etc/pass\x00wd.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    _wait_for_terminal(client, r.json()["workflow_id"])
    assert captured, "ParadigmClient.upload_file was never called"
    sent = captured[0]
    # Path separators, NULs, and backslashes are all replaced with _.
    assert "\\" not in sent
    assert "/" not in sent
    assert "\x00" not in sent
    # The .pdf extension survives.
    assert sent.endswith(".pdf")


# ---------------------------------------------------------------------------
# Post-MR-#38 follow-up: Unicode filename preservation, redaction,
# explicit-only auth, trusted-proxy gate
# ---------------------------------------------------------------------------


def test_build_preserves_unicode_filenames(client, monkeypatch):
    """French / CJK / accented Latin filenames must round-trip intact.

    Reason: the LightOn user base is overwhelmingly French (see UGAP test
    corpus). An ASCII-only sanitizer turned "Déclaration d'engagement.pdf"
    into "D_claration d_engagement.pdf" — a real UX regression. The Unicode
    deny-list keeps accented Latin / CJK / Cyrillic intact while still
    neutralizing path separators."""
    captured = []

    class _CapturingParadigmClient:
        def __init__(self, *, api_key, **_kw):
            self.api_key = api_key

        async def upload_file(
            self, *, file_content, filename, wait_for_embedding=False, **_kw
        ):
            captured.append(filename)
            return {"id": 1, "filename": filename, "status": "embedded"}

        async def get_file_chunks(self, file_id):
            return {"chunks": [{"text": "ok"}]}

        async def close(self):
            pass

    monkeypatch.setattr(
        build_pipeline_module, "ParadigmClient", _CapturingParadigmClient
    )
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    fname = "Déclaration d'engagement — 報告書.pdf"
    files, data = _multipart(user_input="go", files=[(fname, b"x")])
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    _wait_for_terminal(client, r.json()["workflow_id"])
    assert captured, "ParadigmClient.upload_file was never called"
    assert captured[0] == fname, "Unicode filename was over-sanitized to {!r}".format(
        captured[0]
    )


def test_build_explicit_helper_rejects_query_param_key(client):
    """?api_key=... on /workflows/build must 401 — header-only is the
    explicit-only contract.

    Reason: URLs end up in uvicorn access logs, reverse-proxy logs,
    browser history, and Referer headers. The whole point of the
    explicit-only helper is to gate this RCE-adjacent route on a
    credential that doesn't leak into observability tooling."""
    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build?api_key=stolen-key", files=files, data=data)
    assert r.status_code == 401, r.text
    # Error message must steer the caller to the header, not silently
    # accept the query param.
    detail = r.json()["detail"]
    assert "X-Paradigm-Api-Key" in detail
    assert "api_key" in detail.lower() and "not accepted" in detail.lower()


def test_build_rate_limit_xff_ignored_without_trusted_proxy(client, monkeypatch):
    """Forged XFF from an untrusted ASGI peer must NOT rotate the limiter
    bucket — sixth call still 429 even though XFF differs every call.

    Reason: with no WB_TRUSTED_PROXY_CIDRS configured, an internet-facing
    uvicorn must refuse to honor XFF; otherwise any unauth caller can
    rotate the IP dimension of the bucket by setting
    ``X-Forwarded-For: 1.2.3.<random>`` per request, defeating B4."""
    monkeypatch.setattr(api_main.settings, "wb_trusted_proxy_cidrs", "")
    api_main._parse_trusted_proxies.cache_clear()
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    last = None
    for i in range(6):
        files, data = _multipart(user_input="go-{}".format(i))
        last = client.post(
            "/api/workflows/build",
            files=files,
            data=data,
            headers={
                **_AUTH,
                "X-Forwarded-For": "1.2.3.{}".format(i + 1),  # rotates every call
            },
        )
    assert last is not None
    assert last.status_code == 429, (
        "untrusted peer was allowed to rotate the IP bucket via forged XFF; "
        "last response was {}".format(last.status_code)
    )


def test_build_error_redacts_secrets_in_provider_exception(client, monkeypatch):
    """If an upstream exception's str(e) wraps a Bearer token / provider
    key, /deploy-status must not echo it back to the caller.

    Reason (post-MR-#38 hardening): str(e) is persisted to job.error and
    returned via /deploy-status. Without redaction, a provider library
    that includes ``Authorization: Bearer <token>`` or ``sk-ant-…`` in
    its exception message would leak that secret to whoever holds the
    same api_key_hash."""
    _install_fake_enhancer(monkeypatch)

    class _RaisingPlanner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def create_plan(self, **_kwargs):
            raise RuntimeError(
                "upstream 500: Authorization: Bearer sk-ant-leakedABCDEFGHIJKLMNOP123"
            )

    monkeypatch.setattr(build_pipeline_module, "WorkflowPlanner", _RaisingPlanner)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 202
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    err = final["error"] or ""
    # Phase prefix is now consistent with /run-and-deploy.
    assert err.startswith("phase=planning:"), (
        "error must carry phase= prefix for parser parity; got {!r}".format(err)
    )
    # No raw Bearer token, no raw sk-ant- key.
    assert "sk-ant-leakedABCDEFGHIJKLMNOP123" not in err
    assert "Bearer sk-ant-" not in err
    # Redaction sentinel is present so the caller knows something was
    # stripped (rather than the whole error being silently dropped).
    assert "***REDACTED***" in err
