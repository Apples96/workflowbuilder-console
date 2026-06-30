"""HTTP contract tests for the MCP deployment path.

Pins the behavior of the four routes that wire a saved workflow up as a
multi-tenant MCP-over-HTTP server:

  - ``POST /api/workflow/deploy-mcp/{id}``   — register and mint a bearer token
  - ``GET  /api/workflow/mcp-info/{id}``     — fetch existing registration
  - ``GET  /mcp/{id}/tools``                 — bearer-gated tool discovery
  - ``POST /mcp/{id}/tools/call``            — bearer-gated tool invocation
"""

from __future__ import annotations

import time
from typing import Any, Dict

from fastapi.testclient import TestClient

from api.workflow.mcp_gateway import Registration, mcp_gateway

# Token strings used by the seeded-registration tests. Centralised so a test
# can never accidentally share a token with another test that races it.
SEEDED_BEARER = "seeded-bearer-token-1234567890abcdef"
WRONG_BEARER = "wrong-bearer-token-0000000000000000"
ROTATION_WORKFLOW_ID = "wf-rotation"


def _seed_registration(
    workflow_id: str = "wf-mcp-test",
    token: str = SEEDED_BEARER,
) -> Registration:
    """Drop a fully-formed registration into the gateway without going through
    the real ``register()`` path (which needs a compiled workflow)."""
    reg = Registration(
        workflow_id=workflow_id,
        bearer_token=token,
        tool_name="test-tool",
        workflow_name="Test Workflow",
        workflow_description="Pinned by test_mcp_integration",
        code_hash="hash-stub",
        created_at=time.time(),
    )
    mcp_gateway._registrations[workflow_id] = reg
    return reg


def _stub_compile_workflow(workflow_id: str):
    """Named replacement for ``compile_workflow`` that catches signature drift
    (lambda would silently absorb new positional/keyword args)."""
    from api.workflow.executable import CompiledWorkflow

    return CompiledWorkflow(
        workflow_id=workflow_id,
        code="async def execute_workflow(q, f=None):\n    return {}\n",
        code_hash=f"hash-{workflow_id}",
        namespace={},
        execute_workflow=lambda q, f=None: {},
        workflow_name="Happy Path Workflow",
        workflow_description="Stub workflow used by deploy-mcp HTTP test",
    )


# ---------------------------------------------------------------------------
# /api/workflow/mcp-info — non-existent workflow path + masking
# ---------------------------------------------------------------------------

def test_mcp_info_returns_404_for_unregistered_workflow(client: TestClient):
    """Looking up info for a workflow that was never deployed must surface as
    404, not 500 or empty 200 — UI components rely on the 404 to render a
    "not deployed" state."""
    r = client.get("/api/workflow/mcp-info/does-not-exist")
    assert r.status_code == 404
    assert "not deployed" in r.json()["detail"].lower()


def test_mcp_info_masks_bearer_token(client: TestClient):
    """``mcp-info`` must return the bearer token in masked form
    (``<prefix>…<suffix>``) and never the full secret. A typo collapsing the
    masking expression to the raw token would leak a credential to anyone
    with a UI session — pin it explicitly."""
    reg = _seed_registration(token=SEEDED_BEARER)
    r = client.get(f"/api/workflow/mcp-info/{reg.workflow_id}")
    assert r.status_code == 200
    body = r.json()
    assert "…" in body["bearer_token_masked"]
    assert SEEDED_BEARER not in body["bearer_token_masked"]
    # The full token must not leak via any other field either.
    assert SEEDED_BEARER not in r.text


# ---------------------------------------------------------------------------
# /api/workflow/deploy-mcp — error path for unknown workflow
# ---------------------------------------------------------------------------

def test_deploy_mcp_returns_400_for_unknown_workflow(client: TestClient):
    """Deploying a non-existent workflow must reject at the ValueError boundary
    (compile_workflow → 'Workflow not found') with a 4xx, not bubble up as a
    500. The current code maps ValueError → 400; this test pins that mapping
    so a future refactor can't silently downgrade the error to 500."""
    r = client.post("/api/workflow/deploy-mcp/does-not-exist")
    assert r.status_code == 400
    assert "not found" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# /api/workflow/deploy-mcp — happy path with stubbed compile
# ---------------------------------------------------------------------------

def test_deploy_mcp_returns_valid_info(client: TestClient, monkeypatch):
    """Successful deploy must return the full registration shape: workflow_id,
    a freshly-minted bearer_token that actually authenticates against the
    runtime route, a tool_name slug, the public ``url`` for Paradigm to call,
    and the workflow's name. This is the contract the UI's "Deploy as MCP"
    button consumes."""
    from api.workflow import mcp_gateway as gw_module

    workflow_id = "wf-deploy-happy"
    monkeypatch.setattr(gw_module, "compile_workflow", _stub_compile_workflow)

    r = client.post(f"/api/workflow/deploy-mcp/{workflow_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["workflow_id"] == workflow_id
    assert body["url"].endswith(f"/mcp/{workflow_id}")
    # ``MCPGateway.register`` mints via ``secrets.token_urlsafe(32)`` which
    # always returns 43 chars. Pin that floor so an entropy regression
    # (e.g. somebody passes ``token_urlsafe(16)`` → 22 chars) actually fails.
    assert isinstance(body["bearer_token"], str) and len(body["bearer_token"]) >= 43
    assert body["tool_name"] == "happy-path-workflow"
    assert body["workflow_name"] == "Happy Path Workflow"
    # Freshness window: the response timestamp must be from this test, not a
    # leaked prior registration. 10s is generous enough for a cold CI runner.
    assert 0 < time.time() - body["created_at"] < 10

    # Round-trip: the minted bearer must actually authenticate ``/mcp/{id}/tools``.
    # A length-only check would pass even if the token was a constant or stale.
    tools = client.get(
        f"/mcp/{workflow_id}/tools",
        headers={"Authorization": f"Bearer {body['bearer_token']}"},
    )
    assert tools.status_code == 200
    assert tools.json()["tools"][0]["name"] == "happy-path-workflow"


def test_deploy_mcp_rotates_bearer_token(client: TestClient, monkeypatch):
    """Re-clicking "Deploy as MCP" must mint a fresh bearer token AND
    invalidate the previous one. ``MCPGateway.register`` always calls
    ``secrets.token_urlsafe(32)``; this pins the security-relevant promise
    that older share links stop working after a redeploy."""
    from api.workflow import mcp_gateway as gw_module

    monkeypatch.setattr(gw_module, "compile_workflow", _stub_compile_workflow)

    first = client.post(f"/api/workflow/deploy-mcp/{ROTATION_WORKFLOW_ID}")
    assert first.status_code == 200
    old_token = first.json()["bearer_token"]

    second = client.post(f"/api/workflow/deploy-mcp/{ROTATION_WORKFLOW_ID}")
    assert second.status_code == 200
    new_token = second.json()["bearer_token"]

    assert old_token != new_token, "deploy must rotate the bearer token"

    # The old token must be invalid now.
    stale = client.get(
        f"/mcp/{ROTATION_WORKFLOW_ID}/tools",
        headers={"Authorization": f"Bearer {old_token}"},
    )
    assert stale.status_code == 401

    # The new token must work.
    fresh = client.get(
        f"/mcp/{ROTATION_WORKFLOW_ID}/tools",
        headers={"Authorization": f"Bearer {new_token}"},
    )
    assert fresh.status_code == 200


# ---------------------------------------------------------------------------
# /mcp/{id}/tools — auth gate
# ---------------------------------------------------------------------------

def test_mcp_tools_returns_401_without_bearer(client: TestClient):
    """Any caller without an ``Authorization: Bearer ...`` header must be
    rejected with 401, even after the workflow has been deployed. Forgetting
    this gate would let anyone enumerate tool definitions for any deployed
    workflow on the host."""
    reg = _seed_registration()
    r = client.get(f"/mcp/{reg.workflow_id}/tools")
    assert r.status_code == 401


def test_mcp_tools_returns_401_with_wrong_bearer(client: TestClient):
    """A request bearing a token that doesn't match the registration must be
    rejected with 401, no matter how close the supplied token is to the real
    one. (Status-code-only assertion — does not pin the constant-time
    comparison itself; that would need a timing test, out of scope.)"""
    reg = _seed_registration()
    r = client.get(
        f"/mcp/{reg.workflow_id}/tools",
        headers={"Authorization": f"Bearer {WRONG_BEARER}"},
    )
    assert r.status_code == 401


def test_mcp_tools_accepts_valid_bearer(client: TestClient):
    """Sanity check: with the real bearer, ``/tools`` returns the registered
    tool descriptor. Without this, the 401 tests above could pass even if the
    happy path were also broken (always-401 regression)."""
    reg = _seed_registration()
    r = client.get(
        f"/mcp/{reg.workflow_id}/tools",
        headers={"Authorization": f"Bearer {reg.bearer_token}"},
    )
    assert r.status_code == 200
    tools = r.json()["tools"]
    assert len(tools) == 1
    assert tools[0]["name"] == reg.tool_name


# ---------------------------------------------------------------------------
# /mcp/{id}/tools/call — auth gate + happy path
# ---------------------------------------------------------------------------

def test_mcp_tools_call_returns_401_without_bearer(client: TestClient):
    """Tool invocation must be auth-gated even more strictly than discovery —
    invocation actually runs the workflow and can read Paradigm documents.
    Forgetting the gate here would let anonymous callers execute any deployed
    workflow on the host."""
    reg = _seed_registration()
    r = client.post(
        f"/mcp/{reg.workflow_id}/tools/call",
        json={"name": reg.tool_name, "arguments": {"query": "hi"}},
    )
    assert r.status_code == 401


def test_mcp_tools_call_returns_401_with_wrong_bearer(client: TestClient):
    """Wrong bearer on tool invocation must 401 — same gate as discovery."""
    reg = _seed_registration()
    r = client.post(
        f"/mcp/{reg.workflow_id}/tools/call",
        headers={"Authorization": f"Bearer {WRONG_BEARER}"},
        json={"name": reg.tool_name, "arguments": {"query": "hi"}},
    )
    assert r.status_code == 401


def test_mcp_tools_call_returns_404_for_unknown_tool(client: TestClient):
    """Calling a tool name that isn't the one this workflow was registered
    under must 404 (not 500, not 200 with empty content). Pins the routing
    contract so a typo'd ``name`` field doesn't accidentally execute the
    registered tool."""
    reg = _seed_registration()
    r = client.post(
        f"/mcp/{reg.workflow_id}/tools/call",
        headers={"Authorization": f"Bearer {reg.bearer_token}"},
        json={"name": "wrong-tool-name", "arguments": {"query": "hi"}},
    )
    assert r.status_code == 404


def test_mcp_tools_call_invokes_execute_with_arguments(client: TestClient, monkeypatch):
    """Happy path: with a valid bearer and matching tool name, the route must
    forward the arguments to ``mcp_gateway.execute`` and return the result
    wrapped in the MCP ``content[0].text`` shape. Pins the integration point
    that lets Paradigm receive the workflow's output."""
    reg = _seed_registration()
    captured: Dict[str, Any] = {}

    async def _stub_execute(workflow_id: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        captured["workflow_id"] = workflow_id
        captured["arguments"] = arguments
        return {"final_result": "stub-output", "status": "ok"}

    monkeypatch.setattr(mcp_gateway, "execute", _stub_execute)

    r = client.post(
        f"/mcp/{reg.workflow_id}/tools/call",
        headers={"Authorization": f"Bearer {reg.bearer_token}"},
        json={"name": reg.tool_name, "arguments": {"query": "extract", "file_ids": [1, 2]}},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["content"][0]["type"] == "text"
    assert "stub-output" in body["content"][0]["text"]
    assert captured["workflow_id"] == reg.workflow_id
    assert captured["arguments"] == {"query": "extract", "file_ids": [1, 2]}


def test_mcp_tools_call_returns_422_for_empty_body(client: TestClient):
    """An empty JSON body must be rejected by the FastAPI validator with 422
    (``MCPToolCallRequest.name`` is required). Pin this so a future
    "make ``name`` Optional" refactor cannot silently route empty requests
    into ``mcp_gateway.execute``."""
    reg = _seed_registration()
    r = client.post(
        f"/mcp/{reg.workflow_id}/tools/call",
        headers={"Authorization": f"Bearer {reg.bearer_token}"},
        json={},
    )
    assert r.status_code == 422
