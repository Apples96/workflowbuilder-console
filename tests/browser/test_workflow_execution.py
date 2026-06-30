"""Browser-level tests for the main workflow execution UI.

Four scenarios covering the product's golden path:
describe → plan → stream cells → see outputs.

1. test_workflow_creation_renders_cell_plan
   Submitting a description must render at least one .cell-item in the DOM.
   Guards: plan creation → initializeCellProgressDisplay → cells visible.

2. test_cell_status_transitions_during_execution
   At least one cell must log code generation then reach completed during
   streaming. Guards the SSE event → handleEvaluationEvent → log/DOM path.

3. test_execution_complete_autosave_notification
   After a full run the auto-saved workflow must appear in the
   saved-workflows panel. Guards: workflow_completed → loadSavedWorkflowsList
   → panel refresh.

4. test_stop_execution_button_halts_streaming
   Clicking Stop when isExecuting is true must send a POST /stop request and
   return the Run-All button to idle. Guards: stopAllExecution → stopExecution
   guard → POST /stop → button returns idle.

Run once: pip install -r requirements-dev.txt && playwright install chromium
Run suite: pytest tests/browser/test_workflow_execution.py
"""

from __future__ import annotations

import json
import os

import pytest

pytest.importorskip(
    "playwright.sync_api",
    reason="install pytest-playwright + run `playwright install chromium` to enable browser tests",
)

from playwright.sync_api import Page, Route, expect

# Skip every test in this module when no real API key is available — the
# suite hits live LLM APIs and will fail with auth errors without one.
pytestmark = pytest.mark.skipif(
    not os.environ.get("LIGHTON_API_KEY"),
    reason="real LIGHTON_API_KEY required",
)

# A description that produces 1–2 pure-Python cells with no Paradigm document
# operations, so the full create-and-execute cycle completes in well under the
# 120-second per-test budget even on a cold LLM.
_DESCRIPTION = (
    "Compute 1+2+3+4+5 in Python and return the integer result. "
    "Use only Python arithmetic — no files or external APIs needed."
)

# Label on the Generate button when idle. Extracted here so a label change has
# exactly one place to update in the test file.
_GENERATE_LABEL = "▶ Generate"

# Log text emitted by the cell_generating SSE handler (index.html). Extracted
# so a wording change has exactly one place to update.
_GENERATING_LOG_TEXT = "Generating code"

# How long to allow for a single LLM-backed operation (plan creation,
# code generation). 90 s is generous for a 1-cell workflow on warm APIs.
_LLM_TIMEOUT_MS = 90_000
# Extra budget for a full create+execute cycle.
_FULL_CYCLE_TIMEOUT_MS = 120_000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_workflow(page: Page) -> None:
    """Trigger createWorkflow() directly, bypassing the enhance/review stages.

    Sets workflowDescription (the field createWorkflow reads) and calls the JS
    function that POSTs to /workflows-cell-based.  Awaiting the evaluate call
    blocks Python until the LLM returns the plan and the cell DOM is rendered.

    Throws from inside JS (with logsContainer content) when currentWorkflowId
    is null after createWorkflow() returns, so failures surface a diagnostic
    rather than a bare PlaywrightError with no context.
    """
    page.evaluate(
        """
        async (desc) => {
            document.getElementById('workflowDescription').value = desc;
            document.getElementById('rawWorkflowDescription').value = desc;
            await createWorkflow();
            if (!currentWorkflowId) {
                const logs = document.getElementById('logsContainer')?.innerText ?? '(no logs)';
                throw new Error(
                    'createWorkflow() completed but currentWorkflowId is null/empty. Logs: ' + logs
                );
            }
        }
        """,
        _DESCRIPTION,
    )


def _start_execution(page: Page) -> None:
    """Fire executeCellBasedMultiExample without awaiting (runs in background JS).

    Fire-and-forget is intentional: test 2 needs execution to be in-flight
    while Python polls the DOM. Awaiting would block Python until completion.

    executeCellBasedMultiExample properly sets isExecuting=true at entry and
    resets it in a finally block.

    testExamples is set to a single minimal entry required by the function's
    API payload mapping; the workflow itself is description-only and ignores
    the user_input field.
    """
    page.evaluate(
        """
        () => {
            testExamples = [{id: '1', query: 'run', fileIds: [], files: []}];
            executeCellBasedMultiExample();
        }
        """
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_workflow_creation_renders_cell_plan(
    configured_page: Page,
    backend_with_auth,
):
    """Submitting a workflow description must render at least one cell in the plan.

    Guards initializeCellProgressDisplay: after createWorkflow() resolves,
    .cell-item elements must be in the DOM regardless of execution state.
    """
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    _create_workflow(configured_page)

    expect(configured_page.locator(".cell-item").first).to_be_visible(
        timeout=_LLM_TIMEOUT_MS
    )


def test_cell_status_transitions_during_execution(
    configured_page: Page,
    backend_with_auth,
):
    """At least one cell must log code generation then reach completed during a run.

    Guards the SSE → handleEvaluationEvent → log/DOM path:
    cell_generating logs "Generating code" (index.html:5156);
    cell_completed sets CSS class 'completed' via updateCellDisplay (index.html:5272).

    The log text check is stable (text is only appended). The .completed class
    check proves updateCellDisplay ran — not just addLog — without racing against
    the transient .generating state, which is replaced by .ready in the same
    synchronous SSE-batch iteration before any browser render frame.
    """
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    page_errors: list[str] = []
    configured_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

    _create_workflow(configured_page)
    expect(configured_page.locator(".cell-item").first).to_be_visible(
        timeout=_LLM_TIMEOUT_MS
    )

    _start_execution(configured_page)

    # Log text "Generating code" appears on the cell_generating SSE event —
    # confirms the SSE stream has started and code generation is under way.
    expect(configured_page.locator("#logsContainer")).to_contain_text(
        _GENERATING_LOG_TEXT, timeout=_LLM_TIMEOUT_MS
    )

    # A cell must eventually reach completed — proves updateCellDisplay was called
    # (addLog alone cannot set the .completed CSS class).
    expect(configured_page.locator(".cell-item.completed").first).to_be_visible(
        timeout=_FULL_CYCLE_TIMEOUT_MS
    )

    assert not page_errors, f"unexpected browser errors during execution: {page_errors}"


def test_execution_complete_autosave_notification(
    configured_page: Page,
    backend_with_auth,
):
    """After a full run the auto-saved workflow must appear in the saved-workflows panel.

    Guards: workflow_completed SSE → backend _autosave_workflow → frontend
    loadSavedWorkflowsList → .saved-workflow-row rendered in the panel.

    backend_with_auth is session-scoped so prior tests may have already
    saved rows. We capture the count before execution and assert it grows
    by exactly 1 to avoid false positives from leftover rows.
    """
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    page_errors: list[str] = []
    configured_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

    # Double-refresh with a short wait to drain any in-flight autosaves from
    # tests 1 and 2 (backend_with_auth shares a DB across the session).
    configured_page.evaluate("async () => { await loadSavedWorkflowsList(); }")
    configured_page.wait_for_timeout(2_000)
    configured_page.evaluate("async () => { await loadSavedWorkflowsList(); }")
    rows_before = configured_page.locator(".saved-workflow-row").count()

    _create_workflow(configured_page)
    expect(configured_page.locator(".cell-item").first).to_be_visible(
        timeout=_LLM_TIMEOUT_MS
    )

    # Await full execution — Python blocks until the SSE stream closes, which
    # happens only after the backend has run _autosave_workflow.
    configured_page.evaluate(
        """
        async () => {
            testExamples = [{id: '1', query: 'run', fileIds: [], files: []}];
            await executeCellBasedMultiExample();
        }
        """
    )

    # Explicitly re-fetch the list after the SSE stream has fully closed so
    # _autosave_workflow has completed on the server side before we count.
    configured_page.evaluate("async () => { await loadSavedWorkflowsList(); }")

    # Exactly one new row must have been saved by this test's execution.
    expect(configured_page.locator(".saved-workflow-row")).to_have_count(
        rows_before + 1, timeout=10_000
    )

    # Open the panel to visually confirm the new row. toggleSavedWorkflowsPanel
    # is a true toggle — only click the header if the panel is currently closed.
    if not configured_page.locator("#savedWorkflowsPanel.expanded").count():
        configured_page.click(".saved-workflows-header")
    expect(configured_page.locator(".saved-workflow-row").first).to_be_visible(
        timeout=5_000
    )

    assert not page_errors, (
        f"unexpected browser errors during autosave test: {page_errors}"
    )


def test_stop_execution_button_halts_streaming(
    configured_page: Page,
    backend_with_auth,
):
    """Clicking Stop when execution is in-flight must send POST /stop and return the UI to idle.

    Guards stopExecution (called by stopAllExecution): the isExecuting+currentWorkflowId
    gate lives in stopExecution(). The /stop endpoint is stubbed via page.route() so
    the test is not sensitive to LLM speed or backend execution timing — a fast-cached
    cell can complete before the real backend /stop can be reached.

    "Stop request sent" at index.html:4908 is only logged after the /stop stub
    returns success, proving the frontend stop flow executed end-to-end.
    """
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    page_errors: list[str] = []
    configured_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

    _create_workflow(configured_page)
    expect(configured_page.locator(".cell-item").first).to_be_visible(
        timeout=_LLM_TIMEOUT_MS
    )

    # Stub the /stop endpoint so it returns success instantly regardless of
    # whether a real execution is registered on the backend.
    _STOP_RESPONSE = json.dumps(
        {
            "success": True,
            "message": "Execution will stop after current cell completes",
        }
    )

    def _handle_stop(route: Route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=_STOP_RESPONSE,
        )

    configured_page.route("**/stop", _handle_stop)

    # Set isExecuting=true directly so the stopExecution guard passes without
    # requiring real execution to be in-flight.
    configured_page.evaluate("() => { isExecuting = true; }")

    configured_page.click("#stopAllButton")

    # "Stopping execution..." is logged inside stopExecution() after the
    # isExecuting && currentWorkflowId guard — proves the guard cleared.
    expect(configured_page.locator("#logsContainer")).to_contain_text(
        "Stopping execution", timeout=5_000
    )

    # "Stop request sent" is logged only after the /stop stub returns success —
    # proves the POST was made and the success branch executed.
    expect(configured_page.locator("#logsContainer")).to_contain_text(
        "Stop request sent", timeout=5_000
    )

    # Run-All button must return to idle after the 500 ms setTimeout in
    # stopAllExecution completes: updateRunAllButton('stopping') → 'idle'.
    expect(configured_page.locator("#runAllButton")).to_have_text(
        _GENERATE_LABEL, timeout=5_000
    )

    assert not page_errors, f"unexpected browser errors during stop test: {page_errors}"
