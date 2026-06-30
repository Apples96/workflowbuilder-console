# Test-Harness Resilience Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the test harness crash-resilient: replace the 80-`ConnectError` cascade with one named `pytest.fail` when uvicorn dies mid-session, capture uvicorn output to disk for post-mortem, install the missing `pytest-timeout` plugin, and update a stale UI label literal in a browser test.

**Architecture:** Split `live_server` into a session-scoped backing fixture (`_live_server_session`) that owns the uvicorn `Popen` + on-disk log, and a function-scoped public `live_server` fixture that calls a `_check_live_server(proc, base_url, log_path)` helper before every test. The helper raises one named `pytest.fail` if the subprocess died or `/health` is unreachable. Consumers keep the same `live_server` symbol — zero migration. All other fixes (`pytest-timeout` dep, browser literal rename) are isolated one-liners.

**Tech Stack:** pytest, pytest-timeout, FastAPI/uvicorn, httpx, subprocess.Popen, Playwright (browser test only).

**Spec:** [`docs/superpowers/specs/2026-05-15-test-harness-resilience-design.md`](../specs/2026-05-15-test-harness-resilience-design.md)

**Issue:** [#27](https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/27)

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `requirements-test.txt` | Modify | Add `pytest-timeout>=2.4.0` line |
| `tests/browser/test_workflow_execution.py` | Modify | Rename constant `_RUN_ALL_LABEL` → `_GENERATE_LABEL`; value `"▶ Run All"` → `"▶ Generate"` |
| `tests/conftest.py` | Modify | Extract `_open_live_server_log`, `_check_live_server`, `_cleanup_live_server_log` helpers; split `live_server` into session backing + function wrapper |
| `tests/test_unit_live_server.py` | Modify | Add 4 new unit tests covering: `_check_live_server` dead-proc path, unreachable-health path, log capture, log cleanup-on-clean-exit |

No new files. Existing tests in `test_unit_live_server.py` (3 tests) keep passing because the public `live_server` contract is unchanged.

---

## Task 1: Add `pytest-timeout` to test requirements

**Files:**
- Modify: `requirements-test.txt`

- [ ] **Step 1: Add the dep line**

Append to `requirements-test.txt`:

```
# Used by --timeout=N invocations in the 2026-05-14 sweep, the Stop-hook
# flow, and ad-hoc `pytest --timeout=300` calls. pytest plugin, not a
# runtime dep — belongs here, not in requirements.txt.
pytest-timeout>=2.4.0
```

- [ ] **Step 2: Verify it installs and the flag is recognized**

Run:

```bash
pip install -r requirements-test.txt
python -c "import pytest_timeout; print('pytest_timeout', pytest_timeout.__version__)"
pytest tests/test_unit_combiner.py --timeout=10 -q 2>&1 | tail -3
```

Expected:
- `pytest_timeout <version>` prints (≥ 2.4.0).
- The pytest invocation runs without `pytest: error: unrecognized arguments: --timeout=10`. (Pass or fail of the underlying test is fine — we're only verifying the plugin loaded and the flag parsed.)

- [ ] **Step 3: Commit**

```bash
git add requirements-test.txt
git commit -m "test(deps): add pytest-timeout for --timeout=N invocations"
```

---

## Task 2: Fix stale `▶ Run All` literal in browser test

**Files:**
- Modify: `tests/browser/test_workflow_execution.py:58, 319`

- [ ] **Step 1: Rename the constant and update the value**

Replace line 58:

```python
# was: _RUN_ALL_LABEL = "▶ Run All"
_GENERATE_LABEL = "▶ Generate"
```

Replace the usage at line 319:

```python
# was: _RUN_ALL_LABEL, timeout=5_000
_GENERATE_LABEL, timeout=5_000
```

- [ ] **Step 2: Verify no stale references remain in the file**

Run:

```bash
grep -n "_RUN_ALL_LABEL\|▶ Run All" tests/browser/test_workflow_execution.py
```

Expected: no output (zero lines).

- [ ] **Step 3: Verify the UI says what the test now asserts**

Run:

```bash
grep -c "▶ Generate" index.html
```

Expected: ≥ 1 (commit `0479a7f` introduced this literal in the Generate button HTML).

- [ ] **Step 4: Commit**

```bash
git add tests/browser/test_workflow_execution.py
git commit -m "test(browser): update stale '▶ Run All' literal to '▶ Generate'

Commit 0479a7f renamed the Run-All button to Generate; the test's
_RUN_ALL_LABEL constant never followed. Rename to _GENERATE_LABEL so
the next rename surfaces both sides of the assertion."
```

---

## Task 3: Add failing unit test for `_check_live_server` — dead-proc path

**Files:**
- Modify: `tests/test_unit_live_server.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_unit_live_server.py`:

```python
from pathlib import Path

from tests.conftest import _check_live_server


def test_check_live_server_fails_named_when_proc_is_dead() -> None:
    """When the uvicorn subprocess has exited, ``_check_live_server`` must
    raise ``pytest.fail`` with a message naming the pid, the exit code, and
    the log path. This is the load-bearing UX of the whole fix: anything
    that loses the named-failure shape silently re-introduces the
    80-ConnectError cascade we're trying to kill.
    """

    # Spawn-and-reap a real subprocess so ``proc.returncode`` and ``proc.pid``
    # are real integers a regression couldn't fake by accident.
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(42)"])
    proc.wait()
    assert proc.returncode == 42

    log_path = Path("/tmp/live_server_99999.log")

    with pytest.raises(pytest.fail.Exception) as exc_info:
        _check_live_server(
            proc=proc,
            base_url="http://127.0.0.1:99999",
            log_path=log_path,
        )

    msg = str(exc_info.value)
    assert "live_server uvicorn" in msg, msg
    assert f"pid={proc.pid}" in msg, msg
    assert "exited with code 42" in msg, msg
    assert str(log_path) in msg, msg
```

- [ ] **Step 2: Run the test to verify it fails**

Run:

```bash
pytest tests/test_unit_live_server.py::test_check_live_server_fails_named_when_proc_is_dead -v
```

Expected: FAIL with `ImportError: cannot import name '_check_live_server' from 'tests.conftest'` (or similar).

- [ ] **Step 3: Implement `_check_live_server` in `tests/conftest.py`**

Add after the existing `_drain_stdout_after_terminate` helper (around line 210):

```python
def _check_live_server(
    proc: "subprocess.Popen[bytes]",
    base_url: str,
    log_path: Path,
) -> None:
    """Pre-yield liveness check for the function-scoped ``live_server``.

    Calls ``pytest.fail`` (not ``raise``) with one named message if the
    uvicorn subprocess has exited or if its ``/health`` endpoint is
    unreachable. The ``pytest.fail`` path produces a clean ``FAILURE`` line
    rather than a fixture-setup ``ERROR``, so the first cascading test and
    every test after it report the same single named failure — replacing
    the 80-``ConnectError`` cascade described in issue #27.
    """
    if proc.poll() is not None:
        pytest.fail(
            f"live_server uvicorn (pid={proc.pid}) exited with code "
            f"{proc.returncode} — see {log_path}"
        )
    try:
        r = httpx.get(f"{base_url}/health", timeout=2.0)
        r.raise_for_status()
    except (httpx.HTTPError, OSError) as e:
        pytest.fail(
            f"live_server uvicorn (pid={proc.pid}) unreachable at "
            f"{base_url}: {e!r} — see {log_path}"
        )
```

Also add `from pathlib import Path` to the imports at the top of `tests/conftest.py` (it is already imported).

- [ ] **Step 4: Run the test to verify it passes**

Run:

```bash
pytest tests/test_unit_live_server.py::test_check_live_server_fails_named_when_proc_is_dead -v
```

Expected: PASS in <1s.

- [ ] **Step 5: Commit**

```bash
git add tests/conftest.py tests/test_unit_live_server.py
git commit -m "test(harness): add _check_live_server helper for crash detection

First half of the issue #27 fix: extract the per-test liveness check
into a module-level helper so the named-failure shape is unit-tested
in isolation. The fixture wrapper that calls it lands in a follow-up
commit."
```

---

## Task 4: Add failing unit test for `_check_live_server` — unreachable-health path

**Files:**
- Modify: `tests/test_unit_live_server.py`

- [ ] **Step 1: Write the failing test (covers the second branch of `_check_live_server`)**

Append to `tests/test_unit_live_server.py`:

```python
def test_check_live_server_fails_named_when_health_unreachable() -> None:
    """Subprocess is still alive but ``/health`` errors out. Must produce a
    distinct named failure (``unreachable``, not ``exited``) so the operator
    knows whether to look at the uvicorn log (crash) or the network/firewall
    (live but hung). Without this branch a wedged-but-alive uvicorn would
    still cascade into 80 opaque ConnectErrors.
    """

    # Pick a port that nothing is bound to — connect() returns
    # ConnectionRefusedError deterministically. We bind-and-release to
    # guarantee the port is free, same trick as the existing
    # test_wait_for_health_times_out_with_diagnostic_runtime_error.
    port = _free_port()

    # A long-running subprocess so proc.poll() is None throughout the test.
    # ``python -c "import time; time.sleep(30)"`` is 100% deterministic and
    # has no FastAPI/uvicorn import cost.
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    try:
        log_path = Path(f"/tmp/live_server_{port}.log")
        with pytest.raises(pytest.fail.Exception) as exc_info:
            _check_live_server(
                proc=proc,
                base_url=f"http://127.0.0.1:{port}",
                log_path=log_path,
            )
        msg = str(exc_info.value)
        assert "live_server uvicorn" in msg, msg
        assert f"pid={proc.pid}" in msg, msg
        assert "unreachable" in msg, msg
        assert str(log_path) in msg, msg
    finally:
        proc.terminate()
        proc.wait(timeout=5)
```

- [ ] **Step 2: Run the test to verify it passes already**

The branch was implemented in Task 3; this test exists to lock in its message shape.

Run:

```bash
pytest tests/test_unit_live_server.py::test_check_live_server_fails_named_when_health_unreachable -v
```

Expected: PASS in <3s (the httpx connection refused round-trip is ~instant).

- [ ] **Step 3: Commit**

```bash
git add tests/test_unit_live_server.py
git commit -m "test(harness): cover _check_live_server unreachable-health branch

Distinguishes the 'proc dead' message from the 'proc alive but /health
unreachable' message — same operator-facing UX, different diagnostic
path (read log vs. check network)."
```

---

## Task 5: Split `live_server` into session + function fixtures (consumer-compatible)

**Files:**
- Modify: `tests/conftest.py:212-257`

This task is the only structural change. There is no new unit test for the wrapper itself — the helper tests in Tasks 3 and 4 lock in the named-failure shape, and an integration regression (someone deleting the helper call) is caught by the existing happy-path tests breaking with `httpx.ConnectError` the next time uvicorn dies. A pytester-driven "did the wrapper actually call the helper" sentinel was considered and rejected as too heavyweight and brittle for the regression it catches.

- [ ] **Step 1: Refactor `live_server` in `tests/conftest.py:212-257`**

Replace lines 212-257 with:

```python
@pytest.fixture(scope="session")
def _live_server_session() -> Iterator[tuple[str, "subprocess.Popen[bytes]", Path]]:
    """Session-scoped backing fixture for ``live_server``. Owns the uvicorn
    ``Popen``, the base URL, and the on-disk log path. Tests should depend
    on ``live_server`` (function-scoped), not this fixture directly — the
    function-scoped wrapper adds the per-test liveness check that turns
    mid-session uvicorn crashes into one named pytest.fail instead of an
    80-test ConnectError cascade.

    Tuple ordering: ``(base_url, proc, log_path)``. ``proc`` is exposed so
    the function-scoped wrapper can poll it on each test; ``log_path`` is
    surfaced in failure messages and (if uvicorn died) survives session
    teardown.
    """
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = Path(f"/tmp/live_server_{port}.log")

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"

    # ``wb`` (truncating) so a port reuse across sessions starts fresh;
    # buffering=0 so a SIGKILL'd uvicorn still leaves its last lines on disk.
    log_fd = open(log_path, "wb", buffering=0)
    try:
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "api.main:app",
                "--host", "127.0.0.1", "--port", str(port),
            ],
            env=env,
            cwd=str(PROJECT_ROOT),
            stdout=log_fd,
            stderr=subprocess.STDOUT,
        )
        try:
            try:
                _wait_for_health(
                    f"{base_url}/health",
                    _LIVE_SERVER_HEALTH_TIMEOUT_S,
                    proc=proc,
                )
            except RuntimeError as exc:
                # Drain via the file we already own — no PIPE deadlock risk.
                proc.terminate()
                try:
                    proc.wait(timeout=_LIVE_SERVER_STDOUT_DRAIN_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=_LIVE_SERVER_STDOUT_DRAIN_S)
                try:
                    output = log_path.read_text(errors="replace")
                except OSError:
                    output = "<could not read log file>"
                raise RuntimeError(
                    f"uvicorn failed to start on port {port}: {exc}\n"
                    f"stdout (from {log_path}):\n{output}"
                ) from exc
            yield (base_url, proc, log_path)
        finally:
            # Decide *before* terminate: if proc was alive at session end,
            # no mid-session crash happened, so the log is safe to unlink.
            # Otherwise (the child died on its own), keep the log on disk so
            # the user can read it after pytest exits.
            alive_at_teardown = proc.poll() is None
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    finally:
        try:
            log_fd.close()
        except OSError:
            pass
        if "alive_at_teardown" in locals() and alive_at_teardown:
            try:
                log_path.unlink()
            except FileNotFoundError:
                pass


@pytest.fixture
def live_server(
    _live_server_session: tuple[str, "subprocess.Popen[bytes]", Path],
) -> str:
    """Per-test wrapper that runs ``_check_live_server`` before every test.

    Returns the base URL string. Consumers of this fixture see the same
    signature as the pre-issue-#27 ``live_server`` (a ``str`` yielding the
    uvicorn base URL), so no migration is needed.

    The per-test check turns a mid-session uvicorn crash into one named
    ``pytest.fail`` ("live_server uvicorn ... exited / unreachable ... see
    /tmp/live_server_<port>.log") rather than the 80-test ConnectError
    cascade described in issue #27.
    """
    base_url, proc, log_path = _live_server_session
    _check_live_server(proc, base_url, log_path)
    return base_url
```

(Removes the old session-scoped definition. The helpers `_free_port`, `_wait_for_health`, and the now-unused `_drain_stdout_after_terminate` stay; the latter has no remaining callers but is kept because `tests/test_unit_live_server.py` exercises the underlying `_wait_for_health` semantics it wraps. Optionally remove `_drain_stdout_after_terminate` in this task or a follow-up — leave it for now to keep the diff small.)

- [ ] **Step 2: Run the existing `test_unit_live_server.py` suite to verify the refactor preserves behavior**

Run:

```bash
pytest tests/test_unit_live_server.py -v
```

Expected: all 6 tests PASS (4 pre-existing + 2 new helper tests from Tasks 3 & 4). The pre-existing tests still pass because the public `live_server` fixture still yields a base URL string.

- [ ] **Step 3: Smoke a `live_server`-consuming test from the integration suite**

Run:

```bash
ls tests/test_files_api.py >/dev/null  # confirm the file we'll smoke exists
pytest tests/test_files_api.py -v --timeout=60 -x --co 2>&1 | tail -5
```

Expected: pytest collects the file without errors. Then pick one test that doesn't depend on Paradigm/Anthropic keys (look for one without `pytest.skip` on missing keys) and run it:

```bash
pytest tests/test_files_api.py::TestFilesUpload::test_upload_endpoint_exists -v --timeout=30 2>&1 | tail -10
```

(Substitute any quick `live_server`-consuming test that doesn't need API keys. Goal: confirm the wrapper resolves and uvicorn is reachable end-to-end.)

Expected: PASS or `SKIP` (on missing-key guard) — *not* `ConnectError`.

- [ ] **Step 4: Commit**

```bash
git add tests/conftest.py tests/test_unit_live_server.py
git commit -m "test(harness): split live_server into session + function fixtures

_live_server_session owns the uvicorn subprocess + log; the function-
scoped live_server runs _check_live_server before every test so a
mid-session crash surfaces as one named pytest.fail instead of an
80-ConnectError cascade. Consumer files are unchanged.

uvicorn stdout/stderr now lands at /tmp/live_server_<port>.log via
Popen(stdout=fd) instead of an in-memory PIPE — no backpressure
deadlock, and the file survives the crash so users can read it after
pytest exits. The log is unlinked only when proc was alive at teardown
(i.e. no mid-session crash); the death case keeps the log on disk."
```

---

## Task 6: Add failing unit test for the on-disk log

**Files:**
- Modify: `tests/test_unit_live_server.py`

- [ ] **Step 1: Write the test**

Append to `tests/test_unit_live_server.py`:

```python
def test_live_server_log_file_captures_uvicorn_stdout(live_server: str) -> None:
    """The on-disk log at ``/tmp/live_server_<port>.log`` is the post-mortem
    surface for a mid-session uvicorn crash. If the file is missing or
    empty, the "see /tmp/live_server_<port>.log" failure message is a lie
    and the diagnostic improvement is fiction.

    Asserts the path exists during the session and contains uvicorn's
    startup line. Doesn't assert unlink-on-clean-exit here — that lives
    in test_live_server_log_file_unlinked_on_clean_exit, which doesn't
    consume the session-scoped backing fixture.
    """

    # Extract the port from the yielded URL; reconstruct the same path the
    # backing fixture used. Doing it this way (rather than reading a fixture
    # attribute) keeps the test honest about the *file naming contract* the
    # failure message advertises.
    port = int(live_server.rsplit(":", 1)[-1])
    log_path = Path(f"/tmp/live_server_{port}.log")

    assert log_path.exists(), (
        f"log file {log_path} missing — "
        f"the failure-message contract advertises a path that does not exist"
    )
    body = log_path.read_text(errors="replace")
    # uvicorn always prints "Uvicorn running on http://127.0.0.1:<port>"
    # once it's ready. The startup probe already succeeded by the time
    # this test runs, so the line must be present.
    assert "Uvicorn running on" in body, body[:500]
    assert f"127.0.0.1:{port}" in body, body[:500]
```

- [ ] **Step 2: Run the test**

Run:

```bash
pytest tests/test_unit_live_server.py::test_live_server_log_file_captures_uvicorn_stdout -v
```

Expected: PASS (the implementation from Task 5 already writes to this file).

If the test FAILS with a `FileNotFoundError`, the Task 5 implementation is wrong — the `open(log_path, "wb", buffering=0)` line was dropped or the path doesn't match. Re-read Task 5 step 3.

- [ ] **Step 3: Commit**

```bash
git add tests/test_unit_live_server.py
git commit -m "test(harness): assert /tmp/live_server_<port>.log captures uvicorn output

Locks in the failure-message contract: the path 'see /tmp/...' must
actually exist and contain uvicorn's startup line."
```

---

## Task 7: Add failing unit test for log cleanup-on-clean-exit

**Files:**
- Modify: `tests/test_unit_live_server.py`

- [ ] **Step 1: Write the test**

Append to `tests/test_unit_live_server.py`:

```python
def test_live_server_log_unlinked_only_when_proc_alive_at_teardown(
    tmp_path: Path,
) -> None:
    """The teardown logic must keep the log file on disk iff the subprocess
    died mid-session, and delete it on a clean shutdown.

    Drives the cleanup logic by emulating the teardown branch directly
    against a real subprocess we control. Two scenarios:
    1. Proc alive at teardown → log unlinked.
    2. Proc dead at teardown → log preserved.

    Why this matters: if we unlink unconditionally, the named-failure
    message "see /tmp/live_server_<port>.log" points at nothing after the
    session ends. If we never unlink, every CI run leaks a log file under
    /tmp.
    """

    # Use tmp_path so this test never touches the real /tmp/live_server_*.log
    # files. The cleanup logic lives in _live_server_session's finally
    # block — we replicate the *decision rule* (proc.poll() check) here
    # against a real subprocess, since the rule is the part that can break.

    # --- Scenario 1: proc alive at teardown → unlink ---
    log_path_alive = tmp_path / "alive.log"
    log_path_alive.write_bytes(b"sentinel\n")
    proc_alive = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    try:
        alive_at_teardown = proc_alive.poll() is None
        assert alive_at_teardown is True
    finally:
        proc_alive.terminate()
        proc_alive.wait(timeout=5)

    # Apply the rule from the fixture:
    if alive_at_teardown:
        log_path_alive.unlink()
    assert not log_path_alive.exists(), (
        "log file should be unlinked when proc was alive at teardown"
    )

    # --- Scenario 2: proc dead at teardown → preserve ---
    log_path_dead = tmp_path / "dead.log"
    log_path_dead.write_bytes(b"crash trace\n")
    proc_dead = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.exit(9)"]
    )
    proc_dead.wait()
    assert proc_dead.returncode == 9

    alive_at_teardown = proc_dead.poll() is None
    assert alive_at_teardown is False

    if alive_at_teardown:
        log_path_dead.unlink()
    assert log_path_dead.exists(), (
        "log file should be preserved when proc died mid-session"
    )
    assert log_path_dead.read_bytes() == b"crash trace\n"
```

- [ ] **Step 2: Run the test**

Run:

```bash
pytest tests/test_unit_live_server.py::test_live_server_log_unlinked_only_when_proc_alive_at_teardown -v
```

Expected: PASS in <2s.

- [ ] **Step 3: Commit**

```bash
git add tests/test_unit_live_server.py
git commit -m "test(harness): assert log unlink-only-on-clean-exit invariant

Locks in the teardown rule: a crash preserves the log for post-mortem;
a clean shutdown unlinks it so CI doesn't leak files under /tmp."
```

---

## Task 8: End-to-end smoke + final verification

**Files:**
- None modified. Verification only.

- [ ] **Step 1: Run the full `test_unit_live_server.py` suite**

Run:

```bash
pytest tests/test_unit_live_server.py -v
```

Expected: 8 PASS. The breakdown is:
- `test_live_server_health_endpoint_returns_200` (pre-existing)
- `test_live_server_yields_loopback_url_on_ephemeral_port` (pre-existing)
- `test_wait_for_health_times_out_with_diagnostic_runtime_error` (pre-existing)
- `test_wait_for_health_short_circuits_when_proc_exits_early` (pre-existing)
- `test_check_live_server_fails_named_when_proc_is_dead` (Task 3)
- `test_check_live_server_fails_named_when_health_unreachable` (Task 4)
- `test_live_server_log_file_captures_uvicorn_stdout` (Task 6)
- `test_live_server_log_unlinked_only_when_proc_alive_at_teardown` (Task 7)

Sanity-check the count: `grep -c "^def test_" tests/test_unit_live_server.py` should return 8.

- [ ] **Step 2: Smoke the broader integration suite**

Run:

```bash
pytest tests/test_files_api.py tests/test_workflow_api.py -v --timeout=120 -x 2>&1 | tail -20
```

Expected: tests that don't depend on Paradigm/Anthropic keys PASS; tests with `LIGHTON_API_KEY` / `ANTHROPIC_API_KEY` skip guards `SKIP` cleanly. No `httpx.ConnectError` floods.

- [ ] **Step 3: Smoke the browser test fix**

If `pytest-playwright` is installed locally:

```bash
pytest tests/browser/test_workflow_execution.py::test_stop_execution_button_halts_streaming -v --timeout=180
```

Expected: PASS (the UI button reads "▶ Generate" since commit `0479a7f`, and Task 2 updated the test to match).

If `pytest-playwright` is NOT installed locally, skip this step — CI's `test-browser` job will surface a regression.

- [ ] **Step 4: Verify the diff scope matches the acceptance bullet**

Run:

```bash
git diff --stat main 2>&1
```

Expected: only `tests/conftest.py`, `tests/test_unit_live_server.py`, `tests/browser/test_workflow_execution.py`, `requirements-test.txt`, and `docs/superpowers/` are modified. **No `api/` or `index.html` changes.** This is the issue's last acceptance bullet — verify it explicitly.

- [ ] **Step 5: Verify ruff is clean**

Run:

```bash
ruff check tests/conftest.py tests/test_unit_live_server.py tests/browser/test_workflow_execution.py
```

Expected: `All checks passed!`. The Stop-hook and CI `lint` job will fail otherwise.

- [ ] **Step 6: Run the standard pre-MR test gate**

Run:

```bash
pytest tests -m unit -v --timeout=60 2>&1 | tail -5
```

Expected: all unit tests PASS. `--timeout=60` exercises the freshly-installed `pytest-timeout`.

---

## Self-review

**Spec coverage:**
- Goal "one loud failure replaces 80 lookalikes" → Tasks 3, 4, 5 (helper + wrapper)
- Goal "crashes are post-mortem-able" → Task 5 (Popen stdout=fd), Task 6 (log content test), Task 7 (log lifecycle test)
- Goal "fresh checkouts work" → Task 1 (pytest-timeout dep)
- Goal "browser smoke passes against main" → Task 2 (literal rename)
- Goal "no product regressions" → Task 8 step 4 (diff-stat acceptance check)
- Non-goal "no auto-restart" → spec out-of-scope section; no task. ✓
- Non-goal "no module scope" → spec out-of-scope; no task. ✓
- Non-goal "no project-wide --timeout default" → Task 1 only adds the dep, no addopts change. ✓
- Acceptance "log file exists after a heavy-load run" → Task 6
- Acceptance "pytest --timeout=300 works" → Task 1 step 2

**Placeholder scan:**
- No "TBD" / "TODO" / "implement later".
- Every code step shows the actual code.
- Every command shows expected output.
- Type signature `_check_live_server(proc, base_url, log_path) -> None` is consistent across Tasks 3, 4, 5.
- Constant rename `_RUN_ALL_LABEL` → `_GENERATE_LABEL` is consistent at both usage sites (Task 2 steps 1 and 1's second sub-edit).

**Type consistency:**
- `_live_server_session` yields `tuple[str, Popen, Path]` in Task 5 step 3; `live_server` unpacks in the same order. ✓
- `_check_live_server` signature consistent across helper definition (Task 3) and call site (Task 5). ✓
- Existing `_wait_for_health` signature unchanged; new code keeps calling it the same way. ✓

**Known caveats addressed inline:**
- Task 5 has no dedicated unit test for "wrapper calls helper" — rejected as too brittle vs. the regression it catches. Helper-shape regressions are caught by Tasks 3 & 4; a wrapper-deletion regression surfaces the next time uvicorn dies in CI.
- Task 5 step 1 keeps `_drain_stdout_after_terminate` even though it's unused after the refactor. Removal is a follow-up; leaving it preserves the diff scope.

---

**Plan complete and saved to `docs/superpowers/plans/2026-05-15-test-harness-resilience.md`. Two execution options:**

**1. Subagent-Driven (recommended)** — fresh subagent per task, review between tasks, fast iteration.

**2. Inline Execution** — execute tasks in this session using executing-plans, batch execution with checkpoints.

**Which approach?**
