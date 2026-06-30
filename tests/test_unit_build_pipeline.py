"""Unit tests for api/workflow/build_pipeline.py.

These tests pin down the format of the synthesized output_example string
because the enhancer, planner, and evaluator prompts all consume it as-is.
A drift here means the LLM sees a different example than the WB UI sends
for the same inputs — silent prompt-injection-equivalent bugs.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from api.workflow.build_pipeline import (
    InMemoryFile,
    build_output_example_string,
)

pytestmark = pytest.mark.unit


def test_build_output_example_returns_none_when_everything_empty():
    """All-empty inputs must yield None so the planner doesn't receive an
    "OUTPUT EXAMPLE 1:" header pointing at literally nothing. Covers the
    four shapes of "no content": empty text + no files, whitespace text +
    no files, no text + whitespace-only single file, no text + all files
    empty-or-whitespace."""
    assert build_output_example_string(text="", extracted_files=[]) is None
    assert build_output_example_string(text="   ", extracted_files=[]) is None
    assert (
        build_output_example_string(text="", extracted_files=[("f.pdf", "   ")]) is None
    )
    assert (
        build_output_example_string(
            text="", extracted_files=[("f.pdf", ""), ("g.pdf", "\t")]
        )
        is None
    )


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
        "OUTPUT EXAMPLE 1:\nHeader only\n\n--- From file: good.pdf ---\nreal content"
    )
    assert result == expected


def test_in_memory_file_holds_bytes_and_name():
    """InMemoryFile is the boundary between the multipart request (where
    UploadFile is alive) and the background task. The dataclass just needs
    to keep the bytes and filename together."""
    f = InMemoryFile(filename="x.pdf", content=b"\x00\x01\x02")
    assert f.filename == "x.pdf"
    assert f.content == b"\x00\x01\x02"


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
            return WorkflowPlan(id="plan-1", workflow_id="", cells=cells, title="Test")

    return _FakePlanner


class _FakeParadigmClient:
    """Records calls so tests assert which files got uploaded."""

    uploads: List[Dict[str, Any]] = []
    chunks_responses: Dict[int, Dict[str, Any]] = {}

    def __init__(self, *, api_key, **_kwargs):
        self.api_key = api_key

    async def upload_file(
        self, *, file_content, filename, wait_for_embedding=False, **_kwargs
    ):
        fid = len(_FakeParadigmClient.uploads) + 1
        _FakeParadigmClient.uploads.append(
            {"id": fid, "filename": filename, "bytes": len(file_content)}
        )
        return {
            "id": fid,
            "filename": filename,
            "bytes": len(file_content),
            "status": "embedded",
        }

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

    monkeypatch.setattr(
        build_pipeline, "execute_and_register", _noop_execute_and_register
    )


def test_run_build_pipeline_happy_path(reset_state, monkeypatch):
    """All five phases run in order and the job lands in completed.

    Reason: pins the contract that external callers polling /deploy-status see
    phase transitions enhance -> plan -> upload -> execute -> deploy -> completed.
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
    from api.workflow.build_pipeline import run_build_pipeline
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
    from api.workflow.build_pipeline import run_build_pipeline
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
    from api.workflow.build_pipeline import (
        InMemoryFile,
        run_build_pipeline,
    )

    captured = {}

    class _CapturingPlanner:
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
