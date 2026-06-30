"""Local fixture storage: keep a copy of every uploaded file so workflow
packages can ship the user's original input examples.

When the user uploads a file via ``POST /api/files/upload`` we forward the bytes
to Paradigm and only get back a numeric ``file_id``. Paradigm becomes the
canonical store, but the bytes themselves never round-trip back through this
service — which means the ``WorkflowPackageGenerator`` has no way to embed the
original PDF/Doc/etc. into a downloadable ZIP.

This helper closes that gap: at upload time we tee the bytes to a local
``data/fixtures/`` directory keyed by ``file_id``. At ZIP time the package
generator looks up the file by id and bundles it under ``fixtures/`` so the
shipped package is fully self-contained for an external optimizer that wants to
re-run the workflow against the same inputs.

Failures are non-fatal — if disk is full, the runtime is read-only, or the file
exceeds the size cap, we log and skip. The optimizer can fall back to fetching
the file from Paradigm via the persisted ``file_id``.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Cap matches the upload endpoint's 200MB limit but defaults conservatively so
# a few large fixtures don't blow up disk during routine local use.
_MAX_FIXTURE_BYTES = 50 * 1024 * 1024  # 50MB

# Layout: {repo_root}/data/fixtures/{file_id}/{sanitized_filename}
# One subdirectory per file_id keeps the original filename verbatim while
# avoiding collisions across uploads with the same name.
_FIXTURE_ROOT_ENV = "FIXTURE_ROOT"


def _fixture_root() -> Path:
    """Resolve where fixtures live on disk.

    Defaults to ``<repo>/data/fixtures``, overridable via ``FIXTURE_ROOT`` env
    var so deployments can pin it to a writable volume.
    """
    override = os.environ.get(_FIXTURE_ROOT_ENV)
    if override:
        return Path(override)
    # api/workflow/fixtures.py -> walk up to repo root.
    return Path(__file__).resolve().parents[2] / "data" / "fixtures"


_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_filename(name: str) -> str:
    """Strip path separators and odd characters; cap length so we never blow past 255."""
    base = os.path.basename(name or "fixture")
    safe = _FILENAME_SAFE.sub("_", base).strip("._") or "fixture"
    return safe[:200]


def save_fixture(file_id: int, filename: str, content: bytes) -> Optional[Path]:
    """Tee an uploaded file's bytes to local disk for later packaging.

    Returns the path on success, ``None`` when skipped (size cap, IO failure,
    or read-only environment). Never raises — fixture capture must not break
    the user's upload flow.
    """
    if not isinstance(content, (bytes, bytearray)):
        logger.warning("save_fixture: refusing non-bytes content for file_id=%s", file_id)
        return None
    if len(content) > _MAX_FIXTURE_BYTES:
        logger.info(
            "save_fixture: skipping file_id=%s (%d bytes > %d cap); "
            "optimizer will need to re-fetch from Paradigm",
            file_id, len(content), _MAX_FIXTURE_BYTES,
        )
        return None

    safe_name = _sanitize_filename(filename)
    target_dir = _fixture_root() / str(file_id)
    target_path = target_dir / safe_name
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        # Each file_id holds exactly one fixture. Drop any prior file under
        # this id before writing — keeps find_fixture's "first child" lookup
        # deterministic when the same id is re-used with a different filename.
        for existing in target_dir.iterdir():
            if existing.is_file() and existing != target_path:
                try:
                    existing.unlink()
                except OSError:
                    pass
        target_path.write_bytes(content)
        logger.info("save_fixture: stored file_id=%s at %s (%d bytes)",
                    file_id, target_path, len(content))
        return target_path
    except OSError as exc:
        logger.warning("save_fixture: failed for file_id=%s (%s)", file_id, exc)
        return None


def find_fixture(file_id: int) -> Optional[Path]:
    """Locate the local copy of an uploaded file by id, if one was saved."""
    target_dir = _fixture_root() / str(file_id)
    if not target_dir.is_dir():
        return None
    # Each fixture id has exactly one file; pick the first regular file.
    for child in target_dir.iterdir():
        if child.is_file():
            return child
    return None
