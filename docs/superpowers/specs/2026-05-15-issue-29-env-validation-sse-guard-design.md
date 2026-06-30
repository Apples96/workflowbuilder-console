# Issue #29 — Startup env validation + SSE concurrency guard

**Date:** 2026-05-15
**Issue:** [paradigm/usescases/workflowbuilder#29](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/29)
**Scope:** Two unrelated operational ergonomics fixes bundled into one change because they were surfaced together by the 2026-05-14 sweep and the diffs don't overlap.

## Problem

Two failure modes from the 2026-05-14 comprehensive test sweep:

**A.** `docker run --rm wfb-dev:test` (no env file) crashes with an opaque Python traceback when `ANTHROPIC_API_KEY` is unset. An operator reading `docker logs` sees a stack frame in `api/main.py`, not a sentence telling them what to fix.

**B.** Two `tests/eval/runner.py --filter <same-test>` invocations against the same backend both attach to the same workflow's SSE stream; the second consumer's read terminates mid-stream with `peer closed connection without sending complete message body (incomplete chunked read)`. The workflow itself completes — only the second consumer fails, and the failure is opaque.

## Goals

- **A.** A missing required env var at container boot produces a single human-readable line on stderr and exit code 1 — no traceback.
- **B.** Two concurrent SSE consumers for the same `workflow_id` cannot collide. One gets the stream; the other gets a clean, machine-readable 409 with a message identifying the conflict.

## Non-goals

- Multiplexing SSE so multiple consumers can attach to the same execution. The issue explicitly defers this; we keep one-execution-one-consumer.
- Making `LIGHTON_API_KEY` server-side a hard requirement. The codebase contract is that it's an optional fallback — users can supply their own from the frontend. We warn at boot but don't exit.
- Unifying with `deployed-app-template/validate-env.sh`. That script validates the *deployed workflow's* env file, a different artifact with a different required-var set.

---

## Part A — Startup env validation

### Approach

Extend `api/config.py`'s `Settings.validate()` and call it from `api/main.py` at module-import time. This is the path uvicorn takes via `api.index:app`, so the same code covers `docker run`, local `uvicorn`, and the `__main__` block.

### Behavior

`validate_startup_env(settings)` (new helper, lives in `api/config.py`):

- **Hard-fail** when `ANTHROPIC_API_KEY` is empty:
  - Write to `sys.stderr`:
    ```
    FATAL: required env var ANTHROPIC_API_KEY not set.
    Set it before starting the container, e.g.:
      docker run --env-file .env wfb-dev:test
    See .env.example for the full list.
    ```
  - `sys.exit(1)`. No traceback.
- **Warn** when `LIGHTON_API_KEY` is empty: single `logger.warning(...)` line saying the server-side fallback is unset and users will need to supply their own via the frontend / `X-Paradigm-Api-Key` header. Does not exit.

The existing `Settings.validate()` (raises `ValueError`) stays — it's the test-friendly form. `validate_startup_env()` is the boot-time wrapper that converts that into a clean exit.

### Wiring

In `api/main.py`, immediately after `from .config import settings`:

```python
from .config import settings, validate_startup_env
validate_startup_env(settings)
```

This runs at module import, before the heavy imports that follow. Both `api.index:app` (Docker) and `python -m api.main` (dev) hit it.

### Tests

Extend `tests/test_unit_config.py`:

- **Test: missing key exits with clear message** — Why: regression guard against re-introducing the opaque traceback.
  Build a fresh `Settings` with `ANTHROPIC_API_KEY` cleared, capture stderr, call `validate_startup_env(s)` inside `pytest.raises(SystemExit) as exc`. Assert `exc.value.code == 1`, captured stderr contains `ANTHROPIC_API_KEY`, and does **not** contain `Traceback`.
- **Test: missing LIGHTON_API_KEY warns but does not exit** — Why: making this hard-required would break the per-user-key flow.
  Set `ANTHROPIC_API_KEY=sk-test`, clear `LIGHTON_API_KEY`, call `validate_startup_env(s)` under `caplog`, assert no `SystemExit` and one `WARNING` record naming `LIGHTON_API_KEY`.
- **Test: both keys present is silent** — Why: the happy path shouldn't log noise.

---

## Part B — SSE concurrency guard (backend-side 409)

### Approach

Reject duplicate consumers at the `/api/workflows/{id}/execute-stream` handler. `active_executions` (already maintained in `api/main.py`) is the single source of truth; the check is atomic inside the handler so two concurrent requests can't both pass it.

### Behavior

At the top of the `execute-stream` endpoint, after request validation but **before** `mark_execution_started`:

```python
state = get_execution_status(workflow_id)
if state and state.get("status") == "running":
    raise HTTPException(
        status_code=409,
        detail=(
            f"Workflow {workflow_id} is already being executed by another "
            "consumer. Wait for the existing execution to finish before "
            "starting a new one."
        ),
    )
```

`mark_execution_started` already overwrites the dict slot, so the existing happy-path semantics are unchanged.

### Runner-side handling

In `tests/eval/runner.py`'s `execute_workflow`, catch `httpx.HTTPStatusError` for 409 and surface it as a clean error in the result dict (`status="error"`, `error="workflow already running (409)"`) instead of letting it bubble as a generic HTTP error or, worse, a truncated SSE read.

### Tests

Extend `tests/test_concurrency.py` (or add a focused new module):

- **Test: second concurrent execute-stream gets 409** — Why: the whole reason for this change; a regression here re-opens the foot-gun.
  Boot a test client, start one streaming consumer in a task, in a second task start another for the same `workflow_id`, assert exactly one receives stream events and the other gets HTTP 409 with the conflict message.
- **Test: 409 does not leak execution state** — Why: a botched check could mark the second request as the new owner and corrupt the dict.
  After the 409, assert `active_executions[workflow_id]["status"] == "running"` (still the first consumer) and the first stream completes normally.

Mark these `@pytest.mark.integration` because they need the FastAPI app + a real or fixture-backed workflow.

---

## Risks / open questions

- **Stale `active_executions` entry blocks new runs.** If a previous execution crashed without hitting `mark_execution_completed`, the dict slot stays `running` and new runs are wrongly rejected. Mitigation: the existing `mark_execution_completed` is called in both success and exception paths of the executor — confirm during implementation. If gaps exist, add a `finally` guard rather than expanding scope here.
- **Issue text says `LIGHTON_API_KEY` is required.** Spec departs from the issue's literal recommendation and treats it as optional-warned, matching `config.py`'s existing docstring and the per-user-key UX. If product disagrees, flipping to hard-fail is a one-line change.

## Acceptance

A.
- `docker run --rm wfb-dev:test` with no env file: exit code 1, single line on stderr naming `ANTHROPIC_API_KEY`, no `Traceback`.
- New unit tests in `tests/test_unit_config.py` pass.

B.
- Two `tests/eval/runner.py --filter <same-test>` invocations against the same backend: one passes normally, the other terminates with a 409-mapped error message — no `incomplete chunked read`.
- New integration tests in `tests/test_concurrency.py` pass.
