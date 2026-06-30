# `POST /api/workflows/build` — End-to-End Workflow Generation Endpoint

**Status:** design
**Date:** 2026-05-15
**Author:** Milo + Claude (brainstorm)

## Problem

External services (e.g. the synthetic-workflow site, ad-hoc scripts, partner
integrations) that want a complete workflow built and live on Workflow Builder
must today chain five separate HTTP calls — `/files/upload` (×N),
`/workflows/enhance-description`, `/workflows-cell-based`,
`/workflows/{id}/run-and-deploy`, then poll `/workflows/{id}/deploy-status`.
Each step requires bookkeeping (file IDs, workflow ID, error handling per
phase), and the enhance step's `questions` / `warnings` output is silently
dropped by non-UI callers because they have nowhere to surface it.

The "Run All" button in the Workflow Builder UI already orchestrates this end
to end (`runAllWorkflow()` in `index.html` calls Enhance → Review → Create →
Test → register gateways). External callers should get the same one-shot
experience over HTTP.

## Goal

A single fire-and-forget HTTP endpoint that takes a workflow description plus
runtime inputs and example files, runs the full pipeline server-side
(enhance → plan → upload → execute → deploy), and exposes incremental progress
through the existing `/deploy-status` polling shape. Returns 202 immediately
so callers can drop the connection.

**Non-goal:** webhooks/callbacks on completion (polling is sufficient for v1);
multi-example output guides (single example in v1); paused-for-clarification
interactive flow (questions are advisory, warnings block unless `force=true`).

## API

### Request

```
POST /api/workflows/build
Content-Type: multipart/form-data
X-Paradigm-Api-Key: <key>                  (required, same gate as /run-and-deploy)
X-Paradigm-Agent-Id: <int>                 (optional)
X-Autosave-Disabled: 1                     (optional, same semantics as today)
```

Multipart form fields:

| Field | Type | Required | Limits | Purpose |
|---|---|---|---|---|
| `description` | text | yes | 10–50 000 chars | Raw workflow definition fed to enhancer + planner |
| `user_input` | text | no (see one-of) | ≤ 10 000 chars | Runtime query passed to the cell executor |
| `files` | file (repeated) | no (see one-of) | 0–20 files, ≤ 200 MB each | Runtime documents attached to execution |
| `output_example_text` | text | no | ≤ 10 000 chars | Free-form output format guide |
| `output_example_files` | file (repeated) | no | 0–5 files, ≤ 200 MB each | Example documents; server uploads + extracts text via `/files/{id}/chunks` |
| `force` | bool | no, default `false` | — | Override enhancer warning gate |

**At-least-one-of rule:** the request must contain `user_input` (after `.strip()`)
**or** at least one `files` entry. Workflows that operate purely on
attachments are legitimate; workflows that need nothing at all are not. A
violation returns `400` before any background work is queued.

### 202 Response

```json
{
  "workflow_id": "11111111-2222-3333-4444-555555555555",
  "status": "running",
  "phase": "enhancing",
  "started_at": "2026-05-15T14:23:01.482Z",
  "status_url": "/api/workflows/11111111-2222-3333-4444-555555555555/deploy-status"
}
```

The `workflow_id` is server-minted (UUID4) at request time so the caller has a
handle the instant the request is accepted — well before the planner has
decided how many cells the workflow contains.

### Status polling

Reuses **the existing `GET /api/workflows/{workflow_id}/deploy-status`**
endpoint. The `DeployJobStatusResponse` model gains additive fields (existing
callers see the same JSON they always have, plus new keys they can ignore):

| New field | When populated | Meaning |
|---|---|---|
| `phase` | always | `enhancing` \| `planning` \| `uploading_files` \| `executing` \| `deploying` \| `completed` \| `failed` |
| `enhancement_questions: List[str]` | after `enhancing` | Advisory — does not block |
| `enhancement_warnings: List[str]` | after `enhancing` | Blocks unless `force=true` |
| `files_uploaded: int` | during `uploading_files` | Runtime files done so far |
| `files_total: int` | during/after `uploading_files` | Total runtime files |
| `plan_total_cells: int` | after `planning` | Mirrors `total_cells` |

All existing fields (`status`, `started_at`, `completed_at`, `cells_completed`,
`total_cells`, `last_event_type`, `error`, `web_url`, `web_url_no_token`,
`web_access_token`, `web_workflow_name`, `web_workflow_description`,
`mcp_url`, `mcp_bearer_token`, `mcp_tool_name`) keep their current meaning.

The endpoint's existing **SHA-256-of-API-key gate** applies unchanged: a job
is bound to the hash of the key that triggered it, and `/deploy-status` 403s
when the polling key doesn't match. This stops a workflow_id leak from
exposing the access/bearer tokens minted on deploy.

## Architecture

### Surface

```
api/main.py
  + @api_router.post("/workflows/build", status_code=202, response_model=BuildAck)
    async def build_workflow(... multipart fields ...): 80 LOC, validates +
    pre-allocates workflow_id + saves DeployJob(phase="enhancing") + spawns
    background task + returns 202.

api/workflow/build_pipeline.py                    (NEW)
  @dataclass
  class InMemoryFile:
      filename: str
      content: bytes

  async def run_build_pipeline(
      *,
      workflow_id: str,
      description: str,
      user_input: str,
      runtime_files: List[InMemoryFile],
      output_example_text: str,
      output_example_files: List[InMemoryFile],
      force: bool,
      api_key: str,
      agent_id: Optional[int],
      cached_tools: Optional[AgentDiscoveryResponse],
      paradigm_tools_hash: Optional[str],
      autosave_disabled: bool,
      public_base: str,
      public_origin: str,
  ) -> None:
      """One coroutine; each phase persists state via deploy_job_store.save().

      No `loaded_saved_workflow_id` / external `attached_files` params — every
      /build call mints a fresh workflow_id, so autosave always inserts.
      """

api/workflow/deploy_jobs.py
  + DeployJob.phase: str = "running"  (default kept for backwards compat with
    plain /run-and-deploy callers; build pipeline overwrites at each step)
  + DeployJob.enhancement_questions, .enhancement_warnings
  + DeployJob.files_uploaded, .files_total
  + DeployJob.plan_total_cells

api/models.py
  + class BuildAck (workflow_id, status, phase, started_at, status_url)
  + DeployJobStatusResponse gains phase, enhancement_questions, .warnings,
    files_uploaded, files_total, plan_total_cells (all optional/defaulted)
```

A new module (`build_pipeline.py`) instead of stuffing more into `main.py` —
`main.py` is already 3 200+ lines and the build pipeline has its own logical
home next to `deploy_jobs.py`.

### `InMemoryFile` and cached tools

Multipart `UploadFile` instances can't survive past the request — Starlette
closes them when the response is sent. The endpoint reads each `UploadFile`
into a small dataclass (`filename: str`, `content: bytes`) once, then hands
the list to the background task. This keeps the upload boundary explicit and
the background task pure-Python.

`cached_tools` and `paradigm_tools_hash` are resolved at request time, before
the 202, using the same helpers as `/run-and-deploy`:

```python
cached_tools = get_cached_discovery(api_key)             # may be None
paradigm_tools_hash = compute_paradigm_tools_hash(cached_tools)
```

Both are passed into the background task and reused across the enhance,
plan, execute, and autosave steps so the pipeline sees a consistent
tool-surface fingerprint end-to-end.

### Pipeline phases

```
[enhancing]
  if output_example_files:
      upload each (Paradigm /files/upload, wait_for_embedding=True)
      for each: GET /files/{id}/chunks  → extracted text
  output_example = build_output_example_string(
      output_example_text, extracted_files
  )       # exact format used by index.html buildOutputExampleString()
  result = WorkflowEnhancer.enhance_workflow_description(
      description, output_example=output_example, available_tools=cached_tools
  )
  job.enhancement_questions = result["questions"]
  job.enhancement_warnings  = result["warnings"]
  deploy_job_store.save(job)
  if result["warnings"] and not force:
      raise BuildAborted("Enhancer flagged warnings — pass force=true to override")
  enhanced_description = result["enhanced_description"]

[planning]
  workflow_context: Dict[str, Any] = {}
  if output_example:
      workflow_context["output_example"] = output_example
  plan = await WorkflowPlanner().create_plan(
      description=enhanced_description,
      context=workflow_context or None,
      output_example=output_example or None,
      available_tools=cached_tools,
  )
  workflow = Workflow(id=workflow_id, name=plan.title or _name_from(description),
                      description=enhanced_description, status="ready",
                      context=workflow_context)
  plan.workflow_id = workflow.id
  for cell in plan.cells: cell.workflow_id = workflow.id
  workflow_executor.store_workflow(workflow)
  workflow_executor.store_workflow_plan(workflow.id, plan)
  job.plan_total_cells = len(plan.cells)
  job.total_cells = len(plan.cells)           # mirrors /run-and-deploy field
  deploy_job_store.save(job)

[uploading_files]
  attached_file_ids: List[int] = []
  job.files_total = len(runtime_files)
  deploy_job_store.save(job)
  for f in runtime_files:                     # sequential — Paradigm rate-limits
      result = await ParadigmClient(api_key).upload_file(
          file_content=f.content, filename=f.filename,
          wait_for_embedding=True,
      )
      attached_file_ids.append(result["id"])
      job.files_uploaded += 1
      deploy_job_store.save(job)
      if not settings.is_vercel:
          save_fixture(result["id"], f.filename, f.content)   # local fixture tee

[executing]
  Reuse the post-trigger logic of `_run_and_deploy_background` in `api/main.py`:
    1. instantiate CellExecutor(paradigm_api_key, agent_id, available_tools=cached_tools)
    2. branch on plan.is_parallel_workflow() → execute_workflow_parallel() vs
       execute_workflow_stepwise(), passing user_input + attached_file_ids
    3. event-pump loop: on each event, mirror cell_completed → job.cells_completed,
       raise on workflow_failed
    4. defensive post-loop check: every cell must be CellStatus.COMPLETED, else
       raise RuntimeError listing the non-completed cells
    5. snapshot baseline (plan.baseline_user_input, baseline_attached_file_ids;
       workflow_executor.store_workflow_plan_baseline) — best-effort, log on failure
    6. autosave hook (_autosave_workflow) gated on autosave_disabled, passing
       attached_files (or None), fallback_attached_file_ids=attached_file_ids,
       paradigm_tools_hash=compute_paradigm_tools_hash(cached_tools)

  To avoid code duplication: factor the post-trigger body of
  `_run_and_deploy_background` into a reusable
  `execute_and_register(workflow_id, user_input, attached_file_ids, api_key,
   agent_id, cached_tools, ...)` helper in `build_pipeline.py`, then call it
  from BOTH `/run-and-deploy` and `/build`. That eliminates the "keep these
  two paths in sync" tax.

[deploying]
  web_reg = await web_gateway.register(workflow_id)
  mcp_reg = mcp_gateway.register(workflow_id)
  job.web_url, .web_url_no_token, .web_access_token, .web_workflow_name,
  .web_workflow_description, .mcp_url, .mcp_bearer_token, .mcp_tool_name
  job.status = "completed"
  job.phase  = "completed"
  job.completed_at = time.time()
  deploy_job_store.save(job)
```

### Phase ordering: plan before upload

Phases run **sequentially**, not in parallel. The chosen order is
`enhancing → planning → uploading_files → executing → deploying`. Two
observations justify it:

1. **Planning is cheaper to fail than uploading.** A 30 s planner LLM call
   that fails wastes less wall-clock and money than 5 Paradigm uploads with
   `wait_for_embedding=True` that fail mid-way. Plan-first is fail-fast in
   practice.
2. **Planning doesn't need file IDs.** `WorkflowPlanner.create_plan` takes
   `description`, `context`, `output_example`, `available_tools` — never
   `attached_file_ids`. So nothing forces upload before plan.

Parallelizing (running upload concurrently with enhance+plan) would shave
seconds when both succeed, but at the cost of orchestration complexity and a
weaker fail-fast story. YAGNI for v1.

### Body-size cap

FastAPI/Starlette streams multipart by default, but a 25-file × 200 MB
worst-case body (~5 GB) is hostile to a memory-bound serverless deploy. The
endpoint enforces a global cap (default **1 GB**) by counting bytes as it
reads each `UploadFile`. Once the cumulative byte count crosses the cap, it
returns `413 Payload Too Large` without spawning a job. The constant lives
next to the per-file 200 MB cap in `api/main.py`.

### Concurrency

- **Pre-allocated workflow_id.** UUID4 minted at request entry; collisions are
  astronomically unlikely and existing `workflow_executor.store_workflow` only
  inserts. The status URL works the instant the 202 returns.
- **No dedupe lock.** Unlike `/run-and-deploy`, every `/build` call starts a
  fresh workflow_id, so there's no natural idempotency key. Multipart retries
  produce distinct workflows. An `idempotency_key` form field is YAGNI for v1.
- **Crash safety.** The detached task carries `_finalize_bg_task_on_crash` as
  a `done_callback`, exactly as `/run-and-deploy` does. Any escape from the
  pipeline's `try/except` lands the job in `phase="failed", status="failed"`.

### Errors

| Failure | Where it lands |
|---|---|
| Validation (missing description, no input, oversized file) | `400`, sync, no job created |
| Auth (missing API key) | `401`, sync, no job created |
| Enhancer raises | `phase="enhancing"`, `status="failed"`, `error=…` |
| Enhancer returns non-empty warnings + `force=false` | `phase="enhancing"`, `status="failed"`, `error="Enhancer flagged warnings — pass force=true to override"`, warnings populated for inspection |
| Output-example file upload/chunk extraction fails | `phase="enhancing"` (since extraction is the first step of that phase), `status="failed"`, `error=…` |
| Planner raises or returns empty cells | `phase="planning"`, `status="failed"` |
| Runtime file upload fails (any) | `phase="uploading_files"`, `status="failed"`, `files_uploaded` reflects partial progress |
| Cell executor emits `workflow_failed` event or leaves a cell non-`COMPLETED` | `phase="executing"`, `status="failed"` |
| Gateway register raises | `phase="deploying"`, `status="failed"` |

Half-built workflow rows stay in storage so a human can hit `/api/workflows/{id}/plan`
to inspect what was built before the failure.

## Decisions and rationale

1. **Always enhance.** No `skip_enhance` opt-out. The frontend's saved-workflow
   fast path is the only case where skipping makes sense, and that's not how
   external callers reach this endpoint. Enhancement on already-polished input
   is near-idempotent.
2. **Enhancer warnings block, questions don't.** Warnings (e.g. "tool X not
   available") almost always mean the workflow will fail downstream;
   blocking saves wasted planner+executor time. Questions ("which workspace?")
   are interpretive — the planner will pick something sensible, the caller
   can see what was unclear and refine on retry.
3. **`force=true` overrides warnings.** Escape hatch for callers who know
   they're past the warning's premise (e.g. they just added the tool).
4. **Single `output_example` (string + files), not multi-card.** Matches the
   `(text, files[])` shape of one WB output-example card. Multi-card support
   is rare and adds multipart-encoding complexity (numbered fields or JSON
   sidecars).
5. **Output-example files extracted server-side via `/files/{id}/chunks`,
   then concatenated using exactly the same format as
   `buildOutputExampleString()` in `index.html`.** Same downstream string,
   same prompt behavior.
6. **Pre-allocated workflow_id returned in 202** — caller doesn't wait for
   the planner to know what to poll.
7. **Reuse `/deploy-status` and `DeployJob`** — extend additively. One
   poll-shape for the caller, one storage system for us.
8. **No webhooks v1.** Polling is enough; callbacks add auth and retry
   complexity. Revisit when a caller asks.
9. **No idempotency key v1.** Each call produces a fresh workflow_id; retries
   are the caller's responsibility.

## Out of scope (explicit YAGNI)

- Streaming (SSE) progress on this endpoint — `/deploy-status` polling covers
  it; the SSE path stays on the existing `/workflows/{id}/execute-stream` for
  the human-in-the-loop UI.
- Webhook / callback URL on completion.
- Multi-example `output_example` (multiple cards).
- File-shaped `output_example` for v2 of the WB pipeline (would require
  enhancer/planner/evaluator to accept structured examples).
- Cancellation API for an in-flight build (existing `/stop` works against the
  workflow_id during the executing phase only).
- Idempotency key for retry-safe builds.
- Per-file metadata (`workspace_id`, `tag_ids`) — Paradigm uploads use the
  caller's default workspace, same as `/files/upload` today.

## Tests

### Unit (no API keys)

- `test_build_validation_rejects_empty_description` — body without
  `description` returns 400.
- `test_build_validation_rejects_short_description` — description < 10 chars
  returns 400.
- `test_build_validation_requires_input_or_files` — empty `user_input` and
  zero `files` returns 400 with a clear message.
- `test_build_validation_rejects_oversized_file` — file > 200 MB returns 413
  before any job is created.
- `test_build_validation_rejects_too_many_files` — 21st runtime file returns
  400.
- `test_build_status_serialization_per_phase` — given a `DeployJob` in each
  of the new phases, `/deploy-status` returns the right `phase`,
  `enhancement_*`, `files_*`, and `plan_total_cells` shapes.
- `test_build_warning_block_unless_force` — pipeline unit test with a fake
  enhancer that returns `warnings=["x"]`; assert `status=failed,
  phase=enhancing` when `force=false`, assert `status` progresses past
  enhancing when `force=true`.

### Integration (requires `LIGHTON_API_KEY` + `ANTHROPIC_API_KEY`)

- `test_build_end_to_end_files_only` — submit description + 1 file, no
  `user_input`; poll until terminal; assert `status=completed`, `web_url`
  populated, `mcp_url` populated, `cells_completed == plan_total_cells`.
- `test_build_end_to_end_text_only` — submit description + `user_input`, no
  files; same terminal-state assertions.
- `test_build_end_to_end_with_output_example_text_and_files` — submit one
  output_example text snippet plus one PDF; assert the planner sees a non-empty
  `output_example` (poke the stored workflow plan's context).
- `test_build_dedupe_not_applied` — two `/build` calls with identical body
  create two distinct `workflow_id`s.
- `test_build_status_auth_gate` — `/deploy-status` with a different
  `X-Paradigm-Api-Key` than the trigger returns 403 (re-verify the existing
  gate didn't regress).

### Failure-injection (uses a fake `ParadigmClient` / fake enhancer)

- `test_build_fails_in_enhancing_when_enhancer_raises`
- `test_build_fails_in_enhancing_when_output_example_chunks_fail`
- `test_build_fails_in_planning_when_planner_raises`
- `test_build_fails_in_uploading_files_when_paradigm_5xx`
- `test_build_fails_in_executing_when_cell_emits_workflow_failed`
- `test_build_fails_in_deploying_when_gateway_register_raises`

Each asserts the terminal `phase` matches the failure point and `error` is a
non-empty string.

## Open questions

None blocking. The following are deferrable:

- Should the 202 also return the workflow's name once the planner has
  produced it? No — name isn't known at 202 time (planner hasn't run yet);
  the caller can read it from `/api/workflows/{id}/plan` after the
  `planning` phase completes, or from the `web_workflow_name` field on
  completion.
- Should output_example file IDs leak to the caller? No — they're throw-away
  text extractors; not surfaced in the status response. Callers can list /
  delete them via `/api/files/*` if cleanup matters.
