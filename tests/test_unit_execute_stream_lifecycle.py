"""Unit tests for the slot-release ``finally`` in ``/execute-stream``.

Issue #29 Part B made the ``active_executions`` slot lifecycle load-bearing:
a duplicate consumer now gets 409, and that 409 only stays correct as long
as the ``finally`` block in ``event_generator`` releases the slot on every
exit path. The existing ``test_execute_stream_releases_slot_after_invalid_workflow``
in ``tests/test_concurrency.py`` only covers the fast-fail branch (workflow
not found). These tests cover the other three:

1. Mid-stream exception inside the executor loop — caught by the outer
   ``except Exception``, ``finally`` must still run.
2. Successful normal completion — ``finally`` runs after all events drain.
3. Client disconnect — generator is cancelled, ``finally`` runs.

All three are exercised against the real FastAPI app via ``TestClient``,
with the planner / cell executor stubbed out so the test stays in the
unit lane (no LLM, no Paradigm, sub-second).
"""

from __future__ import annotations

import json
from typing import AsyncIterator, Dict

import pytest
from fastapi.testclient import TestClient

from api.config import settings
from api.main import (
    active_executions,
    app,
    get_execution_status,
)
from api.workflow.core.executor import workflow_executor
from api.workflow.models import Workflow, WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_TEST_API_KEY = "sk-test-lifecycle"


@pytest.fixture
def client(monkeypatch) -> TestClient:
    """TestClient with the Anthropic key faked.

    ``execute_workflow_stream`` calls ``validate_anthropic_api_key`` at the
    top of the handler; without a key it short-circuits to 503 before the
    slot logic runs. Forcing a non-empty value lets us exercise the
    lifecycle without touching the live key.
    """
    monkeypatch.setattr(settings, "anthropic_api_key", _TEST_API_KEY)
    return TestClient(app)


@pytest.fixture
def fake_workflow(monkeypatch) -> str:
    """Register a fake workflow + plan in ``workflow_executor`` for the test.

    Cleans up the executor's in-memory maps in teardown, and clears any
    leftover ``active_executions`` entry — if a regression skipped the
    ``finally``, the dirty slot would bleed into the next test and mask
    the failure as a teardown error rather than a clear assertion.
    """
    wf = Workflow(id="lifecycle-test-wf", description="lifecycle test")
    cell = WorkflowCell(
        workflow_id=wf.id,
        step_number=1,
        name="cell-1",
        description="stub",
        layer=1,
    )
    plan = WorkflowPlan(workflow_id=wf.id, cells=[cell])

    workflow_executor.workflows[wf.id] = wf
    workflow_executor.workflow_plans[wf.id] = plan
    try:
        yield wf.id
    finally:
        workflow_executor.workflows.pop(wf.id, None)
        workflow_executor.workflow_plans.pop(wf.id, None)
        # Defensive: if the finally under test failed to clean up, drop the
        # stale entry here so the next test isn't poisoned. The assertion
        # in the test itself catches the real regression first.
        active_executions.pop(wf.id, None)


def _install_executor_stub(
    monkeypatch, *, raise_after: int = -1, yield_count: int = 2
) -> None:
    """Replace ``api.main.CellExecutor`` with a stub.

    ``raise_after``: index after which the stub raises ``RuntimeError``;
    ``-1`` means never raise.
    ``yield_count``: total events the stub yields when not raising.
    """
    from api import main as main_module

    class _StubExecutor:
        def __init__(self, *args, **kwargs):
            pass

        async def execute_workflow_stepwise(self, **kwargs) -> AsyncIterator[Dict]:
            for i in range(yield_count):
                if raise_after >= 0 and i > raise_after:
                    raise RuntimeError("simulated mid-stream failure")
                yield {"type": "cell_progress", "index": i}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kwargs) -> AsyncIterator[Dict]:
            # Mirror the stepwise variant so either branch of is_parallel()
            # works; our fixture plan is single-cell so this typically isn't
            # hit, but the stub stays symmetric.
            async for event in self.execute_workflow_stepwise(**kwargs):
                yield event

    monkeypatch.setattr(main_module, "CellExecutor", _StubExecutor)


def _collect_sse_events(response_text: str) -> list[dict]:
    """Parse SSE ``data:`` lines from a TestClient streaming response body."""
    events = []
    for line in response_text.splitlines():
        if line.startswith("data: "):
            try:
                events.append(json.loads(line[len("data: ") :]))
            except json.JSONDecodeError:
                pass
    return events


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_execute_stream_releases_slot_on_mid_stream_exception(
    client: TestClient, fake_workflow: str, monkeypatch
):
    """A RuntimeError inside the executor loop still triggers the finally.

    Why: the outer ``except Exception as e`` clause yields an error event
    but the slot release lives in ``finally``. A regression that moved
    ``mark_execution_completed`` into the success path would leave the
    workflow id permanently 409-blocked after any cell failure.
    """
    _install_executor_stub(monkeypatch, raise_after=0, yield_count=3)

    assert get_execution_status(fake_workflow) is None, (
        "test precondition: slot must be empty before the call"
    )

    response = client.post(
        f"/api/workflows/{fake_workflow}/execute-stream",
        json={"user_input": "x", "attached_file_ids": [], "stream": True},
    )

    assert response.status_code == 200
    events = _collect_sse_events(response.text)
    assert any(e.get("type") == "error" for e in events), (
        f"expected an error event after mid-stream failure; got {events!r}"
    )

    assert get_execution_status(fake_workflow) is None, (
        "slot was not freed after mid-stream exception — finally is broken"
    )


def test_execute_stream_releases_slot_on_successful_completion(
    client: TestClient, fake_workflow: str, monkeypatch
):
    """A successful run leaves active_executions empty so the workflow can re-run.

    Why: complements the mid-stream-exception test. Together they exercise
    both the success-path fall-through and the except-path fall-through
    into the same ``finally``. Re-running the same workflow id afterwards
    must not return 409.
    """
    _install_executor_stub(monkeypatch, raise_after=-1, yield_count=2)

    response1 = client.post(
        f"/api/workflows/{fake_workflow}/execute-stream",
        json={"user_input": "x", "attached_file_ids": [], "stream": True},
    )
    assert response1.status_code == 200, response1.text[:300]

    assert get_execution_status(fake_workflow) is None, (
        "slot was not freed after successful run — finally is broken"
    )

    # Re-run: must succeed (no 409). This is the operator-visible
    # consequence of the slot being released.
    response2 = client.post(
        f"/api/workflows/{fake_workflow}/execute-stream",
        json={"user_input": "x", "attached_file_ids": [], "stream": True},
    )
    assert response2.status_code == 200, (
        f"second run after successful first returned {response2.status_code} "
        f"— slot likely leaked: {response2.text[:300]}"
    )
    assert get_execution_status(fake_workflow) is None


def test_execute_stream_releases_slot_when_client_disconnects(
    client: TestClient, fake_workflow: str, monkeypatch
):
    """Client closing the stream mid-flight still triggers the finally.

    Why: this is the original eval-runner failure mode that issue #29 Part B
    was opened against — a second runner attached while the first was
    streaming, the first's connection was torn down on the second's
    arrival, and the slot stayed registered. The ``finally`` block must
    fire when the generator is cancelled, not only when it returns
    normally.
    """
    _install_executor_stub(monkeypatch, raise_after=-1, yield_count=50)

    # Open the stream and consume only the first event, then exit the
    # context manager — this closes the client connection. TestClient
    # propagates the disconnect to Starlette, which cancels the
    # generator; ``finally`` should release the slot.
    with client.stream(
        "POST",
        f"/api/workflows/{fake_workflow}/execute-stream",
        json={"user_input": "x", "attached_file_ids": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if line.startswith("data: "):
                break  # received one event, now disconnect

    # Re-run must succeed: no 409. This is the practical assertion — if the
    # slot leaked, the second request would 409 with "already being executed".
    response2 = client.post(
        f"/api/workflows/{fake_workflow}/execute-stream",
        json={"user_input": "x", "attached_file_ids": [], "stream": True},
    )
    assert response2.status_code != 409, (
        f"second request after client disconnect got 409 — slot leaked. "
        f"Body: {response2.text[:300]}"
    )
    assert get_execution_status(fake_workflow) is None
