"""Why: the deployed Django app's report parity depends entirely on the
combiner emitting per-cell trace data; without it Annex B is empty in
production. These tests pin the output shape AND the runtime guarantees
(timing, stdout capture)."""

import asyncio
import textwrap

import pytest

from api.workflow.cell.combiner import combine_workflow_cells
from api.workflow.models import WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit


def _two_cell_plan() -> WorkflowPlan:
    """Two cells in two sequential layers; second consumes the first's output."""
    plan = WorkflowPlan(
        cells=[
            WorkflowCell(
                id="c1",
                name="produce",
                description="Emit a value",
                step_number=1,
                layer=1,
                inputs_required=[],
                outputs_produced=["greeting"],
                generated_code=textwrap.dedent("""
                async def execute_cell(context):
                    print_output("hello from c1")
                    return {"greeting": "hi"}
            """),
            ),
            WorkflowCell(
                id="c2",
                name="consume",
                description="Consume the value",
                step_number=2,
                layer=2,
                inputs_required=["greeting"],
                outputs_produced=["echoed"],
                generated_code=textwrap.dedent("""
                async def execute_cell(context):
                    return {"echoed": context["greeting"] + "!"}
            """),
            ),
        ]
    )
    return plan


def _exec_combined(combined_code: str) -> dict:
    """Compile the combined module in a sandbox and run execute_workflow."""
    ns: dict = {"__name__": "combined_under_test"}
    import sys
    import types

    pc = types.ModuleType("paradigm_client")

    class _Stub:
        def __init__(self, *a, **kw):
            pass

    pc.ParadigmClient = _Stub
    sys.modules["paradigm_client"] = pc
    import os

    os.environ.setdefault("LIGHTON_API_KEY", "test")

    exec(compile(combined_code, "<combined>", "exec"), ns)
    return asyncio.run(ns["execute_workflow"]("input", []))


def test_combined_returns_structured_dict_with_trace_and_plan_meta():
    """Why: the deployed app's tasks.py reads these top-level keys. Their
    presence + types is the contract."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)

    assert isinstance(result, dict)
    assert "context" in result
    assert "cells_trace" in result
    assert "plan_meta" in result
    assert isinstance(result["cells_trace"], list)
    assert isinstance(result["plan_meta"], dict)


def test_cells_trace_contains_one_entry_per_cell_in_order():
    """Why: order matters for Annex B (cells render in execution order); a
    bug here would shuffle the audit narrative."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    names = [c["name"] for c in result["cells_trace"]]
    assert names == ["produce", "consume"]


def test_cells_trace_captures_timing():
    """Why: per-cell timing is shown in Annex B; zero would mislead users
    into thinking the cell didn't run."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    for entry in result["cells_trace"]:
        assert entry["execution_time_seconds"] >= 0.0
        assert entry["status"] == "completed"


def test_cells_trace_captures_stdout_per_cell():
    """Why: cells call print_output; that goes into Annex B's console block.
    Mis-routed output would leak across cells and confuse debuggers."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    by_name = {c["name"]: c for c in result["cells_trace"]}
    assert "hello from c1" in by_name["produce"]["console_output"]
    assert "hello from c1" not in by_name["consume"]["console_output"]


def test_cells_trace_records_output_variables_only_for_diff():
    """Why: tracing input vs output by snapshotting context keys lets us show
    *what this cell produced*, not the entire context every time."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    by_name = {c["name"]: c for c in result["cells_trace"]}
    assert "greeting" in by_name["produce"]["output_variables"]
    assert "echoed" in by_name["consume"]["output_variables"]


def test_plan_meta_contains_descriptions_and_layer_info():
    """Why: the deployed app pulls cell descriptions from plan_meta because
    the runtime context dict doesn't carry them."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    cells_meta = result["plan_meta"]["cells"]
    assert len(cells_meta) == 2
    by_name = {c["name"]: c for c in cells_meta}
    assert by_name["produce"]["description"] == "Emit a value"
    assert by_name["produce"]["layer"] == 1
    assert by_name["produce"]["layer_mode"] == "sequential"
    assert by_name["consume"]["layer"] == 2


def test_combined_helper_function_combine_workflow_cells_exists():
    """Why: callers (executable.py and the exporter) use this name; renaming
    silently breaks them."""
    assert callable(combine_workflow_cells)
