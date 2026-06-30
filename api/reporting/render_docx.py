"""DOCX renderer using python-docx.

Layout mirrors ``render_pdf.py`` so reports stay parallel between formats:
title + subtitle + status, "Final result" block (markdown-aware), Annex A
(run metadata table), Annex B (per-cell sections).
"""

from __future__ import annotations

import re
from io import BytesIO

from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Pt, RGBColor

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

_RENDER_VALUE_CAP = MAX_VAR_CHARS

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(s: str) -> str:
    return _SLUG_RE.sub("-", s.lower()).strip("-") or "report"


_INLINE_PATTERN = re.compile(r"(\*\*[^*]+\*\*|(?<!\*)\*[^*]+\*(?!\*)|`[^`]+`)")


def _add_inline(paragraph, text: str) -> None:
    r"""Add a string with inline ``**bold**``/``*italic*``/``\`code\``` styling."""
    if not text:
        return
    pos = 0
    for m in _INLINE_PATTERN.finditer(text):
        if m.start() > pos:
            paragraph.add_run(text[pos : m.start()])
        token = m.group(0)
        if token.startswith("**"):
            r = paragraph.add_run(token[2:-2])
            r.bold = True
        elif token.startswith("`"):
            r = paragraph.add_run(token[1:-1])
            r.font.name = "Courier New"
        else:
            r = paragraph.add_run(token[1:-1])
            r.italic = True
        pos = m.end()
    if pos < len(text):
        paragraph.add_run(text[pos:])


def _add_markdown(doc: Document, text: str) -> None:
    """Render the parsed block tree of ``text`` into ``doc``."""
    for block in parse(text or ""):
        if isinstance(block, Heading):
            level = min(block.level + 2, 4)
            p = doc.add_heading(block.text, level=level)
            p.alignment = 0
        elif isinstance(block, MdParagraph):
            p = doc.add_paragraph()
            _add_inline(p, block.text)
        elif isinstance(block, BulletList):
            for item in block.items:
                p = doc.add_paragraph(style="List Bullet")
                _add_inline(p, item)
        elif isinstance(block, MdTable):
            tbl = doc.add_table(rows=1 + len(block.rows), cols=len(block.headers))
            tbl.style = "Table Grid"
            for i, h in enumerate(block.headers):
                cell = tbl.rows[0].cells[i]
                cell.text = ""
                p = cell.paragraphs[0]
                r = p.add_run(h)
                r.bold = True
            for ri, row in enumerate(block.rows, start=1):
                for ci, val in enumerate(row):
                    if ci < len(tbl.rows[ri].cells):
                        tbl.rows[ri].cells[ci].text = val
        elif isinstance(block, CodeBlock):
            p = doc.add_paragraph()
            r = p.add_run(block.text)
            r.font.name = "Courier New"
            r.font.size = Pt(9)
        elif isinstance(block, HorizontalRule):
            p = doc.add_paragraph()
            r = p.add_run("─" * 50)
            r.font.color.rgb = RGBColor(0xAA, 0xAA, 0xAA)


def _add_metadata_table(doc: Document, rows: list[tuple[str, str]]) -> None:
    tbl = doc.add_table(rows=len(rows), cols=2)
    tbl.style = "Light Shading Accent 1"
    for i, (k, v) in enumerate(rows):
        kc = tbl.rows[i].cells[0]
        kc.text = ""
        kp = kc.paragraphs[0]
        kr = kp.add_run(k)
        kr.bold = True
        tbl.rows[i].cells[1].text = v


def _page_break(doc: Document) -> None:
    p = doc.add_paragraph()
    p.add_run().add_break(WD_BREAK.PAGE)


def render_docx(payload: ReportPayload) -> tuple[str, bytes]:
    doc = Document()

    # Title + subtitle
    title = doc.add_heading(payload.workflow_name, level=0)
    title.alignment = 0
    if payload.user_input:
        snippet = payload.user_input.strip().splitlines()[0][:120]
        sub = doc.add_paragraph()
        r = sub.add_run(snippet)
        r.italic = True
    label = doc.add_paragraph()
    r = label.add_run(
        f"Status: {payload.status}    "
        f"Generated: {payload.generated_at:%Y-%m-%d %H:%M UTC}"
    )
    r.font.size = Pt(9)
    r.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

    # Final result
    doc.add_heading("Final result", level=1)
    if payload.final_output_variables:
        for key, value in payload.final_output_variables.items():
            doc.add_heading(key, level=3)
            _add_markdown(doc, truncate(str(value), _RENDER_VALUE_CAP))
    else:
        doc.add_paragraph("No final output recorded.").runs[0].italic = True

    # Annex A
    _page_break(doc)
    doc.add_heading("Annex A — Run metadata", level=1)
    rows: list[tuple[str, str]] = [
        ("Workflow ID", payload.workflow_id or "—"),
        ("Run ID", payload.run_id or "—"),
        ("Status", payload.status),
    ]
    if payload.started_at:
        rows.append(("Started at", payload.started_at.isoformat()))
    if payload.finished_at:
        rows.append(("Finished at", payload.finished_at.isoformat()))
    if payload.execution_time_seconds is not None:
        rows.append(("Total execution time", f"{payload.execution_time_seconds:.2f} s"))
    rows.append(("Total cells", str(len(payload.cells))))
    if payload.input_files:
        rows.append(
            (
                "Input files",
                "\n".join(
                    f"{f.filename}" + (f" ({f.kind})" if f.kind else "")
                    for f in payload.input_files
                ),
            )
        )
    _add_metadata_table(doc, rows)

    if payload.user_input:
        doc.add_heading("User input", level=3)
        doc.add_paragraph(payload.user_input)
    if payload.workflow_description:
        doc.add_heading("Workflow description", level=3)
        doc.add_paragraph(payload.workflow_description)
    if payload.error_text:
        doc.add_heading("Error", level=3)
        p = doc.add_paragraph()
        r = p.add_run(truncate(payload.error_text, MAX_CONSOLE_CHARS))
        r.font.name = "Courier New"
        r.font.size = Pt(9)

    # Annex B
    if payload.cells:
        _page_break(doc)
        doc.add_heading("Annex B — Per-cell details", level=1)
        for cell in payload.cells:
            heading = f"Cell {cell.index}: {cell.name}"
            if cell.layer_mode == "parallel":
                heading += f"  (parallel layer {cell.layer})"
            doc.add_heading(heading, level=2)
            if cell.description:
                p = doc.add_paragraph()
                r = p.add_run(cell.description)
                r.italic = True
            label = doc.add_paragraph()
            label.add_run(f"Status: {cell.status}    ")
            if cell.execution_time_seconds is not None:
                label.add_run(f"Time: {cell.execution_time_seconds:.2f} s")
            for run in label.runs:
                run.font.size = Pt(9)
                run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

            if cell.input_variables:
                doc.add_heading("Input variables", level=4)
                _add_metadata_table(
                    doc,
                    [
                        (k, truncate(str(v), _RENDER_VALUE_CAP))
                        for k, v in cell.input_variables.items()
                    ],
                )
            if cell.output_variables:
                doc.add_heading("Output variables", level=4)
                for k, v in cell.output_variables.items():
                    doc.add_heading(k, level=4)
                    _add_markdown(doc, truncate(str(v), _RENDER_VALUE_CAP))
            if cell.console_output:
                doc.add_heading("Console output", level=4)
                p = doc.add_paragraph()
                r = p.add_run(truncate(cell.console_output, MAX_CONSOLE_CHARS))
                r.font.name = "Courier New"
                r.font.size = Pt(9)
            if cell.error:
                doc.add_heading("Error", level=4)
                p = doc.add_paragraph()
                r = p.add_run(truncate(cell.error, MAX_CONSOLE_CHARS))
                r.font.name = "Courier New"
                r.font.size = Pt(9)

    buf = BytesIO()
    doc.save(buf)
    slug = _slug(payload.workflow_name)
    suffix = f"_{payload.run_id}" if payload.run_id else ""
    filename = f"report_{slug}{suffix}.docx"
    return filename, buf.getvalue()
