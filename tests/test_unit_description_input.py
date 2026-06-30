"""Unit tests for the workflow-description-document content builder.

These guard the single path that turns a typed description or an uploaded
document into the enhancer's Claude message content (api/workflow/description_input.py).
The behaviors under test are the contract the enhance endpoint relies on:

- text-like input (typed, .txt, .md) collapses to a plain string the enhancer wraps;
- PDF/Word input becomes a native Claude ``document`` block so tables/graphs survive;
- every malformed or unsupported input fails loudly with the right HTTP status,
  never silently degrading.

No API key or network — pure builder logic (plus an optional soffice round-trip).
"""

from __future__ import annotations

import base64
import io
import shutil

import pytest

from api.models import DescriptionDocument, WorkflowDescriptionEnhanceRequest
from api.workflow import description_input
from api.workflow.description_input import (
    MAX_DOCUMENT_BYTES,
    DescriptionDocumentError,
    build_enhancer_content,
)

pytestmark = pytest.mark.unit

# Smallest thing that satisfies the "starts with %PDF" validity check.
_MINIMAL_PDF = b"%PDF-1.4\n%%EOF\n"


def _doc(filename: str, raw: bytes) -> DescriptionDocument:
    return DescriptionDocument(
        filename=filename,
        content_base64=base64.b64encode(raw).decode("ascii"),
    )


def test_typed_text_passes_through_unchanged():
    """Typed text must reach the enhancer verbatim so its existing string-wrapping
    (and all downstream behavior) is unaffected by the new document path."""
    assert build_enhancer_content("search docs then summarize", None) == (
        "search docs then summarize"
    )


def test_txt_and_md_decode_to_text():
    """.txt/.md are the description *as text*; they must collapse to the same
    string form as typed input, not a document block — Claude needs no vision
    for them and the enhancer should wrap them identically."""
    assert build_enhancer_content(None, _doc("spec.txt", b"do the thing")) == (
        "do the thing"
    )
    assert build_enhancer_content(None, _doc("spec.md", b"# Title\n\nbody")) == (
        "# Title\n\nbody"
    )


def test_pdf_becomes_document_block_with_roundtrippable_data():
    """A PDF must be sent as a native Claude document block (media_type
    application/pdf) so its pages — including tables and graphs — are read via
    vision; the base64 payload must round-trip to the original bytes."""
    content = build_enhancer_content(None, _doc("spec.pdf", _MINIMAL_PDF))
    assert isinstance(content, list)
    doc_block = content[0]
    assert doc_block["type"] == "document"
    assert doc_block["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(doc_block["source"]["data"]) == _MINIMAL_PDF
    # A pointer text block must accompany the document (a bare document is not
    # a useful instruction on its own).
    assert any(b.get("type") == "text" for b in content[1:])


def test_unsupported_extension_rejected_400():
    """An unsupported type must fail loudly (400) rather than be misread as text
    or silently dropped."""
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, _doc("spec.xlsx", b"PK\x03\x04stuff"))
    assert exc.value.status_code == 400


def test_pdf_extension_with_non_pdf_bytes_rejected_422():
    """A file claiming to be a PDF but lacking the %PDF marker must be rejected
    (422), not forwarded as a malformed document block that Claude can't parse."""
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, _doc("spec.pdf", b"not a pdf"))
    assert exc.value.status_code == 422


def test_empty_upload_rejected_422():
    """A zero-byte upload carries no description and must fail loudly (422)."""
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, _doc("spec.pdf", b""))
    assert exc.value.status_code == 422


def test_empty_text_document_rejected_422():
    """A whitespace-only text document is effectively no description (422)."""
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, _doc("spec.txt", b"   \n\t "))
    assert exc.value.status_code == 422


def test_oversized_document_rejected_413():
    """Documents above the decoded-size cap must be rejected up front (413) rather
    than failing deep in the API call once base64 expansion blows the request
    limit. Sized off the constant so it tracks the cap if it changes."""
    big = _doc("spec.pdf", b"%PDF" + b"0" * (MAX_DOCUMENT_BYTES + 1))
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, big)
    assert exc.value.status_code == 413


def test_docx_without_libreoffice_returns_503(monkeypatch):
    """When LibreOffice is absent, a .docx upload must surface a 503 (environment
    capability gap), not a 500 crash or a silent lossy text fallback. Guards the
    fail-loud contract on the dev/serverless path where soffice isn't installed."""
    monkeypatch.setattr(description_input, "_soffice_binary", lambda: None)
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, _doc("spec.docx", b"PK\x03\x04 fake docx"))
    assert exc.value.status_code == 503
    assert "LibreOffice" in exc.value.detail


def test_invalid_base64_rejected_400():
    """Corrupt base64 (transport/encoding bug) must surface as 400, not crash."""
    bad = DescriptionDocument(filename="spec.pdf", content_base64="!!!not base64!!!")
    with pytest.raises(DescriptionDocumentError) as exc:
        build_enhancer_content(None, bad)
    assert exc.value.status_code == 400


def test_request_model_requires_exactly_one_source():
    """The enhance request must reject both-or-neither so the server never has to
    guess which description to use — a both/neither request is a caller bug."""
    with pytest.raises(ValueError):
        WorkflowDescriptionEnhanceRequest()  # neither
    with pytest.raises(ValueError):
        WorkflowDescriptionEnhanceRequest(
            description="x", description_document=_doc("a.txt", b"y")
        )  # both
    # Exactly one is accepted.
    assert WorkflowDescriptionEnhanceRequest(description="x").description == "x"
    assert (
        WorkflowDescriptionEnhanceRequest(
            description_document=_doc("a.txt", b"y")
        ).description_document
        is not None
    )


@pytest.mark.skipif(
    not (shutil.which("soffice") or shutil.which("libreoffice")),
    reason="LibreOffice (soffice) not installed — .docx→PDF conversion unavailable",
)
def test_docx_converts_to_pdf_document_block():
    """A Word upload must be converted to a PDF document block (via LibreOffice)
    so its tables/images survive into Claude's vision — the whole reason .docx
    isn't sent as raw text. Skipped where soffice is absent."""
    from docx import Document

    buf = io.BytesIO()
    doc = Document()
    doc.add_heading("Workflow", level=1)
    doc.add_paragraph("Step 1: search documents.")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Check"
    table.rows[0].cells[1].text = "IBAN valid"
    doc.save(buf)

    content = build_enhancer_content(None, _doc("spec.docx", buf.getvalue()))
    assert isinstance(content, list)
    assert content[0]["type"] == "document"
    assert content[0]["source"]["media_type"] == "application/pdf"
    assert base64.b64decode(content[0]["source"]["data"]).startswith(b"%PDF")
