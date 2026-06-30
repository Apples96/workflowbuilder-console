# Enable export options on saved-workflow load (no run required)

**Status:** draft
**Author:** milo
**Date:** 2026-05-12

## Problem

Today, loading a saved workflow from the side panel populates the description editor and the cell preview, but the **Export Options** strip (📄 Download Report, 🌐 Deploy as Web App, 📦 Download Workflow Package, 🚀 Deploy as MCP Server, 🔧 Download MCP Package) stays disabled. The user must first re-attach example files, click ▶ Replay, and wait for execution to complete before any export action becomes available. This is unnecessary friction for the common case of "I just want to share / deploy / download a workflow I already built and saved."

## Goal

Make the four code-only export actions available **immediately** after a saved workflow is loaded — no file re-attachment, no execution. Keep 📄 Download Report disabled until a real run produces output.

## Non-goals

- Changing the export endpoints themselves (they already work fine off an in-memory workflow_id).
- Changing the Replay flow.
- Persisting deploy registrations across server restarts.
- Multi-tenant scoping for hydrate (already out of scope per the existing hydrate endpoint comment).

## Root cause

Each export endpoint (`/api/workflow/generate-package/{wid}`, `/api/workflow/generate-mcp-package/{wid}`, `/api/workflow/deploy-mcp/{wid}`, `/api/workflow/deploy-web/{wid}`) gates on `workflow_executor.get_workflow(workflow_id)` resolving to an in-memory `Workflow` whose cells carry `generated_code`. The frontend tracks this as the `currentWorkflowId` global.

`loadSavedWorkflow()` (`index.html:6430`) currently only stores `loadedSavedWorkflowId` (the saved-row ID, NOT the runtime ID) and never calls `/saved-workflows/{id}/hydrate`, so `currentWorkflowId` stays `null` until the user clicks Replay. All four export buttons are wired to `currentWorkflowId`, so they appear disabled.

The hydrate endpoint already does exactly the work needed — it deserializes the saved plan + cells into a fresh `workflow_executor` entry with `use_saved_code=True`, returns the new `workflow_id`, and makes zero LLM calls. It just isn't called on row-click today.

## Design

### Approach

In `loadSavedWorkflow()`, after the existing JS state population, fire `POST /saved-workflows/{id}/hydrate` proactively. Treat hydrate failures as non-fatal for the preview — the user can still read the description and cell list — but only enable the export buttons on a clean 200.

### Frontend changes (index.html only)

1. **`loadSavedWorkflow(id)` (around line 6493, after the existing cell-preview block):**
   - Build the same hydrate body that `replaySavedWorkflow` uses, minus files: `{ paradigm_tools_hash: window.paradigmToolsHash, attached_file_ids: [] }`. (We pass `[]` because no files are attached at preview time. The server's `_scan_for_stale_file_id_literals` helper turns this into warnings only; we'll log them as info, not errors.)
   - `POST` to `/saved-workflows/{savedId}/hydrate` with `force=false`.
   - **On 200:**
     - `currentWorkflowId = data.workflow_id`
     - Enable: `packageButton`, `mcpPackageButton`, `deployMcpButton`, `deployWebButton`. **Leave `reportButton` disabled.**
     - Log: `📤 Export options ready (Deploy / Package / MCP) — Run the workflow once to enable Download Report.`
     - Surface non-blocking warnings (stale-file-ID, legacy_tools_hash_missing, legacy_schema_version_missing) as `info` log lines — these are informational only on the export path.
   - **On 409 (drift blockers):**
     - Log: `⚠️ Export disabled — saved workflow drift detected: <codes>. Click ▶ Replay to force-recover or ▶ Generate to rebuild.`
     - Leave the four buttons disabled. Do **not** auto-force; the user explicitly opted into "preview load," not "force-deploy."
   - **On other errors (network, 404, 5xx):**
     - Log a single `warning` line. Preview state remains intact. Buttons disabled.

2. **`clearLoadedSavedWorkflow()` (around line 6518):**
   - Add: `currentWorkflowId = null;`
   - Add: disable `packageButton`, `mcpPackageButton`, `deployMcpButton`, `deployWebButton`. (Don't touch `reportButton` — it's already disabled coming into this state.)
   - Why: when the user clears the loaded saved workflow and starts a fresh "Generate" run, we don't want stale exports pointing at the previously-hydrated in-memory workflow.

3. **Repeat row-clicks:** Each call to `loadSavedWorkflow` simply runs the hydrate again, replacing `currentWorkflowId` with the freshly returned ID. No caching — hydrate is cheap (no LLM, just deserialization), and a fresh ID per click avoids stale-state bugs. The previously hydrated in-memory workflow is left to age out of `workflow_executor` naturally.

### Backend changes

**None.** The hydrate endpoint, the workflow_executor in-memory store, and all four export endpoints already do what we need. This is a pure frontend change.

### What stays the same

- The Replay path (`replaySavedWorkflow`) is untouched. It still re-hydrates (replacing `currentWorkflowId` with a fresh ID before driving `/execute-stream`); the only observable change is that `currentWorkflowId` was already set going in. That's fine — hydrate is idempotent at the saved-row level and the returned `workflow_id` is always a fresh one.
- File re-attachment is still required for Replay (cells need the file IDs to actually execute).
- The Download Report button still requires a completed run. Its enablement points stay in the `workflow_completed` SSE handler and in the single-cell completion paths.

## Error handling and observability

- Hydrate-on-load failures are **non-fatal**. The preview keeps working; only the export buttons stay disabled.
- All hydrate outcomes log via `addLog` with appropriate severity (`response` for success, `info` for non-blocking warnings, `warning` for blocked drift, `error` only for unrecoverable failure).
- Use the existing `loggedFetch` wrapper so the hydrate POST shows up in the network-log panel alongside Replay's, with a distinct label like `HYDRATE SAVED WORKFLOW (PREVIEW)`.

## Testing

### Manual (primary — backend already covered by existing hydrate tests)

1. Load a saved workflow → confirm the four buttons enable within a second, Download Report stays disabled.
2. Click 📦 Download Workflow Package without re-attaching files → expect a ZIP download.
3. Click 🌐 Deploy as Web App → expect the deploy modal/URL.
4. Click 🚀 Deploy as MCP Server → expect URL + bearer token.
5. Click 🔧 Download MCP Package → expect a ZIP download.
6. Click the "Clear loaded" / X on the loaded-workflow banner → confirm the four buttons disable again.
7. Trigger drift (downgrade `CURRENT_SCHEMA_VERSION` locally) → load a saved workflow → confirm buttons stay disabled and the drift warning appears in the log.
8. Run the workflow (Replay) → confirm Download Report now enables alongside the others.

### Browser tests (opt-in, `tests/browser/`)

Add a scenario to the existing Playwright suite: load a saved workflow without attachments, assert that `#deployWebButton`, `#packageButton`, `#mcpPackageButton`, `#deployMcpButton` lose their `disabled` attribute and that `#reportButton` still carries it.

## Risks

- **In-memory workflow churn:** every row click creates a new entry in `workflow_executor`. Acceptable — the store is in-memory only and entries are small. If this ever becomes a concern, add a TTL eviction in `workflow_executor`; that's a separate concern.
- **Drift quietly leaking into deployed packages:** mitigated by the "Keep disabled on 409" policy. The user has to explicitly recover (Replay-force or Generate) before exporting, which is the same gate that already exists for replaying.
- **Confusion about Download Report staying disabled while others enable:** mitigated by the explicit log line on hydrate success ("Run the workflow once to enable Download Report").

## Open questions

None at design time.

## Implementation order

1. Implement `loadSavedWorkflow` hydrate-on-load and `clearLoadedSavedWorkflow` button-disable.
2. Manual walkthrough of the 8 test scenarios above.
3. Add browser test for the no-attachments-export-enabled path.
