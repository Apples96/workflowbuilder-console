# Workflow Package Contract — v1

This document is the spike output that frontloaded all open-question risk
before the deployed-app template scaffolding work began (issue #2). It pins
the contract that the **exporter** produces and the **deployed Django app**
consumes. Both sides MUST treat this as authoritative; drift here breaks
every customer deployment.

The "workflow package" is the small Python package vendored into a deployed
app's tarball at `workflow_package/`. Its role is to be the only point of
contact between the production-grade Django scaffolding and the workflow
the engineer designed in the builder.

## 1. Entrypoint

```python
async def execute_workflow(
    user_input: str,
    file_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    ...
```

- Lives in `workflow_package/combined.py`.
- Always async; the Django-Q2 task wraps it with `asyncio.run(...)`.
- `file_ids` are **already-uploaded Paradigm file IDs** — never local paths,
  never raw bytes. The Django wrapper is responsible for uploading the
  user's `UploadedFile` rows to Paradigm via the vendored
  `ParadigmClient.upload_file()` *before* calling `execute_workflow`, then
  passing the freshly-minted IDs in.
- Return is a `Dict[str, Any]`. The wrapper stores it whole as
  `output_data_json` and a (filtered) copy as `cells_trace_json`.

The combiner already emits exactly this signature
(`api/workflow/cell/combiner.py::_generate_entry_point`). The exporter does
not modify it.

## 2. Streaming — out of scope for v1

v1 is **batch-return only**. The wrapper awaits `execute_workflow` to
completion and writes a single result row. There is no per-cell callback,
no SSE, no streaming generator.

`cells_trace_json` is populated *after* the run completes by reading the
returned context dict. The `WorkflowRun.status` field is the only live
indicator visible in the UI between `processing` and `completed` /
`failed`.

Cell-by-cell streaming is a deliberate follow-up — we'll extend
`execute_workflow` with a `progress_callback` keyword and update both the
combiner and the wrapper. Issue link to be filed once v1 ships.

## 3. Failure model

Exceptions bubble up out of `execute_workflow`. The wrapper task catches
them at the **outermost level**, captures the traceback, populates
`error_text`, and sets `status=failed`. **Failed runs persist** — they
are not deleted, not silently retried, not hidden. Engineers and admins
can inspect the failure in the run detail view.

The vendored `ParadigmClient` already raises on non-2xx; the workflow
itself can also raise `ValueError`, `RuntimeError`, etc. for business
errors. All are treated identically by the wrapper.

If the local `UploadedFile.file` is missing on disk at run time (e.g.
retention cleanup, manual deletion), the wrapper fails fast with a
clear `FileNotFoundError`-like error before invoking `execute_workflow`.
**No silent fallback to a cached `paradigm_file_id`.**

## 4. ParadigmClient vendoring

The exporter copies `api/paradigm_client_standalone.py` (already in this
repo, ~81 KB, zero builder-internal dependencies) into the tarball as
`workflow_package/paradigm_client.py`.

The combiner currently emits `from paradigm_client import ParadigmClient`
at module top level. Inside the deployed Django app, the
`workflow_package` sits as a subpackage — so the bare import would not
resolve unless we either:

1. inject `workflow_package/` onto `sys.path`, or
2. rewrite the import to a relative one.

We do (2). The exporter rewrites the line to
`from .paradigm_client import ParadigmClient` as a single
deterministic substitution. This avoids any `sys.modules` games at
import time (rejected per the issue) and avoids muddying the deployed
app's `PYTHONPATH`. The rewrite is one regex; tested in
`tests/exporter/test_vendoring.py`.

The deployed Django app does **NOT** import the builder's
`api/paradigm_client.py` (the full client). It uses only the standalone
copy frozen into its own tarball. This guarantees that re-running an
exported app years later does not depend on the builder repo at all.

## 5. Workflow package shape (frozen for v1)

```
workflow_package/
├── __init__.py             # empty
├── combined.py             # exec_workflow + cell functions, generated
├── paradigm_client.py      # vendored from paradigm_client_standalone.py
└── requirements.txt        # the workflow's runtime deps (aiohttp, etc.)
```

The package is **immutable per export**. Re-running an old `WorkflowRun`
uses the same `combined.py` that was vendored at export time — there is
no auto-update mechanism. To pick up workflow edits made in the builder,
the engineer re-exports and redeploys.

## 6. Acceptance for the spike

- This document checked into `docs/`.
- The exporter (issue #2 deliverable 9) implements rewrite (4) verbatim.
- The Django wrapper (issue #2 deliverable 3) imports and calls
  `execute_workflow` exactly as in section 1.
- All four points (entrypoint, streaming, failure, vendoring) are
  enforced by Tier-1 tests.
