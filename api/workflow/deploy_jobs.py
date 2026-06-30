"""
Run-and-deploy job state
========================

Lightweight state store for the ``POST /api/workflows/{id}/run-and-deploy``
fire-and-forget trigger. The endpoint returns 202 immediately and an external
poller hits ``GET /api/workflows/{id}/deploy-status`` until the job reaches a
terminal state.

Storage mirrors ``mcp_gateway`` / ``web_gateway``: an in-memory dict for the
hot path plus an optional Redis mirror so multi-worker uvicorn setups share
progress across processes. State is not expected to survive a WB restart —
external callers must re-trigger after a redeploy.
"""

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Literal, Optional

from .core.executor import redis_client

logger = logging.getLogger(__name__)

_JOB_KEY_PREFIX = "deploy_job:"
_JOB_TTL_SECONDS = 6 * 3600  # 6h — generous upper bound for a deploy poll cycle

JobStatus = Literal["running", "completed", "failed"]


@dataclass
class DeployJob:
    """In-flight or completed run-and-deploy job.

    ``status`` is the single source of truth a poller should branch on:
    ``"running"`` is the only non-terminal state.
    """

    workflow_id: str
    status: JobStatus
    started_at: float
    user_input: str
    attached_file_ids: List[int] = field(default_factory=list)
    # SHA256 hex digest of the Paradigm API key used to trigger this job.
    # GET /deploy-status compares against this so the credentials returned on
    # completion (web_access_token, mcp_bearer_token) only flow back to the
    # caller that initiated the run. None on pre-auth-gate jobs in storage.
    api_key_hash: Optional[str] = None
    completed_at: Optional[float] = None
    error: Optional[str] = None
    cells_completed: int = 0
    total_cells: int = 0
    last_event_type: Optional[str] = None
    # Deploy results — populated only when status == "completed".
    web_url: Optional[str] = None
    web_url_no_token: Optional[str] = None
    web_access_token: Optional[str] = None
    web_workflow_name: Optional[str] = None
    web_workflow_description: Optional[str] = None
    mcp_url: Optional[str] = None
    mcp_bearer_token: Optional[str] = None
    mcp_tool_name: Optional[str] = None
    # ------------------------------------------------------------------
    # /workflows/build pipeline fields (additive — /run-and-deploy callers
    # leave these at defaults).
    # ------------------------------------------------------------------
    phase: str = "running"
    enhancement_questions: List[str] = field(default_factory=list)
    enhancement_warnings: List[str] = field(default_factory=list)
    files_uploaded: int = 0
    files_total: int = 0
    plan_total_cells: int = 0


class DeployJobStore:
    """In-process + optionally Redis-backed store of deploy jobs."""

    def __init__(self) -> None:
        self._jobs: Dict[str, DeployJob] = {}

    def get(self, workflow_id: str) -> Optional[DeployJob]:
        cached = self._jobs.get(workflow_id)
        if cached:
            return cached
        if redis_client:
            raw = redis_client.get(_JOB_KEY_PREFIX + workflow_id)
            if raw:
                try:
                    data = (
                        json.loads(raw)
                        if isinstance(raw, str)
                        else json.loads(raw.decode())
                    )
                    job = DeployJob(**data)
                    self._jobs[workflow_id] = job
                    return job
                except Exception as e:
                    logger.warning(
                        "Failed to decode deploy job for %s: %s", workflow_id, e
                    )
        return None

    def save(self, job: DeployJob) -> None:
        self._jobs[job.workflow_id] = job
        if redis_client:
            try:
                redis_client.setex(
                    _JOB_KEY_PREFIX + job.workflow_id,
                    _JOB_TTL_SECONDS,
                    json.dumps(asdict(job)),
                )
            except Exception as e:
                logger.warning("Failed to persist deploy job to Redis: %s", e)


# Module-level singleton consumed by the FastAPI routes.
deploy_job_store = DeployJobStore()
