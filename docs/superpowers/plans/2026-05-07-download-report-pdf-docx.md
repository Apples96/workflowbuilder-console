# Download Report — PDF / DOCX Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the print-dialog "Download Report" in the builder and the `output_file` link in the deployed Django app with a single "Download Report ▾" dropdown (PDF / DOCX), powered by a shared server-side reporting package and a per-cell runtime trace so both apps emit reports with identical content.

**Architecture:** New `api/reporting/` package owns layout: a Pydantic `ReportPayload`, a markdown→block-tree parser, and parallel `reportlab` (PDF) + `python-docx` (DOCX) renderers. Both the FastAPI builder and the Django deployed app build a `ReportPayload` from their data and call `render_report(payload, format)`. The combiner is updated to emit `{context, cells_trace, plan_meta}` so the deployed app has the same per-cell detail the builder has. The exporter vendors `api/reporting/` into the deployed app the same way it vendors `combined.py`.

**Tech Stack:** Python 3.11, FastAPI, Django 4.2, Pydantic v2, `reportlab>=4.0` (already a dep), `python-docx>=1.1` (new dep), pytest + pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-05-07-download-report-pdf-docx-design.md`

---

## File map (decomposition)

**New files**

| Path | Responsibility |
|---|---|
| `api/reporting/__init__.py` | Public API: `render_report`, `bundle_reports`. Thin dispatch only. |
| `api/reporting/payload.py` | Pydantic models (`ReportPayload`, `CellReport`, `InputFile`) + truncation constants. |
| `api/reporting/markdown.py` | Hand-rolled parser: markdown text → ordered list of `Block` objects (headings, paragraphs, bullet lists, tables, code, hr). |
| `api/reporting/render_pdf.py` | `render_pdf(payload) -> (filename, bytes)`. Uses reportlab Platypus flowables. |
| `api/reporting/render_docx.py` | `render_docx(payload) -> (filename, bytes)`. Uses python-docx. |
| `api/reporting/bundling.py` | `bundle_reports(payloads, fmt) -> (filename, bytes)`. Zips N rendered files. |
| `tests/reporting/__init__.py` | Package marker. |
| `tests/reporting/test_payload.py` | Round-trip + truncation. |
| `tests/reporting/test_markdown.py` | Block-tree assertions for each markdown construct. |
| `tests/reporting/test_render_pdf.py` | Parse rendered PDF, assert headings + cell names appear. |
| `tests/reporting/test_render_docx.py` | Open rendered DOCX, assert paragraphs + tables. |
| `tests/reporting/test_bundling.py` | 1-payload → raw file; N-payload → zip with N entries. |
| `tests/exporter/test_reporting_vendoring.py` | Vendored reporting package imports cleanly under its new path. |
| `tests/workflow/__init__.py` | Package marker (if missing). |
| `tests/workflow/test_combiner_trace.py` | Generated `combined.py` returns `{context, cells_trace, plan_meta}`; trace times work. |

**Modified files**

| Path | What changes |
|---|---|
| `requirements.txt` | Add `python-docx>=1.1`, `pypdf>=4.0` (test-only is OK; we'll put it in `requirements-test.txt`). |
| `requirements-test.txt` | Add `pypdf>=4.0` for parsing PDFs in tests. |
| `deployed-app-template/requirements.txt` | Add `reportlab>=4.0`, `python-docx>=1.1`. |
| `api/workflow/cell/combiner.py` | Emit per-cell trace helper + plan_meta literal; wrap each cell call. |
| `api/exporter/vendoring.py` | Add `write_reporting_package(out_root)`; rewrite `from api.reporting...` → `from .reporting...` style imports. |
| `api/exporter/builder.py` | Call `write_reporting_package` from `build_deployed_app_tarball`. |
| `api/main.py` | Add `POST /api/workflows/{workflow_id}/report` endpoint. |
| `index.html` | Replace `downloadReportPDF()` button with dropdown; new `downloadReport(format)` calls the new endpoint. |
| `deployed-app-template/runs/views.py` | New `run_report` view (login_required, ownership-checked). |
| `deployed-app-template/runs/urls.py` | Route for `run_report`. |
| `deployed-app-template/runs/tasks.py` | Detect new return shape `{context, cells_trace, plan_meta}` vs legacy flat dict. Persist trace into `cells_trace_json` either way. |
| `deployed-app-template/runs/templates/runs/run_detail.html` | Remove `output_file` Download; insert PDF/DOCX `<details>` dropdown gated on terminal status. |
| `tests/exporter/test_django_integration.py` | Hit `/runs/<id>/report?format=pdf` and `?format=docx`; assert ownership rules. |

---

## Task 1: Add `python-docx` to builder, `pypdf` to test deps, and both new deps to deployed app

**Files:**
- Modify: `requirements.txt`
- Modify: `requirements-test.txt`
- Modify: `deployed-app-template/requirements.txt`

- [ ] **Step 1: Inspect current requirements**

Run: `cat requirements.txt requirements-test.txt deployed-app-template/requirements.txt`
Confirm: `reportlab>=4.0.0` is in `requirements.txt`; neither `python-docx` nor `pypdf` is in any of them.

- [ ] **Step 2: Add `python-docx` to `requirements.txt`**

In `requirements.txt`, after the existing `reportlab>=4.0.0` line, insert:

```
python-docx>=1.1.0
```

- [ ] **Step 3: Add `pypdf` to `requirements-test.txt`**

In `requirements-test.txt`, append:

```
# Used by tests/reporting/test_render_pdf.py to parse generated PDFs.
pypdf>=4.0.0
```

- [ ] **Step 4: Add both new deps to deployed-app `requirements.txt`**

In `deployed-app-template/requirements.txt`, append:

```
# Reporting renderers, vendored from api/reporting at export time.
reportlab>=4.0.0
python-docx>=1.1.0
```

- [ ] **Step 5: Install in dev venv to verify resolvability**

Run: `pip install python-docx pypdf reportlab`
Expected: clean install, no version conflicts.

- [ ] **Step 6: Commit**

```bash
git add requirements.txt requirements-test.txt deployed-app-template/requirements.txt
git commit -m "chore(deps): add python-docx + pypdf for report rendering"
```

---

## Task 2: Create `ReportPayload` Pydantic models with truncation

**Files:**
- Create: `api/reporting/__init__.py` (empty for now — fleshed out in Task 7)
- Create: `api/reporting/payload.py`
- Create: `tests/reporting/__init__.py` (empty)
- Create: `tests/reporting/test_payload.py`

- [ ] **Step 1: Write the failing test**

Create `tests/reporting/__init__.py` as an empty file.

Create `tests/reporting/test_payload.py`:

```python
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
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/reporting/test_payload.py -v`
Expected: `ImportError` / `ModuleNotFoundError` on `api.reporting.payload`.

- [ ] **Step 3: Create the package and payload module**

Create `api/reporting/__init__.py` as an empty file.

Create `api/reporting/payload.py`:

```python
"""Pydantic models that both the builder API and the deployed Django app
populate before invoking ``render_report``. The single shape is the contract
that lets one renderer serve both apps.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

# Truncation budgets. Cell variables are typically short structured values; a
# misbehaving cell can blow that up to megabytes (e.g. dumping a whole
# Paradigm response). Console output naturally accumulates progress lines so
# its budget is higher.
MAX_VAR_CHARS = 5_000
MAX_CONSOLE_CHARS = 10_000


def truncate(value: str, limit: int) -> str:
    """Cap ``value`` at ``limit`` chars, appending a marker when truncated.

    Idempotent for already-short values — short strings are returned verbatim.
    """
    if value is None:
        return ""
    if len(value) <= limit:
        return value
    excess = len(value) - limit
    return f"{value[:limit]}\n[…truncated, {excess} more chars]"


class CellReport(BaseModel):
    """One cell's contribution to the per-cell annex."""

    index: int = Field(ge=1)
    name: str
    description: str = ""
    layer: Optional[int] = None
    layer_mode: str = "sequential"
    status: str
    execution_time_seconds: Optional[float] = None
    input_variables: dict[str, str] = Field(default_factory=dict)
    output_variables: dict[str, str] = Field(default_factory=dict)
    console_output: str = ""
    error: Optional[str] = None


class InputFile(BaseModel):
    """One input file the run consumed.

    ``kind`` is the slot name in the deployed Django app (e.g. ``dc4_file``).
    The builder has no slot concept and leaves it empty.
    """

    filename: str
    kind: str = ""


class ReportPayload(BaseModel):
    """Everything a renderer needs to emit a single report.

    The builder produces one of these per test example. The deployed Django
    app produces exactly one per ``WorkflowRun``.
    """

    workflow_name: str
    workflow_description: str = ""
    workflow_id: Optional[str] = None
    run_id: Optional[str] = None

    user_input: str = ""
    input_files: list[InputFile] = Field(default_factory=list)
    status: str
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    execution_time_seconds: Optional[float] = None
    error_text: str = ""

    cells: list[CellReport] = Field(default_factory=list)
    final_output_variables: dict[str, str] = Field(default_factory=dict)

    generated_at: datetime
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/reporting/test_payload.py -v`
Expected: all 5 tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/reporting/__init__.py api/reporting/payload.py tests/reporting/__init__.py tests/reporting/test_payload.py
git commit -m "feat(reporting): add ReportPayload Pydantic models with truncation"
```

---

## Task 3: Markdown → block-tree parser

**Files:**
- Create: `api/reporting/markdown.py`
- Create: `tests/reporting/test_markdown.py`

- [ ] **Step 1: Write the failing test**

Create `tests/reporting/test_markdown.py`:

```python
"""Why: PDF and DOCX renderers consume the same block tree. The parser is the
single source of inline-content truth between the two formats — its output
shape is a contract."""
import pytest

from api.reporting.markdown import (
    BulletList,
    CodeBlock,
    Heading,
    HorizontalRule,
    Paragraph,
    Table,
    parse,
)

pytestmark = pytest.mark.unit


def test_heading_levels_one_through_four():
    """Why: workflows produce H1-H4; lower levels are clamped/absent and the
    renderer must not see surprise levels."""
    blocks = parse("# A\n## B\n### C\n#### D")
    assert [type(b) for b in blocks] == [Heading, Heading, Heading, Heading]
    assert [b.level for b in blocks] == [1, 2, 3, 4]
    assert [b.text for b in blocks] == ["A", "B", "C", "D"]


def test_paragraph_groups_consecutive_lines():
    """Why: prose paragraphs span multiple lines but render as one block; a
    naive line-per-block parser would over-fragment the layout."""
    blocks = parse("hello\nworld\n\nnext para")
    paragraphs = [b for b in blocks if isinstance(b, Paragraph)]
    assert len(paragraphs) == 2
    assert paragraphs[0].text == "hello world"
    assert paragraphs[1].text == "next para"


def test_bullet_list_collects_items():
    """Why: bullet lists must be one Block, not N — renderers space-list
    items together, not as standalone paragraphs."""
    blocks = parse("- one\n- two\n- three")
    lists = [b for b in blocks if isinstance(b, BulletList)]
    assert len(lists) == 1
    assert lists[0].items == ["one", "two", "three"]


def test_table_captures_header_and_rows():
    """Why: tables must render as real PDF/DOCX tables, not raw `|` text;
    parser feeds renderers the header/rows split they need."""
    md = "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"
    blocks = parse(md)
    tables = [b for b in blocks if isinstance(b, Table)]
    assert len(tables) == 1
    assert tables[0].headers == ["a", "b"]
    assert tables[0].rows == [["1", "2"], ["3", "4"]]


def test_code_block_preserves_whitespace():
    """Why: code blocks are monospaced verbatim; collapsing whitespace would
    silently corrupt indentation in user-visible output."""
    md = "```\n  def f():\n      return 1\n```"
    blocks = parse(md)
    code = [b for b in blocks if isinstance(b, CodeBlock)]
    assert len(code) == 1
    assert code[0].text == "  def f():\n      return 1"


def test_horizontal_rule_emitted():
    """Why: rules separate sections inside the final-result block; renderers
    rely on this block to draw a divider."""
    blocks = parse("para\n\n---\n\nafter")
    assert any(isinstance(b, HorizontalRule) for b in blocks)


def test_inline_bold_and_italic_preserved_as_markers():
    """Why: inline spans render with format-specific styling; parser passes
    the raw markers through and each renderer applies its own style."""
    blocks = parse("plain **bold** and *italic* text")
    assert isinstance(blocks[0], Paragraph)
    assert "**bold**" in blocks[0].text
    assert "*italic*" in blocks[0].text


def test_empty_input_returns_empty_list():
    """Why: every cell may produce an empty value; the parser must not crash."""
    assert parse("") == []
    assert parse("   \n\n  ") == []
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/reporting/test_markdown.py -v`
Expected: ImportError on `api.reporting.markdown`.

- [ ] **Step 3: Implement the parser**

Create `api/reporting/markdown.py`:

```python
"""Markdown → typed block tree. Hand-rolled to keep the dependency surface
small and to give the PDF and DOCX renderers a uniform input shape.

Supported constructs (the subset workflows actually emit):
- ATX headings ``#`` … ``####``
- Paragraphs (consecutive non-empty lines, joined with single spaces)
- Bullet lists (``-``, ``*``, ``•`` prefixes)
- Pipe tables with ``|---|`` separator rows
- Fenced code blocks (triple backtick)
- Horizontal rules (3+ dashes)

Inline markers (``**bold**``, ``*italic*``, single backtick code) are passed
through verbatim. The renderer-specific code is responsible for styling them
because reportlab and python-docx have different inline APIs.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Heading:
    level: int
    text: str


@dataclass
class Paragraph:
    text: str


@dataclass
class BulletList:
    items: list[str] = field(default_factory=list)


@dataclass
class Table:
    headers: list[str]
    rows: list[list[str]]


@dataclass
class CodeBlock:
    text: str


@dataclass
class HorizontalRule:
    pass


Block = Heading | Paragraph | BulletList | Table | CodeBlock | HorizontalRule


def _split_table_row(line: str) -> list[str]:
    inner = line.strip().strip("|")
    return [c.strip() for c in inner.split("|")]


def _is_table_separator(cells: list[str]) -> bool:
    return bool(cells) and all(c and set(c) <= set("-:") for c in cells)


def parse(text: str) -> list[Block]:
    """Parse ``text`` into a list of typed blocks.

    Empty input returns an empty list. Whitespace-only input returns an
    empty list too — neither produces stray blocks the renderer would
    have to filter.
    """
    if not text or not text.strip():
        return []

    lines = text.splitlines()
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line — block separator.
        if not stripped:
            i += 1
            continue

        # Fenced code block.
        if stripped.startswith("```"):
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            blocks.append(CodeBlock(text="\n".join(buf)))
            continue

        # Horizontal rule.
        if set(stripped) <= {"-"} and len(stripped) >= 3:
            blocks.append(HorizontalRule())
            i += 1
            continue

        # Headings.
        if stripped.startswith("#"):
            level = 0
            while level < len(stripped) and stripped[level] == "#":
                level += 1
            if 1 <= level <= 4 and level < len(stripped) and stripped[level] == " ":
                blocks.append(Heading(level=level, text=stripped[level + 1 :].strip()))
                i += 1
                continue

        # Pipe table — needs current line shaped like ``| ... |`` AND a
        # separator row immediately below. Without the separator we treat the
        # line as a paragraph.
        if stripped.startswith("|") and stripped.endswith("|") and i + 1 < n:
            sep_cells = _split_table_row(lines[i + 1])
            if _is_table_separator(sep_cells):
                headers = _split_table_row(line)
                rows: list[list[str]] = []
                i += 2
                while i < n and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                    rows.append(_split_table_row(lines[i]))
                    i += 1
                blocks.append(Table(headers=headers, rows=rows))
                continue

        # Bullet list.
        if stripped[:2] in ("- ", "* ") or stripped.startswith("• "):
            items: list[str] = []
            while i < n:
                s = lines[i].strip()
                if s[:2] in ("- ", "* "):
                    items.append(s[2:].strip())
                elif s.startswith("• "):
                    items.append(s[2:].strip())
                else:
                    break
                i += 1
            blocks.append(BulletList(items=items))
            continue

        # Paragraph: consume consecutive non-empty, non-special lines.
        para: list[str] = [stripped]
        i += 1
        while i < n:
            s = lines[i].strip()
            if not s:
                break
            if s.startswith("#") or s.startswith("```") or s.startswith("|"):
                break
            if s[:2] in ("- ", "* ") or s.startswith("• "):
                break
            if set(s) <= {"-"} and len(s) >= 3:
                break
            para.append(s)
            i += 1
        blocks.append(Paragraph(text=" ".join(para)))

    return blocks
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/reporting/test_markdown.py -v`
Expected: all 8 tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/reporting/markdown.py tests/reporting/test_markdown.py
git commit -m "feat(reporting): add markdown parser yielding typed block tree"
```

---

## Task 4: PDF renderer

**Files:**
- Create: `api/reporting/render_pdf.py`
- Create: `tests/reporting/test_render_pdf.py`

- [ ] **Step 1: Write the failing test**

Create `tests/reporting/test_render_pdf.py`:

```python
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
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/reporting/test_render_pdf.py -v`
Expected: ImportError on `api.reporting.render_pdf`.

- [ ] **Step 3: Implement the renderer**

Create `api/reporting/render_pdf.py`:

```python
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
    safe = (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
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
    safe_rows = [[Paragraph(f"<b>{k}</b>", _styles()["body"]),
                  Paragraph(_inline(v), _styles()["body"])] for k, v in rows]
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
            flow.extend(_markdown_to_flowables(truncate(str(value), _RENDER_VALUE_CAP), styles))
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
        metadata_rows.append(("Total execution time", f"{payload.execution_time_seconds:.2f} s"))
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
                flow.append(Paragraph(f"<i>{_inline(cell.description)}</i>", styles["body"]))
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
                        _markdown_to_flowables(truncate(str(v), _RENDER_VALUE_CAP), styles)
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
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/reporting/test_render_pdf.py -v`
Expected: all 3 tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/reporting/render_pdf.py tests/reporting/test_render_pdf.py
git commit -m "feat(reporting): add reportlab-based PDF renderer"
```

---

## Task 5: DOCX renderer

**Files:**
- Create: `api/reporting/render_docx.py`
- Create: `tests/reporting/test_render_docx.py`

- [ ] **Step 1: Write the failing test**

Create `tests/reporting/test_render_docx.py`:

```python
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
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/reporting/test_render_docx.py -v`
Expected: ImportError on `api.reporting.render_docx`.

- [ ] **Step 3: Implement the DOCX renderer**

Create `api/reporting/render_docx.py`:

```python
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
    """Add a string with inline ``**bold**``/``*italic*``/``\`code\``` styling."""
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
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/reporting/test_render_docx.py -v`
Expected: both tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/reporting/render_docx.py tests/reporting/test_render_docx.py
git commit -m "feat(reporting): add python-docx-based DOCX renderer"
```

---

## Task 6: Bundling (zip multi-example)

**Files:**
- Create: `api/reporting/bundling.py`
- Create: `tests/reporting/test_bundling.py`

- [ ] **Step 1: Write the failing test**

Create `tests/reporting/test_bundling.py`:

```python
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
                index=1, name="c", status="completed",
                input_variables={}, output_variables={"r": "ok"},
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
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/reporting/test_bundling.py -v`
Expected: ImportError on `api.reporting.bundling`.

- [ ] **Step 3: Implement bundling**

Create `api/reporting/bundling.py`:

```python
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
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/reporting/test_bundling.py -v`
Expected: all 3 tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/reporting/bundling.py tests/reporting/test_bundling.py
git commit -m "feat(reporting): add bundle_reports for multi-example zips"
```

---

## Task 7: Public dispatch API in `api/reporting/__init__.py`

**Files:**
- Modify: `api/reporting/__init__.py`

- [ ] **Step 1: Add dispatch + re-exports**

Replace the empty `api/reporting/__init__.py` with:

```python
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
```

- [ ] **Step 2: Verify imports work**

Run: `python -c "from api.reporting import render_report, bundle_reports, ReportPayload; print('ok')"`
Expected: `ok`

- [ ] **Step 3: Run the full reporting suite to confirm no regressions**

Run: `pytest tests/reporting/ -v`
Expected: all tests in payload, markdown, render_pdf, render_docx, bundling pass.

- [ ] **Step 4: Commit**

```bash
git add api/reporting/__init__.py
git commit -m "feat(reporting): expose render_report public dispatch"
```

---

## Task 8: Combiner emits per-cell trace + plan_meta

**Files:**
- Modify: `api/workflow/cell/combiner.py`
- Create: `tests/workflow/__init__.py` (if missing)
- Create: `tests/workflow/test_combiner_trace.py`

- [ ] **Step 1: Confirm `tests/workflow/__init__.py` exists**

Run: `ls tests/workflow/__init__.py 2>/dev/null || (mkdir -p tests/workflow && touch tests/workflow/__init__.py)`

- [ ] **Step 2: Write the failing test**

Create `tests/workflow/test_combiner_trace.py`:

```python
"""Why: the deployed Django app's report parity depends entirely on the
combiner emitting per-cell trace data; without it Annex B is empty in
production. These tests pin the output shape AND the runtime guarantees
(timing, stdout capture)."""
import asyncio
import textwrap

import pytest

from api.workflow.cell.combiner import combine_workflow_cells
from api.workflow.models import WorkflowCell, WorkflowPlan

pytestmark = pytest.mark.unit


def _two_cell_plan() -> WorkflowPlan:
    """Two cells in two sequential layers; second consumes the first's output."""
    plan = WorkflowPlan(cells=[
        WorkflowCell(
            id="c1",
            name="produce",
            description="Emit a value",
            step_number=1,
            layer=1,
            inputs_required=[],
            outputs_produced=["greeting"],
            generated_code=textwrap.dedent('''
                async def execute_cell(context):
                    print_output("hello from c1")
                    return {"greeting": "hi"}
            '''),
        ),
        WorkflowCell(
            id="c2",
            name="consume",
            description="Consume the value",
            step_number=2,
            layer=2,
            inputs_required=["greeting"],
            outputs_produced=["echoed"],
            generated_code=textwrap.dedent('''
                async def execute_cell(context):
                    return {"echoed": context["greeting"] + "!"}
            '''),
        ),
    ])
    return plan


def _exec_combined(combined_code: str) -> dict:
    """Compile the combined module in a sandbox and run execute_workflow."""
    ns: dict = {"__name__": "combined_under_test"}
    # The combined module imports paradigm_client; shim it so the import
    # doesn't fail. The two-cell plan above doesn't actually use the client.
    import sys, types
    pc = types.ModuleType("paradigm_client")

    class _Stub:
        def __init__(self, *a, **kw): pass

    pc.ParadigmClient = _Stub
    sys.modules["paradigm_client"] = pc
    # Avoid the API-key guard rejecting empty env.
    import os
    os.environ.setdefault("LIGHTON_API_KEY", "test")

    exec(compile(combined_code, "<combined>", "exec"), ns)
    return asyncio.run(ns["execute_workflow"]("input", []))


def test_combined_returns_structured_dict_with_trace_and_plan_meta():
    """Why: the deployed app's tasks.py reads these top-level keys. Their
    presence + types is the contract."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)

    assert isinstance(result, dict)
    assert "context" in result
    assert "cells_trace" in result
    assert "plan_meta" in result
    assert isinstance(result["cells_trace"], list)
    assert isinstance(result["plan_meta"], dict)


def test_cells_trace_contains_one_entry_per_cell_in_order():
    """Why: order matters for Annex B (cells render in execution order); a
    bug here would shuffle the audit narrative."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    names = [c["name"] for c in result["cells_trace"]]
    assert names == ["produce", "consume"]


def test_cells_trace_captures_timing():
    """Why: per-cell timing is shown in Annex B; zero would mislead users
    into thinking the cell didn't run."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    for entry in result["cells_trace"]:
        assert entry["execution_time_seconds"] >= 0.0
        assert entry["status"] == "completed"


def test_cells_trace_captures_stdout_per_cell():
    """Why: cells call print_output; that goes into Annex B's console block.
    Mis-routed output would leak across cells and confuse debuggers."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    by_name = {c["name"]: c for c in result["cells_trace"]}
    assert "hello from c1" in by_name["produce"]["console_output"]
    assert "hello from c1" not in by_name["consume"]["console_output"]


def test_cells_trace_records_output_variables_only_for_diff():
    """Why: tracing input vs output by snapshotting context keys lets us show
    *what this cell produced*, not the entire context every time."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    by_name = {c["name"]: c for c in result["cells_trace"]}
    assert "greeting" in by_name["produce"]["output_variables"]
    assert "echoed" in by_name["consume"]["output_variables"]


def test_plan_meta_contains_descriptions_and_layer_info():
    """Why: the deployed app pulls cell descriptions from plan_meta because
    the runtime context dict doesn't carry them."""
    code = combine_workflow_cells(plan=_two_cell_plan(), workflow_description="test")
    result = _exec_combined(code)
    cells_meta = result["plan_meta"]["cells"]
    assert len(cells_meta) == 2
    by_name = {c["name"]: c for c in cells_meta}
    assert by_name["produce"]["description"] == "Emit a value"
    assert by_name["produce"]["layer"] == 1
    assert by_name["produce"]["layer_mode"] == "sequential"
    assert by_name["consume"]["layer"] == 2


def test_combined_helper_function_combine_workflow_cells_exists():
    """Why: callers (executable.py and the exporter) use this name; renaming
    silently breaks them."""
    assert callable(combine_workflow_cells)
```

- [ ] **Step 3: Check that `combine_workflow_cells` exists already**

Run: `grep -n "def combine_workflow_cells\|def combine\b" api/workflow/cell/combiner.py`
Expected: at least one match. If only a method on `WorkflowCombiner` exists, you'll add a module-level function next.

- [ ] **Step 4: Look at the helper-function section to insert trace utilities**

Read `api/workflow/cell/combiner.py` lines 242–250 (the existing `_generate_helper_functions` method).

- [ ] **Step 5: Replace `_generate_helper_functions` to also emit a trace helper**

In `api/workflow/cell/combiner.py`, replace the existing `_generate_helper_functions` method body with this version (preserve indentation — it's a method on `WorkflowCombiner`):

```python
    def _generate_helper_functions(self) -> str:
        """Generate shared helper functions, including the per-cell trace shim."""
        return '''# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

import io as _io
import sys as _sys
import time as _time
from contextlib import redirect_stdout as _redirect_stdout

# Per-cell stdout buffer set by _run_cell_with_trace before each cell runs.
_CURRENT_CELL_STDOUT: Optional[_io.StringIO] = None


def print_output(message: str):
    """Print output message (captured for cell output)."""
    line = "CELL_OUTPUT: {}".format(message)
    print(line)
    if _CURRENT_CELL_STDOUT is not None:
        _CURRENT_CELL_STDOUT.write(line + "\\n")


CELLS_TRACE: List[Dict[str, Any]] = []


async def _run_cell_with_trace(name: str, layer: int, layer_mode: str,
                               fn, context: Dict[str, Any]) -> Dict[str, Any]:
    """Run one cell, capturing timing + stdout + output-variable diff.

    Appends one entry to ``CELLS_TRACE``. Returns the dict the cell produced
    so the caller can ``context.update(...)`` it as before.
    """
    global _CURRENT_CELL_STDOUT
    _CURRENT_CELL_STDOUT = _io.StringIO()
    snapshot_keys = set(context.keys())
    started = _time.perf_counter()
    status = "completed"
    error: Optional[str] = None
    try:
        with _redirect_stdout(_CURRENT_CELL_STDOUT):
            result = await fn(context)
    except Exception as exc:  # noqa: BLE001 — surfaced into trace
        status = "failed"
        error = "{}: {}".format(type(exc).__name__, exc)
        result = {}
        elapsed = _time.perf_counter() - started
        CELLS_TRACE.append({
            "name": name,
            "layer": layer,
            "layer_mode": layer_mode,
            "execution_time_seconds": elapsed,
            "status": status,
            "input_variables": {k: str(v) for k, v in context.items()},
            "output_variables": {},
            "console_output": _CURRENT_CELL_STDOUT.getvalue(),
            "error": error,
        })
        _CURRENT_CELL_STDOUT = None
        raise
    elapsed = _time.perf_counter() - started
    output_keys = set((result or {}).keys()) - snapshot_keys
    CELLS_TRACE.append({
        "name": name,
        "layer": layer,
        "layer_mode": layer_mode,
        "execution_time_seconds": elapsed,
        "status": status,
        "input_variables": {k: str(context[k]) for k in snapshot_keys if k in context},
        "output_variables": {k: str((result or {}).get(k)) for k in output_keys},
        "console_output": _CURRENT_CELL_STDOUT.getvalue(),
        "error": None,
    })
    _CURRENT_CELL_STDOUT = None
    return result or {}'''
```

- [ ] **Step 6: Replace `_generate_main_execution` to call cells through the trace shim and return the structured dict**

Replace the existing `_generate_main_execution` method's body so the layer dispatch routes through `_run_cell_with_trace` and the final `return` carries the new shape. Use this exact body:

```python
    def _generate_main_execution(self) -> str:
        """Generate the main workflow execution function."""
        layers = sorted(self.cells_by_layer.keys())

        layer_code_blocks = []

        for layer_num in layers:
            cells = self.cells_by_layer[layer_num]

            if len(cells) == 1:
                cell = cells[0]
                func_name = self._cell_name_to_function(cell.name)
                block = '    # Layer {layer}: {name}\n'.format(layer=layer_num, name=cell.name)
                block += '    print_output("Executing Layer {layer}: {name}")\n'.format(layer=layer_num, name=cell.name)
                block += (
                    '    layer_{layer}_result = await _run_cell_with_trace('
                    '"{name}", {layer}, "sequential", {func}, context)\n'
                ).format(layer=layer_num, name=cell.name, func=func_name)
                block += '    context.update(layer_{layer}_result)'.format(layer=layer_num)
                layer_code_blocks.append(block)
            else:
                cell_names = [c.name for c in cells]
                names_joined = ', '.join(cell_names)
                gather_args = []
                for c in cells:
                    gather_args.append(
                        '_run_cell_with_trace("{n}", {l}, "parallel", {f}, context.copy())'.format(
                            n=c.name, l=layer_num, f=self._cell_name_to_function(c.name)
                        )
                    )
                block = '    # Layer {layer}: PARALLEL ({names})\n'.format(layer=layer_num, names=names_joined)
                block += '    print_output("Executing Layer {layer} in parallel: {names}")\n'.format(layer=layer_num, names=names_joined)
                block += '    layer_{layer}_results = await asyncio.gather(\n'.format(layer=layer_num)
                block += '        ' + (',\n        ').join(gather_args) + '\n'
                block += '    )\n'
                block += '    for result in layer_{layer}_results:\n'.format(layer=layer_num)
                block += '        context.update(result)'
                layer_code_blocks.append(block)

        layers_joined = '\n\n'.join(layer_code_blocks)

        plan_meta_literal = repr({
            "cells": [
                {
                    "name": c.name,
                    "description": c.description or "",
                    "layer": c.layer,
                    "layer_mode": "parallel" if len(self.cells_by_layer.get(c.layer, [])) > 1 else "sequential",
                    "step_number": c.step_number,
                }
                for c in self.plan.cells
            ]
        })

        return '''# =============================================================================
# MAIN WORKFLOW EXECUTION
# =============================================================================

PLAN_META: Dict[str, Any] = {plan_meta}


async def run_workflow(
    user_input: str,
    attached_file_ids: Optional[List[int]] = None
) -> Dict[str, Any]:
    """Execute the complete workflow."""
    context: Dict[str, Any] = {{
        "user_input": user_input,
        "attached_file_ids": attached_file_ids or []
    }}
    CELLS_TRACE.clear()

    print_output("Starting workflow with input: {{}}...".format(user_input[:100]))

{layers}

    print_output("Workflow completed successfully!")

    return {{
        "context": context,
        "cells_trace": list(CELLS_TRACE),
        "plan_meta": PLAN_META,
    }}'''.format(layers=layers_joined, plan_meta=plan_meta_literal)
```

- [ ] **Step 7: Run the combiner trace tests**

Run: `pytest tests/workflow/test_combiner_trace.py -v`
Expected: all 7 tests pass. If `combine_workflow_cells` is not module-level, the test will tell you — confirm it's exported from `api/workflow/cell/combiner.py`.

- [ ] **Step 8: Run existing combiner tests to confirm no regression**

Run: `pytest tests/ -k "combiner" -v`
Expected: existing tests still pass; if any expected the old flat-dict return shape, update them to read `result["context"]` instead.

- [ ] **Step 9: Commit**

```bash
git add api/workflow/cell/combiner.py tests/workflow/__init__.py tests/workflow/test_combiner_trace.py
git commit -m "feat(combiner): emit per-cell trace and plan_meta from execute_workflow"
```

---

## Task 9: Builder API endpoint `POST /api/workflows/{workflow_id}/report`

**Files:**
- Modify: `api/main.py`
- Create: `tests/test_report_endpoint.py`

- [ ] **Step 1: Write the failing test**

Create `tests/test_report_endpoint.py`:

```python
"""Why: the report endpoint is the only path the builder UI calls; its
success/failure paths and shape changes break the dropdown directly."""
from datetime import datetime, timezone
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from api.main import app

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    return TestClient(app)


def _example(example_id: str = "ex-1") -> dict:
    return {
        "example_id": example_id,
        "query": "Test query",
        "cells": [
            {
                "index": 1,
                "name": "do_thing",
                "status": "completed",
                "input_variables": {"user_input": "x"},
                "output_variables": {"result": "ok"},
            }
        ],
        "final_output_variables": {"result": "ok"},
    }


def _body(fmt: str, examples: list[dict]) -> dict:
    return {
        "format": fmt,
        "workflow_name": "Smoke",
        "workflow_description": "",
        "examples": examples,
    }


def test_pdf_single_example_returns_pdf_bytes(client):
    """Why: single example must NOT zip — clients download as .pdf."""
    r = client.post("/api/workflows/wf-test/report",
                    json=_body("pdf", [_example()]))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-"
    assert "filename=" in r.headers["content-disposition"]


def test_docx_single_example_returns_docx_bytes(client):
    """Why: DOCX MIME type must be set so browsers/Word recognise the file."""
    r = client.post("/api/workflows/wf-test/report",
                    json=_body("docx", [_example()]))
    assert r.status_code == 200
    assert "officedocument.wordprocessingml" in r.headers["content-type"]


def test_multiple_examples_returns_zip(client):
    """Why: N examples bundle into a single zip download — one click, all
    reports."""
    r = client.post(
        "/api/workflows/wf-test/report",
        json=_body("pdf", [_example("a"), _example("b")]),
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(r.content)) as z:
        assert len(z.namelist()) == 2


def test_unknown_format_returns_400(client):
    """Why: unknown formats must fail loud at the API boundary."""
    r = client.post("/api/workflows/wf-test/report",
                    json=_body("html", [_example()]))
    assert r.status_code in (400, 422)


def test_empty_examples_returns_400(client):
    """Why: empty payload is a client bug — must be rejected, not silently
    return an empty zip."""
    r = client.post("/api/workflows/wf-test/report", json=_body("pdf", []))
    assert r.status_code in (400, 422)
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/test_report_endpoint.py -v`
Expected: 404 from FastAPI — endpoint not registered.

- [ ] **Step 3: Add the endpoint to `api/main.py`**

Find the location near other workflow endpoints (search for `@api_router.post("/workflow/generate-package`). Above that line, insert:

```python
class _ReportExampleRequest(BaseModel):
    example_id: str
    query: str = ""
    cells: list[dict] = Field(default_factory=list)
    final_output_variables: dict[str, str] = Field(default_factory=dict)


class _ReportRequest(BaseModel):
    format: Literal["pdf", "docx"]
    workflow_name: str = "Workflow"
    workflow_description: str = ""
    examples: list[_ReportExampleRequest] = Field(min_length=1)


_REPORT_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@api_router.post("/workflows/{workflow_id}/report", tags=["Workflow Runner"])
async def download_workflow_report(workflow_id: str, request: _ReportRequest):
    """Render the workflow's run as PDF or DOCX (zipped if N>1 examples)."""
    from datetime import datetime, timezone

    from .reporting import (
        CellReport,
        ReportPayload,
        bundle_reports,
    )

    payloads: list[ReportPayload] = []
    for ex in request.examples:
        cells = [CellReport.model_validate(c) for c in ex.cells]
        payloads.append(
            ReportPayload(
                workflow_name=request.workflow_name,
                workflow_description=request.workflow_description,
                workflow_id=workflow_id,
                run_id=ex.example_id,
                user_input=ex.query,
                status="completed",
                cells=cells,
                final_output_variables=ex.final_output_variables,
                generated_at=datetime.now(timezone.utc),
            )
        )

    filename, data = bundle_reports(payloads, request.format)
    if filename.endswith(".zip"):
        media_type = "application/zip"
    else:
        media_type = _REPORT_MEDIA_TYPES[request.format]
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
```

Imports needed at the top of `api/main.py` (verify they exist; if not, add them):

```python
from typing import Literal
from fastapi import Response  # if Response isn't already imported via fastapi
from pydantic import BaseModel, Field  # likely already imported
```

- [ ] **Step 4: Run the test and verify it passes**

Run: `pytest tests/test_report_endpoint.py -v`
Expected: all 5 tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/main.py tests/test_report_endpoint.py
git commit -m "feat(api): POST /workflows/{id}/report returns PDF/DOCX (zipped if N>1)"
```

---

## Task 10: Frontend dropdown in `index.html`

**Files:**
- Modify: `index.html`

- [ ] **Step 1: Inspect the current button location**

Read `index.html` line 2670 to confirm the existing `<button onclick="downloadReportPDF()" id="reportButton" ...>📄 Download as Report</button>` block is intact.

- [ ] **Step 2: Replace the button with a dropdown**

In `index.html`, replace this line:

```html
                <button onclick="downloadReportPDF()" id="reportButton" disabled style="background: #6f42c1; color: white; border: none; padding: 10px 15px; border-radius: 4px; cursor: pointer;">📄 Download as Report</button>
```

with:

```html
                <span id="reportDropdownWrapper" style="position: relative; display: inline-block;">
                    <button id="reportButton" disabled
                            onclick="toggleReportMenu()"
                            style="background: #6f42c1; color: white; border: none; padding: 10px 15px; border-radius: 4px; cursor: pointer;">📄 Download Report ▾</button>
                    <div id="reportMenu" hidden
                         style="position: absolute; top: 100%; left: 0; margin-top: 4px; background: white; border: 1px solid #ccc; border-radius: 4px; box-shadow: 0 2px 8px rgba(0,0,0,0.15); z-index: 1000; min-width: 160px;">
                        <button onclick="downloadReport('pdf')"
                                style="display: block; width: 100%; text-align: left; background: none; border: none; padding: 10px 14px; cursor: pointer; font-size: 0.9rem;">📄 PDF</button>
                        <button onclick="downloadReport('docx')"
                                style="display: block; width: 100%; text-align: left; background: none; border: none; padding: 10px 14px; cursor: pointer; font-size: 0.9rem; border-top: 1px solid #eee;">📝 DOCX</button>
                    </div>
                </span>
```

- [ ] **Step 3: Replace the existing `downloadReportPDF()` body with the new dropdown handler set**

In `index.html`, replace the entire `function downloadReportPDF() { ... }` block (starts at line 8566 and ends with the closing `}` after line 8980) with:

```javascript
        // ============================================
        // DOWNLOAD REPORT — server-side PDF/DOCX render
        // ============================================
        function toggleReportMenu() {
            const menu = document.getElementById('reportMenu');
            if (!menu) return;
            menu.hidden = !menu.hidden;
            if (!menu.hidden) {
                // Close on next outside click / Escape.
                setTimeout(() => {
                    const closeFn = (ev) => {
                        const wrap = document.getElementById('reportDropdownWrapper');
                        if (!wrap || !wrap.contains(ev.target) || ev.key === 'Escape') {
                            menu.hidden = true;
                            document.removeEventListener('click', closeFn);
                            document.removeEventListener('keydown', closeFn);
                        }
                    };
                    document.addEventListener('click', closeFn);
                    document.addEventListener('keydown', closeFn);
                }, 0);
            }
        }

        async function downloadReport(format) {
            document.getElementById('reportMenu').hidden = true;

            if (!currentWorkflowId) {
                alert('Please create and execute a workflow first');
                addLog('❌ No workflow results to export', 'error');
                return;
            }

            addLog(`📄 Generating ${format.toUpperCase()} report...`, 'info');

            try {
                // Gather per-cell trace data from the in-browser state.
                const cellItems = Array.from(document.querySelectorAll('.cell-item'));
                const lastCellItem = cellItems[cellItems.length - 1];
                const lastCellId = lastCellItem ? lastCellItem.id.replace('cell-item-', '') : null;

                const examples = testExamples.map((example, exIndex) => {
                    const cells = cellItems.map((cellItem, cellIndex) => {
                        const cellId = cellItem.id.replace('cell-item-', '');
                        const nameEl = cellItem.querySelector('.cell-item-name');
                        const descEl = cellItem.querySelector('.cell-description-full');
                        const timeEl = cellItem.querySelector('.cell-progress-time');
                        const layerHeader = cellItem.closest('.layer-group')?.querySelector('.layer-header')?.textContent || '';
                        const layerMatch = layerHeader.match(/(\d+)/);
                        const isParallel = /parallel/i.test(layerHeader);

                        const cellOutputs = (currentExampleOutputs[cellId] || {})[example.id] || {};
                        const variables = cellOutputs.variables || {};

                        const inputVariables = {};
                        if (cellIndex === 0) {
                            inputVariables.user_input = example.query || '';
                        } else {
                            // Pull the previous cell's outputs as this cell's inputs (best-effort).
                            const prevId = cellItems[cellIndex - 1].id.replace('cell-item-', '');
                            const prevOuts = (currentExampleOutputs[prevId] || {})[example.id] || {};
                            for (const [k, v] of Object.entries(prevOuts.variables || {})) {
                                inputVariables[k] = String(v);
                            }
                        }
                        const outputVariables = {};
                        for (const [k, v] of Object.entries(variables)) outputVariables[k] = String(v);

                        const timeText = timeEl ? timeEl.textContent.trim() : '';
                        const timeMatch = timeText.match(/([\d.]+)/);
                        const execSeconds = timeMatch ? parseFloat(timeMatch[1]) : null;

                        return {
                            index: cellIndex + 1,
                            name: nameEl ? nameEl.textContent.trim() : `Cell ${cellIndex + 1}`,
                            description: descEl ? descEl.textContent.trim() : '',
                            layer: layerMatch ? parseInt(layerMatch[1], 10) : null,
                            layer_mode: isParallel ? 'parallel' : 'sequential',
                            status: 'completed',
                            execution_time_seconds: execSeconds,
                            input_variables: inputVariables,
                            output_variables: outputVariables,
                            console_output: cellOutputs.output || '',
                            error: null,
                        };
                    });

                    let finalOutputs = {};
                    if (lastCellId) {
                        const lastOut = (currentExampleOutputs[lastCellId] || {})[example.id] || {};
                        const vars = lastOut.variables || {};
                        for (const [k, v] of Object.entries(vars)) finalOutputs[k] = String(v);
                    }

                    return {
                        example_id: String(example.id || `ex-${exIndex + 1}`),
                        query: example.query || '',
                        cells,
                        final_output_variables: finalOutputs,
                    };
                });

                const body = {
                    format,
                    workflow_name: document.getElementById('workflowDescription').value || 'Untitled Workflow',
                    workflow_description: document.getElementById('rawWorkflowDescription').value || '',
                    examples,
                };

                const response = await fetch(`${API_BASE}/workflows/${currentWorkflowId}/report`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', ...getApiHeaders() },
                    body: JSON.stringify(body),
                });
                if (!response.ok) {
                    const text = await response.text();
                    throw new Error(`HTTP ${response.status}: ${text}`);
                }

                const blob = await response.blob();
                const cd = response.headers.get('Content-Disposition') || '';
                const match = cd.match(/filename="?([^";]+)"?/);
                const filename = match ? match[1] : `report.${format === 'pdf' ? 'pdf' : 'docx'}`;
                const url = window.URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.style.display = 'none';
                a.href = url;
                a.download = filename;
                document.body.appendChild(a);
                a.click();
                window.URL.revokeObjectURL(url);
                document.body.removeChild(a);

                addLog(`✅ Downloaded ${filename}`, 'success');
            } catch (error) {
                console.error('Report download error:', error);
                addLog(`❌ Failed to generate report: ${error.message}`, 'error');
                alert(`Failed to generate report: ${error.message}`);
            }
        }
```

- [ ] **Step 4: Verify the page still parses**

Run: `python -c "import html.parser as hp; p=hp.HTMLParser(); p.feed(open('index.html').read()); print('ok')"`
Expected: `ok`. (HTMLParser is forgiving; this catches catastrophic syntax errors only.)

- [ ] **Step 5: Smoke-test the page boots**

Start the backend in another terminal: `cd api && uvicorn main:app --reload &`
Open `http://localhost:8000/` in a browser. Confirm the page loads without console errors.
Stop the backend.

- [ ] **Step 6: Commit**

```bash
git add index.html
git commit -m "feat(ui): replace downloadReportPDF print-dialog with PDF/DOCX dropdown"
```

---

## Task 11: Vendor `api/reporting/` into the deployed-app tarball

**Files:**
- Modify: `api/exporter/vendoring.py`
- Create: `tests/exporter/test_reporting_vendoring.py`

- [ ] **Step 1: Write the failing test**

Create `tests/exporter/test_reporting_vendoring.py`:

```python
"""Why: the deployed app's ability to serve identical reports depends on
the exporter actually shipping the reporting package. A silent miss here
would surface only when a deployed app crashes on first download."""
import importlib.util
import sys
from pathlib import Path

import pytest

from api.exporter.vendoring import write_reporting_package

pytestmark = pytest.mark.unit


def test_write_reporting_package_copies_all_modules(tmp_path: Path):
    """Why: every reporting module must land in the tarball; missing one
    breaks render_report at runtime in the deployed app."""
    out = tmp_path / "deployed_app_root"
    out.mkdir()
    write_reporting_package(out)
    pkg = out / "runs" / "reporting"
    assert pkg.is_dir()
    for name in [
        "__init__.py",
        "payload.py",
        "markdown.py",
        "render_pdf.py",
        "render_docx.py",
        "bundling.py",
    ]:
        assert (pkg / name).is_file(), f"missing in vendored package: {name}"


def test_vendored_package_imports_with_rewritten_relative_paths(tmp_path: Path):
    """Why: the exporter rewrites ``from api.reporting.X`` → ``from .X``;
    if any import is missed, ``import runs.reporting`` blows up at runtime."""
    out = tmp_path / "deployed_app_root"
    out.mkdir()
    write_reporting_package(out)

    # Make ``runs`` importable from tmp_path.
    (out / "runs" / "__init__.py").write_text("")
    sys.path.insert(0, str(out))
    try:
        # Clear any cached import of the package name.
        for k in list(sys.modules):
            if k.startswith("runs"):
                del sys.modules[k]
        spec = importlib.util.find_spec("runs.reporting")
        assert spec is not None, "spec not found"
        mod = importlib.import_module("runs.reporting")
        assert callable(mod.render_report)
        assert callable(mod.bundle_reports)
    finally:
        sys.path.remove(str(out))
        for k in list(sys.modules):
            if k.startswith("runs"):
                del sys.modules[k]
```

- [ ] **Step 2: Run the test and watch it fail**

Run: `pytest tests/exporter/test_reporting_vendoring.py -v`
Expected: ImportError or AttributeError on `write_reporting_package`.

- [ ] **Step 3: Add `write_reporting_package` to `api/exporter/vendoring.py`**

Append to `api/exporter/vendoring.py`:

```python
# Source location of the reporting package, vendored at export time.
_REPORTING_PACKAGE_PATH = Path(__file__).resolve().parent.parent / "reporting"

# Rewrite ``from api.reporting.X`` → ``from .X`` so the package works under
# its new dotted path inside the deployed app.
_REPORTING_FROM_REWRITE = re.compile(
    r"^(?P<indent>[ \t]*)from\s+api\.reporting(?P<rest>(\.[\w.]+)?\s+import\s+)",
    re.MULTILINE,
)


def _rewrite_reporting_imports(source: str) -> str:
    """Make absolute ``from api.reporting...`` imports relative.

    Idempotent: code that already uses relative imports (``from .payload import ...``)
    is left alone because the regex anchors on ``api.reporting``.
    """
    return _REPORTING_FROM_REWRITE.sub(
        lambda m: f"{m.group('indent')}from {m.group('rest').lstrip().replace('.', '', 0)[:0]}.{m.group('rest').lstrip().split(' import ')[0].split('.', 1)[1] if '.' in m.group('rest').lstrip().split(' import ')[0] else ''} import {m.group('rest').lstrip().split(' import ')[1]}".replace("from . import", "from . import"),
        source,
    )


def write_reporting_package(output_root: Path) -> None:
    """Copy ``api/reporting/*.py`` into ``<out>/runs/reporting/`` with rewritten imports.

    The package's intra-package imports already use relative form (``from .payload``),
    so the rewrite is a defensive no-op for those. Any future absolute import
    of the form ``from api.reporting...`` would be rewritten on the fly.
    """
    if not _REPORTING_PACKAGE_PATH.is_dir():
        raise FileNotFoundError(
            f"Reporting package not found at {_REPORTING_PACKAGE_PATH}. "
            "Update api/exporter/vendoring.py if it moved."
        )
    target = output_root / "runs" / "reporting"
    target.mkdir(parents=True, exist_ok=True)
    for src in _REPORTING_PACKAGE_PATH.glob("*.py"):
        rewritten = _rewrite_reporting_imports(src.read_text(encoding="utf-8"))
        (target / src.name).write_text(rewritten, encoding="utf-8")
```

The rewrite expression above is needlessly tangled because of the inline lambda. Replace `_rewrite_reporting_imports` with this cleaner version (overwrite the previous one):

```python
def _rewrite_reporting_imports(source: str) -> str:
    """Make absolute ``from api.reporting...`` imports relative."""

    def repl(m: re.Match) -> str:
        indent = m.group("indent")
        rest = m.group("rest")  # e.g. ``.payload import X`` or `` import X``
        # Strip the leading dot if present so we get ``payload import X`` /
        # ``import X``; then prepend ``.`` for relative form.
        body = rest.lstrip()
        if body.startswith("."):
            body = body[1:]
        if body.startswith("import"):
            return f"{indent}from . {body}"
        return f"{indent}from .{body}"

    return _REPORTING_FROM_REWRITE.sub(repl, source)
```

- [ ] **Step 4: Run the vendoring test**

Run: `pytest tests/exporter/test_reporting_vendoring.py -v`
Expected: both tests pass.

- [ ] **Step 5: Commit**

```bash
git add api/exporter/vendoring.py tests/exporter/test_reporting_vendoring.py
git commit -m "feat(exporter): vendor api/reporting into the deployed-app tarball"
```

---

## Task 12: Wire vendoring into `build_deployed_app_tarball`

**Files:**
- Modify: `api/exporter/builder.py`

- [ ] **Step 1: Read the current `build_deployed_app_tarball`**

Read `api/exporter/builder.py` lines 191–227 to confirm the current call to `write_workflow_package(out, combined_code)` exists.

- [ ] **Step 2: Add the new vendoring call**

In `api/exporter/builder.py`, change the import line at the top:

```python
from .vendoring import write_workflow_package
```

to:

```python
from .vendoring import write_reporting_package, write_workflow_package
```

Then inside `build_deployed_app_tarball`, immediately after the line `write_workflow_package(out, combined_code)`, insert:

```python
        write_reporting_package(out)
```

- [ ] **Step 3: Run the existing exporter integration tests**

Run: `pytest tests/exporter/ -v`
Expected: pre-existing tests still pass; the new `test_reporting_vendoring.py` already passes from Task 11.

- [ ] **Step 4: Verify a tarball includes the reporting package**

Run: `python -c "
from api.exporter.builder import build_deployed_app_tarball
import io, tarfile
saved = {'id': 'abc', 'name': 'X', 'description': '', 'cells': [], 'plan': {'cells': []}, 'attached_files': []}
try:
    fn, buf = build_deployed_app_tarball(saved)
    with tarfile.open(fileobj=buf) as t:
        names = t.getnames()
    print(any('runs/reporting/render_pdf.py' in n for n in names))
except ValueError as e:
    print('expected:', e)
"`

If you get `expected: Saved workflow has no cells.` that's fine — the empty stub correctly fails the no-cells guard. The actual archive composition is exercised by the existing integration tests.

- [ ] **Step 5: Commit**

```bash
git add api/exporter/builder.py
git commit -m "feat(exporter): include reporting package in build_deployed_app_tarball"
```

---

## Task 13: Deployed-app `tasks.py` consumes the new return shape

**Files:**
- Modify: `deployed-app-template/runs/tasks.py`

- [ ] **Step 1: Read the current return-shape handling**

Read `deployed-app-template/runs/tasks.py` lines 175–205 (the lines that read `output` after `_run_async` returns).

- [ ] **Step 2: Update the persistence block**

In `deployed-app-template/runs/tasks.py`, replace:

```python
    run.cells_trace_json = output if isinstance(output, dict) else {"result": output}
    run.output_data_json = run.cells_trace_json

    output_warning = _attach_output_file(run, run.cells_trace_json)
```

with:

```python
    # New combined.py shape: {"context": {...}, "cells_trace": [...], "plan_meta": {...}}.
    # Old shape (pre-trace combiner): a flat context dict. Detect via the
    # presence of a list-typed cells_trace key; fall back to wrapping the
    # legacy dict so existing exported apps keep working until re-export.
    if isinstance(output, dict) and isinstance(output.get("cells_trace"), list):
        run.cells_trace_json = {
            "cells_trace": output.get("cells_trace", []),
            "plan_meta": output.get("plan_meta", {}),
        }
        run.output_data_json = output.get("context", {})
        output_for_attach = run.output_data_json
    else:
        run.cells_trace_json = output if isinstance(output, dict) else {"result": output}
        run.output_data_json = run.cells_trace_json
        output_for_attach = run.cells_trace_json

    output_warning = _attach_output_file(run, output_for_attach)
```

- [ ] **Step 3: Update the existing Django integration test if it asserts on the old shape**

Run: `grep -n "cells_trace_json\|output_data_json" tests/exporter/test_django_integration.py`
If any assertion expects a flat dict, update it to expect the new wrapped shape. Otherwise skip.

- [ ] **Step 4: Run the exporter integration test**

Run: `pytest tests/exporter/test_django_integration.py -v`
Expected: passes (no behavior change for the file-attach path).

- [ ] **Step 5: Commit**

```bash
git add deployed-app-template/runs/tasks.py
git commit -m "feat(deployed-app): consume new combined.py return shape with legacy fallback"
```

---

## Task 14: Deployed-app `run_report` view + URL route

**Files:**
- Modify: `deployed-app-template/runs/views.py`
- Modify: `deployed-app-template/runs/urls.py`
- Modify: `tests/exporter/test_django_integration.py`

- [ ] **Step 1: Read current `urls.py`**

Read `deployed-app-template/runs/urls.py`.

- [ ] **Step 2: Add the URL route**

In `deployed-app-template/runs/urls.py`, alongside the existing `run_detail` path, add:

```python
    path("runs/<int:run_id>/report", views.run_report, name="run_report"),
```

(Place this immediately after the line registering `run_detail` so URL ordering is intuitive.)

- [ ] **Step 3: Add the view**

In `deployed-app-template/runs/views.py`, append (above `protected_media`):

```python
@login_required
def run_report(request, run_id):
    """Render the run as PDF or DOCX via the vendored reporting package."""
    from datetime import datetime, timezone

    from django.http import HttpResponse, HttpResponseBadRequest

    from .reporting import (
        CellReport,
        InputFile,
        ReportPayload,
        render_report,
    )

    fmt = request.GET.get("format", "pdf").lower()
    if fmt not in ("pdf", "docx"):
        return HttpResponseBadRequest("format must be 'pdf' or 'docx'")

    run = get_object_or_404(_runs_for(request.user), pk=run_id)

    trace_payload = run.cells_trace_json or {}
    cells_raw = trace_payload.get("cells_trace") or []
    plan_meta = (trace_payload.get("plan_meta") or {}).get("cells") or []
    plan_by_name = {p.get("name"): p for p in plan_meta if isinstance(p, dict)}

    cells: list[CellReport] = []
    for i, raw in enumerate(cells_raw, start=1):
        if not isinstance(raw, dict):
            continue
        meta = plan_by_name.get(raw.get("name"), {})
        cells.append(
            CellReport(
                index=i,
                name=raw.get("name") or f"Cell {i}",
                description=meta.get("description") or "",
                layer=raw.get("layer") if isinstance(raw.get("layer"), int) else meta.get("layer"),
                layer_mode=raw.get("layer_mode") or meta.get("layer_mode") or "sequential",
                status=raw.get("status") or "completed",
                execution_time_seconds=raw.get("execution_time_seconds"),
                input_variables={k: str(v) for k, v in (raw.get("input_variables") or {}).items()},
                output_variables={k: str(v) for k, v in (raw.get("output_variables") or {}).items()},
                console_output=raw.get("console_output") or "",
                error=raw.get("error"),
            )
        )

    # Final output: outputs of the last execution layer (highest layer number).
    final_outputs: dict[str, str] = {}
    if cells:
        last_layer = max((c.layer or 0) for c in cells)
        for c in cells:
            if (c.layer or 0) == last_layer:
                final_outputs.update(c.output_variables)
    if not final_outputs and isinstance(run.output_data_json, dict):
        # Fallback for legacy runs: dump the flat context as the final output.
        final_outputs = {k: str(v) for k, v in run.output_data_json.items()}

    elapsed = None
    if run.started_at and run.finished_at:
        elapsed = (run.finished_at - run.started_at).total_seconds()

    payload = ReportPayload(
        workflow_name=settings.WORKFLOW_NAME,
        workflow_description="",
        workflow_id="",
        run_id=str(run.pk),
        user_input=run.user_input or "",
        input_files=[
            InputFile(filename=uf.filename, kind=uf.kind or "")
            for uf in run.uploaded_files.all()
        ],
        status=run.status,
        started_at=run.started_at,
        finished_at=run.finished_at,
        execution_time_seconds=elapsed,
        error_text=run.error_text or "",
        cells=cells,
        final_output_variables=final_outputs,
        generated_at=datetime.now(timezone.utc),
    )

    filename, data = render_report(payload, fmt)
    media = (
        "application/pdf"
        if fmt == "pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    response = HttpResponse(data, content_type=media)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
```

- [ ] **Step 4: Extend the existing Django integration test**

In `tests/exporter/test_django_integration.py`, find the existing test class that boots a Django server against an exported tarball. Add (or, if a similar setup exists already, mirror it):

```python
def test_run_report_returns_pdf(self):
    """Why: the dropdown in run_detail.html points at this endpoint; if it
    404s or returns the wrong MIME, the user sees a download error."""
    self._login()
    run_id = self._create_completed_run_with_trace()
    response = self.client.get(f"/runs/{run_id}/report?format=pdf")
    self.assertEqual(response.status_code, 200)
    self.assertEqual(response["Content-Type"], "application/pdf")
    self.assertTrue(response.content.startswith(b"%PDF-"))


def test_run_report_returns_docx(self):
    """Why: DOCX MIME must be set so Word recognises the file."""
    self._login()
    run_id = self._create_completed_run_with_trace()
    response = self.client.get(f"/runs/{run_id}/report?format=docx")
    self.assertEqual(response.status_code, 200)
    self.assertIn("officedocument.wordprocessingml", response["Content-Type"])


def test_run_report_rejects_unknown_format(self):
    """Why: silently rendering the wrong format would be worse than failing fast."""
    self._login()
    run_id = self._create_completed_run_with_trace()
    response = self.client.get(f"/runs/{run_id}/report?format=html")
    self.assertEqual(response.status_code, 400)


def test_run_report_blocks_other_users(self):
    """Why: ownership rule must extend to the new endpoint or it leaks data."""
    self._login()
    other_run_id = self._create_run_for_other_user()
    response = self.client.get(f"/runs/{other_run_id}/report?format=pdf")
    self.assertEqual(response.status_code, 404)
```

If the test file doesn't already have `_create_completed_run_with_trace()` / `_create_run_for_other_user()` helpers, add minimal ones that insert a `WorkflowRun` row with a `cells_trace_json` dict shaped like `{"cells_trace": [{"name": "c1", "status": "completed", ...}], "plan_meta": {"cells": [...]}}`.

- [ ] **Step 5: Run the integration tests**

Run: `pytest tests/exporter/test_django_integration.py -v`
Expected: the four new tests pass; existing tests continue to pass.

- [ ] **Step 6: Commit**

```bash
git add deployed-app-template/runs/views.py deployed-app-template/runs/urls.py tests/exporter/test_django_integration.py
git commit -m "feat(deployed-app): add /runs/<id>/report endpoint serving PDF/DOCX"
```

---

## Task 15: Replace `output_file` Download with the dropdown in `run_detail.html`

**Files:**
- Modify: `deployed-app-template/runs/templates/runs/run_detail.html`

- [ ] **Step 1: Read the current template**

Read `deployed-app-template/runs/templates/runs/run_detail.html`.

- [ ] **Step 2: Replace the output_file block**

Replace lines 37–40 (the `{% if run.output_file %}` block):

```html
    {% if run.output_file %}
        <h2>Output file</h2>
        <p><a class="btn" href="{{ run.output_file.url }}">Download</a></p>
    {% endif %}
```

with:

```html
    {% if run.status == 'completed' or run.status == 'failed' %}
        <h2>Download report</h2>
        <details class="report-dropdown">
            <summary class="btn">📄 Download Report ▾</summary>
            <ul style="list-style: none; padding: 8px 0; margin: 4px 0; border: 1px solid #ddd; border-radius: 4px; background: #fff; box-shadow: 0 2px 6px rgba(0,0,0,0.1); display: inline-block;">
                <li><a class="btn" style="display: block; padding: 6px 12px;" href="{% url 'run_report' run.pk %}?format=pdf">📄 PDF</a></li>
                <li><a class="btn" style="display: block; padding: 6px 12px;" href="{% url 'run_report' run.pk %}?format=docx">📝 DOCX</a></li>
            </ul>
        </details>
    {% endif %}
```

- [ ] **Step 3: Smoke-test rendering**

Run the existing exporter integration test that exercises template rendering:

```bash
pytest tests/exporter/ -k "smoke or template" -v
```

Expected: passes (template syntax errors would surface here).

- [ ] **Step 4: Commit**

```bash
git add deployed-app-template/runs/templates/runs/run_detail.html
git commit -m "feat(deployed-app): replace output_file Download with PDF/DOCX dropdown"
```

---

## Task 16: Final verification + sweep

**Files:** none

- [ ] **Step 1: Run the full unit suite**

Run: `pytest -m unit -v`
Expected: all unit tests pass, including the new ones in `tests/reporting/`, `tests/workflow/test_combiner_trace.py`, `tests/exporter/test_reporting_vendoring.py`, `tests/test_report_endpoint.py`.

- [ ] **Step 2: Run the integration suite that doesn't require live API keys**

Run: `pytest tests/exporter/ -v`
Expected: passes.

- [ ] **Step 3: Run lint**

Run: `ruff check api/ tests/`
Expected: no new violations.

- [ ] **Step 4: End-to-end smoke check**

In one terminal: `cd api && uvicorn main:app --reload`
In another, exercise the report endpoint with a contrived payload:

```bash
curl -X POST http://localhost:8000/api/workflows/test-id/report \
  -H 'Content-Type: application/json' \
  -d '{"format":"pdf","workflow_name":"Smoke","examples":[{"example_id":"ex1","query":"hi","cells":[{"index":1,"name":"x","status":"completed","input_variables":{},"output_variables":{"r":"ok"}}],"final_output_variables":{"r":"ok"}}]}' \
  -o /tmp/smoke.pdf
file /tmp/smoke.pdf
```

Expected: `/tmp/smoke.pdf: PDF document, version 1.x`

- [ ] **Step 5: Final commit if anything was tweaked**

If you needed to touch anything else (lint fixes, helper additions for tests), commit it now with a descriptive message.

---

## Self-review notes

- Task 1 establishes deps; Task 2 establishes the contract; Tasks 3–7 build the renderers behind that contract.
- Task 8 is the riskiest — it changes the shape of every generated `combined.py`. Task 13's legacy-fallback path mitigates the risk for already-deployed apps.
- Task 9's API endpoint and Task 14's Django view both build a `ReportPayload` from app-specific sources and call the same dispatch — single source of layout truth as designed.
- Task 11's vendoring rewrite is intentionally simple: the reporting package already uses relative imports internally, so the rewrite is a defensive no-op for current code; it exists so future absolute-import additions don't silently break the vendored copy.
- The frontend changes (Task 10) and template changes (Task 15) leave both UIs in working states even if the backend is partially deployed: the dropdown surfaces but the download just errors, no white screens.
