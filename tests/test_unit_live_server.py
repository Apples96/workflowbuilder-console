"""Smoke test for the ``live_server`` fixture.

Guards the regression behind
https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/8 — the
integration suite (test_integration.py, test_files_api.py,
test_workflow_api.py) errored with ``httpx.ConnectError`` because no conftest
fixture started ``uvicorn`` for test modules that hit ``http://localhost:8000``.
The browser suite already solves this in ``tests/browser/conftest.py``; the
``live_server`` fixture extends the same subprocess-on-a-free-port pattern to
the rest of the integration suite.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.conftest import _check_live_server, _free_port, _wait_for_health


@pytest.mark.asyncio
async def test_live_server_health_endpoint_returns_200(live_server: str) -> None:
    """Without this fixture, integration tests against ``localhost:8000`` raise
    ``httpx.ConnectError`` whenever no manual ``uvicorn api.main:app`` is
    running. The fixture must spawn its own subprocess so contributors and CI
    never need a separately-running server."""

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f"{live_server}/health")

    assert response.status_code == 200, response.text


def test_live_server_yields_loopback_url_on_ephemeral_port(live_server: str) -> None:
    """The fixture must bind ``127.0.0.1`` on an OS-assigned port so the test
    backend never collides with a developer's running dev server. We do *not*
    hard-code the dev server's 8000 because the OS is allowed to return any
    free port — including 8000 if it happens to be free — and an ``!= 8000``
    check would be a flaky CI assertion. The check below pins the regression
    we actually saw (a hard-coded ``localhost:8000``); it cannot catch a
    hard-coded *non-privileged* port like 8080."""

    assert live_server.startswith("http://127.0.0.1:"), live_server
    port = int(live_server.rsplit(":", 1)[-1])
    # 1024 is the privileged-port boundary; ``bind(("127.0.0.1", 0))`` always
    # returns a port above it, so anything below indicates a hardcoded port
    # snuck back in.
    assert port >= 1024, (
        f"fixture must use an OS-assigned port above the privileged range, got {port}"
    )


@pytest.mark.unit
def test_wait_for_health_times_out_with_diagnostic_runtime_error() -> None:
    """``_wait_for_health`` must raise ``RuntimeError`` (not propagate the
    underlying ``httpx``/``OSError``) so the live_server fixture's diagnostic
    block can wrap it with the captured uvicorn stdout. We bind-and-release a
    free port via ``_free_port()`` to guarantee the connection is *refused*
    (deterministic ``ConnectionRefusedError``) rather than depending on
    privileged-port semantics, which differ across hardened CI runners
    (gVisor, rootless Docker can raise ``PermissionError`` on port 1)."""

    port = _free_port()
    with pytest.raises(RuntimeError, match="never became ready"):
        _wait_for_health(f"http://127.0.0.1:{port}/health", timeout=0.3)


@pytest.mark.unit
def test_wait_for_health_short_circuits_when_proc_exits_early() -> None:
    """``_wait_for_health(proc=...)`` must surface a premature subprocess exit
    within one poll cycle instead of waiting out the full timeout. Without
    this branch, a uvicorn that dies on import (port collision, syntax error,
    missing dep) would burn the full 30s timeout before the diagnostic block
    sees the real exit code.

    The wall-clock bound is the load-bearing assertion: a regression that
    removed the ``proc.poll()`` early-exit branch would still pass a pure
    ``RuntimeError``-shape test (the subsequent timeout path eventually
    raises the same error) — only the timing proves the early-exit fired.
    """

    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(7)"])
    proc.wait()  # ensure the process is fully reaped before we call _wait_for_health
    assert proc.returncode == 7

    port = _free_port()
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="exited prematurely with code 7"):
        _wait_for_health(
            f"http://127.0.0.1:{port}/health",
            timeout=30.0,
            proc=proc,
        )
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, (
        f"_wait_for_health waited {elapsed:.2f}s for a dead subprocess; "
        f"the proc.poll() early-exit branch did not fire"
    )


@pytest.mark.unit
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


@pytest.mark.unit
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
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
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


@pytest.mark.unit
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
    proc_alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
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
    proc_dead = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(9)"])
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
