"""PDF renderer using reportlab Platypus flowables.

Layout (PDF and DOCX renderers stay parallel — see ``render_docx.py``):

  Page 1+:
    - Title (workflow_name)
    - Subtitle (user_input snippet)
    - Status + generated timestamp
    - "Final result" — final_output_variables, markdown-aware
  PageBreak
  Annex A — Run metadata (key/value table + workflow description + error)
  PageBreak
  Annex B — Per-cell details (one block per cell)
  Footer — page numbers
"""

from __future__ import annotations

import re
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    HRFlowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .markdown import (
    BulletList,
    CodeBlock,
    Heading,
    HorizontalRule,
    Paragraph as MdParagraph,
    Table as MdTable,
    parse,
)
from .payload import MAX_CONSOLE_CHARS, MAX_VAR_CHARS, ReportPayload, truncate

# Cap a single value's rendered string so a runaway dict doesn't push the
# PDF past reportlab's per-paragraph size limit.
_RENDER_VALUE_CAP = MAX_VAR_CHARS

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(s: str) -> str:
    return _SLUG_RE.sub("-", s.lower()).strip("-") or "report"


def _styles():
    base = getSampleStyleSheet()
    styles = {
        "title": ParagraphStyle(
            "ReportTitle", parent=base["Title"], fontSize=20, spaceAfter=4
        ),
        "subtitle": ParagraphStyle(
            "ReportSubtitle",
            parent=base["Normal"],
            fontSize=11,
            textColor=colors.grey,
            spaceAfter=12,
        ),
        "h1": ParagraphStyle(
            "H1", parent=base["Heading1"], fontSize=18, spaceBefore=10, spaceAfter=8
        ),
        "h2": ParagraphStyle(
            "H2", parent=base["Heading2"], fontSize=14, spaceBefore=8, spaceAfter=6
        ),
        "h3": ParagraphStyle(
            "H3", parent=base["Heading3"], fontSize=12, spaceBefore=6, spaceAfter=4
        ),
        "h4": ParagraphStyle(
            "H4", parent=base["Heading4"], fontSize=11, spaceBefore=4, spaceAfter=2
        ),
        "body": ParagraphStyle(
            "Body",
            parent=base["BodyText"],
            fontSize=10,
            leading=14,
            alignment=TA_LEFT,
        ),
        "bullet": ParagraphStyle(
            "Bullet", parent=base["BodyText"], fontSize=10, leftIndent=16, leading=14
        ),
        "code": ParagraphStyle(
            "Code",
            parent=base["Code"],
            fontSize=9,
            leading=11,
            backColor=colors.whitesmoke,
            borderColor=colors.lightgrey,
            borderWidth=0.5,
            borderPadding=4,
        ),
        "label": ParagraphStyle(
            "Label",
            parent=base["BodyText"],
            fontSize=9,
            textColor=colors.grey,
            spaceAfter=2,
        ),
        "annex_title": ParagraphStyle(
            "AnnexTitle",
            parent=base["Heading1"],
            fontSize=16,
            textColor=colors.HexColor("#2c3e50"),
            spaceAfter=12,
        ),
    }
    return styles


_INLINE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_INLINE_ITALIC = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_INLINE_CODE = re.compile(r"`([^`]+)`")


def _inline(text: str) -> str:
    """Convert markdown inline markers to reportlab Paragraph mini-XML."""
    # Order matters: escape `&`, `<`, `>` first so we don't double-escape the
    # markup we're about to add.
    safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe = _INLINE_BOLD.sub(r"<b>\1</b>", safe)
    safe = _INLINE_ITALIC.sub(r"<i>\1</i>", safe)
    safe = _INLINE_CODE.sub(r'<font face="Courier">\1</font>', safe)
    return safe


def _markdown_to_flowables(text: str, styles) -> list:
    flow: list = []
    for block in parse(text or ""):
        if isinstance(block, Heading):
            flow.append(Paragraph(_inline(block.text), styles[f"h{block.level}"]))
        elif isinstance(block, MdParagraph):
            flow.append(Paragraph(_inline(block.text), styles["body"]))
        elif isinstance(block, BulletList):
            for item in block.items:
                flow.append(Paragraph(f"• {_inline(item)}", styles["bullet"]))
        elif isinstance(block, MdTable):
            tbl_data = [block.headers] + block.rows
            tbl = Table(tbl_data, hAlign="LEFT")
            tbl.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                        ("FONTSIZE", (0, 0), (-1, -1), 9),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ]
                )
            )
            flow.append(tbl)
            flow.append(Spacer(1, 6))
        elif isinstance(block, CodeBlock):
            # Newlines must become <br/> so reportlab honors them.
            html = (
                block.text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace("\n", "<br/>")
            )
            flow.append(Paragraph(html, styles["code"]))
        elif isinstance(block, HorizontalRule):
            flow.append(HRFlowable(width="100%", thickness=0.5, color=colors.grey))
            flow.append(Spacer(1, 4))
    return flow


def _kv_table(rows: list[tuple[str, str]]) -> Table:
    safe_rows = [
        [
            Paragraph(f"<b>{k}</b>", _styles()["body"]),
            Paragraph(_inline(v), _styles()["body"]),
        ]
        for k, v in rows
    ]
    tbl = Table(safe_rows, colWidths=[5 * cm, None], hAlign="LEFT")
    tbl.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return tbl


def _on_page(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.grey)
    canvas.drawRightString(20 * cm, 1.2 * cm, f"Page {doc.page}")
    canvas.restoreState()


def render_pdf(payload: ReportPayload) -> tuple[str, bytes]:
    styles = _styles()
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=payload.workflow_name,
    )

    flow: list = []

    # ---------- Main page ----------
    flow.append(Paragraph(_inline(payload.workflow_name), styles["title"]))
    if payload.user_input:
        snippet = payload.user_input.strip().splitlines()[0][:120]
        flow.append(Paragraph(_inline(snippet), styles["subtitle"]))
    flow.append(
        Paragraph(
            f"<b>Status:</b> {payload.status} &nbsp;&nbsp; "
            f"<b>Generated:</b> {payload.generated_at:%Y-%m-%d %H:%M UTC}",
            styles["label"],
        )
    )
    flow.append(Spacer(1, 12))
    flow.append(Paragraph("Final result", styles["h1"]))

    if payload.final_output_variables:
        for key, value in payload.final_output_variables.items():
            flow.append(Paragraph(_inline(key), styles["h3"]))
            flow.extend(
                _markdown_to_flowables(truncate(str(value), _RENDER_VALUE_CAP), styles)
            )
    else:
        flow.append(Paragraph("<i>No final output recorded.</i>", styles["body"]))

    # ---------- Annex A ----------
    flow.append(PageBreak())
    flow.append(Paragraph("Annex A — Run metadata", styles["annex_title"]))

    metadata_rows: list[tuple[str, str]] = [
        ("Workflow ID", payload.workflow_id or "—"),
        ("Run ID", payload.run_id or "—"),
        ("Status", payload.status),
    ]
    if payload.started_at:
        metadata_rows.append(("Started at", payload.started_at.isoformat()))
    if payload.finished_at:
        metadata_rows.append(("Finished at", payload.finished_at.isoformat()))
    if payload.execution_time_seconds is not None:
        metadata_rows.append(
            ("Total execution time", f"{payload.execution_time_seconds:.2f} s")
        )
    metadata_rows.append(("Total cells", str(len(payload.cells))))
    if payload.input_files:
        metadata_rows.append(
            (
                "Input files",
                "<br/>".join(
                    f"{f.filename}" + (f" ({f.kind})" if f.kind else "")
                    for f in payload.input_files
                ),
            )
        )
    flow.append(_kv_table(metadata_rows))

    if payload.user_input:
        flow.append(Spacer(1, 8))
        flow.append(Paragraph("User input", styles["h3"]))
        flow.append(Paragraph(_inline(payload.user_input), styles["body"]))

    if payload.workflow_description:
        flow.append(Spacer(1, 8))
        flow.append(Paragraph("Workflow description", styles["h3"]))
        flow.append(Paragraph(_inline(payload.workflow_description), styles["body"]))

    if payload.error_text:
        flow.append(Spacer(1, 8))
        flow.append(Paragraph("Error", styles["h3"]))
        flow.append(
            Paragraph(
                _inline(truncate(payload.error_text, MAX_CONSOLE_CHARS)),
                styles["code"],
            )
        )

    # ---------- Annex B ----------
    if payload.cells:
        flow.append(PageBreak())
        flow.append(Paragraph("Annex B — Per-cell details", styles["annex_title"]))
        for cell in payload.cells:
            heading = f"Cell {cell.index}: {cell.name}"
            if cell.layer_mode == "parallel":
                heading += f"  (parallel layer {cell.layer})"
            flow.append(Paragraph(heading, styles["h2"]))
            if cell.description:
                flow.append(
                    Paragraph(f"<i>{_inline(cell.description)}</i>", styles["body"])
                )
            flow.append(
                Paragraph(
                    f"<b>Status:</b> {cell.status}"
                    + (
                        f" &nbsp;&nbsp; <b>Time:</b> {cell.execution_time_seconds:.2f} s"
                        if cell.execution_time_seconds is not None
                        else ""
                    ),
                    styles["label"],
                )
            )
            if cell.input_variables:
                flow.append(Paragraph("Input variables", styles["h4"]))
                flow.append(
                    _kv_table(
                        [
                            (k, truncate(str(v), _RENDER_VALUE_CAP))
                            for k, v in cell.input_variables.items()
                        ]
                    )
                )
            if cell.output_variables:
                flow.append(Paragraph("Output variables", styles["h4"]))
                for k, v in cell.output_variables.items():
                    flow.append(Paragraph(_inline(k), styles["h4"]))
                    flow.extend(
                        _markdown_to_flowables(
                            truncate(str(v), _RENDER_VALUE_CAP), styles
                        )
                    )
            if cell.console_output:
                flow.append(Paragraph("Console output", styles["h4"]))
                clipped = truncate(cell.console_output, MAX_CONSOLE_CHARS)
                html = (
                    clipped.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                    .replace("\n", "<br/>")
                )
                flow.append(Paragraph(html, styles["code"]))
            if cell.error:
                flow.append(Paragraph("Error", styles["h4"]))
                flow.append(
                    Paragraph(
                        _inline(truncate(cell.error, MAX_CONSOLE_CHARS)),
                        styles["code"],
                    )
                )
            flow.append(Spacer(1, 10))

    doc.build(flow, onFirstPage=_on_page, onLaterPages=_on_page)

    slug = _slug(payload.workflow_name)
    suffix = f"_{payload.run_id}" if payload.run_id else ""
    filename = f"report_{slug}{suffix}.pdf"
    return filename, buf.getvalue()
