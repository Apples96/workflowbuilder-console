"""Why: the PDF renderer is the deliverable the user actually downloads.
Smoke-parsing the output catches catastrophic regressions (bad bytes, missing
sections) without locking the layout pixel-for-pixel."""

from datetime import datetime, timezone
from io import BytesIO

import pytest
from pypdf import PdfReader

from api.reporting.payload import CellReport, InputFile, ReportPayload
from api.reporting.render_pdf import render_pdf

pytestmark = pytest.mark.unit


def _payload() -> ReportPayload:
    return ReportPayload(
        workflow_name="UGAP DC4 Compliance",
        workflow_description="Validate sub-contracting paperwork.",
        workflow_id="wf-1",
        run_id="ex-1",
        user_input="Check the DC4 against rules.",
        input_files=[InputFile(filename="DC4.pdf", kind="dc4_file")],
        status="completed",
        started_at=datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 5, 7, 12, 5, tzinfo=timezone.utc),
        execution_time_seconds=300.0,
        cells=[
            CellReport(
                index=1,
                name="extract_buyer_info",
                description="Pull buyer name and SIRET from the DC4.",
                layer=1,
                status="completed",
                execution_time_seconds=12.3,
                input_variables={"user_input": "Check the DC4 against rules."},
                output_variables={"buyer_name": "ACME", "siret": "12345"},
                console_output="CELL_OUTPUT: starting\nCELL_OUTPUT: done",
            ),
            CellReport(
                index=2,
                name="generate_report",
                description="Compose the recap.",
                layer=2,
                status="completed",
                execution_time_seconds=4.1,
                input_variables={"buyer_name": "ACME"},
                output_variables={"recap": "## Result\n- Buyer: ACME\n- SIRET: 12345"},
            ),
        ],
        final_output_variables={"recap": "## Result\n- Buyer: ACME\n- SIRET: 12345"},
        generated_at=datetime(2026, 5, 7, 12, 5, tzinfo=timezone.utc),
    )


def test_render_pdf_returns_pdf_bytes():
    """Why: the FastAPI/Django response sets ``application/pdf``; the bytes
    must actually start with the PDF magic header or browsers will refuse."""
    filename, data = render_pdf(_payload())
    assert filename.endswith(".pdf")
    assert data[:5] == b"%PDF-"


def test_render_pdf_contains_expected_section_headings():
    """Why: every report layout assumption (Annex A/B existence, cell names,
    workflow name) is load-bearing for the audit narrative; absence means
    a section is silently missing."""
    _, data = render_pdf(_payload())
    reader = PdfReader(BytesIO(data))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    for needle in [
        "UGAP DC4 Compliance",
        "Final result",
        "Annex A",
        "Annex B",
        "extract_buyer_info",
        "generate_report",
        "Buyer: ACME",
    ]:
        assert needle in full_text, f"missing in PDF: {needle!r}"


def test_render_pdf_filename_includes_workflow_slug_and_run_id():
    """Why: users download many reports; the filename must self-identify or
    they end up overwriting each other."""
    filename, _ = render_pdf(_payload())
    assert "ugap" in filename.lower() or "dc4" in filename.lower()
    assert "ex-1" in filename
