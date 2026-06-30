"""Unit tests for cell-generator log severity around the retry loop.

Issue #28A: when ``CellCodeGenerator.generate_cell_code`` retries internally,
its log severities must accurately reflect the outcome.

- A first-attempt success must not emit WARNING or ERROR.
- A failed-then-succeeded retry must emit WARNING for the intermediate failure
  and an INFO summary about the successful recovery — but NOT ERROR, because
  the overall outcome is success.
- An all-retries-exhausted failure must not emit ERROR from the generator
  itself; the caller decides whether the overall workflow outcome warrants an
  ERROR. The status quo conflated "intermediate retry failed" with "overall
  generation failed", which painted passing eval runs as broken in the logs.
"""

import logging
from unittest.mock import MagicMock

import pytest

from api.workflow.cell.generator import CellCodeGenerator
from api.workflow.models import CellStatus, WorkflowCell


# Module under test logs through this logger; tests scope caplog to it so
# unrelated framework noise doesn't pollute the assertions.
GEN_LOGGER = "api.workflow.cell.generator"

VALID_CELL_CODE = (
    "import asyncio\n\nasync def execute_cell(context):\n    return {'x': 1}\n"
)

# Missing ``execute_cell`` → triggers _validate_code failure path without
# tripping a SyntaxError (some retries change the surface error, this keeps
# the failure mode stable across attempts).
INVALID_CELL_CODE = (
    "import asyncio\n\nasync def something_else(context):\n    return {}\n"
)


def _make_generator() -> CellCodeGenerator:
    """Build the generator without instantiating the real Anthropic client.

    Tests inject a MagicMock-shaped ``anthropic_client`` directly to avoid
    network calls and to stage deterministic responses.
    """
    g = CellCodeGenerator.__new__(CellCodeGenerator)
    g.anthropic_client = MagicMock()
    return g


def _mk_response(text: str) -> MagicMock:
    """Shape an Anthropic ``messages.create`` return so ``response.content[0].text`` works."""
    response = MagicMock()
    response.content = [MagicMock(text=text)]
    return response


def _make_cell() -> WorkflowCell:
    return WorkflowCell(
        id="c1",
        step_number=1,
        name="Test cell",
        description="Test cell",
        layer=1,
        inputs_required=[],
        outputs_produced=["x"],
        status=CellStatus.PENDING,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_first_attempt_success_emits_no_warning_no_error(caplog):
    """Happy path: no WARNING or ERROR from the generator when the first attempt validates.

    Guards against accidental noise being added to the success path during refactors.
    """
    g = _make_generator()
    g.anthropic_client.messages.create.return_value = _mk_response(
        "```python\n" + VALID_CELL_CODE + "```"
    )

    with caplog.at_level(logging.DEBUG, logger=GEN_LOGGER):
        code = await g.generate_cell_code(
            cell=_make_cell(),
            available_context={},
            workflow_description="t",
        )

    assert "async def execute_cell" in code
    warnings = [
        r
        for r in caplog.records
        if r.name == GEN_LOGGER and r.levelno == logging.WARNING
    ]
    errors = [
        r for r in caplog.records if r.name == GEN_LOGGER and r.levelno >= logging.ERROR
    ]
    assert not warnings, "First-attempt success must not WARN. Got: {}".format(
        [r.getMessage() for r in warnings]
    )
    assert not errors, "First-attempt success must not ERROR. Got: {}".format(
        [r.getMessage() for r in errors]
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_success_after_one_retry_emits_warning_and_info_but_no_error(caplog):
    """Eventual success must not be reported as ERROR.

    Reproduces the exact symptom from the eval sweep (#28A): a cell that fails
    validation once then validates on retry was previously logged with two
    ERROR lines, making the workflow look broken in logs even though it
    passed. The fix demotes the terminal log and adds an INFO summary.
    """
    g = _make_generator()
    g.anthropic_client.messages.create.side_effect = [
        _mk_response("```python\n" + INVALID_CELL_CODE + "```"),
        _mk_response("```python\n" + VALID_CELL_CODE + "```"),
    ]

    with caplog.at_level(logging.DEBUG, logger=GEN_LOGGER):
        code = await g.generate_cell_code(
            cell=_make_cell(),
            available_context={},
            workflow_description="t",
        )

    assert "async def execute_cell" in code

    gen_records = [r for r in caplog.records if r.name == GEN_LOGGER]
    warnings = [r for r in gen_records if r.levelno == logging.WARNING]
    errors = [r for r in gen_records if r.levelno >= logging.ERROR]
    infos = [r for r in gen_records if r.levelno == logging.INFO]

    # Per-attempt failure → WARNING with attempt-number context.
    assert any("attempt 1" in r.getMessage() for r in warnings), (
        "Expected WARNING for failed attempt 1, got warnings: {}".format(
            [r.getMessage() for r in warnings]
        )
    )

    # No ERROR — the overall outcome was success.
    assert not errors, (
        "Successful retry must not emit ERROR from generator. Got: {}".format(
            [r.getMessage() for r in errors]
        )
    )

    # An INFO summary surfaces the operational story (retry succeeded) without
    # the dramatic ERROR that misled log readers in the sweep.
    assert any(
        "retry" in r.getMessage().lower()
        and (
            "succeeded" in r.getMessage().lower() or "success" in r.getMessage().lower()
        )
        for r in infos
    ), "Expected INFO summary mentioning successful retry. Got infos: {}".format(
        [r.getMessage() for r in infos]
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_all_retries_exhausted_emits_no_error_from_generator(caplog):
    """When internal retries are exhausted, the generator must still not log ERROR.

    The caller (executor or main.py) holds the context to decide whether the
    overall workflow outcome warrants an ERROR — it already logs one in its
    own except branch. The generator emitting its own ERROR is the duplicate
    that confused log readers in issue #28A's evidence section.
    """
    g = _make_generator()
    g.anthropic_client.messages.create.side_effect = [
        _mk_response("```python\n" + INVALID_CELL_CODE + "```"),
        _mk_response("```python\n" + INVALID_CELL_CODE + "```"),
    ]

    with caplog.at_level(logging.DEBUG, logger=GEN_LOGGER):
        with pytest.raises(Exception, match="Failed to generate code for cell"):
            await g.generate_cell_code(
                cell=_make_cell(),
                available_context={},
                workflow_description="t",
            )

    errors = [
        r for r in caplog.records if r.name == GEN_LOGGER and r.levelno >= logging.ERROR
    ]
    assert not errors, (
        "Generator must not emit ERROR even when its internal retries exhaust; "
        "the caller decides whether the overall outcome is a failure. Got: {}".format(
            [r.getMessage() for r in errors]
        )
    )
