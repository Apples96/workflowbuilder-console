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
    expect(configured_page.locator("#packageButton")).to_be_enabled(timeout=10_000)
    expect(configured_page.locator("#deployMcpButton")).to_be_enabled(timeout=10_000)
    expect(configured_page.locator("#mcpPackageButton")).to_be_enabled(timeout=10_000)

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

    configured_page.locator(
        "#savedWorkflowsLoadedBanner .saved-workflows-clear-btn"
    ).click()

    expect(configured_page.locator("#deployWebButton")).to_be_disabled(timeout=10_000)
    expect(configured_page.locator("#packageButton")).to_be_disabled(timeout=10_000)
    expect(configured_page.locator("#deployMcpButton")).to_be_disabled(timeout=10_000)
    expect(configured_page.locator("#mcpPackageButton")).to_be_disabled(timeout=10_000)
