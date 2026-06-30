"""Unit tests for the eval runner's HTTP error handling.

Covers behaviour that does not need a live backend — specifically the
409 → ``RuntimeError`` conversion in ``execute_workflow`` (issue #29 Part B).
The eval lane catches every exception per-test and stores ``str(e)`` in the
JSON report, so a clear, parseable RuntimeError message is the contract
we're guarding.
"""

from __future__ import annotations

import json
from typing import AsyncIterator, List, Optional

import httpx
import pytest

from tests.eval.runner import execute_workflow

pytestmark = pytest.mark.unit


class _FakeStreamResponse:
    """Minimal stand-in for ``httpx.Response`` returned by ``client.stream``.

    Mimics only the surface ``execute_workflow`` touches: ``status_code``,
    ``aread()``, ``raise_for_status()``, and ``aiter_lines()``.
    """

    def __init__(
        self,
        status_code: int,
        body: bytes = b"",
        lines: Optional[List[str]] = None,
    ) -> None:
        self.status_code = status_code
        self._body = body
        self._lines = lines or []

    async def aread(self) -> bytes:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://test/")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError(
                f"{self.status_code}", request=request, response=response
            )

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line


class _StreamContextManager:
    """Async context manager wrapping a ``_FakeStreamResponse``."""

    def __init__(self, response: _FakeStreamResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeStreamResponse:
        return self._response

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _make_client_with_response(response: _FakeStreamResponse) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` whose ``.stream(...)`` returns ``response``.

    Patches the bound method directly so we don't depend on transport internals.
    """
    client = httpx.AsyncClient()

    def fake_stream(method, url, **kwargs):
        return _StreamContextManager(response)

    client.stream = fake_stream  # type: ignore[method-assign]
    return client


@pytest.mark.asyncio
async def test_execute_workflow_raises_runtime_error_on_409():
    """A 409 from /execute-stream must become a clear RuntimeError.

    Why: pre-issue-29, a second eval-runner attaching to the same workflow id
    got an opaque ``incomplete chunked read``. The runner's contract now is
    that 409 is reified as a RuntimeError whose message names the workflow
    and quotes (a truncated portion of) the response body. Regression guard
    against silently swallowing the 409 back into success.
    """
    response = _FakeStreamResponse(
        status_code=409,
        body=b'{"detail":"Workflow wf-42 is already being executed by another consumer."}',
    )
    client = _make_client_with_response(response)

    with pytest.raises(RuntimeError) as excinfo:
        await execute_workflow(client, "http://test", "wf-42", file_ids=[])

    message = str(excinfo.value)
    assert "wf-42" in message, f"workflow id missing from RuntimeError: {message!r}"
    assert "409" in message, f"409 not surfaced in message: {message!r}"
    assert "already being executed" in message, (
        f"response body not included in message: {message!r}"
    )


@pytest.mark.asyncio
async def test_execute_workflow_passes_through_on_200():
    """Happy path: 200 with SSE events is consumed without raising.

    Why: companion to the 409 test — confirms the 409 branch did not
    accidentally short-circuit normal execution.
    """
    sse_lines = [
        "data: " + json.dumps({"type": "workflow_start", "total_cells": 1}),
        "",
        "data: " + json.dumps({"type": "workflow_completed"}),
        "",
    ]
    response = _FakeStreamResponse(status_code=200, lines=sse_lines)
    client = _make_client_with_response(response)

    # Should complete without raising.
    await execute_workflow(client, "http://test", "wf-ok", file_ids=[])


@pytest.mark.asyncio
async def test_execute_workflow_non_200_non_409_raises_via_raise_for_status():
    """Other 4xx/5xx must still raise (via raise_for_status), not be silently dropped.

    Why: the 409 branch is a *special-case* clarifying error; any other
    backend failure must continue to surface so the eval JSON report records
    something — not a green pass on a broken backend.
    """
    response = _FakeStreamResponse(status_code=500, body=b"server exploded")
    client = _make_client_with_response(response)

    with pytest.raises(httpx.HTTPStatusError):
        await execute_workflow(client, "http://test", "wf-500", file_ids=[])
