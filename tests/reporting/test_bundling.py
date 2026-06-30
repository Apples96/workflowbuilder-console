"""Why: builder bundles N example reports into a zip; users get one file
per example with a self-documenting name. Single-payload case must skip the
zip wrapper or the .pdf turns into .pdf.zip on a one-example run."""

from datetime import datetime, timezone
from io import BytesIO
from zipfile import ZipFile

import pytest

from api.reporting.bundling import bundle_reports
from api.reporting.payload import CellReport, ReportPayload

pytestmark = pytest.mark.unit


def _p(run_id: str, query: str) -> ReportPayload:
    return ReportPayload(
        workflow_name="W",
        run_id=run_id,
        user_input=query,
        status="completed",
        cells=[
            CellReport(
                index=1,
                name="c",
                status="completed",
                input_variables={},
                output_variables={"r": "ok"},
            )
        ],
        final_output_variables={"r": "ok"},
        generated_at=datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
    )


def test_single_payload_returns_raw_file_not_zip():
    """Why: zipping one file is a footgun — the user expected a PDF."""
    filename, data = bundle_reports([_p("a", "qa")], "pdf")
    assert filename.endswith(".pdf")
    assert data[:5] == b"%PDF-"


def test_multiple_payloads_returns_zip_with_named_entries():
    """Why: each entry inside the zip must self-identify, otherwise users
    can't tell which example produced which file."""
    filename, data = bundle_reports([_p("a", "qa"), _p("b", "qb")], "pdf")
    assert filename.endswith(".zip")
    with ZipFile(BytesIO(data)) as z:
        names = z.namelist()
    assert len(names) == 2
    assert all(n.endswith(".pdf") for n in names)
    assert any("a" in n for n in names)
    assert any("b" in n for n in names)


def test_unknown_format_raises():
    """Why: silently rendering the wrong format would be worse than failing
    fast at the API boundary."""
    with pytest.raises(ValueError):
        bundle_reports([_p("a", "qa")], "html")
