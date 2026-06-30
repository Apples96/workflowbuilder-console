"""Why: DOCX is the second deliverable; users open these in Word and the
file must round-trip without 'corrupted document' dialogs. Smoke-parsing with
python-docx catches both invalid bytes and missing sections."""

from datetime import datetime, timezone
from io import BytesIO

import pytest
from docx import Document

from api.reporting.payload import CellReport, InputFile, ReportPayload
from api.reporting.render_docx import render_docx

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
                output_variables={"buyer_name": "ACME"},
            ),
        ],
        final_output_variables={"recap": "## Result\n- Buyer: ACME"},
        generated_at=datetime(2026, 5, 7, 12, 5, tzinfo=timezone.utc),
    )


def test_render_docx_returns_valid_docx():
    """Why: a corrupted DOCX surfaces as 'cannot be opened' in Word; this
    catches that class of bug at CI time, not at user demo time."""
    filename, data = render_docx(_payload())
    assert filename.endswith(".docx")
    doc = Document(BytesIO(data))
    paragraphs = [p.text for p in doc.paragraphs]
    text = "\n".join(paragraphs)
    for needle in [
        "UGAP DC4 Compliance",
        "Final result",
        "Annex A",
        "Annex B",
        "extract_buyer_info",
    ]:
        assert needle in text, f"missing in DOCX: {needle!r}"


def test_render_docx_has_metadata_table():
    """Why: Annex A renders metadata as a real table for scannability; if the
    table disappears the layout silently degrades to a wall of paragraphs."""
    _, data = render_docx(_payload())
    doc = Document(BytesIO(data))
    assert doc.tables, "expected at least one table for Annex A metadata"
    flat = " ".join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    assert "Workflow ID" in flat
    assert "Total cells" in flat
