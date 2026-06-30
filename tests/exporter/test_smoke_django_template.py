"""Tier-1 smoke test: extract the tarball and verify Django can boot it.

Acceptance criteria from the issue:

  - tarball extracts cleanly
  - ``python manage.py check`` passes
  - ``python manage.py migrate --run-syncdb`` against SQLite succeeds
  - ``from workflow_package import combined`` imports without error

Skips itself when Django isn't installed in the test environment so
backend-only contributors can still run the rest of ``pytest``. The
test does NOT call ``pip install -r requirements.txt`` — installing
the deployed app's deps inside the test process would risk version
collisions with the workflowbuilder's own deps. The deps install step
is verified manually by `make smoke-export`; this test verifies
everything that runs *after* the install.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

django = pytest.importorskip("django", reason="Django not installed in this env")

from api.exporter import build_deployed_app_tarball  # noqa: E402


def _extract(buf: io.BytesIO, dest: Path) -> Path:
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        tar.extractall(dest)
    return next(p for p in dest.iterdir() if p.is_dir())


@pytest.fixture
def deployed_app_dir(tmp_path: Path, saved_workflow_record) -> Path:
    _, buf = build_deployed_app_tarball(saved_workflow_record)
    extracted = _extract(buf, tmp_path / "extracted")
    # The exported app refuses to boot in non-DEBUG mode without a real
    # SECRET_KEY. Drop a dev env file so manage.py check / migrate exercise
    # the DEBUG=True path that JsonEnv would read in local dev.
    (extracted / ".env.json").write_text(
        '{"debug": true, "secret_key": "smoke-test-only-not-secret"}'
    )
    return extracted


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a subprocess with the deployed-app's directory on PYTHONPATH."""
    env = os.environ.copy()
    # The workflowbuilder repo on PYTHONPATH would shadow the deployed
    # app's ``main`` package. Strip it so we exercise the deployed app
    # in isolation, the way a customer would.
    env["PYTHONPATH"] = str(cwd)
    env.setdefault("DJANGO_SETTINGS_MODULE", "main.settings")
    # Force JsonEnv path (DOCKER unset) -> falls back to defaults when
    # no .env.json is present, which is exactly what we want here.
    env.pop("DOCKER", None)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_settings_with_env(
    extracted: Path, *, env_json: dict
) -> subprocess.CompletedProcess:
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


def test_workflow_package_imports(deployed_app_dir: Path) -> None:
    """``from workflow_package import combined`` must work in isolation.

    We import via subprocess so the workflowbuilder's already-loaded
    ``paradigm_client`` module doesn't shadow the vendored copy.
    """
    proc = _run(
        [
            sys.executable,
            "-c",
            "from workflow_package import combined; "
            "assert hasattr(combined, 'execute_workflow')",
        ],
        deployed_app_dir,
    )
    assert proc.returncode == 0, (
        f"workflow_package import failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )


def test_django_check_passes(deployed_app_dir: Path) -> None:
    proc = _run([sys.executable, "manage.py", "check"], deployed_app_dir)
    assert proc.returncode == 0, (
        f"manage.py check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )


def test_django_migrate_against_sqlite(deployed_app_dir: Path) -> None:
    """SQLite is the local-dev default; verify migrations apply cleanly."""
    proc = _run(
        [sys.executable, "manage.py", "migrate", "--run-syncdb", "--noinput"],
        deployed_app_dir,
    )
    assert proc.returncode == 0, (
        f"manage.py migrate failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert (deployed_app_dir / "db.sqlite3").exists()


def test_bootstrap_sh_invokes_start_helper(deployed_app_dir: Path) -> None:
    """bootstrap.sh must run migrate, then start_helper.py, in that order.

    The web-init compose service runs bootstrap.sh as a one-shot init —
    without an explicit start_helper.py call between `manage.py migrate`
    and the end of the script, the superuser is never created and login
    silently fails on first boot. start.sh (the web service entrypoint)
    no longer runs migrations; that responsibility moved to bootstrap.sh
    when we split bootstrap off into web-init to kill the crash-loop on
    bad passwords.
    """
    text = (deployed_app_dir / "bootstrap.sh").read_text()
    # Match the *invocation* (`python start_helper.py`), not just any
    # mention of the filename — the header comment legitimately names
    # the helper. Same reasoning for `python manage.py migrate`.
    assert "python start_helper.py" in text, (
        "bootstrap.sh does not invoke start_helper.py; bootstrap will be skipped"
    )
    migrate_idx = text.find("python manage.py migrate")
    helper_idx = text.find("python start_helper.py")
    assert -1 < migrate_idx < helper_idx, (
        f"helper invocation in wrong position: "
        f"migrate@{migrate_idx}, helper@{helper_idx}"
    )


def test_start_sh_does_not_run_bootstrap(deployed_app_dir: Path) -> None:
    """start.sh (web entrypoint) must NOT run migrate or start_helper.

    Those moved to bootstrap.sh / web-init. Running them again from
    start.sh would re-execute on every web restart — defeating the
    "bootstrap runs once, restart-policy=no" guarantee that kills the
    bad-password crash loop. A regression that re-adds migrate/helper
    here would silently undo the loop fix.
    """
    text = (deployed_app_dir / "start.sh").read_text()
    # Match the *invocation*, not any mention — comments legitimately
    # name these for context (start.sh documents that bootstrap has
    # already happened in web-init).
    assert "python manage.py migrate" not in text, (
        "start.sh still runs migrations — they belong in bootstrap.sh "
        "(web-init service) so the web container restart policy doesn't "
        "re-trigger them on every crash."
    )
    assert "python start_helper.py" not in text, (
        "start.sh still invokes start_helper.py — it belongs in "
        "bootstrap.sh so a bad-password failure doesn't crash-loop the "
        "web container under restart: unless-stopped."
    )
    # Sanity: start.sh must still exec the CMD, otherwise gunicorn never runs.
    assert 'exec "$@"' in text, "start.sh no longer execs the CMD"


def test_web_init_service_one_shot_with_no_restart(deployed_app_dir: Path) -> None:
    """The web-init service must be one-shot with `restart: "no"`.

    The whole point of splitting bootstrap into its own service is so
    that a failed superuser bootstrap (e.g. invalid
    DJANGO_SUPERUSER_PASSWORD) exits once and stays exited, instead of
    looping under `restart: unless-stopped` until the operator notices.
    Removing the restart-policy override would re-introduce the crash
    loop.
    """
    import yaml

    compose = yaml.safe_load((deployed_app_dir / "docker-compose.yml").read_text())
    services = compose["services"]
    assert "web-init" in services, (
        "compose is missing the web-init service; bootstrap will run "
        "inside the web service under restart: unless-stopped, "
        "re-creating the bad-password crash loop"
    )
    init = services["web-init"]
    # `restart: "no"` is what stops the loop. Compose parses unquoted
    # `no` as the boolean False, so accept both forms.
    assert init.get("restart") in ("no", False), (
        f'web-init.restart must be "no" (one-shot); got: {init.get("restart")!r}'
    )
    assert "bootstrap.sh" in str(init.get("command", "")), (
        f"web-init must run bootstrap.sh; got command: {init.get('command')!r}"
    )
    deps = init.get("depends_on") or {}
    assert deps.get("db", {}).get("condition") == "service_healthy", (
        f"web-init must wait for db: service_healthy; got: {deps!r}"
    )


def test_web_depends_on_web_init_completed(deployed_app_dir: Path) -> None:
    """web must gate on web-init: service_completed_successfully.

    This is the dependency that keeps web from starting (and looping)
    when bootstrap fails. Drop the dependency and the loop comes back
    on bad passwords.
    """
    import yaml

    compose = yaml.safe_load((deployed_app_dir / "docker-compose.yml").read_text())
    web = compose["services"]["web"]
    deps = web.get("depends_on") or {}
    web_init_dep = deps.get("web-init") or {}
    assert web_init_dep.get("condition") == "service_completed_successfully", (
        f"web doesn't gate on web-init completed: {deps!r}; "
        "without this, web tries to start even when bootstrap failed"
    )


def test_qworker_depends_on_db_and_web_init(deployed_app_dir: Path) -> None:
    """qworker must wait on db: service_healthy AND web-init: service_completed_successfully.

    qworker was originally gated on web: service_started, which only
    guaranteed migrations were running, not finished — so the worker
    could start before django_q_ormq existed. Now that migrations run
    in web-init (one-shot, gated by service_completed_successfully),
    qworker can depend on that directly and close the race window for
    real.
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
    assert (
        deps.get("web-init", {}).get("condition") == "service_completed_successfully"
    ), (
        f"qworker doesn't gate on web-init completed: {deps!r}; "
        "without this, the qworker can start before migrations finish "
        "and crash on missing django_q_ormq"
    )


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


def test_makefile_in_rendered_tarball(deployed_app_dir: Path) -> None:
    """The rendered tree must contain a top-level Makefile that wraps
    docker compose --env-file docker-api.env.

    The Makefile is what lets operators type `make up` instead of
    memorising the --env-file flag (required since Task 7 dropped
    env_file from the db service in favour of ${POSTGRES_*}
    interpolation). `up` must depend on `validate-env` so the host-side
    preflight runs before docker is invoked — that's the fast outer
    layer of the bad-password fix.
    """
    makefile = deployed_app_dir / "Makefile"
    assert makefile.exists(), "Makefile missing from rendered tree"
    text = makefile.read_text()
    for target in ("up:", "down:", "logs:", "build:", "ps:", "validate-env:"):
        assert target in text, f"Makefile missing target: {target.rstrip(':')}"
    assert "--env-file docker-api.env" in text, (
        "Makefile doesn't pass --env-file; ${POSTGRES_*} won't interpolate"
    )
    # `up: validate-env` makes the preflight a hard prerequisite. Without
    # this dependency, `make up` skips the host-side checks entirely and
    # the only feedback the operator gets is from the slower web-init
    # container — re-introducing the slow-feedback half of the bug.
    assert "up: validate-env" in text, (
        "Makefile `up` target does not depend on `validate-env`; the "
        "host-side password preflight will be silently skipped"
    )


def test_dockerfile_sets_django_settings_module(deployed_app_dir: Path) -> None:
    """Dockerfile must export DJANGO_SETTINGS_MODULE so start_helper.py
    boots — without this, the web container restart-loops on every
    deploy because start.sh runs the helper after migrate/collectstatic
    and the helper does its own ``django.setup()`` with no settings
    module configured.
    """
    text = (deployed_app_dir / "Dockerfile").read_text()
    assert "DJANGO_SETTINGS_MODULE=main.settings" in text, (
        "Dockerfile does not set DJANGO_SETTINGS_MODULE; start_helper.py "
        "will crash with ImproperlyConfigured on every container boot"
    )


def test_requirements_pins_pydantic(deployed_app_dir: Path) -> None:
    """requirements.txt must declare pydantic — the vendored reporting
    payload module imports BaseModel/Field from pydantic, and without
    the pin Download Report (pdf|docx) returns 500 with
    ModuleNotFoundError. Reportlab and python-docx are not enough.
    """
    text = (deployed_app_dir / "requirements.txt").read_text()
    assert "pydantic" in text, (
        "requirements.txt does not pin pydantic; the report endpoint "
        "will raise ModuleNotFoundError at request time"
    )


def test_settings_bridges_paradigm_url_to_base_url(deployed_app_dir: Path) -> None:
    """settings.py must export PARADIGM_URL into os.environ as
    PARADIGM_BASE_URL — the vendored combined.py reads PARADIGM_BASE_URL
    at import time, while runs/tasks.py reads settings.PARADIGM_URL.
    Without the bridge, a staging/on-prem PARADIGM_URL is honoured by
    uploads but ignored by per-cell calls, so the two hit different
    hosts.
    """
    text = (deployed_app_dir / "main" / "settings.py").read_text()
    # The bridge must use the same setdefault pattern as the existing
    # PARADIGM_API_KEY / PARADIGM_WORKSPACE_ID bridges below it, so a
    # caller-set env var still wins.
    assert 'os.environ.setdefault("PARADIGM_BASE_URL"' in text, (
        "settings.py does not bridge PARADIGM_URL into PARADIGM_BASE_URL; "
        "combined.py will hit the hardcoded prod URL even when "
        "PARADIGM_URL points elsewhere"
    )


def test_runs_migrations_no_pending_changes(deployed_app_dir: Path) -> None:
    """``makemigrations --check --dry-run`` must report a clean tree.

    Locks in the fix for the boot-time 'models have changes not yet
    reflected in a migration' warning. Without the 0002_* migration,
    every boot logs the warning and the next ``makemigrations`` run
    produces a churn migration that drifts from the template.
    """
    proc = _run(
        [sys.executable, "manage.py", "makemigrations", "--check", "--dry-run"],
        deployed_app_dir,
    )
    assert proc.returncode == 0, (
        f"makemigrations reports drift in the deployed-app template:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )


# ---------------------------------------------------------------------------
# Host-side env-file preflight (validate-env.sh)
# ---------------------------------------------------------------------------
#
# validate-env.sh runs on the operator's host before docker compose is
# even invoked, so it catches the most common DJANGO_SUPERUSER_PASSWORD
# footguns (empty/short/all-numeric) in ~1s instead of waiting on a
# docker build + Postgres warmup + migrate cycle. The web-init
# container still runs Django's full validate_password as a backstop —
# these tests pin down what the outer layer is responsible for.


_STRONG_PASSWORD = "correct-horse-battery-staple-9"


def _write_env_file(dir: Path, overrides: dict[str, str]) -> Path:
    """Write a docker-api.env into ``dir`` with sane defaults + overrides.

    Defaults are chosen to make a passing preflight the easy case so a
    test that wants to exercise a specific failure only has to override
    the one variable under test.
    """
    base = {
        "SECRET_KEY": "any-non-empty-value",
        "POSTGRES_PASSWORD": "postgres-pw",
        "DB_PASSWORD": "db-pw",
        "PARADIGM_API_KEY": "para-key",
        "DJANGO_SUPERUSER_PASSWORD": _STRONG_PASSWORD,
    }
    base.update(overrides)
    env_path = dir / "docker-api.env"
    env_path.write_text("\n".join(f"{k}={v}" for k, v in base.items()) + "\n")
    return env_path


def _run_validate_env(
    deployed_app_dir: Path, env_file: str = "docker-api.env"
) -> subprocess.CompletedProcess:
    """Invoke validate-env.sh under bash with the given env-file arg."""
    return subprocess.run(
        ["bash", "./validate-env.sh", env_file],
        cwd=str(deployed_app_dir),
        capture_output=True,
        text=True,
        check=False,
    )


def test_validate_env_script_present_and_executable(deployed_app_dir: Path) -> None:
    """validate-env.sh must ship in the tarball with the executable bit set.

    The Makefile's ``up`` target invokes ``./validate-env.sh`` directly,
    so a missing executable bit silently breaks the host-side preflight
    on Linux/macOS and leaves the slow docker-side path as the only
    feedback channel.
    """
    script = deployed_app_dir / "validate-env.sh"
    assert script.exists(), "validate-env.sh missing from rendered tree"
    mode = script.stat().st_mode
    assert mode & 0o111, (
        f"validate-env.sh is not executable (mode={oct(mode)}); "
        "Makefile invocation './validate-env.sh' will fail"
    )


def test_validate_env_accepts_strong_password(
    deployed_app_dir: Path, tmp_path: Path
) -> None:
    """A complete env file with a strong password must pass the preflight.

    Without this happy-path control, a regression that always errors
    would be indistinguishable from one that correctly enforces the
    checks below.
    """
    _write_env_file(deployed_app_dir, {})
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode == 0, (
        f"preflight rejected a valid env file:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )


def test_validate_env_rejects_missing_file(deployed_app_dir: Path) -> None:
    """If docker-api.env is missing, the preflight must exit non-zero
    with an actionable copy-the-example message — locks in the
    first-time-operator footgun where ``make up`` would otherwise
    proceed to a confusing docker error about empty interpolations.
    """
    # Make sure no docker-api.env exists in the rendered tree.
    env_file = deployed_app_dir / "docker-api.env"
    if env_file.exists():
        env_file.unlink()
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "docker-api.env" in combined
    assert "docker-api.env.example" in combined, (
        f"missing-file error doesn't point at the example file:\n{combined}"
    )


def test_validate_env_rejects_empty_password(deployed_app_dir: Path) -> None:
    """Empty DJANGO_SUPERUSER_PASSWORD must fail the preflight with a
    password-specific recovery message — without this, the operator
    waits ~30s for web-init to print the same error.
    """
    _write_env_file(deployed_app_dir, {"DJANGO_SUPERUSER_PASSWORD": ""})
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "DJANGO_SUPERUSER_PASSWORD" in combined
    assert "empty" in combined.lower()


def test_validate_env_rejects_short_password(deployed_app_dir: Path) -> None:
    """An 11-character DJANGO_SUPERUSER_PASSWORD must be rejected — mirrors
    Django's MinimumLengthValidator(12). Without this, the operator
    only learns about the length floor after watching docker spin up.
    """
    _write_env_file(deployed_app_dir, {"DJANGO_SUPERUSER_PASSWORD": "abcDEF12345"})
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "too short" in combined.lower()
    assert "12" in combined, (
        f"short-password error doesn't surface the 12-char floor:\n{combined}"
    )


def test_validate_env_rejects_numeric_password(deployed_app_dir: Path) -> None:
    """An all-numeric DJANGO_SUPERUSER_PASSWORD must be rejected — mirrors
    Django's NumericPasswordValidator. ``123456789012`` clears the
    12-char minimum on purpose so this test only fires on the numeric
    check, not the length check.
    """
    _write_env_file(deployed_app_dir, {"DJANGO_SUPERUSER_PASSWORD": "123456789012"})
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "numeric" in combined.lower(), (
        f"numeric-password error doesn't mention numeric:\n{combined}"
    )


def test_validate_env_rejects_missing_required_var(deployed_app_dir: Path) -> None:
    """An empty SECRET_KEY (or any required non-password var) must be
    rejected. Without this, the operator only finds out that
    settings.py refuses to boot after docker spins up the web-init
    container — and the error there is about a placeholder string,
    not about an unset env var.
    """
    _write_env_file(deployed_app_dir, {"SECRET_KEY": ""})
    proc = _run_validate_env(deployed_app_dir)
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "SECRET_KEY" in combined


def test_validate_env_invoked_by_make_up(deployed_app_dir: Path) -> None:
    """``make -n up`` must show that ``up`` runs validate-env first.

    -n is the dry-run flag: make prints the commands it would run
    without executing them. Without this assertion, a future Makefile
    refactor could quietly drop ``up: validate-env`` and the host-side
    preflight would silently stop running.

    Skips itself cleanly if ``make`` isn't on PATH (e.g., a CI shell
    without build-essential) — the dependency is already asserted by
    test_makefile_in_rendered_tarball via a static grep.
    """
    import shutil as shutil_mod

    if shutil_mod.which("make") is None:
        pytest.skip("`make` not on PATH; relying on static Makefile check")
    proc = subprocess.run(
        ["make", "-n", "up"],
        cwd=str(deployed_app_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"`make -n up` failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert "validate-env.sh" in proc.stdout, (
        f"`make up` doesn't run validate-env.sh first:\nstdout={proc.stdout}"
    )
