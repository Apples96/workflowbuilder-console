"""Baseline roundtrip: upload → create → execute → fetch plan.

Reuses helpers from ``tests/eval/runner.py`` verbatim — this module is a
thin orchestrator that captures the workflow_id, plan, file_ids, and
user_input the other roundtrips need to replay.
"""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from tests.eval.runner import (
    create_workflow,
    execute_workflow,
    extract_document_paths,
    extract_output_example,
    extract_workflow_description,
    get_workflow_plan,
    upload_documents,
)

from .report import make_roundtrip_entry

logger = logging.getLogger(__name__)


async def run_baseline(
    client: httpx.AsyncClient,
    base_url: str,
    test_config: Dict[str, Any],
) -> Tuple[Dict[str, Any], Optional[str], Optional[Dict[str, Any]], List[int], str]:
    """Drive a full baseline run.

    Returns ``(roundtrip_entry, workflow_id, plan, file_ids, user_input)``
    so downstream roundtrips can hydrate / redeploy / dockerize the same
    workflow without re-uploading the same documents.
    """
    name = test_config["name"]
    workflow_file = test_config["workflow_file"]
    doc_overrides = test_config.get("documents", [])
    user_input = test_config.get("user_input", "Execute workflow")

    start = time.time()
    details: Dict[str, Any] = {}
    workflow_id: Optional[str] = None
    plan: Optional[Dict[str, Any]] = None
    file_ids: List[int] = []

    try:
        description = extract_workflow_description(workflow_file)
        output_example = test_config.get("output_example") or extract_output_example(
            workflow_file
        )
        doc_paths = doc_overrides or extract_document_paths(workflow_file)
        logger.info("[baseline:%s] uploading %d doc(s)", name, len(doc_paths))
        file_ids = await upload_documents(
            client, base_url, doc_paths, "tests/e2e-workflows"
        )

        logger.info("[baseline:%s] creating workflow", name)
        workflow_id = await create_workflow(
            client, base_url, description, file_ids, output_example=output_example
        )

        logger.info("[baseline:%s] executing workflow %s", name, workflow_id)
        await execute_workflow(client, base_url, workflow_id, file_ids)

        plan = await get_workflow_plan(client, base_url, workflow_id)

        cells = plan.get("cells", []) if plan else []
        all_done = bool(cells) and all(c.get("status") == "completed" for c in cells)
        details = {
            "workflow_id": workflow_id,
            "file_ids": file_ids,
            "cell_count": len(cells),
            "cells_completed": sum(1 for c in cells if c.get("status") == "completed"),
        }

        elapsed = time.time() - start
        if all_done:
            entry = make_roundtrip_entry("baseline", "passed", elapsed, None, details)
        else:
            failed = [
                c.get("name", "?") for c in cells if c.get("status") != "completed"
            ]
            entry = make_roundtrip_entry(
                "baseline",
                "failed",
                elapsed,
                "non-completed cells: {}".format(", ".join(failed)),
                details,
            )
        return entry, workflow_id, plan, file_ids, user_input

    except Exception as e:
        elapsed = time.time() - start
        details["workflow_id"] = workflow_id
        details["file_ids"] = file_ids
        entry = make_roundtrip_entry("baseline", "error", elapsed, str(e), details)
        return entry, workflow_id, plan, file_ids, user_input
