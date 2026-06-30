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
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow", lambda wid: workflow
    )
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow_plan", lambda wid: plan
    )

    snap = workflow_state_snapshot("wid")
    assert snap is not None
    assert snap["description"] == "describe"
    assert snap["status"] == "completed"
    assert len(snap["cells"]) == 2
    failed = [c for c in snap["cells"] if c["status"] == "failed"]
    assert len(failed) == 1
    assert "ValueError: nope" in failed[0]["error"]


@pytest.mark.unit
def test_snapshot_excludes_cell_output(monkeypatch):
    """Cell outputs commonly contain extracted document PII (SIRET/IBAN on
    UGAP-style workflows). The snapshot deliberately omits ``output`` to
    keep that content out of GitLab issue bodies — the renderer never
    displayed it, and carrying it through redaction is unnecessary risk."""
    from api.workflow.bug_report import snapshot

    cells = [_fake_cell("c1", "completed", output="extracted SIRET 12345678901234")]
    workflow, plan = _fake_plan_and_workflow(cells)
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow", lambda wid: workflow
    )
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow_plan", lambda wid: plan
    )

    snap = workflow_state_snapshot("wid")
    assert "output" not in snap["cells"][0]


@pytest.mark.unit
def test_truncates_huge_cell_error(monkeypatch):
    """A 10KB cell error must be truncated in the snapshot — keeps GitLab
    issue bodies readable when tracebacks are huge."""
    from api.workflow.bug_report import snapshot

    cells = [_fake_cell("c1", "failed", error="z" * 10000)]
    workflow, plan = _fake_plan_and_workflow(cells)
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow", lambda wid: workflow
    )
    monkeypatch.setattr(
        snapshot.workflow_executor, "get_workflow_plan", lambda wid: plan
    )

    snap = workflow_state_snapshot("wid")
    assert "truncated" in snap["cells"][0]["error"]
    assert len(snap["cells"][0]["error"]) < 10000
