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
