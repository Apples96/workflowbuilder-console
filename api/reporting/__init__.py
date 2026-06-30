"""Public surface for the reporting package.

Both the builder API and the deployed Django app import from here. Keep this
file small — it is the contract.
"""

from .bundling import bundle_reports
from .payload import (
    MAX_CONSOLE_CHARS,
    MAX_VAR_CHARS,
    CellReport,
    InputFile,
    ReportPayload,
    truncate,
)
from .render_docx import render_docx
from .render_pdf import render_pdf


def render_report(payload: ReportPayload, fmt: str) -> tuple[str, bytes]:
    """Render a single payload as PDF or DOCX. ``fmt`` is ``"pdf"`` or ``"docx"``."""
    if fmt == "pdf":
        return render_pdf(payload)
    if fmt == "docx":
        return render_docx(payload)
    raise ValueError(f"Unknown report format: {fmt!r}")


__all__ = [
    "CellReport",
    "InputFile",
    "MAX_CONSOLE_CHARS",
    "MAX_VAR_CHARS",
    "ReportPayload",
    "bundle_reports",
    "render_docx",
    "render_pdf",
    "render_report",
    "truncate",
]
