"""End-to-end Playwright test for the deployed-app first-boot login.

Closes the loop on the simpler-onboarding spec: a fresh exporter render
+ a single strong password in the env file lands on a working login
screen, and credentials work on the first try. The unit-level exporter
tests verify the bootstrap behaviour (start_helper.py) and the compose
shape; this test verifies the operator's actual UX.

Stack here is `manage.py runserver`, not docker compose — see the spec
section 4.3 for why we don't boot the full Docker stack in CI. The
helper-driven bootstrap is the same regardless.
"""

from __future__ import annotations

import io
import os
import socket
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import httpx
import pytest

# Skip the whole module if Playwright isn't installed — keeps backend-only
# contributors on a clean `pytest` flow.
pytest.importorskip(
    "playwright.sync_api",
    reason="install pytest-playwright + run `playwright install chromium`",
)
django = pytest.importorskip("django", reason="Django not installed in this env")

from api.exporter import build_deployed_app_tarball  # noqa: E402

# Use the saved_workflow_record fixture defined in tests/exporter/conftest.py.
pytest_plugins = ["tests.exporter.conftest"]


_HEALTH_TIMEOUT_S = 30.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_until_responsive(url: str, timeout: float = _HEALTH_TIMEOUT_S) -> None:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=2.0, follow_redirects=False)
            # Accept any response — login page returns 302 to /accounts/login/
            if r.status_code in (200, 301, 302):
                return
        except httpx.RequestError as e:
            last_err = e
        time.sleep(0.2)
    raise RuntimeError(f"runserver never became ready (last error: {last_err})")


def _extract_tarball(buf: io.BytesIO, dest: Path) -> Path:
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        tar.extractall(dest)
    return next(p for p in dest.iterdir() if p.is_dir())


@contextmanager
def _runserver(extracted: Path, port: int) -> Iterator[None]:
    """Boot manage.py runserver on the given port; tear down on exit."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(extracted)
    env["DJANGO_SETTINGS_MODULE"] = "main.settings"
    env.pop("DOCKER", None)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "manage.py", "runserver", "--noreload", f"127.0.0.1:{port}"],
        cwd=str(extracted),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        try:
            _wait_until_responsive(f"http://127.0.0.1:{port}/accounts/login/")
        except RuntimeError:
            output = b""
            try:
                output = proc.stdout.read(8192) if proc.stdout else b""
            except Exception:
                pass
            proc.terminate()
            raise RuntimeError(
                f"runserver failed to start on port {port}. stdout:\n"
                f"{output.decode('utf-8', errors='replace')}"
            )
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture
def bootstrapped_app(tmp_path: Path, saved_workflow_record) -> Path:
    """Render the deployed-app, migrate, and create the admin via start_helper.

    Returns the extracted app directory, ready for runserver.
    """
    _, buf = build_deployed_app_tarball(saved_workflow_record)
    extracted = _extract_tarball(buf, tmp_path / "extracted")
    (extracted / ".env.json").write_text(
        '{"debug": true, "secret_key": "playwright-test-only"}'
    )

    base_env = os.environ.copy()
    base_env["PYTHONPATH"] = str(extracted)
    base_env["DJANGO_SETTINGS_MODULE"] = "main.settings"
    base_env.pop("DOCKER", None)

    # Migrate (creates SQLite DB).
    migrate = subprocess.run(
        [sys.executable, "manage.py", "migrate", "--run-syncdb", "--noinput"],
        cwd=str(extracted),
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert migrate.returncode == 0, f"migrate failed:\n{migrate.stderr}"

    # Run the bootstrap helper to create the admin.
    bootstrap_env = base_env.copy()
    bootstrap_env["DJANGO_SUPERUSER_USERNAME"] = "admin"
    bootstrap_env["DJANGO_SUPERUSER_EMAIL"] = "admin@example.com"
    bootstrap_env["DJANGO_SUPERUSER_PASSWORD"] = "correct-horse-battery-staple-9"
    bootstrap = subprocess.run(
        [sys.executable, "start_helper.py"],
        cwd=str(extracted),
        env=bootstrap_env,
        capture_output=True,
        text=True,
    )
    assert bootstrap.returncode == 0, (
        f"start_helper.py failed:\nstdout={bootstrap.stdout}\nstderr={bootstrap.stderr}"
    )

    return extracted


def test_first_boot_login_works_after_bootstrap(bootstrapped_app: Path, page) -> None:
    """A fresh deployed-app + a single strong password lands on a
    working login screen — the headline UX claim of the
    simpler-onboarding spec.
    """
    port = _free_port()
    with _runserver(bootstrapped_app, port):
        base = f"http://127.0.0.1:{port}"

        # Hitting `/` redirects to /accounts/login/.
        page.goto(base + "/")
        page.wait_for_url("**/accounts/login/**", timeout=5_000)

        # Django's auth_views.LoginView renders a form with name="username"
        # and name="password". Fill and submit.
        page.fill("input[name='username']", "admin")
        page.fill("input[name='password']", "correct-horse-battery-staple-9")
        page.click("button[type='submit'], input[type='submit']")

        # Successful login redirects to LOGIN_REDIRECT_URL (`/`).
        page.wait_for_url(f"{base}/", timeout=5_000)
        # We should NOT be on the login page anymore.
        assert "/accounts/login/" not in page.url
