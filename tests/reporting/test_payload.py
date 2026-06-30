"""Why: ReportPayload is the contract between the FastAPI builder, the Django
deployed app, and the renderers. Round-trip + truncation rules guard the
contract — a renderer relying on truncated values must not be surprised by
a 100KB string slipping through."""

from datetime import datetime, timezone

import pytest

from api.reporting.payload import (
    MAX_CONSOLE_CHARS,
    MAX_VAR_CHARS,
    CellReport,
    InputFile,
    ReportPayload,
    truncate,
)

pytestmark = pytest.mark.unit


def _payload(**overrides):
    base = dict(
        workflow_name="Test Workflow",
        status="completed",
        cells=[
            CellReport(
                index=1,
                name="extract",
                status="completed",
                input_variables={"user_input": "hi"},
                output_variables={"result": "ok"},
            )
        ],
        final_output_variables={"result": "ok"},
        generated_at=datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return ReportPayload(**base)


def test_payload_round_trips_through_dict():
    """Why: both apps build the payload from JSON-shaped data; model_dump must
    re-validate without loss so the renderers can rely on a stable shape."""
    payload = _payload()
    again = ReportPayload.model_validate(payload.model_dump())
    assert again == payload


def test_truncate_long_string_appends_marker():
    """Why: any cell can dump 100KB into a variable; renderers must never
    embed the raw value or the report explodes in size."""
    long = "x" * (MAX_VAR_CHARS + 500)
    out = truncate(long, MAX_VAR_CHARS)
    assert len(out) <= MAX_VAR_CHARS + 64
    assert out.endswith("more chars]")
    assert "truncated" in out


def test_truncate_short_string_unchanged():
    """Why: only oversized values get the marker; short values must round-trip
    verbatim or the report becomes lossy."""
    assert truncate("hello", MAX_VAR_CHARS) == "hello"


def test_input_file_defaults_kind_to_empty():
    """Why: builder side has no slot/kind concept; the field must be optional
    so the same model serves both data sources."""
    f = InputFile(filename="a.pdf")
    assert f.kind == ""


def test_console_uses_higher_limit():
    """Why: console output is naturally larger than per-variable values
    (cells emit progress lines); truncation limits diverge intentionally."""
    assert MAX_CONSOLE_CHARS > MAX_VAR_CHARS
