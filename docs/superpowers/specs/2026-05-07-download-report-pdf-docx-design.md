# Download Report — PDF / DOCX

**Status:** Approved (design)
**Date:** 2026-05-07
**Owner:** Milo Rignell

## Problem

The "Download as Report" button in the builder (`index.html`, line 8566) opens
the browser print dialog so the user has to manually save as PDF — clunky, and
no DOCX option exists. The deployed Django app shows only a `Download` link to
`WorkflowRun.output_file` (line 39 of `run_detail.html`), which is whatever
artifact the workflow itself emits — there is no auto-generated audit report.

The user wants:

1. A single "Download Report ▾" dropdown with **PDF** and **DOCX** choices.
2. The dropdown to live in **both** the builder (`index.html`) and the deployed
   Django app (`run_detail.html`), replacing the current `output_file` Download.
3. **Identical content** in both reports: a clearly-formatted main result drawn
   from the final cell's output, followed by annexes containing run metadata
   and per-cell execution detail.

## Goals & non-goals

**Goals**

- One canonical reporting code path that both apps invoke (no drift).
- PDF and DOCX renders that are *parallel* in structure (same headings, same
  data, same ordering) — not byte-identical, but logically identical.
- Server-side rendering (no browser print dialog).
- Per-cell trace data captured at runtime so the deployed app's report can
  show the same Annex B as the builder's.
- Backward compatibility for existing exported tarballs (older `combined.py`
  return shape still functional, but only emits the lighter Annex A).

**Non-goals**

- A WYSIWYG report builder. Layout is fixed in code.
- Replacing the workflow-emitted `output_file_path` mechanism. That feature is
  removed from the UI in favor of the new report; the underlying field on
  `WorkflowRun` stays in the schema (frozen across exports per `models.py`
  comment) but is no longer surfaced in the template.
- Multi-language reports. English first; localization later.
- Email or scheduled delivery of reports.

## Architecture

### Shared reporting package

New package `api/reporting/`:

```
api/reporting/
├── __init__.py        # exposes render_report(payload, format) -> (filename, bytes)
├── payload.py         # Pydantic models: ReportPayload, CellReport, InputFile
├── markdown.py        # markdown → renderer-neutral block list (headings,
│                      # paragraphs, bullets, tables, bold/italic spans)
├── render_pdf.py      # reportlab implementation
├── render_docx.py     # python-docx implementation
└── bundling.py        # zip multi-example payload list into one archive
```

`render_report(payload, format)` returns `(filename, bytes)`. `format` is the
literal string `"pdf"` or `"docx"`. `bundle_reports(payloads, format)` returns
`(filename, bytes)` for a zip containing N rendered reports.

The `markdown.py` module exists so PDF and DOCX renderers consume the same
parsed block tree. The block tree is the single source of *content* truth
between the two formats — both renderers walk it and emit format-specific
output. Page/section *layout* (titles, annex breaks, tables-of-metadata) lives
in each renderer separately but follows the structure described under "Report
layout" below.

### Data contract

`api/reporting/payload.py`:

```python
class CellReport(BaseModel):
    index: int                          # 1-based execution order
    name: str
    description: str = ""
    layer: int | None = None            # parallel-layer number; None = sequential
    layer_mode: str = "sequential"      # "sequential" | "parallel"
    status: str                         # "completed" | "failed" | "skipped"
    execution_time_seconds: float | None = None
    input_variables: dict[str, str]     # rendered as strings, truncated
    output_variables: dict[str, str]
    console_output: str = ""
    error: str | None = None

class InputFile(BaseModel):
    filename: str
    kind: str = ""                      # slot name in deployed app, "" elsewhere

class ReportPayload(BaseModel):
    workflow_name: str
    workflow_description: str = ""
    workflow_id: str | None = None      # builder: workflow id; deployed: ""
    run_id: str | None = None           # builder: example id; deployed: run pk

    user_input: str = ""
    input_files: list[InputFile] = []
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    execution_time_seconds: float | None = None
    error_text: str = ""

    cells: list[CellReport]
    final_output_variables: dict[str, str]   # see "final-cell selection" below

    generated_at: datetime              # filled by renderer if not pre-set
```

**Final-cell selection:** `final_output_variables` is the union of the output
variables produced by every cell in the *last execution layer* (the highest
`layer` number). For sequential workflows this is just the last cell's
outputs; for workflows whose final layer runs multiple cells in parallel, all
of those cells' outputs are merged (last-write-wins on key collision, matching
the runtime `context.update(...)` behavior in the combiner).

Truncation rule: any string variable value longer than `MAX_VAR_CHARS = 5000`
is truncated to that length with a trailing `[…truncated, N more chars]`
marker. Console output uses `MAX_CONSOLE_CHARS = 10000` with the same
treatment.

### Combiner change (per-cell trace)

`api/workflow/cell/combiner.py` is modified so the generated `combined.py`
returns a richer structure:

```python
return {
    "context": context,                 # final accumulated variables (compat)
    "cells_trace": [                    # NEW: per-cell trace
        {
            "name": "extract_buyer_info",
            "layer": 1,
            "started_at": "2026-05-07T14:01:23.456Z",
            "execution_time_seconds": 12.3,
            "status": "completed",
            "input_variables": {"user_input": "..."},
            "output_variables": {"buyer_name": "...", "siret": "..."},
            "console_output": "CELL_OUTPUT: ...\n",
            "error": None,
        },
        ...
    ],
    "plan_meta": {                      # NEW: cell descriptions & order from plan
        "cells": [
            {"name": "extract_buyer_info", "description": "...", "layer": 1,
             "layer_mode": "sequential", "step_number": 1},
            ...
        ],
    },
}
```

Implementation:

- A small helper `_run_cell_with_trace(name, fn, context)` is generated into
  the combined module. It snapshots the context keys, runs the cell with
  stdout redirected into a per-cell buffer, times it, diffs the context to
  identify outputs, and appends a trace entry.
- `plan_meta` is emitted as a Python literal at the bottom of the generated
  file. It is filled from the plan at combine time, not at runtime.
- Order of cells in `cells_trace` is execution order (sequential layers in
  order; cells within a parallel layer in `asyncio.gather` order).

Backward compatibility: `deployed-app-template/runs/tasks.py` checks for the
presence of `cells_trace` in the return value. If absent (old exported app
running on an old `combined.py`), it falls back to the existing flat-context
behavior and the report renders only Annex A.

### Vendoring

`api/exporter/vendoring.py` gains a `write_reporting_package(out_root)`
function called from `api/exporter/builder.py`. It:

1. Copies `api/reporting/*.py` into `<out>/runs/reporting/` (new directory).
2. Rewrites the `from api.reporting...` / `from .` imports the same way
   `combined.py` is rewritten today.
3. Adds `reportlab` and `python-docx` to the deployed app's
   `requirements.txt` if not already present (idempotent).

### Builder API endpoint

`POST /api/workflows/{workflow_id}/report` in `api/main.py`.

Request body (Pydantic-validated):

```python
class ReportExampleRequest(BaseModel):
    example_id: str
    query: str = ""
    cells: list[CellReport]
    final_output_variables: dict[str, str]

class ReportRequest(BaseModel):
    format: Literal["pdf", "docx"]
    examples: list[ReportExampleRequest]   # 1..N
```

Server resolves `workflow_id` to the saved workflow row (for workflow_name,
description, plan metadata), builds one `ReportPayload` per example, and:

- 1 example → returns `render_report(payload, format)` directly
- N examples → returns `bundle_reports(payloads, format)`

Response: `application/pdf` | binary DOCX | `application/zip` with
`Content-Disposition: attachment; filename=...` and an explicit length.

### Deployed app endpoint

`GET /runs/<int:run_id>/report?format=<pdf|docx>` in
`deployed-app-template/runs/views.py`. Decorated with `@login_required`,
ownership enforced via `_runs_for(request.user)`. Default format = `pdf` if
omitted; unknown format → 400.

Server reads `WorkflowRun` (status, started_at, finished_at, user_input,
error_text), `UploadedFile` rows (input_files), and `cells_trace_json`
(structured per the new combiner). Builds `ReportPayload`, calls
`render_report`, returns `FileResponse` with explicit `Content-Disposition`.

### Frontend (builder)

`index.html` line 2670:

```html
<div class="report-dropdown" id="reportDropdown">
  <button id="reportButton" disabled
          onclick="toggleReportMenu()">📄 Download Report ▾</button>
  <div class="report-menu" id="reportMenu" hidden>
    <button onclick="downloadReport('pdf')">📄 PDF</button>
    <button onclick="downloadReport('docx')">📝 DOCX</button>
  </div>
</div>
```

`downloadReport(format)` collects the in-memory state — `currentWorkflowId`,
`testExamples`, `currentExampleOutputs`, plus per-cell metadata gathered from
the cell DOM (name, description, layer, status, execution time as already
shown in the UI) — POSTs it to the new endpoint, and triggers a blob download
from the response. Failure paths log via `addLog` and `alert`. Clicking
outside the menu or pressing Escape closes it.

The dropdown replaces the existing `downloadReportPDF()` print-dialog flow;
that function is removed.

### Frontend (deployed app)

`deployed-app-template/runs/templates/runs/run_detail.html`:

The current `output_file` Download block (lines 37–40) is removed. In its
place, a small details/summary dropdown:

```html
{% if run.status == 'completed' or run.status == 'failed' %}
<details class="dropdown">
    <summary class="btn">📄 Download Report ▾</summary>
    <ul>
        <li><a href="{% url 'run_report' run.pk %}?format=pdf">📄 PDF</a></li>
        <li><a href="{% url 'run_report' run.pk %}?format=docx">📝 DOCX</a></li>
    </ul>
</details>
{% endif %}
```

The dropdown shows for both `completed` and `failed` runs — a failed-run report
is genuinely useful for debugging (Annex A surfaces `error_text`, Annex B shows
which cell failed and where). It is hidden for in-progress states (`pending`,
`uploaded`, `embedded`, `processing`) where there is nothing to report yet.

(`<details>`/`<summary>` is used to avoid shipping JS in a server-rendered
template that currently has none.)

## Report layout

Same logical structure for PDF and DOCX.

**Page 1+ — Main content**

- Title (workflow name)
- Subtitle (`user_input` snippet, ≤120 chars)
- Generated timestamp + status badge
- "Final result" section: each variable in `final_output_variables` rendered
  with markdown awareness (headings, bullets, bold, italic, tables).

**Annex A — Run metadata** (forced new page)

- Workflow ID / Run ID
- Status (with color)
- User input (full text, in a quote block)
- Input files (filename + kind)
- Started at / Finished at / Total execution time
- Total cells executed
- Workflow description (the natural-language description)
- Error text (if `status == "failed"`)

**Annex B — Per-cell details** (forced new page; one section per cell)

For each cell in execution order:

- Heading: `Cell N: <name>` + layer badge if parallel
- Description (italic)
- Status + execution time
- Input variables (key → value, truncated per the rule above)
- Output variables (key → value, markdown-aware)
- Console output (monospaced block)
- Error block (if any, highlighted)

If the deployed app is running on a legacy `combined.py` without a trace,
Annex B is omitted and a one-line note appears at the bottom of Annex A:
"Per-cell trace not available for this run (workflow exported before
trace support)."

**Footer**: "Report generated on `<timestamp>`" + page numbers.

## Markdown handling

`api/reporting/markdown.py` parses the subset of markdown emitted by the
workflow:

- Headings `#` through `####`
- Bold `**text**`, italic `*text*`
- Bullets `- ` / `* ` / `• `
- Tables (pipe-delimited with `|---|` separators)
- Horizontal rules `---`
- Code spans (single backtick, monospace inline)
- Code blocks (triple-backtick, monospace block)
- Plain paragraphs

The parser yields a `list[Block]` where each block is a typed object
(`Heading`, `Paragraph`, `BulletList`, `Table`, `CodeBlock`, etc.). Each
renderer (`render_pdf`, `render_docx`) walks this list and emits
format-specific output. Inline spans are a separate `list[InlineSpan]` per
text-bearing block.

## Testing

**Unit tests (no API key, marked `unit`):**

- `tests/reporting/test_payload.py` — Pydantic round-trips, truncation
  defaults, missing-field handling.
- `tests/reporting/test_markdown.py` — markdown parser produces the expected
  block tree for headings, bullets, tables, bold/italic, code blocks.
- `tests/reporting/test_render_pdf.py` — render a fixture payload, assert
  bytes start with `%PDF-`, parse with `pypdf` to count pages and find
  expected headings ("Final result", "Annex A", "Annex B", every cell name).
- `tests/reporting/test_render_docx.py` — render a fixture payload, open
  with `python-docx`, assert expected paragraphs and tables exist by text.
- `tests/reporting/test_bundling.py` — multi-payload → zip with N entries
  named `report_example-N_<slug>.<ext>`; single payload → raw file.
- `tests/exporter/test_reporting_vendoring.py` — exporter copies the
  reporting package; rewritten imports resolve via `importlib`; `reportlab`
  and `python-docx` appear in the rendered `requirements.txt`.
- `tests/workflow/test_combiner_trace.py` — generated `combined.py` from a
  two-cell stub plan returns `{context, cells_trace, plan_meta}`; per-cell
  `execution_time_seconds > 0`; stdout from a `print_output(...)` call
  appears in the matching cell's `console_output`.

**Integration tests:**

- `tests/exporter/test_django_integration.py` — extend the existing test to
  hit `/runs/<id>/report?format=pdf` and `?format=docx` against a fixture
  `WorkflowRun`; assert valid PDF/DOCX bytes returned and ownership rules
  enforced (anonymous = redirect, other-user = 404).
- `tests/test_workflow_api.py` — `POST /workflows/{id}/report` happy paths
  (PDF + DOCX, single + multi-example), and 404 for unknown workflow.

**Browser test (Playwright, opt-in):**

- `tests/browser/test_report_download.py` — open the saved-workflows panel,
  trigger a workflow, click `Download Report ▾`, click `PDF`, assert a
  download is triggered with `Content-Type: application/pdf`.

## Backward compatibility

- `WorkflowRun.cells_trace_json` shape change: old runs had a flat context
  dict; new runs have `{context, cells_trace, plan_meta}`. Reporting code
  detects the shape via `isinstance(payload.get("cells_trace"), list)` and
  degrades gracefully (Annex B omitted with a footer note) for old runs.
- Existing exported tarballs continue to work; engineers re-export to get
  the richer report.
- The `WorkflowRun.output_file` field stays in the model (its docstring
  forbids schema changes). Only the template surface is updated.

## Files touched

**New**

- `api/reporting/__init__.py`
- `api/reporting/payload.py`
- `api/reporting/markdown.py`
- `api/reporting/render_pdf.py`
- `api/reporting/render_docx.py`
- `api/reporting/bundling.py`
- `tests/reporting/test_payload.py`
- `tests/reporting/test_markdown.py`
- `tests/reporting/test_render_pdf.py`
- `tests/reporting/test_render_docx.py`
- `tests/reporting/test_bundling.py`
- `tests/exporter/test_reporting_vendoring.py`
- `tests/workflow/test_combiner_trace.py`

**Modified**

- `api/workflow/cell/combiner.py` — emit per-cell trace + plan_meta
- `api/exporter/vendoring.py` — write reporting package + add deps
- `api/exporter/builder.py` — call `write_reporting_package`
- `api/main.py` — `POST /api/workflows/{workflow_id}/report` endpoint
- `index.html` — replace `downloadReportPDF` with dropdown + `downloadReport(format)`
- `deployed-app-template/runs/views.py` — `run_report` view
- `deployed-app-template/runs/urls.py` — route for `run_report`
- `deployed-app-template/runs/tasks.py` — consume new return shape (with fallback)
- `deployed-app-template/runs/templates/runs/run_detail.html` — replace
  output_file Download with dropdown
- `requirements.txt` — add `reportlab>=4.0`, `python-docx>=1.1`
- `deployed-app-template/requirements.txt` — same two
- `tests/exporter/test_django_integration.py` — hit the new endpoint

## Open risks

- `reportlab` and `python-docx` add ~20MB to the deployed-app container
  image. Acceptable.
- Markdown parser is hand-rolled to keep it dependency-free and to avoid
  HTML→PDF/DOCX conversion paths that drag in heavy native deps. The
  trade-off is that unusual markdown (nested tables, footnotes) won't
  render; cells that produce such markdown will see them as plain text.
- The combiner change touches generated code that downstream engineers may
  have inspected; the new return-shape branch in `tasks.py` keeps
  already-deployed apps working without re-export.
