"""Hydrate roundtrip: list saved → get saved → hydrate → re-execute.

Pre-condition: the baseline roundtrip ran with autosave enabled (i.e.
without ``X-Disable-Autosave: 1``) so the workflow is persisted in the
saved-workflows store. The hydrate endpoint refuses on schema/tools-hash
drift by default; we pass ``force=True`` because QA is checking the
mechanics, not the drift guard.
"""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from tests.eval.runner import execute_workflow, get_workflow_plan

from .report import make_roundtrip_entry

logger = logging.getLogger(__name__)


async def _find_saved_workflow(
    client: httpx.AsyncClient, base_url: str, workflow_description: str
) -> Optional[Dict[str, Any]]:
    """Locate the saved row that matches the baseline's description.

    Auto-save creates a new row on first run (no ``loaded_saved_workflow_id``),
    so the most-recent row whose ``description_preview`` matches a prefix of
    the baseline description is our candidate. The store returns newest-first.
    """
    resp = await client.get(
        "{}/saved-workflows".format(base_url), params={"limit": 50}, timeout=30.0
    )
    resp.raise_for_status()
    items = resp.json()
    needle = (workflow_description or "").strip()[:60]
    for item in items:
        preview = (item.get("description_preview") or "").strip()
        if preview and (
            preview.startswith(needle[:30]) or needle.startswith(preview[:30])
        ):
            return item
    # Fallback: just pick the newest row if any exists. The QA driver runs
    # tests sequentially, so the freshest row is almost certainly ours.
    return items[0] if items else None


async def run_hydrate(
    client: httpx.AsyncClient,
    base_url: str,
    test_config: Dict[str, Any],
    baseline_workflow_id: Optional[str],
    baseline_plan: Optional[Dict[str, Any]],
    baseline_file_ids: List[int],
    workflow_description: str,
) -> Tuple[Dict[str, Any], Optional[str], Optional[str]]:
    """Drive a hydrate-then-re-execute round.

    Returns ``(roundtrip_entry, saved_workflow_id, hydrated_workflow_id)`` so
    the docker leg can reuse the saved_workflow_id without re-querying.
    """
    name = test_config["name"]
    start = time.time()
    details: Dict[str, Any] = {}
    saved_id: Optional[str] = None
    new_workflow_id: Optional[str] = None

    if not baseline_workflow_id or not baseline_plan:
        elapsed = time.time() - start
        return (
            make_roundtrip_entry(
                "hydrate", "skipped", elapsed, "baseline did not complete", details
            ),
            None,
            None,
        )

    try:
        logger.info("[hydrate:%s] locating saved row", name)
        saved = await _find_saved_workflow(client, base_url, workflow_description)
        if not saved:
            elapsed = time.time() - start
            return (
                make_roundtrip_entry(
                    "hydrate",
                    "failed",
                    elapsed,
                    "no saved-workflow row found after baseline (autosave skipped?)",
                    details,
                ),
                None,
                None,
            )
        saved_id = saved["id"]
        details["saved_workflow_id"] = saved_id

        full_resp = await client.get(
            "{}/saved-workflows/{}".format(base_url, saved_id), timeout=30.0
        )
        full_resp.raise_for_status()
        full = full_resp.json()
        details["saved_cell_count"] = len(full.get("cells") or [])

        logger.info("[hydrate:%s] POST /hydrate (force=true)", name)
        hydrate_resp = await client.post(
            "{}/saved-workflows/{}/hydrate".format(base_url, saved_id),
            json={"attached_file_ids": baseline_file_ids, "force": True},
            timeout=60.0,
        )
        hydrate_resp.raise_for_status()
        h = hydrate_resp.json()
        new_workflow_id = h["workflow_id"]
        details["hydrated_workflow_id"] = new_workflow_id
        details["hydrate_warnings"] = [w.get("code") for w in (h.get("warnings") or [])]

        logger.info(
            "[hydrate:%s] executing hydrated workflow %s", name, new_workflow_id
        )
        await execute_workflow(client, base_url, new_workflow_id, baseline_file_ids)

        plan = await get_workflow_plan(client, base_url, new_workflow_id)
        cells = plan.get("cells", [])
        completed = sum(1 for c in cells if c.get("status") == "completed")
        details["cell_count"] = len(cells)
        details["cells_completed"] = completed

        elapsed = time.time() - start
        if cells and completed == len(cells):
            return (
                make_roundtrip_entry("hydrate", "passed", elapsed, None, details),
                saved_id,
                new_workflow_id,
            )
        failed = [c.get("name", "?") for c in cells if c.get("status") != "completed"]
        return (
            make_roundtrip_entry(
                "hydrate",
                "failed",
                elapsed,
                "non-completed cells after hydrate: {}".format(", ".join(failed)),
                details,
            ),
            saved_id,
            new_workflow_id,
        )

    except Exception as e:
        elapsed = time.time() - start
        return (
            make_roundtrip_entry("hydrate", "error", elapsed, str(e), details),
            saved_id,
            new_workflow_id,
        )
