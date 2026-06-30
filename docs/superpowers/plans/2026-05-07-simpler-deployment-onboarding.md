# Simpler deployed-app onboarding — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make a fresh `cp docker-api.env.example docker-api.env && edit && make up` of a re-exported deployed app land on a working login screen on the first try, and tighten the env-file / proxy-header / qworker hygiene the audit flagged.

**Architecture:** Six edits in `deployed-app-template/`, one new file in that template (`start_helper.py`), one new top-level file in the rendered tree (`Makefile`), and seven new tests across `tests/exporter/` + one Playwright happy-path in `tests/browser/`. The behaviour that today lives inline in `start.sh`'s bash bootstrap moves into a small Python module so it can be tested directly with real Django + SQLite — the bash wrapper retains only the wait-for-DB / migrate / collectstatic / dispatch / `exec` dance.

**Tech Stack:** Django 4.2, `django.contrib.auth.password_validation.validate_password`, bash, docker compose env interpolation + `condition: service_healthy`, Jinja2 template tree, pytest, pytest-playwright (Chromium).

**Spec:** `docs/superpowers/specs/2026-05-07-simpler-deployment-onboarding-design.md`. Read it before starting — every design decision and trade-off is captured there. This plan is the mechanics.

---

## File map

| Action | Path | Responsibility |
|---|---|---|
| Create | `deployed-app-template/start_helper.py` | Python bootstrap: skip-if-exists, refuse-no-password, validate_password, createsuperuser. The behavioural surface. |
| Create | `deployed-app-template/Makefile` | `make up` / `down` / `logs` / `build` / `ps` wrapping `docker compose --env-file docker-api.env`. No `.j2` suffix — content is workflow-agnostic. |
| Modify | `deployed-app-template/start.sh` | Replace the inline `case`/`shell` bootstrap block with a single `python start_helper.py` invocation. |
| Modify | `deployed-app-template/docker-compose.yml.j2` | `db.env_file` → `db.environment: ${POSTGRES_*}`. `qworker.depends_on` adds `db: service_healthy`. |
| Modify | `deployed-app-template/docker-api.env.example.j2` | Drop `CREATE_SUPERUSER`. Add `TRUST_PROXY_SSL_HEADER=0`. Comment cleanup on the superuser block. |
| Modify | `deployed-app-template/main/settings.py.j2` | Gate `SECURE_PROXY_SSL_HEADER` behind `trust_proxy_ssl_header`. Tighten `MinimumLengthValidator` to `min_length=12`. |
| Modify | `deployed-app-template/README.md.j2` | Bootstrap paragraph rewrite, proxy-header note, `make up` examples replace `docker compose up --build`. |
| Modify | `tests/exporter/test_django_integration.py` | +4 helper tests (refuse-no-pass, refuse-bad-pass, happy-create, idempotent-restart). Note: spec placed 1.1/1.2 in `test_security_refusals.py`; they need real Django + SQLite, so they live with the other Django-integration tests. |
| Modify | `tests/exporter/test_security_refusals.py` | +1 test (db env-file shape). Delete the 5 BL4 tests (`test_start_sh_rejects_*`, `test_start_sh_accepts_strong_password`) — superseded by the helper-targeted tests. |
| Modify | `tests/exporter/test_smoke_django_template.py` | +3 tests (proxy-header gate, qworker depends_on, start.sh→helper smoke). |
| Create | `tests/browser/test_deployed_app_login.py` | One Playwright test: render tarball, run helper, run runserver, fill login form, assert authenticated `GET /`. |

---

## Conventions

- Per `CLAUDE.md`, every test gets a docstring explaining *why* it matters — the regression it guards.
- Follow the existing exporter test style: session-scoped extraction fixtures (`extracted_app_dir`, `deployed_app_dir`); subprocess invocations for anything that imports `main.settings` (settings reads `.env.json` and mutates `sys.modules`); explicit `_run` helpers that strip the workflowbuilder repo from `PYTHONPATH` and unset `DOCKER` so JsonEnv (not DockerEnv) reads the dev `.env.json`.
- Frequent commits — one per task. Each commit message follows the existing `<type>(<scope>): <subject>` convention seen in `git log` (e.g., `feat(deployed-app): …`, `test(exporter): …`).

---

## Task 1: Write the helper happy-path test (red)

Add the first new test to `tests/exporter/test_django_integration.py`. This task ends with a *failing* test — the helper file doesn't exist yet.

**Files:**
- Modify: `tests/exporter/test_django_integration.py`

- [ ] **Step 1: Inspect the existing fixtures so the new test reuses them**

Read `tests/exporter/test_django_integration.py` end-to-end and locate the session-scoped `deployed_app` fixture. Confirm it renders the tarball, drops a dev `.env.json`, sets up `sys.path`, calls `django.setup()`, and runs `migrate --run-syncdb`. The new tests will use that fixture's path to invoke `python start_helper.py` as a subprocess (we want true entry-point isolation, not in-process Django state).

- [ ] **Step 2: Add a subprocess helper at the top of `tests/exporter/test_django_integration.py`**

Append (or merge into existing helpers) a small wrapper that runs `start_helper.py` with the bootstrap env vars set:

```python
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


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
```

- [ ] **Step 3: Add the failing happy-path test**

Append to the same file:

```python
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
```

- [ ] **Step 4: Run the test to verify it fails for the right reason**

Run:
```bash
cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder/.claude/worktrees/feat+simpler-deployment-onboarding
pytest tests/exporter/test_django_integration.py::test_start_helper_creates_user_with_strong_password -v
```
Expected: FAIL with `FileNotFoundError` or non-zero return code, stderr mentioning `start_helper.py` not found. **Important:** if the test fails for any other reason (e.g., `deployed_app` fixture broken), stop and investigate — we want a clean red bar.

- [ ] **Step 5: Commit the failing test**

```bash
git add tests/exporter/test_django_integration.py
git commit -m "$(cat <<'EOF'
test(exporter): add failing happy-path test for start_helper.py

Locks in the simpler-onboarding UX claim: a strong password on first
boot creates the admin superuser. Currently red — start_helper.py
doesn't exist yet (Task 2 implements it).

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 2: Implement `start_helper.py` to make the happy-path test pass (green)

**Files:**
- Create: `deployed-app-template/start_helper.py`

- [ ] **Step 1: Create the helper with the four-case logic**

Write `deployed-app-template/start_helper.py`:

```python
"""Bootstrap helper invoked by start.sh after migrate + collectstatic.

Behaviour (see docs/superpowers/specs/2026-05-07-simpler-deployment-onboarding-design.md):

  1. If a user with username == DJANGO_SUPERUSER_USERNAME exists,
     skip silently. Exit 0. (Re-deploy idempotency.)
  2. Else if DJANGO_SUPERUSER_PASSWORD is empty, exit 1 with a
     two-path error pointing at the env file or `manage.py
     createsuperuser`.
  3. Else run validate_password against the password; on
     ValidationError exit 1 with each message on its own line.
  4. Else create the superuser non-interactively. Exit 0.

Existence check is keyed on username (not is_superuser) so a
pre-existing non-superuser collision skips silently rather than
crashing on createsuperuser's unique-constraint check.
"""

from __future__ import annotations

import os
import sys

import django
from django.conf import settings  # noqa: F401  (forces settings load via DJANGO_SETTINGS_MODULE)


def main() -> int:
    django.setup()

    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    username = os.environ.get("DJANGO_SUPERUSER_USERNAME", "")
    email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "")
    password = os.environ.get("DJANGO_SUPERUSER_PASSWORD", "")

    if not username:
        print(
            "ERROR: DJANGO_SUPERUSER_USERNAME is not set.",
            file=sys.stderr,
        )
        return 1

    User = get_user_model()
    if User.objects.filter(username=username).exists():
        # Steady state: re-deploys are idempotent. Don't touch the existing
        # user even if the env file's password is set or has changed.
        return 0

    if not password:
        print(
            f"ERROR: No user named '{username}' exists and "
            "DJANGO_SUPERUSER_PASSWORD is empty. Either:\n"
            "  - set DJANGO_SUPERUSER_PASSWORD in docker-api.env and restart, or\n"
            "  - run: docker compose run --rm web python manage.py createsuperuser",
            file=sys.stderr,
        )
        return 1

    try:
        # user=None: there is no existing user to compare against for
        # UserAttributeSimilarityValidator on first boot.
        validate_password(password, user=None)
    except ValidationError as exc:
        print(
            "ERROR: DJANGO_SUPERUSER_PASSWORD failed Django's password validators:",
            file=sys.stderr,
        )
        for msg in exc.messages:
            print(f"  - {msg}", file=sys.stderr)
        return 1

    User.objects.create_superuser(username=username, email=email, password=password)
    print(f"Created superuser '{username}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: Run the happy-path test to verify it passes**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_creates_user_with_strong_password -v
```
Expected: PASS. The rendered tarball now includes `start_helper.py` (templater copies non-`.j2` files byte-for-byte), the subprocess can find it, validate_password accepts the strong password, the user is created.

If the test still fails: check that the file ended up in the rendered tarball by adding `print(list(deployed_app.iterdir()))` in the test temporarily, and confirm `start_helper.py` is in the listing. If not, the templater might be filtering it — but it shouldn't, since templater.py copies all non-`.j2` files.

- [ ] **Step 3: Run the full exporter test suite to confirm no regression**

Run:
```bash
pytest tests/exporter/ -v
```
Expected: all existing tests pass. The new helper file shouldn't break anything since nothing invokes it yet (start.sh isn't updated until Task 5).

- [ ] **Step 4: Commit**

```bash
git add deployed-app-template/start_helper.py
git commit -m "$(cat <<'EOF'
feat(deployed-app): add start_helper.py for testable bootstrap

Extracts the inline bash bootstrap from start.sh into a Python module
so it's directly testable with real Django + SQLite. Implements the
create-if-missing-superuser logic with username-keyed existence check,
non-empty-password gate, and validate_password integration. start.sh
will be wired through to this in a later task.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 3: Refuse-no-password test (red → green)

**Files:**
- Modify: `tests/exporter/test_django_integration.py`

- [ ] **Step 1: Add the failing refuse-no-password test**

Append to `test_django_integration.py`:

```python
def test_start_helper_refuses_when_no_user_and_no_password(deployed_app) -> None:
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
```

- [ ] **Step 2: Run to verify it passes (Task 2's helper already implements this branch)**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_refuses_when_no_user_and_no_password -v
```
Expected: PASS. The helper from Task 2 already returns 1 with the two-path message when password is empty and no user exists.

- [ ] **Step 3: Verify the negative-control: a pre-existing user makes the same call succeed**

This is a sanity check on the order of branches in `main()`. From the test file directory, run a quick sanity test by adding (temporarily, do not commit):

```python
def test_sanity_existing_user_skips_password_check(deployed_app) -> None:
    """If a user pre-exists, the empty-password path is never reached."""
    # First create a user with a strong password
    _run_start_helper(deployed_app, password="correct-horse-battery-staple-9")
    # Then run again with empty password — should skip silently, exit 0
    proc = _run_start_helper(deployed_app, password="")
    assert proc.returncode == 0
```

Run that sanity test, confirm it passes, then **delete it** — Task 5 implements the proper idempotency test.

- [ ] **Step 4: Commit**

```bash
git add tests/exporter/test_django_integration.py
git commit -m "$(cat <<'EOF'
test(exporter): assert start_helper refuses boot when no user and no password

Locks in the fix for the silent-login footgun: instead of running with
an empty auth_user table and confusing operators with Django's generic
"wrong password" error, the stack now refuses to boot and prints the
two recovery paths.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 4: Refuse-bad-password test + tighten min_length (red → green)

**Files:**
- Modify: `tests/exporter/test_django_integration.py`
- Modify: `deployed-app-template/main/settings.py.j2`

- [ ] **Step 1: Add the failing refuse-bad-password test**

```python
def test_start_helper_refuses_password_failing_validate_password(deployed_app) -> None:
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
    # At least one of Django's standard error messages.
    assert any(
        marker in proc.stderr
        for marker in (
            "too short",
            "too common",
            "entirely numeric",
        )
    ), f"None of Django's validator messages appeared:\nstderr={proc.stderr}"
    assert not _superuser_exists(deployed_app, "admin")
```

- [ ] **Step 2: Run the test to see how it currently behaves**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_refuses_password_failing_validate_password -v
```
Expected: PASS. Django's default `MinimumLengthValidator` (min 8) already rejects `12345` (5 chars), and `NumericPasswordValidator` rejects it too. The test should pass with the helper as-is.

(If it fails, the helper isn't catching ValidationError correctly — fix the helper before continuing.)

- [ ] **Step 3: Add a stricter sub-test that catches the spec's "min_length=12" claim**

Append to the same file:

```python
def test_start_helper_rejects_eleven_char_password(deployed_app) -> None:
    """An 11-character password must be rejected — locks in the
    spec's commitment to MinimumLengthValidator(min_length=12).

    Django's default minimum is 8. The spec tightens it to 12 so that
    common placeholder strings ('change-me' = 9 chars,
    'change-me-now' = 13 chars but still trivially guessable; better
    we don't ship them at all) cannot land an admin password.
    """
    proc = _run_start_helper(
        deployed_app, username="admin", password="abcDEF12345"  # 11 chars, mixed
    )
    assert proc.returncode != 0
    assert "too short" in proc.stderr.lower()
    assert not _superuser_exists(deployed_app, "admin")
```

- [ ] **Step 4: Run the new sub-test — it should fail**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_rejects_eleven_char_password -v
```
Expected: FAIL — Django's default min_length is 8, so the 11-char password passes.

- [ ] **Step 5: Tighten `MinimumLengthValidator` in `settings.py.j2`**

Open `deployed-app-template/main/settings.py.j2`, find the `AUTH_PASSWORD_VALIDATORS` block (around line 111), and change:

```python
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
```

to:

```python
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
```

- [ ] **Step 6: Run the sub-test to verify it now passes**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_rejects_eleven_char_password -v
```
Expected: PASS.

- [ ] **Step 7: Run the full suite for regressions**

```bash
pytest tests/exporter/ -v
```
Expected: all pass. The min_length tightening is at the validator level, so it only affects the helper's bootstrap path and admin password-change forms — no test currently sets a password ≤11 chars on the happy path. (Task 1's `correct-horse-battery-staple-9` is 28 chars.)

- [ ] **Step 8: Commit**

```bash
git add tests/exporter/test_django_integration.py deployed-app-template/main/settings.py.j2
git commit -m "$(cat <<'EOF'
feat(deployed-app): tighten min_length to 12 + assert validate_password fires

Replaces the shallow blocklist (change-me / admin / password / empty)
with Django's standard validate_password gate. Tightens
MinimumLengthValidator to 12 so 9-char placeholders like 'change-me'
can no longer land an admin password.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 5: Idempotent restart test (red → green sanity)

**Files:**
- Modify: `tests/exporter/test_django_integration.py`

- [ ] **Step 1: Add the idempotency test covering both superuser and non-superuser pre-existence**

Append to the file:

```python
def test_start_helper_idempotent_when_superuser_exists(deployed_app) -> None:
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
    assert first.returncode == 0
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


def test_start_helper_skips_when_non_superuser_collides_on_username(deployed_app) -> None:
    """A pre-existing non-superuser user with the bootstrap username
    must NOT cause createsuperuser to crash on a unique-constraint
    error — locks in the username-keyed existence check.

    Without this, the helper would skip the existence check (because
    is_superuser is False), then call create_superuser and 500 on
    the unique constraint. Operator sees a confusing error on every
    restart.
    """
    # Pre-create a regular (non-superuser) user with username 'admin'.
    User_setup_proc = subprocess.run(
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
    assert User_setup_proc.returncode == 0, User_setup_proc.stderr

    # Now run the helper. It must skip (exit 0) and NOT promote the
    # existing user to superuser.
    proc = _run_start_helper(
        deployed_app, password="correct-horse-battery-staple-9"
    )
    assert proc.returncode == 0
    assert not _superuser_exists(deployed_app, "admin")  # still non-superuser
```

- [ ] **Step 2: Run both tests**

Run:
```bash
pytest tests/exporter/test_django_integration.py::test_start_helper_idempotent_when_superuser_exists \
       tests/exporter/test_django_integration.py::test_start_helper_skips_when_non_superuser_collides_on_username -v
```
Expected: BOTH PASS. The helper's username-keyed existence check from Task 2 already implements both behaviours.

If either fails, fix the helper:
- If idempotency fails: the helper might be touching the existing user. Re-check that the `objects.filter(username=...).exists()` branch returns 0 *before* any create call.
- If non-superuser collision fails: the existence check might be filtering by `is_superuser=True` instead of by `username`. Fix to filter by username only.

- [ ] **Step 3: Note the fixture-isolation concern**

The `deployed_app` fixture in `test_django_integration.py` is **session-scoped** — Tasks 1–5 all share the same SQLite DB across tests. If tests run alphabetically or in declaration order, prior tests may have created users that bleed into later tests. Confirm the fixture (or a partner `clean_db` fixture in the same module) truncates `auth_user` between tests. If it doesn't, add a per-test cleanup or split the new tests onto their own session-scoped extracted dir.

Read the file's existing `clean_db` fixture (or equivalent) to confirm the cleanup; if absent, add a function-scoped fixture:

```python
@pytest.fixture
def clean_auth_user(deployed_app):
    """Truncate auth_user before each test so cases don't bleed into each other."""
    conn = sqlite3.connect(deployed_app / "db.sqlite3")
    try:
        conn.execute("DELETE FROM auth_user")
        conn.commit()
    finally:
        conn.close()
    yield
```

Then add `clean_auth_user` as a parameter to each new test. If the existing module already has equivalent isolation, skip this step.

- [ ] **Step 4: Re-run the helper tests with isolation in place**

```bash
pytest tests/exporter/test_django_integration.py -v -k start_helper
```
Expected: all 5 helper tests pass independently of execution order. Run with `-p no:randomly` if your environment shuffles tests.

- [ ] **Step 5: Commit**

```bash
git add tests/exporter/test_django_integration.py
git commit -m "$(cat <<'EOF'
test(exporter): assert start_helper is idempotent and handles username collisions

Two regression guards: (1) re-runs with various
DJANGO_SUPERUSER_PASSWORD values must not rotate the existing admin
password; (2) a pre-existing non-superuser user with the bootstrap
username must skip silently rather than crash on createsuperuser's
unique constraint.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 6: Wire `start.sh` to the helper (delete superseded BL4 tests)

**Files:**
- Modify: `deployed-app-template/start.sh`
- Modify: `tests/exporter/test_security_refusals.py`
- Modify: `tests/exporter/test_smoke_django_template.py`

- [ ] **Step 1: Add the start.sh→helper smoke test (failing)**

Open `tests/exporter/test_smoke_django_template.py` and append:

```python
def test_start_sh_invokes_start_helper(deployed_app_dir: Path) -> None:
    """start.sh must invoke start_helper.py — without this, Tasks 1-5
    pass while production silently skips the bootstrap.

    Greps for an explicit `python start_helper.py` call between the
    collectstatic step and the final `exec "$@"`. The exact location
    matters: invoking the helper before migrate is run would mean
    auth_user doesn't exist yet.
    """
    text = (deployed_app_dir / "start.sh").read_text()
    assert "start_helper.py" in text, (
        "start.sh does not invoke start_helper.py; bootstrap will be skipped"
    )
    # Order check: helper must come AFTER migrate, BEFORE exec.
    migrate_idx = text.find("manage.py migrate")
    helper_idx = text.find("start_helper.py")
    exec_idx = text.find('exec "$@"')
    assert -1 < migrate_idx < helper_idx < exec_idx, (
        f"helper invocation in wrong position: "
        f"migrate@{migrate_idx}, helper@{helper_idx}, exec@{exec_idx}"
    )
```

- [ ] **Step 2: Run to verify it fails**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_start_sh_invokes_start_helper -v
```
Expected: FAIL — `start_helper.py` is not yet referenced in `start.sh`.

- [ ] **Step 3: Replace `start.sh`'s inline bootstrap block with a single helper call**

Open `deployed-app-template/start.sh`. Replace lines 25–60 (the entire `if [ "$CREATE_SUPERUSER" = "1" ]; then ... fi` block) with:

```bash
echo "Running bootstrap helper..."
python start_helper.py
```

The full new file should read:

```bash
#!/bin/bash
# Web container entrypoint: wait for Postgres, migrate, collectstatic,
# run the bootstrap helper, then exec the gunicorn (or runserver) command
# passed in via CMD.
set -e

DB_HOST=${DB_HOST:-db}
DB_PORT=${DB_PORT:-5432}
DB_USER=${DB_USER:-postgres}
DB_NAME=${DB_NAME:-app_db}

mkdir -p static media

echo "Waiting for Postgres at ${DB_HOST}:${DB_PORT}..."
until pg_isready -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; do
    sleep 2
done
echo "Postgres ready."

echo "Applying migrations..."
python manage.py migrate --noinput

echo "Collecting static files..."
python manage.py collectstatic --noinput

echo "Running bootstrap helper..."
python start_helper.py

exec "$@"
```

- [ ] **Step 4: Run the smoke test to verify pass**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_start_sh_invokes_start_helper -v
```
Expected: PASS.

- [ ] **Step 5: Delete the superseded BL4 tests**

Open `tests/exporter/test_security_refusals.py`. Remove (delete entirely):

- The `_make_path_stubs` function (lines ~221-252)
- The `_run_start_sh` function (lines ~255-284)
- The `start_sh_env` fixture (lines ~287-303)
- The 5 BL4 tests (lines ~306 onward):
  - `test_start_sh_rejects_change_me_password`
  - `test_start_sh_rejects_admin_password`
  - `test_start_sh_rejects_password_password`
  - `test_start_sh_rejects_empty_password`
  - `test_start_sh_accepts_strong_password`
- The "BL4" section header comment (lines ~216-218)

Update the module docstring (top of file) to remove the BL4 paragraph; the BL3 block stays unchanged.

The new tests in `test_django_integration.py` (Tasks 1, 3, 4, 5) cover the same surface with real Django + SQLite — the bash-stub gymnastics are no longer needed.

- [ ] **Step 6: Add the db env-file shape test (4.1.5)**

In the place where the BL4 section used to live in `test_security_refusals.py`, add a small new section:

```python
# ---------------------------------------------------------------------------
# Container env compartmentalisation — db must NOT inherit app secrets
# ---------------------------------------------------------------------------


def test_db_service_does_not_inherit_app_env_file(extracted_app_dir: Path) -> None:
    """The db service must not inherit docker-api.env — locks in the
    fix for the secret-leak hygiene item.

    Today's docker-compose mounts the entire app env into Postgres,
    which means the db container has SECRET_KEY, PARADIGM_API_KEY,
    AWS keys, etc. visible in its environment. The new contract: db
    sees POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD only, all
    interpolated via compose's ${VAR} syntax.
    """
    import yaml
    compose = yaml.safe_load((extracted_app_dir / "docker-compose.yml").read_text())
    db = compose["services"]["db"]
    assert "env_file" not in db, (
        "db service still has env_file directive; secrets leak into Postgres container"
    )
    env = db.get("environment") or {}
    # Compose accepts environment as either a dict or a list of "KEY=VAL".
    if isinstance(env, list):
        keys = {item.split("=", 1)[0] for item in env}
    else:
        keys = set(env.keys())
    assert keys == {"POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"}, (
        f"db.environment has unexpected keys: {keys}"
    )
```

(`pyyaml` is already a transitive dep via Django/etc; if pytest collects an `ImportError`, add `pytest.importorskip("yaml")` at the top of the test.)

- [ ] **Step 7: Run the new test to confirm it fails**

```bash
pytest tests/exporter/test_security_refusals.py::test_db_service_does_not_inherit_app_env_file -v
```
Expected: FAIL — db service still has `env_file: docker-api.env`. Task 7 fixes that.

- [ ] **Step 8: Verify the suite is otherwise green**

```bash
pytest tests/exporter/ -v
```
Expected: the new `test_db_service_does_not_inherit_app_env_file` is the only failure. The BL4 deletions removed 5 tests; the helper tests in `test_django_integration.py` cover the same behaviour.

- [ ] **Step 9: Commit**

```bash
git add deployed-app-template/start.sh \
        tests/exporter/test_security_refusals.py \
        tests/exporter/test_smoke_django_template.py
git commit -m "$(cat <<'EOF'
refactor(deployed-app): wire start.sh to start_helper.py; replace BL4 tests

start.sh's inline shell bootstrap (the case statement on
DJANGO_SUPERUSER_PASSWORD and the manage.py shell existence check) is
deleted in favour of a single 'python start_helper.py' call. The 5
stub-based BL4 tests are superseded by the helper-targeted tests in
test_django_integration.py (Tasks 1, 3, 4, 5) which exercise the same
behaviour with real Django + SQLite. Adds a smoke test that start.sh
actually invokes the helper at the right point in the boot order, and
the failing-red db-env-file-shape test that Task 7 will turn green.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 7: Drop `env_file` from db service, use `${POSTGRES_*}` interpolation

**Files:**
- Modify: `deployed-app-template/docker-compose.yml.j2`

- [ ] **Step 1: Edit `docker-compose.yml.j2` — db service**

Open the file. Find the `db:` service (around line 2-14). Replace:

```yaml
  db:
    image: postgres:13
    volumes:
      - postgres-data:/var/lib/postgresql/data
    env_file:
      - docker-api.env
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -d {{ workflow_slug }}_db"]
      interval: 10s
      timeout: 5s
      retries: 10
      start_period: 30s
    restart: unless-stopped
```

with:

```yaml
  db:
    image: postgres:13
    volumes:
      - postgres-data:/var/lib/postgresql/data
    environment:
      POSTGRES_DB: ${POSTGRES_DB}
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -d {{ workflow_slug }}_db"]
      interval: 10s
      timeout: 5s
      retries: 10
      start_period: 30s
    restart: unless-stopped
```

- [ ] **Step 2: Run the failing-red test to confirm green**

```bash
pytest tests/exporter/test_security_refusals.py::test_db_service_does_not_inherit_app_env_file -v
```
Expected: PASS.

- [ ] **Step 3: Run the full exporter suite**

```bash
pytest tests/exporter/ -v
```
Expected: all green except possibly the `test_django_check_passes` and friends in `test_smoke_django_template.py` if those tests boot Django in DOCKER mode and now miss POSTGRES_* env. They use JsonEnv (DOCKER unset) — no change needed. Confirm.

- [ ] **Step 4: Commit**

```bash
git add deployed-app-template/docker-compose.yml.j2
git commit -m "$(cat <<'EOF'
fix(deployed-app): stop leaking app secrets into the db container

The db service inherited the full docker-api.env via env_file, exposing
SECRET_KEY, PARADIGM_API_KEY, DJANGO_SUPERUSER_PASSWORD, AWS keys to
Postgres. Replaces env_file with environment: + \${POSTGRES_*}
interpolation. Operator must invoke compose with --env-file
docker-api.env (Task 9 ships a Makefile that wraps this).

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 8: `qworker` depends_on `db: service_healthy`

**Files:**
- Modify: `tests/exporter/test_smoke_django_template.py`
- Modify: `deployed-app-template/docker-compose.yml.j2`

- [ ] **Step 1: Add the failing test**

Append to `test_smoke_django_template.py`:

```python
def test_qworker_depends_on_db_healthy(deployed_app_dir: Path) -> None:
    """qworker must wait on db: service_healthy, not just web: service_started.

    Today's compose graph has qworker booting as soon as web has
    started, but web's start.sh waits on Postgres separately — so
    qworker can race ahead and emit 'relation django_q_ormq does not
    exist' on every cold start. Aligning depends_on conditions makes
    the contract explicit.
    """
    import yaml
    compose = yaml.safe_load((deployed_app_dir / "docker-compose.yml").read_text())
    qworker = compose["services"]["qworker"]
    deps = qworker.get("depends_on")
    assert isinstance(deps, dict), (
        f"qworker.depends_on must be the long-form dict syntax, got: {deps!r}"
    )
    assert deps.get("db", {}).get("condition") == "service_healthy", (
        f"qworker doesn't gate on db healthy: {deps!r}"
    )
    assert deps.get("web", {}).get("condition") == "service_started", (
        f"qworker doesn't gate on web started: {deps!r}"
    )
```

Note: `deployed_app_dir` here is the fixture from `test_smoke_django_template.py` itself. If the fixture isn't yet available in this module, look at how the existing `test_django_check_passes` etc. obtain a rendered tree and follow the same approach.

- [ ] **Step 2: Run to verify it fails**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_qworker_depends_on_db_healthy -v
```
Expected: FAIL — current `depends_on: - web` is the short-form list syntax, not a dict.

- [ ] **Step 3: Edit `docker-compose.yml.j2` — qworker**

Find the `qworker:` service (around line 35-48). Replace:

```yaml
    depends_on:
      - web
```

with:

```yaml
    depends_on:
      db:
        condition: service_healthy
      web:
        condition: service_started
```

- [ ] **Step 4: Run to verify pass**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_qworker_depends_on_db_healthy -v
```
Expected: PASS.

- [ ] **Step 5: Run the full suite**

```bash
pytest tests/exporter/ -v
```

- [ ] **Step 6: Commit**

```bash
git add tests/exporter/test_smoke_django_template.py deployed-app-template/docker-compose.yml.j2
git commit -m "$(cat <<'EOF'
fix(deployed-app): qworker waits on db: service_healthy

Removes the noisy 'relation django_q_ormq does not exist' line on
every cold start. Cosmetic but tightens the compose graph contract.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 9: Gate `SECURE_PROXY_SSL_HEADER` behind an env flag

**Files:**
- Modify: `tests/exporter/test_smoke_django_template.py`
- Modify: `deployed-app-template/main/settings.py.j2`
- Modify: `deployed-app-template/docker-api.env.example.j2`

- [ ] **Step 1: Add the failing test**

Append to `test_smoke_django_template.py`:

```python
def test_secure_proxy_ssl_header_gated_by_env(deployed_app_dir: Path) -> None:
    """SECURE_PROXY_SSL_HEADER must only be set when
    TRUST_PROXY_SSL_HEADER=1 — locks in the fix for the spoofed-https
    footgun.

    With TRUST_PROXY_SSL_HEADER=0 (default), Django doesn't trust the
    X-Forwarded-Proto header, so an attacker who reaches port 80
    directly can't spoof HTTPS-only protections.
    """
    # Default off
    proc = _run_settings_with_env(
        deployed_app_dir,
        env_json={"debug": True, "secret_key": "dev"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "no_header" in proc.stdout, (
        f"SECURE_PROXY_SSL_HEADER set with TRUST_PROXY_SSL_HEADER=0:\n"
        f"stdout={proc.stdout}"
    )

    # Explicitly on
    proc = _run_settings_with_env(
        deployed_app_dir,
        env_json={
            "debug": True,
            "secret_key": "dev",
            "trust_proxy_ssl_header": True,
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "HTTP_X_FORWARDED_PROTO,https" in proc.stdout
```

Add the `_run_settings_with_env` helper at the top of the module if it isn't already there (model on `_import_settings` from `test_security_refusals.py`):

```python
import json


def _run_settings_with_env(extracted: Path, *, env_json: dict) -> subprocess.CompletedProcess:
    """Probe SECURE_PROXY_SSL_HEADER via a subprocess that imports
    main.settings under a custom .env.json.

    Print 'no_header' if the attribute is missing, else its value.
    """
    (extracted / ".env.json").write_text(json.dumps(env_json))
    proc_env = os.environ.copy()
    proc_env["PYTHONPATH"] = str(extracted)
    proc_env.setdefault("DJANGO_SETTINGS_MODULE", "main.settings")
    proc_env.pop("DOCKER", None)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import main.settings as s; "
            "v = getattr(s, 'SECURE_PROXY_SSL_HEADER', None); "
            "print('no_header' if v is None else ','.join(v))",
        ],
        cwd=str(extracted),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )
```

- [ ] **Step 2: Run to verify it fails**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_secure_proxy_ssl_header_gated_by_env -v
```
Expected: FAIL — `SECURE_PROXY_SSL_HEADER` is currently always set.

- [ ] **Step 3: Edit `settings.py.j2` — gate the assignment**

Replace line 37 (`SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")`) with:

```python
# Only trust the X-Forwarded-Proto header when running behind a real
# terminating TLS proxy (load balancer, sidecar). With this off, an
# attacker who reaches port 80 directly cannot spoof HTTPS-only
# protections like CSRF or secure-cookie checks.
if env.get("trust_proxy_ssl_header", False, env.BOOL):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
```

- [ ] **Step 4: Edit `docker-api.env.example.j2` — add the env var**

Add after line 11 (`CSRF_TRUSTED_ORIGINS=...`):

```
# Set to 1 ONLY when this stack runs behind a real terminating TLS proxy
# (load balancer, sidecar). Leave 0 if you expose port 80 directly or
# aren't sure — see README.
TRUST_PROXY_SSL_HEADER=0
```

- [ ] **Step 5: Run to verify pass**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_secure_proxy_ssl_header_gated_by_env -v
```
Expected: PASS.

- [ ] **Step 6: Run the full suite**

```bash
pytest tests/exporter/ -v
```
Expected: green. The existing BL3 tests already exercise the .env.json path so removing the unconditional header assignment shouldn't perturb them.

- [ ] **Step 7: Commit**

```bash
git add tests/exporter/test_smoke_django_template.py \
        deployed-app-template/main/settings.py.j2 \
        deployed-app-template/docker-api.env.example.j2
git commit -m "$(cat <<'EOF'
fix(deployed-app): gate SECURE_PROXY_SSL_HEADER behind TRUST_PROXY_SSL_HEADER

Default off so a stack with port 80 directly exposed cannot have its
HTTPS-only protections spoofed via X-Forwarded-Proto. Operators behind
a real terminating proxy opt in via the new env var.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 10: Drop `CREATE_SUPERUSER` from the env example, comment cleanup

**Files:**
- Modify: `deployed-app-template/docker-api.env.example.j2`

- [ ] **Step 1: Edit `docker-api.env.example.j2`**

Find the superuser block (lines 33-39). Replace:

```
# Initial superuser. Set CREATE_SUPERUSER=1 + a strong password the first
# time you boot, then set CREATE_SUPERUSER=0. start.sh refuses to create a
# superuser with an empty or placeholder password.
CREATE_SUPERUSER=0
DJANGO_SUPERUSER_USERNAME=admin
DJANGO_SUPERUSER_EMAIL={{ default_admin_email }}
DJANGO_SUPERUSER_PASSWORD=
```

with:

```
# Initial superuser. Set DJANGO_SUPERUSER_PASSWORD before the first
# `make up`. Django's password validators are enforced (min 12 chars,
# common-password / numeric / user-attribute checks). Restarts are
# idempotent: once the user exists, this value is ignored — leave it
# set or clear it from the env file as you prefer.
DJANGO_SUPERUSER_USERNAME=admin
DJANGO_SUPERUSER_EMAIL={{ default_admin_email }}
DJANGO_SUPERUSER_PASSWORD=
```

- [ ] **Step 2: Run the suite to confirm no regression**

```bash
pytest tests/exporter/ -v
```
Expected: green. The change is informational; behaviour comes from `start_helper.py` (Task 2) which doesn't read `CREATE_SUPERUSER` at all.

- [ ] **Step 3: Commit**

```bash
git add deployed-app-template/docker-api.env.example.j2
git commit -m "$(cat <<'EOF'
chore(deployed-app): drop CREATE_SUPERUSER toggle from env example

start_helper.py is now create-if-missing unconditionally, so the
toggle dance is gone. Operators set DJANGO_SUPERUSER_PASSWORD before
first boot; subsequent restarts are idempotent.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 11: Add the `Makefile`

**Files:**
- Create: `deployed-app-template/Makefile`
- Modify: `tests/exporter/test_smoke_django_template.py`

- [ ] **Step 1: Add the failing smoke test**

Append to `test_smoke_django_template.py`:

```python
def test_makefile_in_rendered_tarball(deployed_app_dir: Path) -> None:
    """The rendered tree must contain a top-level Makefile that wraps
    docker compose --env-file docker-api.env.

    The Makefile is what lets operators type `make up` instead of
    memorising the --env-file flag (required since Task 7 dropped
    env_file from the db service in favour of \${POSTGRES_*}
    interpolation).
    """
    makefile = deployed_app_dir / "Makefile"
    assert makefile.exists(), "Makefile missing from rendered tree"
    text = makefile.read_text()
    for target in ("up:", "down:", "logs:", "build:", "ps:"):
        assert target in text, f"Makefile missing target: {target.rstrip(':')}"
    assert "--env-file docker-api.env" in text, (
        "Makefile doesn't pass --env-file; ${POSTGRES_*} won't interpolate"
    )
```

- [ ] **Step 2: Run to verify it fails**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_makefile_in_rendered_tarball -v
```
Expected: FAIL — file doesn't exist.

- [ ] **Step 3: Create `deployed-app-template/Makefile`**

Note: **no `.j2` suffix.** Templater copies it byte-for-byte. Content is workflow-agnostic.

```makefile
# Convenience wrapper around docker compose so operators don't have to
# memorise the --env-file flag. POSTGRES_* live in docker-api.env and
# are interpolated by compose into the db service's environment.

.PHONY: up down logs build ps

up:
	docker compose --env-file docker-api.env up --build

down:
	docker compose --env-file docker-api.env down

logs:
	docker compose --env-file docker-api.env logs -f

build:
	docker compose --env-file docker-api.env build

ps:
	docker compose --env-file docker-api.env ps
```

**Important:** Use literal TAB characters at the start of each recipe line (Makefile syntax requires it). Confirm by running `cat -A deployed-app-template/Makefile | head -20` — recipe lines should start with `^I` (tab), not spaces.

- [ ] **Step 4: Run the test to verify pass**

```bash
pytest tests/exporter/test_smoke_django_template.py::test_makefile_in_rendered_tarball -v
```
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add deployed-app-template/Makefile tests/exporter/test_smoke_django_template.py
git commit -m "$(cat <<'EOF'
feat(deployed-app): add Makefile wrapping docker compose --env-file

Lets operators type 'make up' instead of memorising the --env-file
flag (required since the db service moved to \${POSTGRES_*}
interpolation). Targets: up / down / logs / build / ps.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 12: Update `README.md.j2`

**Files:**
- Modify: `deployed-app-template/README.md.j2`

- [ ] **Step 1: Read the current Docker section**

Open `deployed-app-template/README.md.j2` and locate the `## Run with Docker (prod-ish)` section (around line 32) and the bootstrap paragraph (around line 59).

- [ ] **Step 2: Replace the Docker quick-start block**

Replace lines 34-39:

```
```bash
cp docker-api.env.example docker-api.env
$EDITOR docker-api.env   # required: SECRET_KEY, POSTGRES_PASSWORD, DB_PASSWORD, PARADIGM_API_KEY

docker compose up --build
```
```

with:

```
```bash
cp docker-api.env.example docker-api.env
$EDITOR docker-api.env   # required: SECRET_KEY, POSTGRES_PASSWORD, DB_PASSWORD,
                         # DJANGO_SUPERUSER_PASSWORD, PARADIGM_API_KEY

make up
```
```

- [ ] **Step 3: Replace the proxy-header warning paragraph**

Replace lines 47-50 (the `nginx.prod.conf listens on plain HTTP only` paragraph):

```
`nginx.prod.conf` listens on plain HTTP only — terminate TLS upstream
(load balancer / sidecar). Do NOT expose port 80 directly to the
internet; `SECURE_PROXY_SSL_HEADER` blindly trusts `X-Forwarded-Proto`,
which an attacker can spoof when nginx is reachable directly.
```

with:

```
`nginx.prod.conf` listens on plain HTTP only — terminate TLS upstream
(load balancer / sidecar). If you front this stack with a real
terminating TLS proxy, set `TRUST_PROXY_SSL_HEADER=1` in
`docker-api.env`; leave it `0` (the default) otherwise. Without that
flag Django will not trust `X-Forwarded-Proto`, so secure-cookie and
CSRF checks remain HTTP-strict — safe by default even if port 80 is
exposed directly.
```

- [ ] **Step 4: Replace the bootstrap-superuser paragraph**

Replace lines 59-63:

```
To bootstrap the first admin from env vars set `CREATE_SUPERUSER=1` in
`docker-api.env` along with a non-placeholder `DJANGO_SUPERUSER_PASSWORD`
and start the stack once; then set it back to `0`. `start.sh` refuses
to create a superuser with an empty or obvious-placeholder password
(`change-me`, `admin`, `password`, …).
```

with:

```
Set `DJANGO_SUPERUSER_PASSWORD` before the first `make up`. The stack
refuses to boot until either the password is set (and passes Django's
validators: min 12 chars, common-password / numeric / user-attribute
checks) or a superuser already exists. Subsequent restarts are
idempotent — once the user exists, this value is ignored.
```

- [ ] **Step 5: Run the full suite for regressions**

```bash
pytest tests/exporter/ -v
```
Expected: green. README is descriptive; no test asserts its content.

- [ ] **Step 6: Commit**

```bash
git add deployed-app-template/README.md.j2
git commit -m "$(cat <<'EOF'
docs(deployed-app): rewrite Docker section for the simpler bootstrap

Three doc changes matching the behavioural changes in earlier tasks:
- 'docker compose up --build' becomes 'make up'
- proxy-header warning explains the new TRUST_PROXY_SSL_HEADER opt-in
- superuser bootstrap drops the CREATE_SUPERUSER toggle dance

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 13: Playwright happy-path test

**Files:**
- Create: `tests/browser/test_deployed_app_login.py`

- [ ] **Step 1: Sketch what the test must do**

The Playwright test must:
1. Render the deployed-app tarball, extract to a tmp dir.
2. Drop a dev `.env.json` so settings.py boots in DEBUG mode without a real SECRET_KEY.
3. Run `manage.py migrate --run-syncdb` against an in-tree SQLite DB.
4. Invoke `python start_helper.py` with a strong `DJANGO_SUPERUSER_PASSWORD` to create the admin.
5. Spawn `python manage.py runserver 127.0.0.1:<free port>` as a subprocess.
6. Wait for the server to respond.
7. Open a Chromium page, navigate to `/`, follow the redirect to `/accounts/login/`.
8. Fill the username and password fields, submit.
9. Assert the post-login page returns 200 and is not the login page.
10. Tear down: terminate runserver, clean up tmp.

- [ ] **Step 2: Create `tests/browser/test_deployed_app_login.py`**

```python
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
# pytest collects conftest from any parent dir; we add an explicit import to
# satisfy linters and make the dependency obvious.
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
```

- [ ] **Step 3: Run the test**

```bash
pytest tests/browser/test_deployed_app_login.py -v
```
Expected: PASS in ~5–10s. If Chromium isn't installed:
```bash
playwright install chromium
```

If the test fails on element selectors (the login form fields), inspect Django's default login template — `templates/registration/login.html` — and adjust the selectors. The deployed-app template uses Django's built-in `LoginView`, so the field names are `username` and `password` by Django's convention.

- [ ] **Step 4: Commit**

```bash
git add tests/browser/test_deployed_app_login.py
git commit -m "$(cat <<'EOF'
test(browser): assert deployed-app first-boot login works on first try

End-to-end Playwright test that closes the loop on the
simpler-onboarding spec: a fresh exporter render plus a single strong
password in the env file lands on a working login screen, and the
credentials work without a second restart. Uses runserver rather than
the full Docker stack — see spec section 4.3 for why.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 14: Final verification

**Files:** none modified.

- [ ] **Step 1: Run the full exporter + browser test suites**

```bash
pytest tests/exporter/ tests/browser/test_deployed_app_login.py -v
```
Expected: all green. Spec acceptance criteria covered:
- Test 1, 3, 4 (refuse-no-pass, happy create, idempotent restart) — `test_django_integration.py`
- Test 2 (refuse-bad-pass + min_length=12) — `test_django_integration.py`
- Test 5 (db env-file shape) — `test_security_refusals.py`
- Test 6 (proxy header gated) — `test_smoke_django_template.py`
- Test 7 (qworker depends_on db healthy) — `test_smoke_django_template.py`
- Test 8 (start.sh invokes helper) — `test_smoke_django_template.py`
- Test 9 (Makefile present) — `test_smoke_django_template.py`
- Test 10 (Playwright first-boot login) — `tests/browser/test_deployed_app_login.py`

- [ ] **Step 2: Run lint**

```bash
ruff check api/ tests/
```
Expected: no new violations. The CI lane (`lint` job in `.gitlab-ci.yml`) gates on this.

- [ ] **Step 3: Run the full repo test suite to catch any unrelated regressions**

```bash
pytest -m unit
```
Expected: green.

- [ ] **Step 4: Inspect the rendered tarball manually**

```bash
python -c "
from api.exporter import build_deployed_app_tarball
import io, json, tarfile
from pathlib import Path
import textwrap

# Minimal saved-workflow record (mirrors tests/exporter/conftest.py)
import os, sys; sys.path.insert(0, 'tests/exporter')
from conftest import _make_cell  # type: ignore

from api.workflow.models import WorkflowPlan
plan = WorkflowPlan(workflow_id='wf', cells=[_make_cell(1)])
record = {
    'id': '00000000-0000-0000-0000-000000000abc',
    'user_id': None,
    'name': 'Manual smoke',
    'description': 'manual',
    'plan': plan.to_dict(),
    'cells': [c.to_dict() for c in plan.cells],
    'attached_files': [],
    'last_run_at': None,
    'created_at': '2026-05-07T00:00:00+00:00',
    'updated_at': '2026-05-07T00:00:00+00:00',
}

_, buf = build_deployed_app_tarball(record)
buf.seek(0)
with tarfile.open(fileobj=buf, mode='r:gz') as tar:
    for m in tar.getmembers():
        print(m.name)
" | grep -E "(start_helper.py|Makefile|docker-compose.yml|docker-api.env)" | sort
```
Expected output (paths prefixed by the workflow slug):
```
manual-smoke/Makefile
manual-smoke/docker-api.env.example
manual-smoke/docker-compose-dev.yml
manual-smoke/docker-compose.yml
manual-smoke/start_helper.py
```

If `Makefile` or `start_helper.py` are missing, the templater isn't picking them up — investigate.

- [ ] **Step 5: Push the branch and open a merge request (if requested by the user)**

Only if the user asks. The plan does not auto-push.

```bash
git push -u origin feat/simpler-deployment-onboarding
gh pr create --title "feat(deployed-app): simpler onboarding + env hygiene" --body "..."
```

---

## Self-review

**Spec coverage:** every numbered audit item (1.1, 1.2, 2.1, 2.2, 2.3, 2.4) maps to at least one task; every spec test (4.1.1–4.1.8 + 4.2.1) maps to at least one task. The `start_helper.py` extraction (spec section 4.1.2 design choice) is implemented in Tasks 1–5. The Makefile (spec section 2 design choice) is implemented in Task 11.

**Placeholder scan:** none — every step has explicit code, exact file paths, exact commands, and expected outputs.

**Type consistency:** the helper exports `main()` returning `int` and is invoked via `sys.exit(main())`; the test's `_run_start_helper` invokes it via `subprocess.run([sys.executable, "start_helper.py"])`. Tests reference `_superuser_exists(deployed_app, "admin")` consistently. The `bootstrapped_app` fixture in Task 13 reuses the same env-var contract (`DJANGO_SUPERUSER_USERNAME`/`EMAIL`/`PASSWORD`) the helper reads.

**Spec deviation noted:** spec section 4.1 places tests 1.1 (`test_start_helper_refuses_when_no_user_and_no_password`) and 1.2 (`test_start_helper_refuses_password_failing_validate_password`) in `test_security_refusals.py`. They need real Django + SQLite to invoke `validate_password` and inspect `auth_user`, so the plan places them in `test_django_integration.py` alongside the other Django-integration tests. The `test_security_refusals.py` module retains BL3 (SECRET_KEY refusals) plus the new test 5 (db env-file shape).
