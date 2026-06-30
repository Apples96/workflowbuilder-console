# Upload a workflow-description document

**Date:** 2026-06-23
**Status:** Design — approved, pending implementation plan

## Problem

In the first section of the Workflow Builder ("Describe your desired workflow in
natural language:"), the only way to provide a workflow description is to type it
into the `#rawWorkflowDescription` textarea. Users often already have the
description written up in a document (a PDF spec, a Word doc), sometimes
containing tables, diagrams, or annotated screenshots. They should be able to
upload that document instead of retyping it — and the visual content (tables,
graphs) should inform the generated workflow, not be discarded.

## Goal

Give the user a second, equivalent way to supply the workflow description: upload
a document. The document is passed **natively to Claude** at the enhance step
(preserving tables/graphs via PDF vision), rather than having its text scraped
out. Typed text and uploaded files converge on a single consumption path.

## Key facts established during design

- **The enhancer is the single injection point.** `WorkflowEnhancer.enhance_workflow_description`
  (`api/workflow/core/enhancer.py:114`) is the first place the raw description hits
  Claude. It currently sends `messages=[{"role":"user","content": user_message}]`
  where `user_message` is a plain string. Everything downstream (planner,
  cell-gen, evaluator) consumes the **enhanced text** the enhancer produces — so
  the document only needs to reach the enhance step. It travels exactly once.
- **The enhancer model supports vision.** Default `anthropic_model` is
  `claude-sonnet-4-20250514` (`api/config.py:111`). All Claude 4 models process
  PDF document blocks as text + per-page images, so charts/diagrams are seen.
- **Claude's `document` block accepts only PDF, plain text, and images** — not
  `.docx`. Per Anthropic's docs, the recommended path for Word with visuals is to
  **convert `.docx` → PDF first**, then send the PDF (LibreOffice renders embedded
  images/charts into the PDF, so they remain visible to Claude).
- **What survives downstream is only the enhancer's text output.** Visual *intent*
  ("the diagram shows a 3-stage approval flow") is captured because the enhancer
  describes it in words. Precise data locked in a graph survives only insofar as
  the enhancer transcribes it; the raw image is not available to execution cells.
  This is acceptable: this feature informs the *description*, not runtime inputs.
- **No `enhancer.md` change.** Given the document and the existing instruction to
  produce a clear enhanced description, Claude uses visual content natively. A
  "look at the images" line would be speculative and cuts against the project's
  "generalize, don't pile up rules" prompt guidance (YAGNI).

## Design

### Unified path: description → Claude content blocks

Whether the user types text or uploads a file, the description becomes a **list of
Claude content blocks** that the enhancer sends as `messages[0].content`:

| Input              | Becomes                                                                 |
|--------------------|-------------------------------------------------------------------------|
| Typed text         | `[{"type":"text","text":"Raw workflow description: <text>"}]`            |
| `.txt` / `.md`     | decoded to text → same text block as typed text                         |
| `.pdf`             | `[{document: base64 application/pdf}, {text: "The workflow description is in the attached document."}]` |
| `.docx`            | converted to PDF (LibreOffice) → same as `.pdf`                          |

The text block paired with a document is correct input labeling (you cannot send
a bare document with no instruction), not a prompt rule.

### Backend

**`api/models.py` — `WorkflowDescriptionEnhanceRequest`:**
- `description: Optional[str]` (was required).
- New `description_document: Optional[DescriptionDocument]` where
  `DescriptionDocument = {filename: str, content_base64: str}`.
- A validator requires **exactly one** of `description` / `description_document`
  to be present (fail loudly: 422 if neither or both). `media_type` is derived
  server-side from the filename extension, not trusted from the client.

**`api/main.py` — `/workflows/enhance-description`:**
- If `description_document` is present, decode it and build the content blocks
  (see builder below); otherwise use the `description` string as today.
- Pass the resulting `user_content` (str or list) to the enhancer.

**New content-block builder (module under `api/workflow/`, e.g. `description_input.py`):**
- `build_enhancer_content(description: str | None, document: DescriptionDocument | None) -> str | list[dict]`
- Extension dispatch (case-insensitive):
  - `.txt`, `.md` → decode UTF-8 (fail loudly on undecodable bytes) → text block.
  - `.pdf` → base64 document block + labeling text block.
  - `.docx` → `_docx_to_pdf()` → base64 document block + labeling text block.
  - anything else → `HTTPException(400, "Unsupported description document type: …")`.
- Validation (all fail loudly):
  - decoded file size > 32 MB → 413 (Claude's request payload cap).
  - zero-byte upload, empty text after decode, or empty/zero-page PDF after
    conversion → 422.
- `_docx_to_pdf(docx_bytes) -> bytes`: write to a temp dir, shell out to
  `soffice --headless --convert-to pdf --outdir <tmp> <file>`, read the result.
  If the `soffice` binary is absent (e.g. Vercel / non-Docker runtime) raise a
  clear error naming LibreOffice as the missing dependency — never silently fall
  back to text extraction.

**`api/workflow/core/enhancer.py` — `enhance_workflow_description`:**
- Change the first parameter to `user_content: str | list[dict]`.
- If `str`: wrap as today (`"Raw workflow description: {}"`).
- If `list`: use directly as `messages[0].content`; the `output_example` block (if
  any) is appended in both branches.
- Logging uses a short text summary (filename or text prefix), not the raw bytes.

Base64 PDF `document` blocks are GA — **no beta header** required.

### Dockerfile

Add LibreOffice Writer to the existing `apt-get` block (Render runs the Dockerfile,
so the binary is present at runtime):

```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    libreoffice-writer-nogui \
    && rm -rf /var/lib/apt/lists/*
```

Use `libreoffice-writer-nogui` (Writer only), **not** the full `libreoffice`
meta-package — Word→PDF needs only Writer, keeping the image ~300–450 MB smaller.

### Frontend (`index.html`)

- Add a "📄 Upload description" control inside the existing "Describe & Enhance Your
  Workflow" panel (near `#rawWorkflowDescription`, line ~2607). Accepts
  `.pdf,.docx,.txt,.md`.
- Attaching a file: store the `File` object in a JS global (e.g.
  `descriptionDocFile`), hide/disable the textarea, and show a chip
  (`📄 spec.docx · 48 KB · ✕`). The chip's presence is the user's only feedback
  that the doc loaded; "✕" clears the global and restores the textarea. Typing and
  uploading are mutually exclusive.
- A single helper builds the enhance request body: if `descriptionDocFile` is set,
  read it as base64 and send `description_document: {filename, content_base64}`;
  otherwise send `description: <textarea text>`.
- `runAllWorkflow` (line ~7955) and `enhanceWorkflowDescription` (line ~4690) call
  that helper. Drop the "empty description" guard when a doc is attached; require
  *either* text or a doc.
- "Hidden" is honored naturally: the raw doc is never shown; the enhancer's output
  text surfaces in the description field exactly as today.

## Testing

- **Unit (`-m unit`, no API key)** for `build_enhancer_content`:
  - `.txt` and `.md` → text block carrying the decoded content.
  - `.pdf` → document block with `media_type == "application/pdf"`.
  - unsupported extension → 400.
  - zero-byte / empty-after-decode → 422.
  - oversized (>32 MB) → 413.
  - `.docx` → PDF document block. **Skips with a clear reason if `soffice` is not
    installed** (external-binary dependency) — does not fail the suite.
  Each test gets a docstring stating the behavior/regression it guards.
- **Browser (`tests/browser/`, Playwright)**: attach a file → chip appears and
  textarea hides → "Generate" sends `description_document` (assert via a stubbed/
  intercepted enhance call) → "✕" restores the textarea.

## Known limitations (documented, not silently handled)

- `.docx` upload requires LibreOffice on the server. It works on Render's Docker
  service (and the bundled Dockerfile) but **not** on Vercel's serverless runtime;
  the error message says so explicitly.
- Only the enhancer's textual interpretation of a document propagates downstream.
  Raw images are not available to execution cells; precise data buried in a graph
  is preserved only if the enhancer transcribes it into the enhanced description.
- `soffice` headless conversion spikes ~150–300 MB RAM transiently and adds ~1–2 s
  on the first conversion after a deploy — comfortable on Render Standard, tight on
  the 512 MB Starter tier for large docs.

## Out of scope

- Attaching the description document as a *runtime workflow input* (so execution
  cells can read its images) — that is a separate mechanism (`attached_file_ids`).
- Image/spreadsheet description formats beyond PDF/Word/txt/md.
