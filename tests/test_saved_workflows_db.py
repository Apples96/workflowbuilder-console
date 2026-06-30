"""Unit tests for `api/storage/saved_workflows.py` against a tmp_path SQLite DB.

These tests exercise the CRUD layer in isolation — no FastAPI, no live API.
They cover insert/get/list/rename/delete plus the upsert-by-id semantics that
distinguish a re-run (refresh timestamps) from an edited description (new row).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from api.storage import db as storage_db
from api.storage import saved_workflows as store


# ----- helpers --------------------------------------------------------------

def _sample_plan() -> dict:
    return {
        "id": "plan-1",
        "cells": [{"id": "c1", "name": "Step 1", "status": "completed"}],
        "shared_context_schema": {"x": "int"},
        "status": "completed",
    }


def _sample_cells() -> list:
    return [
        {
            "id": "c1",
            "step_number": 1,
            "name": "Step 1",
            "generated_code": "print('hi')",
            "status": "completed",
            "output": "hi",
        }
    ]


def _sample_attached_files() -> list:
    return [{"id": 42, "filename": "doc.pdf"}]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Initialize an isolated SQLite DB in tmp_path for the test."""
    path = tmp_path / "workflows.db"
    storage_db.init_db(path)
    return path


# ----- tests ----------------------------------------------------------------

def test_init_db_idempotent(tmp_path: Path):
    """Calling init_db twice on the same path must not error or wipe data."""
    path = tmp_path / "workflows.db"
    storage_db.init_db(path)
    storage_db.init_db(path)  # second call should be a no-op

    store.upsert(
        description="Hello world",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=path,
    )
    storage_db.init_db(path)
    assert len(store.list_summaries(db_path=path)) == 1


def test_upsert_inserts_new_row_when_no_loaded_id(db_path: Path):
    summary = store.upsert(
        description="A short description that becomes the name",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )

    assert summary["id"]
    assert summary["name"].startswith("A short description")
    assert "description_preview" in summary

    rows = store.list_summaries(db_path=db_path)
    assert len(rows) == 1
    assert rows[0]["id"] == summary["id"]


def test_get_returns_full_record_with_attached_files(db_path: Path):
    summary = store.upsert(
        description="Run X",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )

    full = store.get(summary["id"], db_path=db_path)
    assert full is not None
    assert full["description"] == "Run X"
    assert full["plan"] == _sample_plan()
    assert full["cells"] == _sample_cells()
    assert full["attached_files"] == _sample_attached_files()
    assert full["user_id"] is None  # nullable column reserved for multi-tenant


def test_get_missing_returns_none(db_path: Path):
    assert store.get("does-not-exist", db_path=db_path) is None


def test_upsert_rerun_unchanged_refreshes_timestamps_no_duplicate(db_path: Path):
    first = store.upsert(
        description="Same description",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    original = store.get(first["id"], db_path=db_path)

    # Sleep enough for ISO timestamps to differ at microsecond resolution.
    time.sleep(0.01)

    second = store.upsert(
        description="Same description",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        loaded_saved_workflow_id=first["id"],
        db_path=db_path,
    )

    assert second["id"] == first["id"], "re-run with same description must not duplicate"
    refreshed = store.get(first["id"], db_path=db_path)
    assert refreshed["last_run_at"] >= original["last_run_at"]
    assert refreshed["updated_at"] >= original["updated_at"]
    assert refreshed["created_at"] == original["created_at"]
    assert len(store.list_summaries(db_path=db_path)) == 1


def test_upsert_edited_description_creates_new_row(db_path: Path):
    """Snapshot semantics: editing the description and re-running spawns a new record."""
    first = store.upsert(
        description="Original description",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )

    second = store.upsert(
        description="Edited description",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        loaded_saved_workflow_id=first["id"],
        db_path=db_path,
    )

    assert second["id"] != first["id"]
    rows = store.list_summaries(db_path=db_path)
    assert len(rows) == 2
    # list_summaries orders by updated_at DESC; the new edit comes first.
    assert rows[0]["id"] == second["id"]


def test_rename_updates_name_and_returns_true(db_path: Path):
    summary = store.upsert(
        description="Whatever",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    assert store.rename(summary["id"], "My custom name", db_path=db_path) is True
    full = store.get(summary["id"], db_path=db_path)
    assert full["name"] == "My custom name"


def test_rename_missing_returns_false(db_path: Path):
    assert store.rename("missing-id", "Name", db_path=db_path) is False


def test_rename_rejects_blank_name(db_path: Path):
    summary = store.upsert(
        description="Whatever",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    with pytest.raises(ValueError):
        store.rename(summary["id"], "   ", db_path=db_path)


def test_delete_removes_row(db_path: Path):
    summary = store.upsert(
        description="To be deleted",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    assert store.delete(summary["id"], db_path=db_path) is True
    assert store.get(summary["id"], db_path=db_path) is None
    assert store.list_summaries(db_path=db_path) == []


def test_delete_missing_returns_false(db_path: Path):
    assert store.delete("missing-id", db_path=db_path) is False


def test_list_summaries_orders_by_updated_at_desc(db_path: Path):
    a = store.upsert(
        description="First",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    time.sleep(0.01)
    b = store.upsert(
        description="Second",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    time.sleep(0.01)
    # Renaming `a` bumps its updated_at — it should now come first.
    store.rename(a["id"], "Renamed", db_path=db_path)

    ids = [row["id"] for row in store.list_summaries(db_path=db_path)]
    assert ids == [a["id"], b["id"]]


def test_derive_name_word_boundary_trim():
    """Names should trim to the last word boundary, not mid-word."""
    long = "This is a fairly long description that should get truncated cleanly somewhere"
    name = store.derive_name(long)
    assert len(name) <= 70
    # Should not end mid-word with random letters; ends in "…" sentinel.
    assert name.endswith("…")
    assert " truncat" not in name or name.rstrip("…").endswith(("e", "ed"))


def test_derive_name_short_description_kept_verbatim():
    assert store.derive_name("Short title") == "Short title"


def test_derive_name_empty_falls_back():
    assert store.derive_name("") == "Untitled workflow"
    assert store.derive_name("\n  \n") == "Untitled workflow"


def test_derive_name_uses_first_non_empty_line():
    desc = "\n\nFirst meaningful line\n\nThen body"
    assert store.derive_name(desc) == "First meaningful line"


# ----- new safety / migration tests added in MR #4 review patch ------------

def test_init_db_enables_wal_mode(db_path: Path):
    """init_db should leave the DB in WAL journal mode for concurrent autosaves."""
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
    finally:
        conn.close()
    assert mode == "wal", f"expected WAL journal mode, got {mode!r}"


def test_init_db_adds_versioning_columns(db_path: Path):
    """schema_version / parent_id / version columns must be present after init_db."""
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(workflows)")}
    finally:
        conn.close()
    assert {"schema_version", "parent_id", "version"} <= cols


def test_upsert_refresh_preserves_saved_plan_and_cells(db_path: Path):
    """Re-running with the same description must not overwrite the saved snapshot.

    Regression guard for the C5 finding from the pre-merge review: the prior
    implementation overwrote plan_json/cells_json on every re-run, silently
    destroying the working version when a non-deterministic LLM regenerated cells.
    """
    first = store.upsert(
        description="Stable run",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    # Simulate a re-run that would have brought a *different* (regenerated) plan.
    mutated_plan = {**_sample_plan(), "id": "plan-2", "status": "different"}
    mutated_cells = [{**_sample_cells()[0], "generated_code": "print('regenerated')"}]
    store.upsert(
        description="Stable run",
        plan=mutated_plan,
        cells=mutated_cells,
        attached_files=[{"id": 99, "filename": "other.pdf"}],
        loaded_saved_workflow_id=first["id"],
        db_path=db_path,
    )
    full = store.get(first["id"], db_path=db_path)
    assert full["plan"] == _sample_plan(), "saved plan must remain immutable on refresh"
    assert full["cells"] == _sample_cells(), "saved cells must remain immutable on refresh"
    assert full["attached_files"] == _sample_attached_files()


def test_upsert_fork_records_parent_id(db_path: Path):
    """Editing the description should fork to a new row with parent_id set to the ancestor."""
    parent = store.upsert(
        description="Original",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    fork = store.upsert(
        description="Edited",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        loaded_saved_workflow_id=parent["id"],
        db_path=db_path,
    )
    # Direct DB read since the public API doesn't surface parent_id in summaries yet.
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT parent_id, schema_version, version FROM workflows WHERE id = ?",
            (fork["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row[0] == parent["id"]
    assert row[1] == storage_db.CURRENT_SCHEMA_VERSION
    assert row[2] == 1


def test_upsert_rejects_oversized_description(db_path: Path):
    huge = "x" * (store.MAX_DESCRIPTION_BYTES + 1)
    with pytest.raises(store.PayloadTooLargeError):
        store.upsert(
            description=huge,
            plan=_sample_plan(),
            cells=_sample_cells(),
            attached_files=_sample_attached_files(),
            db_path=db_path,
        )


def test_upsert_rejects_oversized_plan_plus_cells(db_path: Path):
    bloat = "z" * (store.MAX_PAYLOAD_BYTES // 2 + 100)
    big_plan = {"blob": bloat}
    big_cells = [{"id": "c1", "blob": bloat}]
    with pytest.raises(store.PayloadTooLargeError):
        store.upsert(
            description="Reasonable description",
            plan=big_plan,
            cells=big_cells,
            attached_files=[],
            db_path=db_path,
        )


def test_list_summaries_pagination(db_path: Path):
    for i in range(5):
        store.upsert(
            description=f"Run {i}",
            plan=_sample_plan(),
            cells=_sample_cells(),
            attached_files=_sample_attached_files(),
            db_path=db_path,
        )
        time.sleep(0.005)  # ensure distinct updated_at ordering

    page_one = store.list_summaries(limit=2, offset=0, db_path=db_path)
    page_two = store.list_summaries(limit=2, offset=2, db_path=db_path)
    page_three = store.list_summaries(limit=2, offset=4, db_path=db_path)
    assert len(page_one) == 2
    assert len(page_two) == 2
    assert len(page_three) == 1
    # No overlap between pages.
    ids = {row["id"] for row in page_one + page_two + page_three}
    assert len(ids) == 5


def test_list_summaries_clamps_limit(db_path: Path):
    """Excessive limit values should be clamped, not blow up the query."""
    store.upsert(
        description="One",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    rows = store.list_summaries(limit=10_000, db_path=db_path)
    assert len(rows) == 1  # clamped to MAX_LIST_LIMIT but fewer rows present
