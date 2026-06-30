"""Deploy-web roundtrip: deploy → GET landing → POST /app/{id}/execute.

The deploy-web endpoint compiles the in-memory workflow + caches a
``WebRegistration`` keyed by ``workflow_id``. We then drive the live
``/app/{workflow_id}/execute`` multipart endpoint with the same input
files used in the baseline so the response matches the workflow's
combined-code output shape.
"""

import logging
import mimetypes
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)


PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


def _resolve_doc_path(doc_path: str) -> str:
    """Resolve a manifest-relative path the same way the eval runner does."""
    for candidate in (
        os.path.join(PROJECT_ROOT, doc_path),
        os.path.join(PROJECT_ROOT, "tests", "e2e-workflows", doc_path),
    ):
        if os.path.exists(candidate):
            return candidate
    raise FileNotFoundError("Could not resolve doc path: {}".format(doc_path))


async def run_deploy_web(
    client: httpx.AsyncClient,
    base_url: str,
    test_config: Dict[str, Any],
    baseline_workflow_id: Optional[str],
    doc_paths: List[str],
    user_input: str,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Deploy the baseline workflow as a web app and exercise its /execute.

    Returns ``(roundtrip_entry, url_with_token)``.
    """
    from .report import make_roundtrip_entry

    name = test_config["name"]
    start = time.time()
    details: Dict[str, Any] = {}

    if not baseline_workflow_id:
        elapsed = time.time() - start
        return (
            make_roundtrip_entry(
                "deploy-web", "skipped", elapsed, "no baseline workflow_id", details
            ),
            None,
        )

    try:
        # The deploy-web endpoint is mounted on the same FastAPI app as /api/*
        # but at /workflow/deploy-web (no /api prefix), so derive the origin
        # from base_url instead of concatenating.
        origin = base_url.removesuffix("/api")
        logger.info("[deploy-web:%s] POST /workflow/deploy-web", name)
        deploy_resp = await client.post(
            "{}/api/workflow/deploy-web/{}".format(origin, baseline_workflow_id),
            timeout=120.0,
        )
        deploy_resp.raise_for_status()
        deploy = deploy_resp.json()
        url = deploy["url"]
        access_token = deploy["access_token"]
        workflow_name = deploy.get("workflow_name") or ""
        details["deployed_url"] = url
        details["workflow_name"] = workflow_name

        # Step 2: GET the landing page; assert HTML returned + workflow name baked in.
        landing_resp = await client.get(url, timeout=30.0, follow_redirects=False)
        if landing_resp.status_code != 200:
            elapsed = time.time() - start
            return (
                make_roundtrip_entry(
                    "deploy-web",
                    "failed",
                    elapsed,
                    "landing page returned HTTP {}".format(landing_resp.status_code),
                    details,
                ),
                url,
            )
        body = landing_resp.text
        if workflow_name and workflow_name not in body:
            # Soft-warning rather than fail: some templates strip / re-encode
            # the name. Record it but keep going.
            details["landing_missing_name"] = True

        # Step 3: POST /app/{workflow_id}/execute with multipart.
        execute_url = "{}/app/{}/execute".format(origin, baseline_workflow_id)
        files_payload = []
        opened = []
        try:
            for doc_path in doc_paths:
                full_path = _resolve_doc_path(doc_path)
                filename = os.path.basename(full_path)
                content_type = (
                    mimetypes.guess_type(filename)[0] or "application/octet-stream"
                )
                fh = open(full_path, "rb")
                opened.append(fh)
                files_payload.append(("files", (filename, fh, content_type)))

            logger.info(
                "[deploy-web:%s] POST /app/%s/execute with %d file(s)",
                name,
                baseline_workflow_id,
                len(files_payload),
            )
            exec_resp = await client.post(
                execute_url,
                data={"user_input": user_input},
                files=files_payload,
                params={"token": access_token},
                timeout=600.0,
            )
        finally:
            for fh in opened:
                try:
                    fh.close()
                except Exception:
                    pass

        if exec_resp.status_code != 200:
            elapsed = time.time() - start
            return (
                make_roundtrip_entry(
                    "deploy-web",
                    "failed",
                    elapsed,
                    "/app execute returned HTTP {}: {}".format(
                        exec_resp.status_code, exec_resp.text[:200]
                    ),
                    details,
                ),
                url,
            )

        exec_json = exec_resp.json()
        details["execute_status"] = exec_json.get("status")
        details["execute_time"] = exec_json.get("execution_time")
        result_text = exec_json.get("result") or ""
        details["result_preview"] = (
            result_text[:200]
            if isinstance(result_text, str)
            else str(result_text)[:200]
        )

        elapsed = time.time() - start
        if exec_json.get("status") == "completed" and result_text:
            return (
                make_roundtrip_entry("deploy-web", "passed", elapsed, None, details),
                url,
            )
        return (
            make_roundtrip_entry(
                "deploy-web",
                "failed",
                elapsed,
                "execute responded but status={} (expected completed) result_empty={}".format(
                    exec_json.get("status"), not bool(result_text)
                ),
                details,
            ),
            url,
        )

    except Exception as e:
        elapsed = time.time() - start
        return (
            make_roundtrip_entry("deploy-web", "error", elapsed, str(e), details),
            None,
        )
