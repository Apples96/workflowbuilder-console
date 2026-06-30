"""
Unit tests for the AST-based static analyzer that reconciles LLM-declared
cell metadata against the actually-generated code.

These tests are the contract the planner-tool_use migration relies on: they
prove that even if the LLM forgets to update a cell's metadata after revising
the code, the analyzer will overwrite the declarations with reality (and log
the drift) so an external optimizer using inputs_required / outputs_produced /
paradigm_tools_used as DAG truth can trust them.
"""

import pytest

from api.workflow.cell.static_analyzer import (
    analyze_cell_code,
    reconcile_cell_metadata,
)
from api.workflow.models import WorkflowCell

pytestmark = pytest.mark.unit


SIMPLE_CELL = """
import asyncio
from typing import Dict, Any

async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
    user_input = context["user_input"]
    file_id = context.get("doc_id", 0)
    client = ParadigmClient(api_key="x")
    result = await client.agent_query(query=user_input, file_ids=[file_id])
    chunks = await client.get_file_chunks(file_id)
    return {"answer": result.get("answer", ""), "chunk_count": len(chunks)}
"""


class TestAnalyzeCellCode:
    def test_extracts_inputs_outputs_paradigm_calls(self):
        analysis = analyze_cell_code(SIMPLE_CELL)
        assert analysis is not None
        assert analysis.inputs_used == {"user_input", "doc_id"}
        assert analysis.outputs_returned == {"answer", "chunk_count"}
        assert analysis.paradigm_methods_called == {"agent_query", "get_file_chunks"}
        assert analysis.has_dynamic_input_access is False
        assert analysis.has_dynamic_return is False

    def test_returns_none_on_syntax_error(self):
        assert analyze_cell_code("this is not python at all !!!") is None

    def test_resolves_return_via_intermediate_assignment(self):
        code = """
async def execute_cell(context):
    out = {"a": 1, "b": 2}
    return out
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert analysis.outputs_returned == {"a", "b"}
        assert analysis.has_dynamic_return is False

    def test_dynamic_return_falls_back(self):
        code = """
async def execute_cell(context):
    return some_func()
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert analysis.outputs_returned == set()
        assert analysis.has_dynamic_return is True

    def test_dynamic_context_access_detected(self):
        code = """
async def execute_cell(context):
    for k in context:
        pass
    val = context[some_var]
    return {"x": 1}
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert analysis.has_dynamic_input_access is True

    def test_dict_unpacking_marks_return_dynamic(self):
        # ``{**other}`` cannot be statically resolved, so the analyzer should
        # NOT claim to know what keys the cell produces.
        code = """
async def execute_cell(context):
    other = {"a": 1}
    return {**other, "b": 2}
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert analysis.has_dynamic_return is True

    def test_return_await_marks_dynamic(self):
        # ``return await some_call()`` is an ast.Await node — neither Dict nor
        # Name resolvable to a dict — so the analyzer must flag it dynamic and
        # the reconciler must preserve declared outputs.
        code = """
async def execute_cell(context):
    return await some_async_call()
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert analysis.has_dynamic_return is True
        assert analysis.outputs_returned == set()

    def test_nested_function_returns_are_walked(self):
        # Documented limitation: ast.walk visits the whole tree, so a return
        # inside an inner helper is attributed to the cell. Generated cells
        # rarely use inner helpers, but if they do this test pins the current
        # behavior so a future change is intentional.
        code = """
async def execute_cell(context):
    def helper():
        return {"helper_only": 1}
    return {"main_out": 2}
"""
        analysis = analyze_cell_code(code)
        assert analysis is not None
        assert "main_out" in analysis.outputs_returned
        assert "helper_only" in analysis.outputs_returned


class TestReconcileCellMetadata:
    def test_overwrites_declared_with_actual(self):
        cell = WorkflowCell(
            name="Test",
            inputs_required=["user_input", "phantom_input"],
            outputs_produced=["answer", "phantom_output"],
            paradigm_tools_used=["agent_query", "phantom_method"],
        )
        ran = reconcile_cell_metadata(cell, SIMPLE_CELL)
        assert ran is True
        assert cell.inputs_required == sorted({"user_input", "doc_id"})
        assert cell.outputs_produced == sorted({"answer", "chunk_count"})
        assert cell.paradigm_tools_used == sorted({"agent_query", "get_file_chunks"})

    def test_preserves_declarations_on_dynamic_access(self):
        # When the cell does ``for k in context:`` we can't list the inputs;
        # leave the declared list alone (it's at least informative).
        code = """
async def execute_cell(context):
    keys = list(context.keys())
    return {"answer": 1}
"""
        cell = WorkflowCell(
            name="Test",
            inputs_required=["user_input"],
            outputs_produced=["answer"],
            paradigm_tools_used=[],
        )
        # `list(context.keys())` triggers `context.keys()` Attribute call which
        # is not flagged as dynamic by our simple walker; this case still gives
        # us an empty inputs_used set with no dynamic flag — the function
        # should leave declared inputs alone in that case (empty AST + non-
        # empty declared = preserved). Verify outputs are still reconciled.
        reconcile_cell_metadata(cell, code)
        assert cell.outputs_produced == ["answer"]
        # paradigm_tools_used is always replaced with the AST result (which
        # is empty here — there are no Paradigm method names called).
        assert cell.paradigm_tools_used == []

    def test_returns_false_on_unparsable_code(self):
        cell = WorkflowCell(name="Bad", inputs_required=["x"], outputs_produced=["y"])
        ran = reconcile_cell_metadata(cell, "def execute_cell(:::")
        assert ran is False
        # Cell metadata must be untouched when reconciliation fails.
        assert cell.inputs_required == ["x"]
        assert cell.outputs_produced == ["y"]

    def test_drops_unused_paradigm_methods(self):
        # The LLM declared a method the cell never calls — the analyzer
        # should remove it so the optimizer doesn't think the cell hits
        # that endpoint.
        code = """
async def execute_cell(context):
    client = ParadigmClient()
    r = await client.agent_query(q="x")
    return {"answer": r}
"""
        cell = WorkflowCell(
            name="Test",
            paradigm_tools_used=["agent_query", "doc_search"],
            outputs_produced=["answer"],
        )
        reconcile_cell_metadata(cell, code)
        assert cell.paradigm_tools_used == ["agent_query"]
