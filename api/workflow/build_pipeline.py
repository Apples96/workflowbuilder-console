"""End-to-end orchestration for ``POST /api/workflows/build``.

Pipeline phases: enhancing -> planning -> uploading_files -> executing -> deploying.
Each phase persists state via :data:`deploy_job_store` so the external poller
sees forward progress. The post-execution body (cell execution + gateway
registration) is shared with ``/run-and-deploy`` via :func:`execute_and_register`.

See ``docs/superpowers/specs/2026-05-15-workflow-build-endpoint-design.md``
for the contract and rationale.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import settings
from ..models import AgentDiscoveryResponse, AttachedFileRef
from ..paradigm_client import ParadigmClient
from .bug_report.redact import redact_and_cap
from .cell.executor import CellExecutor
from .cell.planner import WorkflowPlanner
from .core.enhancer import WorkflowEnhancer
from .fixtures import save_fixture

logger = logging.getLogger(__name__)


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

    Handles a single output-example card (v1 scope). The frontend supports
    multiple cards that emit ``OUTPUT EXAMPLE 2:``, ``OUTPUT EXAMPLE 3:``,
    etc.; that is intentionally omitted here. For one card the output mirrors
    ``buildOutputExampleString()`` in ``index.html`` byte-for-byte, so the
    LLM sees the same example shape regardless of which client (UI vs.
    /workflows/build) submitted the workflow.

    Returns ``None`` when neither text nor any file produced content -- in that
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


async def execute_and_register(
    *,
    job,  # DeployJob (avoid circular import)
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

    Mutates ``job`` in place and calls ``deploy_job_store.save(job)`` at
    each phase transition internally — the caller does NOT need to save on
    the success path. Raises on cell failure or gateway-register failure so
    the caller's try/except can write ``job.status = "failed"`` (and
    optionally ``job.phase = "failed"``) and save once.

    Shared by ``/run-and-deploy`` (called after the trigger has stored a
    fresh job) and ``/workflows/build`` (called after enhance + plan +
    upload have populated the workflow + job).
    """
    import time

    # Lazy imports to avoid a circular dependency with api/main.py
    # (main.py imports this module to define /run-and-deploy and
    # /workflows/build, but the helper needs main._autosave_workflow).
    from .core.executor import workflow_executor
    from .deploy_jobs import deploy_job_store
    from .mcp_gateway import mcp_gateway
    from .models import CellStatus
    from .web_gateway import web_gateway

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


def _extract_text_from_chunks(chunks_response: Dict[str, Any]) -> str:
    """Reproduce the chunks-to-text join used by index.html on /files/{id}/chunks.

    The Paradigm response shape is unstable across endpoints — accept the
    three forms the frontend handles: ``{chunks: [...]}``, ``{results: [...]}``,
    and a bare string. Each chunk's text comes from ``.text`` or ``.content``.

    Unknown shapes are logged loudly (C2): a silent ``""`` would let a
    Paradigm-side response-shape regression drop every output_example file
    without any signal beyond an unexpectedly bland LLM output.
    """
    if isinstance(chunks_response, str):
        return chunks_response

    items = chunks_response.get("chunks")
    if not isinstance(items, list):
        items = chunks_response.get("results")
    if not isinstance(items, list):
        logger.warning(
            "[build] /files/.../chunks returned an unknown shape: keys=%s — "
            "no text will be extracted",
            sorted(list(chunks_response.keys()))[:10]
            if isinstance(chunks_response, dict)
            else type(chunks_response).__name__,
        )
        return ""

    pieces: List[str] = []
    for chunk in items:
        if isinstance(chunk, dict):
            piece = chunk.get("text") or chunk.get("content") or ""
            if piece:
                pieces.append(str(piece))
            else:
                logger.warning(
                    "[build] chunk missing text/content keys: keys=%s — skipped",
                    sorted(list(chunk.keys()))[:10],
                )
    return "\n".join(pieces)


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
    cached_tools: Optional[AgentDiscoveryResponse],
    paradigm_tools_hash: Optional[str],
    autosave_disabled: bool,
    public_base: str,
    public_origin: str,
) -> None:
    """Orchestrate the end-to-end build (enhancing -> planning -> upload -> execute -> deploy).

    Each phase persists state via :data:`deploy_job_store` so external callers
    polling ``/deploy-status`` see forward progress. Failures land the job in
    ``status="failed"`` with ``phase`` reflecting the failure point and
    ``error`` carrying a non-empty string.
    """
    import time

    from .core.executor import workflow_executor
    from .deploy_jobs import DeployJob, deploy_job_store
    from .models import Workflow

    job = deploy_job_store.get(workflow_id)
    if not job:
        import hashlib

        logger.error(
            "[build] %s: no job state at background start — writing failed marker",
            workflow_id,
        )
        deploy_job_store.save(
            DeployJob(
                workflow_id=workflow_id,
                status="failed",
                phase="failed",
                started_at=time.time(),
                user_input=user_input,
                # C7: failed marker must still carry the api_key_hash so
                # /deploy-status's auth gate accepts polls from the
                # triggering caller (without it, the gate refuses access
                # to a record the caller is rightfully owed).
                api_key_hash=hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
                completed_at=time.time(),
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
                    if fid is None:
                        raise RuntimeError(
                            "Paradigm upload for {} returned no id".format(f.filename)
                        )
                    chunks = await oe_client.get_file_chunks(int(fid))
                    extracted_files.append(
                        (f.filename, _extract_text_from_chunks(chunks))
                    )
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

        workflow_context: Dict[str, Any] = {}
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
                    if not settings.is_vercel:
                        try:
                            save_fixture(int(fid), f.filename, f.content)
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
            attached_files=None,
            loaded_saved_workflow_id=None,
            autosave_disabled=autosave_disabled,
            public_base=public_base,
            public_origin=public_origin,
        )

    except Exception as e:
        logger.exception("[build] %s: failed in phase=%s", workflow_id, job.phase)
        job.status = "failed"
        # Leave job.phase set to whatever phase we were in when we crashed —
        # that's the signal the caller wants. Prefix with phase= for parity
        # with _run_and_deploy_background so a single ``error`` parser works
        # against both endpoints. Redact before truncating so a wrapped
        # request URL carrying ``?api_key=...`` (or a leaked Bearer token in
        # a provider exception) can't land verbatim in the DeployJob store
        # — /deploy-status returns this field to any holder of the matching
        # api_key_hash. ``redact_and_cap`` preserves the ``***REDACTED***``
        # marker across truncation so the poller can still tell a secret was
        # stripped even when it landed near the 500-char tail.
        extra_secrets = [api_key, settings.anthropic_api_key, settings.lighton_api_key]
        job.error = redact_and_cap(
            "phase={}: {}".format(job.phase, str(e)), extra_secrets, 500
        )
        job.completed_at = time.time()
        deploy_job_store.save(job)
