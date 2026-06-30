"""
Unit tests for the planner's tool_use schema and post-receipt validation.

These tests verify two contracts:
  1. The PLANNING_TOOL JSON Schema declares every optimizer-critical field as
     required (success_criteria, outputs_produced, etc.). If a future refactor
     accidentally drops one, these tests fail.
  2. The post-receipt validator rejects responses with empty/missing critical
     fields with a useful repair-feedback string. With the validator in place,
     a flaky tool_use response gets one retry rather than silently producing
     a degraded plan.
"""

import pytest

from api.workflow.cell.planner import (
    PLANNING_TOOL,
    WorkflowPlanner,
    _MIN_SUCCESS_CRITERIA_LEN,
    _MIN_TITLE_LEN,
    _MAX_TITLE_LEN,
)

pytestmark = pytest.mark.unit


REQUIRED_CELL_FIELDS = {
    "step_number",
    "layer",
    "sublayer_index",
    "name",
    "description",
    "depends_on",
    "inputs_required",
    "outputs_produced",
    "paradigm_tools_used",
    "success_criteria",
}


class TestPlanningToolSchema:
    def test_top_level_required_fields(self):
        required = set(PLANNING_TOOL["input_schema"]["required"])
        assert "cells" in required
        assert "shared_context_schema" in required
        assert "title" in required, (
            "title must be a top-level required field so the planner always emits "
            "a clear workflow title in the same tool_use call (zero extra cost)"
        )

    def test_title_schema_constraints(self):
        """The schema-level minLength/maxLength must match the post-receipt validator's
        floors so the model receives a consistent expectation in both channels."""
        title_schema = PLANNING_TOOL["input_schema"]["properties"]["title"]
        assert title_schema["type"] == "string"
        assert title_schema.get("minLength", 0) == _MIN_TITLE_LEN
        assert title_schema.get("maxLength", 0) == _MAX_TITLE_LEN

    def test_every_critical_cell_field_is_required(self):
        cell_required = set(
            PLANNING_TOOL["input_schema"]["properties"]["cells"]["items"]["required"]
        )
        missing = REQUIRED_CELL_FIELDS - cell_required
        assert not missing, "PLANNING_TOOL schema dropped required fields: {}".format(
            missing
        )

    def test_outputs_produced_has_min_items(self):
        outputs_schema = PLANNING_TOOL["input_schema"]["properties"]["cells"]["items"][
            "properties"
        ]["outputs_produced"]
        assert outputs_schema.get("minItems", 0) >= 1, (
            "outputs_produced must require at least one item — every cell must produce something"
        )

    def test_success_criteria_has_min_length_hint(self):
        sc_schema = PLANNING_TOOL["input_schema"]["properties"]["cells"]["items"][
            "properties"
        ]["success_criteria"]
        # Anthropic uses minLength as a hint to the model. The post-receipt
        # validator enforces the actual floor — but the schema should still
        # signal the expectation.
        assert sc_schema.get("minLength", 0) >= 1


def _good_cell(**overrides):
    cell = {
        "step_number": 1,
        "layer": 1,
        "sublayer_index": 1,
        "name": "Search Docs",
        "description": "1. Search documents using agent_query\n2. Return matches",
        "depends_on": [],
        "inputs_required": ["user_input"],
        "outputs_produced": ["search_results"],
        "paradigm_tools_used": ["agent_query"],
        "success_criteria": (
            "- Must return dict with 'search_results' key\n"
            "- Results should be a list with at least one match for typical queries"
        ),
    }
    cell.update(overrides)
    return cell


def _good_plan(**overrides):
    plan = {
        "title": "Document Search Workflow",
        "cells": [_good_cell()],
        "shared_context_schema": {"user_input": "str", "search_results": "List[Dict]"},
    }
    plan.update(overrides)
    return plan


class TestValidateToolInput:
    """Exercises the post-receipt repair-feedback generator."""

    @pytest.fixture
    def planner(self):
        # No real Anthropic client needed — we only use the validator method.
        return WorkflowPlanner.__new__(WorkflowPlanner)

    def test_accepts_well_formed_plan(self, planner):
        assert planner._validate_tool_input(_good_plan()) is None

    def test_rejects_empty_success_criteria(self, planner):
        plan = _good_plan(cells=[_good_cell(success_criteria="")])
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "success_criteria" in feedback

    def test_rejects_too_short_success_criteria(self, planner):
        plan = _good_plan(cells=[_good_cell(success_criteria="ok")])
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "success_criteria" in feedback
        assert str(_MIN_SUCCESS_CRITERIA_LEN) in feedback

    def test_rejects_empty_outputs_produced(self, planner):
        plan = _good_plan(cells=[_good_cell(outputs_produced=[])])
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "outputs_produced" in feedback

    def test_rejects_missing_shared_context_schema(self, planner):
        plan = _good_plan()
        plan.pop("shared_context_schema")
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "shared_context_schema" in feedback

    def test_rejects_empty_cells_list(self, planner):
        plan = _good_plan(cells=[])
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "cells" in feedback

    def test_collects_multiple_violations(self, planner):
        """Validator should surface every problem at once so the retry can fix all."""
        plan = _good_plan(
            cells=[
                _good_cell(success_criteria="", outputs_produced=[]),
                _good_cell(name="", description="x"),
            ]
        )
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        # Three problems on cell 1, two on cell 2 — at minimum mention several.
        assert feedback.count(";") >= 2

    def test_rejects_missing_title(self, planner):
        """Title is required so the workflow always lands with a real name in
        the saved-workflows list and the final report — not the truncated
        description fallback."""
        plan = _good_plan()
        plan.pop("title")
        feedback = planner._validate_tool_input(plan)
        assert feedback is not None
        assert "title" in feedback

    def test_rejects_empty_title(self, planner):
        """An empty/whitespace title is as bad as a missing one for the user-facing list."""
        feedback = planner._validate_tool_input(_good_plan(title="   "))
        assert feedback is not None
        assert "title" in feedback

    def test_rejects_too_short_title(self, planner):
        """A two-character title is not a meaningful workflow name."""
        feedback = planner._validate_tool_input(_good_plan(title="Hi"))
        assert feedback is not None
        assert "title" in feedback

    def test_rejects_overlong_title(self, planner):
        """A 200-char title would blow up the saved-workflows list UI; cap it."""
        feedback = planner._validate_tool_input(_good_plan(title="x" * 200))
        assert feedback is not None
        assert "title" in feedback
        assert str(_MAX_TITLE_LEN) in feedback

    def test_accepts_normal_title(self, planner):
        """Sanity check that a plausible title round-trips clean — guards against
        an over-eager regex regression rejecting good titles."""
        assert (
            planner._validate_tool_input(_good_plan(title="UGAP Compliance Check"))
            is None
        )
