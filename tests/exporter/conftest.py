"""Shared fixtures for the exporter test suite.

The fixtures synthesise a minimal saved-workflow record (cells + plan +
attached files) so the tests don't depend on a previous run sitting in
the SQLite DB. That keeps the suite hermetic and CI-portable.
"""

from __future__ import annotations

import textwrap
from typing import Any, Dict

import pytest

from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan


# A trivially valid cell. Just enough to make the combiner produce a
# parseable combined.py — the actual workflow logic doesn't matter for
# Tier-1 tests; we only check that the export pipeline runs end-to-end.
_HELLO_CELL_CODE = textwrap.dedent(
    '''
    import asyncio
    from typing import Dict, Any

    async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
        """Smoke-test cell."""
        return {"hello": "world"}
    '''
).strip()


def _make_cell(step: int = 1) -> WorkflowCell:
    return WorkflowCell(
        workflow_id="wf-export-test",
        step_number=step,
        name=f"Test cell {step}",
        description="Smoke test for the exporter",
        layer=step,
        sublayer_index=1,
        depends_on=[],
        inputs_required=[],
        outputs_produced=["hello"],
        paradigm_tools_used=[],
        generated_code=_HELLO_CELL_CODE,
        status=CellStatus.COMPLETED,
    )


@pytest.fixture
def saved_workflow_record() -> Dict[str, Any]:
    """Mimic the dict returned by ``saved_workflows.get()``.

    Single cell, two attached files. Enough surface area to exercise
    every templating branch (slug derivation, expected_input_files
    rendering, paradigm-import rewrite).
    """
    plan = WorkflowPlan(workflow_id="wf-export-test", cells=[_make_cell(1)])
    return {
        "id": "00000000-0000-0000-0000-000000000abc",
        "user_id": None,
        "name": "Hello World Workflow",
        "description": "A trivial workflow used by exporter tests.",
        "plan": plan.to_dict(),
        "cells": [c.to_dict() for c in plan.cells],
        "attached_files": [
            {"id": 101, "filename": "input_a.pdf", "name": "Input A"},
            {"id": 102, "filename": "input_b.pdf", "name": "Input B"},
        ],
        "last_run_at": "2026-05-02T00:00:00+00:00",
        "created_at": "2026-05-01T00:00:00+00:00",
        "updated_at": "2026-05-02T00:00:00+00:00",
    }
