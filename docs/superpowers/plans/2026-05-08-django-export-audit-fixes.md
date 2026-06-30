# Django Export Audit Fixes — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Patch the `deployed-app-template/` so a freshly-exported Django package boots without a restart-loop, can render PDF/DOCX reports, honours a non-default `PARADIGM_URL`, and stops emitting a migration-drift warning on every boot.

**Architecture:** All four fixes land in the on-disk Jinja template at `deployed-app-template/` (the source the exporter at `api/exporter/builder.py` walks). No exporter logic changes; we are mutating template files only. Each fix is reinforced by a regression test in `tests/exporter/` that builds a real tarball and asserts the fix is present in the rendered output.

**Tech Stack:** Django 4.2, Jinja2 templating, pytest, `api/exporter/builder.py` for tarball assembly. Pydantic v2 for the vendored reporting payload models.

---

## File Structure

**Modified template files:**
- `deployed-app-template/Dockerfile` — add `DJANGO_SETTINGS_MODULE=main.settings` to the `ENV` block
- `deployed-app-template/requirements.txt` — pin `pydantic>=2.0,<3.0`
- `deployed-app-template/main/settings.py.j2` — bridge `PARADIGM_URL` → `PARADIGM_BASE_URL` in `os.environ`
- `deployed-app-template/runs/migrations/0002_index_rename_and_id_verbose.py` — **new** noop migration (renames + AlterField on PKs)

**Modified test files:**
- `tests/exporter/test_smoke_django_template.py` — add four regression tests that operate on the extracted tarball

**No exporter code changes.** `api/exporter/builder.py` walks the template directory verbatim; new files (the 0002 migration) are picked up automatically.

---

## Task 1: Fix Dockerfile — set `DJANGO_SETTINGS_MODULE`

**Why:** `start.sh` line 27 calls `python start_helper.py`, which on its own does not set `DJANGO_SETTINGS_MODULE`. `manage.py` and `wsgi.py` set it themselves so migrate/collectstatic survive — but `start_helper.py` does not, so it crashes with `ImproperlyConfigured: Requested setting LOGGING_CONFIG`. The web container restart-loops and nginx returns 502.

**Files:**
- Modify: `deployed-app-template/Dockerfile:3-5`
- Test: `tests/exporter/test_smoke_django_template.py` (new test below)

- [ ] **Step 1: Write the failing regression test**

Append this test to `tests/exporter/test_smoke_django_template.py` (uses the existing `deployed_app_dir` fixture):

```python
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
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_dockerfile_sets_django_settings_module -v`
Expected: FAIL with `AssertionError: Dockerfile does not set DJANGO_SETTINGS_MODULE`.

- [ ] **Step 3: Patch the Dockerfile**

Edit `deployed-app-template/Dockerfile` lines 3-5. Replace:

```dockerfile
ENV PYTHONUNBUFFERED=1 \
    DOCKER=1 \
    PIP_NO_CACHE_DIR=1
```

with:

```dockerfile
ENV PYTHONUNBUFFERED=1 \
    DOCKER=1 \
    PIP_NO_CACHE_DIR=1 \
    DJANGO_SETTINGS_MODULE=main.settings
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_dockerfile_sets_django_settings_module -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add deployed-app-template/Dockerfile tests/exporter/test_smoke_django_template.py
git commit -m "fix(export): set DJANGO_SETTINGS_MODULE in Dockerfile so start_helper.py boots"
```

---

## Task 2: Fix `requirements.txt` — add `pydantic`

**Why:** `runs/views.py:105-110` (the `run_report` view) imports `ReportPayload` etc. from the vendored `runs.reporting` package. The vendoring pipeline copies `api/reporting/payload.py` into the tarball, and that module begins with `from pydantic import BaseModel, Field`. The template's `requirements.txt` ships `reportlab` and `python-docx` but forgot `pydantic`, so `GET /runs/<id>/report?format=pdf|docx` returns `500 ModuleNotFoundError: No module named 'pydantic'`. The Download Report button is dead.

**Files:**
- Modify: `deployed-app-template/requirements.txt:8-10`
- Test: `tests/exporter/test_smoke_django_template.py` (new test below)

- [ ] **Step 1: Write the failing regression test**

Append to `tests/exporter/test_smoke_django_template.py`:

```python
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
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_requirements_pins_pydantic -v`
Expected: FAIL with `AssertionError: requirements.txt does not pin pydantic`.

- [ ] **Step 3: Patch `requirements.txt`**

Edit `deployed-app-template/requirements.txt`. Replace lines 8-10:

```
# Reporting renderers, vendored from api/reporting at export time.
reportlab>=4.0.0
python-docx>=1.1.0
```

with:

```
# Reporting renderers, vendored from api/reporting at export time.
reportlab>=4.0.0
python-docx>=1.1.0
pydantic>=2.0,<3.0
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_requirements_pins_pydantic -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add deployed-app-template/requirements.txt tests/exporter/test_smoke_django_template.py
git commit -m "fix(export): pin pydantic in deployed app requirements"
```

---

## Task 3: Bridge `PARADIGM_URL` → `PARADIGM_BASE_URL`

**Why:** The vendored `workflow_package/combined.py` reads `PARADIGM_BASE_URL` from `os.environ` (with a default of `https://paradigm.lighton.ai`). The template's `docker-api.env.example.j2:30` and `main/settings.py.j2:177` use the variable name `PARADIGM_URL` instead. `runs/tasks.py:72` reads `settings.PARADIGM_URL` correctly when invoking `ParadigmClient`, but `combined.py`'s per-cell client keeps hitting the hardcoded default. Today this is silent (the default equals prod), but the moment anyone points at staging or on-prem, uploads land on one host and queries on another. We bridge the variable in `settings.py.j2` alongside the existing `PARADIGM_API_KEY` / `PARADIGM_WORKSPACE_ID` bridges.

**Files:**
- Modify: `deployed-app-template/main/settings.py.j2:184-188`
- Test: `tests/exporter/test_smoke_django_template.py` (new test below)

- [ ] **Step 1: Write the failing regression test**

Append to `tests/exporter/test_smoke_django_template.py`:

```python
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
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_settings_bridges_paradigm_url_to_base_url -v`
Expected: FAIL with `AssertionError: settings.py does not bridge PARADIGM_URL into PARADIGM_BASE_URL`.

- [ ] **Step 3: Patch `main/settings.py.j2`**

Edit `deployed-app-template/main/settings.py.j2` lines 184-188. Replace:

```python
if PARADIGM_API_KEY:
    os.environ.setdefault("PARADIGM_API_KEY", PARADIGM_API_KEY)
    os.environ.setdefault("LIGHTON_API_KEY", PARADIGM_API_KEY)
if PARADIGM_WORKSPACE_ID:
    os.environ.setdefault("PARADIGM_WORKSPACE_ID", str(PARADIGM_WORKSPACE_ID))
```

with:

```python
if PARADIGM_API_KEY:
    os.environ.setdefault("PARADIGM_API_KEY", PARADIGM_API_KEY)
    os.environ.setdefault("LIGHTON_API_KEY", PARADIGM_API_KEY)
if PARADIGM_WORKSPACE_ID:
    os.environ.setdefault("PARADIGM_WORKSPACE_ID", str(PARADIGM_WORKSPACE_ID))
if PARADIGM_URL:
    # combined.py reads PARADIGM_BASE_URL at import time. The deployed
    # env file uses PARADIGM_URL (matching settings.PARADIGM_URL); bridge
    # both names so uploads (runs/tasks.py) and per-cell calls
    # (combined.py) target the same host.
    os.environ.setdefault("PARADIGM_BASE_URL", PARADIGM_URL)
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_settings_bridges_paradigm_url_to_base_url -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add deployed-app-template/main/settings.py.j2 tests/exporter/test_smoke_django_template.py
git commit -m "fix(export): bridge PARADIGM_URL to PARADIGM_BASE_URL for combined.py"
```

---

## Task 4: Ship `0002` migration to silence drift warning

**Why:** `runs/migrations/0001_initial.py` is hand-written (per its docstring) and was authored against an older Django snapshot. Today's `manage.py makemigrations --dry-run` proposes a `0002_*` with three `RenameIndex` ops (e.g. `runs_upload_run_id_5b2dfb_idx` → `..._ce1d9e_idx`) plus two `AlterField` ops adding `verbose_name='ID'` to the `BigAutoField` PKs. No runtime breakage today, but the warning fires on every boot, and the next person who runs `makemigrations` for any reason produces churn. Renames are no-ops on an empty DB and idempotent on existing ones, so a noop 0002 is safe even for re-deploys over already-migrated DBs.

**Files:**
- Create: `deployed-app-template/runs/migrations/0002_index_rename_and_id_verbose.py`
- Test: `tests/exporter/test_smoke_django_template.py` (new test below)

- [ ] **Step 1: Write the failing regression test**

Append to `tests/exporter/test_smoke_django_template.py`:

```python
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
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_runs_migrations_no_pending_changes -v`
Expected: FAIL — `manage.py makemigrations --check --dry-run` exits non-zero and prints the proposed `0002` ops.

- [ ] **Step 3: Generate the 0002 migration against the template**

Generate the migration *from the template directory itself* so the auto-generated index name hashes match what the template's models.py produces:

```bash
cd deployed-app-template
DJANGO_SETTINGS_MODULE=main.settings PYTHONPATH=. \
  python manage.py makemigrations runs --name index_rename_and_id_verbose
```

Note: this requires a working `.env.json` in `deployed-app-template/` with `{"debug": true, "secret_key": "dev"}` so settings load. If the file does not exist, create it temporarily, run the command, then delete it (it is `.gitignore`d).

Verify the generated file is `runs/migrations/0002_index_rename_and_id_verbose.py` and contains only `RenameIndex` and `AlterField(... BigAutoField(... verbose_name='ID'))` operations — no schema-breaking ops. If anything else appears (a real schema change), stop and surface it; the audit assumed pure noop.

- [ ] **Step 4: Run the test to verify it passes**

Run: `pytest tests/exporter/test_smoke_django_template.py::test_runs_migrations_no_pending_changes -v`
Expected: PASS.

- [ ] **Step 5: Re-run the full smoke suite to verify migrate still succeeds**

Run: `pytest tests/exporter/test_smoke_django_template.py -v`
Expected: every test PASSes, including `test_django_migrate_against_sqlite` (proves the 0002 applies cleanly on a fresh SQLite DB).

- [ ] **Step 6: Commit**

```bash
git add deployed-app-template/runs/migrations/0002_index_rename_and_id_verbose.py tests/exporter/test_smoke_django_template.py
git commit -m "fix(export): ship runs/0002 migration to silence makemigrations drift"
```

---

## Task 5: End-to-end verification (manual, after all four fixes are merged)

**Why:** The unit/regression tests prove each fix is *present in the rendered tarball*. They do not prove the full end-to-end golden path (build, up, login, run, download report) actually works. Run this once after all four commits land, before declaring the audit closed.

- [ ] **Step 1: Build a fresh tarball from the patched template**

Start the workflow-builder backend:

```bash
cd api && uvicorn main:app --reload
```

In a separate shell, hit the export endpoint for any saved cell-based workflow (replace `<id>`):

```bash
curl -H "X-Paradigm-Api-Key: $LIGHTON_API_KEY" \
  -o /tmp/deployed-app.tar.gz \
  http://localhost:8000/api/saved-workflows/<id>/export-deployed-app
```

- [ ] **Step 2: Extract and stand it up**

```bash
mkdir -p /tmp/deployed && tar -xzf /tmp/deployed-app.tar.gz -C /tmp/deployed
cd /tmp/deployed/<extracted-dir>
# Fill in docker-api.env from docker-api.env.example with real values:
#   - SECRET_KEY (python -c 'import secrets; print(secrets.token_urlsafe(64))')
#   - POSTGRES_PASSWORD, DB_PASSWORD (matching)
#   - PARADIGM_API_KEY
#   - DJANGO_SUPERUSER_PASSWORD (>= 12 chars, validators enforced)
make up
docker compose --env-file docker-api.env ps
```

Expected: all four services (`db`, `web`, `qworker`, `nginx`) show `Up` (no `Restarting`). Confirms Task 1 fix.

- [ ] **Step 3: Confirm boot logs are clean**

```bash
docker compose --env-file docker-api.env logs web | grep -i "not yet reflected"
```

Expected: empty (no drift warning). Confirms Task 4 fix.

- [ ] **Step 4: Log in and run the workflow**

Open `http://localhost/`, log in as `admin` with the password from `docker-api.env`, click `New run`, upload the inputs the workflow expects, submit. Wait for the run to reach `completed`.

Click `Download Report → PDF`. A non-empty PDF should download.
Click `Download Report → DOCX`. A non-empty DOCX should download.

Expected: both files open in their respective viewers. Confirms Task 2 fix.

- [ ] **Step 5: (Optional) confirm Task 3 by pointing at a non-default Paradigm URL**

If a staging Paradigm endpoint is available, edit `docker-api.env`, set `PARADIGM_URL=https://paradigm-staging.lighton.ai` (or similar), restart, and run a workflow. Confirm in `docker compose logs qworker` that per-cell calls hit the staging host (not the hardcoded prod default). If no staging endpoint exists, skip — the unit test at Task 3 already proves the bridge is wired.

- [ ] **Step 6: Tear down**

```bash
make down
docker compose --env-file docker-api.env down --volumes
rm -rf /tmp/deployed /tmp/deployed-app.tar.gz
```

No commit for this task — verification only.

---

## Out-of-scope: credential leak in user's local env file

The audit flagged `docker-api.env:31` shipping a real-looking `PARADIGM_API_KEY=sOsFO6tg...` in the user's local downloaded package. **This is in the user's local generated tarball, not in the template.** The template ships `docker-api.env.example.j2` with empty values; the user filled it in by hand. If the local generated package will be pushed to a remote (GitHub, shared drive), rotate that key first and `.gitignore docker-api.env`. No template change needed.

---

## Self-review

- **Spec coverage:** four fixes from the audit (Critical #1, Critical #2, High #3, Medium #4) each get a dedicated task with regression test. Lows/nits explicitly out of scope per user. End-to-end manual verification covered in Task 5. ✅
- **Placeholder scan:** all code blocks contain real content; all paths are exact. The only "fill in" is in Task 5 step 2 (the operator's own secrets, which by definition cannot be templated). ✅
- **Type / name consistency:** `deployed_app_dir` fixture is reused from the existing `test_smoke_django_template.py` (verified at lines 43-53). `_run()` helper is defined at lines 56-74 of the same file and reused in Task 4's test. Test function names follow the existing `test_*` convention. ✅
