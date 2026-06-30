# Enable export options on saved-workflow load (no run required) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When the user loads a saved workflow, immediately enable 🌐 Deploy as Web App, 📦 Download Workflow Package, 🚀 Deploy as MCP Server, and 🔧 Download MCP Package — without requiring file re-attachment or a workflow run. 📄 Download Report remains gated on a real run.

**Architecture:** Pure frontend change in `index.html`. After `loadSavedWorkflow()` finishes populating JS state, fire `POST /saved-workflows/{id}/hydrate` (LLM-free — just deserializes saved cells into the in-memory `workflow_executor`). On 200, set `currentWorkflowId` from the response and enable the four code-only export buttons + reveal the Export Options panel. On 409 (drift), keep them disabled and surface a warning. `clearLoadedSavedWorkflow()` symmetrically tears the state back down. Backend is unchanged — the hydrate endpoint and all four export endpoints already do what's needed.

**Tech Stack:** Vanilla JS in `index.html` (no build step). Playwright (`pytest-playwright`) for the browser test under `tests/browser/`.

**Spec:** `docs/superpowers/specs/2026-05-12-enable-exports-on-saved-workflow-load-design.md`

---

## File Structure

- **Modify:** `index.html`
  - `loadSavedWorkflow(id)` at line 6430 — add proactive hydrate call + button-enable + panel-reveal at the end.
  - `clearLoadedSavedWorkflow()` at line 6518 — add symmetric teardown.
- **Create:** `tests/browser/test_load_enables_exports.py` — Playwright scenario asserting the four buttons enable on load and Download Report stays disabled.

No backend changes. No new files outside the test.

---

## Task 1: Browser test for the happy path (TDD — failing first)

**Files:**
- Create: `tests/browser/test_load_enables_exports.py`

This test fails against `main` because `loadSavedWorkflow` does not currently enable the export buttons or reveal the panel.

- [ ] **Step 1: Write the failing test**

Create `tests/browser/test_load_enables_exports.py` with the following content:

```python
"""Browser test: loading a saved workflow enables the code-only export buttons.

Regression guard for the UX issue where exports required a full Replay
(re-attach files + execute) before becoming clickable. The four buttons that
only need cell code (Deploy Web App, Download Workflow Package, Deploy MCP
Server, Download MCP Package) must enable as soon as the saved row is
loaded; 📄 Download Report remains gated on a completed run.

Boots the same in-process backend pattern as ``test_saved_workflows.py``;
relies on the shared ``configured_page``, ``backend_with_auth``, and
``seed_workflow`` fixtures in ``conftest.py``.
"""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect


def test_loading_saved_workflow_enables_code_only_exports(
    configured_page: Page,
    backend_with_auth,
    seed_workflow,
):
    """Click a saved row → 4 code-only export buttons enable, Report stays disabled.

    Hydrate (no LLM, just deserialization) runs in the background of
    ``loadSavedWorkflow``. Once it returns 200, the four buttons must
    drop their ``disabled`` attribute and the Export Options panel must
    become visible. Report stays disabled because it needs a real run.
    """
    base_url, db_path = backend_with_auth
    seed_workflow(db_path, name="Exportable workflow")

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)
    configured_page.click(".saved-workflow-row .saved-workflow-main")

    # Hydrate is a single POST with no LLM — finishes well under 5s, but give
    # generous headroom so a slow CI machine doesn't flake.
    expect(configured_page.locator("#deployWebButton")).to_be_enabled(timeout=10_000)
    expect(configured_page.locator("#packageButton")).to_be_enabled()
    expect(configured_page.locator("#deployMcpButton")).to_be_enabled()
    expect(configured_page.locator("#mcpPackageButton")).to_be_enabled()

    # Container must be visible — it starts display:none and is revealed by
    # both the workflow_completed SSE handler AND (after this change) by the
    # successful hydrate-on-load path.
    expect(configured_page.locator("#workflowDownloadButtons")).to_be_visible()

    # Download Report still needs a run — assertion guards against
    # accidentally relaxing the gate while wiring up the others.
    expect(configured_page.locator("#reportButton")).to_be_disabled()


def test_clearing_loaded_workflow_redisables_exports(
    configured_page: Page,
    backend_with_auth,
    seed_workflow,
):
    """Click ✕ on the loaded-banner → the 4 code-only buttons disable again.

    Why this matters: the next thing a user does is often "Generate" a fresh
    workflow. We must not leave the stale hydrated ``currentWorkflowId``
    wired into the export buttons, or clicking Deploy would ship the
    previously-loaded saved workflow.
    """
    base_url, db_path = backend_with_auth
    seed_workflow(db_path, name="Exportable workflow")

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)
    configured_page.click(".saved-workflow-row .saved-workflow-main")

    # Wait for the load+hydrate to finish before we tear it down.
    expect(configured_page.locator("#deployWebButton")).to_be_enabled(timeout=10_000)

    configured_page.click(".saved-workflows-clear-btn")

    expect(configured_page.locator("#deployWebButton")).to_be_disabled()
    expect(configured_page.locator("#packageButton")).to_be_disabled()
    expect(configured_page.locator("#deployMcpButton")).to_be_disabled()
    expect(configured_page.locator("#mcpPackageButton")).to_be_disabled()
```

- [ ] **Step 2: Run the test to verify it fails**

```bash
cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder/.claude/worktrees/website-rerun
pytest tests/browser/test_load_enables_exports.py -v
```

Expected: **2 tests FAIL.** The first fails the `#deployWebButton` to_be_enabled assertion (button stays disabled because `loadSavedWorkflow` doesn't enable it). The second fails the same way before it ever gets to the clear-button assertion.

If pytest-playwright is missing the suite will `importorskip`. That counts as "not failing for the right reason" — install it first:

```bash
pip install -r requirements-dev.txt && playwright install chromium
```

- [ ] **Step 3: Commit the failing test**

```bash
git add tests/browser/test_load_enables_exports.py
git commit -m "$(cat <<'EOF'
test(browser): assert saved-workflow load enables code-only exports

Failing TDD guard before the fix. Asserts the four code-only buttons
(deploy web, package, deploy MCP, MCP package) enable as soon as a saved
row is clicked, the export panel becomes visible, and Download Report
stays disabled because it still needs a real run. Companion test
verifies the ✕ clear-button tears the enabled state back down so a
subsequent Generate run doesn't accidentally export the stale workflow.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 2: Hydrate-on-load in `loadSavedWorkflow`

**Files:**
- Modify: `index.html` — inside `loadSavedWorkflow(id)`, currently ends at line 6498.

The pattern mirrors the existing hydrate call inside `replaySavedWorkflow` (lines 6588–6650) but with `attached_file_ids: []` (no files attached at preview time) and no execute-stream follow-up.

- [ ] **Step 1: Find the insertion point**

Read `index.html` lines 6484–6498 — the block that renders the saved-snapshot cells and closes `loadSavedWorkflow`'s `try`. The hydrate call goes immediately before the closing `}` of the `try` block (just after the existing `progressList.classList.add('saved-snapshot');` block).

- [ ] **Step 2: Apply the edit**

Edit `index.html`, replacing the existing block:

```javascript
                // Render the saved cells immediately so the user sees what
                // would run before they pick Replay or Generate. The
                // .saved-snapshot class on #cellProgressList signals "preview,
                // not active run" and is cleared by replay/generate before
                // execution actually starts.
                if (Array.isArray(currentCells) && currentCells.length > 0) {
                    initializeCellProgressDisplay();
                    const progressList = document.getElementById('cellProgressList');
                    if (progressList) progressList.classList.add('saved-snapshot');
                }
            } catch (err) {
                addLog(`❌ Failed to reload saved workflow: ${escapeHTML(err.message || '')}`, 'error');
                alert(`Failed to reload saved workflow: ${err.message}`);
            }
        }
```

with:

```javascript
                // Render the saved cells immediately so the user sees what
                // would run before they pick Replay or Generate. The
                // .saved-snapshot class on #cellProgressList signals "preview,
                // not active run" and is cleared by replay/generate before
                // execution actually starts.
                if (Array.isArray(currentCells) && currentCells.length > 0) {
                    initializeCellProgressDisplay();
                    const progressList = document.getElementById('cellProgressList');
                    if (progressList) progressList.classList.add('saved-snapshot');
                }

                // Hydrate proactively so the code-only export buttons enable
                // without requiring file re-attachment and a Replay. Hydrate
                // makes no LLM calls — it just deserializes the saved cells
                // into workflow_executor. The four exports that only need
                // cell code (Deploy Web/MCP, Download Package/MCP Package)
                // can run off that immediately; Download Report stays
                // disabled because it needs a completed run's output.
                await hydrateForExportPreview(id);
            } catch (err) {
                addLog(`❌ Failed to reload saved workflow: ${escapeHTML(err.message || '')}`, 'error');
                alert(`Failed to reload saved workflow: ${err.message}`);
            }
        }

        async function hydrateForExportPreview(savedId) {
            // attached_file_ids=[] is intentional: hydrate uses it only for
            // stale-file-ID warnings, which are advisory on this preview path
            // (the user will re-attach before Replay). Tools-hash echo follows
            // the same pattern as replaySavedWorkflow so drift is caught.
            const body = { attached_file_ids: [] };
            if (window.paradigmToolsHash) {
                body.paradigm_tools_hash = window.paradigmToolsHash;
            }

            let response, data;
            try {
                ({ response, data } = await loggedFetch(
                    `${API_BASE}/saved-workflows/${savedId}/hydrate`,
                    {
                        method: 'POST',
                        headers: getApiHeaders(),
                        body: JSON.stringify(body)
                    },
                    'HYDRATE SAVED WORKFLOW (PREVIEW)'
                ));
            } catch (err) {
                addLog(`⚠️ Export options unavailable — hydrate failed: ${escapeHTML(err.message || '')}. Click ▶ Replay or ▶ Generate to recover.`, 'warning');
                return;
            }

            if (response.status === 409) {
                const blockers = (data && data.detail && data.detail.blockers) || [];
                const codes = blockers.map(b => b.code || 'unknown').join(', ') || 'unknown';
                addLog(`⚠️ Export options disabled — saved workflow drift detected: ${escapeHTML(codes)}. Click ▶ Replay to force-recover or ▶ Generate to rebuild.`, 'warning');
                return;
            }

            if (!response.ok) {
                const detail = (data && data.detail) || `HTTP ${response.status}`;
                addLog(`⚠️ Export options unavailable — hydrate returned ${escapeHTML(String(detail))}.`, 'warning');
                return;
            }

            currentWorkflowId = data.workflow_id;

            // Non-blocking advisories from the server (legacy fields,
            // stale-file-ID scan). Logged as info so the user sees them
            // without the alarm tone of a real warning.
            const warnings = data.warnings || [];
            for (const w of warnings) {
                addLog(`ℹ️ ${escapeHTML(w.code)}: ${escapeHTML(w.message || '')}`, 'info');
            }

            const exportPanel = document.getElementById('workflowDownloadButtons');
            if (exportPanel) exportPanel.style.display = 'block';
            document.getElementById('packageButton').disabled = false;
            document.getElementById('mcpPackageButton').disabled = false;
            document.getElementById('deployMcpButton').disabled = false;
            document.getElementById('deployWebButton').disabled = false;
            // Report button intentionally NOT enabled — it needs a real run.

            addLog('📤 Export options ready (Deploy / Package / MCP). Run the workflow once to enable Download Report.', 'response');
        }
```

- [ ] **Step 3: Run the first browser test to verify the load path now passes**

```bash
pytest tests/browser/test_load_enables_exports.py::test_loading_saved_workflow_enables_code_only_exports -v
```

Expected: **PASS** — four buttons enabled, Export Options panel visible, Report still disabled. The second test (`test_clearing_loaded_workflow_redisables_exports`) still fails because Task 3 hasn't tightened `clearLoadedSavedWorkflow` yet.

- [ ] **Step 4: Commit**

```bash
git add index.html
git commit -m "$(cat <<'EOF'
feat(ui): enable code-only exports on saved-workflow load

Calls /saved-workflows/{id}/hydrate from loadSavedWorkflow so
currentWorkflowId is set without a Replay round trip. The four export
endpoints that only need cell code (Deploy Web/MCP, Download
Package/MCP Package) become clickable immediately; 📄 Download Report
stays disabled until a real run completes.

Hydrate makes no LLM calls — it just deserializes the saved plan + cells
into workflow_executor. Drift (409 schema_version / paradigm_tools_hash
mismatch) leaves the buttons disabled with a warning rather than
auto-forcing, so a divergent saved workflow can't quietly ship into a
deployed package.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 3: Symmetric teardown in `clearLoadedSavedWorkflow`

**Files:**
- Modify: `index.html:6518-6528` — `clearLoadedSavedWorkflow()`.

Without this, clicking ✕ leaves `currentWorkflowId` pointing at the hydrated workflow. The four buttons would stay enabled and a subsequent fresh "Generate" run could ship the stale workflow when the user clicks Deploy.

- [ ] **Step 1: Apply the edit**

Edit `index.html`, replacing the existing `clearLoadedSavedWorkflow` block:

```javascript
        function clearLoadedSavedWorkflow() {
            loadedSavedWorkflowId = null;
            const banner = document.getElementById('savedWorkflowsLoadedBanner');
            if (banner) banner.style.display = 'none';
            const replayBtn = document.getElementById('savedWorkflowsReplayBtn');
            if (replayBtn) replayBtn.style.display = 'none';
            // Remove the snapshot styling so a subsequent fresh run isn't
            // visually labeled as a saved preview.
            const progressList = document.getElementById('cellProgressList');
            if (progressList) progressList.classList.remove('saved-snapshot');
        }
```

with:

```javascript
        function clearLoadedSavedWorkflow() {
            loadedSavedWorkflowId = null;
            const banner = document.getElementById('savedWorkflowsLoadedBanner');
            if (banner) banner.style.display = 'none';
            const replayBtn = document.getElementById('savedWorkflowsReplayBtn');
            if (replayBtn) replayBtn.style.display = 'none';
            // Remove the snapshot styling so a subsequent fresh run isn't
            // visually labeled as a saved preview.
            const progressList = document.getElementById('cellProgressList');
            if (progressList) progressList.classList.remove('saved-snapshot');

            // Tear down the export state that loadSavedWorkflow stood up via
            // hydrate. Without this, a subsequent Generate run would inherit
            // the stale hydrated workflow_id and ship the wrong code on
            // Deploy / Download.
            currentWorkflowId = null;
            const exportPanel = document.getElementById('workflowDownloadButtons');
            if (exportPanel) exportPanel.style.display = 'none';
            const packageBtn = document.getElementById('packageButton');
            if (packageBtn) packageBtn.disabled = true;
            const mcpPackageBtn = document.getElementById('mcpPackageButton');
            if (mcpPackageBtn) mcpPackageBtn.disabled = true;
            const deployMcpBtn = document.getElementById('deployMcpButton');
            if (deployMcpBtn) deployMcpBtn.disabled = true;
            const deployWebBtn = document.getElementById('deployWebButton');
            if (deployWebBtn) deployWebBtn.disabled = true;
            // Report button is already disabled in every state that reaches
            // this function, so we leave it alone.
        }
```

- [ ] **Step 2: Run the full test file to verify both tests pass**

```bash
pytest tests/browser/test_load_enables_exports.py -v
```

Expected: **2 PASS.**

- [ ] **Step 3: Commit**

```bash
git add index.html
git commit -m "$(cat <<'EOF'
fix(ui): clear hydrated workflow id when detaching saved workflow

clearLoadedSavedWorkflow now also drops currentWorkflowId, hides the
Export Options panel, and re-disables the four code-only export
buttons. Without this, clicking ✕ on the loaded-banner left the stale
hydrated id wired into Deploy/Download, so a subsequent fresh Generate
run could ship the previously-loaded saved workflow.

Co-Authored-By: Claude Opus 4.7 (1M context) <noreply@anthropic.com>
EOF
)"
```

---

## Task 4: Verify no regressions in the rest of the saved-workflow flow

The existing `tests/browser/test_saved_workflows.py` covers the XSS fix, the load/rename/delete round-trip, and the no-auth leak guard. The hydrate-on-load change runs inside `loadSavedWorkflow`, which all three tests exercise — so a regression there will surface here.

- [ ] **Step 1: Run the full browser suite**

```bash
pytest tests/browser -v
```

Expected: **all tests PASS** (`test_saved_workflows.py` 3 tests + `test_load_enables_exports.py` 2 tests = 5 total).

If `test_xss_payload_in_workflow_name_is_neutralized` fails, the new hydrate path is interpolating a user-controlled string into `innerHTML` somewhere. The new code uses `escapeHTML` on every interpolated value already; check that any added log line you might have edited still wraps interpolated values.

- [ ] **Step 2: Run the lint check (mirrors the CI gate)**

```bash
ruff check api/ tests/
```

Expected: **no errors.**

- [ ] **Step 3: Quick manual sanity walkthrough**

Boot the backend, open the UI, and walk through the spec's 8 manual scenarios:

```bash
cd api && uvicorn main:app --reload
```

In another terminal / browser tab:

1. Load a saved workflow → the 4 buttons enable within a second, Download Report stays disabled, "📤 Export options ready" log appears.
2. Click 📦 Download Workflow Package → ZIP downloads.
3. Click 🌐 Deploy as Web App → deploy panel/URL appears.
4. Click 🚀 Deploy as MCP Server → URL + bearer token surface.
5. Click 🔧 Download MCP Package → ZIP downloads.
6. Click ✕ on the loaded-workflow banner → the 4 buttons disable again, Export Options panel hides.
7. (Optional, requires drift) Load the same workflow against a backend with `CURRENT_SCHEMA_VERSION` bumped → drift warning appears, buttons stay disabled.
8. Replay the workflow (with files re-attached) → Download Report enables alongside the others on completion.

This step is for human verification only; nothing to commit.

---

## Self-Review

**Spec coverage check:**

| Spec section | Covered by |
|---|---|
| Problem / Goal | Tasks 1–3 |
| `loadSavedWorkflow` hydrate call | Task 2 |
| 200 path: set `currentWorkflowId`, enable 4 buttons, reveal panel, log line | Task 2 |
| 409 path: keep buttons disabled, log drift warning, no auto-force | Task 2 |
| Other-error path: single warning log, preview intact | Task 2 |
| Non-blocking warnings logged as info | Task 2 |
| `clearLoadedSavedWorkflow` tear-down | Task 3 |
| Repeat row-clicks always re-hydrate | Task 2 (no caching layer added) |
| `loggedFetch` wrapper with `HYDRATE SAVED WORKFLOW (PREVIEW)` label | Task 2 |
| Manual scenarios 1–8 | Task 4 (Step 3) |
| Browser test for no-attachments-export-enabled | Task 1 |

**Placeholder scan:** No TBD/TODO/"add appropriate X" entries; every code-changing step shows the full replacement code.

**Type / identifier consistency:**
- Buttons referenced: `packageButton`, `mcpPackageButton`, `deployMcpButton`, `deployWebButton`, `reportButton` — match the IDs in `index.html:2744-2767`.
- Container: `workflowDownloadButtons` — matches `index.html:2741`.
- Helpers: `loggedFetch`, `getApiHeaders`, `addLog`, `escapeHTML`, `window.paradigmToolsHash`, `API_BASE`, `currentWorkflowId` — all match the existing globals in `index.html`.
- New helper name: `hydrateForExportPreview` — used in both Task 2's call site and definition.

---

## Execution notes

- Total expected diff: ~80 lines added in `index.html`, ~70 lines added in `tests/browser/test_load_enables_exports.py`.
- No new dependencies, no migrations, no backend changes.
- The browser test suite is gated by `pytest.importorskip("playwright.sync_api")` — if the environment lacks Playwright the new tests skip cleanly, same as the existing ones.
