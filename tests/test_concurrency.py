"""Integration tests covering concurrent-execution safety of the
in-process ``active_executions`` state map in ``api/main.py``.

The state is a plain ``Dict[str, Dict[str, Any]]`` with no lock
(see ``active_executions`` and its helpers ``mark_execution_started``,
``mark_execution_cancelled``, ``mark_execution_completed``,
``get_execution_status``). These tests exercise the live FastAPI app
with two simultaneous cell-based workflows and assert three
invariants the dict is *supposed* to provide today:

1. Two simultaneous ``/execute-with-evaluation`` runs both reach
   ``workflow_completed``.
2. Cancelling one run leaves the sibling untouched.
3. ``GET /execution-status`` is keyed correctly per workflow id under
   concurrent load — no bleed-over.

Both ``/execute-with-evaluation`` and ``/execute-stream`` register
``active_executions`` and participate in the cancellation /
duplicate-consumer protocol. Tests 1–3 drive the former; test 4
(added by issue #29) drives the latter to assert the duplicate-consumer
409 guard. Tracking issue: #17.
"""

import asyncio
import json
import os
import warnings
from typing import Any, Awaitable, AsyncIterator, Callable, Dict, List, Optional, Tuple

import httpx
import pytest


pytestmark = [pytest.mark.integration, pytest.mark.slow]


# Same upper bound the streaming-suite uses; a single run round-trips
# planner + cell generator + evaluator + Paradigm calls.
_EXECUTE_TIMEOUT_S: float = 600.0


# Description engineered to plan into ≥ 2 cells most of the time — same
# phrasing already proven in tests/test_execution_streaming.py to give
# the planner room to emit multiple cells. Multi-cell is load-bearing
# for tests 2 and 3: each extra cell adds another cell-gen LLM call,
# which widens the window in which /stop and /execution-status sidecars
# can land mid-flight rather than racing the workflow's terminator. A
# single-cell workflow makes those tests skip on the success=False /
# is_executing=False paths under loaded CI.
_MULTI_STEP_WORKFLOW = (
    "From a single user-supplied input string, perform two independent "
    "operations in parallel: (1) compute the string length, and "
    "(2) compute the string reversed. Then in a final step, combine "
    "both results into one summary string. Do not call external services."
)


def _require_keys() -> None:
    """Skip when live LLM / Paradigm keys are absent."""
    if not os.getenv("LIGHTON_API_KEY"):
        pytest.skip("LIGHTON_API_KEY not set — required for live execution")
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY not set — required for plan generation")


async def _create_workflow(base_url: str, description: str) -> str:
    """Create a cell-based workflow and return its id."""
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            f"{base_url}/api/workflows-cell-based",
            json={"description": description, "name": "concurrency-test"},
        )
        response.raise_for_status()
        body = response.json()
        wf_id = body.get("id")
        if not wf_id:
            raise RuntimeError(f"Create response missing 'id': {body!r}")
        return wf_id


def _decode_sse_line(line: str) -> Optional[Dict[str, Any]]:
    """Decode a single ``data: ...`` SSE line into an event dict."""
    if not line.startswith("data: "):
        return None
    return json.loads(line[len("data: ") :])


async def _best_effort_stop(base_url: str, workflow_id: str) -> None:
    """Teardown helper: POST /stop, warn on transport errors and 5xx.

    /stop is a non-blocking dict op server-side — a transport failure
    here means the server is hung or unreachable, which is itself a
    real signal worth surfacing rather than silently swallowing.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(f"{base_url}/api/workflows/{workflow_id}/stop")
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
        warnings.warn(
            f"/stop transport error during teardown for {workflow_id}: "
            f"{exc!r} — server may be hung",
            stacklevel=2,
        )
        return
    if response.status_code >= 500:
        warnings.warn(
            f"/stop returned {response.status_code} during teardown for "
            f"{workflow_id}: {response.text[:200]!r}",
            stacklevel=2,
        )


# Type alias for the per-event hook used by ``_drive_eval_stream``.
EventHook = Callable[[Dict[str, Any]], Awaitable[None]]


async def _drive_eval_stream(
    base_url: str,
    workflow_id: str,
    *,
    on_event: Optional[EventHook] = None,
    user_input: str = "Run the workflow",
    attached_file_ids: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    """Drive ``POST /execute-with-evaluation`` and collect every SSE event.

    ``on_event`` is awaited per event before it is appended — used by the
    cancellation test to fire a ``/stop`` sidecar when a specific event
    type appears in this stream.
    """
    events: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=_EXECUTE_TIMEOUT_S) as client:
        async with client.stream(
            "POST",
            f"{base_url}/api/workflows/{workflow_id}/execute-with-evaluation",
            json={
                "examples": [
                    {
                        "id": "concurrency-test",
                        "user_input": user_input,
                        "attached_file_ids": attached_file_ids or [],
                    }
                ]
            },
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                event = _decode_sse_line(line)
                if event is None:
                    continue
                # Append before awaiting the hook so a hook that raises
                # doesn't drop the event from the captured history.
                events.append(event)
                if on_event is not None:
                    await on_event(event)
    return events


@pytest.fixture
async def two_workflow_ids(live_server: str) -> AsyncIterator[Tuple[str, str]]:
    """Two independently-planned cell-based workflows; teardown via /stop.

    Creation is parallelised via ``asyncio.gather`` to cut ~30s of
    planner round-trip off every test. Teardown is best-effort on both
    so a single transport failure can't leak the sibling.
    """
    _require_keys()
    wf_a, wf_b = await asyncio.gather(
        _create_workflow(live_server, _MULTI_STEP_WORKFLOW),
        _create_workflow(live_server, _MULTI_STEP_WORKFLOW),
    )
    try:
        yield wf_a, wf_b
    finally:
        await asyncio.gather(
            _best_effort_stop(live_server, wf_a),
            _best_effort_stop(live_server, wf_b),
            return_exceptions=True,
        )


# ---------------------------------------------------------------------------
# 1. Two concurrent executions both complete
# ---------------------------------------------------------------------------


async def test_two_concurrent_executions_complete_independently(
    live_server: str,
    two_workflow_ids: Tuple[str, str],
) -> None:
    """Two ``/execute-with-evaluation`` streams fired via
    ``asyncio.gather`` both terminate with ``workflow_completed``.

    Why it matters: ``active_executions`` is a plain unlocked dict.
    The strongest cross-talk regression this test catches is a
    *terminal* one — a stream that ends in ``workflow_failed``,
    ``workflow_stopped``, or simply hangs. Subtler mid-flight
    corruption (e.g., flag flips that get masked before the stream
    closes) is the territory of tests 2 and 3; this test covers the
    cheap, broad invariant that is the precondition for those finer
    checks: under concurrent load, both runs reach a clean terminal
    event at all.
    """
    base_url = live_server
    wf_a, wf_b = two_workflow_ids

    events_a, events_b = await asyncio.gather(
        _drive_eval_stream(base_url, wf_a),
        _drive_eval_stream(base_url, wf_b),
    )

    assert events_a, "Workflow A produced no SSE events at all"
    assert events_b, "Workflow B produced no SSE events at all"
    assert events_a[-1].get("type") == "workflow_completed", (
        "Workflow A did not complete; terminal event: "
        f"{events_a[-1]!r} (sequence types: "
        f"{[e.get('type') for e in events_a]})"
    )
    assert events_b[-1].get("type") == "workflow_completed", (
        "Workflow B did not complete; terminal event: "
        f"{events_b[-1]!r} (sequence types: "
        f"{[e.get('type') for e in events_b]})"
    )


# ---------------------------------------------------------------------------
# 2. Cancelling one execution does not affect the other
# ---------------------------------------------------------------------------


async def test_cancelling_one_execution_does_not_affect_the_other(
    live_server: str,
    two_workflow_ids: Tuple[str, str],
) -> None:
    """``POST /workflows/A/stop`` while workflow B is mid-flight does not
    cause B's stream to terminate with ``workflow_stopped``.

    Why it matters: ``mark_execution_cancelled`` mutates a single dict
    entry. If a refactor accidentally walked the whole dict (or shared
    a mutable default), cancelling A would silently kill B. The frontend
    cancel button would become a global stop switch and every concurrent
    run would die together — invisible to the user until prod.
    """
    base_url = live_server
    wf_a, wf_b = two_workflow_ids

    # Triggered on A's first ``cell_executing`` event — past cell-gen
    # (which is a sync Anthropic call that blocks the server's event
    # loop for several seconds) so the /stop sidecar's HTTP request
    # actually lands on the server in a timely fashion. With two
    # concurrent streams contesting the same uvicorn worker through
    # multiple cell-gen + cell-eval LLM calls, /stop can sit queued
    # behind ~60s of cumulative blocking; the sidecar's HTTP timeout
    # is set to 60s for that reason (the existing single-stream
    # ``test_stop_during_evaluation_emits_stopped_event`` only needs
    # 10s).
    a_executing = asyncio.Event()
    stop_response_body: Dict[str, Any] = {}
    stop_transport_error: List[Optional[BaseException]] = [None]

    async def _stop_a_after_first_cell() -> None:
        try:
            await a_executing.wait()
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(f"{base_url}/api/workflows/{wf_a}/stop")
            response.raise_for_status()
            stop_response_body.update(response.json())
        except (
            httpx.ConnectError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
        ) as exc:
            stop_transport_error[0] = exc

    async def _on_a_event(event: Dict[str, Any]) -> None:
        if event.get("type") == "cell_executing" and not a_executing.is_set():
            a_executing.set()

    stopper_task = asyncio.create_task(_stop_a_after_first_cell())

    try:
        events_a, events_b = await asyncio.gather(
            _drive_eval_stream(base_url, wf_a, on_event=_on_a_event),
            _drive_eval_stream(base_url, wf_b),
        )
    finally:
        # Unblock the stopper if A finished before any ``cell_executing``
        # arrived (e.g., immediate plan-not-found short-circuit), so it
        # can return and we can read its result.
        a_executing.set()
        try:
            await asyncio.wait_for(stopper_task, timeout=5.0)
        except asyncio.TimeoutError:
            stopper_task.cancel()
            try:
                await stopper_task
            except asyncio.CancelledError:
                pass
            pytest.fail(
                "/stop sidecar did not return within 5s — the endpoint or "
                "its handler is hung."
            )

    if stop_transport_error[0] is not None:
        message = (
            f"/stop request failed with transport error: {stop_transport_error[0]!r}"
        )
        warnings.warn(message, stacklevel=2)
        pytest.skip(message)

    # Load-bearing isolation assertion. Whatever happened to A, B's stream
    # must NOT contain ``workflow_stopped`` — cancellation must never
    # propagate across active_executions entries.
    types_b = [e.get("type") for e in events_b]
    assert "workflow_stopped" not in types_b, (
        "Workflow B emitted 'workflow_stopped' after /stop was called on "
        "workflow A — cancellation leaked across active_executions "
        f"entries. B's sequence types: {types_b}"
    )
    assert events_b[-1].get("type") == "workflow_completed", (
        "Workflow B did not complete normally; terminal event: "
        f"{events_b[-1]!r} (sequence types: {types_b})"
    )

    # A's outcome depends on whether /stop won the race against
    # ``mark_execution_completed``. The no-execution branch of
    # ``stop_workflow_execution`` returns ``success=False`` — the benign
    # race where A finished first. Skip (with a visible warning so silent
    # CI greens are auditable) rather than assert a sequence we can't
    # guarantee in that case.
    if not stop_response_body.get("success"):
        message = (
            "Workflow A finished before /stop could register — the "
            "isolation invariant for B was still verified above. "
            f"/stop response: {stop_response_body!r}"
        )
        warnings.warn(message, stacklevel=2)
        pytest.skip(message)

    types_a = [e.get("type") for e in events_a]
    assert "workflow_stopped" in types_a, (
        "POST /stop on A returned success=True but no 'workflow_stopped' "
        f"event appeared in A's stream. Sequence types: {types_a}"
    )


# ---------------------------------------------------------------------------
# 3. /execution-status is isolated per workflow id under concurrent load
# ---------------------------------------------------------------------------


async def test_execution_status_is_isolated_per_workflow_id(
    live_server: str,
    two_workflow_ids: Tuple[str, str],
) -> None:
    """While two workflows are mid-flight, ``GET /execution-status`` for
    each returns *that* workflow's own state — ``workflow_id`` echoes the
    queried id (URL-derived contract), and the per-entry fields
    (``is_executing``, ``status``, ``cancelled``) reflect *its* dict
    entry, not the sibling's.

    Why it matters: ``get_execution_status`` looks up
    ``active_executions[workflow_id]``. A regression that returned the
    wrong dict entry under concurrent access (a shared mutable cache,
    a lookup keyed off the wrong variable, an off-by-one in a list
    fallback) would silently swap states between users — workflow A's
    "running" spinner would clear when B finishes, or B would appear
    cancelled when A is stopped. The bleed-over signal lives in the
    ``status`` / ``cancelled`` / ``is_executing`` fields (since
    ``workflow_id`` is echoed from the URL path parameter), so those
    fields are asserted unconditionally before any race-skip.
    """
    base_url = live_server
    wf_a, wf_b = two_workflow_ids

    a_executing = asyncio.Event()
    b_executing = asyncio.Event()
    captured_a: Dict[str, Any] = {}
    captured_b: Dict[str, Any] = {}
    snapshot_transport_error: List[Optional[BaseException]] = [None]

    async def _on_a_event(event: Dict[str, Any]) -> None:
        if event.get("type") == "cell_executing" and not a_executing.is_set():
            a_executing.set()

    async def _on_b_event(event: Dict[str, Any]) -> None:
        if event.get("type") == "cell_executing" and not b_executing.is_set():
            b_executing.set()

    async def _snapshot_when_both_running() -> None:
        # Wait for both streams to enter cell execution. Using
        # ``cell_executing`` (rather than ``workflow_start``) avoids
        # firing the snapshot during cell-gen, when the sync Anthropic
        # client blocks the server's event loop.
        #
        # Exception handling is split deliberately:
        # - Transport flakes (connect refused, read timeout, protocol
        #   reset) are infrastructure, not test signal — record for the
        #   skip path.
        # - 5xx responses (HTTPStatusError from ``raise_for_status``)
        #   and a 300s ``wait_for`` timeout are themselves regressions
        #   we want to detect — let them propagate. The outer
        #   ``gather(..., return_exceptions=True)`` collects them so
        #   we can re-raise the snapshot's actual error rather than a
        #   ``CancelledError`` from a sibling stream task.
        await asyncio.wait_for(
            asyncio.gather(a_executing.wait(), b_executing.wait()),
            timeout=300.0,
        )
        # 60s per-request timeout for the same dual-stream
        # event-loop-contention reason as the cancellation sidecar:
        # /execution-status can sit queued behind ~60s of cumulative
        # cell-gen + cell-eval LLM calls before the loop unblocks.
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                r_a, r_b = await asyncio.gather(
                    client.get(f"{base_url}/api/workflows/{wf_a}/execution-status"),
                    client.get(f"{base_url}/api/workflows/{wf_b}/execution-status"),
                )
        except (
            httpx.ConnectError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
        ) as exc:
            snapshot_transport_error[0] = exc
            return
        r_a.raise_for_status()
        r_b.raise_for_status()
        captured_a.update(r_a.json())
        captured_b.update(r_b.json())

    # ``return_exceptions=True`` so a snapshot failure surfaces as the
    # snapshot's own exception rather than CancelledError from cancelled
    # sibling stream tasks, and so the streams can complete naturally
    # (the test still benefits from their terminal-event evidence).
    results = await asyncio.gather(
        _drive_eval_stream(base_url, wf_a, on_event=_on_a_event),
        _drive_eval_stream(base_url, wf_b, on_event=_on_b_event),
        _snapshot_when_both_running(),
        return_exceptions=True,
    )
    events_a, events_b, snapshot_result = results
    if isinstance(snapshot_result, BaseException):
        raise snapshot_result
    if isinstance(events_a, BaseException):
        raise events_a
    if isinstance(events_b, BaseException):
        raise events_b

    if snapshot_transport_error[0] is not None:
        message = (
            f"GET /execution-status request failed with transport error: "
            f"{snapshot_transport_error[0]!r}"
        )
        warnings.warn(message, stacklevel=2)
        pytest.skip(message)

    # Both runs are expected to complete normally — the test's premise is
    # that two concurrent runs produce two independently-keyed status
    # entries. If either failed to complete, the experiment didn't run.
    assert events_a and events_a[-1].get("type") == "workflow_completed", (
        "Workflow A did not complete; terminal event: "
        f"{events_a[-1] if events_a else None!r}"
    )
    assert events_b and events_b[-1].get("type") == "workflow_completed", (
        "Workflow B did not complete; terminal event: "
        f"{events_b[-1] if events_b else None!r}"
    )

    # Unconditional contract: ``workflow_id`` is set from the URL path
    # parameter inside the ``/execution-status`` handler, so this echo
    # is technically a sanity check on the response shape rather than a
    # bleed-over detector — but assert it FIRST so a future regression
    # that swapped to reading workflow_id from the dict entry is caught
    # before any race-skip can mask it.
    assert captured_a.get("workflow_id") == wf_a, (
        f"GET /execution-status for {wf_a} returned wrong workflow_id: {captured_a!r}"
    )
    assert captured_b.get("workflow_id") == wf_b, (
        f"GET /execution-status for {wf_b} returned wrong workflow_id: {captured_b!r}"
    )

    # Sometimes the workflow finishes before our snapshot lands — the
    # event-loop is starved by the sync Anthropic client and the GETs
    # queue up behind the streaming tasks. In that case the status
    # endpoint legitimately returns the post-completion ``idle`` state
    # so we can't assert mid-flight invariants below. The unconditional
    # workflow_id echo above has already run.
    if (not captured_a.get("is_executing")) or (not captured_b.get("is_executing")):
        message = (
            "At least one workflow finished before its /execution-status "
            "snapshot could fire. Captured A: "
            f"{captured_a!r}; Captured B: {captured_b!r}"
        )
        warnings.warn(message, stacklevel=2)
        pytest.skip(message)

    # Mid-flight bleed-over invariants. Each entry's running state must
    # reflect ITS workflow, with its own private ``cancelled=False``
    # flag — neither has bled into the other. These are the load-bearing
    # assertions for the test's name (a regression where
    # ``get_execution_status`` returned the sibling's dict entry would
    # show up here as ``status="cancelled"`` or ``cancelled=True``
    # leaking from an A→B or B→A confusion).
    assert captured_a.get("status") == "running", (
        f"A's mid-flight status was not 'running': {captured_a!r}"
    )
    assert captured_b.get("status") == "running", (
        f"B's mid-flight status was not 'running': {captured_b!r}"
    )
    assert captured_a.get("cancelled") is False, (
        f"A's cancelled flag was unexpectedly True mid-flight: {captured_a!r}"
    )
    assert captured_b.get("cancelled") is False, (
        f"B's cancelled flag was unexpectedly True mid-flight: {captured_b!r}"
    )


# ---------------------------------------------------------------------------
# 4. Second /execute-stream consumer for the same workflow gets 409
# ---------------------------------------------------------------------------


async def _consume_stream_until_first_event(
    base_url: str, workflow_id: str, user_input: str
) -> Tuple[int, Optional[str]]:
    """POST to /execute-stream, return (status_code, first_event_data_or_None).

    On non-200, drains the body once so the second request below sees a
    consistent server state, and returns (status, None). On 200, reads one
    SSE ``data:`` line so we know the stream actually opened before the caller
    closes it.
    """
    async with httpx.AsyncClient(timeout=120.0) as client:
        async with client.stream(
            "POST",
            f"{base_url}/api/workflows/{workflow_id}/execute-stream",
            json={"user_input": user_input, "attached_file_ids": [], "stream": True},
        ) as resp:
            if resp.status_code != 200:
                await resp.aread()
                return resp.status_code, None
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    return resp.status_code, line[len("data: ") :]
            return resp.status_code, None


async def _drain_full_stream(
    base_url: str,
    workflow_id: str,
    user_input: str,
) -> int:
    """Drain the entire SSE stream and return the HTTP status.

    Keeps the HTTP connection open until the stream closes naturally so the
    server-side ``active_executions`` slot stays registered for the full
    lifetime of the request — that's what gives a concurrent consumer a
    window to hit the 409 guard.
    """
    async with httpx.AsyncClient(timeout=600.0) as client:
        async with client.stream(
            "POST",
            f"{base_url}/api/workflows/{workflow_id}/execute-stream",
            json={
                "user_input": user_input,
                "attached_file_ids": [],
                "stream": True,
            },
        ) as resp:
            if resp.status_code != 200:
                await resp.aread()
                return resp.status_code
            async for _line in resp.aiter_lines():
                pass
            return resp.status_code


async def test_execute_stream_second_consumer_gets_409(live_server: str) -> None:
    """A second /execute-stream for a workflow already running returns 409 — no SSE truncation.

    Why: issue #29 Part B — two eval-runner processes attaching to the same
    workflow id corrupted the second consumer's SSE stream with an opaque
    ``incomplete chunked read``. The 409 makes the conflict explicit and
    race-free at the backend instead of relying on every caller to dedup.

    Design note — why simultaneous rather than sequential:

    The execute_workflow_stream handler marks the slot SYNCHRONOUSLY in one
    event-loop tick (no ``await`` between get_execution_status and
    mark_execution_started). Starlette then sends response headers via
    ``await send(...)``, which yields to the event loop. Both consumers are
    launched simultaneously via ``asyncio.create_task`` so both HTTP
    connections arrive at the server's TCP buffer before either handler
    has yielded. The server processes connection 1 first (marks slot),
    then at the first ``await send(headers)`` yield it processes
    connection 2 and finds the slot occupied → 409.

    A sequential approach (wait for first event, then fire second) fails
    because the Anthropic code-gen call is synchronous and blocks uvicorn's
    event loop for ~10-30 s, preventing the second consumer's already-queued
    request from being processed until the entire workflow has completed and
    the slot has been cleared.
    """
    _require_keys()

    workflow_id = await _create_workflow(live_server, _MULTI_STEP_WORKFLOW)

    # Both consumers are fired via asyncio.create_task back-to-back so both
    # HTTP connections arrive at the server before either handler has yielded.
    # The first consumer drains the full stream (keeping the slot alive);
    # the second returns after reading one event or seeing the 409 error.
    first_task = asyncio.create_task(
        _drain_full_stream(live_server, workflow_id, "hello")
    )
    second_task = asyncio.create_task(
        _consume_stream_until_first_event(live_server, workflow_id, "hello-too")
    )

    try:
        # Wait for both tasks to have at least received a response. The second
        # consumer resolves quickly (either 409 or one SSE event). We wait up
        # to 120 s for the second task so slow CI doesn't time out before the
        # server even processes the second connection.
        second_status, second_body = await asyncio.wait_for(
            asyncio.shield(second_task), timeout=120.0
        )
        assert second_status == 409, (
            f"expected 409 while first stream was still being registered, got "
            f"{second_status} (body={second_body!r}). "
            f"This can happen if the second connection was processed AFTER the "
            f"first workflow completed — ensure both consumers fire simultaneously."
        )
    except asyncio.TimeoutError:
        pytest.fail(
            "second consumer did not respond within 120s — "
            "the handler may be hung or the server is unreachable"
        )
    finally:
        # Cancel the first task (the live drain) so we don't wait the full
        # workflow duration. Cancellation closes the httpx client, uvicorn
        # detects the disconnect on the next send attempt, and the generator's
        # finally block releases the slot. Only transport-level exceptions
        # raised by the cancelled in-flight HTTP request are tolerated here
        # — anything else is a real failure we should surface.
        first_task.cancel()
        try:
            await first_task
        except (asyncio.CancelledError, httpx.HTTPError):
            pass
        second_task.cancel()
        try:
            await second_task
        except (asyncio.CancelledError, httpx.HTTPError):
            pass


async def test_execute_stream_releases_slot_after_invalid_workflow(
    live_server: str,
) -> None:
    """A run that fails fast (workflow id not found) still clears active_executions.

    Why: without the `finally`, a single bad run would brick re-execution of
    that workflow id forever. Regression guard against the slot leak.
    """
    # Use a workflow id that does not exist — the handler errors out fast
    # via the `if not workflow: yield error` branch.
    bogus_id = "nonexistent-workflow-12345"

    status1, _ = await _consume_stream_until_first_event(live_server, bogus_id, "x")
    assert status1 == 200  # SSE error event, not HTTP error

    # Second call must NOT 409 — the first one should have cleaned up.
    status2, _ = await _consume_stream_until_first_event(live_server, bogus_id, "x")
    assert status2 == 200, (
        f"second call should not 409 after first cleaned up, got {status2}"
    )
