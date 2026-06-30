"""Capture an LLM-debugger-friendly snapshot of a workflow's current state.

Uses the same in-process accessors that ``GET /api/workflows/{id}/plan`` uses
(``api.workflow.core.executor.workflow_executor``), so this never re-enters
the HTTP layer. Output is a plain JSON-safe dict, ready for the renderer.

Cell ``output`` is intentionally excluded: cell outputs commonly contain
extracted document content (PII like SIRET/IBAN/signatures on UGAP-style
workflows). The renderer never displayed it; carrying it in the snapshot is
unnecessary risk. The ``error`` field is kept because it's the single most
valuable debugging signal — exposure is bounded by marking the GitLab issue
``confidential=true`` so only project members at Reporter+ can see it."""

from typing import Any, Dict, Optional

from api.workflow.bug_report.truncate import truncate_text
from api.workflow.core.executor import workflow_executor

_CELL_ERROR_LIMIT = 5000


def workflow_state_snapshot(workflow_id: str) -> Optional[Dict[str, Any]]:
    """Return a snapshot dict, or ``None`` if the workflow doesn't exist."""
    workflow = workflow_executor.get_workflow(workflow_id)
    if workflow is None:
        return None
    plan = workflow_executor.get_workflow_plan(workflow_id)

    cells = []
    if plan is not None:
        for cell in plan.cells:
            cells.append(
                {
                    "id": cell.id,
                    "step_number": cell.step_number,
                    "name": cell.name,
                    "status": cell.status.value
                    if hasattr(cell.status, "value")
                    else str(cell.status),
                    "execution_time": cell.execution_time,
                    "error": truncate_text(cell.error, _CELL_ERROR_LIMIT),
                }
            )

    return {
        "id": workflow_id,
        "description": getattr(workflow, "description", None),
        "status": getattr(workflow, "status", None),
        "shared_context_schema": getattr(plan, "shared_context_schema", {})
        if plan
        else {},
        "cells": cells,
    }
