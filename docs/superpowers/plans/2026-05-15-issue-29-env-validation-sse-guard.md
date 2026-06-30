# Issue #29 Implementation Plan — Startup env validation + SSE concurrency guard

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the opaque traceback on missing `ANTHROPIC_API_KEY` at container boot with a clean exit, and stop a second SSE consumer from corrupting the first consumer's stream when both attach to the same workflow.

**Architecture:** Two independent changes inside `api/`. Part A adds a `validate_startup_env()` helper in `api/config.py` and calls it once at module-import time in `api/main.py`. Part B adds a synchronous atomic check at the top of `/execute-stream` against the in-process `active_executions` dict (already used by `/execute-with-evaluation`) and registers/clears the entry around the streaming response so the check has correct state. Runner-side handles the resulting 409 cleanly.

**Tech Stack:** FastAPI, pytest, httpx async SSE client. Python 3.12.

**Spec:** `docs/superpowers/specs/2026-05-15-issue-29-env-validation-sse-guard-design.md`.

---

## File Structure

**Modified:**
- `api/config.py` — add `validate_startup_env(settings)` helper next to existing `Settings.validate()`.
- `api/main.py` — call `validate_startup_env(settings)` at module import; add 409 guard + `mark_execution_started`/`mark_execution_completed` lifecycle in `execute_workflow_stream` (around `api/main.py:649-763`).
- `tests/test_unit_config.py` — add three tests for Part A.
- `tests/test_concurrency.py` — add one new integration test for Part B.
- `tests/eval/runner.py` — handle 409 cleanly in `execute_workflow` (around `api/main.py` ... actually `tests/eval/runner.py:206-250`).

**Not modified:**
- `/execute-parallel` and `/execute-with-evaluation` keep current behavior. The issue is scoped to `/execute-stream`; widening would expand blast radius without buying anything for the reported failure.

---

### Task 1: Part A — Failing test for hard-fail on missing ANTHROPIC_API_KEY

**Files:**
- Modify: `tests/test_unit_config.py` (extend the existing `TestSettings` class).

- [ ] **Step 1: Add the failing test**

Append to `tests/test_unit_config.py`, inside the `TestSettings` class (keep the existing `_make_settings` helper):

```python
    def test_validate_startup_env_missing_anthropic_exits_cleanly(self, monkeypatch, capsys):
        """Missing ANTHROPIC_API_KEY at boot must exit(1) with a single line on stderr — no traceback.

        Why: regression guard against the opaque KeyError/traceback in `docker logs`
        reported in issue #29 (Part A). A new operator should be able to fix the
        problem from the message alone.
        """
        from api.config import Settings, validate_startup_env

        # Stripped env: no ANTHROPIC_API_KEY, no LIGHTON_API_KEY.
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
        s = Settings()

        with pytest.raises(SystemExit) as excinfo:
            validate_startup_env(s)

        assert excinfo.value.code == 1
        captured = capsys.readouterr()
        assert "ANTHROPIC_API_KEY" in captured.err
        assert "FATAL" in captured.err
        # No traceback frame markers leaked through.
        assert "Traceback" not in captured.err
        assert 'File "' not in captured.err
```

- [ ] **Step 2: Run the test to confirm it fails for the right reason**

Run: `cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder/.claude/worktrees/3 && pytest tests/test_unit_config.py::TestSettings::test_validate_startup_env_missing_anthropic_exits_cleanly -v`

Expected: ImportError / `cannot import name 'validate_startup_env' from 'api.config'`. If the failure is anything else, stop and investigate before implementing.

- [ ] **Step 3: Commit**

```bash
git add tests/test_unit_config.py
git commit -m "test(config): failing test for startup env validation (issue #29 Part A)"
```

---

### Task 2: Part A — Implement `validate_startup_env()`

**Files:**
- Modify: `api/config.py` (append to end of file, after the `settings = Settings()` line).

- [ ] **Step 1: Add the helper to `api/config.py`**

Append below the existing `settings = Settings()` line:

```python
import sys
import logging

_startup_logger = logging.getLogger(__name__)


def validate_startup_env(settings_obj: Settings) -> None:
    """Validate env vars at container boot. Exit cleanly on hard-required misses.

    Hard-required:
        ANTHROPIC_API_KEY — the server-side LLM key. Without it nothing works.

    Soft-required (warn-only):
        LIGHTON_API_KEY — the server-side Paradigm fallback. Users can supply
        their own from the frontend via X-Paradigm-Api-Key, so an empty value
        is degraded mode, not broken.

    On hard-required miss: prints a single human-readable block to stderr and
    calls sys.exit(1). No traceback. This is what an operator sees in
    `docker logs` after a misconfigured `docker run`.
    """
    if not settings_obj.anthropic_api_key:
        sys.stderr.write(
            "FATAL: required env var ANTHROPIC_API_KEY not set.\n"
            "Set it before starting the container, e.g.:\n"
            "  docker run --env-file .env wfb-dev:test\n"
            "See .env.example for the full list.\n"
        )
        sys.exit(1)

    if not settings_obj.lighton_api_key:
        _startup_logger.warning(
            "LIGHTON_API_KEY not set on the server. Per-request paths still "
            "work if callers supply X-Paradigm-Api-Key; server-side fallback "
            "is disabled."
        )
```

- [ ] **Step 2: Run the new test, confirm it passes**

Run: `pytest tests/test_unit_config.py::TestSettings::test_validate_startup_env_missing_anthropic_exits_cleanly -v`

Expected: PASS.

- [ ] **Step 3: Run the full `test_unit_config.py` suite, confirm nothing else regressed**

Run: `pytest tests/test_unit_config.py -v`

Expected: all tests pass.

- [ ] **Step 4: Commit**

```bash
git add api/config.py
git commit -m "feat(config): add validate_startup_env for clean boot-time failure (issue #29 Part A)"
```

---

### Task 3: Part A — Wire `validate_startup_env()` into `api/main.py`

**Files:**
- Modify: `api/main.py:18` (the existing `from .config import settings` line).

- [ ] **Step 1: Update the import and call the validator at module load**

Replace line 18 of `api/main.py`:

```python
from .config import settings
```

with:

```python
from .config import settings, validate_startup_env

validate_startup_env(settings)
```

The call happens at module import time, before any of the heavy `from .workflow...` imports below it. Both the `api.index:app` (Docker `CMD`) path and the `python -m api.main` (local dev `__main__` block) hit this.

- [ ] **Step 2: Sanity-check the boot path manually**

Run the negative case once locally to verify the operator UX:

```bash
cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder/.claude/worktrees/3
env -i PATH="$PATH" python -c "from api import index" 2>&1 | head -5
```

Expected stderr starts with `FATAL: required env var ANTHROPIC_API_KEY not set.` and exit code is 1. No `Traceback`. If the command instead prints a traceback, the validator is wired after something that imports the key — go back and move the call earlier.

Then re-run with a key set to confirm the happy path doesn't print anything spurious:

```bash
ANTHROPIC_API_KEY=sk-test python -c "from api import index; print('import ok')" 2>&1 | tail -5
```

Expected: `import ok` (plus possibly a `WARNING` line about `LIGHTON_API_KEY` — that's fine).

- [ ] **Step 3: Run the unit suite, confirm nothing regressed**

Run: `pytest tests/test_unit_config.py -v && ruff check api/config.py api/main.py`

Expected: green.

- [ ] **Step 4: Commit**

```bash
git add api/main.py
git commit -m "fix(boot): validate ANTHROPIC_API_KEY at startup (issue #29 Part A)"
```

---

### Task 4: Part A — Tests for warn-only LIGHTON_API_KEY and silent happy path

**Files:**
- Modify: `tests/test_unit_config.py` (extend `TestSettings`).

- [ ] **Step 1: Add the two tests**

Append to `TestSettings`:

```python
    def test_validate_startup_env_missing_lighton_warns_but_does_not_exit(
        self, monkeypatch, caplog
    ):
        """Missing LIGHTON_API_KEY must warn, not exit.

        Why: making it hard-required would break the per-user-key flow where
        the frontend supplies the key via X-Paradigm-Api-Key on each request.
        """
        import logging
        from api.config import Settings, validate_startup_env

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        monkeypatch.delenv("LIGHTON_API_KEY", raising=False)
        s = Settings()

        with caplog.at_level(logging.WARNING, logger="api.config"):
            validate_startup_env(s)  # must not raise SystemExit

        assert any(
            "LIGHTON_API_KEY" in rec.message and rec.levelno == logging.WARNING
            for rec in caplog.records
        ), f"expected one WARNING about LIGHTON_API_KEY, got {caplog.records!r}"

    def test_validate_startup_env_both_keys_present_is_silent(
        self, monkeypatch, capsys, caplog
    ):
        """Happy path must not write to stderr or log warnings.

        Why: every container boot pays the cost of these lines in `docker logs`,
        so noise here is real operational tax.
        """
        import logging
        from api.config import Settings, validate_startup_env

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        monkeypatch.setenv("LIGHTON_API_KEY", "lo-test")
        s = Settings()

        with caplog.at_level(logging.WARNING, logger="api.config"):
            validate_startup_env(s)

        captured = capsys.readouterr()
        assert captured.err == ""
        assert not [
            rec for rec in caplog.records if rec.levelno >= logging.WARNING
        ], f"expected no warnings, got {caplog.records!r}"
```

- [ ] **Step 2: Run the new tests, confirm they pass**

Run: `pytest tests/test_unit_config.py -v -k "validate_startup_env"`

Expected: all three `validate_startup_env_*` tests pass.

- [ ] **Step 3: Commit**

```bash
git add tests/test_unit_config.py
git commit -m "test(config): cover warn-only and silent paths of validate_startup_env (issue #29 Part A)"
```

---

### Task 5: Part B — Failing integration test for 409 on concurrent `/execute-stream`

**Files:**
- Modify: `tests/test_concurrency.py` (append a new test function at module level — same style as the existing module).

- [ ] **Step 1: Read the existing helpers in `tests/test_concurrency.py`**

The file already has `_require_keys`, `_create_workflow`, `_MULTI_STEP_WORKFLOW`, and a `live_server` fixture from `tests/conftest.py`. Reuse them — do not duplicate.

- [ ] **Step 2: Append the test**

Add at the end of `tests/test_concurrency.py`:

```python
async def _consume_stream_until_first_event(
    base_url: str, workflow_id: str, user_input: str
) -> Tuple[int, Optional[str]]:
    """POST to /execute-stream, return (status_code, first_event_data_or_None).

    On non-200, drains the body once so the second request below sees a
    consistent server state, and returns (status, None). On 200, reads one
    SSE `data:` line so we know the stream actually opened before the caller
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
                    return resp.status_code, line[len("data: "):]
            return resp.status_code, None


@pytest.mark.asyncio
async def test_execute_stream_second_consumer_gets_409(live_server: str) -> None:
    """A second /execute-stream for a workflow already running returns 409 — no SSE truncation.

    Why: issue #29 Part B — two eval-runner processes attaching to the same
    workflow id corrupted the second consumer's SSE stream with an opaque
    `incomplete chunked read`. The 409 makes the conflict explicit and
    race-free at the backend instead of relying on every caller to dedup.
    """
    _require_keys()

    workflow_id = await _create_workflow(live_server, _MULTI_STEP_WORKFLOW)

    # Start the first consumer; let it run long enough that active_executions
    # is registered before the second consumer fires.
    first_task = asyncio.create_task(
        _consume_stream_until_first_event(live_server, workflow_id, "hello")
    )
    # Give the handler enough time to register itself. 0.5s is generous;
    # mark_execution_started runs before the StreamingResponse is returned.
    await asyncio.sleep(0.5)

    second_status, second_body = await _consume_stream_until_first_event(
        live_server, workflow_id, "hello-too"
    )

    assert second_status == 409, (
        f"expected 409, got {second_status} (body={second_body!r})"
    )

    # Let the first stream drain so the fixture's teardown isn't fighting it.
    first_status, _first_data = await first_task
    assert first_status == 200
```

- [ ] **Step 3: Run the test, confirm it fails with status 200 (not 409)**

Run: `pytest tests/test_concurrency.py::test_execute_stream_second_consumer_gets_409 -v`

Expected: FAIL with `assert second_status == 409` (actual `200`). If the test errors on missing keys, that's the existing `_require_keys()` skip — set `ANTHROPIC_API_KEY` and `LIGHTON_API_KEY` first.

If the test skips, fix env first; do not implement until you've seen it red.

- [ ] **Step 4: Commit**

```bash
git add tests/test_concurrency.py
git commit -m "test(concurrency): failing test for 409 on duplicate execute-stream consumer (issue #29 Part B)"
```

---

### Task 6: Part B — Implement 409 guard + `active_executions` lifecycle in `/execute-stream`

**Files:**
- Modify: `api/main.py:646-763` (the `execute_workflow_stream` endpoint).

- [ ] **Step 1: Edit the endpoint**

Replace the body of `execute_workflow_stream` (currently `api/main.py:649-763`). Two changes:

1. Insert the 409 check **and** call `mark_execution_started` synchronously **before** the generator is defined. This closes the race: by the time the second request runs the check, the first one has already updated the dict.
2. Wrap the generator body so `mark_execution_completed` runs in a `finally`.

Updated function:

```python
@api_router.post(
    "/workflows/{workflow_id}/execute-stream", tags=["Cell-Based Workflows"]
)
async def execute_workflow_stream(
    workflow_id: str, request: CellBasedExecuteRequest, raw_request: Request
):
    """Execute a cell-based workflow with real-time SSE streaming of results."""
    validate_anthropic_api_key()
    api_key = get_paradigm_api_key(raw_request)
    autosave_disabled = _autosave_disabled(raw_request)

    # Reject duplicate consumers atomically. The check + mark pair happens
    # synchronously inside this handler, before the StreamingResponse is
    # returned, so two concurrent requests cannot both pass the gate.
    existing = get_execution_status(workflow_id)
    if existing and existing.get("status") == "running":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Workflow {workflow_id} is already being executed by another "
                "consumer. Wait for the existing execution to finish before "
                "starting a new one."
            ),
        )
    mark_execution_started(workflow_id)

    async def event_generator():
        try:
            workflow = workflow_executor.get_workflow(workflow_id)
            if not workflow:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow not found: {}".format(workflow_id),
                        }
                    )
                )
                return

            plan = workflow_executor.get_workflow_plan(workflow_id)
            if not plan:
                yield "data: {}\n\n".format(
                    json.dumps(
                        {
                            "type": "error",
                            "error": "Workflow plan not found. This may be a monolithic workflow.",
                        }
                    )
                )
                return

            is_parallel = plan.is_parallel_workflow()

            logger.info(
                "Starting {} execution for workflow: {} ({} layers, {} cells)".format(
                    "PARALLEL" if is_parallel else "sequential",
                    workflow_id,
                    plan.get_max_layer(),
                    len(plan.cells),
                )
            )

            # Pass agent_id and discovered tools to executor
            agent_id = raw_request.query_params.get(
                "agent_id"
            ) or raw_request.headers.get("X-Paradigm-Agent-Id")
            cached_tools = get_cached_discovery(api_key)
            executor = CellExecutor(
                paradigm_api_key=api_key,
                agent_id=int(agent_id) if agent_id else None,
                available_tools=cached_tools,
            )

            if is_parallel:
                async for event in executor.execute_workflow_parallel(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))
            else:
                async for event in executor.execute_workflow_stepwise(
                    plan=plan,
                    user_input=request.user_input,
                    attached_file_ids=request.attached_file_ids,
                    workflow_description=workflow.description,
                ):
                    yield "data: {}\n\n".format(json.dumps(event))

            # Snapshot the post-execution plan (with per-cell timings, scores,
            # and output_variables now populated) as the optimizer baseline.
            try:
                plan.baseline_user_input = request.user_input
                plan.baseline_attached_file_ids = list(request.attached_file_ids or [])
                workflow_executor.store_workflow_plan_baseline(workflow_id, plan)
            except Exception as snapshot_err:
                logger.warning(
                    "Failed to snapshot baseline plan for %s: %s",
                    workflow_id,
                    snapshot_err,
                )

            if not autosave_disabled:
                _autosave_workflow(
                    workflow_id=workflow_id,
                    loaded_saved_workflow_id=request.loaded_saved_workflow_id,
                    attached_files=request.attached_file_ids,
                    fallback_attached_file_ids=request.attached_file_ids,
                    paradigm_tools_hash=compute_paradigm_tools_hash(cached_tools),
                )

        except Exception as e:
            logger.error("Streaming execution error: {}".format(str(e)))
            yield "data: {}\n\n".format(json.dumps({"type": "error", "error": str(e)}))
        finally:
            # Release the slot whether we exited cleanly, errored, or the
            # client disconnected mid-stream. Without this, a single failed
            # run would permanently block re-execution of the workflow id.
            mark_execution_completed(workflow_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "X-Accel-Buffering": "no",
        },
    )
```

Critical: do not move `attached_files` references — the line was already `attached_files=request.attached_files` in the original, not `request.attached_file_ids`. Re-read `api/main.py:738-748` after editing to be sure you didn't drift. If the original called `_autosave_workflow(... attached_files=request.attached_files ...)`, restore that exact spelling.

- [ ] **Step 2: Run the failing test, confirm it now passes**

Run: `pytest tests/test_concurrency.py::test_execute_stream_second_consumer_gets_409 -v`

Expected: PASS.

- [ ] **Step 3: Run the rest of `test_concurrency.py` to confirm no regression**

Run: `pytest tests/test_concurrency.py -v`

Expected: all tests pass or skip (some require live keys; that's the same behavior as before).

- [ ] **Step 4: Sanity-check that a failed first run releases the slot**

A quick targeted test of the cleanup contract — append to `tests/test_concurrency.py`:

```python
@pytest.mark.asyncio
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
```

Run: `pytest tests/test_concurrency.py::test_execute_stream_releases_slot_after_invalid_workflow -v`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add api/main.py tests/test_concurrency.py
git commit -m "fix(execute-stream): 409 on duplicate consumers, release slot on exit (issue #29 Part B)"
```

---

### Task 7: Part B — Runner-side: handle 409 cleanly in `tests/eval/runner.py`

**Files:**
- Modify: `tests/eval/runner.py:206-250` (the `execute_workflow` function).

- [ ] **Step 1: Edit `execute_workflow` to handle 409**

Replace the existing `execute_workflow` body in `tests/eval/runner.py` (currently lines 206-250) with:

```python
async def execute_workflow(
    client: httpx.AsyncClient,
    base_url: str,
    workflow_id: str,
    file_ids: List[int]
) -> None:
    """Execute a workflow via SSE stream, consuming all events.

    Raises RuntimeError on HTTP 409 (workflow already running, see issue #29
    Part B) so the caller surfaces a clear test error instead of an opaque
    `incomplete chunked read`.
    """
    payload = {
        "user_input": "Execute workflow",
        "attached_file_ids": file_ids,
        "stream": True
    }

    async with client.stream(
        "POST",
        "{}/workflows/{}/execute-stream".format(base_url, workflow_id),
        json=payload,
        timeout=600.0
    ) as response:
        if response.status_code == 409:
            body = await response.aread()
            raise RuntimeError(
                "workflow {} already running on backend (409). Body: {}".format(
                    workflow_id, body.decode("utf-8", errors="replace")[:200]
                )
            )
        response.raise_for_status()
        event_count = 0
        async for line in response.aiter_lines():
            if line.startswith("data: "):
                event_count += 1
                try:
                    event = json.loads(line[6:])
                    event_type = event.get("type", "")
                    if event_type == "cell_completed":
                        logger.info("    Cell completed: {} ({:.1f}s)".format(
                            event.get("cell_name", "?"),
                            event.get("execution_time", 0)))
                    elif event_type == "cell_failed":
                        logger.warning("    Cell failed: {} - {}".format(
                            event.get("cell_name", "?"),
                            event.get("error", "?")[:100]))
                    elif event_type == "workflow_completed":
                        logger.info("    Workflow completed")
                    elif event_type == "workflow_failed":
                        logger.warning("    Workflow failed: {}".format(
                            event.get("error", "?")[:100]))
                except json.JSONDecodeError:
                    pass

        logger.info("  Consumed {} SSE events".format(event_count))
```

The existing `run_single_test` already catches `Exception as e` (line 351) and stores `result["error"] = str(e)`, so the new `RuntimeError` flows through cleanly into the JSON report.

- [ ] **Step 2: Smoke-check the change manually**

Run a single eval test against a live backend with no concurrency to confirm the happy path is unchanged:

```bash
cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder/.claude/worktrees/3
python tests/eval/runner.py --filter single-doc --no-save 2>&1 | tail -20
```

Expected: the named test runs and either PASSes or FAILs on substance — *not* on a 409.

Then verify the negative path by starting two filtered runs against the same backend:

```bash
# Terminal 1
python tests/eval/runner.py --filter single-doc --no-save 2>&1 | tee /tmp/runner-a.log &
# Terminal 2, fired ~1s after Terminal 1
python tests/eval/runner.py --filter single-doc --no-save 2>&1 | tee /tmp/runner-b.log
```

One of the two logs must contain `workflow ... already running on backend (409)`. Neither log should contain `incomplete chunked read`.

If the same-workflow collision is hard to reproduce by hand (the runner uploads docs fresh each time and gets new workflow ids), this manual check is best-effort. The unit-level guarantee is the test in Task 5.

- [ ] **Step 3: Lint and commit**

```bash
ruff check tests/eval/runner.py
git add tests/eval/runner.py
git commit -m "fix(eval/runner): surface 409 as clear error instead of truncated SSE (issue #29 Part B)"
```

---

### Task 8: Final sanity sweep

- [ ] **Step 1: Run the full unit suite**

Run: `pytest -m unit -v`

Expected: green.

- [ ] **Step 2: Run lint over everything touched**

Run: `ruff check api/ tests/`

Expected: green.

- [ ] **Step 3: Confirm both branches of Part A from a fresh shell**

```bash
# Negative path — must exit 1 with clean stderr
env -i PATH="$PATH" python -c "from api import index" 2>&1 | head -5
echo "exit code: $?"

# Happy path — must import cleanly
ANTHROPIC_API_KEY=sk-test LIGHTON_API_KEY=lo-test python -c "from api import index; print('ok')" 2>&1 | tail -3
echo "exit code: $?"
```

Expected: first prints `FATAL: required env var ANTHROPIC_API_KEY not set.` and exit code 1; second prints `ok` and exit code 0.

- [ ] **Step 4: Update the issue tracker**

If the GitLab issue has a "ready for review" / "in review" label, transition it. Otherwise leave it open and reference the commit hashes in the MR description.

No commit required for this step.

---

## Self-review notes

- **Spec coverage:**
  - Spec §A acceptance criterion 1 (no traceback, single line on stderr, exit 1) → Task 1 + Task 3 step 2 manual check.
  - Spec §A acceptance criterion 2 (unit test asserts message + exit code) → Task 1.
  - Spec §A warn-only on `LIGHTON_API_KEY` → Task 4.
  - Spec §A silent happy path → Task 4.
  - Spec §B acceptance criterion 1 (409 on duplicate consumer, no truncated SSE) → Task 5 + Task 6.
  - Spec §B acceptance criterion 2 (runner surfaces clear error) → Task 7.
  - Spec §B "stale active_executions blocks new runs" risk → Task 6 step 4 (explicit cleanup test).

- **No placeholders:** every `Step N` carries either the literal code or a literal command. No "fill in" markers.

- **Type/name consistency:** `validate_startup_env(settings_obj: Settings) -> None` — used by name in Task 1, Task 2 (definition), Task 3, Task 4. `mark_execution_started` / `mark_execution_completed` / `get_execution_status` — existing helpers at `api/main.py:83`, `:99`, `:105`, used in Task 6 by their existing names.
