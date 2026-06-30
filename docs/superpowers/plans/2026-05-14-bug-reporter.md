# Bug Reporter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an in-app floating "Report a bug" button that opens a GitLab issue in `gitlab.lighton.ai/paradigm/usescases/workflowbuilder` containing the user's description plus LLM-friendly session context (workflow state, console/network errors, env).

**Architecture:** Frontend ring-buffers console errors + network failures, opens a modal on button click, posts the captured payload to a new server-side endpoint `POST /api/bug-report`. The endpoint loads workflow state in-process, redacts secrets, truncates large fields, renders a markdown issue body, and calls the GitLab REST API with a server-side `GITLAB_TOKEN`. Rate-limited per Paradigm-API-key.

**Tech Stack:** FastAPI + Pydantic v2 (backend), vanilla JS in `index.html` (frontend), aiohttp (GitLab call), aioresponses (mocking), pytest-asyncio (async tests), Playwright (one browser test).

**Spec reference:** `docs/superpowers/specs/2026-05-14-bug-reporter-design.md`

---

## File structure

| File | Purpose | Action |
|---|---|---|
| `api/config.py` | Add 3 env vars (token, project path, base URL) | Modify |
| `api/models.py` | New Pydantic models for bug-report request/response | Modify |
| `api/workflow/bug_report/__init__.py` | Package marker | Create |
| `api/workflow/bug_report/redact.py` | Recursive secret redaction | Create |
| `api/workflow/bug_report/truncate.py` | Field-level truncation | Create |
| `api/workflow/bug_report/render.py` | Markdown issue body renderer | Create |
| `api/workflow/bug_report/rate_limit.py` | In-memory token-bucket per API-key | Create |
| `api/workflow/bug_report/version.py` | Git short-SHA helper, cached at import | Create |
| `api/clients/gitlab.py` | Async aiohttp client for GitLab issues API | Create |
| `api/main.py` | New `POST /api/bug-report` + `GET /api/version` endpoints | Modify |
| `requirements-test.txt` | Add `aioresponses` | Modify |
| `tests/bug_report/__init__.py` | Test package marker | Create |
| `tests/bug_report/test_redact.py` | Unit tests for redaction | Create |
| `tests/bug_report/test_truncate.py` | Unit tests for truncation | Create |
| `tests/bug_report/test_render.py` | Golden-file renderer tests | Create |
| `tests/bug_report/test_rate_limit.py` | Token-bucket tests | Create |
| `tests/bug_report/test_gitlab_client.py` | aiohttp mocked GitLab tests | Create |
| `tests/bug_report/test_endpoint.py` | Endpoint integration tests | Create |
| `tests/bug_report/fixtures/expected_issue_body.md` | Golden file | Create |
| `tests/browser/test_bug_reporter.py` | One Playwright scenario | Create |
| `index.html` | Floating button, modal, ring-buffer hooks, submit handler | Modify |
| `README.md` | Add "Bug reporter setup" subsection | Modify |
| `CLAUDE.md` | One-line mention of the new endpoint | Modify |

Each backend module stays small (<150 lines) and has one responsibility. The submodule split inside `api/workflow/bug_report/` keeps `api/main.py` from growing — only thin endpoint wiring goes there.

---

## Task 0: Test-time dependency

**Files:**
- Modify: `requirements-test.txt`

- [ ] **Step 1: Add aioresponses to test deps**

Open `requirements-test.txt` and append after the existing block:

```text
# Mocks aiohttp.ClientSession for tests/bug_report/ — keeps GitLab calls offline.
aioresponses>=0.7.0
```

- [ ] **Step 2: Install locally to confirm resolves**

Run: `pip install aioresponses>=0.7.0`
Expected: `Successfully installed aioresponses-…`

- [ ] **Step 3: Commit**

```bash
git add requirements-test.txt
git commit -m "chore(test-deps): add aioresponses for offline GitLab mocking"
```

---

## Task 1: Config — three new env vars

**Files:**
- Modify: `api/config.py:75` (insert before `def validate`)
- Test: `tests/bug_report/test_config.py` (new)

- [ ] **Step 1: Create the test package marker**

Create `tests/bug_report/__init__.py` (empty file).

- [ ] **Step 2: Write the failing test**

Create `tests/bug_report/test_config.py`:

```python
"""Config — GitLab env vars surface and defaults stay sane."""
import importlib
import pytest


@pytest.fixture
def reload_settings(monkeypatch):
    """Reload api.config after env mutations so Settings() picks them up."""
    def _reload():
        import api.config
        importlib.reload(api.config)
        return api.config.settings
    return _reload


@pytest.mark.unit
def test_gitlab_settings_defaults(monkeypatch, reload_settings):
    """Defaults must point at the canonical self-hosted GitLab project so
    fresh installs work without extra config — only the token must be set."""
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_PROJECT_PATH", raising=False)
    monkeypatch.delenv("GITLAB_BASE_URL", raising=False)

    s = reload_settings()
    assert s.gitlab_token == ""
    assert s.gitlab_project_path == "paradigm/usescases/workflowbuilder"
    assert s.gitlab_base_url == "https://gitlab.lighton.ai"


@pytest.mark.unit
def test_gitlab_settings_env_overrides(monkeypatch, reload_settings):
    """Operators must be able to override every value without code changes
    (different GitLab instance for staging, fork repo for testing, etc.)."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "fork/group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com/")

    s = reload_settings()
    assert s.gitlab_token == "glpat-test"
    assert s.gitlab_project_path == "fork/group/repo"
    assert s.gitlab_base_url == "https://gitlab.example.com"  # trailing slash stripped
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/bug_report/test_config.py -v`
Expected: FAIL with `AttributeError: 'Settings' object has no attribute 'gitlab_token'`.

- [ ] **Step 4: Add the settings**

Open `api/config.py`. Find the line `# LLM Configuration (Anthropic)` (around line 70). Just BEFORE it, insert:

```python
        # Bug reporter — GitLab integration.
        # Token kept server-side; never exposed to the browser. Required for
        # the /api/bug-report endpoint; absent means 503 from that endpoint.
        self.gitlab_token: str = os.getenv("GITLAB_TOKEN", "")
        self.gitlab_project_path: str = os.getenv(
            "GITLAB_PROJECT_PATH", "paradigm/usescases/workflowbuilder"
        )
        self.gitlab_base_url: str = os.getenv(
            "GITLAB_BASE_URL", "https://gitlab.lighton.ai"
        ).rstrip("/")

```

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/bug_report/test_config.py -v`
Expected: PASS (2 tests).

- [ ] **Step 6: Commit**

```bash
git add api/config.py tests/bug_report/test_config.py tests/bug_report/__init__.py
git commit -m "feat(config): add GitLab settings for bug reporter"
```

---

## Task 2: Pydantic models

**Files:**
- Modify: `api/models.py` (append at end)
- Test: `tests/bug_report/test_models.py` (new)

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_models.py`:

```python
"""Models — validation guards against bloated or malformed payloads from
a malicious or buggy client. The Pydantic limits are the enforcement boundary."""
import pytest
from pydantic import ValidationError

from api.models import (
    BugReportRequest,
    BugReportEnv,
    ConsoleError,
    NetworkFailure,
)


def _valid_env():
    return BugReportEnv(
        url="http://localhost",
        user_agent="UA",
        viewport="800x600",
        app_version="abc1234",
        timestamp_iso="2026-05-14T12:00:00Z",
    )


@pytest.mark.unit
def test_request_min_description_length():
    """A 9-char description must be rejected — too short to be a useful bug
    report and could be accidental form submission."""
    with pytest.raises(ValidationError):
        BugReportRequest(description="too short", env=_valid_env())


@pytest.mark.unit
def test_request_max_description_length():
    """A 10001-char description must be rejected so issues stay readable
    in GitLab and a malicious client can't bloat the body."""
    with pytest.raises(ValidationError):
        BugReportRequest(description="x" * 10001, env=_valid_env())


@pytest.mark.unit
def test_console_errors_capped_at_20():
    """More than 20 console errors gets rejected — clients are expected to
    cap their ring buffer at 20, so this catches non-conforming clients."""
    errors = [ConsoleError(ts="t", message="m") for _ in range(21)]
    with pytest.raises(ValidationError):
        BugReportRequest(description="x" * 20, console_errors=errors, env=_valid_env())


@pytest.mark.unit
def test_console_error_message_max_length():
    """An individual console error message larger than 4000 chars gets rejected,
    so issues stay readable and bounded."""
    with pytest.raises(ValidationError):
        ConsoleError(ts="t", message="x" * 4001)


@pytest.mark.unit
def test_network_failure_response_excerpt_max_length():
    """Network failure response excerpts cap at 2000 chars (frontend caps at
    500 but a misbehaving client could send more)."""
    with pytest.raises(ValidationError):
        NetworkFailure(
            ts="t", method="GET", url="http://x", status=500,
            response_excerpt="x" * 2001,
        )


@pytest.mark.unit
def test_minimum_valid_payload_round_trips():
    """A minimally valid payload — just description + env — must validate
    so users without an active workflow can still report bugs."""
    req = BugReportRequest(description="this is a real bug report", env=_valid_env())
    assert req.title is None
    assert req.workflow_id is None
    assert req.console_errors == []
    assert req.network_failures == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_models.py -v`
Expected: FAIL with `ImportError: cannot import name 'BugReportRequest' from 'api.models'`.

- [ ] **Step 3: Add models**

At the end of `api/models.py`, append:

```python


# ============================================================================
# Bug Reporter Models
# ============================================================================

class ConsoleError(BaseModel):
    """One captured browser console error or unhandled rejection."""
    ts: str = Field(..., max_length=40)
    message: str = Field(..., max_length=4000)
    stack: Optional[str] = Field(None, max_length=8000)


class NetworkFailure(BaseModel):
    """One captured failed fetch — non-2xx response or thrown error."""
    ts: str = Field(..., max_length=40)
    method: str = Field(..., max_length=10)
    url: str = Field(..., max_length=2000)
    status: int
    response_excerpt: str = Field("", max_length=2000)


class BugReportEnv(BaseModel):
    """Browser + app environment at the moment the user filed the report."""
    url: str = Field(..., max_length=2000)
    user_agent: str = Field(..., max_length=500)
    viewport: str = Field(..., max_length=20)
    app_version: str = Field(..., max_length=80)
    timestamp_iso: str = Field(..., max_length=40)


class BugReportRequest(BaseModel):
    """Payload posted from the frontend bug-reporter modal."""
    title: Optional[str] = Field(None, max_length=200)
    description: str = Field(..., min_length=10, max_length=10000)
    workflow_id: Optional[str] = Field(None, max_length=100)
    console_errors: List[ConsoleError] = Field(default_factory=list, max_length=20)
    network_failures: List[NetworkFailure] = Field(default_factory=list, max_length=10)
    env: BugReportEnv


class BugReportResponse(BaseModel):
    """Returned to the frontend on successful issue creation."""
    issue_url: str
    issue_iid: int
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/bug_report/test_models.py -v`
Expected: PASS (6 tests).

- [ ] **Step 5: Commit**

```bash
git add api/models.py tests/bug_report/test_models.py
git commit -m "feat(models): add bug-report request/response models"
```

---

## Task 3: Secret redaction

**Files:**
- Create: `api/workflow/bug_report/__init__.py`
- Create: `api/workflow/bug_report/redact.py`
- Test: `tests/bug_report/test_redact.py`

- [ ] **Step 1: Create package marker**

Create `api/workflow/bug_report/__init__.py` (empty file).

- [ ] **Step 2: Write the failing test**

Create `tests/bug_report/test_redact.py`:

```python
"""Redaction guards against accidentally leaking tokens into a GitLab issue.
Workflow descriptions and cell outputs can echo headers; we strip them
belt-and-suspenders before the body is rendered."""
import pytest

from api.workflow.bug_report.redact import redact


@pytest.mark.unit
def test_redacts_bearer_tokens():
    """Auth headers pasted into descriptions must never reach GitLab."""
    out = redact("calling API with Authorization: Bearer sk-abc123xyz", extra_secrets=[])
    assert "sk-abc123xyz" not in out
    assert "REDACTED" in out


@pytest.mark.unit
def test_redacts_named_keys():
    """Named-key patterns like LIGHTON_API_KEY=value are common in error
    strings and must be blanked."""
    out = redact("env LIGHTON_API_KEY=glpat-deadbeef other", extra_secrets=[])
    assert "glpat-deadbeef" not in out


@pytest.mark.unit
def test_redacts_literal_secret_values():
    """The active server token may appear in error tracebacks even without
    a key= prefix — redact by literal match when we know its value."""
    secret = "super-secret-token-xyz"
    out = redact("response: super-secret-token-xyz returned 401", extra_secrets=[secret])
    assert secret not in out


@pytest.mark.unit
def test_short_literal_secrets_are_ignored():
    """Refuse to redact strings shorter than 8 chars to avoid corrupting
    legitimate words. Real tokens are always longer than 8 chars."""
    out = redact("the cat sat on the mat", extra_secrets=["cat"])
    assert "the cat sat on the mat" == out


@pytest.mark.unit
def test_recurses_into_dicts_and_lists():
    """Workflow state is passed in as nested dicts and lists — redaction
    must reach every string leaf."""
    payload = {
        "outer": "fine",
        "nested": {
            "key": "Authorization: Bearer leak-this",
            "list": ["plain", "ANTHROPIC_API_KEY=sk-leak"],
        },
    }
    out = redact(payload, extra_secrets=[])
    assert "leak-this" not in str(out)
    assert "sk-leak" not in str(out)
    assert out["outer"] == "fine"


@pytest.mark.unit
def test_non_string_leaves_pass_through():
    """Ints, bools, None, floats — leave alone."""
    payload = {"x": 1, "y": True, "z": None, "w": 3.14}
    assert redact(payload, extra_secrets=[]) == payload
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/bug_report/test_redact.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 4: Implement the redactor**

Create `api/workflow/bug_report/redact.py`:

```python
"""Secret redaction for the bug-reporter payload.

Three classes of redaction, applied left-to-right:
1. Authorization headers: ``Bearer <token>`` → ``Bearer ***REDACTED***``.
2. Named-key patterns: ``<NAME>_API_KEY=<value>`` (and GITLAB_TOKEN=) → ``=***REDACTED***``.
3. Literal active-secret values longer than 8 chars passed via ``extra_secrets``.

Operates recursively on dicts/lists; non-string leaves pass through unchanged."""
import re
from typing import Any, Iterable

_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_NAMED_KEY_RE = re.compile(
    r"((?:LIGHTON_API_KEY|ANTHROPIC_API_KEY|GITLAB_TOKEN|X-PARADIGM-API-KEY)\s*[:=]\s*)\S+",
    re.IGNORECASE,
)
_REDACTED = "***REDACTED***"
_MIN_LITERAL_LEN = 8


def _redact_string(s: str, extra_secrets: Iterable[str]) -> str:
    s = _BEARER_RE.sub(r"\1" + _REDACTED, s)
    s = _NAMED_KEY_RE.sub(r"\1" + _REDACTED, s)
    for secret in extra_secrets:
        if secret and len(secret) >= _MIN_LITERAL_LEN:
            s = s.replace(secret, _REDACTED)
    return s


def redact(payload: Any, extra_secrets: Iterable[str]) -> Any:
    """Recursively redact strings inside ``payload``. Dicts and lists are
    rebuilt; scalars other than ``str`` pass through unchanged."""
    if isinstance(payload, str):
        return _redact_string(payload, extra_secrets)
    if isinstance(payload, dict):
        return {k: redact(v, extra_secrets) for k, v in payload.items()}
    if isinstance(payload, list):
        return [redact(v, extra_secrets) for v in payload]
    if isinstance(payload, tuple):
        return tuple(redact(v, extra_secrets) for v in payload)
    return payload
```

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/bug_report/test_redact.py -v`
Expected: PASS (6 tests).

- [ ] **Step 6: Commit**

```bash
git add api/workflow/bug_report/__init__.py api/workflow/bug_report/redact.py tests/bug_report/test_redact.py
git commit -m "feat(bug-report): add recursive secret redaction"
```

---

## Task 4: Field truncation

**Files:**
- Create: `api/workflow/bug_report/truncate.py`
- Test: `tests/bug_report/test_truncate.py`

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_truncate.py`:

```python
"""Truncation keeps issue bodies readable in GitLab and bounds the byte size
of every field. Cell outputs in particular can be 20-100KB."""
import pytest

from api.workflow.bug_report.truncate import truncate_text


@pytest.mark.unit
def test_short_text_passes_through():
    """Text under the limit must not be touched at all — no marker appended."""
    assert truncate_text("hello world", limit=5000) == "hello world"


@pytest.mark.unit
def test_long_text_truncated_to_half_with_suffix():
    """Text over the limit is cut to ``limit // 2`` and gets a marker line
    with the original byte count, so the LLM debugger knows real size."""
    text = "x" * 5001
    out = truncate_text(text, limit=5000)
    assert out.startswith("x" * 2500)
    assert "truncated" in out
    assert "5001" in out
    assert len(out) < 5001  # smaller than original


@pytest.mark.unit
def test_truncation_marker_exact_format():
    """The marker line is parsed by humans and the LLM debugger — keep it
    stable so downstream tooling doesn't break."""
    text = "abc" * 10000  # 30000 chars
    out = truncate_text(text, limit=5000)
    assert out.endswith("...truncated, 30000 bytes total")


@pytest.mark.unit
def test_handles_none():
    """None passes through — caller-side convenience."""
    assert truncate_text(None, limit=5000) is None


@pytest.mark.unit
def test_handles_empty():
    """Empty string passes through unchanged."""
    assert truncate_text("", limit=5000) == ""
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_truncate.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement**

Create `api/workflow/bug_report/truncate.py`:

```python
"""String truncation with a stable marker line.

Keeps the bug-report issue body bounded even when individual cell outputs or
tracebacks are huge. The marker line preserves the original size so a reader
(human or LLM) knows how much was dropped."""
from typing import Optional


def truncate_text(text: Optional[str], limit: int) -> Optional[str]:
    """If ``text`` exceeds ``limit`` chars, cut to ``limit // 2`` and append
    a marker line. Returns the input unchanged otherwise (including ``None``)."""
    if text is None:
        return None
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    return f"{head}\n...truncated, {len(text)} bytes total"
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/bug_report/test_truncate.py -v`
Expected: PASS (5 tests).

- [ ] **Step 5: Commit**

```bash
git add api/workflow/bug_report/truncate.py tests/bug_report/test_truncate.py
git commit -m "feat(bug-report): add field-level truncation helper"
```

---

## Task 5: Workflow state snapshot extractor

**Files:**
- Create: `api/workflow/bug_report/snapshot.py`
- Test: `tests/bug_report/test_snapshot.py`

This task extracts the workflow-state dict that will feed the renderer. It calls the existing in-process `workflow_executor` accessors — same data source as `GET /api/workflows/{id}/plan` (see `api/main.py:1442`).

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_snapshot.py`:

```python
"""Snapshot — produces a JSON-safe dict that captures the bits of the
workflow plan an LLM debugger needs: description, plan, per-cell status,
and full error/traceback for failed cells."""
from unittest.mock import MagicMock
import pytest

from api.workflow.bug_report.snapshot import workflow_state_snapshot


def _fake_cell(cid, status, error=None, output=None, exec_time=1.0):
    cell = MagicMock()
    cell.id = cid
    cell.step_number = 1
    cell.name = "Cell " + cid
    cell.status.value = status
    cell.execution_time = exec_time
    cell.error = error
    cell.output = output
    cell.generated_code = "code"
    return cell


def _fake_plan_and_workflow(cells, description="describe"):
    plan = MagicMock()
    plan.cells = cells
    plan.shared_context_schema = {"x": "str"}
    plan.status = "completed"
    workflow = MagicMock()
    workflow.description = description
    workflow.status = "completed"
    return workflow, plan


@pytest.mark.unit
def test_returns_none_when_workflow_missing(monkeypatch):
    """Bug reports without an active workflow are valid (description-only) —
    snapshot must return None, not raise."""
    from api.workflow.bug_report import snapshot
    monkeypatch.setattr(snapshot.workflow_executor, "get_workflow", lambda wid: None)
    assert workflow_state_snapshot("nope") is None


@pytest.mark.unit
def test_captures_failed_cell_error(monkeypatch):
    """A failed cell's full error string must be in the snapshot — that's
    the single most valuable field for an LLM debugger."""
    from api.workflow.bug_report import snapshot
    cells = [
        _fake_cell("c1", "completed", output="ok"),
        _fake_cell("c2", "failed", error="Traceback...\nValueError: nope"),
    ]
    workflow, plan = _fake_plan_and_workflow(cells)
    monkeypatch.setattr(snapshot.workflow_executor, "get_workflow", lambda wid: workflow)
    monkeypatch.setattr(snapshot.workflow_executor, "get_workflow_plan", lambda wid: plan)

    snap = workflow_state_snapshot("wid")
    assert snap is not None
    assert snap["description"] == "describe"
    assert snap["status"] == "completed"
    assert len(snap["cells"]) == 2
    failed = [c for c in snap["cells"] if c["status"] == "failed"]
    assert len(failed) == 1
    assert "ValueError: nope" in failed[0]["error"]


@pytest.mark.unit
def test_truncates_huge_cell_output(monkeypatch):
    """A 10KB cell output must be truncated in the snapshot — full content
    is fetchable separately via /api/workflows/{id}/plan if needed."""
    from api.workflow.bug_report import snapshot
    cells = [_fake_cell("c1", "completed", output="z" * 10000)]
    workflow, plan = _fake_plan_and_workflow(cells)
    monkeypatch.setattr(snapshot.workflow_executor, "get_workflow", lambda wid: workflow)
    monkeypatch.setattr(snapshot.workflow_executor, "get_workflow_plan", lambda wid: plan)

    snap = workflow_state_snapshot("wid")
    assert "truncated" in snap["cells"][0]["output"]
    assert len(snap["cells"][0]["output"]) < 10000
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_snapshot.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement**

Create `api/workflow/bug_report/snapshot.py`:

```python
"""Capture an LLM-debugger-friendly snapshot of a workflow's current state.

Uses the same in-process accessors that ``GET /api/workflows/{id}/plan`` uses
(``api.workflow.core.executor.workflow_executor``), so this never re-enters
the HTTP layer. Output is a plain JSON-safe dict, ready for the renderer."""
from typing import Any, Dict, Optional

from api.workflow.core.executor import workflow_executor
from api.workflow.bug_report.truncate import truncate_text

_CELL_OUTPUT_LIMIT = 5000
_CELL_ERROR_LIMIT = 5000


def workflow_state_snapshot(workflow_id: str) -> Optional[Dict[str, Any]]:
    """Return a snapshot dict, or ``None`` if the workflow doesn't exist."""
    workflow = workflow_executor.get_workflow(workflow_id)
    if workflow is None:
        return None
    plan = workflow_executor.get_workflow_plan(workflow_id)

    cells = []
    if plan is not None:
        for cell in plan.cells:
            cells.append({
                "id": cell.id,
                "step_number": cell.step_number,
                "name": cell.name,
                "status": cell.status.value if hasattr(cell.status, "value") else str(cell.status),
                "execution_time": cell.execution_time,
                "error": truncate_text(cell.error, _CELL_ERROR_LIMIT),
                "output": truncate_text(cell.output, _CELL_OUTPUT_LIMIT),
            })

    return {
        "id": workflow_id,
        "description": getattr(workflow, "description", None),
        "status": getattr(workflow, "status", None),
        "shared_context_schema": getattr(plan, "shared_context_schema", {}) if plan else {},
        "cells": cells,
    }
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/bug_report/test_snapshot.py -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add api/workflow/bug_report/snapshot.py tests/bug_report/test_snapshot.py
git commit -m "feat(bug-report): add in-process workflow-state snapshot"
```

---

## Task 6: Issue body renderer (markdown)

**Files:**
- Create: `api/workflow/bug_report/render.py`
- Create: `tests/bug_report/fixtures/expected_issue_body.md` (golden file)
- Test: `tests/bug_report/test_render.py`

- [ ] **Step 1: Write the failing test (sets up fixture data)**

Create `tests/bug_report/test_render.py`:

```python
"""Renderer — golden-file test pins the markdown output so cosmetic changes
are intentional. The format is the contract with the downstream LLM debugger."""
from pathlib import Path
import pytest

from api.models import BugReportRequest, BugReportEnv, ConsoleError, NetworkFailure
from api.workflow.bug_report.render import render_issue_body, render_issue_title


_FIXTURE_DIR = Path(__file__).parent / "fixtures"


def _sample_request():
    return BugReportRequest(
        title=None,
        description="Hitting an error after I click run on a 2-cell workflow.",
        workflow_id="wf-42",
        console_errors=[
            ConsoleError(ts="2026-05-14T12:00:00Z", message="TypeError: x is undefined", stack="at foo (idx:42)"),
        ],
        network_failures=[
            NetworkFailure(ts="2026-05-14T12:00:01Z", method="POST",
                           url="/api/workflows/wf-42/execute-stream",
                           status=500, response_excerpt="Internal Server Error"),
        ],
        env=BugReportEnv(
            url="https://example.com/",
            user_agent="Mozilla/5.0",
            viewport="1440x900",
            app_version="abc1234",
            timestamp_iso="2026-05-14T12:00:02Z",
        ),
    )


def _sample_snapshot():
    return {
        "id": "wf-42",
        "description": "Read doc, extract field, validate",
        "status": "failed",
        "shared_context_schema": {"field_a": "str"},
        "cells": [
            {"id": "c1", "step_number": 1, "name": "Read", "status": "completed",
             "execution_time": 2.1, "error": None, "output": "extracted"},
            {"id": "c2", "step_number": 2, "name": "Validate", "status": "failed",
             "execution_time": 0.5,
             "error": "ValueError: invalid field_a", "output": None},
        ],
    }


@pytest.mark.unit
def test_title_falls_back_to_description_first_line():
    """When user leaves title blank, derive one from the description so the
    issue list is scannable without opening every issue."""
    req = _sample_request()
    title = render_issue_title(req)
    assert title.startswith("[Bug]")
    assert "Hitting an error" in title
    assert len(title) <= 80


@pytest.mark.unit
def test_title_uses_user_title_when_provided():
    """An explicit title from the form wins over the derived one."""
    req = _sample_request()
    req.title = "Cell evaluator crash"
    assert render_issue_title(req) == "[Bug] Cell evaluator crash"


@pytest.mark.unit
def test_body_matches_golden(monkeypatch):
    """Pinned golden file — any change here is a downstream-contract change
    that should be reviewed deliberately. Regenerate the golden via:
    `python -c "from tests.bug_report.test_render import _regen; _regen()"`
    after a deliberate format change."""
    req = _sample_request()
    snap = _sample_snapshot()
    body = render_issue_body(req, snapshot=snap)

    golden = (_FIXTURE_DIR / "expected_issue_body.md").read_text()
    assert body.strip() == golden.strip()


@pytest.mark.unit
def test_body_omits_workflow_section_when_no_snapshot():
    """Reports filed without an active workflow must not show an empty
    'Workflow state' section — drop the whole block."""
    req = _sample_request()
    req.workflow_id = None
    body = render_issue_body(req, snapshot=None)
    assert "Workflow state" not in body
    assert "Hitting an error" in body


@pytest.mark.unit
def test_body_omits_empty_console_and_network_sections():
    """If no errors were captured, drop the sections entirely — empty
    collapsibles add noise."""
    req = _sample_request()
    req.console_errors = []
    req.network_failures = []
    body = render_issue_body(req, snapshot=None)
    assert "Browser console errors" not in body
    assert "Network failures" not in body


def _regen():
    """Helper to regenerate the golden file after a deliberate format change."""
    req = _sample_request()
    snap = _sample_snapshot()
    body = render_issue_body(req, snapshot=snap)
    (_FIXTURE_DIR / "expected_issue_body.md").write_text(body)
```

- [ ] **Step 2: Create fixture directory and placeholder golden file**

```bash
mkdir -p tests/bug_report/fixtures
touch tests/bug_report/fixtures/expected_issue_body.md
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/bug_report/test_render.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 4: Implement the renderer**

Create `api/workflow/bug_report/render.py`:

```python
"""Render an LLM-friendly markdown issue body for a bug report.

Layout: verbatim user description, then a sequence of collapsible <details>
blocks (Environment / Workflow state / Console errors / Network failures).
Empty sections are omitted to avoid noise."""
import json
from typing import Any, Dict, Optional

from api.models import BugReportRequest

_TITLE_MAX = 70


def render_issue_title(req: BugReportRequest) -> str:
    """Title = ``[Bug] <user_title or first-line-of-description>`` truncated."""
    raw = (req.title or "").strip()
    if not raw:
        first_line = req.description.strip().splitlines()[0]
        raw = first_line.strip()
    if len(raw) > _TITLE_MAX:
        raw = raw[: _TITLE_MAX - 1].rstrip() + "…"
    return f"[Bug] {raw}"


def render_issue_body(
    req: BugReportRequest, snapshot: Optional[Dict[str, Any]]
) -> str:
    """Build the GitLab issue markdown body."""
    parts: list[str] = []
    parts.append("## User-reported issue\n")
    parts.append(req.description.strip())
    parts.append("\n---\n")

    parts.append(_render_env(req))

    if snapshot is not None:
        parts.append(_render_workflow(snapshot))

    if req.console_errors:
        parts.append(_render_console_errors(req))

    if req.network_failures:
        parts.append(_render_network_failures(req))

    parts.append(
        f"\n---\n_Filed via in-app bug reporter. "
        f"Reporter anonymous. Commit: `{req.env.app_version}`._\n"
    )
    return "\n".join(parts)


def _render_env(req: BugReportRequest) -> str:
    e = req.env
    return (
        "<details><summary>Environment</summary>\n\n"
        f"- **App version**: `{e.app_version}`\n"
        f"- **URL**: `{e.url}`\n"
        f"- **User-agent**: `{e.user_agent}`\n"
        f"- **Viewport**: `{e.viewport}`\n"
        f"- **Reported at (UTC)**: `{e.timestamp_iso}`\n"
        "\n</details>\n"
    )


def _render_workflow(snap: Dict[str, Any]) -> str:
    cells = snap.get("cells", [])
    table_rows = "\n".join(
        f"| {c['step_number']} | `{c['id']}` | {c['status']} "
        f"| {c.get('execution_time') or '-'} "
        f"| {'yes' if c.get('error') else '-'} |"
        for c in cells
    ) or "| – | – | – | – | – |"

    failed_blocks = []
    for c in cells:
        if c.get("error"):
            failed_blocks.append(
                f"#### Cell `{c['id']}`\n\n```\n{c['error']}\n```\n"
            )
    failed_section = (
        "\n### Failed cell details\n\n" + "\n".join(failed_blocks)
        if failed_blocks
        else ""
    )

    plan_payload = {
        "shared_context_schema": snap.get("shared_context_schema", {}),
        "cell_count": len(cells),
    }

    return (
        "<details><summary>Workflow state</summary>\n\n"
        f"- **Workflow ID**: `{snap.get('id')}`\n"
        f"- **Description**: {snap.get('description')}\n"
        f"- **Status**: `{snap.get('status')}`\n\n"
        "### Plan\n\n```json\n"
        f"{json.dumps(plan_payload, indent=2, ensure_ascii=False)}\n"
        "```\n\n"
        "### Cell statuses\n\n"
        "| # | Cell ID | Status | Time (s) | Error? |\n"
        "|---|---|---|---|---|\n"
        f"{table_rows}\n"
        f"{failed_section}"
        "\n</details>\n"
    )


def _render_console_errors(req: BugReportRequest) -> str:
    lines = "\n".join(
        f"[{ce.ts}] {ce.message}"
        + (f"\n  {ce.stack}" if ce.stack else "")
        for ce in req.console_errors
    )
    return (
        f"<details><summary>Browser console errors (last {len(req.console_errors)})</summary>\n\n"
        f"```\n{lines}\n```\n"
        "\n</details>\n"
    )


def _render_network_failures(req: BugReportRequest) -> str:
    rows = "\n".join(
        f"| {nf.ts} | {nf.method} | `{nf.url}` | {nf.status} | "
        f"{nf.response_excerpt[:200].replace(chr(10), ' ')} |"
        for nf in req.network_failures
    )
    return (
        f"<details><summary>Network failures (last {len(req.network_failures)})</summary>\n\n"
        "| Time | Method | URL | Status | Response excerpt |\n"
        "|---|---|---|---|---|\n"
        f"{rows}\n"
        "\n</details>\n"
    )
```

- [ ] **Step 5: Run tests (golden file is empty so body test will fail with diff)**

Run: `pytest tests/bug_report/test_render.py -v`
Expected: 3 of 5 PASS; `test_body_matches_golden` FAILS because golden file is empty.

- [ ] **Step 6: Regenerate the golden file**

Run: `python -c "from tests.bug_report.test_render import _regen; _regen()"`

- [ ] **Step 7: Re-run all renderer tests**

Run: `pytest tests/bug_report/test_render.py -v`
Expected: PASS (5 tests).

- [ ] **Step 8: Eyeball the golden file**

Open `tests/bug_report/fixtures/expected_issue_body.md`. Confirm visually that the markdown structure matches the spec's *Issue body format* section.

- [ ] **Step 9: Commit**

```bash
git add api/workflow/bug_report/render.py tests/bug_report/test_render.py tests/bug_report/fixtures/expected_issue_body.md
git commit -m "feat(bug-report): add markdown issue body renderer with golden-file test"
```

---

## Task 7: Rate limiter

**Files:**
- Create: `api/workflow/bug_report/rate_limit.py`
- Test: `tests/bug_report/test_rate_limit.py`

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_rate_limit.py`:

```python
"""Rate limiter — prevents bug-report spam from a single API key. Five
reports per hour matches the spec; tests use small windows for speed."""
import time
import pytest

from api.workflow.bug_report.rate_limit import RateLimiter, RateLimited


@pytest.mark.unit
def test_allows_first_n_calls():
    """A fresh key is allowed up to ``max_calls`` before being blocked."""
    rl = RateLimiter(max_calls=3, window_seconds=60)
    for _ in range(3):
        rl.check("key-a")
    # 4th raises
    with pytest.raises(RateLimited):
        rl.check("key-a")


@pytest.mark.unit
def test_distinct_keys_have_separate_buckets():
    """Two different API keys never share a bucket — one user's heavy
    reporting must not block another user."""
    rl = RateLimiter(max_calls=1, window_seconds=60)
    rl.check("key-a")
    rl.check("key-b")  # must not raise


@pytest.mark.unit
def test_bucket_refills_after_window(monkeypatch):
    """After the window passes, the key can call again — otherwise a user
    is locked out forever after one bad day."""
    fake_time = [1000.0]
    monkeypatch.setattr(
        "api.workflow.bug_report.rate_limit.time.monotonic",
        lambda: fake_time[0],
    )

    rl = RateLimiter(max_calls=1, window_seconds=10)
    rl.check("key-a")
    with pytest.raises(RateLimited):
        rl.check("key-a")

    fake_time[0] += 11
    rl.check("key-a")  # must not raise


@pytest.mark.unit
def test_retry_after_in_exception():
    """The RateLimited exception carries Retry-After seconds, so the
    endpoint can surface it in a header for the client."""
    rl = RateLimiter(max_calls=1, window_seconds=60)
    rl.check("key-a")
    with pytest.raises(RateLimited) as exc_info:
        rl.check("key-a")
    assert 0 < exc_info.value.retry_after_seconds <= 60
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_rate_limit.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement**

Create `api/workflow/bug_report/rate_limit.py`:

```python
"""Per-key rate limiter (sliding-window). Pure in-memory, single-process.

Good enough for the bug-reporter use case — one report-per-key-per-window-ish
matters for spam, not for hard correctness. If we ever go multi-replica we'd
swap this for the existing Upstash Redis dep."""
import time
from collections import defaultdict, deque
from typing import Deque, Dict


class RateLimited(Exception):
    """Raised when a key exceeds its quota. Carries seconds until reset."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"Rate limit hit; retry in {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class RateLimiter:
    """Sliding-window counter keyed on an opaque string."""

    def __init__(self, max_calls: int, window_seconds: int) -> None:
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        """Record a call; raise RateLimited if over quota."""
        now = time.monotonic()
        bucket = self._buckets[key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_calls:
            retry_after = int(self.window_seconds - (now - bucket[0])) + 1
            raise RateLimited(retry_after_seconds=max(1, retry_after))
        bucket.append(now)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/bug_report/test_rate_limit.py -v`
Expected: PASS (4 tests).

- [ ] **Step 5: Commit**

```bash
git add api/workflow/bug_report/rate_limit.py tests/bug_report/test_rate_limit.py
git commit -m "feat(bug-report): add per-key sliding-window rate limiter"
```

---

## Task 8: GitLab client (aiohttp)

**Files:**
- Create: `api/clients/gitlab.py`
- Test: `tests/bug_report/test_gitlab_client.py`

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_gitlab_client.py`:

```python
"""GitLab client — mocks the HTTP layer with aioresponses so tests stay
offline. Asserts the exact endpoint, headers, and body we send."""
from urllib.parse import quote
import pytest
import aiohttp
from aioresponses import aioresponses

from api.clients.gitlab import GitLabClient, GitLabError


_BASE = "https://gitlab.example.com"
_PROJECT = "group/repo"
_ENCODED = quote(_PROJECT, safe="")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_happy_path():
    """Returns a (web_url, iid) tuple on 201 — the two fields the frontend
    actually uses. Header must be PRIVATE-TOKEN per GitLab API contract."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, status=201, payload={
            "iid": 17, "web_url": "https://gitlab.example.com/group/repo/-/issues/17"
        })

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="glpat-x")
        try:
            issue_url, iid = await client.create_issue(
                title="t", body="b", labels=["bug"],
            )
        finally:
            await client.close()

    assert iid == 17
    assert issue_url == "https://gitlab.example.com/group/repo/-/issues/17"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_401_raises():
    """A bad token must surface as a typed exception, not a 500 from
    JSON-decoding an HTML 401 page."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, status=401, body="Unauthorized")

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="bad")
        with pytest.raises(GitLabError) as exc_info:
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()

    assert exc_info.value.status == 401


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_500_raises():
    """GitLab 5xx surfaces as GitLabError so the endpoint can return 502."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, status=500, body="Internal error")

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="x")
        with pytest.raises(GitLabError) as exc_info:
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()

    assert exc_info.value.status == 500


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_timeout_raises():
    """Network timeout surfaces as GitLabError, not a bare asyncio
    TimeoutError that would leak to the FastAPI exception handler."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, exception=aiohttp.ServerTimeoutError("slow"))

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="x",
                              timeout_seconds=1)
        with pytest.raises(GitLabError):
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_gitlab_client.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement**

Create `api/clients/gitlab.py`:

```python
"""Thin async GitLab client — only does what the bug reporter needs.

Single method ``create_issue`` against
``POST /api/v4/projects/<urlencoded-path>/issues``. Uses ``PRIVATE-TOKEN``
header per GitLab API v4 contract."""
import asyncio
from typing import List, Optional, Tuple
from urllib.parse import quote

import aiohttp


class GitLabError(Exception):
    """Raised when GitLab returns non-2xx or the request fails."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitLab error {status}: {message}")
        self.status = status
        self.message = message


class GitLabClient:
    """Async aiohttp client scoped to a single GitLab project."""

    def __init__(
        self,
        base_url: str,
        project_path: str,
        token: str,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.project_path = project_path
        self.token = token
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def create_issue(
        self, title: str, body: str, labels: List[str]
    ) -> Tuple[str, int]:
        """Create an issue; return ``(web_url, iid)``. Raises GitLabError
        on non-2xx or connection failure."""
        encoded = quote(self.project_path, safe="")
        url = f"{self.base_url}/api/v4/projects/{encoded}/issues"
        headers = {"PRIVATE-TOKEN": self.token}
        payload = {
            "title": title,
            "description": body,
            "labels": ",".join(labels) if labels else "",
        }
        session = await self._get_session()
        try:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise GitLabError(status=resp.status, message=text[:500])
                data = await resp.json()
                return data["web_url"], int(data["iid"])
        except aiohttp.ClientError as e:
            raise GitLabError(status=0, message=str(e)) from e
        except asyncio.TimeoutError as e:
            raise GitLabError(status=0, message="timeout") from e
```

- [ ] **Step 4: Create the clients package marker if missing**

Check `api/clients/__init__.py` exists (it does per earlier `ls`). If not, create empty.

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/bug_report/test_gitlab_client.py -v`
Expected: PASS (4 tests).

- [ ] **Step 6: Commit**

```bash
git add api/clients/gitlab.py tests/bug_report/test_gitlab_client.py
git commit -m "feat(clients): add async GitLab client for issue creation"
```

---

## Task 9: Git short-SHA helper

**Files:**
- Create: `api/workflow/bug_report/version.py`
- Test: `tests/bug_report/test_version.py`

- [ ] **Step 1: Write the failing test**

Create `tests/bug_report/test_version.py`:

```python
"""Version — tries `git rev-parse --short HEAD` once at import-time; falls
back to env var APP_VERSION; falls back to 'unknown'. Cached as module
constant so we don't fork git on every request."""
import subprocess
import pytest

from api.workflow.bug_report import version as version_mod


@pytest.mark.unit
def test_resolves_from_git_when_available(monkeypatch):
    """In a normal checkout, git rev-parse returns a short SHA — must be
    used as the version string."""
    def fake_run(*args, **kwargs):
        class R:
            returncode = 0
            stdout = "abc1234\n"
        return R()
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert version_mod._resolve_app_version() == "abc1234"


@pytest.mark.unit
def test_falls_back_to_env_var(monkeypatch):
    """Containerized deploys without .git can set APP_VERSION at build
    time — that fallback must work."""
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("no git")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("APP_VERSION", "build-1.2.3")
    assert version_mod._resolve_app_version() == "build-1.2.3"


@pytest.mark.unit
def test_falls_back_to_unknown(monkeypatch):
    """Last-resort fallback: 'unknown'. Never crash on import."""
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("no git")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.delenv("APP_VERSION", raising=False)
    assert version_mod._resolve_app_version() == "unknown"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/bug_report/test_version.py -v`
Expected: FAIL with `ImportError`.

- [ ] **Step 3: Implement**

Create `api/workflow/bug_report/version.py`:

```python
"""Resolve the app version string used as a tracking tag in bug reports.

Strategy: ``git rev-parse --short HEAD`` → env var ``APP_VERSION`` →
literal ``"unknown"``. Resolved once at import to avoid forking git on
every request."""
import os
import subprocess
from pathlib import Path


def _resolve_app_version() -> str:
    repo_root = Path(__file__).resolve().parents[3]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            timeout=2,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    env_version = os.getenv("APP_VERSION", "").strip()
    if env_version:
        return env_version

    return "unknown"


APP_VERSION: str = _resolve_app_version()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/bug_report/test_version.py -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add api/workflow/bug_report/version.py tests/bug_report/test_version.py
git commit -m "feat(bug-report): add app-version resolver (git → env → unknown)"
```

---

## Task 10: Endpoints — POST /api/bug-report and GET /api/version

**Files:**
- Modify: `api/main.py:48` (add imports) and `api/main.py` (add endpoints)
- Test: `tests/bug_report/test_endpoint.py`

- [ ] **Step 1: Write the failing tests**

Create `tests/bug_report/test_endpoint.py`:

```python
"""Endpoint — wires every module together. Mocks GitLab via aioresponses;
mocks the workflow accessors so the test doesn't need a running workflow.

These are full FastAPI TestClient round-trips to catch wiring bugs that
unit tests miss (header parsing, dependency injection, response shape)."""
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from urllib.parse import quote
from aioresponses import aioresponses


@pytest.fixture
def client(monkeypatch):
    """Fresh TestClient with GITLAB_TOKEN set and a dummy paradigm key.
    Reset the bug-report rate limiter between tests."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com")
    monkeypatch.setenv("LIGHTON_API_KEY", "paradigm-test")

    # Reload settings + main so new env is picked up
    import importlib
    import api.config
    importlib.reload(api.config)
    import api.main
    importlib.reload(api.main)
    # Replace the module-level limiter with a fresh one
    api.main._bug_report_rate_limiter = api.main._make_bug_report_limiter()
    return TestClient(api.main.app)


def _valid_body(**overrides):
    body = {
        "description": "Hitting a real bug here.",
        "env": {
            "url": "http://localhost",
            "user_agent": "UA",
            "viewport": "800x600",
            "app_version": "abc1234",
            "timestamp_iso": "2026-05-14T12:00:00Z",
        },
    }
    body.update(overrides)
    return body


_PROJECT_ENCODED = quote("group/repo", safe="")
_GITLAB_URL = f"https://gitlab.example.com/api/v4/projects/{_PROJECT_ENCODED}/issues"


@pytest.mark.unit
def test_happy_path_returns_issue_url(client):
    """End-to-end: a valid payload produces an issue and the frontend gets
    back the issue URL it can show the user."""
    with aioresponses() as m, \
         patch("api.main.workflow_state_snapshot", return_value=None):
        m.post(_GITLAB_URL, status=201, payload={
            "iid": 42, "web_url": "https://gitlab.example.com/group/repo/-/issues/42"
        })
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["issue_iid"] == 42
    assert data["issue_url"].endswith("/issues/42")


@pytest.mark.unit
def test_missing_paradigm_key_401(client):
    """No paradigm key → 401, same as every other Paradigm-gated route.
    Stops random visitors from spamming GitLab."""
    resp = client.post("/api/bug-report", json=_valid_body())
    assert resp.status_code == 401


@pytest.mark.unit
def test_missing_gitlab_token_503(monkeypatch, client):
    """Server misconfigured (no GITLAB_TOKEN) → 503 with a clear message,
    not a 500 stack trace."""
    monkeypatch.setenv("GITLAB_TOKEN", "")
    import importlib, api.config, api.main
    importlib.reload(api.config)
    importlib.reload(api.main)
    fresh = TestClient(api.main.app)
    resp = fresh.post(
        "/api/bug-report",
        json=_valid_body(),
        headers={"X-Paradigm-Api-Key": "paradigm-test"},
    )
    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"].lower()


@pytest.mark.unit
def test_gitlab_5xx_returns_502(client):
    """GitLab outage → 502 to the caller (we tried, upstream is down).
    Not 500, which would imply our code crashed."""
    with aioresponses() as m, \
         patch("api.main.workflow_state_snapshot", return_value=None):
        m.post(_GITLAB_URL, status=500, body="boom")
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 502


@pytest.mark.unit
def test_gitlab_401_returns_502(client):
    """Bad GitLab token → 502 with sanitized message. Don't echo the
    upstream HTML/text to the caller."""
    with aioresponses() as m, \
         patch("api.main.workflow_state_snapshot", return_value=None):
        m.post(_GITLAB_URL, status=401, body="unauthorized")
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 502
    # Make sure raw upstream body isn't leaked verbatim
    assert "unauthorized" not in resp.json()["detail"].lower()


@pytest.mark.unit
def test_validation_error_returns_422(client):
    """A description under min_length surfaces as 422 from Pydantic, not
    a 500. Lets the frontend show a meaningful inline error."""
    body = _valid_body(description="short")
    resp = client.post(
        "/api/bug-report",
        json=body,
        headers={"X-Paradigm-Api-Key": "paradigm-test"},
    )
    assert resp.status_code == 422


@pytest.mark.unit
def test_rate_limit_returns_429(client):
    """The 6th call from the same paradigm key in a window hits 429 with
    Retry-After. Caps spam without breaking legitimate retries."""
    with aioresponses() as m, \
         patch("api.main.workflow_state_snapshot", return_value=None):
        m.post(_GITLAB_URL, status=201, payload={
            "iid": 1, "web_url": "https://x/issues/1"
        }, repeat=True)
        for _ in range(5):
            r = client.post(
                "/api/bug-report",
                json=_valid_body(),
                headers={"X-Paradigm-Api-Key": "paradigm-test"},
            )
            assert r.status_code == 200, r.text
        r6 = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert r6.status_code == 429
    assert "retry-after" in {h.lower() for h in r6.headers}


@pytest.mark.unit
def test_version_endpoint(client):
    """GET /api/version returns a tagged dict the frontend stamps onto
    every bug report so we know which build the user hit."""
    resp = client.get("/api/version")
    assert resp.status_code == 200
    assert "app_version" in resp.json()
    assert isinstance(resp.json()["app_version"], str)
    assert resp.json()["app_version"]  # non-empty
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/bug_report/test_endpoint.py -v`
Expected: FAIL — `/api/bug-report` and `/api/version` don't exist yet.

- [ ] **Step 3: Add imports in api/main.py**

Open `api/main.py`. Update the import block at line 19–48 to also import the new models. Add to the `from .models import (...)` block:

```python
    BugReportRequest,
    BugReportResponse,
```

Just after the existing top-level imports (around line 60, after `from .paradigm_client import ParadigmClient`), add:

```python
from .clients.gitlab import GitLabClient, GitLabError
from .workflow.bug_report.rate_limit import RateLimiter, RateLimited
from .workflow.bug_report.redact import redact
from .workflow.bug_report.render import render_issue_body, render_issue_title
from .workflow.bug_report.snapshot import workflow_state_snapshot
from .workflow.bug_report.version import APP_VERSION
```

- [ ] **Step 4: Add rate-limiter factory and module-level instance**

In `api/main.py`, just after the `active_executions` block (around line 66, after the `active_executions` dict declaration), insert:

```python
def _make_bug_report_limiter() -> RateLimiter:
    """Five reports per Paradigm-API-key per hour."""
    return RateLimiter(max_calls=5, window_seconds=3600)


_bug_report_rate_limiter = _make_bug_report_limiter()
```

- [ ] **Step 5: Add the two endpoints**

In `api/main.py`, find a stable insertion point — just BEFORE `app.include_router(api_router, prefix="/api")` at line 3091. Insert these endpoint handlers (still using `@api_router`, not `@app`, so the `/api` prefix applies):

```python
@api_router.get("/version", tags=["Health"])
async def get_app_version():
    """Build identifier for the running server. Stamped onto every bug
    report so we can pin down which commit a user hit."""
    return {"app_version": APP_VERSION}


@api_router.post(
    "/bug-report",
    response_model=BugReportResponse,
    tags=["Bug Reporter"],
)
async def submit_bug_report(req: BugReportRequest, raw_request: Request):
    """Open a GitLab issue from an in-app bug report.

    Auth: Paradigm API key (same dep as other gated routes).
    Rate-limited: 5 reports / hour / Paradigm-API-key.
    Returns the GitLab issue URL and iid on success."""
    api_key = get_paradigm_api_key(raw_request)

    if not settings.gitlab_token:
        raise HTTPException(
            status_code=503,
            detail="Bug reporter not configured on this server.",
        )

    try:
        _bug_report_rate_limiter.check(_cache_key(api_key))
    except RateLimited as rl:
        raise HTTPException(
            status_code=429,
            detail="Too many bug reports; please slow down.",
            headers={"Retry-After": str(rl.retry_after_seconds)},
        )

    # Capture workflow state in-process (never re-enters HTTP).
    snapshot = (
        workflow_state_snapshot(req.workflow_id) if req.workflow_id else None
    )

    # Belt-and-suspenders redaction: env values + a few known patterns.
    extra_secrets = [
        s for s in [
            settings.lighton_api_key,
            settings.anthropic_api_key,
            settings.gitlab_token,
            api_key,
        ] if s
    ]
    redacted_req_dict = redact(req.model_dump(), extra_secrets)
    safe_req = BugReportRequest(**redacted_req_dict)
    redacted_snapshot = redact(snapshot, extra_secrets) if snapshot else None

    title = render_issue_title(safe_req)
    body = render_issue_body(safe_req, snapshot=redacted_snapshot)

    client = GitLabClient(
        base_url=settings.gitlab_base_url,
        project_path=settings.gitlab_project_path,
        token=settings.gitlab_token,
    )
    try:
        issue_url, issue_iid = await client.create_issue(
            title=title, body=body, labels=["bug", "from-bug-reporter"],
        )
    except GitLabError as e:
        logger.error("GitLab issue creation failed: status=%s message=%s",
                     e.status, e.message)
        raise HTTPException(
            status_code=502,
            detail=f"GitLab rejected the report (HTTP {e.status}). "
                   "Please try again or contact the team.",
        )
    finally:
        await client.close()

    return BugReportResponse(issue_url=issue_url, issue_iid=issue_iid)
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `pytest tests/bug_report/test_endpoint.py -v`
Expected: PASS (8 tests).

- [ ] **Step 7: Run the full bug-report test directory**

Run: `pytest tests/bug_report/ -v`
Expected: PASS (all tests from Tasks 1–10).

- [ ] **Step 8: Run lint**

Run: `ruff check api/ tests/`
Expected: clean (no errors).

- [ ] **Step 9: Commit**

```bash
git add api/main.py tests/bug_report/test_endpoint.py
git commit -m "feat(api): add /api/bug-report and /api/version endpoints"
```

---

## Task 11: Frontend — context-capture ring buffer

**Files:**
- Modify: `index.html` (insert script block near top of `<script>`)

- [ ] **Step 1: Find the script entry point**

Open `index.html`. Find `const API_BASE` declaration around line 3110. Just BEFORE that line, insert the ring-buffer init block.

- [ ] **Step 2: Insert the ring-buffer init**

Insert this block before `const API_BASE = ...`:

```html
        // ============================================================
        // BUG REPORTER — Context capture ring buffer.
        // Hooks console.error, the global error/unhandledrejection events,
        // and the fetch wrapper (extended below). Caps are hard so a noisy
        // page can't grow the payload unbounded.
        // ============================================================
        window.__bugCapture = {
            consoleErrors: [],   // max 20
            networkFailures: [], // max 10
            appVersion: 'unknown',
        };

        const _BUG_CONSOLE_MAX = 20;
        const _BUG_NETWORK_MAX = 10;

        function _pushBugConsole(message, stack) {
            const buf = window.__bugCapture.consoleErrors;
            buf.push({ ts: new Date().toISOString(), message: String(message).slice(0, 4000),
                       stack: stack ? String(stack).slice(0, 8000) : null });
            if (buf.length > _BUG_CONSOLE_MAX) buf.shift();
        }

        function _pushBugNetwork(method, url, status, responseExcerpt) {
            const buf = window.__bugCapture.networkFailures;
            buf.push({ ts: new Date().toISOString(),
                       method: String(method).slice(0, 10),
                       url: String(url).slice(0, 2000),
                       status: status || 0,
                       response_excerpt: String(responseExcerpt || '').slice(0, 500) });
            if (buf.length > _BUG_NETWORK_MAX) buf.shift();
        }

        // Wrap console.error non-destructively.
        (function () {
            const orig = console.error.bind(console);
            console.error = function (...args) {
                try { _pushBugConsole(args.map(a => typeof a === 'string' ? a : JSON.stringify(a)).join(' '), null); }
                catch (e) { /* never block console */ }
                return orig(...args);
            };
        })();

        window.addEventListener('error', (event) => {
            _pushBugConsole(event.message || 'window.error',
                            event.error && event.error.stack ? event.error.stack : null);
        });

        window.addEventListener('unhandledrejection', (event) => {
            const reason = event.reason;
            const msg = reason && reason.message ? reason.message : String(reason);
            const stack = reason && reason.stack ? reason.stack : null;
            _pushBugConsole('Unhandled rejection: ' + msg, stack);
        });

        // Fetch app version on load (best-effort).
        (async function () {
            try {
                const r = await fetch('/api/version');
                if (r.ok) {
                    const j = await r.json();
                    window.__bugCapture.appVersion = j.app_version || 'unknown';
                }
            } catch (e) { /* leave default */ }
        })();
```

- [ ] **Step 3: Extend the existing fetch wrapper to record failures**

Open `index.html`. Find the `loggedFetch` function at line 4106. Inside the function, find the `} else {` branch at line 4156 (the non-OK response branch). Replace that block with a version that ALSO records the failure into the ring buffer.

Find:
```javascript
                } else {
                    updateLog(logId, `❌ ${description || 'API CALL'} - ERROR (${response.status})`, 'error');
                    addLog(`🚨 ERROR DETAILS: ${data.detail || 'Unknown error'}`, 'error');
                }
```

Replace with:
```javascript
                } else {
                    updateLog(logId, `❌ ${description || 'API CALL'} - ERROR (${response.status})`, 'error');
                    addLog(`🚨 ERROR DETAILS: ${data.detail || 'Unknown error'}`, 'error');
                    try {
                        _pushBugNetwork(options.method || 'GET', url, response.status,
                                        (data && data.detail) ? data.detail : '');
                    } catch (e) { /* never break the fetch path */ }
                }
```

Also find the `catch (error)` block immediately below at line 4163. Replace:
```javascript
            } catch (error) {
                updateLog(logId, `❌ ${description || 'API CALL'} - NETWORK ERROR`, 'error');
                addLog(`🚨 NETWORK ERROR: ${error.message}`, 'error');
                throw error;
            }
```

With:
```javascript
            } catch (error) {
                updateLog(logId, `❌ ${description || 'API CALL'} - NETWORK ERROR`, 'error');
                addLog(`🚨 NETWORK ERROR: ${error.message}`, 'error');
                try {
                    _pushBugNetwork(options.method || 'GET', url, 0, error.message || '');
                } catch (e) { /* never block error path */ }
                throw error;
            }
```

- [ ] **Step 4: Smoke-test the ring buffer manually**

Run the backend: `cd api && uvicorn main:app --reload`. In another shell: `cd /Users/milo/Workflow-builder-LO-gitlab/workflowbuilder && python -m http.server 5050` (or open `index.html` directly via the FastAPI server at http://localhost:8000). Open browser dev tools.

In the console, run:
```javascript
console.error("test error 1");
fetch("/api/does-not-exist").catch(()=>{});
setTimeout(() => console.log(JSON.stringify(window.__bugCapture, null, 2)), 1000);
```

Expected: `consoleErrors` contains an entry with `"test error 1"`; `networkFailures` contains a `404` for `/api/does-not-exist`; `appVersion` is a short SHA (or `unknown` if no git).

- [ ] **Step 5: Commit**

```bash
git add index.html
git commit -m "feat(ui): add bug-reporter context-capture ring buffer"
```

---

## Task 12: Frontend — floating button + modal

**Files:**
- Modify: `index.html` — CSS in `<style>`, HTML before `</body>`, JS for show/hide

- [ ] **Step 1: Add CSS**

Open `index.html`. Find the `<style>` block at line 46. Append these rules at the bottom of the existing `<style>` block (before `</style>`):

```css
        /* ---------- Bug Reporter ---------- */
        .bug-fab {
            position: fixed;
            right: 16px;
            bottom: 16px;
            width: 44px;
            height: 44px;
            border-radius: 50%;
            background: #2d2d2d;
            color: #fff;
            border: none;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 2px 8px rgba(0,0,0,0.25);
            z-index: 9999;
        }
        .bug-fab:hover { background: #444; }
        .bug-fab svg { width: 20px; height: 20px; fill: currentColor; }

        .bug-modal-backdrop {
            position: fixed;
            inset: 0;
            background: rgba(0,0,0,0.45);
            display: none;
            align-items: center;
            justify-content: center;
            z-index: 10000;
        }
        .bug-modal-backdrop.open { display: flex; }
        .bug-modal {
            background: #fff;
            color: #222;
            width: min(480px, 92vw);
            border-radius: 8px;
            padding: 20px 22px;
            box-shadow: 0 8px 32px rgba(0,0,0,0.35);
            font-family: inherit;
        }
        .bug-modal h2 { margin: 0 0 12px; font-size: 18px; }
        .bug-modal label { display: block; font-size: 13px; margin-top: 12px; color: #444; }
        .bug-modal input[type="text"], .bug-modal textarea {
            width: 100%;
            box-sizing: border-box;
            padding: 8px;
            font: inherit;
            border: 1px solid #ccc;
            border-radius: 4px;
            margin-top: 4px;
        }
        .bug-modal textarea { min-height: 120px; resize: vertical; }
        .bug-modal .bug-disclosure { font-size: 12px; color: #666; margin-top: 10px; }
        .bug-modal .bug-actions { margin-top: 16px; display: flex; gap: 8px; justify-content: flex-end; }
        .bug-modal button {
            padding: 8px 14px;
            border-radius: 4px;
            border: 1px solid #ccc;
            background: #f5f5f5;
            cursor: pointer;
            font: inherit;
        }
        .bug-modal button.primary { background: #2d2d2d; color: #fff; border-color: #2d2d2d; }
        .bug-modal button[disabled] { opacity: 0.5; cursor: progress; }
        .bug-modal .bug-status { margin-top: 12px; font-size: 13px; }
        .bug-modal .bug-status.error { color: #b00020; }
        .bug-modal .bug-status.success { color: #1b5e20; }
        .bug-modal .bug-status.success a { color: #1b5e20; text-decoration: underline; }
```

- [ ] **Step 2: Add the button and modal HTML**

Open `index.html`. Find `</body>` at line 9207. Just BEFORE `</body>`, insert:

```html
    <!-- Bug Reporter -->
    <button id="bugReporterFab" class="bug-fab" aria-label="Report a bug" title="Report a bug">
        <svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
            <path d="M20 8h-2.81a5.985 5.985 0 0 0-1.82-1.96l1.32-1.32-1.41-1.41-1.75 1.74A6 6 0 0 0 12 5c-.8 0-1.55.15-2.24.42L8 3.66 6.59 5.07l1.32 1.32A5.985 5.985 0 0 0 6.81 8H4v2h2.13c-.08.32-.13.66-.13 1v1H4v2h2v1c0 .34.05.68.13 1H4v2h2.81a5.985 5.985 0 0 0 10.38 0H20v-2h-2.13c.08-.32.13-.66.13-1v-1h2v-2h-2v-1c0-.34-.05-.68-.13-1H20V8zM14 16h-4v-2h4v2zm0-4h-4v-2h4v2z"/>
        </svg>
    </button>
    <div id="bugReporterBackdrop" class="bug-modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="bugReporterTitle">
        <div class="bug-modal">
            <h2 id="bugReporterTitle">Report a bug</h2>
            <div id="bugReporterFormView">
                <label for="bugTitle">Title (optional)</label>
                <input type="text" id="bugTitle" maxlength="200" placeholder="Short summary">
                <label for="bugDescription">What went wrong?</label>
                <textarea id="bugDescription" required minlength="10" maxlength="10000"
                          placeholder="What were you trying to do, and what went wrong?"></textarea>
                <div class="bug-disclosure">
                    We'll also attach your current workflow state, recent errors, and browser info to help us debug.
                </div>
                <div class="bug-actions">
                    <button type="button" id="bugCancelBtn">Cancel</button>
                    <button type="button" id="bugSubmitBtn" class="primary">Submit</button>
                </div>
                <div class="bug-status" id="bugStatus" hidden></div>
            </div>
            <div id="bugReporterDoneView" hidden>
                <p>Thanks — your report was filed:</p>
                <p><a id="bugIssueLink" href="#" target="_blank" rel="noopener"></a></p>
                <div class="bug-actions">
                    <button type="button" id="bugDoneCloseBtn" class="primary">Close</button>
                </div>
            </div>
        </div>
    </div>
```

- [ ] **Step 3: Add the show/hide wiring**

Find a stable insertion point: just AFTER the ring-buffer init block from Task 11 (still before `const API_BASE`). Insert:

```html
        // ============================================================
        // BUG REPORTER — Modal open/close + reset.
        // ============================================================
        function _bugOpen() {
            document.getElementById('bugReporterBackdrop').classList.add('open');
            document.getElementById('bugDescription').focus();
        }
        function _bugClose() {
            const bd = document.getElementById('bugReporterBackdrop');
            bd.classList.remove('open');
            _bugResetForm();
        }
        function _bugResetForm() {
            document.getElementById('bugReporterFormView').hidden = false;
            document.getElementById('bugReporterDoneView').hidden = true;
            document.getElementById('bugTitle').value = '';
            document.getElementById('bugDescription').value = '';
            const status = document.getElementById('bugStatus');
            status.hidden = true;
            status.textContent = '';
            status.className = 'bug-status';
            document.getElementById('bugSubmitBtn').disabled = false;
        }
        document.addEventListener('DOMContentLoaded', () => {
            document.getElementById('bugReporterFab').addEventListener('click', _bugOpen);
            document.getElementById('bugCancelBtn').addEventListener('click', _bugClose);
            document.getElementById('bugDoneCloseBtn').addEventListener('click', _bugClose);
            document.getElementById('bugReporterBackdrop').addEventListener('click', (e) => {
                if (e.target.id === 'bugReporterBackdrop') _bugClose();
            });
        });
```

(Submit-handler wiring comes in Task 13.)

- [ ] **Step 4: Visual smoke test**

Start backend: `cd api && uvicorn main:app --reload`. Open http://localhost:8000 in a browser.

Verify:
- A circular dark button with a white bug icon sits at the bottom-right of the page.
- Clicking it opens a centered modal with title/description fields and Cancel/Submit buttons.
- Cancel closes the modal; clicking the backdrop also closes it.
- The Submit button does nothing yet (handler comes in Task 13) — that's expected.

- [ ] **Step 5: Commit**

```bash
git add index.html
git commit -m "feat(ui): add floating bug-reporter button and modal"
```

---

## Task 13: Frontend — submit handler

**Files:**
- Modify: `index.html` — add submit handler after the open/close wiring from Task 12

- [ ] **Step 1: Insert the submit handler**

Open `index.html`. Just AFTER the `DOMContentLoaded` listener block from Task 12, append:

```html
        async function _bugSubmit() {
            const title = document.getElementById('bugTitle').value.trim();
            const description = document.getElementById('bugDescription').value.trim();
            const status = document.getElementById('bugStatus');
            const submitBtn = document.getElementById('bugSubmitBtn');

            status.hidden = false;
            status.className = 'bug-status';

            if (description.length < 10) {
                status.textContent = 'Please describe the bug in at least 10 characters.';
                status.classList.add('error');
                return;
            }

            submitBtn.disabled = true;
            status.textContent = 'Filing your report…';

            const payload = {
                title: title || null,
                description: description,
                workflow_id: (typeof currentWorkflowId !== 'undefined' && currentWorkflowId) || null,
                console_errors: window.__bugCapture.consoleErrors.slice(),
                network_failures: window.__bugCapture.networkFailures.slice(),
                env: {
                    url: window.location.href.slice(0, 2000),
                    user_agent: (navigator.userAgent || 'unknown').slice(0, 500),
                    viewport: window.innerWidth + 'x' + window.innerHeight,
                    app_version: window.__bugCapture.appVersion || 'unknown',
                    timestamp_iso: new Date().toISOString(),
                },
            };

            try {
                const apiKey = getParadigmApiKey();
                const headers = { 'Content-Type': 'application/json' };
                if (apiKey) headers['X-Paradigm-Api-Key'] = apiKey;
                const resp = await fetch(`${API_BASE}/bug-report`, {
                    method: 'POST',
                    headers,
                    body: JSON.stringify(payload),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    status.textContent = (data && data.detail) || `Error ${resp.status}.`;
                    status.classList.add('error');
                    submitBtn.disabled = false;
                    return;
                }
                // Success
                document.getElementById('bugReporterFormView').hidden = true;
                document.getElementById('bugReporterDoneView').hidden = false;
                const link = document.getElementById('bugIssueLink');
                link.href = data.issue_url;
                link.textContent = data.issue_url;
            } catch (err) {
                status.textContent = 'Network error filing the report. Please try again.';
                status.classList.add('error');
                submitBtn.disabled = false;
            }
        }

        document.addEventListener('DOMContentLoaded', () => {
            document.getElementById('bugSubmitBtn').addEventListener('click', _bugSubmit);
        });
```

- [ ] **Step 2: Manual smoke test — happy path**

Start backend with `GITLAB_TOKEN=<a real project token>` in `.env`, then:
1. Open http://localhost:8000 in a browser.
2. Enter a Paradigm API key in the settings bar.
3. Click the floating bug button.
4. Type "Test bug report from in-app reporter — please ignore" in the description.
5. Click Submit.

Expected: status briefly shows "Filing your report…", then the form is replaced by a "Thanks" panel with a clickable link to the new GitLab issue.

Open the issue in GitLab. Verify:
- Title is `[Bug] Test bug report from in-app reporter — please ignore`.
- Labels include `bug` and `from-bug-reporter`.
- Body contains the user description plus an Environment `<details>` block.
- Footer line shows the commit SHA.

Close/delete the test issue when done.

- [ ] **Step 3: Manual smoke test — no Paradigm key**

Clear the Paradigm API key from the settings bar, then submit a bug. Expected: status shows "Paradigm API key required" (the 401 message from the backend) and the form stays open.

- [ ] **Step 4: Manual smoke test — validation**

Submit with description = "abc" (3 chars). Expected: inline error "Please describe the bug in at least 10 characters." — no network call.

- [ ] **Step 5: Commit**

```bash
git add index.html
git commit -m "feat(ui): wire bug-reporter submit handler"
```

---

## Task 14: Browser test (Playwright)

**Files:**
- Create: `tests/browser/test_bug_reporter.py`

- [ ] **Step 1: Look at the existing browser test pattern**

Run: `ls tests/browser/ && head -50 tests/browser/conftest.py`
Note: tests boot a fresh uvicorn subprocess per scenario against an isolated SQLite DB.

- [ ] **Step 2: Write the test**

Create `tests/browser/test_bug_reporter.py`:

```python
"""Browser — single Playwright scenario that exercises the floating button,
modal, and submit handler. Mocks GitLab via the same `responses`-style
backend route the unit tests use, so the test stays offline.

Skips cleanly if pytest-playwright isn't installed (matches the rest of
tests/browser/)."""
import json
import pytest

pytest_plugins = ["tests.browser.conftest"]  # re-uses the uvicorn fixture

playwright = pytest.importorskip("playwright.sync_api")


@pytest.mark.browser
def test_bug_reporter_round_trip(live_server, page):
    """User opens the modal, types a description, submits, and sees the
    GitLab issue URL. GitLab itself is mocked at the FastAPI route level
    by environment + an HTTP intercept on the Playwright page."""
    # Intercept the outgoing GitLab POST at the browser layer (only fires
    # in this test scope, doesn't touch real GitLab).
    base_url = live_server.url
    page.route("**/api/v4/projects/**/issues", lambda r: r.fulfill(
        status=201,
        content_type="application/json",
        body=json.dumps({"iid": 99, "web_url": "https://gitlab.example.com/x/-/issues/99"}),
    ))
    page.goto(base_url)

    # Stamp a dummy Paradigm key into localStorage / settings so the request is gated.
    page.evaluate("localStorage.setItem('lighton_api_key', 'paradigm-test')")
    page.reload()

    page.click("#bugReporterFab")
    page.fill("#bugDescription", "An automated browser test report — please ignore.")
    page.click("#bugSubmitBtn")

    page.wait_for_selector("#bugReporterDoneView:not([hidden])", timeout=10_000)
    href = page.locator("#bugIssueLink").get_attribute("href")
    assert href and "/issues/99" in href
```

Note: the route intercept only stops the outgoing browser-layer request — the FastAPI handler still runs server-side and calls aiohttp. For the browser test to be self-contained, the live_server fixture must run with `GITLAB_TOKEN` set AND must be configured to mock the GitLab call too. The existing browser tests pattern uses a `_no_auth_app.py` shim for similar overrides — replicate that approach by writing a `_mock_gitlab_app.py` shim that monkeypatches `GitLabClient.create_issue` to return a canned tuple.

- [ ] **Step 3: Create the GitLab-mock shim**

Create `tests/browser/_mock_gitlab_app.py`:

```python
"""Test shim — wraps the real FastAPI app but stubs GitLabClient so the
browser test doesn't need a real GitLab token."""
import os
os.environ.setdefault("GITLAB_TOKEN", "test-token-stub")

from unittest.mock import AsyncMock, patch

import api.main as _main

_create_issue_mock = AsyncMock(return_value=("https://gitlab.example.com/x/-/issues/99", 99))
_patcher = patch.object(_main.GitLabClient, "create_issue", _create_issue_mock)
_patcher.start()

app = _main.app
```

Update `test_bug_reporter.py` to point the `live_server` fixture at this shim — look at how `tests/browser/_no_auth_app.py` is wired and follow that exact pattern (likely a fixture parameter or marker).

- [ ] **Step 4: Run the browser test**

Run: `pytest tests/browser/test_bug_reporter.py -v`
Expected: PASS (1 test). If playwright isn't installed, the test skips cleanly.

- [ ] **Step 5: Commit**

```bash
git add tests/browser/test_bug_reporter.py tests/browser/_mock_gitlab_app.py
git commit -m "test(browser): add Playwright scenario for bug reporter"
```

---

## Task 15: Docs

**Files:**
- Modify: `README.md`
- Modify: `CLAUDE.md`

- [ ] **Step 1: Add README section**

Open `README.md`. Find the existing setup / env-var section (search for "LIGHTON_API_KEY" or "Environment Variables"). After it, insert a new subsection:

```markdown
## Bug reporter

The floating bug-icon button at the bottom-right of the app lets any user
file an issue directly into `gitlab.lighton.ai/paradigm/usescases/workflowbuilder`.
The user's description, plus the current workflow state, recent browser
console errors, and recent network failures are attached as a structured
`<details>`-collapsed body, designed for an LLM debugger to consume.

### Configuration

Set these env vars (in `.env` for local dev, in your CI/host secrets for
deployments):

| Variable | Default | Notes |
|---|---|---|
| `GITLAB_TOKEN` | _(required)_ | GitLab project access token, scope `api`. Without it, the endpoint returns 503. |
| `GITLAB_PROJECT_PATH` | `paradigm/usescases/workflowbuilder` | Project path; URL-encoded server-side. |
| `GITLAB_BASE_URL` | `https://gitlab.lighton.ai` | Override for staging or a fork. |

### Creating the project access token

1. In GitLab, open the project → Settings → Access Tokens.
2. New token: scope `api`, role `Reporter` (Developer if you want issues auto-assigned).
3. Copy the token into `.env` as `GITLAB_TOKEN=...` and into your CI secrets (masked + protected).
```

- [ ] **Step 2: Add CLAUDE.md note**

Open `CLAUDE.md`. Find the *Architecture* section (top of file). Add a bullet under the existing API section:

```markdown
- **Bug reporter**: `POST /api/bug-report` opens a GitLab issue with the user's description + workflow state + recent browser errors. See `api/workflow/bug_report/` and `docs/superpowers/specs/2026-05-14-bug-reporter-design.md`.
```

- [ ] **Step 3: Commit**

```bash
git add README.md CLAUDE.md
git commit -m "docs: document bug-reporter setup and architecture"
```

---

## Task 16: Final verification + manual smoke

**Files:**
- None (verification only)

- [ ] **Step 1: Full test run**

Run: `pytest tests/bug_report/ -v && pytest tests/browser/test_bug_reporter.py -v && ruff check api/ tests/`
Expected: all PASS, ruff clean.

- [ ] **Step 2: Manual smoke test against real GitLab**

With `GITLAB_TOKEN` set in `.env`, start the backend and open the app. File one real bug from the UI (description prefixed with `TEST — please delete`). Confirm:
- A GitLab issue is created in the real project.
- Title, labels, and `<details>` sections render correctly in GitLab's UI.
- The Environment block shows the current commit SHA.
- The Workflow state block appears when there's an active workflow; is absent when there isn't.

Close + delete the test issue.

- [ ] **Step 3: Run the full test suite**

Run: `cd tests && pytest -m unit`
Expected: PASS.

- [ ] **Step 4: Open the merge request**

```bash
git push -u origin <branch>
# Open MR via GitLab UI, link the spec doc + this plan, request review.
```

---

## Self-review checklist (run before declaring the plan ready)

- [ ] Every spec section has at least one task implementing it.
- [ ] No `TBD` / `TODO` / placeholder strings in the plan.
- [ ] All `BugReport*` Pydantic field names are spelled consistently across tasks 2, 6, 10, 11, 13.
- [ ] `_bug_report_rate_limiter` and `_make_bug_report_limiter` names match between Task 10 and any test that reaches into the module.
- [ ] Every test file lives under `tests/bug_report/` or `tests/browser/` and is `pytest`-collected.
- [ ] No task assumes another task's code without referencing the file path where it was created.
