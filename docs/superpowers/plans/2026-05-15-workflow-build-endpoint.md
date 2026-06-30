# `POST /api/workflows/build` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One-shot multipart endpoint that takes a workflow description + files + output example + user input, runs Enhance → Plan → Upload → Execute → Deploy server-side, and exposes progress via the existing `/deploy-status` polling endpoint.

**Architecture:** New endpoint in `api/main.py` pre-allocates a `workflow_id`, persists a `DeployJob` with `phase="enhancing"`, and spawns a single `asyncio.create_task` that runs `run_build_pipeline()`. The post-execution body of the existing `_run_and_deploy_background` is factored into a shared `execute_and_register()` helper so both endpoints converge after their respective set-up phases. `DeployJob` and `DeployJobStatusResponse` gain additive progress fields (`phase`, `enhancement_questions`, `enhancement_warnings`, `files_uploaded`, `files_total`, `plan_total_cells`) — existing callers see a strict superset.

**Tech Stack:** FastAPI multipart, Pydantic v2, asyncio, existing `WorkflowEnhancer` / `WorkflowPlanner` / `CellExecutor` / `web_gateway` / `mcp_gateway` / `ParadigmClient` / `deploy_job_store`, pytest with `fastapi.testclient.TestClient` and monkeypatch.

**Reference spec:** `docs/superpowers/specs/2026-05-15-workflow-build-endpoint-design.md`

---

## File Structure

**New files:**
- `api/workflow/build_pipeline.py` — `InMemoryFile` dataclass, `build_output_example_string()`, `run_build_pipeline()`, and the shared `execute_and_register()` helper extracted from `_run_and_deploy_background`.
- `tests/test_unit_build_pipeline.py` — unit tests for `build_output_example_string()` (pure function) and pipeline phase transitions with stubbed dependencies.
- `tests/test_build_api.py` — HTTP integration tests against `POST /api/workflows/build` using `TestClient` + monkey-patched executor / gateways / paradigm client (mirrors `test_run_and_deploy_api.py`).

**Modified files:**
- `api/workflow/deploy_jobs.py` — extend `DeployJob` with new fields (additive defaults).
- `api/models.py` — extend `DeployJobStatusResponse` and add `BuildAck`.
- `api/main.py` — add `POST /api/workflows/build` route; refactor `_run_and_deploy_background` to delegate to `execute_and_register()`; extend `get_deploy_status` to surface new fields.

Each task below produces a self-contained commit. Order matters: data-model additions land first so downstream code has stable shapes to refer to.

---

## Task 1: Extend `DeployJob` with progress fields

**Files:**
- Modify: `api/workflow/deploy_jobs.py:31-62`
- Test: `tests/test_unit_deploy_jobs.py` (extend existing — file already exists)

- [ ] **Step 1.1: Read existing test file to find the right anchor**

Run: `grep -n 'def test_' tests/test_unit_deploy_jobs.py` and read enough of the file to understand its style and pytestmark.

- [ ] **Step 1.2: Write failing tests for the new fields**

Append to `tests/test_unit_deploy_jobs.py`:

```python
def test_deploy_job_new_fields_default_values():
    """Additive fields default to non-None scalars so /deploy-status can serialize them
    without conditional logic, and existing /run-and-deploy jobs don't change shape.
    """
    job = DeployJob(
        workflow_id="wf-1",
        status="running",
        started_at=0.0,
        user_input="hi",
    )
    assert job.phase == "running"
    assert job.enhancement_questions == []
    assert job.enhancement_warnings == []
    assert job.files_uploaded == 0
    assert job.files_total == 0
    assert job.plan_total_cells == 0


def test_deploy_job_new_fields_roundtrip_through_asdict():
    """``deploy_job_store.save`` uses ``asdict`` then ``json.dumps`` to push to Redis;
    the new fields must survive that round-trip or the Redis mirror diverges from memory.
    """
    import json
    from dataclasses import asdict

    job = DeployJob(
        workflow_id="wf-1",
        status="running",
        started_at=0.0,
        user_input="hi",
        phase="planning",
        enhancement_questions=["who?"],
        enhancement_warnings=["watch out"],
        files_uploaded=2,
        files_total=3,
        plan_total_cells=5,
    )
    blob = json.dumps(asdict(job))
    restored = DeployJob(**json.loads(blob))
    assert restored.phase == "planning"
    assert restored.enhancement_questions == ["who?"]
    assert restored.enhancement_warnings == ["watch out"]
    assert restored.files_uploaded == 2
    assert restored.files_total == 3
    assert restored.plan_total_cells == 5
```

- [ ] **Step 1.3: Run tests to verify they fail**

Run: `pytest tests/test_unit_deploy_jobs.py::test_deploy_job_new_fields_default_values tests/test_unit_deploy_jobs.py::test_deploy_job_new_fields_roundtrip_through_asdict -v`

Expected: FAIL with `TypeError` (unexpected keyword argument) or `AttributeError` on `.phase`.

- [ ] **Step 1.4: Add the new fields to `DeployJob`**

Edit `api/workflow/deploy_jobs.py`. After the existing `mcp_tool_name: Optional[str] = None` line in the `@dataclass class DeployJob:` block, insert:

```python
    # ------------------------------------------------------------------
    # /workflows/build pipeline fields (additive — /run-and-deploy callers
    # leave these at defaults).
    # ------------------------------------------------------------------
    phase: str = "running"
    enhancement_questions: List[str] = field(default_factory=list)
    enhancement_warnings: List[str] = field(default_factory=list)
    files_uploaded: int = 0
    files_total: int = 0
    plan_total_cells: int = 0
```

`List` and `field` are already imported at the top of the file.

- [ ] **Step 1.5: Run tests to verify they pass**

Run: `pytest tests/test_unit_deploy_jobs.py -v`

Expected: PASS on all tests (new + existing).

- [ ] **Step 1.6: Commit**

```bash
git add api/workflow/deploy_jobs.py tests/test_unit_deploy_jobs.py
git commit -m "$(cat <<'EOF'
feat(deploy-jobs): add progress fields for /workflows/build pipeline

DeployJob gains phase, enhancement_questions, enhancement_warnings,
files_uploaded, files_total, plan_total_cells. All additive with safe
defaults so existing /run-and-deploy callers see no shape change.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 2: Add `BuildAck` and extend `DeployJobStatusResponse` in `api/models.py`

**Files:**
- Modify: `api/models.py:336-366`
- Test: `tests/test_unit_models.py` (extend existing)

- [ ] **Step 2.1: Write failing test for new model fields**

Append to `tests/test_unit_models.py`:

```python
def test_build_ack_serializes_required_fields():
    """The 202 ack must carry exactly the fields external callers poll on:
    workflow_id, status, phase, started_at, status_url. Missing any breaks
    the synthwf trigger flow silently.
    """
    from api.models import BuildAck

    ack = BuildAck(
        workflow_id="wf-1",
        status="running",
        phase="enhancing",
        started_at="2026-05-15T14:23:01.482Z",
        status_url="/api/workflows/wf-1/deploy-status",
    )
    data = ack.model_dump()
    assert data["workflow_id"] == "wf-1"
    assert data["status"] == "running"
    assert data["phase"] == "enhancing"
    assert data["status_url"] == "/api/workflows/wf-1/deploy-status"


def test_deploy_status_response_new_fields_have_safe_defaults():
    """/deploy-status must remain a strict superset for /run-and-deploy callers:
    new fields default in a way that existing JSON shape is unchanged.
    """
    from api.models import DeployJobStatusResponse

    resp = DeployJobStatusResponse(
        workflow_id="wf-1",
        status="running",
        started_at="2026-05-15T14:23:01.482Z",
    )
    data = resp.model_dump()
    assert data["phase"] == "running"
    assert data["enhancement_questions"] == []
    assert data["enhancement_warnings"] == []
    assert data["files_uploaded"] == 0
    assert data["files_total"] == 0
    assert data["plan_total_cells"] == 0
```

- [ ] **Step 2.2: Run tests to verify they fail**

Run: `pytest tests/test_unit_models.py::test_build_ack_serializes_required_fields tests/test_unit_models.py::test_deploy_status_response_new_fields_have_safe_defaults -v`

Expected: FAIL — `BuildAck` doesn't exist, `DeployJobStatusResponse` lacks the new fields.

- [ ] **Step 2.3: Add `BuildAck` to `api/models.py`**

Find the `RunAndDeployAck` class (around line 336). Immediately after it, insert:

```python
class BuildAck(BaseModel):
    """202 ack from ``POST /api/workflows/build``.

    Same shape as :class:`RunAndDeployAck` plus a ``phase`` field. External
    callers (e.g. synthetic-workflow.lighton.ai) poll ``status_url`` until
    ``status`` reaches a terminal state.
    """
    workflow_id: str = Field(..., description="ID of the workflow being built (pre-allocated)")
    status: Literal["running", "completed", "failed"] = Field(
        ..., description='Current job status; usually "running"'
    )
    phase: Literal[
        "enhancing", "planning", "uploading_files",
        "executing", "deploying", "completed", "failed",
    ] = Field(..., description="Pipeline phase the job is in")
    started_at: str = Field(..., description="ISO8601 UTC timestamp the job was queued")
    status_url: str = Field(..., description="Relative URL to poll for completion")
```

- [ ] **Step 2.4: Extend `DeployJobStatusResponse` with the new fields**

In the same file find `class DeployJobStatusResponse(BaseModel):`. Append these fields **after** the existing `mcp_tool_name` field and **before** the class ends:

```python
    # ------------------------------------------------------------------
    # /workflows/build pipeline fields (additive — /run-and-deploy callers
    # leave these at defaults so existing JSON shape is unchanged).
    # ------------------------------------------------------------------
    phase: str = Field(
        default="running",
        description=(
            'Pipeline phase: "enhancing" | "planning" | "uploading_files" '
            '| "executing" | "deploying" | "completed" | "failed". '
            'Always "running" for legacy /run-and-deploy jobs that predate this field.'
        ),
    )
    enhancement_questions: List[str] = Field(
        default_factory=list,
        description="Advisory questions raised by the enhancer; never blocks.",
    )
    enhancement_warnings: List[str] = Field(
        default_factory=list,
        description="Warnings raised by the enhancer; blocks the build unless force=true.",
    )
    files_uploaded: int = Field(
        default=0, description="Runtime files uploaded to Paradigm so far"
    )
    files_total: int = Field(default=0, description="Total runtime files to upload")
    plan_total_cells: int = Field(
        default=0,
        description="Number of cells the planner produced (mirrors total_cells once planning completes)",
    )
```

- [ ] **Step 2.5: Run tests to verify they pass**

Run: `pytest tests/test_unit_models.py -v`

Expected: PASS.

- [ ] **Step 2.6: Commit**

```bash
git add api/models.py tests/test_unit_models.py
git commit -m "$(cat <<'EOF'
feat(models): add BuildAck and extend DeployJobStatusResponse

BuildAck is the 202 response for POST /api/workflows/build (workflow_id,
status, phase, started_at, status_url). DeployJobStatusResponse gains
additive progress fields (phase, enhancement_questions, enhancement_warnings,
files_uploaded, files_total, plan_total_cells) so /deploy-status remains a
strict superset for existing /run-and-deploy callers.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 3: Create `build_output_example_string()` helper and `InMemoryFile`

**Files:**
- Create: `api/workflow/build_pipeline.py`
- Create: `tests/test_unit_build_pipeline.py`

- [ ] **Step 3.1: Write failing tests**

Create `tests/test_unit_build_pipeline.py`:

```python
"""Unit tests for api/workflow/build_pipeline.py.

These tests pin down the format of the synthesized output_example string
because the enhancer, planner, and evaluator prompts all consume it as-is.
A drift here means the LLM sees a different example than the WB UI sends
for the same inputs — silent prompt-injection-equivalent bugs.
"""

from __future__ import annotations

import pytest

from api.workflow.build_pipeline import (
    InMemoryFile,
    build_output_example_string,
)

pytestmark = pytest.mark.unit


def test_build_output_example_returns_none_when_everything_empty():
    """All-empty inputs must yield None so the planner doesn't receive an
    "OUTPUT EXAMPLE 1:" header pointing at literally nothing."""
    assert build_output_example_string(text="", extracted_files=[]) is None
    assert build_output_example_string(text="   ", extracted_files=[]) is None


def test_build_output_example_text_only():
    """Text-only mirrors the index.html buildOutputExampleString() output for
    a single card with text and zero files."""
    result = build_output_example_string(
        text="A bulleted list of compliance violations.",
        extracted_files=[],
    )
    assert result == "OUTPUT EXAMPLE 1:\nA bulleted list of compliance violations."


def test_build_output_example_files_only():
    """Files-only mirrors the index.html output for a single card with no
    text and one extracted file."""
    result = build_output_example_string(
        text="",
        extracted_files=[("invoice.pdf", "INVOICE 4242\nDue: 2026-05-30")],
    )
    expected = (
        "OUTPUT EXAMPLE 1:\n"
        "--- From file: invoice.pdf ---\n"
        "INVOICE 4242\nDue: 2026-05-30"
    )
    assert result == expected


def test_build_output_example_text_and_multiple_files():
    """Mixed text + files joined by blank lines, files prefixed with the
    '--- From file: <name> ---' marker exactly as the frontend produces."""
    result = build_output_example_string(
        text="Format: markdown table",
        extracted_files=[
            ("a.pdf", "alpha content"),
            ("b.pdf", "beta content"),
        ],
    )
    expected = (
        "OUTPUT EXAMPLE 1:\n"
        "Format: markdown table\n\n"
        "--- From file: a.pdf ---\n"
        "alpha content\n\n"
        "--- From file: b.pdf ---\n"
        "beta content"
    )
    assert result == expected


def test_build_output_example_skips_empty_file_extractions():
    """If a file's chunk-extraction returned an empty string, it must not
    leak an orphan '--- From file: x ---' header into the prompt."""
    result = build_output_example_string(
        text="Header only",
        extracted_files=[
            ("good.pdf", "real content"),
            ("scanned.pdf", ""),
            ("blank.pdf", "   "),
        ],
    )
    expected = (
        "OUTPUT EXAMPLE 1:\n"
        "Header only\n\n"
        "--- From file: good.pdf ---\n"
        "real content"
    )
    assert result == expected


def test_in_memory_file_holds_bytes_and_name():
    """InMemoryFile is the boundary between the multipart request (where
    UploadFile is alive) and the background task. The dataclass just needs
    to keep the bytes and filename together."""
    f = InMemoryFile(filename="x.pdf", content=b"\x00\x01\x02")
    assert f.filename == "x.pdf"
    assert f.content == b"\x00\x01\x02"
```

- [ ] **Step 3.2: Run tests to verify they fail**

Run: `pytest tests/test_unit_build_pipeline.py -v`

Expected: FAIL with `ModuleNotFoundError: No module named 'api.workflow.build_pipeline'`.

- [ ] **Step 3.3: Create `api/workflow/build_pipeline.py` with the helper and dataclass**

```python
"""End-to-end orchestration for ``POST /api/workflows/build``.

Pipeline phases: enhancing → planning → uploading_files → executing → deploying.
Each phase persists state via :data:`deploy_job_store` so the external poller
sees forward progress. The post-execution body (cell execution + gateway
registration) is shared with ``/run-and-deploy`` via :func:`execute_and_register`.

See ``docs/superpowers/specs/2026-05-15-workflow-build-endpoint-design.md``
for the contract and rationale.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence, Tuple


@dataclass
class InMemoryFile:
    """Buffered file content + name handed off from the multipart request.

    Multipart ``UploadFile`` instances close when the response is sent, so
    the endpoint reads each one's bytes once and packages them into this
    dataclass before spawning the background task.
    """
    filename: str
    content: bytes


def build_output_example_string(
    *,
    text: str,
    extracted_files: Sequence[Tuple[str, str]],
) -> str | None:
    """Produce the combined output_example string fed to enhancer/planner/evaluator.

    Mirrors ``buildOutputExampleString()`` in ``index.html`` exactly so the
    LLM sees the same example shape regardless of which client (UI vs.
    /workflows/build) submitted the workflow.

    Returns ``None`` when neither text nor any file produced content — in that
    case the caller passes ``output_example=None`` to the enhancer/planner
    rather than an empty "OUTPUT EXAMPLE 1:" header.

    Args:
        text: Free-form user-provided text portion of the output example.
        extracted_files: List of (filename, extracted_text) tuples. Files whose
            extracted_text is empty or whitespace-only are skipped.
    """
    parts: List[str] = []

    stripped_text = text.strip() if text else ""
    if stripped_text:
        parts.append(stripped_text)

    for filename, extracted in extracted_files:
        if extracted and extracted.strip():
            parts.append(
                "--- From file: {} ---\n{}".format(filename, extracted.strip())
            )

    if not parts:
        return None

    return "OUTPUT EXAMPLE 1:\n" + "\n\n".join(parts)
```

- [ ] **Step 3.4: Run tests to verify they pass**

Run: `pytest tests/test_unit_build_pipeline.py -v`

Expected: PASS on all six tests.

- [ ] **Step 3.5: Commit**

```bash
git add api/workflow/build_pipeline.py tests/test_unit_build_pipeline.py
git commit -m "$(cat <<'EOF'
feat(build-pipeline): add InMemoryFile + build_output_example_string

build_output_example_string mirrors index.html buildOutputExampleString()
exactly so /workflows/build feeds the LLM the same prompt shape the WB UI
does. Empty-extraction files are skipped to avoid orphan '--- From file: x ---'
headers leaking into prompts.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 4: Extract `execute_and_register()` from `_run_and_deploy_background`

**Files:**
- Modify: `api/workflow/build_pipeline.py` (append helper)
- Modify: `api/main.py:1226-1384` (refactor `_run_and_deploy_background` to delegate)
- Test: `tests/test_run_and_deploy_api.py` (existing tests must still pass — no new tests needed; we'll add build-pipeline tests in Task 5)

- [ ] **Step 4.1: Add `execute_and_register()` to `api/workflow/build_pipeline.py`**

Append to `api/workflow/build_pipeline.py`:

```python
import functools
import logging
import time
from typing import Any, Dict, List, Optional

from ..models import AgentDiscoveryResponse, AttachedFileRef

logger = logging.getLogger(__name__)


async def execute_and_register(
    *,
    job,                                            # DeployJob (avoid circular import)
    workflow_id: str,
    user_input: str,
    attached_file_ids: List[int],
    api_key: str,
    agent_id: Optional[int],
    cached_tools: Optional[AgentDiscoveryResponse],
    paradigm_tools_hash: Optional[str],
    attached_files: Optional[List[AttachedFileRef]],
    loaded_saved_workflow_id: Optional[str],
    autosave_disabled: bool,
    public_base: str,
    public_origin: str,
) -> None:
    """Drive cell execution and register both gateways.

    Mutates ``job`` in place across phase transitions; the caller saves
    before+after via ``deploy_job_store.save(job)``. Raises on cell failure
    or gateway-register failure so the caller's try/except can translate
    the escape to ``job.status = "failed"``.

    Shared by ``/run-and-deploy`` (called after the trigger has stored a
    fresh job) and ``/workflows/build`` (called after enhance + plan +
    upload have populated the workflow + job).
    """
    # Lazy imports to avoid a circular dependency with api/main.py
    # (main.py imports this module to define /run-and-deploy and
    # /workflows/build, but the helper needs main._autosave_workflow).
    from .core.executor import workflow_executor
    from .cell.executor import CellExecutor
    from .models import CellStatus
    from .mcp_gateway import mcp_gateway
    from .web_gateway import web_gateway
    from .deploy_jobs import deploy_job_store

    workflow = workflow_executor.get_workflow(workflow_id)
    plan = workflow_executor.get_workflow_plan(workflow_id)
    if not workflow or not plan:
        raise RuntimeError(
            "Workflow or plan disappeared between trigger and background start"
        )

    # ------------------------------------------------------------------
    # [executing]
    # ------------------------------------------------------------------
    job.phase = "executing"
    deploy_job_store.save(job)

    is_parallel = plan.is_parallel_workflow()
    executor = CellExecutor(
        paradigm_api_key=api_key,
        agent_id=agent_id,
        available_tools=cached_tools,
    )

    logger.info(
        "[execute_and_register] %s: starting %s execution (%d cells)",
        workflow_id,
        "parallel" if is_parallel else "stepwise",
        len(plan.cells),
    )

    gen = (
        executor.execute_workflow_parallel(
            plan=plan,
            user_input=user_input,
            attached_file_ids=attached_file_ids or None,
            workflow_description=workflow.description,
        )
        if is_parallel
        else executor.execute_workflow_stepwise(
            plan=plan,
            user_input=user_input,
            attached_file_ids=attached_file_ids or None,
            workflow_description=workflow.description,
        )
    )

    async for event in gen:
        etype = event.get("type")
        job.last_event_type = etype
        if etype == "cell_completed":
            job.cells_completed += 1
        if etype == "workflow_failed":
            raise RuntimeError(
                event.get("error") or "Executor emitted workflow_failed event"
            )
        deploy_job_store.save(job)

    # Defensive: stepwise/parallel can return without an explicit workflow_failed
    # when retries are exhausted. Require every cell COMPLETED before deploying.
    non_completed = [c.id for c in plan.cells if c.status != CellStatus.COMPLETED]
    if non_completed:
        raise RuntimeError(
            "Cells did not reach COMPLETED state: {}".format(non_completed)
        )

    # Snapshot baseline for optimizer / ZIP download — best-effort.
    try:
        plan.baseline_user_input = user_input
        plan.baseline_attached_file_ids = list(attached_file_ids)
        workflow_executor.store_workflow_plan_baseline(workflow_id, plan)
    except Exception as snapshot_err:
        logger.warning(
            "[execute_and_register] %s: baseline snapshot failed: %s",
            workflow_id,
            snapshot_err,
        )

    # Autosave hook (gated). Resolved lazily so we don't cycle-import main.py.
    if not autosave_disabled:
        from ..main import _autosave_workflow
        _autosave_workflow(
            workflow_id=workflow_id,
            loaded_saved_workflow_id=loaded_saved_workflow_id,
            attached_files=attached_files,
            fallback_attached_file_ids=attached_file_ids,
            paradigm_tools_hash=paradigm_tools_hash,
        )

    # ------------------------------------------------------------------
    # [deploying]
    # ------------------------------------------------------------------
    job.phase = "deploying"
    deploy_job_store.save(job)

    web_reg = await web_gateway.register(workflow_id)
    mcp_reg = mcp_gateway.register(workflow_id)

    job.web_url = "{origin}/app/{wid}/?token={tok}".format(
        origin=public_origin, wid=workflow_id, tok=web_reg.access_token
    )
    job.web_url_no_token = "{origin}/app/{wid}/".format(
        origin=public_origin, wid=workflow_id
    )
    job.web_access_token = web_reg.access_token
    job.web_workflow_name = web_reg.workflow_name
    job.web_workflow_description = web_reg.workflow_description
    job.mcp_url = "{base}/mcp/{wid}".format(base=public_base, wid=workflow_id)
    job.mcp_bearer_token = mcp_reg.bearer_token
    job.mcp_tool_name = mcp_reg.tool_name

    job.status = "completed"
    job.phase = "completed"
    job.completed_at = time.time()
    deploy_job_store.save(job)

    logger.info(
        "[execute_and_register] %s: completed in %.1fs (web=%s mcp=%s)",
        workflow_id,
        (job.completed_at or 0) - job.started_at,
        job.web_url_no_token,
        job.mcp_url,
    )
```

- [ ] **Step 4.2: Refactor `_run_and_deploy_background` to delegate**

Edit `api/main.py`. Replace the body of `_run_and_deploy_background` (lines 1226-1384 — find it via `grep -n 'async def _run_and_deploy_background' api/main.py`) so that the function becomes:

```python
async def _run_and_deploy_background(
    *,
    workflow_id: str,
    user_input: str,
    attached_file_ids: List[int],
    api_key: str,
    agent_id: Optional[int],
    cached_tools: Optional[AgentDiscoveryResponse],
    paradigm_tools_hash: Optional[str],
    attached_files: Optional[List[AttachedFileRef]],
    loaded_saved_workflow_id: Optional[str],
    autosave_disabled: bool,
    public_base: str,
    public_origin: str,
) -> None:
    """Drive the workflow stepwise/parallel to completion, then register both gateways.

    Thin wrapper around :func:`api.workflow.build_pipeline.execute_and_register`
    so /run-and-deploy and /workflows/build share one execution path. Runs
    detached from the request that triggered it so the caller can drop the
    HTTP connection.
    """
    from .workflow.build_pipeline import execute_and_register

    job = deploy_job_store.get(workflow_id)
    if not job:
        logger.error(
            "run-and-deploy background: no job state for %s — writing failed marker",
            workflow_id,
        )
        deploy_job_store.save(
            DeployJob(
                workflow_id=workflow_id,
                status="failed",
                started_at=time.time(),
                user_input=user_input,
                attached_file_ids=list(attached_file_ids),
                completed_at=time.time(),
                error="Job state lost between trigger and background-task start",
            )
        )
        return

    try:
        await execute_and_register(
            job=job,
            workflow_id=workflow_id,
            user_input=user_input,
            attached_file_ids=list(attached_file_ids),
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            attached_files=attached_files,
            loaded_saved_workflow_id=loaded_saved_workflow_id,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )
    except Exception as e:
        logger.exception("[run-and-deploy] %s: failed", workflow_id)
        job.status = "failed"
        job.phase = "failed"
        job.error = str(e)
        job.completed_at = time.time()
        deploy_job_store.save(job)
```

- [ ] **Step 4.3: Run the existing run-and-deploy test suite to verify no regression**

Run: `pytest tests/test_run_and_deploy_api.py -v`

Expected: ALL existing tests PASS (the refactor must be observably identical for /run-and-deploy callers — the new `phase` field is populated but not asserted by these tests).

Run also: `pytest tests/test_unit_build_pipeline.py tests/test_unit_deploy_jobs.py tests/test_unit_models.py -v`
Expected: PASS.

- [ ] **Step 4.4: Commit**

```bash
git add api/main.py api/workflow/build_pipeline.py
git commit -m "$(cat <<'EOF'
refactor: extract execute_and_register() from _run_and_deploy_background

Lift the cell-execution + gateway-registration body into a shared helper in
api/workflow/build_pipeline.py so /run-and-deploy and the upcoming
/workflows/build endpoint converge on one execution path. /run-and-deploy
becomes a thin wrapper that delegates to the helper, preserving its
job-state-lost guard and try/except finalizer.

The helper also writes job.phase as it transitions (executing → deploying →
completed), filling in the new DeployJob.phase field on existing
/run-and-deploy jobs as a free side effect.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 5: Implement `run_build_pipeline()` orchestration

**Files:**
- Modify: `api/workflow/build_pipeline.py` (append orchestration)
- Test: `tests/test_unit_build_pipeline.py` (add pipeline tests)

- [ ] **Step 5.1: Write failing tests for pipeline phase transitions**

Append to `tests/test_unit_build_pipeline.py`:

```python
import asyncio
from typing import Any, AsyncGenerator, Dict, List, Optional
from unittest.mock import MagicMock


@pytest.fixture
def reset_state(monkeypatch):
    """Wipe the deploy job store + workflow executor between pipeline tests."""
    from api.workflow import deploy_jobs as deploy_jobs_module
    from api.workflow.core.executor import workflow_executor

    monkeypatch.setattr(deploy_jobs_module, "redis_client", None)
    deploy_jobs_module.deploy_job_store._jobs.clear()
    workflow_executor.workflows.clear()
    workflow_executor.workflow_plans.clear()
    yield


def _seed_job(workflow_id: str, *, user_input: str = "go") -> None:
    from api.workflow.deploy_jobs import DeployJob, deploy_job_store
    import time as _time
    deploy_job_store.save(
        DeployJob(
            workflow_id=workflow_id,
            status="running",
            started_at=_time.time(),
            user_input=user_input,
            phase="enhancing",
        )
    )


def _fake_enhancer(*, questions=None, warnings=None, enhanced="ENHANCED: do stuff"):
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

    return _FakeEnhancer


def _fake_planner_class(*, num_cells: int = 2):
    from api.workflow.models import WorkflowCell, WorkflowPlan

    class _FakePlanner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def create_plan(self, *, description, context=None, output_example=None, available_tools=None):
            cells = [
                WorkflowCell(
                    id="cell-{}".format(i),
                    workflow_id="",
                    step_number=i + 1,
                    name="c{}".format(i),
                )
                for i in range(num_cells)
            ]
            return WorkflowPlan(id="plan-1", workflow_id="", cells=cells, title="Test")

    return _FakePlanner


class _FakeParadigmClient:
    """Records calls so tests assert which files got uploaded."""
    uploads: List[Dict[str, Any]] = []
    chunks_responses: Dict[int, Dict[str, Any]] = {}

    def __init__(self, *, api_key, **_kwargs):
        self.api_key = api_key

    async def upload_file(self, *, file_content, filename, wait_for_embedding=False, **_kwargs):
        fid = len(_FakeParadigmClient.uploads) + 1
        _FakeParadigmClient.uploads.append({"id": fid, "filename": filename, "bytes": len(file_content)})
        return {"id": fid, "filename": filename, "bytes": len(file_content), "status": "embedded"}

    async def get_file_chunks(self, file_id):
        return _FakeParadigmClient.chunks_responses.get(
            file_id, {"chunks": [{"text": "extracted-{}".format(file_id)}]}
        )

    async def close(self):
        pass


def _install_pipeline_stubs(monkeypatch, *, enhancer_factory, planner_factory):
    """Patch every external dependency the pipeline reaches into."""
    from api.workflow import build_pipeline

    monkeypatch.setattr(build_pipeline, "WorkflowEnhancer", enhancer_factory)
    monkeypatch.setattr(build_pipeline, "WorkflowPlanner", planner_factory)

    _FakeParadigmClient.uploads = []
    _FakeParadigmClient.chunks_responses = {}
    monkeypatch.setattr(build_pipeline, "ParadigmClient", _FakeParadigmClient)

    # execute_and_register is exercised end-to-end via the HTTP suite in
    # tests/test_build_api.py; here we stub it out so the unit-level pipeline
    # test focuses on enhance/plan/upload phases.
    async def _noop_execute_and_register(*, job, **_kwargs):
        job.phase = "completed"
        job.status = "completed"
        from api.workflow.deploy_jobs import deploy_job_store
        deploy_job_store.save(job)

    monkeypatch.setattr(build_pipeline, "execute_and_register", _noop_execute_and_register)


async def _run(coro):
    """Run a coroutine in a fresh loop — pytest-asyncio not assumed installed."""
    return await coro


def test_run_build_pipeline_happy_path(reset_state, monkeypatch):
    """All five phases run in order and the job lands in completed.

    Reason: pins the contract that external callers polling /deploy-status see
    phase transitions enhance → plan → upload → execute → deploy → completed.
    """
    from api.workflow.build_pipeline import (
        InMemoryFile,
        run_build_pipeline,
    )
    from api.workflow.deploy_jobs import deploy_job_store

    _install_pipeline_stubs(
        monkeypatch,
        enhancer_factory=_fake_enhancer(),
        planner_factory=_fake_planner_class(num_cells=3),
    )
    _seed_job("wf-build-1")

    asyncio.run(
        run_build_pipeline(
            workflow_id="wf-build-1",
            description="Build me a workflow that does X",
            user_input="hello",
            runtime_files=[InMemoryFile(filename="a.pdf", content=b"AA")],
            output_example_text="",
            output_example_files=[],
            force=False,
            api_key="test-key",
            agent_id=None,
            cached_tools=None,
            paradigm_tools_hash=None,
            autosave_disabled=True,
            public_base="https://wb.test",
            public_origin="https://wb.test",
        )
    )

    job = deploy_job_store.get("wf-build-1")
    assert job is not None
    assert job.status == "completed"
    assert job.phase == "completed"
    assert job.plan_total_cells == 3
    assert job.total_cells == 3
    assert job.files_total == 1
    assert job.files_uploaded == 1
    assert _FakeParadigmClient.uploads[0]["filename"] == "a.pdf"


def test_run_build_pipeline_blocks_on_warnings_without_force(reset_state, monkeypatch):
    """Warnings without force=true must abort in phase=enhancing.

    Reason: the spec's enhancer policy — warnings flag class-of-bug failures
    (missing tool, unreachable corpus) that would waste planner+executor time.
    """
    from api.workflow.build_pipeline import (
        InMemoryFile,
        run_build_pipeline,
    )
    from api.workflow.deploy_jobs import deploy_job_store

    _install_pipeline_stubs(
        monkeypatch,
        enhancer_factory=_fake_enhancer(warnings=["doc_search not available"]),
        planner_factory=_fake_planner_class(),
    )
    _seed_job("wf-warn-1")

    asyncio.run(
        run_build_pipeline(
            workflow_id="wf-warn-1",
            description="Build me a workflow that does X",
            user_input="hello",
            runtime_files=[],
            output_example_text="",
            output_example_files=[],
            force=False,
            api_key="test-key",
            agent_id=None,
            cached_tools=None,
            paradigm_tools_hash=None,
            autosave_disabled=True,
            public_base="https://wb.test",
            public_origin="https://wb.test",
        )
    )

    job = deploy_job_store.get("wf-warn-1")
    assert job is not None
    assert job.status == "failed"
    assert job.phase == "enhancing"
    assert job.enhancement_warnings == ["doc_search not available"]
    assert "force=true" in (job.error or "")


def test_run_build_pipeline_force_overrides_warnings(reset_state, monkeypatch):
    """force=true must let the pipeline proceed past warnings.

    Reason: escape hatch for callers who know they're past the warning's
    premise (e.g. they just added the tool). Without this, the warning gate
    is too sticky for legitimate automation.
    """
    from api.workflow.build_pipeline import (
        InMemoryFile,
        run_build_pipeline,
    )
    from api.workflow.deploy_jobs import deploy_job_store

    _install_pipeline_stubs(
        monkeypatch,
        enhancer_factory=_fake_enhancer(warnings=["still complaining"]),
        planner_factory=_fake_planner_class(),
    )
    _seed_job("wf-force-1")

    asyncio.run(
        run_build_pipeline(
            workflow_id="wf-force-1",
            description="Build me a workflow that does X",
            user_input="hello",
            runtime_files=[],
            output_example_text="",
            output_example_files=[],
            force=True,
            api_key="test-key",
            agent_id=None,
            cached_tools=None,
            paradigm_tools_hash=None,
            autosave_disabled=True,
            public_base="https://wb.test",
            public_origin="https://wb.test",
        )
    )

    job = deploy_job_store.get("wf-force-1")
    assert job is not None
    assert job.status == "completed"
    assert job.enhancement_warnings == ["still complaining"]


def test_run_build_pipeline_output_example_files_round_trip(reset_state, monkeypatch):
    """Output_example files upload + chunk-extract + concatenate into the prompt.

    Reason: the WB UI sends a pre-concatenated string; /workflows/build must
    reproduce the same prompt so the planner sees the same example shape.
    """
    from api.workflow import build_pipeline
    from api.workflow.build_pipeline import (
        InMemoryFile,
        run_build_pipeline,
    )
    from api.workflow.deploy_jobs import deploy_job_store

    # Capture what the planner is asked to plan against.
    captured = {}

    class _CapturingPlanner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def create_plan(self, *, description, context=None, output_example=None, available_tools=None):
            from api.workflow.models import WorkflowCell, WorkflowPlan
            captured["output_example"] = output_example
            captured["context"] = context
            cells = [WorkflowCell(id="c1", workflow_id="", step_number=1, name="x")]
            return WorkflowPlan(id="p", workflow_id="", cells=cells, title="t")

    _install_pipeline_stubs(
        monkeypatch,
        enhancer_factory=_fake_enhancer(),
        planner_factory=_CapturingPlanner,
    )
    _FakeParadigmClient.chunks_responses = {
        1: {"chunks": [{"text": "page-1 content"}, {"text": "page-2 content"}]},
    }
    _seed_job("wf-oe-1")

    asyncio.run(
        run_build_pipeline(
            workflow_id="wf-oe-1",
            description="Do the thing",
            user_input="please",
            runtime_files=[],
            output_example_text="Format: bullet list",
            output_example_files=[InMemoryFile(filename="sample.pdf", content=b"X")],
            force=False,
            api_key="test-key",
            agent_id=None,
            cached_tools=None,
            paradigm_tools_hash=None,
            autosave_disabled=True,
            public_base="https://wb.test",
            public_origin="https://wb.test",
        )
    )

    oe = captured["output_example"]
    assert oe is not None
    assert oe.startswith("OUTPUT EXAMPLE 1:")
    assert "Format: bullet list" in oe
    assert "--- From file: sample.pdf ---" in oe
    assert "page-1 content" in oe
    assert "page-2 content" in oe
```

- [ ] **Step 5.2: Run tests to verify they fail**

Run: `pytest tests/test_unit_build_pipeline.py -v -k pipeline`

Expected: FAIL — `run_build_pipeline` is not defined yet.

- [ ] **Step 5.3: Implement `run_build_pipeline()` plus a chunks-extraction helper**

Append to `api/workflow/build_pipeline.py`:

```python
import time as _time
from typing import Any as _Any, Dict as _Dict


def _extract_text_from_chunks(chunks_response: _Dict[str, _Any]) -> str:
    """Reproduce the chunks-to-text join used by index.html on /files/{id}/chunks.

    The Paradigm response shape is unstable across endpoints — accept the
    three forms the frontend handles: ``{chunks: [...]}``, ``{results: [...]}``,
    and a bare string. Each chunk's text comes from ``.text`` or ``.content``.
    """
    if isinstance(chunks_response, str):
        return chunks_response

    items = chunks_response.get("chunks")
    if not isinstance(items, list):
        items = chunks_response.get("results")
    if not isinstance(items, list):
        return ""

    pieces: List[str] = []
    for chunk in items:
        if isinstance(chunk, dict):
            piece = chunk.get("text") or chunk.get("content") or ""
            if piece:
                pieces.append(str(piece))
    return "\n".join(pieces)


# Module-level handles so tests can monkey-patch them on
# api.workflow.build_pipeline without touching the FastAPI route.
from .core.enhancer import WorkflowEnhancer                 # noqa: E402
from .cell.planner import WorkflowPlanner                    # noqa: E402
from ..paradigm_client import ParadigmClient                 # noqa: E402
from .deploy_jobs import deploy_job_store                    # noqa: E402
from ..config import settings as _settings                   # noqa: E402
from .fixtures import save_fixture as _save_fixture          # noqa: E402


async def run_build_pipeline(
    *,
    workflow_id: str,
    description: str,
    user_input: str,
    runtime_files: List[InMemoryFile],
    output_example_text: str,
    output_example_files: List[InMemoryFile],
    force: bool,
    api_key: str,
    agent_id: Optional[int],
    cached_tools: Optional["AgentDiscoveryResponse"],
    paradigm_tools_hash: Optional[str],
    autosave_disabled: bool,
    public_base: str,
    public_origin: str,
) -> None:
    """Orchestrate the end-to-end build (enhancing → planning → upload → execute → deploy).

    Each phase persists state via :data:`deploy_job_store` so external callers
    polling ``/deploy-status`` see forward progress. Failures land the job in
    ``status="failed"`` with ``phase`` reflecting the failure point and ``error``
    carrying a non-empty string.
    """
    from .core.executor import workflow_executor
    from .models import Workflow

    job = deploy_job_store.get(workflow_id)
    if not job:
        logger.error(
            "[build] %s: no job state at background start — writing failed marker",
            workflow_id,
        )
        from .deploy_jobs import DeployJob
        deploy_job_store.save(
            DeployJob(
                workflow_id=workflow_id,
                status="failed",
                phase="failed",
                started_at=_time.time(),
                user_input=user_input,
                completed_at=_time.time(),
                error="Job state lost between trigger and background-task start",
            )
        )
        return

    try:
        # --------------------------------------------------------------
        # [enhancing] — output-example files extracted first, then enhance.
        # --------------------------------------------------------------
        job.phase = "enhancing"
        deploy_job_store.save(job)

        extracted_files: List[Tuple[str, str]] = []
        if output_example_files:
            oe_client = ParadigmClient(api_key=api_key)
            try:
                for f in output_example_files:
                    upload = await oe_client.upload_file(
                        file_content=f.content,
                        filename=f.filename,
                        wait_for_embedding=True,
                    )
                    fid = upload.get("id") or upload.get("file_id")
                    chunks = await oe_client.get_file_chunks(int(fid))
                    extracted_files.append((f.filename, _extract_text_from_chunks(chunks)))
            finally:
                await oe_client.close()

        output_example = build_output_example_string(
            text=output_example_text,
            extracted_files=extracted_files,
        )

        enhancer = WorkflowEnhancer()
        enhance_result = await enhancer.enhance_workflow_description(
            description,
            output_example=output_example,
            available_tools=cached_tools,
        )
        job.enhancement_questions = list(enhance_result.get("questions") or [])
        job.enhancement_warnings = list(enhance_result.get("warnings") or [])
        deploy_job_store.save(job)

        if job.enhancement_warnings and not force:
            raise RuntimeError(
                "Enhancer flagged warnings — pass force=true to override: {}".format(
                    "; ".join(job.enhancement_warnings)
                )
            )

        enhanced_description = enhance_result["enhanced_description"]

        # --------------------------------------------------------------
        # [planning]
        # --------------------------------------------------------------
        job.phase = "planning"
        deploy_job_store.save(job)

        workflow_context: _Dict[str, _Any] = {}
        if output_example:
            workflow_context["output_example"] = output_example

        planner = WorkflowPlanner()
        plan = await planner.create_plan(
            description=enhanced_description,
            context=workflow_context or None,
            output_example=output_example,
            available_tools=cached_tools,
        )

        if not plan.cells:
            raise RuntimeError("Planner produced an empty cell list")

        # Pick a workflow name. Planner-supplied title beats description-truncation.
        wf_name = (plan.title or "").strip()
        if not wf_name:
            desc = description.strip()
            for sep in (".", "\n", "!"):
                first = desc.split(sep)[0].strip()
                if len(first) < len(desc):
                    desc = first
                    break
            wf_name = desc[:60].rstrip(" .,;:!-")

        workflow = Workflow(
            id=workflow_id,
            name=wf_name,
            description=enhanced_description,
            status="ready",
            context=workflow_context or None,
        )
        plan.workflow_id = workflow.id
        for cell in plan.cells:
            cell.workflow_id = workflow.id

        workflow_executor.store_workflow(workflow)
        workflow_executor.store_workflow_plan(workflow.id, plan)

        job.plan_total_cells = len(plan.cells)
        job.total_cells = len(plan.cells)
        deploy_job_store.save(job)

        # --------------------------------------------------------------
        # [uploading_files] — runtime files
        # --------------------------------------------------------------
        job.phase = "uploading_files"
        job.files_total = len(runtime_files)
        deploy_job_store.save(job)

        attached_file_ids: List[int] = []
        if runtime_files:
            rt_client = ParadigmClient(api_key=api_key)
            try:
                for f in runtime_files:
                    upload = await rt_client.upload_file(
                        file_content=f.content,
                        filename=f.filename,
                        wait_for_embedding=True,
                    )
                    fid = upload.get("id") or upload.get("file_id")
                    if fid is None:
                        raise RuntimeError(
                            "Paradigm upload for {} returned no id".format(f.filename)
                        )
                    attached_file_ids.append(int(fid))
                    if not _settings.is_vercel:
                        try:
                            _save_fixture(int(fid), f.filename, f.content)
                        except Exception as fix_err:
                            logger.warning(
                                "Fixture capture failed for %s: %s", f.filename, fix_err
                            )
                    job.files_uploaded += 1
                    deploy_job_store.save(job)
            finally:
                await rt_client.close()

        # --------------------------------------------------------------
        # [executing] + [deploying] — shared with /run-and-deploy.
        # --------------------------------------------------------------
        await execute_and_register(
            job=job,
            workflow_id=workflow_id,
            user_input=user_input,
            attached_file_ids=attached_file_ids,
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            attached_files=None,                 # /build does not pass filenames; autosave falls back to IDs
            loaded_saved_workflow_id=None,        # /build always inserts (fresh workflow_id)
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )

    except Exception as e:
        logger.exception("[build] %s: failed in phase=%s", workflow_id, job.phase)
        job.status = "failed"
        # Leave job.phase set to whatever phase we were in when we crashed —
        # that's the signal the caller wants.
        job.error = str(e)
        job.completed_at = _time.time()
        deploy_job_store.save(job)
```

- [ ] **Step 5.4: Run tests to verify they pass**

Run: `pytest tests/test_unit_build_pipeline.py -v`

Expected: PASS on all tests (output-example helpers + pipeline tests).

Run also: `pytest tests/test_run_and_deploy_api.py tests/test_unit_deploy_jobs.py tests/test_unit_models.py -v`

Expected: ALL PASS — no regression.

- [ ] **Step 5.5: Commit**

```bash
git add api/workflow/build_pipeline.py tests/test_unit_build_pipeline.py
git commit -m "$(cat <<'EOF'
feat(build-pipeline): implement run_build_pipeline()

Five-phase orchestration enhancing → planning → uploading_files →
executing → deploying. Each phase persists state via deploy_job_store
so external callers polling /deploy-status see forward progress.

Warnings from the enhancer block the build unless force=true is passed;
questions are always advisory. Output-example files are uploaded to
Paradigm + chunk-extracted server-side and concatenated using the same
format index.html's buildOutputExampleString() produces.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 6: Add `POST /api/workflows/build` route and surface new fields in `/deploy-status`

**Files:**
- Modify: `api/main.py` (add route and extend `get_deploy_status` response)
- Modify: `api/main.py:19-50` (extend imports)

- [ ] **Step 6.1: Locate the imports block and add `BuildAck`**

Find the import block in `api/main.py` that imports from `.models` (around line 19-50). Add `BuildAck` to the list alphabetically near `AttachedFileRef`:

```python
from .models import (
    ...,
    BugReportRequest,
    BugReportResponse,
    BuildAck,
    CellBasedExecuteRequest,
    ...
)
```

- [ ] **Step 6.2: Extend `get_deploy_status` to surface new fields**

Find `async def get_deploy_status` (around line 1392) and replace the `return DeployJobStatusResponse(...)` block (lines 1419-1436 — find via `grep -n 'return DeployJobStatusResponse' api/main.py`) with:

```python
    return DeployJobStatusResponse(
        workflow_id=job.workflow_id,
        status=job.status,
        started_at=_iso_utc(job.started_at),
        completed_at=_iso_utc(job.completed_at) if job.completed_at else None,
        cells_completed=job.cells_completed,
        total_cells=job.total_cells,
        last_event_type=job.last_event_type,
        error=job.error,
        web_url=job.web_url,
        web_url_no_token=job.web_url_no_token,
        web_access_token=job.web_access_token,
        web_workflow_name=job.web_workflow_name,
        web_workflow_description=job.web_workflow_description,
        mcp_url=job.mcp_url,
        mcp_bearer_token=job.mcp_bearer_token,
        mcp_tool_name=job.mcp_tool_name,
        # /workflows/build fields (default to safe values for legacy
        # /run-and-deploy jobs that predate them).
        phase=getattr(job, "phase", "running"),
        enhancement_questions=list(getattr(job, "enhancement_questions", []) or []),
        enhancement_warnings=list(getattr(job, "enhancement_warnings", []) or []),
        files_uploaded=getattr(job, "files_uploaded", 0) or 0,
        files_total=getattr(job, "files_total", 0) or 0,
        plan_total_cells=getattr(job, "plan_total_cells", 0) or 0,
    )
```

- [ ] **Step 6.3: Add the build route**

Immediately **before** the existing `@api_router.post("/workflows/{workflow_id}/run-and-deploy", ...)` decorator (find via `grep -n '/run-and-deploy"' api/main.py`), insert a section heading and the route:

```python
# ============================================================================
# /workflows/build — end-to-end workflow generation for external services
# ============================================================================


_BUILD_MAX_FILE_SIZE = 200 * 1024 * 1024              # 200 MB per file
_BUILD_MAX_TOTAL_BYTES = 1024 * 1024 * 1024           # 1 GB across the whole multipart body
_BUILD_MAX_RUNTIME_FILES = 20
_BUILD_MAX_OUTPUT_EXAMPLE_FILES = 5


@api_router.post(
    "/workflows/build",
    status_code=202,
    response_model=BuildAck,
    tags=["Cell-Based Workflows"],
)
async def build_workflow(
    raw_request: Request,
    description: str = Form(..., min_length=10, max_length=50_000),
    user_input: str = Form(default="", max_length=10_000),
    output_example_text: str = Form(default="", max_length=10_000),
    force: bool = Form(default=False),
    files: List[UploadFile] = File(default=[]),
    output_example_files: List[UploadFile] = File(default=[]),
) -> BuildAck:
    """Run the full pipeline (enhance → plan → upload → execute → deploy) end-to-end.

    Returns 202 immediately with a pre-allocated ``workflow_id`` and a
    ``status_url`` the caller polls via ``GET /api/workflows/{id}/deploy-status``.
    See ``docs/superpowers/specs/2026-05-15-workflow-build-endpoint-design.md``.
    """
    import uuid as _uuid
    from .workflow.build_pipeline import InMemoryFile, run_build_pipeline

    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)
    autosave_disabled = _autosave_disabled(raw_request)

    if len(files) > _BUILD_MAX_RUNTIME_FILES:
        raise HTTPException(
            status_code=400,
            detail="Too many runtime files (max {})".format(_BUILD_MAX_RUNTIME_FILES),
        )
    if len(output_example_files) > _BUILD_MAX_OUTPUT_EXAMPLE_FILES:
        raise HTTPException(
            status_code=400,
            detail="Too many output_example_files (max {})".format(
                _BUILD_MAX_OUTPUT_EXAMPLE_FILES
            ),
        )

    if not user_input.strip() and len(files) == 0:
        raise HTTPException(
            status_code=400,
            detail="Provide user_input, files, or both — workflow execution needs at least one input.",
        )

    # Drain each UploadFile once, enforcing the per-file and cumulative caps
    # so a hostile / accidental large payload can't OOM the worker.
    runtime_buffered: List[InMemoryFile] = []
    output_example_buffered: List[InMemoryFile] = []
    total_bytes = 0

    async def _buffer(upload: UploadFile, bucket: List[InMemoryFile]) -> None:
        nonlocal total_bytes
        content = await upload.read()
        if len(content) > _BUILD_MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail="File {} exceeds the 200MB per-file limit".format(upload.filename),
            )
        total_bytes += len(content)
        if total_bytes > _BUILD_MAX_TOTAL_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Multipart body exceeds the 1GB total cap",
            )
        bucket.append(InMemoryFile(filename=upload.filename or "unnamed", content=content))

    for f in files:
        await _buffer(f, runtime_buffered)
    for f in output_example_files:
        await _buffer(f, output_example_buffered)

    workflow_id = str(_uuid.uuid4())
    agent_id_raw = raw_request.query_params.get("agent_id") or raw_request.headers.get(
        "X-Paradigm-Agent-Id"
    )
    agent_id = int(agent_id_raw) if agent_id_raw else None
    cached_tools = get_cached_discovery(api_key)
    paradigm_tools_hash = compute_paradigm_tools_hash(cached_tools)
    public_base = _public_base_url(raw_request)
    public_origin = _public_origin(raw_request)
    api_key_hash = _hash_api_key(api_key)

    job = DeployJob(
        workflow_id=workflow_id,
        status="running",
        phase="enhancing",
        started_at=time.time(),
        user_input=user_input,
        attached_file_ids=[],
        api_key_hash=api_key_hash,
        total_cells=0,
        files_total=len(runtime_buffered),
    )
    deploy_job_store.save(job)

    task = asyncio.create_task(
        run_build_pipeline(
            workflow_id=workflow_id,
            description=description,
            user_input=user_input,
            runtime_files=runtime_buffered,
            output_example_text=output_example_text,
            output_example_files=output_example_buffered,
            force=force,
            api_key=api_key,
            agent_id=agent_id,
            cached_tools=cached_tools,
            paradigm_tools_hash=paradigm_tools_hash,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )
    )
    # Same crash-safety callback as /run-and-deploy — an unhandled escape
    # from the background task lands the job in failed instead of leaving
    # the caller polling "running" forever.
    task.add_done_callback(functools.partial(_finalize_bg_task_on_crash, workflow_id))

    return BuildAck(
        workflow_id=workflow_id,
        status="running",
        phase="enhancing",
        started_at=_iso_utc(job.started_at),
        status_url="/api/workflows/{}/deploy-status".format(workflow_id),
    )
```

- [ ] **Step 6.4: Quick sanity check that the app still imports**

Run: `python -c "from api.main import app; print('routes:', len(app.routes))"`

Expected: A line like `routes: N` (some number > 50). If you see `ImportError` or `NameError`, fix the imports/syntax before proceeding.

- [ ] **Step 6.5: Run the unit + run-and-deploy suites for regression**

Run: `pytest tests/test_unit_deploy_jobs.py tests/test_unit_models.py tests/test_unit_build_pipeline.py tests/test_run_and_deploy_api.py -v`

Expected: ALL PASS.

- [ ] **Step 6.6: Commit**

```bash
git add api/main.py
git commit -m "$(cat <<'EOF'
feat(api): add POST /api/workflows/build end-to-end endpoint

Single multipart endpoint that runs the WB Run-All pipeline server-side:
enhance → plan → upload → execute → deploy. Pre-allocates a workflow_id
so the 202 response carries an immediately-pollable status_url. Reuses
the existing /deploy-status endpoint (now serializing the new phase /
enhancement_questions / enhancement_warnings / files_* / plan_total_cells
fields) and the SHA-256-of-API-key gate.

Enforces at-least-one-of (user_input OR files), 200 MB per file, 1 GB
total body, 20 runtime files, 5 output_example_files.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 7: HTTP integration tests for `POST /api/workflows/build`

**Files:**
- Create: `tests/test_build_api.py`

- [ ] **Step 7.1: Write the integration test file**

Create `tests/test_build_api.py`:

```python
"""HTTP integration tests for POST /api/workflows/build.

The pipeline's dependencies (enhancer, planner, paradigm client, cell executor,
gateways, autosave) are monkey-patched so the test runs deterministically in
milliseconds with no live Anthropic / Paradigm calls. We're pinning the
state machine that external callers (e.g. synthetic-workflow.lighton.ai) see:

  - 202 ack carries workflow_id, phase=enhancing, status_url
  - happy path: status reaches completed with web_url + mcp_url populated
  - phase transitions visible during polling (enhancing → planning → ... → completed)
  - warnings block the build; force=true overrides
  - at-least-one-of validation (no user_input + no files → 400)
  - description length validation
  - /deploy-status auth gate (re-verify the API-key-hash check didn't regress)
"""

from __future__ import annotations

import asyncio
import io
import time
from typing import Any, AsyncGenerator, Dict, List, Optional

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

    with TestClient(api_main.app) as c:
        yield c


def _install_fake_enhancer(monkeypatch, *, questions=None, warnings=None, enhanced="ENHANCED"):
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

        async def create_plan(self, *, description, context=None, output_example=None, available_tools=None):
            cells = [
                WorkflowCell(id="cell-{}".format(i), workflow_id="", step_number=i + 1, name="c{}".format(i))
                for i in range(num_cells)
            ]
            return WorkflowPlan(id="plan-1", workflow_id="", cells=cells, title=title)

    monkeypatch.setattr(build_pipeline_module, "WorkflowPlanner", _FakePlanner)


def _install_fake_paradigm_client(monkeypatch):
    class _FakeParadigmClient:
        def __init__(self, *, api_key, **_kwargs):
            self.api_key = api_key
            self._next_id = 100

        async def upload_file(self, *, file_content, filename, wait_for_embedding=False, **_kwargs):
            fid = self._next_id
            self._next_id += 1
            return {"id": fid, "filename": filename, "bytes": len(file_content), "status": "embedded"}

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

        async def execute_workflow_stepwise(self, *, plan, user_input, attached_file_ids, workflow_description=""):
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            for c in plan.cells:
                yield {"type": "cell_executing", "cell_id": c.id}
                c.status = CellStatus.COMPLETED
                yield {"type": "cell_completed", "cell_id": c.id}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kwargs):
            async for ev in self.execute_workflow_stepwise(**kwargs):
                yield ev

    monkeypatch.setattr("api.workflow.cell.executor.CellExecutor", _FakeCellExecutor)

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


def _wait_for_terminal(client: TestClient, workflow_id: str, timeout_s: float = 5.0) -> Dict[str, Any]:
    deadline = time.time() + timeout_s
    last_body: Dict[str, Any] = {}
    while time.time() < deadline:
        r = client.get("/api/workflows/{}/deploy-status".format(workflow_id), headers=_AUTH)
        if r.status_code == 200:
            last_body = r.json()
            if last_body["status"] in ("completed", "failed"):
                return last_body
        time.sleep(0.05)
    raise AssertionError(
        "deploy-status never reached terminal state within {}s (last body: {})".format(timeout_s, last_body)
    )


def _multipart(description="Build me an X", user_input="go", files=None, output_example_text="", output_example_files=None, force=None):
    """Build the (files, data) tuple TestClient.post wants for multipart posts."""
    file_tuples = []
    for name, content in (files or []):
        file_tuples.append(("files", (name, io.BytesIO(content), "application/octet-stream")))
    for name, content in (output_example_files or []):
        file_tuples.append(("output_example_files", (name, io.BytesIO(content), "application/octet-stream")))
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
    """Multipart without description → 422 (FastAPI's Form validation)."""
    files, data = _multipart()
    data.pop("description")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 422


def test_build_rejects_short_description(client):
    """Description below 10 chars → 422."""
    files, data = _multipart(description="hi")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 422


def test_build_rejects_no_user_input_and_no_files(client):
    """At-least-one-of rule: blank user_input AND zero files → 400.

    Reason: the cell executor needs something to chew on; otherwise we'd
    spawn a job that's guaranteed to produce nothing.
    """
    files, data = _multipart(user_input="   ")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "at least one" in r.json()["detail"].lower()


def test_build_rejects_oversized_file(client, monkeypatch):
    """A single file over the per-file cap → 413, no job spawned.

    The cap is monkey-patched down to 16 bytes so the test stays fast and
    doesn't burn memory allocating a real 200 MB buffer.
    """
    monkeypatch.setattr(api_main, "_BUILD_MAX_FILE_SIZE", 16)
    files, data = _multipart(user_input="go", files=[("big.pdf", b"A" * 32)])
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 413
    assert "per-file" in r.json()["detail"].lower()


def test_build_rejects_too_many_runtime_files(client, monkeypatch):
    """21st runtime file → 400, no job spawned. Cap is patched down to 2."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_RUNTIME_FILES", 2)
    files, data = _multipart(
        user_input="go",
        files=[("a.pdf", b"x"), ("b.pdf", b"x"), ("c.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "too many runtime files" in r.json()["detail"].lower()


def test_build_rejects_too_many_output_example_files(client, monkeypatch):
    """6th output_example file → 400. Cap is patched down to 1."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_OUTPUT_EXAMPLE_FILES", 1)
    files, data = _multipart(
        user_input="go",
        output_example_files=[("a.pdf", b"x"), ("b.pdf", b"x")],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 400
    assert "output_example_files" in r.json()["detail"].lower()


def test_build_rejects_oversized_total_body(client, monkeypatch):
    """Cumulative body over the total cap → 413. Cap is patched down to 24 bytes."""
    monkeypatch.setattr(api_main, "_BUILD_MAX_TOTAL_BYTES", 24)
    files, data = _multipart(
        user_input="go",
        files=[("a.pdf", b"A" * 16), ("b.pdf", b"B" * 16)],
    )
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    assert r.status_code == 413
    assert "1gb" in r.json()["detail"].lower() or "total cap" in r.json()["detail"].lower()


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
    assert body["status_url"] == "/api/workflows/{}/deploy-status".format(body["workflow_id"])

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
    files2, data2 = _multipart(user_input="same")
    r2 = client.post("/api/workflows/build", files=files2, data=data2, headers=_AUTH)
    assert r1.json()["workflow_id"] != r2.json()["workflow_id"]

    _wait_for_terminal(client, r1.json()["workflow_id"])
    _wait_for_terminal(client, r2.json()["workflow_id"])
```

- [ ] **Step 7.2: Run the integration tests**

Run: `pytest tests/test_build_api.py -v`

Expected: ALL PASS.

- [ ] **Step 7.3: Run the full unit + run-and-deploy suite for regression**

Run: `pytest tests/test_unit_deploy_jobs.py tests/test_unit_models.py tests/test_unit_build_pipeline.py tests/test_run_and_deploy_api.py tests/test_build_api.py -v`

Expected: ALL PASS.

- [ ] **Step 7.4: Commit**

```bash
git add tests/test_build_api.py
git commit -m "$(cat <<'EOF'
test: HTTP integration tests for POST /api/workflows/build

Cover the state machine external callers see: 202 ack shape, happy-path
completion with web_url + mcp_url, files-only workflows, enhancer warning
gate (block vs force-override), advisory questions, /deploy-status auth
gate, and per-call workflow_id uniqueness.

CellExecutor / gateways / Paradigm client / enhancer / planner are
monkey-patched so the suite runs deterministically in milliseconds.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 8: Failure-injection tests for each phase

**Files:**
- Modify: `tests/test_build_api.py` (append)

- [ ] **Step 8.1: Add failure-injection tests**

Append to `tests/test_build_api.py`:

```python
# ---------------------------------------------------------------------------
# Failure injection per phase
# ---------------------------------------------------------------------------


def test_build_fails_in_enhancing_when_enhancer_raises(client, monkeypatch):
    """Enhancer raising → terminal phase=enhancing, status=failed, non-empty error.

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
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "enhancing"
    assert "anthropic blew up" in (final["error"] or "")


def test_build_fails_in_planning_when_planner_returns_empty_cells(client, monkeypatch):
    """Planner returning zero cells → phase=planning, status=failed.

    Reason: an empty plan would 202 a workflow that immediately deploys
    nothing — silent footgun. The pipeline must catch this explicitly.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch, num_cells=0)
    _install_fake_paradigm_client(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "planning"
    assert "empty cell" in (final["error"] or "").lower()


def test_build_fails_in_uploading_files_when_paradigm_5xx(client, monkeypatch):
    """ParadigmClient.upload_file raising → phase=uploading_files, status=failed.

    Reason: partial uploads must be visible (files_uploaded reflects what got
    through); the failure must localize to the upload phase.
    """
    _install_fake_enhancer(monkeypatch)
    _install_fake_planner(monkeypatch)
    _install_fake_executor_and_gateways(monkeypatch)

    class _PartialParadigmClient:
        def __init__(self, *, api_key, **_kw):
            self.calls = 0

        async def upload_file(self, *, file_content, filename, wait_for_embedding=False, **_kw):
            self.calls += 1
            if self.calls >= 2:
                raise RuntimeError("paradigm 503")
            return {"id": 1, "filename": filename, "bytes": len(file_content), "status": "embedded"}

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
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "uploading_files"
    assert final["files_total"] == 2
    assert final["files_uploaded"] == 1
    assert "paradigm 503" in (final["error"] or "")


def test_build_fails_in_executing_when_cell_emits_workflow_failed(client, monkeypatch):
    """Cell executor emitting workflow_failed → phase=executing, status=failed."""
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

    monkeypatch.setattr("api.workflow.cell.executor.CellExecutor", _FailingCellExecutor)
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kw: None)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "executing"
    assert "synthetic boom" in (final["error"] or "")


def test_build_fails_in_deploying_when_gateway_register_raises(client, monkeypatch):
    """web_gateway.register raising → phase=deploying, status=failed."""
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

    monkeypatch.setattr("api.workflow.cell.executor.CellExecutor", _OkCellExecutor)

    async def _boom_web_register(_workflow_id: str):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(api_main.web_gateway, "register", _boom_web_register)
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kw: None)

    files, data = _multipart(user_input="go")
    r = client.post("/api/workflows/build", files=files, data=data, headers=_AUTH)
    final = _wait_for_terminal(client, r.json()["workflow_id"])
    assert final["status"] == "failed"
    assert final["phase"] == "deploying"
    assert "gateway down" in (final["error"] or "")
```

- [ ] **Step 8.2: Run the new tests**

Run: `pytest tests/test_build_api.py -v -k 'fails_in'`

Expected: ALL five failure-injection tests PASS.

- [ ] **Step 8.3: Run the entire build + run-and-deploy suite for a final regression check**

Run: `pytest tests/test_build_api.py tests/test_run_and_deploy_api.py tests/test_unit_build_pipeline.py tests/test_unit_deploy_jobs.py tests/test_unit_models.py -v`

Expected: ALL PASS. If anything fails, fix before committing.

- [ ] **Step 8.4: Run the project lint check (the CI gate)**

Run: `ruff check api/ tests/`

Expected: `All checks passed!` — or a small list of fixable issues; address them before committing.

- [ ] **Step 8.5: Commit**

```bash
git add tests/test_build_api.py
git commit -m "$(cat <<'EOF'
test: failure-injection coverage for /workflows/build pipeline

One test per phase (enhancing, planning, uploading_files, executing,
deploying): inject a failure inside that phase and assert the terminal
state localizes correctly (phase, status=failed, non-empty error,
partial progress fields preserved where applicable).

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Verification checklist

After all tasks land, run end-to-end:

- [ ] `pytest tests/ -m unit -v` — all unit tests pass.
- [ ] `pytest tests/test_build_api.py tests/test_run_and_deploy_api.py -v` — integration tests pass.
- [ ] `ruff check api/ tests/` — clean.
- [ ] `python -c "from api.main import app; routes = [r.path for r in app.routes]; assert '/api/workflows/build' in routes, routes"` — route registered.
- [ ] Manually exercise: start the backend (`cd api && uvicorn main:app --reload`), then `curl -X POST http://localhost:8000/api/workflows/build -H "X-Paradigm-Api-Key: $LIGHTON_API_KEY" -F "description=Summarize the attached document in three bullet points" -F "user_input=please" -F "files=@tests/e2e-workflows/DC4_C_002/01_DC4_C_002.pdf"` and poll the returned `status_url` until terminal. Verify `web_url` opens to a working app.
