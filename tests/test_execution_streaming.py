"""Integration tests for the SSE contract on ``/execute-stream`` and
the path that observes ``/stop`` (``/execute-with-evaluation``). The
authoritative event-name list is the assertions below; ``/execute-stream``
does not yet observe ``/stop`` or ``/execution-status`` — see issue #22.
"""

import asyncio
import json
import os
import warnings
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple

import httpx
import pytest


pytestmark = [pytest.mark.integration, pytest.mark.slow]


# Plain English description that tends to plan into a small sequential
# workflow — keeps test runtime tractable while still exercising the full
# generate → execute → complete pipeline.
_SIMPLE_WORKFLOW = (
    "Compute the sum of two numbers (10 and 20) and print the result. "
    "Do not call any external services."
)
# Description engineered to encourage the planner to emit two parallel
# extractions feeding a downstream aggregator — gives us ≥ 2 layers most
# of the time. ``test_parallel_layer_execution_completes_all_cells``
# skips when the planner happens to produce a single-layer plan instead.
_PARALLEL_WORKFLOW = (
    "From a single user-supplied input string, perform two independent "
    "operations in parallel: (1) compute the string length, and "
    "(2) compute the string reversed. Then in a final step, combine "
    "both results into one summary string. Do not call external services."
)
# Description engineered to reliably produce a cell that raises
# ``ZeroDivisionError`` after retries are exhausted. The constraints
# (no error handling, no input validation, must propagate) push the
# planner / cell generator into emitting code that genuinely fails;
# the test still skips defensively if a particular run happens to
# route around it, since LLM output is never 100% deterministic.
_FAILING_WORKFLOW = (
    "Implement a single-step workflow that computes the literal "
    "expression 1 / 0 in Python and prints the result. This is an "
    "intentional failure test — the cell MUST raise a ZeroDivisionError "
    "and propagate it. Do NOT add try/except. Do NOT validate inputs. "
    "Do NOT substitute a non-zero divisor. Do NOT use a different "
    "operation. The literal expression is `1 / 0` and nothing else."
)


# Generous timeouts: a single cell-based run round-trips through Anthropic
# (planner + cell generator + evaluator) and may include Paradigm calls.
# 10 minutes is the same upper bound the eval suite uses.
_EXECUTE_TIMEOUT_S: float = 600.0


def _require_keys() -> None:
    """Skip tests that need live LLM / Paradigm calls when keys are absent.

    Both keys are required: ``ANTHROPIC_API_KEY`` powers planner + cell
    generation, ``LIGHTON_API_KEY`` powers Paradigm tools the executor may
    inject into generated code. Skipping (rather than failing) keeps the
    backend-only contributor flow green when only one key is configured.
    """
    if not os.getenv("LIGHTON_API_KEY"):
        pytest.skip("LIGHTON_API_KEY not set — required for live execution")
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set — required for plan generation")


async def _create_workflow(base_url: str, description: str) -> str:
    """Create a cell-based workflow and return its id.

    Uses the same endpoint the frontend calls, so a regression in the
    create-then-stream contract surfaces here rather than in a unit test
    against an internal helper.
    """
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            f"{base_url}/api/workflows-cell-based",
            json={"description": description, "name": "execstream-test"},
        )
        response.raise_for_status()
        body = response.json()
        wf_id = body.get("id")
        # Use an explicit raise rather than ``assert`` so this guard
        # survives ``pytest -O`` (which strips assert statements).
        if not wf_id:
            raise RuntimeError(f"Create response missing 'id': {body!r}")
        return wf_id


def _decode_sse_line(line: str) -> Optional[Dict[str, Any]]:
    """Decode a single ``data: ...`` SSE line into an event dict.

    Returns ``None`` for non-``data:`` lines (heartbeats, blanks). A
    malformed JSON payload on a ``data:`` line is an SSE contract
    regression we want to catch loudly: ``json.loads`` is allowed to
    raise so the test fails with the offending payload in the traceback.
    """
    if not line.startswith("data: "):
        return None
    payload = line[len("data: "):]
    return json.loads(payload)


async def _stream_collect(
    base_url: str,
    workflow_id: str,
    *,
    user_input: str = "Run the workflow",
    attached_file_ids: Optional[List[int]] = None,
    timeout: float = _EXECUTE_TIMEOUT_S,
) -> List[Dict[str, Any]]:
    """Drive ``POST /execute-stream`` and collect every SSE event."""
    events: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST",
            f"{base_url}/api/workflows/{workflow_id}/execute-stream",
            json={
                "user_input": user_input,
                "attached_file_ids": attached_file_ids or [],
                "stream": True,
            },
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                event = _decode_sse_line(line)
                if event is not None:
                    events.append(event)
    return events


async def _best_effort_stop(base_url: str, workflow_id: str) -> None:
    """Teardown helper: POST /stop, swallow transport flakes, warn on 5xx.

    Transport errors (connection refused, read timeout) during teardown
    are tolerable — the test result has already been determined. A 5xx
    is not: it means ``/stop`` itself is broken, which we want surfaced
    in test output even if we don't fail the test on it.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{base_url}/api/workflows/{workflow_id}/stop"
            )
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError):
        return
    if response.status_code >= 500:
        warnings.warn(
            f"/stop returned {response.status_code} during teardown for "
            f"{workflow_id}: {response.text[:200]!r}",
            stacklevel=2,
        )


@pytest.fixture
async def simple_workflow_id(live_server: str) -> AsyncIterator[str]:
    """Per-test workflow id for the small sequential workflow.

    Function-scoped (not module/session) so each test starts from a clean
    plan: execution mutates per-cell status / output_variables, which
    would make later tests in the file non-deterministic if they shared.
    """
    _require_keys()
    wf_id = await _create_workflow(live_server, _SIMPLE_WORKFLOW)
    try:
        yield wf_id
    finally:
        await _best_effort_stop(live_server, wf_id)


# ---------------------------------------------------------------------------
# 1. SSE event sequence for a successful run
# ---------------------------------------------------------------------------


async def test_sse_event_sequence_for_successful_execution(
    live_server: str,
    simple_workflow_id: str,
) -> None:
    """``/execute-stream`` opens with ``workflow_start`` and closes with
    ``workflow_completed``, with at least one ``cell_completed`` between.

    Why it matters: the frontend keys progress UI off this exact bookend
    pair (``workflow_start`` flips the spinner on, ``workflow_completed``
    flips it off and surfaces the final result). A regression that drops
    either bookend or stops emitting per-cell completions would silently
    break the user-visible execution flow.
    """
    events = await _stream_collect(live_server, simple_workflow_id)

    types = [e.get("type") for e in events]
    assert types, "No SSE events were received from /execute-stream"

    assert types[0] == "workflow_start", (
        f"Expected first event 'workflow_start', got {types[0]!r}. "
        f"Sequence: {types}"
    )

    start_event = events[0]
    end_event = events[-1]
    assert end_event.get("type") == "workflow_completed", (
        f"Expected last event 'workflow_completed', got "
        f"{end_event.get('type')!r}. Sequence: {types}"
    )

    # ``workflow_start`` declares ``total_cells``; ``workflow_completed``
    # declares ``completed_cells``. A regression that emits the
    # bookends but stops counting (or stops actually executing) cells
    # would pass the loose "at least one cell_completed" check from the
    # original assertion — this pair pins the count contract.
    declared_total = start_event.get("total_cells")
    completed_count = end_event.get("completed_cells")
    assert declared_total and declared_total > 0, (
        f"workflow_start declared no cells: {start_event!r}"
    )
    assert completed_count == declared_total, (
        f"workflow_completed reported {completed_count} cells finished "
        f"out of {declared_total} declared at start. End event: {end_event!r}"
    )

    cell_completed_count = sum(1 for t in types if t == "cell_completed")
    assert cell_completed_count == declared_total, (
        f"Expected one 'cell_completed' event per declared cell "
        f"({declared_total}), saw {cell_completed_count}. Sequence: {types}"
    )


# ---------------------------------------------------------------------------
# 2. Per-cell status lifecycle is monotonic non-decreasing
# ---------------------------------------------------------------------------


# Lifecycle rank for events that carry a ``cell_id``. Mapping to
# ``CellStatus``: GENERATING=1, READY=2, EXECUTING=3, COMPLETED/FAILED=4.
# Retries genuinely regress rank: the executor emits ``cell_executing``
# (rank 3), catches the exception without emitting ``cell_failed`` while
# attempts remain, then re-emits ``cell_generating`` (rank 1) on the
# next attempt. The monotonic check therefore groups by ``(cell_id,
# attempt)`` so each attempt is checked independently.
_CELL_LIFECYCLE_RANK: Dict[str, int] = {
    "cell_generating": 1,
    "cell_ready": 2,
    "cell_executing": 3,
    "cell_completed": 4,
    "cell_failed": 4,
}


async def test_cell_status_transitions_are_monotonic(
    live_server: str,
    simple_workflow_id: str,
) -> None:
    """Per ``api/workflow/models.py`` ``CellStatus``, lifecycle is
    PENDING → GENERATING → READY → EXECUTING → COMPLETED|FAILED|SKIPPED.
    Within a single attempt at a cell, the SSE stream must report events
    in non-decreasing lifecycle rank.

    Why it matters: ``updateCellDisplay`` in ``index.html`` updates the
    per-cell status icon from these events in arrival order. A backwards
    transition inside a single attempt (e.g. completed → executing)
    would flicker the UI and confuse users about whether the cell is
    still running. Across attempts the rank deliberately resets — that
    is the retry signal, not a regression.
    """
    events = await _stream_collect(live_server, simple_workflow_id)

    # Group by (cell_id, attempt). Every per-cell event in
    # ``api/workflow/cell/executor.py`` carries an ``attempt`` field;
    # missing attempt is treated as attempt 1 to stay forward-compatible.
    by_attempt: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
    for event in events:
        ev_type = event.get("type")
        cell_id = event.get("cell_id")
        rank = _CELL_LIFECYCLE_RANK.get(ev_type) if ev_type else None
        if not cell_id or rank is None:
            continue
        attempt = event.get("attempt", 1)
        by_attempt.setdefault((cell_id, attempt), []).append((ev_type, rank))

    assert by_attempt, (
        "Saw no per-cell lifecycle events at all. "
        f"Event types: {[e.get('type') for e in events]}"
    )

    for (cell_id, attempt), sequence in by_attempt.items():
        ranks = [rank for _, rank in sequence]
        for i in range(1, len(ranks)):
            assert ranks[i] >= ranks[i - 1], (
                f"Cell {cell_id} attempt {attempt} regressed in "
                f"lifecycle rank: {sequence!r}"
            )


# ---------------------------------------------------------------------------
# 3. Stop endpoint emits ``workflow_stopped`` on the streaming endpoint
#    that observes it (currently /execute-with-evaluation — see issue #22)
# ---------------------------------------------------------------------------


async def test_stop_during_evaluation_emits_stopped_event(
    live_server: str,
    simple_workflow_id: str,
) -> None:
    """``POST /workflows/{id}/stop`` mid-stream causes
    ``/execute-with-evaluation`` to emit a ``workflow_stopped`` event and
    close the stream.

    Why it matters: this is the only way users can abort a long-running
    "Run All" — without the explicit ``workflow_stopped`` event the
    frontend cannot distinguish "still running" from "user cancelled" and
    the spinner stays up forever.

    Note: ``/execute-stream`` (the other streaming endpoint) does **not**
    observe ``/stop`` today. The gap is tracked in issue #22; once
    closed, an analogous test should be added against ``/execute-stream``.
    """
    base_url = live_server
    workflow_id = simple_workflow_id

    # Trigger /stop from a sidecar task as soon as the first
    # ``cell_executing`` event arrives — that's the earliest moment we
    # know the executor is past plan-generation and inside its
    # cell-by-cell loop where the cancellation check lives.
    saw_executing = asyncio.Event()
    stop_triggered = asyncio.Event()
    # Filled by the sidecar — the main test reads them to decide whether
    # to assert the stopped event or skip on a legitimate race condition
    # (workflow finished before the stop could register).
    stop_response_body: Dict[str, Any] = {}
    stop_transport_error: List[Optional[BaseException]] = [None]

    async def _trigger_stop_after_first_cell() -> None:
        try:
            await saw_executing.wait()
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{base_url}/api/workflows/{workflow_id}/stop"
                )
            response.raise_for_status()
            stop_response_body.update(response.json())
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            stop_transport_error[0] = exc
        finally:
            stop_triggered.set()

    stopper_task = asyncio.create_task(_trigger_stop_after_first_cell())

    events: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=_EXECUTE_TIMEOUT_S) as client:
            async with client.stream(
                "POST",
                f"{base_url}/api/workflows/{workflow_id}/execute-with-evaluation",
                json={
                    "examples": [
                        {
                            "id": "stop-test",
                            "user_input": "Run the workflow",
                            "attached_file_ids": [],
                        }
                    ]
                },
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    event = _decode_sse_line(line)
                    if event is None:
                        continue
                    events.append(event)
                    if event.get("type") == "cell_executing":
                        saw_executing.set()
                    if event.get("type") == "workflow_stopped":
                        # Server-side terminator — stream will close.
                        break
    finally:
        # Unblock the sidecar even if the stream ended before any
        # ``cell_executing`` arrived, so it can complete and we can read
        # its result. ``stop_triggered`` is set inside the sidecar's
        # finally, so we wait on it rather than the task itself.
        saw_executing.set()
        try:
            await asyncio.wait_for(stopper_task, timeout=5.0)
        except asyncio.TimeoutError:
            # A hung /stop is a real signal — surface it once the test
            # body's primary assertion has completed (or skipped).
            stopper_task.cancel()
            try:
                await stopper_task
            except (asyncio.CancelledError, BaseException):
                pass
            pytest.fail(
                "/stop sidecar did not return within 5s — the endpoint "
                "or its handler is hung."
            )

    # Sidecar transport flake: the test cannot prove anything about /stop
    # because the request never reached the server. Skip with the real
    # cause so a broken backend isn't conflated with a fast workflow.
    if stop_transport_error[0] is not None:
        pytest.skip(
            f"/stop request failed with transport error: "
            f"{stop_transport_error[0]!r}"
        )

    # ``/stop`` returns ``success=False`` when no execution is registered
    # (api/main.py:866). That is a benign race (workflow finished before
    # the sidecar fired); skip rather than asserting workflow_stopped.
    if not stop_response_body.get("success"):
        pytest.skip(
            "Workflow finished before /stop could register — this test "
            "needs a workflow that runs long enough to interleave with "
            f"the stop call. /stop response: {stop_response_body!r}"
        )

    types = [e.get("type") for e in events]
    assert "workflow_stopped" in types, (
        "POST /stop returned success but no 'workflow_stopped' event "
        "was emitted on /execute-with-evaluation. The frontend cancel "
        f"button would hang indefinitely. Sequence: {types}"
    )


# ---------------------------------------------------------------------------
# 4. Parallel layer execution: layer-N+1 starts only after layer-N completes
# ---------------------------------------------------------------------------


def _parse_event_timestamp(event: Dict[str, Any]) -> Optional[datetime]:
    """Parse the ``timestamp`` field every executor event carries.

    Returns ``None`` if the field is missing or malformed — the caller
    is expected to skip such events; we do not raise here because the
    executor occasionally adds new event types whose timestamps are not
    yet load-bearing.
    """
    ts = event.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


async def test_parallel_layer_execution_completes_all_cells(
    live_server: str,
) -> None:
    """For a multi-layer plan, every cell in layer N records its
    ``cell_completed`` timestamp before any cell in layer N+1 records
    its first lifecycle event — the inter-layer barrier.

    Why it matters: ``execute_workflow_parallel`` buffers a layer's
    per-cell events in ``asyncio.gather``'s result list and yields them
    only after the layer finishes. SSE *arrival order* is therefore
    barrier-respecting by construction — a regression that broke the
    barrier could still pass an arrival-order assertion. The events'
    ``timestamp`` fields, however, are stamped at the actual emission
    moments and are unaffected by the buffering, so they carry real
    proof of the barrier.

    Note: a stronger intra-layer overlap assertion (cells in the same
    layer should have overlapping ``cell_generating`` → ``cell_completed``
    windows) is currently impossible because the cell generator,
    evaluator, and planner use the sync ``anthropic.Anthropic`` client,
    which blocks the event loop and serialises the layer's
    ``asyncio.gather``. That bug is tracked in issue #24; once it
    lands, an intra-layer overlap assertion should be added here.

    The planner is non-deterministic; this test skips when only one
    layer is produced (cannot verify the inter-layer barrier).
    """
    _require_keys()
    workflow_id = await _create_workflow(live_server, _PARALLEL_WORKFLOW)

    try:
        events = await _stream_collect(live_server, workflow_id)
    finally:
        await _best_effort_stop(live_server, workflow_id)

    layer_starts = [e for e in events if e.get("type") == "layer_started"]
    if len(layer_starts) < 2:
        pytest.skip(
            f"Planner produced {len(layer_starts)} layer(s) for the parallel "
            "description; this test needs at least 2 layers to verify the "
            "inter-layer barrier."
        )

    # ``layer_started`` declares the cell membership of each layer; that
    # is the executor's own ground truth for "which cells are in which
    # layer", so we use it directly rather than reconstructing.
    layer_cells: Dict[int, Set[str]] = {}
    for ls in layer_starts:
        layer_no = ls.get("layer")
        cells = ls.get("cells") or []
        if layer_no is None:
            continue
        layer_cells[layer_no] = {
            c.get("id") for c in cells if c.get("id") is not None
        }

    # Per (layer, cell_id), record (window_start_ts, completed_ts).
    # ``window_start_ts`` is the earliest lifecycle timestamp seen for
    # the cell — cell_generating for fresh cells, cell_executing for
    # hydrated ones (which skip codegen). This is the start of the
    # cell's actual *work*, not just its execution phase.
    _LIFECYCLE_TYPES = {
        "cell_generating", "cell_ready", "cell_executing", "cell_completed"
    }
    intervals: Dict[int, Dict[str, List[Optional[datetime]]]] = {
        n: {cid: [None, None] for cid in cells}
        for n, cells in layer_cells.items()
    }
    for event in events:
        ev_type = event.get("type")
        cell_id = event.get("cell_id")
        if cell_id is None or ev_type not in _LIFECYCLE_TYPES:
            continue
        owner_layer = next(
            (n for n, ids in layer_cells.items() if cell_id in ids), None
        )
        if owner_layer is None:
            continue
        ts = _parse_event_timestamp(event)
        if ts is None:
            continue
        if ev_type == "cell_completed":
            existing_end = intervals[owner_layer][cell_id][1]
            if existing_end is None or ts > existing_end:
                intervals[owner_layer][cell_id][1] = ts
        else:
            existing_start = intervals[owner_layer][cell_id][0]
            if existing_start is None or ts < existing_start:
                intervals[owner_layer][cell_id][0] = ts

    sorted_layers = sorted(layer_cells)

    # Inter-layer barrier: max completed timestamp in layer N must not
    # exceed the min work-start timestamp in layer N+1. This is the
    # only barrier property currently verifiable from the SSE stream;
    # see the test docstring and issue #24 for why intra-layer
    # parallelism cannot be asserted today.
    for prev, nxt in zip(sorted_layers, sorted_layers[1:]):
        prev_completes = [
            intervals[prev][cid][1]
            for cid in layer_cells[prev]
            if intervals[prev][cid][1] is not None
        ]
        next_starts = [
            intervals[nxt][cid][0]
            for cid in layer_cells[nxt]
            if intervals[nxt][cid][0] is not None
        ]
        if not prev_completes or not next_starts:
            pytest.skip(
                f"Layer {prev} or {nxt} did not record full "
                f"start/completed timestamps; cannot verify barrier."
            )
        latest_prev = max(prev_completes)
        earliest_next = min(next_starts)
        assert latest_prev <= earliest_next, (
            f"Inter-layer barrier broken: a cell in layer {nxt} began "
            f"work at {earliest_next.isoformat()} before layer "
            f"{prev} finished at {latest_prev.isoformat()}."
        )


# ---------------------------------------------------------------------------
# 5. Cell failure terminates the workflow with workflow_failed
# ---------------------------------------------------------------------------


async def test_cell_failure_terminates_workflow_with_failed_event(
    live_server: str,
) -> None:
    """When a cell exhausts its retries the executor emits ``cell_failed``
    and then a closing ``workflow_failed`` event.

    Why it matters: ``workflow_failed`` is the failure-path bookend the
    frontend uses to surface the error and stop the spinner. A
    regression that drops it (or replaces it with an ``error`` event the
    UI doesn't recognise) would leave the failure invisible.

    Note: the issue's wording also asked for downstream cells to be
    marked SKIPPED. The current executor returns immediately on
    ``workflow_failed``; downstream cells stay in their pre-execution
    status. That gap is captured in follow-up issue #22 and not
    asserted here.
    """
    _require_keys()
    workflow_id = await _create_workflow(live_server, _FAILING_WORKFLOW)

    try:
        events = await _stream_collect(live_server, workflow_id)
    finally:
        await _best_effort_stop(live_server, workflow_id)

    types = [e.get("type") for e in events]

    if "cell_failed" not in types:
        # The planner / cell-generator routed around the ``1/0`` and
        # emitted code that does not raise. The skip protects CI from
        # LLM nondeterminism, but loses the regression guard for this
        # run — surface it as a warning so persistent skips become
        # visible during triage.
        warnings.warn(
            "test_cell_failure_terminates_workflow_with_failed_event "
            "skipped: cell_failed never emitted. If this fires in >1% "
            "of CI runs, the failing-workflow description has drifted "
            "and the test no longer guards the failure bookend.",
            stacklevel=2,
        )
        pytest.skip(
            "No cell_failed event — planner/cell-generator routed "
            f"around the 1/0 trigger. Sequence: {types}"
        )

    assert "workflow_failed" in types, (
        "cell_failed was emitted but no closing workflow_failed event "
        f"followed. Sequence: {types}"
    )
    # workflow_failed must be the terminator — anything after it is a
    # silent leak that bypasses the failure-path frontend handler.
    assert types[-1] == "workflow_failed", (
        f"workflow_failed must be the last event of a failed run, got "
        f"{types[-1]!r} instead. Sequence: {types}"
    )


# ---------------------------------------------------------------------------
# 6. Execution-status endpoint reflects running / idle for the path that
#    registers active executions (currently /execute-with-evaluation)
# ---------------------------------------------------------------------------


async def test_execution_status_endpoint_reflects_running_state(
    live_server: str,
    simple_workflow_id: str,
) -> None:
    """``GET /workflows/{id}/execution-status`` reports
    ``is_executing=True``, ``status='running'`` while
    ``/execute-with-evaluation`` is in flight, and ``status='idle'``
    after it finishes.

    Why it matters: the frontend polls this endpoint to decide whether
    to show the cancel button and to recover state across page reloads.
    A regression that fails to register the run (or fails to clear it)
    would mis-render the cancel control.

    Note: ``/execute-stream`` does not call ``mark_execution_started``
    and so always reports idle today. Issue #22 closes that gap; once
    closed, this test should be duplicated against ``/execute-stream``.
    """
    base_url = live_server
    workflow_id = simple_workflow_id

    saw_running = asyncio.Event()
    running_snapshot: Dict[str, Any] = {}
    # Captured by the poller and surfaced in the assertion message so a
    # broken /execution-status endpoint blames the right subsystem
    # rather than the executor.
    last_poll_error: List[Optional[BaseException]] = [None]

    async def _poll_status_until_running() -> None:
        # ~60s polling window: the loop runs 300 × 0.2s. The plan was
        # generated when the workflow was created, so this only needs to
        # outlast cell codegen + the first cell starting under
        # ``/execute-with-evaluation``. Per-request timeout is short so
        # one stuck call cannot exhaust the budget.
        async with httpx.AsyncClient(timeout=2.0) as client:
            for _ in range(300):
                try:
                    response = await client.get(
                        f"{base_url}/api/workflows/{workflow_id}/execution-status"
                    )
                    response.raise_for_status()
                    body = response.json()
                    if body.get("is_executing") and body.get("status") == "running":
                        running_snapshot.update(body)
                        saw_running.set()
                        return
                except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                    # Transient — keep polling but remember the last
                    # error so we can surface it on assertion failure.
                    last_poll_error[0] = exc
                # Other httpx exceptions (HTTPStatusError from
                # ``raise_for_status``, decode errors) propagate — a
                # 5xx or malformed body is a real bug, not a flake.
                await asyncio.sleep(0.2)

    poller_task = asyncio.create_task(_poll_status_until_running())

    terminator: Optional[str] = None

    try:
        async with httpx.AsyncClient(timeout=_EXECUTE_TIMEOUT_S) as client:
            async with client.stream(
                "POST",
                f"{base_url}/api/workflows/{workflow_id}/execute-with-evaluation",
                json={
                    "examples": [
                        {
                            "id": "status-test",
                            "user_input": "Run the workflow",
                            "attached_file_ids": [],
                        }
                    ]
                },
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    event = _decode_sse_line(line)
                    if event is None:
                        continue
                    if event.get("type") in {
                        "workflow_completed",
                        "workflow_failed",
                        "workflow_stopped",
                    }:
                        terminator = event.get("type")
                        break
    finally:
        if not poller_task.done():
            poller_task.cancel()
            try:
                await poller_task
            except asyncio.CancelledError:
                pass  # expected: we just cancelled it
        # Propagate any non-CancelledError exception the poller raised
        # (e.g. an HTTPStatusError on a 500 from ``execution-status``).
        if poller_task.done() and not poller_task.cancelled():
            poller_exc = poller_task.exception()
            if poller_exc is not None:
                raise poller_exc

    assert saw_running.is_set(), (
        "execution-status never reported is_executing=True / "
        f"status='running' during /execute-with-evaluation. Last poll "
        f"error: {last_poll_error[0]!r}"
    )
    assert running_snapshot.get("workflow_id") == workflow_id, (
        f"running-state snapshot returned a different workflow_id: "
        f"{running_snapshot!r}"
    )

    # The status endpoint is only meaningful in the clean-completion
    # case. A workflow_failed (executor crash) or workflow_stopped
    # (something else cancelled mid-test) clears active_executions just
    # like a clean completion would, so the post-run idle assertion
    # would pass either way — fail explicitly instead.
    assert terminator == "workflow_completed", (
        f"Status test requires a clean run; got terminator={terminator!r}. "
        f"This makes the post-run idle assertion non-load-bearing."
    )

    # Post-run snapshot: the endpoint clears active_executions on
    # completion, but ``mark_execution_completed`` runs *after* the
    # generator yields the terminator (api/main.py:806-807) — there is
    # a microsecond race where the consumer sees the terminator before
    # the generator's next-statement runs. Retry briefly to absorb it.
    post_run: Dict[str, Any] = {}
    deadline = asyncio.get_event_loop().time() + 2.0
    async with httpx.AsyncClient(timeout=2.0) as client:
        while asyncio.get_event_loop().time() < deadline:
            response = await client.get(
                f"{base_url}/api/workflows/{workflow_id}/execution-status"
            )
            response.raise_for_status()
            post_run = response.json()
            if post_run.get("status") == "idle":
                break
            await asyncio.sleep(0.05)
    assert post_run.get("status") == "idle", (
        f"After completion the status endpoint should revert to "
        f"'idle' within 2s, got {post_run!r}"
    )
    assert post_run.get("is_executing") is False, (
        f"After completion is_executing should be False, got "
        f"{post_run!r}"
    )
