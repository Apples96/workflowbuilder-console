"""
Pytest configuration for all tests.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Final, Iterator, Optional

import httpx
import pytest

# Ensure the project root is on sys.path so `api` is importable
PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# test_cell_based.py is an aiohttp script that drives a live server; it is not
# a pytest module and must not be collected automatically.
collect_ignore: list[str] = ["test_cell_based.py"]


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "unit: Fast unit tests (no network calls)")
    config.addinivalue_line("markers", "paradigm: Tests pour Paradigm API")
    config.addinivalue_line("markers", "workflow: Tests pour Workflow API")
    config.addinivalue_line("markers", "files: Tests pour Files API")
    config.addinivalue_line("markers", "integration: Tests d'intégration")
    config.addinivalue_line("markers", "security: Tests de sécurité")
    config.addinivalue_line("markers", "slow: Tests lents (> 10 secondes)")


@pytest.fixture(autouse=True)
def _clear_prompt_cache():
    """Clear PromptLoader cache between tests to avoid cross-test leakage."""
    try:
        from api.workflow.prompts.loader import PromptLoader
    except ImportError as exc:
        pytest.fail(
            f"_clear_prompt_cache (autouse): PromptLoader could not be imported — {exc}. "
            "Every test in the suite will fail until this import is fixed."
        )
    yield
    PromptLoader.clear_cache()


# ---------------------------------------------------------------------------
# live_server fixture
# ---------------------------------------------------------------------------
# https://gitlab.lighton.ai/paradigm/usescases/workflowbuilder/-/issues/8 —
# the integration suite (tests/test_integration.py, tests/test_files_api.py,
# tests/test_workflow_api.py) errored with httpx.ConnectError because every
# test hit http://localhost:8000 with no fixture starting uvicorn. The browser
# suite at tests/browser/conftest.py already solves this for Playwright tests;
# this session-scoped fixture extends the same pattern to the rest of the
# suite so contributors and CI never need a separately-running backend.
#
# This fixture overrides pytest-django's like-named ``live_server`` (pulled in
# by ``pytest-django`` for the exporter suite) — local fixtures take precedence
# over plugin fixtures, and we don't want the Django-settings requirement here.

# 30s upper bound: long enough to absorb cold-start variance on slow CI
# runners (uvicorn + FastAPI + Pydantic imports), short enough to fail fast
# on a real hang rather than blocking the entire pytest session.
_LIVE_SERVER_HEALTH_TIMEOUT_S: Final[float] = 30.0
# Must be << the 2.0s ``httpx.get(timeout=...)`` budget below so a single slow
# probe can't swallow multiple poll cycles; must be >> kernel scheduling
# jitter (~1ms) so we don't busy-loop while uvicorn is importing.
_LIVE_SERVER_POLL_INTERVAL_S: Final[float] = 0.2
# Bounded grace period for ``communicate`` to drain uvicorn's stdout after
# we send SIGTERM — we never want stdout draining itself to block the suite.
_LIVE_SERVER_STDOUT_DRAIN_S: Final[float] = 2.0
# Module-load guard: if pytest-django ever renames or removes the helper
# fixture we shadow below, the override silently becomes a useless autouse
# and the original Django-DB coupling re-enters through the back door. Fail
# loudly at import time instead so the bug is obvious in CI. Re-raise on any
# unrelated import failure (broken sub-dep, partial wheel, namespace shadow)
# so the silence the guard exists to prevent doesn't sneak in via the catch.
try:
    import pytest_django.fixtures as _pytest_django_fixtures
except ImportError as _exc:  # pragma: no cover — pytest-django is a dev dep
    if _exc.name and not _exc.name.startswith("pytest_django"):
        raise
    _pytest_django_fixtures = None
else:
    assert hasattr(_pytest_django_fixtures, "_live_server_helper"), (
        "pytest-django no longer exposes ``_live_server_helper``; the override "
        "in tests/conftest.py is now silently a no-op autouse. Update the "
        "override to track the new name (or drop it if pytest-django dropped "
        "the Django-DB coupling)."
    )


@pytest.fixture(autouse=True)
def _live_server_helper(request: pytest.FixtureRequest) -> Iterator[None]:
    """Shadow pytest-django's ``_live_server_helper`` autouse fixture by name.

    pytest-django ships an autouse fixture by the same name that, whenever a
    test requests ``live_server``, force-pulls ``transactional_db`` and tries
    to enable Django's modified-settings context. The override drops that
    coupling so our uvicorn-based ``live_server`` can be used by tests that
    have no Django settings module.

    Both branches below are no-ops today — local fixtures take precedence over
    plugin fixtures regardless of the gate, so pytest-django's helper never
    runs for any test in this suite. The early-return is a forward-compat
    hedge: if pytest-django ever adds non-DB-related work to its helper that
    non-``live_server`` tests genuinely need, the gate keeps them isolated to
    the ``live_server`` users instead of stripping it from the whole suite.
    """
    if "live_server" not in request.fixturenames:
        yield
        return
    yield


def _free_port() -> int:
    """Bind to port 0 and let the OS pick an unused port for us.

    TOCTOU: the OS may reassign the port between this socket closing and
    ``Popen`` opening it. Acceptable today (single-worker pytest); under
    pytest-xdist the early ``proc.poll()`` check in ``_wait_for_health``
    surfaces the resulting bind failure within one poll cycle instead of
    hiding it behind the full timeout.
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(
    url: str,
    timeout: float,
    proc: Optional["subprocess.Popen[bytes]"] = None,
) -> None:
    """Poll the health endpoint until it returns 200 or the timeout elapses.

    If ``proc`` is supplied and the subprocess exits before the deadline,
    raise immediately with the real exit code rather than waiting out the
    full timeout. Catches ``OSError`` alongside ``httpx.RequestError`` so
    file-descriptor exhaustion or SSL hiccups do not escape the loop and
    kill the test session before the diagnostic ``RuntimeError`` is raised.

    The ``proc.poll()`` check is repeated inside the ``except`` arm: a
    ``ConnectionRefusedError`` is itself an ``OSError``, so without the
    re-check we'd swallow the death signal for one full poll cycle (200ms)
    before the next iteration's pre-check noticed — defeating the early-exit
    fix that the outer check was added to provide.
    """
    deadline = time.time() + timeout
    last_err: Optional[BaseException] = None
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                f"uvicorn at {url} exited prematurely with code {proc.returncode} "
                f"before becoming healthy"
            )
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code == 200:
                return
        except (httpx.RequestError, OSError) as e:
            last_err = e
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(
                    f"uvicorn at {url} exited prematurely with code {proc.returncode} "
                    f"(last connection error: {e!r})"
                ) from e
        time.sleep(_LIVE_SERVER_POLL_INTERVAL_S)
    raise RuntimeError(
        f"Backend at {url} never became ready (last error: {last_err!r})"
    )


def _drain_stdout_after_terminate(proc: "subprocess.Popen[bytes]") -> str:
    """Terminate ``proc`` then drain its stdout via ``communicate`` with a hard
    cap. Reading from a still-running blocking PIPE can deadlock if uvicorn
    hangs without writing EOF, so we always send SIGTERM (then SIGKILL) before
    reading. Returns the captured output as a UTF-8 string.

    Failures in the drain itself are surfaced to stderr — fail loudly: the
    diagnostic block exists precisely to make startup hangs debuggable, so
    swallowing its own failure would defeat the whole point.
    """
    proc.terminate()
    try:
        out_bytes = proc.communicate(timeout=_LIVE_SERVER_STDOUT_DRAIN_S)[0] or b""
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            out_bytes = proc.communicate(timeout=_LIVE_SERVER_STDOUT_DRAIN_S)[0] or b""
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            print(
                f"[live_server] could not drain uvicorn stdout after kill: {e!r}",
                file=sys.stderr,
            )
            return ""
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(
            f"[live_server] could not drain uvicorn stdout: {e!r}",
            file=sys.stderr,
        )
        return ""
    return out_bytes.decode("utf-8", errors="replace")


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

    # Open with O_NOFOLLOW so a pre-existing symlink at this predictable path
    # (multi-user dev machines) can't redirect uvicorn's stdout into another
    # user's file. O_TRUNC preserves the "port reuse starts fresh" semantics
    # of the prior open("wb", ...); 0o600 keeps the log readable only by the
    # session owner.
    log_fd_raw = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        0o600,
    )
    log_fd = os.fdopen(log_fd_raw, "wb", buffering=0)
    alive_at_teardown = False
    try:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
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
        if alive_at_teardown:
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
