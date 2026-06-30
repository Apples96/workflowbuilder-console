"""
Unit tests for CellOutputEvaluator evaluation + retry logic.

These guard the scoring threshold, retry count, and history-accumulation
contract so regressions are caught without running the full live eval suite.
"""

import copy
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.workflow.cell.evaluator import CellOutputEvaluator, EvaluationResult, ExampleOutput
from api.workflow.cell.executor import CellExecutor
from api.workflow.models import CellStatus, WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit

THRESHOLD = 0.6
MAX_RETRIES = 2


def _eval_result(score: float, is_valid: bool) -> EvaluationResult:
    return EvaluationResult(is_valid=is_valid, score=score, feedback="feedback", issues=[])


def _make_executor(eval_side_effect, max_retries: int = MAX_RETRIES) -> CellExecutor:
    """Build a CellExecutor whose Anthropic evaluation call is mocked.

    Uses object.__new__ to skip __init__ and avoid real API client creation.
    Fragile: if CellExecutor.__init__ gains new attrs, tests will surface an
    AttributeError from deep inside the SUT rather than here.
    """
    executor = object.__new__(CellExecutor)
    executor.max_cell_execution_time = 30
    executor.max_retry_attempts = 1
    executor.max_evaluation_retries = max_retries
    executor.min_eval_score_to_proceed = THRESHOLD
    executor.paradigm_api_key = "test"
    executor.agent_id = None
    executor.available_tools = None
    executor.cell_generator = MagicMock()
    evaluator = MagicMock()
    evaluator.evaluate_smoke_test_output = AsyncMock(side_effect=eval_side_effect)
    executor.cell_evaluator = evaluator
    executor._execute_cell_with_retry = AsyncMock(
        return_value={"output": "test output", "variables": {}}
    )
    executor.fix_cell_code = AsyncMock(
        return_value="async def execute_cell(context): return {}"
    )
    executor.fix_cell_code_from_evaluation = AsyncMock(
        return_value="async def execute_cell(context): return {}"
    )
    return executor


def _make_cell() -> WorkflowCell:
    return WorkflowCell(
        name="test_cell",
        description="test cell",
        step_number=1,
        layer=1,
        inputs_required=[],
        outputs_produced=["result"],
        paradigm_tools_used=[],
        generated_code="async def execute_cell(context): return {'result': 'ok'}",
        use_saved_code=True,
    )


def _make_plan(cell: WorkflowCell) -> WorkflowPlan:
    return WorkflowPlan(
        workflow_id="wf-test",
        description="test workflow",
        cells=[cell],
    )


def _make_smoke_test_output() -> ExampleOutput:
    return ExampleOutput(
        example_id="test",
        user_input="test",
        output_text="",
        output_variables={},
        formatted_variables={},
    )


EXAMPLES = [{"id": "ex-1", "user_input": "hello"}]
WORKFLOW_DESC = "test workflow"


async def _run(executor: CellExecutor, cell: WorkflowCell) -> dict:
    return await executor._execute_cell_with_all_examples(
        cell=cell,
        examples=EXAMPLES,
        example_contexts=[{"user_input": "hello"}],  # fresh copy — executor mutates this in place
        workflow_description=WORKFLOW_DESC,
        plan=_make_plan(cell),
    )


@pytest.mark.asyncio
class TestCellOutputEvaluatorRetry:
    """Evaluation scoring, retry, and history-accumulation behaviour."""

    async def test_score_above_threshold_on_first_attempt_passes(self):
        """An is_valid=True result on the first attempt marks the cell COMPLETED immediately — score is stored as metadata only."""
        cell = _make_cell()
        executor = _make_executor([_eval_result(0.8, is_valid=True)])

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        executor.cell_evaluator.evaluate_smoke_test_output.assert_called_once()
        assert cell.evaluation_score == 0.8
        assert cell.evaluation_attempts == 1
        assert cell.evaluation_history is None

    async def test_score_below_threshold_triggers_retry(self):
        """An is_valid=False result on attempt 1 triggers a retry; evaluator called exactly twice when attempt 2 returns is_valid=True."""
        cell = _make_cell()
        executor = _make_executor([
            _eval_result(0.4, is_valid=False),
            _eval_result(0.8, is_valid=True),
        ])

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        assert executor.cell_evaluator.evaluate_smoke_test_output.call_count == 2
        assert executor.fix_cell_code_from_evaluation.call_count == 1

    async def test_score_at_exact_threshold_passes(self):
        """Score exactly 0.6 with is_valid=False passes on the single attempt when max_retries=1 — >= boundary is inclusive."""
        cell = _make_cell()
        executor = _make_executor([_eval_result(0.6, is_valid=False)], max_retries=1)

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        assert cell.evaluation_score == 0.6
        assert cell.evaluation_attempts == 1
        executor.fix_cell_code_from_evaluation.assert_not_called()

    @pytest.mark.parametrize("max_retries", [1, 2])
    async def test_max_retries_with_low_score_marks_cell_failed(self, max_retries):
        """Score 0.3 after all retries exhausted marks the cell FAILED regardless of retry count."""
        cell = _make_cell()
        executor = _make_executor(
            [_eval_result(0.3, is_valid=False)] * max_retries,
            max_retries=max_retries,
        )

        await _run(executor, cell)

        assert cell.status == CellStatus.FAILED
        # With max_retries=1 the threshold fires on the first attempt — fixer never called.
        # With max_retries=2, attempt 1 triggers one fixer call before attempt 2 also fails.
        assert executor.fix_cell_code_from_evaluation.call_count == max_retries - 1

    @pytest.mark.parametrize("max_retries", [1, 2])
    async def test_max_retries_with_borderline_score_passes(self, max_retries):
        """Score 0.6 at max retries completes the cell — the threshold is >= not >."""
        cell = _make_cell()
        executor = _make_executor(
            [_eval_result(0.6, is_valid=False)] * max_retries,
            max_retries=max_retries,
        )

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        assert executor.fix_cell_code_from_evaluation.call_count == max_retries - 1

    async def test_evaluation_history_accumulates_across_retries(self):
        """Each failed attempt is recorded; the code-fixer receives all prior attempts on each call."""
        captured_histories: list = []

        cell = _make_cell()
        executor = _make_executor(
            [
                _eval_result(0.3, is_valid=False),
                _eval_result(0.3, is_valid=False),
                _eval_result(0.9, is_valid=True),
            ],
            max_retries=3,
        )

        async def _capture_fix(**kwargs):
            captured_histories.append(copy.deepcopy(kwargs["evaluation_history"]))
            return "async def execute_cell(context): return {}"

        executor.fix_cell_code_from_evaluation = AsyncMock(side_effect=_capture_fix)

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        assert cell.evaluation_score == 0.9
        assert cell.evaluation_history is not None
        assert len(cell.evaluation_history) == 2
        assert cell.evaluation_history[0]["attempt"] == 1
        assert cell.evaluation_history[1]["attempt"] == 2

        assert len(captured_histories) == 2
        # First call: only attempt 1 in history
        assert len(captured_histories[0]) == 1
        assert captured_histories[0][0]["attempt"] == 1
        # Second call: attempts 1 and 2 in history
        assert len(captured_histories[1]) == 2
        assert captured_histories[1][0]["attempt"] == 1
        assert captured_histories[1][1]["attempt"] == 2

    async def test_execution_error_at_max_retries_marks_cell_failed(self):
        """An execution exception at the last retry marks the cell FAILED without calling the evaluator."""
        cell = _make_cell()
        executor = _make_executor([], max_retries=1)
        executor._execute_cell_with_retry = AsyncMock(
            side_effect=RuntimeError("execution failed")
        )

        await _run(executor, cell)

        assert cell.status == CellStatus.FAILED
        executor.cell_evaluator.evaluate_smoke_test_output.assert_not_called()

    async def test_execution_error_on_first_attempt_calls_fix_and_proceeds(self):
        """An execution error on attempt 1 of 2 calls fix_cell_code then completes on attempt 2."""
        cell = _make_cell()
        executor = _make_executor([_eval_result(0.8, is_valid=True)], max_retries=2)
        executor._execute_cell_with_retry = AsyncMock(side_effect=[
            RuntimeError("execution failed"),
            {"output": "test output", "variables": {}},
        ])

        await _run(executor, cell)

        assert cell.status == CellStatus.COMPLETED
        executor.fix_cell_code.assert_called_once()

    async def test_code_generation_failure_marks_cell_failed(self):
        """A code generation exception marks the cell FAILED before the evaluation loop runs."""
        cell = WorkflowCell(
            name="test_cell",
            description="test cell",
            step_number=1,
            layer=1,
            inputs_required=[],
            outputs_produced=["result"],
            paradigm_tools_used=[],
            # use_saved_code=False (default) — triggers the generate_cell_code path
        )
        executor = _make_executor([], max_retries=1)
        executor.cell_generator.generate_cell_code = AsyncMock(
            side_effect=RuntimeError("LLM unavailable")
        )

        await _run(executor, cell)

        assert cell.status == CellStatus.FAILED
        executor.cell_evaluator.evaluate_smoke_test_output.assert_not_called()


@pytest.mark.asyncio
class TestCellOutputEvaluatorFallback:
    """Direct CellOutputEvaluator tests for the exception-handling fallback paths."""

    async def test_anthropic_api_error_returns_is_valid_true(self):
        """Any Anthropic API error silently returns is_valid=True (score 1.0), promoting the cell.

        Guards evaluator.py:138-144. If the fallback changes to is_valid=False this test fails
        intentionally to force a deliberate review of the eval-loop consequence.
        """
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = RuntimeError("API timeout")
        evaluator = CellOutputEvaluator(anthropic_client=mock_client)

        result = await evaluator.evaluate_smoke_test_output(
            cell=_make_cell(),
            smoke_test_output=_make_smoke_test_output(),
            workflow_description="test",
            cell_code="async def execute_cell(context): return {}",
        )

        assert result.is_valid is True
        assert result.score == 1.0

    async def test_malformed_api_response_returns_is_valid_true(self):
        """A malformed API response (unparseable content) silently returns is_valid=True via _parse_tool_use_response's own fallback.

        Guards evaluator.py:544-550 — a second independent silent-promotion path distinct from
        the outer API-error catch (which produces "Evaluation skipped due to error: ...").
        """
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.content = None  # triggers TypeError inside _parse_tool_use_response
        mock_client.messages.create.return_value = mock_response
        evaluator = CellOutputEvaluator(anthropic_client=mock_client)

        result = await evaluator.evaluate_smoke_test_output(
            cell=_make_cell(),
            smoke_test_output=_make_smoke_test_output(),
            workflow_description="test",
            cell_code="async def execute_cell(context): return {}",
        )

        assert result.is_valid is True
        assert result.score == 1.0
        assert "Could not parse" in result.feedback


class TestTruncateWithNotice:
    """Guard against the 2026-05-23 regression where _truncate_with_notice crashed
    with `unmatched '{' in format spec` when cell output exceeded max_chars and
    contained literal `{` characters (JSON, dicts, LLM output).

    Root cause was building the truncation notice via .format() on a string that
    had been concatenated with the raw cell-output prefix — so .format() parsed
    `{` from the cell output as format placeholders. Fix is to use concatenation
    for the entire notice."""

    def _make_evaluator(self) -> CellOutputEvaluator:
        evaluator = object.__new__(CellOutputEvaluator)
        evaluator.anthropic_client = MagicMock()
        evaluator.max_evaluation_retries = MAX_RETRIES
        return evaluator

    def test_truncate_passes_through_when_under_limit(self):
        """Short text must be returned untouched, with no truncation marker."""
        ev = self._make_evaluator()
        text = '{"key": "value"}'
        assert ev._truncate_with_notice(text, max_chars=1000, label="x") == text

    def test_truncate_with_json_braces_does_not_crash(self):
        """The original bug: text > max_chars containing `{` and `}` must not raise
        `unmatched '{' in format spec`. This is the specific regression."""
        ev = self._make_evaluator()
        # Build text that contains JSON-shaped braces and exceeds max_chars.
        # Nested braces (`{"a": {"b": ...}}`) is the pattern that was crashing.
        text = '{"principles": [' + ('{"id": "p1", "name": "x", "nested": {"k": "v"}}, ' * 200) + ']}'
        assert len(text) > 4000
        result = ev._truncate_with_notice(text, max_chars=4000, label="output variables")
        assert result.startswith(text[:4000])
        assert "[TRUNCATED:" in result
        assert "4000" in result  # max_chars
        assert str(len(text)) in result  # total chars
        assert "output variables" in result  # label

    def test_truncate_with_format_placeholders_does_not_crash(self):
        """Cell output that literally contains `{name}`-style placeholders must also
        not crash — these would have been parsed as format specs by the old code."""
        ev = self._make_evaluator()
        text = "Found {key}: {value} pairs. " * 500
        assert len(text) > 4000
        result = ev._truncate_with_notice(text, max_chars=4000, label="printed output")
        assert "{key}" in result[:4100]
        assert "[TRUNCATED:" in result
