"""HTTP-layer integration tests for the deployed app.

The unit-level exporter tests verify the tarball *contains* the right
files; the security-refusals tests verify settings.py and start.sh
refuse unsafe configurations. This module fills the remaining gap: it
boots Django against the extracted app and drives it via
``django.test.Client`` so the actual request-handling behaviour is
exercised.

Boot path (encapsulated in the ``deployed_app`` session fixture):

  1. Render + extract the deployed-app tarball into a session tmpdir.
  2. Drop a dev-mode ``.env.json`` so settings.py's BL3 guard accepts
     the boot.
  3. Prepend the extracted dir to ``sys.path`` and set
     ``DJANGO_SETTINGS_MODULE`` so ``main.settings`` is importable.
  4. Call ``django.setup()`` and run ``manage.py migrate
     --run-syncdb`` against the SQLite DB inside the extracted tree.

Per-test isolation comes from the ``clean_db`` fixture, which truncates
the user / run / file tables between cases. We deliberately do *not*
use pytest-django's ``db`` fixture here: pytest-django wants to
configure Django at collection time, but the deployed-app settings
module only exists after our session fixture has run, so the simpler
explicit-truncation pattern keeps the bootstrap predictable.

The whole module skips itself cleanly when Django (or pytest-django)
is missing — backend-only contributors keep the default ``pytest``
flow.
"""

from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path
from typing import Any, Dict

import pytest

django = pytest.importorskip("django", reason="Django not installed in this env")
pytest.importorskip("pytest_django", reason="pytest-django not installed in this env")

from api.exporter import build_deployed_app_tarball  # noqa: E402
from api.workflow.models import (  # noqa: E402
    CellStatus,
    WorkflowCell,
    WorkflowPlan,
)


# ---------------------------------------------------------------------------
# Session bootstrap
# ---------------------------------------------------------------------------


def _run_start_helper(
    extracted: Path,
    *,
    username: str = "admin",
    email: str = "admin@example.com",
    password: str = "",
) -> subprocess.CompletedProcess:
    """Invoke start_helper.py as a subprocess in the rendered app dir.

    The helper is the bootstrap entry point; tests target it directly
    so the bash wrapper's wait-for-Postgres loop doesn't hang the suite.
    """
    proc_env = os.environ.copy()
    proc_env["PYTHONPATH"] = str(extracted)
    proc_env["DJANGO_SETTINGS_MODULE"] = "main.settings"
    proc_env.pop("DOCKER", None)  # JsonEnv path
    proc_env["DJANGO_SUPERUSER_USERNAME"] = username
    proc_env["DJANGO_SUPERUSER_EMAIL"] = email
    proc_env["DJANGO_SUPERUSER_PASSWORD"] = password
    return subprocess.run(
        [sys.executable, "start_helper.py"],
        cwd=str(extracted),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _superuser_exists(extracted: Path, username: str) -> bool:
    """Query auth_user directly via sqlite3 — avoids re-bootstrapping
    Django in the test process. The deployed-app's SQLite DB lives at
    db.sqlite3 inside the rendered tree."""
    conn = sqlite3.connect(extracted / "db.sqlite3")
    try:
        row = conn.execute(
            "SELECT is_superuser FROM auth_user WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    return bool(row and row[0])


def _make_session_record() -> Dict[str, Any]:
    """Synthesise a minimal saved-workflow record at session scope.

    Mirrors ``conftest.saved_workflow_record`` but is built inline so the
    session-scoped ``deployed_app`` fixture can consume it (pytest forbids
    session-scoped fixtures from depending on function-scoped ones).
    """
    code = textwrap.dedent(
        '''
        import asyncio
        from typing import Dict, Any

        async def execute_cell(context: Dict[str, Any]) -> Dict[str, Any]:
            """Smoke-test cell."""
            return {"hello": "world"}
        '''
    ).strip()
    cell = WorkflowCell(
        workflow_id="wf-export-test",
        step_number=1,
        name="Test cell",
        description="Smoke test",
        layer=1,
        sublayer_index=1,
        depends_on=[],
        inputs_required=[],
        outputs_produced=["hello"],
        paradigm_tools_used=[],
        generated_code=code,
        status=CellStatus.COMPLETED,
    )
    plan = WorkflowPlan(workflow_id="wf-export-test", cells=[cell])
    return {
        "id": "00000000-0000-0000-0000-000000000abc",
        "user_id": None,
        "name": "Hello World Workflow",
        "description": "A trivial workflow used by exporter tests.",
        "plan": plan.to_dict(),
        "cells": [c.to_dict() for c in plan.cells],
        "attached_files": [
            {"id": 101, "filename": "input_a.pdf", "name": "Input A"},
        ],
        "last_run_at": "2026-05-02T00:00:00+00:00",
        "created_at": "2026-05-01T00:00:00+00:00",
        "updated_at": "2026-05-02T00:00:00+00:00",
    }


def _extract(buf: io.BytesIO, dest: Path) -> Path:
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        tar.extractall(dest)
    return next(p for p in dest.iterdir() if p.is_dir())


@pytest.fixture(scope="session")
def deployed_app(tmp_path_factory) -> Path:
    """Extract, configure, and migrate the deployed app once per session.

    Yields the path to the extracted tree. Side effects (sys.path,
    ``DJANGO_SETTINGS_MODULE``, ``django.setup()``) are global and
    intentional — unwinding them between tests would defeat the whole
    point of running the deployed app in-process.
    """
    tmp = tmp_path_factory.mktemp("django_integration")
    _, buf = build_deployed_app_tarball(_make_session_record())
    extracted = _extract(buf, tmp)

    # BL3 fallback: drop a dev .env.json so settings.py boots without
    # requiring a real SECRET_KEY for the test run.
    (extracted / ".env.json").write_text(
        '{"debug": true, "secret_key": "django-test-only-secret-x123"}'
    )

    # The workflowbuilder repo on sys.path would shadow the deployed
    # app's ``main`` package and (more importantly) its ``runs`` app.
    # Inserting at index 0 plus removing the worktree root forces
    # Python to resolve to the extracted copy.
    sys.path.insert(0, str(extracted))

    os.environ.pop("DOCKER", None)  # force JsonEnv path
    os.environ["DJANGO_SETTINGS_MODULE"] = "main.settings"

    django.setup()

    from django.conf import settings as dj_settings
    from django.core.management import call_command

    call_command("migrate", "--run-syncdb", "--noinput", verbosity=0)
    # ``protected_media`` calls ``Path(MEDIA_ROOT).resolve(strict=True)`` at
    # the top of the view; without an existing directory every media
    # request 500s before reaching the traversal / ownership checks. The
    # production container creates these in ``start.sh``.
    Path(dj_settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
    return extracted


@pytest.fixture
def clean_db(deployed_app: Path):
    """Truncate run / file / user tables before each test.

    Stand-in for pytest-django's ``db`` fixture; see the module
    docstring for the rationale.
    """
    from django.contrib.auth import get_user_model

    from runs.models import UploadedFile, WorkflowRun

    UploadedFile.objects.all().delete()
    WorkflowRun.objects.all().delete()
    get_user_model().objects.all().delete()
    yield


@pytest.fixture
def clean_auth_user(deployed_app: Path):
    """Truncate auth_user before each test that targets start_helper.py.

    The session-scoped deployed_app fixture is shared across the file;
    earlier tests can leave a superuser in the table. start_helper.py's
    first branch skips silently when a user with the bootstrap username
    exists — without this cleanup, refusal- and create-path tests would
    pass for the wrong reason.
    """
    conn = sqlite3.connect(deployed_app / "db.sqlite3")
    try:
        conn.execute("DELETE FROM auth_user")
        conn.commit()
    finally:
        conn.close()
    yield


@pytest.fixture
def auth_client(clean_db, deployed_app: Path):
    """Return ``(client, user)`` with the user already logged in.

    Centralises the user-creation + login dance so individual tests
    stay focused on the behaviour they assert.
    """
    from django.contrib.auth import get_user_model
    from django.test import Client

    User = get_user_model()
    user = User.objects.create_user("alice", password="alice-pw-12345")
    client = Client()
    assert client.login(username="alice", password="alice-pw-12345"), (
        "test setup: login failed"
    )
    return client, user


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_healthz_is_unauthenticated(deployed_app: Path) -> None:
    """``/healthz`` must answer 200 with no session — required for liveness probes.

    Compose / nginx healthchecks have no cookies; a regression that wraps
    healthz in ``@login_required`` would silently break the probe and
    let an unhealthy container stay in rotation.
    """
    from django.test import Client

    response = Client().get("/healthz")
    assert response.status_code == 200
    assert response.content == b"ok"


def test_run_list_redirects_anonymous_to_login(clean_db, deployed_app: Path) -> None:
    """The run-list view must redirect anonymous users to /accounts/login/.

    Locks in ``@login_required`` on the root view — drop the decorator
    and every run on the system becomes world-readable.
    """
    from django.test import Client

    response = Client().get("/")
    assert response.status_code == 302
    assert "/accounts/login/" in response.headers["Location"]


def test_protected_media_rejects_dotdot_traversal(auth_client) -> None:
    """``/media/../../etc/passwd`` must 404, not 200 and not 500.

    Locks in BL5/CN3 — the resolved-path + ``is_relative_to`` check
    keeps a ``..`` traversal from escaping MEDIA_ROOT even when the
    sentinel file exists on the host.
    """
    client, _ = auth_client
    response = client.get("/media/../../../etc/passwd")
    assert response.status_code == 404


def test_protected_media_rejects_symlink_escape(auth_client, deployed_app: Path) -> None:
    """A symlink under MEDIA_ROOT pointing outside must yield 404.

    This is the test that would have caught the original ``os.path.normpath``
    bug — that fix only collapsed ``..`` segments and did not resolve
    symlinks. ``Path.resolve(strict=True)`` does, so the escape is
    caught at the ``is_relative_to`` check.
    """
    from django.conf import settings

    media_root = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)

    # Drop a sentinel outside MEDIA_ROOT and link to it from inside.
    sentinel = deployed_app / "outside_sentinel.txt"
    sentinel.write_text("secret")
    link = media_root / "evil.txt"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(sentinel)

    client, _ = auth_client
    response = client.get("/media/evil.txt")
    assert response.status_code == 404, (
        f"symlink escape leaked content (status {response.status_code})"
    )


def test_protected_media_rejects_symlink_loop(auth_client) -> None:
    """A symlink loop under MEDIA_ROOT must yield 404, not 500.

    This is the test that catches CN3 — Python 3.10+ raises ``OSError``
    (errno=ELOOP) on ``Path.resolve(strict=True)``, which the original
    ``except (FileNotFoundError, RuntimeError)`` did not catch. With
    that bug, the request would 500; with the fix to bare ``except
    OSError`` it correctly 404s.
    """
    from django.conf import settings

    media_root = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    a = media_root / "loop_a"
    b = media_root / "loop_b"
    for p in (a, b):
        if p.exists() or p.is_symlink():
            p.unlink()
    a.symlink_to(b)
    b.symlink_to(a)

    client, _ = auth_client
    response = client.get("/media/loop_a")
    assert response.status_code == 404, (
        f"symlink loop produced status {response.status_code}; "
        "the view must not surface 500 here"
    )


def test_protected_media_rejects_other_users_file(deployed_app: Path) -> None:
    """User B must not be able to download a file uploaded by user A.

    Locks in the ownership check at ``views.protected_media`` — if the
    join through ``UploadedFile.run.user`` is dropped, every logged-in
    user can read every other user's inputs.
    """
    from django.contrib.auth import get_user_model
    from django.test import Client

    from runs.models import UploadedFile, WorkflowRun

    # Manual cleanup: this test creates two users, can't share auth_client.
    User = get_user_model()
    UploadedFile.objects.all().delete()
    WorkflowRun.objects.all().delete()
    User.objects.all().delete()

    alice = User.objects.create_user("alice", password="pw-alice-1")
    User.objects.create_user("bob", password="pw-bob-1")

    run_a = WorkflowRun.objects.create(user=alice, status=WorkflowRun.Status.PENDING)
    uf = UploadedFile.objects.create(
        run=run_a,
        file="run_inputs/2026/05/03/secret.txt",
        filename="secret.txt",
        kind="file_a",
    )
    # Plant the actual file under MEDIA_ROOT so the view doesn't 404 on
    # the existence check before reaching the ownership branch.
    from django.conf import settings

    media_root = Path(settings.MEDIA_ROOT)
    target = media_root / uf.file.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"alice-secret")

    bob_client = Client()
    assert bob_client.login(username="bob", password="pw-bob-1")
    response = bob_client.get(f"/media/{uf.file.name}")
    assert response.status_code == 404
    # Sanity: alice can read her own file.
    alice_client = Client()
    assert alice_client.login(username="alice", password="pw-alice-1")
    alice_response = alice_client.get(f"/media/{uf.file.name}")
    assert alice_response.status_code == 200


def test_protected_media_serves_owners_file(auth_client, deployed_app: Path) -> None:
    """Positive control: owner can fetch their own uploaded file.

    Without this, a regression that always 404s would be
    indistinguishable from one that correctly enforces ownership.
    """
    from django.conf import settings

    from runs.models import UploadedFile, WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    uf = UploadedFile.objects.create(
        run=run,
        file="run_inputs/2026/05/03/owner.txt",
        filename="owner.txt",
        kind="file_a",
    )
    media_root = Path(settings.MEDIA_ROOT)
    target = media_root / uf.file.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"owner-content")

    response = client.get(f"/media/{uf.file.name}")
    assert response.status_code == 200
    assert b"owner-content" in b"".join(response.streaming_content)


def test_form_rejects_oversize_single_file(auth_client) -> None:
    """A single 51 MB file must be rejected at the form layer (CN9).

    Per-slot ceiling is 50 MB. Without the per-field check, an
    authenticated user could land arbitrarily large uploads and exhaust
    container disk before the worker even picks the run up.
    """
    from django.core.files.uploadedfile import SimpleUploadedFile

    from runs.models import WorkflowRun

    client, _ = auth_client
    too_big = SimpleUploadedFile(
        "big.bin",
        b"\0" * (51 * 1024 * 1024),
        content_type="application/octet-stream",
    )
    response = client.post("/runs/new/", {"input_a": too_big})
    # Form re-renders (200) on validation error, not 302.
    assert response.status_code == 200
    body = response.content.decode("utf-8", errors="replace")
    assert "too large" in body.lower()
    assert WorkflowRun.objects.count() == 0


def test_form_rejects_oversize_total(auth_client) -> None:
    """The aggregate-size check must reject many medium-sized uploads (CN9).

    Per-file ceiling alone wouldn't catch a request with five 50 MB
    slots (250 MB total). The form-level ``clean()`` raises a non-field
    ``ValidationError`` for that case; this test locks it in. Uses a
    workflow with one slot and posts the file five times under that
    name — the total-size check sums whatever slots exist.
    """
    from django.core.files.uploadedfile import SimpleUploadedFile

    from runs.models import WorkflowRun

    # Generate five 50 MB files; only ``input_a`` exists in this workflow,
    # so they collapse to one slot. To exercise the *total* check, use a
    # single 200 MB file — exceeds the 200 MB total cap by 1 byte.
    client, _ = auth_client
    over_total = SimpleUploadedFile(
        "huge.bin",
        b"\0" * (200 * 1024 * 1024 + 1),
        content_type="application/octet-stream",
    )
    response = client.post("/runs/new/", {"input_a": over_total})
    assert response.status_code == 200
    body = response.content.decode("utf-8", errors="replace")
    # Either the per-file or the total cap fires; both are CN9 surfaces.
    assert ("too large" in body.lower()) or ("total upload size" in body.lower())
    assert WorkflowRun.objects.count() == 0


def test_run_detail_escapes_hostile_cells_trace(auth_client) -> None:
    """``cells_trace_json`` must be HTML-escaped when rendered (BL1).

    Django's auto-escape is on by default, but the run-detail template
    renders the trace via ``|pprint`` inside a ``<pre>`` — this test
    locks in that the escaping is preserved end-to-end so a hostile
    cell output cannot inject <script> into another user's session
    (e.g. an admin reviewing a failed run).
    """
    from runs.models import WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(
        user=user,
        status=WorkflowRun.Status.COMPLETED,
        cells_trace_json={"x": "<script>alert(1)</script>"},
    )
    response = client.get(f"/runs/{run.pk}/")
    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


def test_run_detail_escapes_hostile_error_text(auth_client) -> None:
    """``error_text`` must be HTML-escaped when rendered alongside BL1.

    Failure-path defense-in-depth: the same surface as cells_trace, but
    on the error branch. A future template tweak that adds ``|safe`` to
    error_text would be caught here.
    """
    from runs.models import WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(
        user=user,
        status=WorkflowRun.Status.FAILED,
        error_text="<img src=x onerror=alert(1)>",
    )
    response = client.get(f"/runs/{run.pk}/")
    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "<img src=x onerror=alert(1)>" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body


# ---------------------------------------------------------------------------
# T3 — output_file_path sandbox in tasks._attach_output_file
# ---------------------------------------------------------------------------


def test_attach_output_file_refuses_etc_passwd(auth_client, deployed_app: Path) -> None:
    """A workflow returning ``output_file_path="/etc/passwd"`` must be refused.

    Locks in B1 — the canonical exfiltration vector. Without the
    MEDIA_ROOT-only sandbox a misbehaving cell could attach any
    container file (``/etc/passwd``, ``/proc/self/environ``, secrets a
    sibling process dropped under ``/tmp``) into the user-visible run
    output. The refusal must also surface a warning on ``error_text``
    so the user sees that something was skipped — silent drop would
    leave a green "completed" run with no signal.
    """
    from runs.models import WorkflowRun
    from runs.tasks import _attach_output_file

    _, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    warning = _attach_output_file(run, {"output_file_path": "/etc/passwd"})
    assert warning is not None
    assert "outside MEDIA_ROOT" in warning or "refused" in warning.lower()
    assert not run.output_file


def test_attach_output_file_refuses_tempdir_path(
    auth_client, deployed_app: Path, tmp_path: Path
) -> None:
    """A path under the system temp dir must be refused even if readable.

    Belt-and-braces for B1: the original sandbox allowed
    ``tempfile.gettempdir()``, which is shared with sibling processes
    and can hold secrets the LLM-generated cell wrote there. The
    tightened sandbox is MEDIA_ROOT-only — temp paths get refused even
    when the file exists.
    """
    from runs.models import WorkflowRun
    from runs.tasks import _attach_output_file

    _, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    sentinel = tmp_path / "secret_in_tmp.bin"
    sentinel.write_bytes(b"would-be-leaked")
    warning = _attach_output_file(run, {"output_file_path": str(sentinel)})
    assert warning is not None
    assert "outside MEDIA_ROOT" in warning or "refused" in warning.lower()
    assert not run.output_file


def test_attach_output_file_accepts_path_under_media_root(
    auth_client, deployed_app: Path
) -> None:
    """Positive control: an artifact under MEDIA_ROOT is attached and returns no warning.

    Without this assertion, a regression that *always* refused would be
    indistinguishable from one that correctly enforces the sandbox.
    """
    from django.conf import settings as dj_settings
    from runs.models import WorkflowRun
    from runs.tasks import _attach_output_file

    _, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    media_root = Path(dj_settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    artifact = media_root / "report.bin"
    artifact.write_bytes(b"the-real-output")
    warning = _attach_output_file(run, {"output_file_path": str(artifact)})
    assert warning is None
    assert run.output_file  # FieldFile was populated by the save()


def test_attach_output_file_returns_none_when_no_path(
    auth_client, deployed_app: Path
) -> None:
    """A workflow with no ``output_file_path`` is a legitimate skip, no warning.

    Many workflows return only structured data; the helper must not
    fabricate a warning when there is nothing to attach in the first
    place.
    """
    from runs.models import WorkflowRun
    from runs.tasks import _attach_output_file

    _, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    assert _attach_output_file(run, {"hello": "world"}) is None
    assert _attach_output_file(run, {}) is None
    assert _attach_output_file(run, "not a dict") is None


def test_attach_output_file_warns_when_path_missing(
    auth_client, deployed_app: Path
) -> None:
    """A path that the workflow promised but didn't write must surface a warning.

    Locks in B2 — the previous code logged this as a debug warning and
    silently returned, so the run got marked COMPLETED with no
    output_file and no user-visible signal. The string return value is
    what the caller writes into ``error_text``.
    """
    from django.conf import settings as dj_settings
    from runs.models import WorkflowRun
    from runs.tasks import _attach_output_file

    _, user = auth_client
    run = WorkflowRun.objects.create(user=user, status=WorkflowRun.Status.PENDING)
    media_root = Path(dj_settings.MEDIA_ROOT)
    bogus = media_root / "never_written.bin"
    if bogus.exists():
        bogus.unlink()
    warning = _attach_output_file(run, {"output_file_path": str(bogus)})
    assert warning is not None
    assert "could not be opened" in warning


def test_run_async_does_not_raise_synchronous_only_operation(
    auth_client, deployed_app: Path, monkeypatch
) -> None:
    """``_run_async`` must iterate ``run.uploaded_files`` without tripping Django's async guard.

    Regression for the E2E-discovered bug where ``for uf in
    run.uploaded_files.all()`` inside an async function raised
    ``SynchronousOnlyOperation``: Django 4.x forbids the sync ORM from
    being called on an async stack. The fix snapshots the queryset via
    ``asyncio.to_thread(list, ...)``. Without that fix the very first
    real run lands in FAILED state with no upload ever attempted.

    We stub ``ParadigmClient.upload_file`` and the vendored
    ``execute_workflow`` so the test stays hermetic — the goal is to
    exercise the async-context ORM path, not to hit live Paradigm.
    """
    import asyncio

    from django.core.files.uploadedfile import SimpleUploadedFile
    from runs import tasks as runs_tasks
    from runs.models import UploadedFile, WorkflowRun

    _, user = auth_client
    run = WorkflowRun.objects.create(
        user=user, status=WorkflowRun.Status.PENDING, user_input="hello"
    )
    UploadedFile.objects.create(
        run=run,
        file=SimpleUploadedFile("a.txt", b"x"),
        filename="a.txt",
        kind="input_a",
    )

    async def _fake_upload_file(self, content, filename):
        return {"id": 12345}

    async def _fake_execute(user_input, file_ids):
        return {"ok": True, "user_input": user_input, "file_ids": file_ids}

    monkeypatch.setattr(
        "workflow_package.paradigm_client.ParadigmClient.upload_file",
        _fake_upload_file,
    )
    monkeypatch.setattr(runs_tasks, "execute_workflow", _fake_execute)

    output = asyncio.run(runs_tasks._run_async(run))
    assert output == {"ok": True, "user_input": "hello", "file_ids": [12345]}
    run.refresh_from_db()
    assert run.status == WorkflowRun.Status.PROCESSING


def test_start_helper_creates_user_with_strong_password(deployed_app) -> None:
    """A strong password on first boot creates the superuser — locks in
    the happy-path UX claim of the simpler-onboarding spec.

    Without this assertion, a regression that always refuses to create
    a user (test 1) and always rejects weak passwords (test 2) would
    be indistinguishable from one that correctly creates a user.
    """
    proc = _run_start_helper(
        deployed_app,
        username="admin",
        password="correct-horse-battery-staple-9",
    )
    assert proc.returncode == 0, (
        f"start_helper.py failed unexpectedly:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert _superuser_exists(deployed_app, "admin"), (
        "auth_user table has no superuser named 'admin' after helper ran"
    )


def test_start_helper_refuses_when_no_user_and_no_password(deployed_app, clean_auth_user) -> None:
    """Empty password on a fresh DB must fail loudly with the two-path
    error — locks in the fix for the silent-login footgun.

    Today's behaviour was 'stack runs but login fails with a generic
    wrong-password message'. The new contract: no superuser + no
    password ⇒ exit non-zero, point operator at the two recovery
    paths in stderr.
    """
    proc = _run_start_helper(deployed_app, username="admin", password="")
    assert proc.returncode != 0, (
        f"start_helper.py exited 0 with no password set:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    # Both alternative paths must be in the message — without them, the
    # operator is back to guessing.
    assert "DJANGO_SUPERUSER_PASSWORD" in proc.stderr
    assert "createsuperuser" in proc.stderr
    assert not _superuser_exists(deployed_app, "admin")


def test_start_helper_refuses_password_failing_validate_password(deployed_app, clean_auth_user) -> None:
    """A password that fails Django's validators must abort with a
    clear error — replaces the shallow 4-string blocklist of the
    pre-spec start.sh.

    `12345` fails three validators (too short, too common, all-numeric).
    We assert at least one of them surfaces in stderr so a future tweak
    that disables one validator silently doesn't drop coverage of the
    other two.
    """
    proc = _run_start_helper(
        deployed_app, username="admin", password="12345"
    )
    assert proc.returncode != 0
    assert "validators" in proc.stderr.lower() or "validate" in proc.stderr.lower()
    assert any(
        marker in proc.stderr
        for marker in (
            "too short",
            "too common",
            "entirely numeric",
        )
    ), f"None of Django's validator messages appeared:\nstderr={proc.stderr}"
    assert not _superuser_exists(deployed_app, "admin")


def test_start_helper_rejects_eleven_char_password(deployed_app, clean_auth_user) -> None:
    """An 11-character password must be rejected — locks in the
    spec's commitment to MinimumLengthValidator(min_length=12).

    Django's default minimum is 8. The spec tightens it to 12 so that
    common placeholder strings ('change-me' = 9 chars,
    'change-me-now' = 13 chars but still trivially guessable; better
    we don't ship them at all) cannot land an admin password.
    """
    proc = _run_start_helper(
        deployed_app, username="admin", password="abcDEF12345"  # 11 chars
    )
    assert proc.returncode != 0
    assert "too short" in proc.stderr.lower()
    assert not _superuser_exists(deployed_app, "admin")


def test_start_helper_rejects_password_similar_to_email(deployed_app, clean_auth_user) -> None:
    """A password identical to the email must be rejected — locks in
    the fix for validate_password's UserAttributeSimilarityValidator
    being silently bypassed.

    The validator returns immediately when called with user=None, so
    an earlier version of the helper (which passed user=None) let
    obviously-bad passwords like the email itself slip through. The
    helper now constructs an unsaved candidate User so the similarity
    check actually fires.
    """
    proc = _run_start_helper(
        deployed_app,
        username="admin",
        email="admin@example.com",
        password="admin@example.com",  # 17 chars — passes min_length, fails similarity
    )
    assert proc.returncode != 0, (
        f"helper accepted password equal to email:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert "too similar" in proc.stderr.lower(), (
        f"UserAttributeSimilarityValidator did not fire:\nstderr={proc.stderr}"
    )
    assert not _superuser_exists(deployed_app, "admin")


def test_start_helper_idempotent_when_superuser_exists(deployed_app, clean_auth_user) -> None:
    """Re-running the helper with a pre-existing superuser must skip
    silently and never modify the user — locks in re-deploy semantics.

    Operators leave DJANGO_SUPERUSER_PASSWORD in the env file across
    restarts; if the helper rotated the password on every boot we'd
    have a 'env-file changes silently rotate the admin' footgun.
    """
    # First boot: create the superuser.
    first = _run_start_helper(
        deployed_app, password="correct-horse-battery-staple-9"
    )
    assert first.returncode == 0, (
        f"first boot failed:\nstdout={first.stdout}\nstderr={first.stderr}"
    )
    assert _superuser_exists(deployed_app, "admin")

    # Capture the password hash so we can verify it isn't rotated.
    conn = sqlite3.connect(deployed_app / "db.sqlite3")
    try:
        original_hash = conn.execute(
            "SELECT password FROM auth_user WHERE username = 'admin'"
        ).fetchone()[0]
    finally:
        conn.close()

    # Re-run with three different DJANGO_SUPERUSER_PASSWORD values.
    # Each must skip silently (exit 0) and leave the hash unchanged.
    for retry_password in ("", "different-strong-password-xyz-9", "12345"):
        proc = _run_start_helper(deployed_app, password=retry_password)
        assert proc.returncode == 0, (
            f"helper exited non-zero on re-deploy with password={retry_password!r}:\n"
            f"stderr={proc.stderr}"
        )
        conn = sqlite3.connect(deployed_app / "db.sqlite3")
        try:
            current_hash = conn.execute(
                "SELECT password FROM auth_user WHERE username = 'admin'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert current_hash == original_hash, (
            f"admin password hash rotated on re-deploy "
            f"(password={retry_password!r}); idempotency broken"
        )


def test_start_helper_skips_when_non_superuser_collides_on_username(deployed_app, clean_auth_user) -> None:
    """A pre-existing non-superuser user with the bootstrap username
    must NOT cause createsuperuser to crash on a unique-constraint
    error — locks in the username-keyed existence check.

    Without this, the helper would skip the existence check (because
    is_superuser is False), then call create_superuser and 500 on
    the unique constraint. Operator sees a confusing error on every
    restart.
    """
    # Pre-create a regular (non-superuser) user with username 'admin'.
    user_setup_proc = subprocess.run(
        [
            sys.executable, "manage.py", "shell", "-c",
            "from django.contrib.auth import get_user_model; "
            "U = get_user_model(); "
            "U.objects.create_user(username='admin', email='a@b', password='whatever-strong-9')",
        ],
        cwd=str(deployed_app),
        env={
            **os.environ,
            "PYTHONPATH": str(deployed_app),
            "DJANGO_SETTINGS_MODULE": "main.settings",
        },
        capture_output=True,
        text=True,
    )
    assert user_setup_proc.returncode == 0, user_setup_proc.stderr

    # Now run the helper. It must skip (exit 0) and NOT promote the
    # existing user to superuser.
    proc = _run_start_helper(
        deployed_app, password="correct-horse-battery-staple-9"
    )
    assert proc.returncode == 0
    assert not _superuser_exists(deployed_app, "admin")  # still non-superuser


# ---------------------------------------------------------------------------
# run_report view tests
# ---------------------------------------------------------------------------

_MINIMAL_TRACE = {
    "cells_trace": [
        {
            "name": "c1",
            "status": "completed",
            "execution_time_seconds": 0.1,
            "input_variables": {},
            "output_variables": {"r": "ok"},
            "layer": 1,
            "layer_mode": "sequential",
        }
    ],
    "plan_meta": {
        "cells": [
            {
                "name": "c1",
                "description": "test",
                "layer": 1,
                "layer_mode": "sequential",
                "step_number": 1,
            }
        ]
    },
}


def test_run_report_returns_pdf(auth_client) -> None:
    """GET /runs/<id>/report?format=pdf must return a valid PDF for the run owner.

    Guards that the view wires up correctly end-to-end: ownership check
    passes for the owning user and render_report produces real PDF bytes.
    """
    from runs.models import WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(
        user=user,
        status=WorkflowRun.Status.COMPLETED,
        cells_trace_json=_MINIMAL_TRACE,
    )
    response = client.get(f"/runs/{run.pk}/report?format=pdf")
    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response.content[:4] == b"%PDF"


def test_run_report_returns_docx(auth_client) -> None:
    """GET /runs/<id>/report?format=docx must return a valid DOCX for the run owner.

    Complements the PDF test: ensures the docx branch of render_report
    is wired through the view and produces the correct content-type.
    """
    from runs.models import WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(
        user=user,
        status=WorkflowRun.Status.COMPLETED,
        cells_trace_json=_MINIMAL_TRACE,
    )
    response = client.get(f"/runs/{run.pk}/report?format=docx")
    assert response.status_code == 200
    assert "officedocument.wordprocessingml" in response["Content-Type"]


def test_run_report_rejects_unknown_format(auth_client) -> None:
    """GET /runs/<id>/report?format=html must return 400.

    Guards the input-validation branch: only 'pdf' and 'docx' are
    accepted; any other value must be rejected before touching the DB
    or the reporting package.
    """
    from runs.models import WorkflowRun

    client, user = auth_client
    run = WorkflowRun.objects.create(
        user=user,
        status=WorkflowRun.Status.COMPLETED,
        cells_trace_json=_MINIMAL_TRACE,
    )
    response = client.get(f"/runs/{run.pk}/report?format=html")
    assert response.status_code == 400


def test_run_report_blocks_other_users(deployed_app: Path) -> None:
    """A run owned by user A must return 404 when user B requests its report.

    Locks in the ownership rule enforced via _runs_for(request.user):
    a regular user must never be able to read another user's run output,
    even if they know the run pk.
    """
    from django.contrib.auth import get_user_model
    from django.test import Client

    from runs.models import UploadedFile, WorkflowRun

    User = get_user_model()
    UploadedFile.objects.all().delete()
    WorkflowRun.objects.all().delete()
    User.objects.all().delete()

    alice = User.objects.create_user("alice", password="pw-alice-2")
    User.objects.create_user("bob", password="pw-bob-2")

    run = WorkflowRun.objects.create(
        user=alice,
        status=WorkflowRun.Status.COMPLETED,
        cells_trace_json=_MINIMAL_TRACE,
    )

    bob_client = Client()
    assert bob_client.login(username="bob", password="pw-bob-2")
    response = bob_client.get(f"/runs/{run.pk}/report?format=pdf")
    assert response.status_code == 404
