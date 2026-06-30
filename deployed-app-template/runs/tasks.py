"""Django-Q2 task that runs the vendored workflow.

The single entrypoint is ``run_workflow_task(run_id)``. It is enqueued
by ``views.run_new`` and processed by the ``qworker`` service in the
compose stack (or inline when ``DEBUG=True`` thanks to ``Q_CLUSTER.sync``).

The task is responsible for:

  1. Loading the run and its UploadedFile rows.
  2. Re-uploading every input to Paradigm (local file is the source of
     truth — never trust a cached ``paradigm_file_id``).
  3. Calling ``workflow_package.combined.execute_workflow`` exactly as
     pinned by ``docs/workflow-package-contract.md``.
  4. Persisting the result, the per-cell trace, and any output file the
     workflow handed back.

Failures are caught at the outermost level and stored on the run so
the engineer can inspect them via the run detail view or admin.
"""

import asyncio
import logging
import traceback
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.files import File

from workflow_package.combined import execute_workflow
from workflow_package.paradigm_client import ParadigmClient

from .models import UploadedFile, WorkflowRun

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


async def _upload_one(client: ParadigmClient, uf: UploadedFile) -> int:
    """Upload one local file to Paradigm, returning its int file_id.

    Raises ``FileNotFoundError`` (clear, fail-fast) when the local file
    is gone — never falls back to a cached id.
    """
    storage = uf.file.storage
    if not storage.exists(uf.file.name):
        raise FileNotFoundError(
            f"UploadedFile {uf.pk} ({uf.filename}) is missing from storage. "
            "Re-upload the input or restore from backup before re-running."
        )
    with storage.open(uf.file.name, "rb") as fh:
        content = fh.read()
    result = await client.upload_file(content, uf.filename)
    file_id = result.get("id") or result.get("file_id")
    if file_id is None:
        raise RuntimeError(f"Paradigm upload did not return an id for {uf.filename}")
    return int(file_id)


async def _run_async(run: WorkflowRun) -> dict:
    """Async core: upload inputs, then await execute_workflow."""
    # workspace_id: use the configured value if set, otherwise auto-discover
    # the personal workspace via GET /api/v3/workspaces (cached on the client).
    configured_ws = getattr(settings, "PARADIGM_WORKSPACE_ID", "") or ""
    workspace_id = int(configured_ws) if configured_ws.strip() else None

    client = ParadigmClient(
        api_key=settings.PARADIGM_API_KEY,
        base_url=settings.PARADIGM_URL,
        workspace_id=workspace_id,
    )
    # Materialise the related queryset in a thread: Django's sync ORM
    # raises SynchronousOnlyOperation when iterated directly from an
    # async function. Snapshotting to a list keeps the rest of the loop
    # plain Python and matches the asyncio.to_thread pattern used for
    # the .save() calls below.
    uploaded_files = await asyncio.to_thread(list, run.uploaded_files.all())
    file_ids: list[int] = []
    for uf in uploaded_files:
        try:
            fid = await _upload_one(client, uf)
        except Exception as exc:
            # Surface the failing slot so the user sees which input broke
            # in error_text — bare tracebacks don't tell them whether to
            # re-upload "Input A" or "Input B".
            raise RuntimeError(
                f"Upload failed for slot {uf.kind!r} "
                f"(file {uf.filename!r}, UploadedFile pk={uf.pk}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        # Cache the id for admin diagnostics; the task always re-uploads
        # on the next run, per the workflow-package contract.
        uf.paradigm_file_id = str(fid)
        await asyncio.to_thread(uf.save, update_fields=["paradigm_file_id"])
        file_ids.append(fid)

    # Mark embedded once all uploads completed; processing once we hand
    # control to the workflow itself.
    run.status = WorkflowRun.Status.EMBEDDED
    await asyncio.to_thread(run.save, update_fields=["status"])

    run.status = WorkflowRun.Status.PROCESSING
    run.started_at = _now()
    await asyncio.to_thread(run.save, update_fields=["status", "started_at"])

    return await execute_workflow(run.user_input or "", file_ids)


def _attach_output_file(run: WorkflowRun, output: dict) -> str | None:
    """Attach a single output file iff the workflow exposes one.

    Convention: the workflow may return ``output_file_path`` (str) for a
    locally-written artifact. The path must resolve under MEDIA_ROOT —
    anything else (including ``/tmp``) is refused so a misbehaving cell
    cannot exfiltrate arbitrary container files (``/etc/passwd``,
    ``/proc/self/environ``, secrets dropped by sibling processes) into
    the user-visible run output. Workflows that need a writable scratch
    location must use a path under ``settings.MEDIA_ROOT``.

    Returns ``None`` when no path was provided (legitimate skip), or a
    short human-readable warning when a path was provided but couldn't
    be attached (missing, refused, or unreadable). The caller writes
    that warning to ``error_text`` so the user actually sees it — silent
    drop-on-the-floor behavior previously left runs marked COMPLETED
    with no output and no signal.
    """
    path = output.get("output_file_path") if isinstance(output, dict) else None
    if not path or not isinstance(path, str):
        return None
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError as exc:
        # Catches FileNotFoundError (missing path) and ELOOP (symlink loop;
        # Python 3.10+ raises OSError here, not RuntimeError).
        return (
            f"output_file_path {path!r} could not be opened "
            f"({type(exc).__name__}: {exc})"
        )
    media_root = Path(settings.MEDIA_ROOT).resolve(strict=False)
    if not resolved.is_relative_to(media_root):
        return (
            f"output_file_path {path!r} is outside MEDIA_ROOT and was "
            "refused; workflows must write outputs under settings.MEDIA_ROOT"
        )
    try:
        with resolved.open("rb") as fh:
            run.output_file.save(resolved.name, File(fh), save=False)
    except OSError as exc:
        return (
            f"output_file_path {path!r} found but could not be read "
            f"({type(exc).__name__}: {exc})"
        )
    return None


def run_workflow_task(workflow_run_id: int) -> str:
    """Synchronous entrypoint django-q2 dispatches to.

    Returns a short status string for the q-cluster log; all real
    state lands on the ``WorkflowRun`` row.
    """
    try:
        run = WorkflowRun.objects.get(pk=workflow_run_id)
    except WorkflowRun.DoesNotExist:
        logger.error(
            "WorkflowRun %s vanished before the worker picked it up", workflow_run_id
        )
        return "missing"

    try:
        output = asyncio.run(_run_async(run))
    except Exception as exc:  # noqa: BLE001 — outermost catch by design
        logger.exception("Workflow run %s failed", run.pk)
        run.status = WorkflowRun.Status.FAILED
        run.error_text = f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}"
        run.finished_at = _now()
        run.save(update_fields=["status", "error_text", "finished_at"])
        return "failed"

    # New combined.py shape: {"context": {...}, "cells_trace": [...], "plan_meta": {...}}.
    # Old shape (pre-trace combiner): a flat context dict. Detect via the
    # presence of a list-typed cells_trace key; fall back to wrapping the
    # legacy dict so existing exported apps keep working until re-export.
    if isinstance(output, dict) and isinstance(output.get("cells_trace"), list):
        run.cells_trace_json = {
            "cells_trace": output.get("cells_trace", []),
            "plan_meta": output.get("plan_meta", {}),
        }
        run.output_data_json = output.get("context", {})
        output_for_attach = run.output_data_json
    else:
        run.cells_trace_json = (
            output if isinstance(output, dict) else {"result": output}
        )
        run.output_data_json = run.cells_trace_json
        output_for_attach = run.cells_trace_json

    output_warning = _attach_output_file(run, output_for_attach)
    if output_warning:
        # The workflow's data result is intact, but the artifact attach
        # failed — record the warning on error_text so it surfaces in the
        # run detail page rather than silently disappearing into logs.
        logger.warning("Run %s output-file warning: %s", run.pk, output_warning)
        run.error_text = (
            (run.error_text or "")
            + ("\n\n" if run.error_text else "")
            + f"Output attachment warning: {output_warning}"
        )

    run.status = WorkflowRun.Status.COMPLETED
    run.finished_at = _now()
    run.save(
        update_fields=[
            "cells_trace_json",
            "output_data_json",
            "output_file",
            "error_text",
            "status",
            "finished_at",
        ]
    )
    return "completed"
