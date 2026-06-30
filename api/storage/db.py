"""SQLite connection helper + schema migration for saved workflows.

Single-file SQLite DB at ``api/data/workflows.db`` (path overridable via
``WORKFLOWS_DB_PATH`` for tests). Schema is one table; migrations are
``CREATE TABLE IF NOT EXISTS`` plus per-column ``ALTER TABLE ADD COLUMN`` guarded
by ``PRAGMA table_info`` so existing dev DBs upgrade in-place.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

# Default DB lives under api/data/. Tests override via WORKFLOWS_DB_PATH so they
# don't pollute the dev DB. The api/data directory is gitignored.
_DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "workflows.db"

# Bump when the saved-row JSON shape (plan/cells layout) changes in a way that
# requires hydrate-time migration. MR #5 will gate hydrate on this matching.
CURRENT_SCHEMA_VERSION = 1

_BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
  id              TEXT PRIMARY KEY,
  user_id         TEXT,
  name            TEXT NOT NULL,
  description     TEXT NOT NULL,
  plan_json       TEXT NOT NULL,
  cells_json      TEXT NOT NULL,
  attached_files_json TEXT NOT NULL,
  last_run_at     TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflows_updated_at ON workflows(updated_at DESC);
"""

# Columns added after the initial schema. Each entry is (column_name, ddl_fragment).
# ALTER TABLE ADD COLUMN is idempotent per column once we filter via PRAGMA table_info.
_NEW_COLUMNS = [
    ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
    ("parent_id", "TEXT"),
    ("version", "INTEGER NOT NULL DEFAULT 1"),
]

# MR #5 — hydrate endpoint.
# paradigm_tools_hash: snapshot of the Paradigm tool set (names + shapes) at save
# time, used to detect SDK drift on hydrate. Nullable so legacy rows hydrate with
# only a warning. hydrated_at: best-effort analytics for re-run frequency.
_NEW_COLUMNS_MR5 = [
    ("paradigm_tools_hash", "TEXT"),
    ("hydrated_at", "TEXT"),
]

# Concurrent autosaves can come from /execute-stream and /execute-with-evaluation
# at once. WAL mode + a busy timeout lets both proceed without "database is locked"
# spam. The lock here only guards init so two startup paths don't fight on the
# first table create.
_init_lock = threading.Lock()
# 5s — long enough to absorb a concurrent autosave write, short enough that a
# truly stuck DB surfaces an error to the caller rather than hanging.
_BUSY_TIMEOUT_MS = 5000


def get_db_path() -> Path:
    """Return the path to the SQLite DB, honoring the WORKFLOWS_DB_PATH override."""
    override = os.environ.get("WORKFLOWS_DB_PATH")
    return Path(override) if override else _DEFAULT_DB_PATH


def _ensure_parent_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _configure_connection(conn: sqlite3.Connection) -> None:
    """Apply per-connection PRAGMAs. WAL is a database-level setting but is safe
    to set on every connection (no-op when already enabled)."""
    conn.row_factory = sqlite3.Row
    # WAL + busy_timeout: concurrent reader/writer support + short retry window.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys=ON")


@contextmanager
def get_connection(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Yield a sqlite3 connection with PRAGMAs applied; commit/rollback on exit."""
    path = db_path or get_db_path()
    _ensure_parent_dir(path)
    # timeout= is the Python-side wait before raising OperationalError; matches
    # the busy_timeout PRAGMA so the two don't fight.
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_MS / 1000)
    _configure_connection(conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _existing_columns(conn: sqlite3.Connection) -> set:
    cur = conn.execute("PRAGMA table_info(workflows)")
    return {row["name"] for row in cur.fetchall()}


def init_db(db_path: Optional[Path] = None) -> None:
    """Create the workflows table + index if missing, then add any new columns
    introduced after initial release. Safe to call repeatedly."""
    with _init_lock, get_connection(db_path) as conn:
        conn.executescript(_BASE_SCHEMA)
        present = _existing_columns(conn)
        for col_name, ddl in _NEW_COLUMNS + _NEW_COLUMNS_MR5:
            if col_name not in present:
                conn.execute(f"ALTER TABLE workflows ADD COLUMN {col_name} {ddl}")
