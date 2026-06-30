# Bug Reporter — Design Spec

**Date**: 2026-05-14
**Status**: Approved (pending implementation plan)
**Owner**: milo.rignell@lighton.ai

## Goal

Let a user who hits a bug in the Workflow Builder flag it from a floating in-app button. On submit, the backend opens a GitLab issue in `gitlab.lighton.ai/paradigm/usescases/workflowbuilder` with the user's description plus richly structured session context tailored for an LLM-based debugging consumer.

## Non-goals

- No identification of reporters (anonymous-only by design).
- No screenshot capture in v1 (would require `html2canvas` or browser MediaRecorder permissions).
- No per-workflow backend log buffering in v1; the workflow plan + cell tracebacks already cover the critical execution-time errors. `workflow_id` and `app_version` go in every issue so an operator can grep server logs out-of-band.
- No browser-side GitLab calls. The token never leaves the server.
- No "category" dropdown in the form (would help triage but adds friction; can be added later if reports volume warrants it).

## Architecture

```
[Floating button + modal in index.html]
        |
        |  POST /api/bug-report  (Authorization: Paradigm API key)
        v
[FastAPI handler in api/main.py]
   - resolves workflow state via existing in-process accessor
   - redacts secrets (API keys, bearer tokens)
   - renders LLM-oriented markdown issue body
   - POSTs to GitLab REST API v4 with server-side GITLAB_TOKEN
        |
        v
[GitLab self-hosted at gitlab.lighton.ai]
   issue created, URL returned to frontend
```

Backend stays the single point that holds the GitLab token. The frontend only ever sees the resulting issue URL.

## UI / UX

### Floating button

- Fixed position, bottom-right (16px offset), high z-index (above existing chat stream).
- Small bug-icon SVG, neutral background, accessible label `aria-label="Report a bug"`.
- Always visible on all routes — discoverability matters more than reducing clutter.

### Modal (opens on button click)

Fields:
- **Title** (text input, optional). If blank at submit time, backend derives one from the first ~70 chars of the description.
- **Description** (textarea, required, min 10 chars). Placeholder: `"What went wrong? What were you trying to do?"`
- Disclosure line under the description: *"We'll also attach your current workflow state, recent errors, and browser info to help us debug."*
- Submit button (disabled while a request is in flight).

States after submit:
- **Success** — replace the form body with the GitLab issue URL and a "Copy link" button. Close action returns the modal to the empty form.
- **Failure** — inline error message. Form fields are preserved so the user can retry.

## Frontend context capture

A small ring-buffer object initialized once at page load:

```js
window.__bugCapture = {
  consoleErrors: [],     // cap 20
  networkFailures: [],   // cap 10
};
```

Hooks installed at init:
1. `console.error` (wraps original; pushes `{ts, args}` then calls through).
2. `window.addEventListener('error', ...)` — captures uncaught script errors with `{message, source, lineno, colno, stack}`.
3. `window.addEventListener('unhandledrejection', ...)` — captures promise rejections.
4. The existing enhanced-fetch wrapper around `index.html:4098` is extended: on any non-2xx response or thrown error, push `{ts, method, url, status, response_excerpt}` (response truncated to 500 chars).

All hooks are non-destructive — they wrap, never replace.

### Payload sent on submit

```jsonc
{
  "title": "string | null",
  "description": "string",
  "workflow_id": "string | null",
  "console_errors": [
    {"ts": "ISO-8601", "message": "string", "stack": "string | null"}
  ],
  "network_failures": [
    {"ts": "ISO-8601", "method": "GET|POST|...", "url": "string",
     "status": 0, "response_excerpt": "string"}
  ],
  "env": {
    "url": "string",
    "user_agent": "string",
    "viewport": "WxH",
    "app_version": "string (git short SHA)",
    "timestamp_iso": "ISO-8601"
  }
}
```

`app_version` is injected at page load. Two acceptable sources:
- Backend exposes `GET /api/version` returning the current commit SHA (preferred — survives Vercel deploys and Docker builds without a build step).
- Or a `__APP_VERSION__` constant set at container build time.

The implementation plan picks one; the spec leaves both open since both are mechanical and the choice doesn't affect any other section.

## Backend endpoint

### Contract

```
POST /api/bug-report
Headers:
  Authorization: <Paradigm API key>     (existing dependency: get_paradigm_api_key)
Body: BugReportRequest (Pydantic, defined in api/models.py)
Responses:
  200 { "issue_url": "<gitlab url>", "issue_iid": <int> }
  401 if Paradigm key missing/invalid (existing behavior)
  429 if rate-limited, with Retry-After header
  502 if GitLab call fails (with sanitized upstream message)
  503 if GITLAB_TOKEN is not configured on the server
```

### Pydantic models (in `api/models.py`)

```python
class ConsoleError(BaseModel):
    ts: str = Field(..., max_length=40)
    message: str = Field(..., max_length=4000)
    stack: Optional[str] = Field(None, max_length=8000)

class NetworkFailure(BaseModel):
    ts: str = Field(..., max_length=40)
    method: str = Field(..., max_length=10)
    url: str = Field(..., max_length=2000)
    status: int
    response_excerpt: str = Field("", max_length=2000)

class BugReportEnv(BaseModel):
    url: str = Field(..., max_length=2000)
    user_agent: str = Field(..., max_length=500)
    viewport: str = Field(..., max_length=20)
    app_version: str = Field(..., max_length=80)
    timestamp_iso: str = Field(..., max_length=40)

class BugReportRequest(BaseModel):
    title: Optional[str] = Field(None, max_length=200)
    description: str = Field(..., min_length=10, max_length=10000)
    workflow_id: Optional[str] = Field(None, max_length=100)
    console_errors: list[ConsoleError] = Field(default_factory=list, max_length=20)
    network_failures: list[NetworkFailure] = Field(default_factory=list, max_length=10)
    env: BugReportEnv

class BugReportResponse(BaseModel):
    issue_url: str
    issue_iid: int
```

Field-level `max_length` is enforced by Pydantic itself, so a malicious client can't bloat the issue body past these bounds.

### Server-side flow

1. **Auth + rate-limit.** `get_paradigm_api_key` dependency. Then check an in-memory token bucket keyed on the Paradigm-API-key hash: 5 reports per hour. Exceeded → 429 with `Retry-After`.
2. **Load workflow state** if `workflow_id` is set. Use the existing in-process accessor (the same one `/api/workflows/{id}/plan` uses) — do NOT re-enter the HTTP layer. Extract: workflow description, status, the plan, per-cell `{id, status, execution_time, error, output_summary}`. For failed cells include the full `error` string and any traceback.
3. **Redact secrets** on all string fields (recursively): regex pass for `LIGHTON_API_KEY=`, `ANTHROPIC_API_KEY=`, `GITLAB_TOKEN=`, the literal current values of those env vars (if non-empty), and `Bearer\s+\S+`. Replace with `***REDACTED***`. Belt-and-suspenders since users may paste tokens into descriptions.
4. **Truncate large fields.** Each cell `output` longer than 5000 chars is truncated to the first 2000 chars + `\n...truncated, N bytes total`. Same for each cell `error` field at 5000 chars.
5. **Render the issue body** (see format below).
6. **Call GitLab.** `POST https://gitlab.lighton.ai/api/v4/projects/paradigm%2Fusescases%2Fworkflowbuilder/issues` with `PRIVATE-TOKEN: <GITLAB_TOKEN>` header, JSON body `{title, description, labels: "bug,from-bug-reporter"}`. 10-second timeout. Use `httpx.AsyncClient`.
7. **Return** `{issue_url: <web_url from response>, issue_iid: <iid from response>}`.

### Error handling
- Missing `GITLAB_TOKEN` env var → 503 with `{"detail": "Bug reporter not configured on this server."}`. Log a warning, not an error (operator's choice).
- GitLab 4xx → 502 with a sanitized message (`"GitLab rejected the report (HTTP 401)."`); log the full upstream response server-side.
- GitLab 5xx / timeout → 502 with `"GitLab is unavailable; please try again."` Do NOT retry automatically — retries on top of human-clicked submits cause duplicates.

## Issue body format

Title: `[Bug] <user_title or first-line truncated to 70 chars>`

Body (markdown):

````markdown
## User-reported issue

<verbatim user description>

---

<details><summary>Environment</summary>

- **App version**: `<git_sha>`
- **URL**: `<route>`
- **User-agent**: `<ua>`
- **Viewport**: `<WxH>`
- **Reported at (UTC)**: `<iso>`

</details>

<details><summary>Workflow state</summary>

- **Workflow ID**: `<id>`
- **Description**: <natural-language workflow description>
- **Status**: `<status>`

### Plan

```json
{ ... full plan JSON ... }
```

### Cell statuses

| # | Cell ID | Status | Time (s) | Error? |
|---|---|---|---|---|
| 1 | ... | completed | 4.2 | – |
| 2 | ... | failed | 1.0 | yes |

### Failed cell details

#### Cell `<id>`

```
<traceback / error string, redacted, truncated>
```

</details>

<details><summary>Browser console errors (last 20)</summary>

```
[2026-05-14T12:34:56Z] TypeError: Cannot read properties of undefined ...
...
```

</details>

<details><summary>Network failures (last 10)</summary>

| Time | Method | URL | Status | Response excerpt |
|---|---|---|---|---|
| ... | POST | /api/workflows/.../execute-stream | 500 | ... |

</details>

---
_Filed via in-app bug reporter. Reporter anonymous. Commit: `<sha>`._
````

Section omitted entirely if its data is empty (no failed cells → no "Failed cell details" subsection; no workflow_id → no "Workflow state" block).

## Configuration

New env vars (read in `api/config.py` with the existing `os.getenv` pattern):

- `GITLAB_TOKEN` — GitLab project access token. Scopes: `api`. Role: Reporter sufficient for issue creation; Developer if you also want to assign issues. **Marked Masked & Protected in CI.**
- `GITLAB_PROJECT_PATH` — default `paradigm/usescases/workflowbuilder`. URL-encoded by the backend at call time.
- `GITLAB_BASE_URL` — default `https://gitlab.lighton.ai`.

Token generation: GitLab project → Settings → Access Tokens → new project access token, scope `api`, role Reporter. Save into `.env` as `GITLAB_TOKEN=...`.

README gains a short *Bug reporter setup* section documenting these three vars and where to get the token.

## Privacy & secret-handling

- **Reporter identity**: never collected. Anonymous-only.
- **Secret redaction**: regex pass on all outgoing strings (see Server-side flow §3). Belt-and-suspenders even though we don't expect tokens to surface — workflow descriptions and cell outputs can plausibly echo headers.
- **Workflow content**: cell outputs may contain extracted document data the user uploaded. User implicitly consents by clicking "Report a bug" — disclosure line in the modal makes the data attachment explicit. Issues land in a private GitLab project so exposure is bounded to project members.
- **Rate limiting**: in-memory bucket per Paradigm-API-key hash, 5 reports / hour. Prevents both accidental spam and intentional abuse.

## Testing

### Unit tests (`-m unit`, no live APIs)
- `test_redact_secrets` — happy paths for all three regex classes; recursion into nested dict/list.
- `test_truncate_large_fields` — cell output > 5KB → truncated with byte-count suffix; under threshold → untouched.
- `test_issue_body_renderer` — golden-file test against a fixture `BugReportRequest` + a fixture workflow snapshot.
- `test_rate_limiter` — 5 in a row pass, 6th returns 429; bucket refills after the configured window.

### Integration tests (`-m "not unit"`, mocks GitLab)
Use `httpx_mock` (or `respx`) to stand in for GitLab:
- Happy path: backend returns 200 with `issue_url`/`issue_iid` from mocked response.
- GITLAB_TOKEN unset → 503.
- GitLab 401 → backend returns 502 with sanitized message.
- GitLab 500 → backend returns 502.
- GitLab timeout → backend returns 502.

### Manual smoke
- File one real test issue from the deployed app against the real repo with a `test-bug-reporter` label and immediately close+delete it. Verify the markdown renders the way we expect in GitLab's UI (collapsible `<details>` sections, JSON code blocks).

### Browser test (Playwright, opt-in suite)
- One scenario in `tests/browser/`: open modal, submit form with a real description, mock the backend response, assert that the success URL is shown.

## Files touched (estimate)

- `index.html` — floating button + modal HTML/CSS, ring-buffer init, submit handler, app-version fetch on load.
- `api/main.py` — new `POST /api/bug-report` route, optional `GET /api/version`, rate-limit helper.
- `api/models.py` — new request/response Pydantic models.
- `api/config.py` — three new env-var reads.
- `api/clients/gitlab.py` (new) — small async GitLab client wrapping `httpx`.
- `api/workflow/bug_report/` (new) — `redact.py`, `render.py` (issue body builder), `truncate.py`. Splitting keeps `main.py` from growing.
- `tests/test_bug_report_unit.py` (new) — unit tests above.
- `tests/test_bug_report_integration.py` (new) — integration tests above.
- `tests/browser/test_bug_reporter.py` (new) — Playwright scenario.
- `README.md` — *Bug reporter setup* subsection under existing setup docs.
- `CLAUDE.md` — one-line mention in *Architecture* of the new endpoint.

## Open implementation choices (left for the plan)

- `app_version` source: `GET /api/version` vs build-time constant. Both are equivalent for this feature.
- Rate-limit storage: pure-Python dict vs `cachetools.TTLCache`. Same outcome; pick whichever fits the project's existing style.
- Whether to also assign the new issue to a default GitLab user. Out of scope for v1.

## Success criteria

- A user can click the floating button, fill in two fields, and within a few seconds see a GitLab issue URL they can open.
- The created issue, viewed in GitLab, contains the user's description plus all `<details>` sections populated for the relevant data (workflow state present when `workflow_id` is set; otherwise omitted).
- A developer (or downstream LLM debugger) reading the issue can reconstruct: what the user was doing (workflow + plan), what went wrong (cell error + console/network), and on what build (`app_version`).
- Manual smoke test passes; unit + integration tests pass; the new endpoint is callable from `curl` with a valid Paradigm API key.
