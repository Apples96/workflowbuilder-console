# Test-harness resilience — design

**Status:** draft (awaiting user approval)
**Issue:** [#27 — test(harness): make live_server crash-resilient + add pytest-timeout to requirements + fix stale browser label](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/27)
**Author:** milo.rignell
**Date:** 2026-05-15

## Problem

Three independent test-harness gaps surface as the same symptom: a loud-looking failure that hides the real one.

1. **`live_server` cascades crashes.** The session-scoped `live_server` fixture in `tests/conftest.py:212` boots one `uvicorn api.main:app` subprocess for the whole session. `_wait_for_health` only runs at startup; once the fixture yields, nothing rechecks liveness. When uvicorn dies mid-session — reproducibly under load during the 2026-05-14 sweep — every subsequent `live_server`-consuming test fails with the same opaque `httpx.ConnectError: All connection attempts failed`. The 80-test cascade hides the original death.

2. **uvicorn output is silently lost on a mid-session crash.** The fixture pipes `stdout=subprocess.PIPE, stderr=subprocess.STDOUT` into an in-memory buffer. That buffer is only drained on startup failure (`_drain_stdout_after_terminate`) or clean teardown. If uvicorn crashes after `yield`, the PIPE fills, the child process blocks on backpressure, and the traceback that would identify the death is never seen by anyone.

3. **`pytest-timeout` is invoked but not installed.** Multiple tests, the Stop-hook flow, and the 2026-05-14 sweep agents all pass `--timeout=N`, but `pytest-timeout` is missing from `requirements-test.txt`. Fresh checkouts get `pytest: error: unrecognized arguments: --timeout=300`.

4. **Stale UI literal in a browser test.** `tests/browser/test_workflow_execution.py:58` asserts `_RUN_ALL_LABEL = "▶ Run All"`. The UI was renamed to `"▶ Generate"` in commit `0479a7f` ("feat(ui): promote Replay to main action row beside Generate") but the literal never followed.

All four are test-only. No product code changes.

## Goals

- **One loud failure replaces 80 lookalikes.** When uvicorn dies mid-session, the next `live_server`-consuming test reports `live_server died — see /tmp/live_server_<port>.log` and the rest of the suite reports the same single named failure rather than 80 opaque `ConnectError`s.
- **Crashes are post-mortem-able.** The full uvicorn stdout/stderr lives on disk, named by port, available after the run regardless of pytest output capture.
- **Fresh checkouts work.** `pip install -r requirements-test.txt && pytest --timeout=300` succeeds without `pytest: error: unrecognized arguments`.
- **The browser smoke passes against current `main`.** `test_stop_execution_button_halts_streaming` reflects the actual UI label.
- **No product regressions.** The design touches `tests/`, `requirements-test.txt`, and nothing else.

## Non-goals

- Auto-restart of a dead uvicorn subprocess. Deferred — listed Optional in the issue and adds a meaningful surface area for new bugs.
- Downgrading `live_server` from `scope="session"` to `scope="module"`. Deferred — Optional in the issue; the per-test liveness check already collapses the cascade.
- Adding a project-wide default `--timeout` in `pytest.ini`. Out of scope — some integration tests legitimately exceed any reasonable default. Callers that want a timeout already pass `--timeout=N`.
- Changes to `tests/browser/conftest.py`'s `_start_backend` (browser suite). The crash there is far less likely (per-test rather than session-scoped uvicorns) and the same fix would be applied differently if we ever needed it.

## Design

### 1. Split `live_server` into a session backing fixture and a function-scoped checker

The session-scoped `live_server` becomes two fixtures:

- **`_live_server_session`** (session scope, internal — leading underscore). Owns the uvicorn `Popen`, the base URL, and the log file path. Performs the startup health check exactly once, exactly as today. Tears down (terminate → wait → kill) at session end. Returns a 3-tuple `(base_url, proc, log_path)`.

- **`live_server`** (function scope, public — same name and signature as before). Depends on `_live_server_session`. Before yielding, runs the two-step liveness check:
  1. `proc.poll() is None` — the child is still alive.
  2. `httpx.get(f"{base_url}/health", timeout=2.0).raise_for_status()` — it's still serving.

  Both failures call `pytest.fail(...)` with a message naming the pid, exit code, and log path. Returns the base URL string, matching the current contract — **zero consumer changes**.

#### Why this shape and not the issue's `live_server_alive` sketch

The issue sketches a separate `live_server_alive` fixture that consumers migrate to. Two reasons to keep the name `live_server`:

- No migration. Six modules consume `live_server` (`test_workflow_api.py`, `test_concurrency.py`, `test_execution_streaming.py`, `test_files_api.py`, `test_cell_operations.py`, `test_integration.py`); they keep working unchanged.
- The two existing module-load guards on the `live_server` name (the `_live_server_helper` autouse override and the `pytest_django.fixtures._live_server_helper` assertion) stay valid without renaming.

The two-fixture pattern is idiomatic pytest: session-scoped resource ownership + function-scoped per-test gate.

#### Failure message contract

The crash-detection branch must produce two failure messages, chosen so the cascading-failure pattern remains diagnosable from the first failure alone:

- Subprocess exited: `f"live_server uvicorn (pid={proc.pid}) exited with code {proc.returncode} — see {log_path}"`
- Subprocess alive but unreachable: `f"live_server uvicorn (pid={proc.pid}) unreachable at {base_url}: {err!r} — see {log_path}"`

Both go through `pytest.fail(...)`, not `raise RuntimeError(...)`. `pytest.fail` produces a clean test failure (not a fixture setup error) and shows up under `=== FAILURES ===` rather than `=== ERRORS ===`, which is what makes the "one named failure" UX work.

### 2. Capture uvicorn stdout/stderr to disk

Replace `stdout=subprocess.PIPE, stderr=subprocess.STDOUT` with an on-disk file:

```python
log_path = Path(f"/tmp/live_server_{port}.log")
log_fd = open(log_path, "wb", buffering=0)  # unbuffered
proc = subprocess.Popen(
    [..., "uvicorn", "api.main:app", ...],
    env=env,
    cwd=str(PROJECT_ROOT),
    stdout=log_fd,
    stderr=subprocess.STDOUT,
)
```

The session-fixture teardown closes `log_fd`, then decides whether to unlink the log by inspecting the subprocess state directly: if `proc.poll() is None` at the start of teardown (the child was still alive at session end), no mid-session crash happened, so the log is safe to delete. Otherwise (`returncode` is non-None *before* we send SIGTERM), the child died on its own during the session — keep the log on disk so the user can read it after pytest exits.

This avoids a fragile cross-fixture flag ("did any function-scoped wrapper call pytest.fail?") and works correctly even when pytest is interrupted with Ctrl-C between the failure and the teardown.

The startup-failure path (`_drain_stdout_after_terminate` callers) reads the file's contents back instead of calling `proc.communicate()` — same diagnostic surface, no PIPE deadlock risk.

**Why `/tmp/live_server_<port>.log`, not `tmp_path_factory`?** Two reasons: the issue specifies that exact path in its failure-message contract, and `/tmp` survives the pytest session teardown that would otherwise sweep `tmp_path_factory` directories before the user can read the log.

**Cleanup of stale log files.** Re-running on the same port is unlikely (port is `_free_port()`-chosen) but not impossible. Use `open(..., "wb")` (not `"ab"`) so a re-used port starts fresh.

### 3. Add `pytest-timeout>=2.4.0` to `requirements-test.txt`

One-line addition to `requirements-test.txt`. No `pytest.ini` `addopts` change.

```
# Used by --timeout=N invocations in the test sweep (P2.4 and friends) and
# the Stop-hook flow. Adding here, not requirements.txt, because it's a
# pytest plugin, not a runtime dep.
pytest-timeout>=2.4.0
```

Pin lower bound at 2.4.0 (current latest on PyPI as of 2026-05). Standard pytest plugin install pattern; nothing to wire up beyond the dep.

### 4. Fix the stale `"▶ Run All"` literal

`tests/browser/test_workflow_execution.py:58` — one-line change:

```python
# was: _RUN_ALL_LABEL = "▶ Run All"
_GENERATE_LABEL = "▶ Generate"
```

Rename the constant from `_RUN_ALL_LABEL` to `_GENERATE_LABEL` so the next rename has a more discoverable name. Update the one usage site in the same file.

## Data flow

```
test_X requests live_server
        │
        ▼
function-scoped live_server
        │   pre-yield check
        ▼
proc.poll() is None?  ───── no ─────►  pytest.fail("live_server uvicorn ... exited ... see /tmp/live_server_<port>.log")
        │ yes
        ▼
httpx.get("/health")?  ─── error ──►  pytest.fail("live_server uvicorn ... unreachable ... see /tmp/live_server_<port>.log")
        │ 200
        ▼
yield base_url
        │
        ▼
test_X runs
        │
        ▼
(no post-yield cleanup — session fixture owns lifecycle)
```

The session backing fixture's lifecycle:

```
session start
  │
  ▼
open(/tmp/live_server_<port>.log, "wb", buffering=0)
  │
  ▼
Popen([uvicorn ...], stdout=log_fd, stderr=STDOUT)
  │
  ▼
_wait_for_health(...) ── fail ──► read log_path back, raise RuntimeError including log contents
  │ ok
  ▼
yield (base_url, proc, log_path)
  │
  ▼
session end
  │
  ▼
proc.terminate(); wait(5); kill if needed
  │
  ▼
close(log_fd)
  │
  ▼
poll proc *before* terminate
  │
  ▼
proc.returncode is None?  ── yes (still alive — no mid-session crash) ──► log_path.unlink()
  │ no (died during the session)
  ▼
leave log_path on disk for the user
```

## Error handling

| Path | Today | After |
|---|---|---|
| uvicorn never starts | `RuntimeError` with drained stdout. Single error. | Same. The startup-failure path is unchanged; `_drain_stdout_after_terminate` now reads from the log file instead of `proc.communicate()`. |
| uvicorn dies after first test passes | Every subsequent test errors with opaque `httpx.ConnectError`. ~80 lookalike failures. | The first subsequent test fails with `pytest.fail("live_server uvicorn ... exited with code N — see /tmp/live_server_<port>.log")`. Every subsequent test fails with the same single message. One name to grep. |
| uvicorn alive but `/health` returns non-200 / times out | Same cascade as above. | `pytest.fail("live_server uvicorn ... unreachable at <url>: <err> — see <log>")`. |
| Test session is killed externally (SIGKILL on pytest) | Log file leaks under `/tmp`. | Log file leaks under `/tmp` — same. Acceptable; `/tmp` is the OS's job. |
| Port reuse across sessions | N/A — log lives only in memory. | `open(..., "wb")` truncates, so the new session writes fresh. |

## Testing

Two new unit tests added to `tests/test_unit_live_server.py` (the existing smoke file).

1. **`test_live_server_dies_mid_session_surfaces_named_failure`** — kill the uvicorn `Popen` between two test invocations, assert the second invocation fails with a message containing `"live_server uvicorn"`, the pid, an exit code, and the path `/tmp/live_server_<port>.log`. **Why it matters:** this is the core regression — anything that loses the named-failure shape silently re-introduces the 80-ConnectError cascade.

2. **`test_live_server_log_file_captures_uvicorn_stdout`** — assert the log path exists during the session, contains uvicorn's `Uvicorn running on http://127.0.0.1:<port>` startup line, and is unlinked after a clean teardown. **Why it matters:** the on-disk log is the post-mortem mechanism; if the file is empty or missing, the diagnostic improvement is a fiction.

The existing `test_live_server_health_endpoint_returns_200`, `test_live_server_yields_loopback_url_on_ephemeral_port`, and `test_wait_for_health_times_out_with_diagnostic_runtime_error` keep working because the public `live_server` contract is unchanged (still yields a base URL string).

**Isolation strategy for the new tests.** Both new tests boot their own ephemeral uvicorn via the same helpers (`_free_port` + the new `_start_uvicorn_with_log` extracted from the session fixture) and drive the new liveness check against that local subprocess. They do **not** touch the shared `_live_server_session` fixture — killing it would break every other `live_server`-consuming test in the same session.

To make the per-test liveness check directly testable, extract it from the `live_server` fixture body into a module-level helper `_check_live_server(proc, base_url, log_path) -> None` (returns on success, calls `pytest.fail(...)` on failure). The fixture just calls the helper. The unit tests pass a mock `Popen` (or a real-but-dead subprocess) and assert the failure message shape.

## Acceptance

(Restated from the issue, sharpened.)

- A heavy-load run of the integration suite where uvicorn dies mid-session reports **at most one** `live_server uvicorn ... died` failure for the first cascading test and the same single named failure for each subsequent test — not 80 `ConnectError`s.
- The log file at `/tmp/live_server_<port>.log` exists after such a run and contains uvicorn's last stdout/stderr lines.
- `pip install -r requirements-test.txt && pytest tests --timeout=300` runs without `pytest: error: unrecognized arguments`.
- `pytest tests/browser/test_workflow_execution.py::test_stop_execution_button_halts_streaming` passes against current `main` (with the renamed `_GENERATE_LABEL`).
- `git diff --stat main` shows changes only under `tests/`, `requirements-test.txt`, and `docs/superpowers/`. No `api/` or `index.html` changes.

## Out of scope (explicit deferrals)

- Auto-restart of dead uvicorn. Add a follow-up issue if the post-this-fix workflow still feels rough.
- Module-scoped `live_server`.
- Project-wide default `--timeout` in `pytest.ini`.
- Applying the same crash-detection pattern to `tests/browser/conftest.py`'s `_start_backend`. The browser fixtures are already per-test (`backend_without_auth`) or per-session-but-different-shape (`backend_with_auth`), and they already surface uvicorn stdout on startup failure. Revisit if a real crash surfaces from that path.
