"""End-to-end exporter: saved-workflow row -> ready-to-deploy ``.tar.gz``.

The flow:

  1. Resolve the saved workflow row from ``api/storage/saved_workflows``.
  2. Combine its plan + cells into a single ``combined.py`` source via
     the existing combiner.
  3. Derive the export context (slug, expected input slots, admin
     email default).
  4. Render the on-disk template (``deployed-app-template/``) into a
     temp dir.
  5. Vendor ``combined.py`` and ``paradigm_client.py`` into
     ``workflow_package/`` with the relative-import rewrite.
  6. Tar+gzip the temp dir.
  7. Return ``(filename, BytesIO)`` for the FastAPI route to stream.

This module owns the policy decisions; the dirty file work lives in
``templater.py`` and ``vendoring.py``. Splitting them keeps the
unit-test surface small.
"""

from __future__ import annotations

import io
import re
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..workflow.cell.combiner import combine_workflow_cells
from ..workflow.models import WorkflowPlan
from .templater import assert_no_unrendered_placeholders, render_template_tree
from .vendoring import write_reporting_package, write_workflow_package

# Default location of the on-disk template inside the workflowbuilder repo.
# Resolved relative to this file so the exporter works regardless of cwd.
DEFAULT_TEMPLATE_ROOT = (
    Path(__file__).resolve().parent.parent.parent / "deployed-app-template"
)


@dataclass
class ExportContext:
    """Substitution variables passed into every ``.j2`` file.

    Resolved from the saved-workflow row by :func:`derive_export_context`.
    Centralised here so the templater never has to peek at the workflow
    domain models — everything it needs comes through this dataclass.
    """

    workflow_name: str
    workflow_slug: str
    expected_input_files: List[Dict[str, Any]] = field(default_factory=list)
    output_rendering_hint: str = ""
    default_admin_email: str = "admin@example.com"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "workflow_name": self.workflow_name,
            "workflow_slug": self.workflow_slug,
            "expected_input_files": self.expected_input_files,
            "output_rendering_hint": self.output_rendering_hint,
            "default_admin_email": self.default_admin_email,
        }


def _slugify(name: str) -> str:
    """Best-effort slug for use in directory names, DB names, etc.

    Mirrors the rule used elsewhere in the builder (executable.py) so a
    deployed app and its in-process gateway share the same identity
    string. Capped at 50 chars — Postgres database names have a 63-char
    limit and we still need room for ``_db`` suffix etc.
    """
    s = (name or "workflow").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:50] or "workflow"


def _derive_input_slots(
    attached_files: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Translate the saved workflow's attached_files into upload-form slots.

    The saved row stores a ``[{"name": ..., "id": ...}, ...]`` list; the
    Django form needs ``[{"slot_name", "label", "required"}, ...]``. We
    synthesise stable slot names (``file_1``, ``file_2``, …) when the
    saved name is missing, and use the human-readable filename as the
    label.

    Best-effort: a future enhancement will let the engineer name the
    slots explicitly in the builder UI; until then deriving from the
    attachment list is the right default.
    """
    slots: List[Dict[str, Any]] = []
    for idx, raw in enumerate(attached_files or [], start=1):
        if not isinstance(raw, dict):
            continue
        label = (
            raw.get("name")
            or raw.get("filename")
            or raw.get("title")
            or f"Input file {idx}"
        )
        # Slot name has to be a valid Python identifier (it becomes a
        # form field attribute) and a clean URL component.
        slot_base = _slugify(label).replace("-", "_") or f"file_{idx}"
        if slot_base[0].isdigit():
            slot_base = f"f_{slot_base}"
        slots.append(
            {
                "slot_name": slot_base[:60],
                "label": label,
                "required": True,
            }
        )
    return slots


def derive_export_context(
    saved_workflow: Dict[str, Any],
    *,
    default_admin_email: Optional[str] = None,
) -> ExportContext:
    """Build the ExportContext from a saved-workflow record.

    ``saved_workflow`` is the dict returned by
    ``api.storage.saved_workflows.get(...)`` — the canonical shape with
    keys ``id``, ``name``, ``description``, ``plan``, ``cells``,
    ``attached_files``, etc.
    """
    name = saved_workflow.get("name") or "Workflow"
    slug = _slugify(name)

    return ExportContext(
        workflow_name=name,
        workflow_slug=slug,
        expected_input_files=_derive_input_slots(
            saved_workflow.get("attached_files") or []
        ),
        output_rendering_hint="json",
        default_admin_email=default_admin_email or "admin@example.com",
    )


def _build_combined_code(saved_workflow: Dict[str, Any]) -> str:
    """Reproduce the combiner output from a saved-workflow row.

    Mirrors what ``executable.build_combined_code`` does for the
    in-process gateways, but takes the saved-workflow dict (not the
    in-memory executor) as input so the exporter doesn't depend on a
    workflow being currently loaded into the builder's runtime.
    """
    plan_dict = saved_workflow.get("plan") or {}
    cells = saved_workflow.get("cells") or []
    if cells and "cells" not in plan_dict:
        plan_dict = {**plan_dict, "cells": cells}

    plan = WorkflowPlan.from_dict(plan_dict)
    if not plan.cells:
        raise ValueError(
            "Saved workflow has no cells. Run the workflow at least once "
            "before exporting a deployed app."
        )
    if not all(c.generated_code for c in plan.cells):
        raise ValueError(
            "Saved workflow cells have no generated code. Re-run the "
            "workflow in the builder before exporting."
        )

    return combine_workflow_cells(
        plan=plan,
        workflow_description=saved_workflow.get("description") or "",
    )


def _make_tarball(source_root: Path, arcname: str) -> io.BytesIO:
    """Tar+gzip the rendered tree into an in-memory buffer.

    ``arcname`` is the top-level directory inside the archive — the
    user runs ``tar xzf foo.tar.gz`` and gets ``arcname/...`` rather
    than a tempdir-shaped path.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(str(source_root), arcname=arcname)
    buf.seek(0)
    return buf


def build_deployed_app_tarball(
    saved_workflow: Dict[str, Any],
    *,
    template_root: Path = DEFAULT_TEMPLATE_ROOT,
    default_admin_email: Optional[str] = None,
) -> tuple[str, io.BytesIO]:
    """Top-level entrypoint. Returns ``(suggested_filename, buffer)``.

    No mutation of the saved workflow row, no caching, no side effects
    beyond the temp dir which is cleaned up before this returns.
    """
    if not template_root.exists():
        raise FileNotFoundError(
            f"deployed-app-template/ not found at {template_root}. "
            "Did you run the exporter from a stale checkout?"
        )

    ctx = derive_export_context(
        saved_workflow,
        default_admin_email=default_admin_email,
    )
    combined_code = _build_combined_code(saved_workflow)

    with tempfile.TemporaryDirectory(prefix="deploy-export-") as td:
        out = Path(td) / ctx.workflow_slug
        render_template_tree(template_root, out, ctx.as_dict())
        write_workflow_package(out, combined_code)
        write_reporting_package(out)
        assert_no_unrendered_placeholders(out)

        # arcname = same as the directory the user untars into.
        # filename pattern is parallel to /workflow/generate-package.
        short = (saved_workflow.get("id") or "")[:8] or "export"
        filename = f"deployed-app-{ctx.workflow_slug}-{short}.tar.gz"
        buf = _make_tarball(out, ctx.workflow_slug)

    return filename, buf
