"""Unit tests for the run-and-deploy job state store.

``DeployJobStore`` is the persistence backbone of the
``POST /api/workflows/{id}/run-and-deploy`` fire-and-forget trigger. The
external poller's contract depends on it returning the *latest* observed
state across processes, so the round-trip and Redis-fallback paths must be
exercised independently of the FastAPI route.

The tests cover three things the live endpoint cannot:
  - in-memory round-trip (no Redis configured)
  - Redis fallback when the in-memory cache is cold (mimics multi-worker uvicorn)
  - graceful handling of a corrupt Redis payload (decode failure must not
    raise — otherwise a single bad write would brick polling for that workflow)
"""

import json
from dataclasses import asdict

import pytest

from api.workflow import deploy_jobs as deploy_jobs_module
from api.workflow.deploy_jobs import DeployJob, DeployJobStore

pytestmark = pytest.mark.unit


def _make_job(workflow_id: str = "wf-1", status: str = "running") -> DeployJob:
    return DeployJob(
        workflow_id=workflow_id,
        status=status,
        started_at=1_700_000_000.0,
        user_input="extract foo",
        attached_file_ids=[123, 456],
        total_cells=3,
    )


# ---------------------------------------------------------------------------
# In-memory round-trip — the hot path when Redis is unset
# ---------------------------------------------------------------------------


def test_in_memory_save_then_get_returns_same_job(monkeypatch):
    """Without Redis, save() and get() must round-trip the dataclass intact.

    Regression guard: an empty store must return None (not blow up), and a
    saved job must come back exactly as written so the deploy-status poller
    sees stable URLs/tokens once the job completes.
    """
    monkeypatch.setattr(deploy_jobs_module, "redis_client", None)
    store = DeployJobStore()

    assert store.get("wf-1") is None

    job = _make_job()
    store.save(job)

    retrieved = store.get("wf-1")
    assert retrieved is not None
    assert retrieved.workflow_id == "wf-1"
    assert retrieved.status == "running"
    assert retrieved.attached_file_ids == [123, 456]
    assert retrieved.total_cells == 3


def test_in_memory_save_is_overwrite(monkeypatch):
    """A second save() with the same workflow_id must replace the prior job.

    The background task transitions a single job through running → completed
    by repeatedly calling save(); if save() appended instead of overwriting,
    polling would race between old and new state.
    """
    monkeypatch.setattr(deploy_jobs_module, "redis_client", None)
    store = DeployJobStore()

    store.save(_make_job(status="running"))

    finished = _make_job(status="completed")
    finished.completed_at = 1_700_000_010.0
    finished.web_url = "http://x/app/wf-1/?token=abc"
    finished.mcp_url = "http://x/mcp/wf-1"
    store.save(finished)

    retrieved = store.get("wf-1")
    assert retrieved is not None
    assert retrieved.status == "completed"
    assert retrieved.completed_at == 1_700_000_010.0
    assert retrieved.web_url == "http://x/app/wf-1/?token=abc"


# ---------------------------------------------------------------------------
# Redis fallback — the multi-worker uvicorn / serverless path
# ---------------------------------------------------------------------------


class _FakeRedis:
    """Minimum surface used by DeployJobStore.

    ``setex(key, ttl, value)`` and ``get(key)`` only. TTL is intentionally
    ignored — the in-memory store has no TTL of its own, so the test
    asserts the JSON payload, not the eviction semantics (which Upstash
    handles, not us).
    """

    def __init__(self) -> None:
        self._kv: dict[str, str] = {}

    def setex(self, key: str, _ttl: int, value: str) -> None:
        self._kv[key] = value

    def get(self, key: str):
        return self._kv.get(key)


def test_get_falls_back_to_redis_when_in_memory_is_cold(monkeypatch):
    """A new worker process must reconstruct the job from Redis on first read.

    Reason this matters: each uvicorn worker has its own ``DeployJobStore``
    instance with an empty ``_jobs`` dict. Polls landing on a worker that
    didn't handle the original POST would 404 the user if the Redis fallback
    didn't fire.
    """
    fake = _FakeRedis()
    job = _make_job()
    fake.setex("deploy_job:wf-1", 3600, json.dumps(asdict(job)))

    monkeypatch.setattr(deploy_jobs_module, "redis_client", fake)
    store = DeployJobStore()  # cold cache

    retrieved = store.get("wf-1")
    assert retrieved is not None
    assert retrieved.workflow_id == "wf-1"
    assert retrieved.attached_file_ids == [123, 456]
    # Second call should now hit the in-memory cache populated by the first
    # call — same identity is the cheap way to assert no double Redis read.
    assert store.get("wf-1") is retrieved


def test_save_mirrors_to_redis_as_json(monkeypatch):
    """save() must persist a JSON-decodable mirror so cross-process reads work.

    If the value Redis sees isn't a JSON object matching the dataclass schema,
    the fallback test above would silently fail open (the load path catches
    decode errors and returns None) — so we assert the wire shape directly.
    """
    fake = _FakeRedis()
    monkeypatch.setattr(deploy_jobs_module, "redis_client", fake)
    store = DeployJobStore()

    store.save(_make_job(workflow_id="wf-42"))

    raw = fake.get("deploy_job:wf-42")
    assert raw is not None
    decoded = json.loads(raw)
    assert decoded["workflow_id"] == "wf-42"
    assert decoded["status"] == "running"
    assert decoded["attached_file_ids"] == [123, 456]
    # The full dataclass must round-trip through ``DeployJob(**decoded)``;
    # the reload path depends on that constructor accepting every field.
    DeployJob(**decoded)


def test_corrupt_redis_payload_returns_none_not_raises(monkeypatch, caplog):
    """A garbled Redis value must not poison the poller.

    Without this, a single bad write (truncated by a process kill, schema
    change, etc.) would propagate a JSON / TypeError to every subsequent
    /deploy-status call until the key TTL expired.
    """
    fake = _FakeRedis()
    fake._kv["deploy_job:wf-1"] = "{this is not json"

    monkeypatch.setattr(deploy_jobs_module, "redis_client", fake)
    store = DeployJobStore()

    assert store.get("wf-1") is None


def test_redis_save_failure_is_swallowed_not_raised(monkeypatch):
    """A Redis write failure must never break the in-memory hot path.

    Same shape as the existing gateway storage policy: Redis is a mirror,
    not a hard dependency. If setex blows up, the in-memory store still
    has the latest state for this worker.
    """

    class _ExplodingRedis(_FakeRedis):
        def setex(self, *_args, **_kwargs):
            raise RuntimeError("simulated upstash outage")

    monkeypatch.setattr(deploy_jobs_module, "redis_client", _ExplodingRedis())
    store = DeployJobStore()

    # Must not raise.
    store.save(_make_job())
    # And in-memory state must still be populated.
    retrieved = store.get("wf-1")
    assert retrieved is not None
    assert retrieved.status == "running"


# ---------------------------------------------------------------------------
# /workflows/build pipeline fields (additive — /run-and-deploy callers leave
# these at defaults)
# ---------------------------------------------------------------------------


def test_deploy_job_new_fields_default_values():
    """Additive fields default to non-None scalars so /deploy-status can serialize them
    without conditional logic, and existing /run-and-deploy jobs don't change shape.
    """
    job = DeployJob(
        workflow_id="wf-1",
        status="running",
        started_at=0.0,
        user_input="hi",
    )
    assert job.phase == "running"
    assert job.enhancement_questions == []
    assert job.enhancement_warnings == []
    assert job.files_uploaded == 0
    assert job.files_total == 0
    assert job.plan_total_cells == 0


def test_deploy_job_new_fields_roundtrip_through_asdict():
    """``deploy_job_store.save`` uses ``asdict`` then ``json.dumps`` to push to Redis;
    the new fields must survive that round-trip or the Redis mirror diverges from memory.
    """
    import json
    from dataclasses import asdict

    job = DeployJob(
        workflow_id="wf-1",
        status="running",
        started_at=0.0,
        user_input="hi",
        phase="planning",
        enhancement_questions=["who?"],
        enhancement_warnings=["watch out"],
        files_uploaded=2,
        files_total=3,
        plan_total_cells=5,
    )
    blob = json.dumps(asdict(job))
    restored = DeployJob(**json.loads(blob))
    assert restored.phase == "planning"
    assert restored.enhancement_questions == ["who?"]
    assert restored.enhancement_warnings == ["watch out"]
    assert restored.files_uploaded == 2
    assert restored.files_total == 3
    assert restored.plan_total_cells == 5
