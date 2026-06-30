"""CRUD layer for the ``workflows`` table.

All functions take an optional ``db_path`` so tests can pass a tmp_path-backed
DB without touching the dev DB. Production callers omit it and use the default.

Naming policy: ``derive_name(description)`` produces a ~60-char, word-boundary
trimmed slice of the first non-empty line of the description. The user can
overwrite via :func:`rename`.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import CURRENT_SCHEMA_VERSION, get_connection

# Cap auto-generated names so the saved-workflows list stays scannable. 60 is
# slightly forgiving compared to a strict 50 — accommodates a typical sentence
# fragment without truncating mid-thought too often.
_NAME_MAX_LEN = 60

# Size caps (bytes). Description is plain text from a textarea — 50KB is roughly
# 7-10k words, far above any legitimate workflow description. plan_json + cells_json
# can include generated Python code for many cells; 5MB accommodates large workflows
# without letting a single row balloon the DB.
MAX_DESCRIPTION_BYTES = 50_000
MAX_PAYLOAD_BYTES = 5_000_000

# Default page size for list_summaries. Bigger than typical user inventory but
# bounded so a runaway DB can't OOM the API process. MR #4 stays single-tenant;
# pagination just guards against accidental fill.
DEFAULT_LIST_LIMIT = 200
MAX_LIST_LIMIT = 500


class PayloadTooLargeError(ValueError):
    """Raised when description / plan / cells exceed the configured byte caps."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def derive_name(description: str) -> str:
    """Generate a short workflow name from the first non-empty line of the description.

    Trim to ~60 chars at a word boundary so names don't end mid-word.
    """
    if not description:
        return "Untitled workflow"
    # Use the first non-empty line so multi-line descriptions don't grab a header.
    first_line = next(
        (line.strip() for line in description.splitlines() if line.strip()),
        "",
    )
    if not first_line:
        return "Untitled workflow"
    if len(first_line) <= _NAME_MAX_LEN:
        return first_line
    truncated = first_line[:_NAME_MAX_LEN]
    # Trim back to the last word boundary; if no space found, fall back to a hard cut.
    last_space = truncated.rfind(" ")
    if last_space > 20:
        truncated = truncated[:last_space]
    return truncated.rstrip(" .,;:-") + "…"


def _description_preview(description: str, max_len: int = 200) -> str:
    """Single-line preview of a description for the list view."""
    flat = " ".join(description.split())
    return flat if len(flat) <= max_len else flat[: max_len - 1] + "…"


def _row_to_summary(row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description_preview": _description_preview(row["description"]),
        "last_run_at": row["last_run_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_full(row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "name": row["name"],
        "description": row["description"],
        "plan": json.loads(row["plan_json"]),
        "cells": json.loads(row["cells_json"]),
        "attached_files": json.loads(row["attached_files_json"]),
        "last_run_at": row["last_run_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "schema_version": row["schema_version"],
        "paradigm_tools_hash": row["paradigm_tools_hash"],
        "hydrated_at": row["hydrated_at"],
    }


def _validate_sizes(description: str, plan_json: str, cells_json: str) -> None:
    """Reject oversized payloads before they hit SQLite. Encoded length is what
    matters for storage, so we measure UTF-8 bytes."""
    if len(description.encode("utf-8")) > MAX_DESCRIPTION_BYTES:
        raise PayloadTooLargeError(f"description exceeds {MAX_DESCRIPTION_BYTES} bytes")
    combined = len(plan_json.encode("utf-8")) + len(cells_json.encode("utf-8"))
    if combined > MAX_PAYLOAD_BYTES:
        raise PayloadTooLargeError(
            f"plan + cells exceed {MAX_PAYLOAD_BYTES} bytes (got {combined})"
        )


def list_summaries(
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Return saved workflows as summaries, newest-updated first, with pagination."""
    if limit < 1:
        limit = 1
    if limit > MAX_LIST_LIMIT:
        limit = MAX_LIST_LIMIT
    if offset < 0:
        offset = 0
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "SELECT id, name, description, last_run_at, updated_at "
            "FROM workflows ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [_row_to_summary(row) for row in cur.fetchall()]


def get(workflow_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Return the full saved record for a given id, or None."""
    with get_connection(db_path) as conn:
        cur = conn.execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,))
        row = cur.fetchone()
        return _row_to_full(row) if row else None


def upsert(
    *,
    description: str,
    plan: Dict[str, Any],
    cells: List[Dict[str, Any]],
    attached_files: List[Dict[str, Any]],
    loaded_saved_workflow_id: Optional[str] = None,
    user_id: Optional[str] = None,
    paradigm_tools_hash: Optional[str] = None,
    name: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Insert a new saved workflow, or refresh-timestamp an existing one.

    Behavior:
    - If ``loaded_saved_workflow_id`` matches an existing row whose description
      equals the incoming description → bump ``last_run_at`` + ``updated_at``
      only. The stored ``plan_json`` / ``cells_json`` / ``attached_files_json``
      are **preserved as-is**: the saved snapshot is what the user originally
      committed to, not a rolling latest. A regenerated plan from the in-memory
      executor is intentionally discarded here so re-running doesn't quietly
      mutate the saved code. Proper cell-code rehydration is the subject of
      MR #5 (hydrate endpoint); until that ships, the saved snapshot is
      effectively the first successful run.
    - Otherwise (no loaded id, missing row, or edited description) → insert a
      fresh row with a new UUID. ``parent_id`` is set to the loaded id when
      forking on description change so future versioning UIs can show lineage.

    Single-statement UPDATE / INSERT keeps the operation atomic under SQLite's
    writer lock, avoiding the read-modify-write race that the pre-merge review
    flagged.

    Raises ``PayloadTooLargeError`` if size caps are exceeded.

    Returns the resulting summary dict.
    """
    plan_json = json.dumps(plan, default=str)
    cells_json = json.dumps(cells, default=str)
    attached_files_json = json.dumps(attached_files, default=str)
    _validate_sizes(description, plan_json, cells_json)
    now = _now_iso()

    with get_connection(db_path) as conn:
        # Refresh path: atomic UPDATE keyed on (id, description) so a description
        # edit naturally falls through to insert a fork — no separate read.
        if loaded_saved_workflow_id:
            cur = conn.execute(
                "UPDATE workflows SET last_run_at = ?, updated_at = ? "
                "WHERE id = ? AND description = ?",
                (now, now, loaded_saved_workflow_id, description),
            )
            if cur.rowcount > 0:
                cur = conn.execute(
                    "SELECT id, name, description, last_run_at, updated_at "
                    "FROM workflows WHERE id = ?",
                    (loaded_saved_workflow_id,),
                )
                return _row_to_summary(cur.fetchone())

        # Fork / fresh insert.
        new_id = str(uuid.uuid4())
        # Prefer caller-supplied name (e.g. the planner's LLM-generated title).
        # Fall back to a description-truncation only when nothing was supplied.
        provided_name = (name or "").strip() if name else ""
        insert_name = (
            provided_name[:_NAME_MAX_LEN] if provided_name else derive_name(description)
        )
        # parent_id links a forked row back to the loaded ancestor when description
        # diverges. Null on a truly fresh workflow. Not surfaced in the summary
        # response yet — reserved for the versioning UI in MR #6.
        parent_id = loaded_saved_workflow_id
        conn.execute(
            "INSERT INTO workflows "
            "(id, user_id, name, description, plan_json, cells_json, "
            " attached_files_json, last_run_at, created_at, updated_at, "
            " schema_version, parent_id, version, paradigm_tools_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id,
                user_id,
                insert_name,
                description,
                plan_json,
                cells_json,
                attached_files_json,
                now,
                now,
                now,
                CURRENT_SCHEMA_VERSION,
                parent_id,
                1,
                paradigm_tools_hash,
            ),
        )
        cur = conn.execute(
            "SELECT id, name, description, last_run_at, updated_at "
            "FROM workflows WHERE id = ?",
            (new_id,),
        )
        return _row_to_summary(cur.fetchone())


def rename(workflow_id: str, new_name: str, db_path: Optional[Path] = None) -> bool:
    """Rename a saved workflow. Returns True if the row existed."""
    name = (new_name or "").strip()
    if not name:
        raise ValueError("name must be non-empty")
    if len(name) > 200:
        name = name[:200]
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE workflows SET name = ?, updated_at = ? WHERE id = ?",
            (name, _now_iso(), workflow_id),
        )
        return cur.rowcount > 0


def delete(workflow_id: str, db_path: Optional[Path] = None) -> bool:
    """Hard-delete a saved workflow. Returns True if the row existed."""
    with get_connection(db_path) as conn:
        cur = conn.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
        return cur.rowcount > 0


def update_hydrated_at(
    workflow_id: str,
    db_path: Optional[Path] = None,
) -> bool:
    """Best-effort: stamp ``hydrated_at`` on the saved row to mark a successful
    hydrate. Returns True if the row existed.

    Intentionally does **not** touch ``updated_at`` so a hydrate doesn't reorder
    the saved-workflows list — hydrate is read-mostly state, not edit state.
    """
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE workflows SET hydrated_at = ? WHERE id = ?",
            (_now_iso(), workflow_id),
        )
        return cur.rowcount > 0
