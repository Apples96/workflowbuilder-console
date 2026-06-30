"""Multi-example bundling for the builder.

When the builder runs a workflow against N test examples, the user gets one
report per example bundled into a zip. The deployed Django app never hits
this path — it always has exactly one run.
"""

from __future__ import annotations

from io import BytesIO
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

from .payload import ReportPayload
from .render_docx import render_docx
from .render_pdf import render_pdf

Format = Literal["pdf", "docx"]


def _render_one(payload: ReportPayload, fmt: Format) -> tuple[str, bytes]:
    if fmt == "pdf":
        return render_pdf(payload)
    if fmt == "docx":
        return render_docx(payload)
    raise ValueError(f"Unknown report format: {fmt!r}")


def bundle_reports(payloads: list[ReportPayload], fmt: Format) -> tuple[str, bytes]:
    """Render N payloads. 1 → raw file, ≥2 → zip with one entry per payload."""
    if not payloads:
        raise ValueError("bundle_reports requires at least one payload")
    if len(payloads) == 1:
        return _render_one(payloads[0], fmt)

    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as zf:
        for payload in payloads:
            name, data = _render_one(payload, fmt)
            zf.writestr(name, data)
    return "reports.zip", buf.getvalue()
