"""HTTP-contract tests for the enhance-description endpoint's document handling.

These lock the wiring between the endpoint, the request model, and the content
builder over real HTTP — without ever reaching Claude. Each case fails at
request validation or the content builder, so no API key spend and no network:

- a malformed/unsupported document must surface the builder's HTTP status
  (DescriptionDocumentError → HTTPException), not a 500 or an LLM call;
- the request model's "exactly one source" rule must reject both/neither at the
  422 validation layer.

The Anthropic key check is satisfied with a dummy value so the request reaches
the document path; the builder rejects the input before any client is created.
"""

import base64

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.config import settings

pytestmark = pytest.mark.unit


@pytest.fixture
def client(monkeypatch):
    # Satisfy validate_anthropic_api_key() without a real key — the requests
    # below never get far enough to construct an Anthropic client.
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key", raising=False)
    return TestClient(app)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def test_unsupported_document_type_returns_400(client):
    """An unsupported upload must come back as a clean 400 from the builder, not
    a 500 — and must not trigger an enhancement call."""
    resp = client.post(
        "/api/workflows/enhance-description",
        json={
            "description_document": {
                "filename": "data.xlsx",
                "content_base64": _b64(b"PK\x03\x04 not a doc"),
            }
        },
    )
    assert resp.status_code == 400, resp.text


def test_pdf_named_file_without_pdf_bytes_returns_422(client):
    """A .pdf upload lacking the %PDF marker must be rejected (422) before it is
    ever forwarded to Claude as a broken document block."""
    resp = client.post(
        "/api/workflows/enhance-description",
        json={
            "description_document": {
                "filename": "spec.pdf",
                "content_base64": _b64(b"definitely not a pdf"),
            }
        },
    )
    assert resp.status_code == 422, resp.text


def test_both_sources_rejected_422(client):
    """Supplying both typed text and a document is a caller bug; the request
    model must reject it at validation (422) rather than silently pick one."""
    resp = client.post(
        "/api/workflows/enhance-description",
        json={
            "description": "do the thing",
            "description_document": {
                "filename": "spec.txt",
                "content_base64": _b64(b"do the thing"),
            },
        },
    )
    assert resp.status_code == 422, resp.text


def test_neither_source_rejected_422(client):
    """An empty request (no text, no document) must fail validation (422)."""
    resp = client.post("/api/workflows/enhance-description", json={})
    assert resp.status_code == 422, resp.text
