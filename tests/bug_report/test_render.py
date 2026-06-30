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
            ConsoleError(
                ts="2026-05-14T12:00:00Z",
                message="TypeError: x is undefined",
                stack="at foo (idx:42)",
            ),
        ],
        network_failures=[
            NetworkFailure(
                ts="2026-05-14T12:00:01Z",
                method="POST",
                url="/api/workflows/wf-42/execute-stream",
                status=500,
                response_excerpt="Internal Server Error",
            ),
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
            {
                "id": "c1",
                "step_number": 1,
                "name": "Read",
                "status": "completed",
                "execution_time": 2.1,
                "error": None,
                "output": "extracted",
            },
            {
                "id": "c2",
                "step_number": 2,
                "name": "Validate",
                "status": "failed",
                "execution_time": 0.5,
                "error": "ValueError: invalid field_a",
                "output": None,
            },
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
