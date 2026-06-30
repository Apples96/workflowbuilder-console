"""Browser tests for uploading a workflow-description document.

Covers the new first-section flow (index.html): the user can supply the workflow
description by uploading a file instead of typing. These guard the user-visible
contract:

1. ``test_uploaded_description_document_is_sent_to_enhance`` — attaching a file
   shows the chip, hides the textarea, and "Generate" sends the file as
   ``description_document`` (not typed ``description``) to the enhance endpoint.
   This is the whole point of the feature: the unified send path must route an
   uploaded doc to the backend's document builder.
2. ``test_remove_description_document_restores_textarea`` — the ✕ control detaches
   the doc and restores the textarea, so the two input modes stay mutually
   exclusive and the user can switch back.

Run once: ``pip install -r requirements-dev.txt && playwright install chromium``.
Run the suite: ``pytest tests/browser``.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect


def test_uploaded_description_document_is_sent_to_enhance(
    configured_page: Page,
    backend_with_auth,
):
    """Attach → chip + textarea hidden → Generate sends ``description_document``.

    The enhance call is stubbed (500) so the test stops after capturing the
    request — we assert on what the frontend sent, not on a real LLM round trip.
    """
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    # Auto-accept the "no test examples" confirm() that Generate raises.
    configured_page.on("dialog", lambda d: d.accept())

    configured_page.set_input_files(
        "#descriptionDocInput",
        files=[
            {"name": "spec.txt", "mimeType": "text/plain", "buffer": b"do the thing"}
        ],
    )

    # Chip appears with the filename; the textarea is hidden (mutually exclusive).
    expect(configured_page.locator("#descriptionDocChip")).to_be_visible()
    expect(configured_page.locator("#descriptionDocChipName")).to_have_text("spec.txt")
    expect(configured_page.locator("#rawWorkflowDescription")).to_be_hidden()

    # Stop the pipeline right after the enhance call so we don't hit the LLM.
    configured_page.route(
        "**/workflows/enhance-description",
        lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"detail":"stub"}'
        ),
    )

    with configured_page.expect_request("**/workflows/enhance-description") as req_info:
        configured_page.click("#runAllButton")

    body = json.loads(req_info.value.post_data)
    assert body["description_document"]["filename"] == "spec.txt", body
    assert base64_ok(body["description_document"]["content_base64"])
    # The typed-text field must NOT be sent when a document is attached.
    assert not body.get("description"), body


def test_remove_description_document_restores_textarea(
    configured_page: Page,
    backend_with_auth,
):
    """The ✕ control must detach the doc and bring the textarea back, so the user
    can switch from uploading to typing without reloading."""
    base_url, _ = backend_with_auth
    configured_page.go(base_url)

    configured_page.set_input_files(
        "#descriptionDocInput",
        files=[{"name": "spec.md", "mimeType": "text/markdown", "buffer": b"# spec"}],
    )
    expect(configured_page.locator("#descriptionDocChip")).to_be_visible()
    expect(configured_page.locator("#rawWorkflowDescription")).to_be_hidden()

    configured_page.click("#descriptionDocChip button")

    expect(configured_page.locator("#descriptionDocChip")).to_be_hidden()
    expect(configured_page.locator("#rawWorkflowDescription")).to_be_visible()


def base64_ok(value: str) -> bool:
    """The frontend must send a bare base64 payload (no ``data:`` URL prefix)."""
    import base64

    if not value or value.startswith("data:"):
        return False
    try:
        base64.b64decode(value, validate=True)
        return True
    except Exception:
        return False
