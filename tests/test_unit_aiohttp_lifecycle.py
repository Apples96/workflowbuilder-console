"""Unit tests for aiohttp ClientSession lifecycle in the API surface.

Issue #28B: ParadigmClient holds an ``aiohttp.ClientSession`` and must have
``close()`` called when the caller is done. Several FastAPI endpoints under
``api/main.py`` create a per-request ``ParadigmClient`` and never close it,
which leaks one ``ClientSession`` (and its TCP connector) per request. On a
long-lived backend the leak compounds to fd exhaustion; in the 2026-05-14
eval sweep it produced dozens of ``Unclosed client session`` lines per run.

Each test patches ``api.main.ParadigmClient`` with a tracking double that
counts construction and close calls, then exercises the endpoint via
FastAPI's ``TestClient``. The contract is invariant: every constructed
client must have ``close()`` awaited exactly once, even when the underlying
call raises. The global ``paradigm_client`` singleton must also be closed
on FastAPI shutdown.
"""

from contextlib import contextmanager
from typing import Any, Iterator, List
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from api.main import app


class _TrackedParadigmClient:
    """Drop-in for ``ParadigmClient`` that records instantiations and closes.

    Stores a class-level registry so tests can assert ``len(instances) ==
    len(closed)`` after the endpoint returns. ``close`` is intentionally an
    ``async`` method so ``await client.close()`` from production code works
    unchanged.
    """

    instances: List["_TrackedParadigmClient"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.api_key = kwargs.get("api_key", args[0] if args else None)
        self.closed = False
        _TrackedParadigmClient.instances.append(self)

    async def close(self) -> None:
        self.closed = True

    # The endpoints below are the only methods exercised; each test stubs the
    # specific call it needs via ``AsyncMock`` patching on the instance.
    async def upload_file(self, *args: Any, **kwargs: Any) -> dict:
        return {
            "id": 1,
            "filename": kwargs.get("filename", "x"),
            "bytes": len(kwargs.get("file_content", b"") or b""),
            "status": "embedded",
        }

    async def get_file(self, *args: Any, **kwargs: Any) -> dict:
        return {
            "id": 1,
            "filename": "x",
            "status": "embedded",
            "created_at": 0,
            "purpose": "documents",
        }

    async def delete_file(self, *args: Any, **kwargs: Any) -> bool:
        return True

    async def get_file_chunks(self, *args: Any, **kwargs: Any) -> dict:
        return {"chunks": []}

    async def discover_all(self) -> dict:
        return {"agents": [], "tools_by_agent": {}}

    async def get_agent_tools(self, *args: Any, **kwargs: Any) -> dict:
        return {"native": [], "mcp_servers": []}


@contextmanager
def _track_paradigm_client() -> Iterator[type[_TrackedParadigmClient]]:
    """Patch ``api.main.ParadigmClient`` with the tracker for the duration."""
    _TrackedParadigmClient.instances = []
    with patch("api.main.ParadigmClient", _TrackedParadigmClient):
        yield _TrackedParadigmClient


def _assert_all_closed(tracker: type[_TrackedParadigmClient]) -> None:
    leaked = [c for c in tracker.instances if not c.closed]
    assert not leaked, (
        "Leaked ParadigmClient instances: {} (created {}, closed {})".format(
            len(leaked),
            len(tracker.instances),
            sum(1 for c in tracker.instances if c.closed),
        )
    )
    assert tracker.instances, (
        "Endpoint did not create a ParadigmClient — test setup is wrong"
    )


# ---------------------------------------------------------------------------
# Per-endpoint leak tests. Each picks a representative call and asserts the
# close() contract on both the happy and exception paths. The exception path
# matters more — a try/finally in the endpoint is the only way to keep close
# called when the upstream API errors.
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_upload_endpoint_closes_paradigm_client_on_success():
    """POST /api/files/upload must close its per-request ParadigmClient on success."""
    with _track_paradigm_client() as tracker:
        with TestClient(app) as client:
            resp = client.post(
                "/api/files/upload",
                files={"file": ("hello.txt", b"hello", "text/plain")},
                headers={"X-Paradigm-Api-Key": "test-key"},
            )
        assert resp.status_code == 200, resp.text
    _assert_all_closed(tracker)


@pytest.mark.unit
def test_upload_endpoint_closes_paradigm_client_on_upstream_error():
    """Even when the Paradigm call raises, the endpoint must close the client.

    The /files/upload endpoint historically had no try/finally around the
    client, so an upstream exception leaked the underlying ClientSession.
    """
    with _track_paradigm_client() as tracker:

        async def _boom(*a: Any, **kw: Any):
            raise RuntimeError("paradigm exploded")

        with patch.object(_TrackedParadigmClient, "upload_file", _boom):
            with TestClient(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/files/upload",
                    files={"file": ("hello.txt", b"hello", "text/plain")},
                    headers={"X-Paradigm-Api-Key": "test-key"},
                )
            # The endpoint surfaces 500 — but the contract under test is that
            # close() ran, not the status code.
            assert resp.status_code >= 400
    _assert_all_closed(tracker)


@pytest.mark.unit
def test_get_file_info_endpoint_closes_paradigm_client():
    """GET /api/files/{id} must close its per-request ParadigmClient."""
    with _track_paradigm_client() as tracker:
        with TestClient(app) as client:
            resp = client.get(
                "/api/files/42",
                headers={"X-Paradigm-Api-Key": "test-key"},
            )
        assert resp.status_code == 200, resp.text
    _assert_all_closed(tracker)


@pytest.mark.unit
def test_delete_file_endpoint_closes_paradigm_client():
    """DELETE /api/files/{id} must close its per-request ParadigmClient."""
    with _track_paradigm_client() as tracker:
        with TestClient(app) as client:
            resp = client.delete(
                "/api/files/42",
                headers={"X-Paradigm-Api-Key": "test-key"},
            )
        assert resp.status_code == 200, resp.text
    _assert_all_closed(tracker)


@pytest.mark.unit
def test_get_file_chunks_endpoint_closes_paradigm_client():
    """GET /api/files/{id}/chunks must close its per-request ParadigmClient."""
    with _track_paradigm_client() as tracker:
        with TestClient(app) as client:
            resp = client.get(
                "/api/files/42/chunks",
                headers={"X-Paradigm-Api-Key": "test-key"},
            )
        assert resp.status_code == 200, resp.text
    _assert_all_closed(tracker)


# ---------------------------------------------------------------------------
# Global client lifecycle. The module-level ``paradigm_client`` in
# ``api/paradigm_client.py`` is constructed at import time and holds a
# session for the lifetime of the process. On shutdown the FastAPI app
# must close it; otherwise the test/eval suite ends with one final
# ``Unclosed client session`` per worker.
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_app_shutdown_closes_global_paradigm_client():
    """The FastAPI app must close the module-level paradigm_client on shutdown.

    Verified by patching the global instance with an awaitable mock and
    triggering shutdown via TestClient's context-manager exit.
    """
    close_mock = AsyncMock()
    # The global is imported as ``api.paradigm_client.paradigm_client``; patch it
    # there because that's where the shutdown hook reads from.
    with patch("api.paradigm_client.paradigm_client") as global_stub:
        global_stub.close = close_mock
        # Entering+exiting TestClient runs the FastAPI startup + shutdown hooks.
        with TestClient(app):
            pass

    assert close_mock.await_count >= 1, (
        "FastAPI shutdown must close the global paradigm_client; "
        "got await_count={}".format(close_mock.await_count)
    )
