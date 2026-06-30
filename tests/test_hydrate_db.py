"""Unit tests for the MR #5 hydrate-related storage layer.

Covers the schema migration (paradigm_tools_hash + hydrated_at columns) plus
the helper functions added in api/storage/saved_workflows.py. No FastAPI, no
live API calls.
"""

from __future__ import annotations

import sqlite3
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
    path = tmp_path / "workflows.db"
    storage_db.init_db(path)
    return path


# ----- migration ------------------------------------------------------------

def test_init_db_adds_mr5_columns(db_path: Path):
    """paradigm_tools_hash + hydrated_at must be present after init_db."""
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(workflows)")}
    finally:
        conn.close()
    assert {"paradigm_tools_hash", "hydrated_at"} <= cols


def test_init_db_migrates_existing_pre_mr5_db(tmp_path: Path):
    """An existing DB without the MR #5 columns picks them up on the next
    init_db call without dropping data."""
    path = tmp_path / "workflows.db"

    # Hand-build a pre-MR5 schema (only the original columns + MR4 versioning).
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE workflows (
              id              TEXT PRIMARY KEY,
              user_id         TEXT,
              name            TEXT NOT NULL,
              description     TEXT NOT NULL,
              plan_json       TEXT NOT NULL,
              cells_json      TEXT NOT NULL,
              attached_files_json TEXT NOT NULL,
              last_run_at     TEXT NOT NULL,
              created_at      TEXT NOT NULL,
              updated_at      TEXT NOT NULL,
              schema_version  INTEGER NOT NULL DEFAULT 1,
              parent_id       TEXT,
              version         INTEGER NOT NULL DEFAULT 1
            );
            INSERT INTO workflows
              (id, name, description, plan_json, cells_json, attached_files_json,
               last_run_at, created_at, updated_at)
            VALUES
              ('legacy-1', 'Legacy', 'D', '{}', '[]', '[]',
               '2025-01-01', '2025-01-01', '2025-01-01');
            """
        )
        conn.commit()
    finally:
        conn.close()

    storage_db.init_db(path)

    conn = sqlite3.connect(str(path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(workflows)")}
        # Legacy row survived migration with NULL in the new columns.
        legacy = conn.execute(
            "SELECT paradigm_tools_hash, hydrated_at FROM workflows WHERE id = 'legacy-1'"
        ).fetchone()
    finally:
        conn.close()
    assert {"paradigm_tools_hash", "hydrated_at"} <= cols
    assert legacy == (None, None)


# ----- upsert with paradigm_tools_hash --------------------------------------

def test_upsert_persists_paradigm_tools_hash(db_path: Path):
    summary = store.upsert(
        description="Run with hash",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        paradigm_tools_hash="abc123",
        db_path=db_path,
    )
    full = store.get(summary["id"], db_path=db_path)
    assert full["paradigm_tools_hash"] == "abc123"
    assert full["hydrated_at"] is None  # untouched until hydrate fires


def test_upsert_default_paradigm_tools_hash_is_null(db_path: Path):
    """Omitting the hash keeps the column NULL — matches legacy callers."""
    summary = store.upsert(
        description="No hash",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    full = store.get(summary["id"], db_path=db_path)
    assert full["paradigm_tools_hash"] is None


def test_upsert_refresh_does_not_overwrite_hash(db_path: Path):
    """The refresh path is timestamps-only; a stored hash is preserved across
    re-runs even if the caller forgets to pass it."""
    first = store.upsert(
        description="Stable",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        paradigm_tools_hash="original",
        db_path=db_path,
    )
    store.upsert(
        description="Stable",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        loaded_saved_workflow_id=first["id"],
        # Intentionally no paradigm_tools_hash on the re-run.
        db_path=db_path,
    )
    full = store.get(first["id"], db_path=db_path)
    assert full["paradigm_tools_hash"] == "original"


# ----- update_hydrated_at ---------------------------------------------------

def test_update_hydrated_at_stamps_existing_row(db_path: Path):
    summary = store.upsert(
        description="Touchable",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    before = store.get(summary["id"], db_path=db_path)
    assert before["hydrated_at"] is None

    assert store.update_hydrated_at(summary["id"], db_path=db_path) is True
    after = store.get(summary["id"], db_path=db_path)
    assert after["hydrated_at"] is not None


def test_update_hydrated_at_does_not_bump_updated_at(db_path: Path):
    """Hydrate is read-mostly state; bumping updated_at would reorder the
    saved-workflows list every time the user re-runs, which we don't want."""
    summary = store.upsert(
        description="Stable order",
        plan=_sample_plan(),
        cells=_sample_cells(),
        attached_files=_sample_attached_files(),
        db_path=db_path,
    )
    before = store.get(summary["id"], db_path=db_path)
    time.sleep(0.01)
    store.update_hydrated_at(summary["id"], db_path=db_path)
    after = store.get(summary["id"], db_path=db_path)
    assert after["updated_at"] == before["updated_at"]


def test_update_hydrated_at_missing_returns_false(db_path: Path):
    assert store.update_hydrated_at("missing-id", db_path=db_path) is False
