"""Browser-level tests for the saved-workflows panel.

Three critical-path scenarios codified from the !4 manual-smoke checklist:

1. ``test_xss_payload_in_workflow_name_is_neutralized`` — regression guard for
   the stored-XSS finding (B1) from the pre-merge security review. Seeds a row
   whose name is an executable HTML payload, drives the user-visible "click
   row to reload" path, and asserts the payload never executes.
2. ``test_load_rename_delete_round_trip`` — the manual smoke that gated MR !4,
   now mechanical: render → click row → confirm description repopulated →
   rename inline → reload → assert persisted → delete → row gone.
3. ``test_saved_workflows_panel_does_not_leak_without_auth`` — regression
   guard for the missing-auth finding (B2). Backend is booted without the
   ``LIGHTON_API_KEY`` env fallback, browser carries no key in localStorage,
   and we assert the panel does not surface the seeded row.

Run once: ``pip install -r requirements-dev.txt && playwright install chromium``.
Run the suite: ``pytest tests/browser``.
"""

from __future__ import annotations

import pytest

# Skip cleanly if pytest-playwright is missing (the conftest already does this
# at module-import, but the redundant guard makes the intent obvious to
# anyone reading just this file).
pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect


# Each scenario is short — the user-visible flows are tight and the assertions
# focus on what the security review explicitly flagged. Keep added scenarios
# in this file similarly short; if a test needs a multi-step helper, lift it
# to conftest.py rather than inlining here.


def test_xss_payload_in_workflow_name_is_neutralized(
    configured_page: Page,
    backend_with_auth,
    seed_workflow,
):
    """A poisoned name must not execute JavaScript when the row is reloaded.

    The XSS sink is the ``addLog`` call inside ``loadSavedWorkflow``: that
    function passes ``record.name`` into a string that ``addLog`` interpolates
    into ``logEntry.innerHTML``. The fix in commit 759197b routes every
    interpolated value through ``escapeHTML`` first. This test fails against
    the pre-fix code (verified at MR-author time by checking out parent of
    the fix and running the suite — see issue #6 acceptance criteria).
    """
    base_url, db_path = backend_with_auth
    payload = "<img src=x onerror=window.__pwned=true>"
    seed_workflow(db_path, name=payload)

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    # Row presence is what tells us the list rendered, not just the panel opened.
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)
    configured_page.click(".saved-workflow-row .saved-workflow-main")
    # Give the addLog calls a beat — they're synchronous post-fetch but the
    # fetch itself is async, so the payload would fire ~immediately after the
    # network round trip. 500ms is generous.
    configured_page.wait_for_timeout(500)

    pwned = configured_page.evaluate("() => window.__pwned")
    assert pwned is None, (
        "XSS payload executed — escapeHTML missing on the addLog interpolation. "
        "See index.html:loadSavedWorkflow + commit 759197b."
    )


def test_load_rename_delete_round_trip(
    configured_page: Page,
    backend_with_auth,
    seed_workflow,
):
    """The pre-merge manual smoke, mechanical. Click load → description fills,
    inline rename → persists across reload → delete → row gone."""
    base_url, db_path = backend_with_auth
    description_text = "End-to-end workflow description used for round-trip test"
    workflow_id = seed_workflow(
        db_path, name="Original name", description=description_text
    )

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)

    # ----- click row → description repopulates ------------------------------
    # The textarea is pre-seeded with example text by an init script in the
    # page (see index.html:7982), so we cannot just check non-empty — we need
    # to wait for the value to actually contain the saved description. expect()
    # auto-retries until the predicate matches or the timeout elapses, which
    # absorbs the async fetch inside loadSavedWorkflow().
    configured_page.click(".saved-workflow-row .saved-workflow-main")
    expect(configured_page.locator("#rawWorkflowDescription")).to_have_value(
        description_text, timeout=5_000
    )

    # ----- inline rename → reload → persists --------------------------------
    configured_page.click(".saved-workflow-action-btn[title='Rename']")
    rename_input = configured_page.locator(".saved-workflow-name-input")
    rename_input.fill("Renamed via browser test")
    rename_input.press("Enter")
    # commitRenameSavedWorkflow fires loadSavedWorkflowsList(); wait for the
    # re-render to put the static span back.
    configured_page.wait_for_selector(f"#saved-name-{workflow_id}", timeout=5_000)
    rendered_name = configured_page.text_content(f"#saved-name-{workflow_id}")
    assert rendered_name == "Renamed via browser test"

    configured_page.reload()
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(f"#saved-name-{workflow_id}", timeout=10_000)
    persisted = configured_page.text_content(f"#saved-name-{workflow_id}")
    assert persisted == "Renamed via browser test", "rename did not persist"

    # ----- delete → row gone ------------------------------------------------
    # Native confirm() dialog — auto-accept it.
    configured_page.once("dialog", lambda d: d.accept())
    configured_page.click(".saved-workflow-action-btn[title='Delete']")
    # Wait for the row to disappear; the empty-state placeholder takes its place.
    expect(configured_page.locator(f"[data-id='{workflow_id}']")).to_have_count(0)


def test_loaded_saved_workflow_renders_cells_and_shows_replay_cta(
    configured_page: Page,
    backend_with_auth,
):
    """Clicking a saved-workflow row must render the saved cells immediately
    (the "render cells on load" item that MR !6 deferred) and surface the
    Replay CTA.

    The previous Regenerate button was folded into the main "Generate" button:
    when a saved workflow is loaded, Generate auto-skips Enhance/Review and
    re-plans from the description. The two-button layout (Replay + Generate)
    replaces the prior three-button (Replay + Regenerate + Run All) layout —
    same capabilities, simpler mental model.

    Failure modes this guards against: regression of the deferred UI work —
    cells stay invisible until Replay is clicked (the pre-fix behavior, which
    leaves users with no preview of what would run), or the Replay CTA gets
    silently dropped during a future refactor. Also: a future regression
    that re-introduces a separate Regenerate button (the deliberate
    simplification documented in the workflow-builder UI cleanup).
    """
    base_url, db_path = backend_with_auth

    # Inline-seed instead of using the shared fixture: we need a cell with all
    # the fields initializeCellProgressDisplay() reads (layer, sublayer_index,
    # inputs_required, outputs_produced, paradigm_tools_used, depends_on,
    # name, description). The shared fixture's stub cell is too thin and
    # would throw a TypeError inside the render path.
    from api.storage import db as storage_db
    from api.storage import saved_workflows as store

    storage_db.init_db(db_path)
    cell = {
        "id": "render-test-cell",
        "step_number": 1,
        "name": "Renderable cell",
        "description": "Cell with enough fields to render in the UI",
        "layer": 1,
        "sublayer_index": 1,
        "depends_on": [],
        "inputs_required": [],
        "outputs_produced": ["result"],
        "paradigm_tools_used": [],
        "generated_code": "result = 1",
        "code_description": "trivial",
        "success_criteria": None,
        "status": "completed",
        "output": "1",
        "execution_time": 0.01,
        "evaluation_score": 1.0,
        "evaluation_attempts": 0,
    }
    store.upsert(
        description="Render-on-load test workflow",
        plan={
            "id": "p",
            "cells": [cell],
            "shared_context_schema": {"result": "int"},
            "status": "completed",
        },
        cells=[cell],
        attached_files=[{"id": 1, "filename": "doc.pdf"}],
        paradigm_tools_hash="seeded-hash",
        db_path=db_path,
    )

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)
    configured_page.click(".saved-workflow-row .saved-workflow-main")

    # Cells should appear without any further user action — that's the gap
    # this test closes. expect() auto-retries to absorb the async fetch.
    expect(configured_page.locator(f"#cell-item-{cell['id']}")).to_be_visible(
        timeout=5_000
    )

    # The cellProgressList should carry the .saved-snapshot styling so users
    # can tell this is a preview, not an active run.
    progress_list_classes = configured_page.evaluate(
        "() => document.getElementById('cellProgressList').className"
    )
    assert "saved-snapshot" in progress_list_classes, (
        f"cellProgressList missing .saved-snapshot class — got: {progress_list_classes!r}"
    )

    # Replay CTA must be visible — that's the "use saved code as-is, no LLM"
    # path. The Replay button sits in the main action row beside Generate
    # (same size, distinct color) so hydrating users don't auto-pilot click
    # Generate when they actually want the no-regen path. The "regen" path
    # lives on the main Generate button now (it auto-skips Enhance/Review
    # when a saved workflow is loaded), so the standalone Regenerate button
    # must NOT exist in the DOM.
    expect(configured_page.locator("#runAllReplayBtn")).to_be_visible()
    assert configured_page.locator("#savedWorkflowsRegenBtn").count() == 0, (
        "Regenerate button should be removed — its behavior is folded into Generate"
    )


def test_generate_on_loaded_saved_workflow_skips_enhance_and_review(
    configured_page: Page,
    backend_with_auth,
):
    """Clicking Generate against a loaded saved workflow must skip the
    Enhance + Review LLM stages. The whole point of folding the old
    Regenerate fast path into Generate was to avoid re-running ~2 LLM
    calls (~10–30s of latency) on a description that was already
    polished by a prior pass.

    Failure modes this guards against:
      (a) the ``if (loadedSavedWorkflowId)`` conditional in
          ``runAllWorkflow`` regresses or gets inverted — Enhance fires
          again. Detected via a ``page.on("request")`` failer.
      (b) the auto-progress UI silently stops marking enhance/review as
          ``skipped`` (purely visual, no functional break, but a
          regression of the user-visible signal that the fast path ran).
      (c) ``continueFromCreate`` is called with the wrong description
          payload (e.g. a future refactor pulls from
          ``pendingEnhancedData`` which is null on this path). The
          ``page.route`` interceptor captures the create-call body and
          asserts the seeded description rides through verbatim.
    """
    base_url, db_path = backend_with_auth

    from api.storage import db as storage_db
    from api.storage import saved_workflows as store

    storage_db.init_db(db_path)
    cell = {
        "id": "skip-enhance-cell",
        "step_number": 1,
        "name": "Stub cell",
        "description": "Cell stub for skip-Enhance/Review behavioral test",
        "layer": 1,
        "sublayer_index": 1,
        "depends_on": [],
        "inputs_required": [],
        "outputs_produced": ["result"],
        "paradigm_tools_used": [],
        "generated_code": "result = 1",
        "code_description": "trivial",
        "success_criteria": None,
        "status": "completed",
        "output": "1",
        "execution_time": 0.01,
        "evaluation_score": 1.0,
        "evaluation_attempts": 0,
    }
    saved_description = "Test workflow body for skip-enhance-review verification"
    store.upsert(
        description=saved_description,
        plan={
            "id": "p",
            "cells": [cell],
            "shared_context_schema": {"result": "int"},
            "status": "completed",
        },
        cells=[cell],
        attached_files=[],
        paradigm_tools_hash="seeded-hash",
        db_path=db_path,
    )

    # Fail-fast handler: any request to the description-enhancement
    # endpoint means the fast path is broken.
    enhance_requests: list[str] = []
    create_request_bodies: list[str] = []

    def on_request(request) -> None:
        if "/enhance-description" in request.url:
            enhance_requests.append(request.url)

    configured_page.on("request", on_request)

    # Stub the workflow-create endpoint so we never hit the LLM. The
    # response shape mirrors what ``continueFromCreate`` reads: ``id``,
    # ``status``, ``plan``, ``cells``.
    def handle_create(route) -> None:
        create_request_bodies.append(route.request.post_data or "")
        route.fulfill(
            status=200,
            content_type="application/json",
            body=(
                '{"id": "test-wf-stub", '
                '"status": "completed", '
                '"plan": {"id": "p", "cells": [], "shared_context_schema": {}}, '
                '"cells": []}'
            ),
        )

    configured_page.route("**/api/workflows-cell-based", handle_create)

    configured_page.go(base_url)
    configured_page.click(".saved-workflows-header")
    configured_page.wait_for_selector(".saved-workflow-row", timeout=10_000)
    configured_page.click(".saved-workflow-row .saved-workflow-main")
    expect(configured_page.locator("#rawWorkflowDescription")).to_have_value(
        saved_description, timeout=5_000
    )

    # Bypass runAllWorkflow's "no test examples" confirm() by seeding
    # one via the page's own helper. The dialog has nothing to do with
    # the behavior under test, and Playwright's dialog plumbing is a
    # flake risk we don't need.
    configured_page.evaluate("() => addUpfrontExample()")

    # Click Generate. The saved-workflow branch should fire because
    # ``loadedSavedWorkflowId`` was set by the row click above.
    configured_page.click("#runAllButton")

    # Wait for the saved-workflow branch to mark Enhance + Review as
    # skipped. ``classList.contains`` rather than full-string match so
    # we don't fight the other classes the element carries.
    configured_page.wait_for_function(
        "() => document.getElementById('autoProgressEnhance')?.classList.contains('skipped')",
        timeout=5_000,
    )
    configured_page.wait_for_function(
        "() => document.getElementById('autoProgressReview')?.classList.contains('skipped')",
        timeout=5_000,
    )

    assert enhance_requests == [], (
        f"Generate fired /enhance-description requests despite saved "
        f"workflow being loaded — fast path is broken. Got: {enhance_requests}"
    )

    assert len(create_request_bodies) == 1, (
        f"Expected exactly one POST to /api/workflows-cell-based, got "
        f"{len(create_request_bodies)}: {create_request_bodies!r}"
    )
    assert saved_description in create_request_bodies[0], (
        f"create-workflow body should contain the saved description "
        f"verbatim (Enhance was skipped, so no rewrite); got: "
        f"{create_request_bodies[0]!r}"
    )


def test_saved_workflows_panel_does_not_leak_without_auth(
    page: Page,
    backend_without_auth,
    seed_workflow,
):
    """B2 regression: backend with no LIGHTON_API_KEY env + browser with no
    localStorage key must not return seeded data. The panel either shows
    the empty-state or surfaces the failure quietly (console warn) — either
    way, the seeded row is not visible to the unauthenticated browser."""
    base_url, db_path = backend_without_auth
    seed_workflow(db_path, name="Should not leak", description="secret payload")

    # Note: using the bare ``page`` fixture, NOT ``configured_page`` — we want
    # NO localStorage key set so getApiHeaders() sends no auth header.
    page.goto(base_url)
    page.click(".saved-workflows-header")
    # Don't wait for a row to appear — the assertion is that one doesn't.
    # 1.5s is enough for the frontend's initial /api/saved-workflows fetch
    # to complete and the panel render to settle.
    page.wait_for_timeout(1_500)

    rows = page.locator(".saved-workflow-row").count()
    assert rows == 0, (
        f"saved-workflows panel rendered {rows} row(s) without an API key — "
        "auth gate is leaking. See api/main.py /api/saved-workflows endpoint + "
        "commit 1012e39."
    )
