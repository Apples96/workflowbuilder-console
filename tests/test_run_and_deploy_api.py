"""HTTP integration tests for the run-and-deploy + deploy-status endpoints.

The cell executor and the web/MCP gateways are monkey-patched so the trigger
flow runs deterministically in milliseconds with no live Anthropic / Paradigm
calls. We're not testing the executor or the gateways here — they have their
own suites. What we *are* testing is the state machine exposed to external
pollers (e.g. synthetic-workflow.lighton.ai):

  - the 202 ack carries the URL the caller polls
  - status transitions to "completed" with both web + MCP URLs populated
  - status transitions to "failed" with a non-empty error string
  - a second trigger landing while the first is still running does NOT spawn
    a duplicate background task (TOCTOU guard around the in-store check)
  - /deploy-status is gated on the Paradigm API key the trigger was issued with
    (regression guard against the C1 token-leak bypass)
  - an uncaught exception inside the detached background task still lands the
    job in a terminal failed state (regression guard against the C2 "stuck
    running forever" bug)
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncGenerator, Dict

import pytest
from fastapi.testclient import TestClient

from api import main as api_main
from api.workflow import build_pipeline as build_pipeline_module
from api.workflow import deploy_jobs as deploy_jobs_module
from api.workflow.models import (
    CellStatus,
    Workflow,
    WorkflowCell,
    WorkflowPlan,
)

pytestmark = pytest.mark.integration

_API_KEY = "test-paradigm-key"
_AUTH = {"X-Paradigm-Api-Key": _API_KEY}


@pytest.fixture
def client(monkeypatch):
    """Fresh app + clean global state, with the anyio portal alive across calls.

    The deploy job store, workflow executor caches, and per-workflow lock
    map are all module-level singletons. Without an explicit reset they
    leak job state across tests and break the idempotency assertions.

    The ``with TestClient(...) as c`` form is load-bearing: it keeps the
    anyio blocking portal (and its event loop) running across multiple
    requests, which is what allows the ``asyncio.create_task`` background
    task spawned in /run-and-deploy to keep advancing while the test polls
    /deploy-status. Without it, the loop spins down between requests and
    any ``await asyncio.sleep`` inside the background task never wakes.
    """
    monkeypatch.setattr(api_main.settings, "anthropic_api_key", "stub-anthropic-key")
    monkeypatch.setattr(api_main.settings, "lighton_api_key", _API_KEY)
    monkeypatch.setattr(deploy_jobs_module, "redis_client", None)

    deploy_jobs_module.deploy_job_store._jobs.clear()
    api_main.workflow_executor.workflows.clear()
    api_main.workflow_executor.workflow_plans.clear()
    api_main._run_and_deploy_locks.clear()

    with TestClient(api_main.app) as c:
        yield c


def _seed_workflow_with_plan(workflow_id: str, num_cells: int = 2) -> None:
    wf = Workflow(
        id=workflow_id,
        name="Test WF",
        description="Test workflow description",
        status="ready",
    )
    api_main.workflow_executor.store_workflow(wf)
    cells = [
        WorkflowCell(
            id="cell-{}".format(i),
            workflow_id=workflow_id,
            step_number=i + 1,
            name="c{}".format(i),
        )
        for i in range(num_cells)
    ]
    plan = WorkflowPlan(id="plan-1", workflow_id=workflow_id, cells=cells)
    api_main.workflow_executor.store_workflow_plan(workflow_id, plan)


def _install_fake_executor(monkeypatch, *, fail: bool = False, sleep_s: float = 0.0):
    """Patch ``CellExecutor`` with an in-memory async generator.

    On success the fake advances every cell to ``COMPLETED`` so the post-execution
    guard in ``_run_and_deploy_background`` is satisfied. ``sleep_s`` keeps the
    task parked long enough for the idempotency test to land its second trigger
    while the first is still in flight.
    """

    class _FakeCellExecutor:
        def __init__(self, *args, **kwargs):
            pass

        async def execute_workflow_stepwise(
            self,
            *,
            plan,
            user_input: str,
            attached_file_ids,
            workflow_description: str = "",
        ) -> AsyncGenerator[Dict[str, Any], None]:
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            if sleep_s:
                await asyncio.sleep(sleep_s)
            for c in plan.cells:
                yield {"type": "cell_executing", "cell_id": c.id}
                if fail:
                    yield {"type": "workflow_failed", "error": "synthetic boom"}
                    return
                c.status = CellStatus.COMPLETED
                yield {"type": "cell_completed", "cell_id": c.id}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kwargs):
            async for ev in self.execute_workflow_stepwise(**kwargs):
                yield ev

    monkeypatch.setattr(build_pipeline_module, "CellExecutor", _FakeCellExecutor)


def _install_fake_gateways(monkeypatch):
    """Bypass the LLM-heavy register paths in both gateways."""

    class _FakeWebReg:
        access_token = "web-tok-xyz"
        workflow_name = "Test WF"
        workflow_description = "A test workflow."

    class _FakeMcpReg:
        bearer_token = "mcp-bearer-xyz"
        tool_name = "test-wf"

    async def _fake_web_register(_workflow_id: str):
        return _FakeWebReg()

    def _fake_mcp_register(_workflow_id: str):
        return _FakeMcpReg()

    monkeypatch.setattr(api_main.web_gateway, "register", _fake_web_register)
    monkeypatch.setattr(api_main.mcp_gateway, "register", _fake_mcp_register)


def _install_fake_autosave(monkeypatch):
    """Stub autosave so tests don't touch the dev SQLite DB."""
    monkeypatch.setattr(api_main, "_autosave_workflow", lambda **_kwargs: None)


def _wait_for_terminal(
    client: TestClient, workflow_id: str, timeout_s: float = 5.0
) -> Dict[str, Any]:
    """Poll deploy-status until status is no longer "running".

    The TestClient's anyio portal keeps the event loop alive across requests,
    so the background ``asyncio.create_task`` continues to run between polls.
    """
    deadline = time.time() + timeout_s
    last_body: Dict[str, Any] = {}
    while time.time() < deadline:
        r = client.get(
            "/api/workflows/{}/deploy-status".format(workflow_id), headers=_AUTH
        )
        if r.status_code == 200:
            last_body = r.json()
            if last_body["status"] in ("completed", "failed"):
                return last_body
        time.sleep(0.05)
    raise AssertionError(
        "deploy-status never reached terminal state within {}s (last body: {})".format(
            timeout_s, last_body
        )
    )


# ---------------------------------------------------------------------------
# Pre-flight: missing workflow / missing job
# ---------------------------------------------------------------------------


def test_run_and_deploy_404_when_workflow_missing(client):
    """An unknown workflow_id must 404 before any background task spawns.

    Reason: a fire-and-forget endpoint that 202s on a missing workflow would
    leave the caller polling a job that never appears — worse UX than a clean
    upfront error.
    """
    r = client.post(
        "/api/workflows/does-not-exist/run-and-deploy",
        json={"user_input": "hi"},
        headers=_AUTH,
    )
    assert r.status_code == 404


def test_deploy_status_404_when_no_job_was_ever_triggered(client):
    """deploy-status for a workflow that was never run-and-deployed must 404.

    Reason: we never auto-create job rows, so 404 is the unambiguous signal
    to the caller that they need to trigger /run-and-deploy first.
    """
    r = client.get("/api/workflows/does-not-exist/deploy-status", headers=_AUTH)
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 202 ack + completion path
# ---------------------------------------------------------------------------


def test_run_and_deploy_returns_202_with_status_url(client, monkeypatch):
    """The ack must carry exactly the fields the caller polls on.

    Reason: synthwf reads ``status_url`` verbatim. A typo or path drift here
    breaks the entire trigger flow silently, with no obvious failure mode
    on the WB side.
    """
    _seed_workflow_with_plan("wf-ack")
    _install_fake_executor(monkeypatch)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    r = client.post(
        "/api/workflows/wf-ack/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    assert r.status_code == 202
    body = r.json()
    assert body["workflow_id"] == "wf-ack"
    assert body["status"] == "running"
    assert body["status_url"] == "/api/workflows/wf-ack/deploy-status"
    assert body["started_at"], "ack must carry a started_at timestamp"

    # Drain to completion so the test fixture's monkey-patched state is fully
    # consumed before the next test runs.
    _wait_for_terminal(client, "wf-ack")


def test_run_and_deploy_completes_and_populates_both_urls(client, monkeypatch):
    """End-to-end happy path: status reaches completed with web + MCP URLs.

    Reason: this is the exact shape synthwf consumes. If web_url or mcp_url
    is missing on completion, the upstream caller sees a "successful" deploy
    pointing at no addressable resources.
    """
    _seed_workflow_with_plan("wf-happy", num_cells=2)
    _install_fake_executor(monkeypatch)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    ack = client.post(
        "/api/workflows/wf-happy/run-and-deploy",
        json={"user_input": "go", "attached_file_ids": [42]},
        headers=_AUTH,
    )
    assert ack.status_code == 202

    final = _wait_for_terminal(client, "wf-happy")
    assert final["status"] == "completed"
    assert final["error"] is None
    assert final["cells_completed"] == 2
    assert final["total_cells"] == 2
    assert "/app/wf-happy/?token=web-tok-xyz" in final["web_url"]
    assert final["web_url_no_token"].endswith("/app/wf-happy/")
    assert final["web_access_token"] == "web-tok-xyz"
    assert final["mcp_url"].endswith("/mcp/wf-happy")
    assert final["mcp_bearer_token"] == "mcp-bearer-xyz"
    assert final["mcp_tool_name"] == "test-wf"


# ---------------------------------------------------------------------------
# Failure path
# ---------------------------------------------------------------------------


def test_run_and_deploy_marks_failed_when_executor_emits_failure(client, monkeypatch):
    """workflow_failed event must propagate to status="failed" + error.

    Reason: a job stuck in "running" indefinitely after a real failure is
    strictly worse than a 500 — the UI can't even decide whether to retry.
    Pollers need a clean signal.
    """
    _seed_workflow_with_plan("wf-fail")
    _install_fake_executor(monkeypatch, fail=True)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    r = client.post(
        "/api/workflows/wf-fail/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    assert r.status_code == 202

    final = _wait_for_terminal(client, "wf-fail")
    assert final["status"] == "failed"
    assert final["error"] is not None
    assert "synthetic boom" in final["error"]
    assert final["web_url"] is None
    assert final["mcp_url"] is None


# ---------------------------------------------------------------------------
# Idempotency / TOCTOU guard
# ---------------------------------------------------------------------------


def test_duplicate_trigger_while_running_does_not_spawn_second_task(
    client, monkeypatch
):
    """Two near-simultaneous triggers must coalesce into a single background run.

    Reason: a retrying client (network blip, hot-reload) hitting the endpoint
    twice in quick succession used to be able to race past the in-store check
    and spawn two ``asyncio.create_task`` calls — both writing to the shared
    ``plan.cells`` list. The per-workflow asyncio.Lock around the check + save
    closes that window. This test would have failed before the lock was added.
    """
    _seed_workflow_with_plan("wf-dup", num_cells=2)

    # Long enough that the second POST lands while the first is parked.
    call_count = {"n": 0}

    class _SlowExecutor:
        def __init__(self, *a, **k):
            pass

        async def execute_workflow_stepwise(self, *, plan, **kwargs):
            call_count["n"] += 1
            yield {"type": "workflow_start", "total_cells": len(plan.cells)}
            await asyncio.sleep(0.4)
            for c in plan.cells:
                c.status = CellStatus.COMPLETED
                yield {"type": "cell_completed", "cell_id": c.id}
            yield {"type": "workflow_completed"}

        async def execute_workflow_parallel(self, **kw):
            async for ev in self.execute_workflow_stepwise(**kw):
                yield ev

    monkeypatch.setattr(build_pipeline_module, "CellExecutor", _SlowExecutor)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    r1 = client.post(
        "/api/workflows/wf-dup/run-and-deploy",
        json={"user_input": "first"},
        headers=_AUTH,
    )
    assert r1.status_code == 202
    started_at_1 = r1.json()["started_at"]

    # The second trigger fires immediately. The executor's asyncio.sleep keeps
    # the first task parked, so the in-store job is still "running" here.
    r2 = client.post(
        "/api/workflows/wf-dup/run-and-deploy",
        json={"user_input": "second"},
        headers=_AUTH,
    )
    assert r2.status_code == 202
    body2 = r2.json()
    assert body2["started_at"] == started_at_1, (
        "duplicate trigger started a new job — the idempotency check failed"
    )
    assert "already in progress" in (body2.get("message") or "").lower()

    _wait_for_terminal(client, "wf-dup")
    assert call_count["n"] == 1, (
        "executor was invoked {} times — duplicate trigger spawned a duplicate "
        "background task".format(call_count["n"])
    )


# ---------------------------------------------------------------------------
# /deploy-status auth gate (regression for the C1 token-leak finding)
# ---------------------------------------------------------------------------


def test_deploy_status_requires_paradigm_api_key(client, monkeypatch):
    """Without any API key, /deploy-status must 401, not return tokens.

    Reason: workflow_id is high-entropy but not secret (it flows through
    frontend logs, browser history, CORS-allowed preview URLs). If the
    endpoint were unauthenticated, anyone who observed the id could harvest
    the web_access_token and mcp_bearer_token embedded in the response on
    completion.
    """
    # Force the get_paradigm_api_key helper to require a header — no .env
    # fallback for this test.
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")
    _seed_workflow_with_plan("wf-noauth")
    _install_fake_executor(monkeypatch)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    # Trigger with the right key so a job exists.
    monkeypatch.setattr(api_main.settings, "lighton_api_key", _API_KEY)
    client.post(
        "/api/workflows/wf-noauth/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    _wait_for_terminal(client, "wf-noauth")

    # Now poll without the header. The .env fallback must not kick in for
    # an external caller — we want a hard 401.
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")
    r = client.get("/api/workflows/wf-noauth/deploy-status")
    assert r.status_code == 401, (
        "deploy-status returned {} without a Paradigm key — credentials leak".format(
            r.status_code
        )
    )


def test_deploy_status_rejects_different_api_key(client, monkeypatch):
    """Polling with a different API key than the trigger's must 403.

    Reason: even when a caller is authenticated, they should not be able to
    poll a job triggered by a different caller. The job is bound to the
    SHA-256 of the trigger's key; mismatch must reject before returning the
    embedded web/MCP tokens.
    """
    _seed_workflow_with_plan("wf-otherkey")
    _install_fake_executor(monkeypatch)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    client.post(
        "/api/workflows/wf-otherkey/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    _wait_for_terminal(client, "wf-otherkey")

    # Same env-fallback removal so a different header isn't silently rescued.
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "")
    r = client.get(
        "/api/workflows/wf-otherkey/deploy-status",
        headers={"X-Paradigm-Api-Key": "some-other-attacker-key"},
    )
    assert r.status_code == 403, (
        "deploy-status returned {} for a mismatched key — auth gate is open".format(
            r.status_code
        )
    )
    # And the body must not leak the real tokens in the error detail.
    assert "web-tok-xyz" not in r.text
    assert "mcp-bearer-xyz" not in r.text


def test_deploy_status_same_key_succeeds_after_trigger(client, monkeypatch):
    """The matched-key happy path: a successful trigger's tokens come back.

    Reason: the auth gate is useless if it also blocks the legitimate caller.
    Pairs with the rejection test above to bound the policy on both sides.
    """
    _seed_workflow_with_plan("wf-samekey")
    _install_fake_executor(monkeypatch)
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    client.post(
        "/api/workflows/wf-samekey/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    final = _wait_for_terminal(client, "wf-samekey")
    assert final["web_access_token"] == "web-tok-xyz"
    assert final["mcp_bearer_token"] == "mcp-bearer-xyz"


# ---------------------------------------------------------------------------
# Background-task crash recovery (regression for the C2 "stuck running" finding)
# ---------------------------------------------------------------------------


def test_background_task_crash_marks_job_failed(client, monkeypatch):
    """An uncaught exception in the detached task must land in status=failed.

    Reason: the original code wrapped the cell executor in a try/except that
    caught Exception and persisted ``failed``. But anything raising *before*
    entering the try block — or an asyncio.CancelledError during shutdown —
    would leave the job in ``running`` forever. The add_done_callback hooked
    in /run-and-deploy is what closes that gap; this test would fail without it.
    """
    _seed_workflow_with_plan("wf-crash")
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    async def _crashing_background(**_kwargs):
        # Simulate a crash before the inner try/except could catch it.
        # In production this would be e.g. ImportError raised on a deferred
        # module import, or CancelledError on shutdown.
        raise RuntimeError("detached-task crash before try-block")

    monkeypatch.setattr(api_main, "_run_and_deploy_background", _crashing_background)

    r = client.post(
        "/api/workflows/wf-crash/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    assert r.status_code == 202

    final = _wait_for_terminal(client, "wf-crash")
    assert final["status"] == "failed"
    assert final["error"] is not None
    assert "detached-task crash before try-block" in final["error"]


def test_lost_job_state_persists_failed_marker(client, monkeypatch):
    """If the job row vanishes before the bg task runs, write a failed marker.

    Reason: the inner ``deploy_job_store.get(workflow_id)`` early-return used
    to log and silently return, leaving the poller on ``running`` until the
    Redis TTL. The fix persists a synthesized failed record so the poller
    sees a terminal state on the next call.
    """
    _seed_workflow_with_plan("wf-lost")
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    # Install an executor that wouldn't crash if it ran, but we'll wipe the
    # store before the bg task can read it.
    _install_fake_executor(monkeypatch)

    # Patch _run_and_deploy_background to clear the store on entry, simulating
    # the "row disappeared between trigger and background-task start" race.
    original_bg = api_main._run_and_deploy_background

    async def _bg_with_wiped_store(**kwargs):
        deploy_jobs_module.deploy_job_store._jobs.clear()
        await original_bg(**kwargs)

    monkeypatch.setattr(api_main, "_run_and_deploy_background", _bg_with_wiped_store)

    r = client.post(
        "/api/workflows/wf-lost/run-and-deploy",
        json={"user_input": "go"},
        headers=_AUTH,
    )
    assert r.status_code == 202

    final = _wait_for_terminal(client, "wf-lost")
    assert final["status"] == "failed"
    assert final["error"] is not None
    assert "lost" in final["error"].lower()


def test_background_task_crash_redacts_caller_api_key(client, monkeypatch):
    """A bare api_key in the crash message must be stripped before persisting.

    Reason (post-2nd-review hardening): ``_finalize_bg_task_on_crash`` runs
    on the path where the task escapes *outside* its own try/except, so the
    Paradigm key never went through the regular ``redact_and_cap`` call
    inside ``_run_and_deploy_background``. Without plumbing the key through
    the done-callback, a ``RuntimeError("auth failed for key <paradigm>")``
    would land verbatim in ``job.error`` and be returned by /deploy-status
    to any holder of the matching api_key_hash. This test fails closed if
    that plumbing regresses.
    """
    _seed_workflow_with_plan("wf-crash-leak")
    _install_fake_gateways(monkeypatch)
    _install_fake_autosave(monkeypatch)

    leaky_key = "paradigm-leaky-deadbeef-1234567890"

    async def _leaking_background(**_kwargs):
        # Crash *before* the inner try/except can run — that's the branch
        # _finalize_bg_task_on_crash exists to cover.
        raise RuntimeError(f"auth failed for key {leaky_key}")

    monkeypatch.setattr(api_main, "_run_and_deploy_background", _leaking_background)

    leaky_headers = {"X-Paradigm-Api-Key": leaky_key}
    r = client.post(
        "/api/workflows/wf-crash-leak/run-and-deploy",
        json={"user_input": "go"},
        headers=leaky_headers,
    )
    assert r.status_code == 202

    # Poll inline with the leaky_key since the job's api_key_hash is bound
    # to it — _wait_for_terminal uses the suite-wide _API_KEY which would 403.
    deadline = time.time() + 5.0
    final: Dict[str, Any] = {}
    while time.time() < deadline:
        poll = client.get(
            "/api/workflows/wf-crash-leak/deploy-status", headers=leaky_headers
        )
        if poll.status_code == 200 and poll.json()["status"] in ("completed", "failed"):
            final = poll.json()
            break
        time.sleep(0.05)
    assert final, "deploy-status never reached a terminal state"
    assert final["status"] == "failed"
    assert final["error"] is not None
    # The raw key must never appear in the persisted error.
    assert leaky_key not in final["error"]
    # And the redaction signal must be present (either the marker survived
    # or the truncation suffix made it through — either is acceptable).
    assert "***REDACTED***" in final["error"] or final["error"].endswith("…[REDACTED]")


def test_run_and_deploy_refuses_missing_api_key_no_env_fallback(client, monkeypatch):
    """No X-Paradigm-Api-Key header -> 401, even when LIGHTON_API_KEY is set.

    Reason (post-#38 hardening): /run-and-deploy drives execute_and_register,
    which exec()s LLM-generated cell code. Accepting the server .env fallback
    would let any network caller hit the LLM-codegen-and-exec chain backed
    by the server's stored key. Same rationale as /workflows/build B5; this
    test pins the explicit-only contract."""
    _seed_workflow_with_plan("wf-no-key")
    # Make sure the .env fallback is non-empty so we're really exercising
    # the explicit-only refusal, not a missing-everything 401.
    monkeypatch.setattr(api_main.settings, "lighton_api_key", "server-stored-key")
    r = client.post(
        "/api/workflows/wf-no-key/run-and-deploy",
        json={"user_input": "go"},
    )
    assert r.status_code == 401, r.text
    assert "X-Paradigm-Api-Key" in r.json()["detail"]
