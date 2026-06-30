# Test Coverage Audit — Workflow Builder

> **Note:** This document is supplementary audit context. The GitLab issues
> are the source of truth for implementation. Link this doc as "Audit context"
> from the parent epic.

## Audit summary

Audited at commit `0d6117c`. Full test run performed.

### What exists

| Layer | Files | Tests |
|-------|-------|-------|
| Unit (`test_unit_*.py`) | 17 | 147 |
| API integration (`test_*_api.py`) | 8 | 60+ |
| Database (`test_*_db.py`) | 2 | 32 |
| Exporter pipeline | 8 | 71 |
| Browser / Playwright | 1 | 4 |
| General integration | 3 | 16 |
| Eval / E2E (manifest-driven) | 10 workflows | 10 scenarios |

- **Markers:** `unit`, `paradigm`, `workflow`, `files`, `integration`, `security`, `slow`
- **Async backend:** `anyio` with `asyncio` mode
- **Coverage tool:** `pytest-cov` (inline flags, no `.coveragerc`, no threshold)
- **CI/CD:** none

### Hard failures (surfaced at `0d6117c`)

| File | Count | Root cause |
|------|-------|------------|
| `tests/test_cell_based.py` | 4 | Missing `@pytest.mark.asyncio`; `workflow_id` fixture undeclared |
| `tests/test_integration.py` + 4 others | ~69 | `httpx.ConnectError` — no server auto-start fixture |

### Flakes (pass in isolation, fail in full suite)

| Cluster | Files | Root cause |
|---------|-------|------------|
| C | `test_unit_analyzer_json_parse.py` (9) | `RuntimeError: Runner.run()` — event loop leaked by prior async tests |
| D | `test_unit_retry.py::TestCallWithRetry` (5) | Same |
| E | `exporter/test_django_integration.py` (16) | `SynchronousOnlyOperation` — Django ORM called inside active event loop |

### Dead test files

- `tests/eval/test_web_integration.py` — 331 lines, 0 pytest functions collected
- `tests/eval/test_mcp_integration.py` — 224 lines, 0 pytest functions collected

### Coverage gaps (by risk)

| Gap | Severity | Issue |
|-----|----------|-------|
| No CI/CD pipeline | Critical | #4 |
| Broken async tests | Critical | #1 |
| Server auto-start missing | High | #2 |
| Asyncio loop contamination | High | #3 |
| Dead eval integration tests | High | #5 |
| Frontend execution UI (0 browser tests for golden path) | High | #6 |
| Streaming execution path not tested | High | #7 |
| `CellOutputEvaluator` — no unit tests | High | #8 |
| Cell-level endpoints (rerun, approve, feedback, execute-single) | Medium | #9 |
| Discovery cache TTL + hydration drift detection | Medium | #10 |
| Concurrent execution safety | Medium | #11 |
| No coverage threshold / `.coveragerc` | Medium | #12 |
| Manual scripts in `tests/`, dead conftest reference | Low | #13 |

## Application surface (for reference)

```
api/
├── main.py               — 50 FastAPI routes, 2448 lines
├── models.py             — API request/response Pydantic models
├── config.py             — Settings
├── paradigm_client.py    — Paradigm API client
├── clients/
│   ├── anthropic_factory.py
│   └── retry.py
├── storage/
│   ├── db.py             — SQLite schema + connection
│   └── saved_workflows.py — CRUD
├── exporter/
│   ├── builder.py        — build_deployed_app_tarball()
│   ├── templater.py      — Jinja2 template rendering
│   └── vendoring.py      — rewrite_paradigm_import()
└── workflow/
    ├── models.py          — WorkflowCell, WorkflowPlan, Workflow
    ├── executable.py
    ├── mcp_gateway.py     — MCPGateway
    ├── web_gateway.py     — WebGateway
    ├── cell/
    │   ├── combiner.py
    │   ├── evaluator.py   — CellOutputEvaluator (LLM-as-judge)
    │   ├── executor.py
    │   ├── generator.py
    │   ├── planner.py
    │   └── static_analyzer.py
    ├── core/
    │   ├── analyzer.py
    │   ├── enhancer.py
    │   └── executor.py    — WorkflowExecutor (storage/retrieval)
    └── generators/
        ├── mcp_package.py
        └── workflow_package.py
```

## Test execution commands

```bash
# Unit tests (no server, no API key)
cd tests && pytest -m unit

# Full suite (server auto-starts after Issue 2 is implemented)
cd tests && pytest

# Browser tests (requires playwright install chromium)
pytest tests/browser

# Eval suite (requires running backend + LIGHTON_API_KEY)
python tests/eval/runner.py

# Coverage report
cd tests && pytest --cov --cov-report=term-missing
```

## Key design decisions

- **Server auto-start pattern:** Follow `tests/browser/conftest.py` exactly —
  spawn `uvicorn` as a subprocess on a free port, poll `/health`, yield base
  URL, teardown. Do not hardcode `localhost:8000`.
- **Async test isolation:** The asyncio event loop contamination (Flakes C/D/E)
  must be fixed at the `pytest-asyncio` configuration level, not test-by-test.
  The fix must not change test behaviour, only loop lifecycle.
- **No mocking of the database or Paradigm client in integration tests** — the
  project has been burned by this before (see memory). Use real subprocesses
  and real SQLite DBs.
- **Browser tests use subprocess backends** — each test gets its own `uvicorn`
  process and isolated SQLite DB. Never share state across browser tests.
- **Evaluator unit tests mock Anthropic only** — the Paradigm client, storage,
  and cell executor are real; only the LLM call is mocked.
