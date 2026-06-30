# Simpler deployed-app onboarding — design

**Date:** 2026-05-07
**Scope target:** the `deployed-app-template/` Jinja templates and the rendered output the exporter produces.
**Goal:** make a fresh `cp docker-api.env.example docker-api.env && edit && docker compose up --build` (or its Makefile equivalent) land on a working login screen with credentials that work on the first try — and tighten the security hygiene that today leaks app secrets into the Postgres container.

## Context

The exporter (`api/exporter/`) renders `deployed-app-template/*.j2` into a standalone Django + Postgres + django-q + nginx stack, one per saved workflow. A recent onboarding audit found six actionable items in the rendered output:

| ID | Issue | Class |
|---|---|---|
| 1.1 | First boot has no working login. `CREATE_SUPERUSER=0` ships by default; login fails with Django's generic "wrong password" error, so operators don't realise `auth_user` is empty. | friction |
| 1.2 | The `CREATE_SUPERUSER` toggle requires three env-file edits and a restart for a one-time bootstrap. | friction |
| 2.1 | `db` service inherits the entire `docker-api.env` via `env_file:`, so Postgres sees `SECRET_KEY`, `PARADIGM_API_KEY`, `DJANGO_SUPERUSER_PASSWORD`, AWS keys. | hygiene |
| 2.2 | `SECURE_PROXY_SSL_HEADER` is always set, so `X-Forwarded-Proto` is blindly trusted. An attacker who reaches port 80 directly can spoof HTTPS-only protections. | hygiene |
| 2.3 | `qworker` depends only on `web: service_started`, not `db: service_healthy`. Cosmetic — the worker reconnects, but every cold start logs `relation "django_q_ormq" does not exist`. | friction |
| 2.4 | `start.sh`'s placeholder password blocklist is a shallow string match; numeric or short passwords pass. | hygiene |

(Audit items 1.3 and 1.4 — pre-populated weak passwords in the example file and a leaked `PARADIGM_API_KEY` — apply only to the operator's locally rendered copy. The template ships those fields empty; no template change required.)

## Design

### 1. First-admin bootstrap (items 1.1, 1.2, 2.4)

Remove `CREATE_SUPERUSER` from the env-file contract entirely. `start.sh` becomes a single create-if-missing path:

```text
After migrate + collectstatic, before exec, start.sh invokes start_helper.py.
start_helper.py reads DJANGO_SUPERUSER_{USERNAME,EMAIL,PASSWORD} from the
environment and:

  1. Query auth_user for ANY existing user with username == DJANGO_SUPERUSER_USERNAME.
     (Matches today's `filter(username=...).exists()` check — a non-superuser
     collision still skips, otherwise createsuperuser --noinput would 500 on
     the unique constraint.)
  2. If such a user exists → skip silently. Exit 0. Done.
  3. If none exists AND DJANGO_SUPERUSER_PASSWORD is empty:
     → exit 1 with the message:

       ERROR: No user named '<DJANGO_SUPERUSER_USERNAME>' exists and
       DJANGO_SUPERUSER_PASSWORD is empty. Either:
         - set DJANGO_SUPERUSER_PASSWORD in docker-api.env and restart, or
         - run: docker compose run --rm web python manage.py createsuperuser

  4. If none exists AND DJANGO_SUPERUSER_PASSWORD is set:
     → call django.contrib.auth.password_validation.validate_password(
         password, user=None
       ) — user=None because there is no existing user to compare against
       for UserAttributeSimilarityValidator on first boot.
     → if it raises ValidationError: exit 1, print each error message on
       its own line.
     → if it passes: createsuperuser --noinput.
```

Why this shape:
- **Existence keyed on username, not `is_superuser`.** Matches today's behaviour and avoids re-introducing a unique-constraint crash if a non-superuser with the same name pre-exists.
- The "user exists → skip silently" path makes restarts and re-deploys idempotent. Operators can leave `DJANGO_SUPERUSER_PASSWORD` set across restarts (case 3 from brainstorming) without rotating the admin password unexpectedly.
- The "no user, no password" path turns today's silent failure into a loud one. It matches the project's "fail loudly" principle (`CLAUDE.md` global rules).
- Replacing the four-string blocklist with `validate_password` reuses `AUTH_PASSWORD_VALIDATORS` (`settings.py.j2:111-116`): minimum length 12, common-password list, all-numeric rejection, user-attribute similarity. Today the bootstrap path bypasses these via `--noinput`.

`docker-api.env.example.j2` changes:
- Drop the `CREATE_SUPERUSER=0` line.
- Keep `DJANGO_SUPERUSER_USERNAME=admin`, `DJANGO_SUPERUSER_EMAIL={{ default_admin_email }}`, `DJANGO_SUPERUSER_PASSWORD=` (empty).
- Replace the existing toggle-dance comment with a single line: `# Set this before first boot; Django's password validators are enforced. Leave set or clear after first boot — restarts are idempotent.`

`README.md.j2` changes:
- Drop the `CREATE_SUPERUSER=1 ... then back to 0` paragraph.
- Replace with: "Set `DJANGO_SUPERUSER_PASSWORD` before the first `make up`. The stack refuses to boot until either the password is set (and passes Django's validators) or a superuser already exists."

### 2. Postgres env compartmentalisation (item 2.1)

Drop `env_file: docker-api.env` from the `db` service. Move to `environment:` with explicit interpolation:

```yaml
db:
  image: postgres:13
  environment:
    POSTGRES_DB: ${POSTGRES_DB}
    POSTGRES_USER: ${POSTGRES_USER}
    POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
  # …rest unchanged
```

Compose's interpolation reads from the project-root `.env` by default, not from `env_file:` directives. To keep the operator editing **one** file (`docker-api.env`), ship a `Makefile.j2` that wraps the `--env-file` flag:

```make
.PHONY: up down logs build ps

up:
\tdocker compose --env-file docker-api.env up --build

down:
\tdocker compose --env-file docker-api.env down

logs:
\tdocker compose --env-file docker-api.env logs -f

build:
\tdocker compose --env-file docker-api.env build

ps:
\tdocker compose --env-file docker-api.env ps
```

`README.md.j2` updates the Docker section: `docker compose up --build` becomes `make up`. The "what services run" list and bootstrap paragraph stay; the operator-facing command surface gets simpler, not more complex.

After this change the `db` container's environment contains exactly `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` (plus whatever the postgres image itself sets) — no Django secret, no Paradigm key, no AWS credential.

### 3. Proxy SSL header gating (item 2.2)

In `main/settings.py.j2`, replace the unconditional assignment at line 37:

```python
# was:
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# becomes:
if env.get("trust_proxy_ssl_header", False, env.BOOL):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
```

Add to `docker-api.env.example.j2`:
```
# Set to 1 ONLY when this stack runs behind a real terminating TLS proxy
# (load balancer, sidecar). Leave 0 if you expose port 80 directly or
# aren't sure — see README.
TRUST_PROXY_SSL_HEADER=0
```

`README.md.j2`: refactor the existing "do not expose port 80 directly" warning to mention the new gate. The current warning becomes "If you front this stack with a TLS-terminating proxy, set `TRUST_PROXY_SSL_HEADER=1`. Leave it 0 otherwise."

The default is unsafe-by-omission no longer: an operator who deploys behind nginx-on-port-80 (the README's warned-against case) gets correct CSRF and cookie behaviour automatically.

### 4. qworker → db healthy (item 2.3)

In `docker-compose.yml.j2`:

```yaml
qworker:
  depends_on:
    db:
      condition: service_healthy
    web:
      condition: service_started
```

Removes the `relation "django_q_ormq" does not exist` line on every cold start. No behaviour change — `start-worker.sh`'s `pg_isready` loop becomes a redundant safety net.

## Testing

All tests live under `tests/exporter/` (the existing exporter test footprint). Each test gets a docstring explaining *why* it matters per `CLAUDE.md`.

**Section 4 of `CLAUDE.md` calls out a CI lane: `test-unit` (`pytest -m unit`) is fast and runs on every MR; `test-integration` (`pytest -m "not unit"`) requires `LIGHTON_API_KEY` and `ANTHROPIC_API_KEY`. The exporter tests don't need either, so they go in `test-unit` if quick, else stay marker-less and ride `test-integration`. Matching today's convention in `tests/exporter/`.**

### 4.1 Unit-level (`tests/exporter/`)

The bootstrap-behaviour tests (1–4 below) target `start_helper.py` directly, **not** the bash wrapper. `start.sh` begins with a `pg_isready` loop against Postgres which would hang the test harness; the bash wrapper is a thin shell around `start_helper.py` (wait-for-db, migrate, collectstatic, invoke-helper, exec-cmd) with no behavioural logic of its own. The behavioural surface lives entirely in the helper. A separate smoke test (test 8) asserts the bash actually invokes the helper at the right point.

1. **`test_security_refusals.py::test_start_helper_refuses_when_no_user_and_no_password`** — Render the tarball, extract, set `DJANGO_SUPERUSER_USERNAME=admin`, `DJANGO_SUPERUSER_EMAIL=…`, `DJANGO_SUPERUSER_PASSWORD=""`. Run `python start_helper.py` against an in-tree SQLite DB (after migrate). Assert non-zero exit and stderr contains both alternative paths from the error message. Guards: regression of the silent-login footgun.

2. **`test_security_refusals.py::test_start_helper_refuses_password_failing_validate_password`** — Same harness, set `DJANGO_SUPERUSER_PASSWORD="12345"`. Assert non-zero exit; stderr contains `validate_password`'s error text (e.g. "This password is too short" or "This password is entirely numeric"). Guards: regression of the shallow-blocklist behaviour; ensures the new path actually consults Django's validators.

3. **`test_django_integration.py::test_start_helper_creates_user_with_strong_password`** — Same harness, set a strong password (≥12 chars, alphanumeric, not in common-password list). Run `start_helper.py`. Assert exit 0, assert `auth_user` table now contains a superuser with `username == DJANGO_SUPERUSER_USERNAME` and `is_superuser == True`. Guards: happy path actually works.

4. **`test_django_integration.py::test_start_helper_idempotent_when_user_exists`** — Pre-create a user with the bootstrap username (both as superuser and as a regular non-staff user, in two sub-cases), run `start_helper.py` with `DJANGO_SUPERUSER_PASSWORD` set to (a) empty, (b) a different password, (c) a placeholder. Assert each invocation exits 0 and the pre-existing user's password and `is_superuser` flag are unchanged. Guards: re-deploy semantics — restarts are idempotent and don't leak env-file passwords into the running admin account; non-superuser collision skips silently rather than crashing.

5. **`test_security_refusals.py::test_db_service_does_not_inherit_app_env_file`** — Render the tarball, parse `docker-compose.yml`, assert the `db` service has no `env_file:` directive and that its `environment:` block names exactly `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`. Guards: regression of the secret-leak into the Postgres container.

6. **`test_smoke_django_template.py::test_secure_proxy_ssl_header_gated_by_env`** — Render `settings.py.j2`, exec it with `TRUST_PROXY_SSL_HEADER=0` and assert `SECURE_PROXY_SSL_HEADER` is **not** in the resulting module's namespace; exec it again with `TRUST_PROXY_SSL_HEADER=1` and assert it equals `("HTTP_X_FORWARDED_PROTO", "https")`. Guards: the gate isn't accidentally inverted or removed.

7. **`test_smoke_django_template.py::test_qworker_depends_on_db_healthy`** — Render `docker-compose.yml.j2`, parse YAML, assert `qworker.depends_on.db.condition == "service_healthy"` and `qworker.depends_on.web.condition == "service_started"`. Guards: regression of the noisy-cold-start condition.

8. **`test_smoke_django_template.py::test_start_sh_invokes_start_helper`** — Render `start.sh`, grep for an explicit `python start_helper.py` (or equivalent) invocation between the collectstatic step and the final `exec "$@"`. Guards: the helper is wired into the boot path; without this, tests 1–4 would pass while production silently skipped the bootstrap.

### 4.2 Browser-level (`tests/browser/`)

1. **`test_deployed_app_login.py::test_first_boot_login_works_after_bootstrap`** — Render the tarball into a tmpdir, drop a dev `.env.json` (or set `DJANGO_SUPERUSER_PASSWORD` and the rest of the env), run start.sh's superuser-creation block as a Python helper extracted from the bash, then `python manage.py runserver` on a free port. Open Playwright Chromium, navigate to `/`, follow the redirect to `/accounts/login/`, fill the username and password fields with the bootstrap credentials, submit, assert we land on `/` with a 200. Guards: the end-to-end UX claim of this design — that on a fresh install the operator can log in on the first try.

The runserver test fits the existing `tests/browser/` infrastructure (`pytest-playwright`, isolated SQLite DB under `WORKFLOWS_DB_PATH`, `when: manual` GitLab CI lane). No Docker dependency, no Postgres image pull, ~5–10s headless.

To make start.sh's create-if-missing logic callable from Python without re-running the entire bash script, extract the superuser-creation block into a small helper script that start.sh invokes. The helper takes the same env vars and exits with the same codes; bash continues to drive the migrate/collectstatic/wait-for-db loop. The Playwright test imports the helper directly.

### 4.3 Out of scope for tests

- A Docker-based Playwright test that boots the full nginx + Postgres + qworker stack. The unit-level tests cover the compose-shape regressions (`db` env-file split, qworker `depends_on`); a Docker-based browser test would mostly retread that ground at 30× the runtime cost. If we later need it, the `when: manual` lane in `.gitlab-ci.yml` is the right home.

## Files touched

```
deployed-app-template/
├── docker-api.env.example.j2          # drop CREATE_SUPERUSER, add TRUST_PROXY_SSL_HEADER, comment cleanup
├── docker-compose.yml.j2              # db: env_file → environment with ${POSTGRES_*}; qworker depends_on
├── start.sh                           # remove CREATE_SUPERUSER gate, refuse-on-empty, validate_password
├── start_helper.py  (new)             # Python helper invoked by start.sh; exposed for tests/browser/
├── Makefile.j2  (new)                 # make up / down / logs / build / ps
├── main/settings.py.j2                # gate SECURE_PROXY_SSL_HEADER
└── README.md.j2                       # bootstrap paragraph rewrite, proxy header note, make up

tests/exporter/
├── test_security_refusals.py          # +3 tests (refuse-no-pass, refuse-bad-pass, db-env-file-shape)
├── test_django_integration.py         # +2 tests (happy-path create, idempotent restart)
└── test_smoke_django_template.py      # +3 tests (proxy header gate, qworker depends_on, start.sh invokes helper)

tests/browser/
└── test_deployed_app_login.py  (new)  # +1 Playwright happy-path
```

## Risks and trade-offs

- **Makefile adds a new file in the rendered output.** Operators on Windows without `make` lose the convenience layer. Mitigation: the README still documents the literal `docker compose --env-file docker-api.env up --build` command for those operators. The Makefile is convenience, not contract.
- **`validate_password` requires Django to be importable when start.sh runs.** It is — start.sh runs *inside* the web container after migrations have already imported Django. Already a hard dependency of the boot path.
- **`start_helper.py` is a new boundary.** It's owned by start.sh today (inline in bash). Extracting to Python makes it testable but adds a file. Acceptable cost — the inline `manage.py shell --no-startup -c '…'` block is already Python in disguise.
- **Removing `CREATE_SUPERUSER` is a breaking change for any operator who scripted around it.** Given the template is rendered fresh per workflow and the README is the single source of operator instructions, the blast radius is the README itself. README is updated atomically.

## Out of scope

- README rewrite beyond the two sections touched (bootstrap paragraph, proxy header warning).
- Any change to the local-dev (`.env.json`) flow. The friction is on the Docker path; dev mode already creates the superuser interactively via `manage.py createsuperuser`.
- Auto-generation of `SECRET_KEY` on first boot. Tempting, but persisting a generated secret across container restarts requires either writing to a mounted volume or a separate secrets-init container — both are bigger-redesign territory and rejected as scope at brainstorming time.
- Changes to the `docker-compose-dev.yml` flow. Only the prod-ish `docker-compose.yml.j2` is touched.

## Acceptance

A fresh `git clone` → re-export a workflow → `cp docker-api.env.example docker-api.env` → set one strong password → `make up` lands on a working login screen, credentials work on the first try, no operator-side toggle dance, no Postgres container that can read `PARADIGM_API_KEY`. All seven new tests pass on the existing `test-unit` and `test-browser` GitLab CI lanes.
