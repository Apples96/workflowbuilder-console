"""HTTP contract tests for the Web App deployment path.

Pins the behavior of the routes that wire a saved workflow up as a
multi-tenant in-process web app:

  - ``POST /api/workflow/deploy-web/{id}``   — register, mint an access token
  - ``GET  /api/workflow/web-info/{id}``     — fetch existing registration
  - ``GET  /app/{id}/config.json``           — token-gated UI config
  - ``GET  /app/{id}/`` (HTML)               — token-gated runner page
"""

from __future__ import annotations

import time
from typing import Any, Dict

from fastapi.testclient import TestClient

from api.workflow.web_gateway import WebRegistration, web_gateway

# Tokens used by the seeded-registration tests. Centralised so each test can
# pick a deliberately-named string and never share with another test.
SEEDED_ACCESS_TOKEN = "seeded-access-token-1234567890abcdef"
WRONG_ACCESS_TOKEN = "wrong-access-token-0000000000000000"
ROTATION_WORKFLOW_ID = "wf-rotation-web"


def _seed_registration(
    workflow_id: str = "wf-web-test",
    access_token: str = SEEDED_ACCESS_TOKEN,
) -> WebRegistration:
    """Drop a fully-formed web registration into the gateway, bypassing the
    real ``register()`` (which would compile and call the analyzer LLM)."""
    reg = WebRegistration(
        workflow_id=workflow_id,
        access_token=access_token,
        workflow_name="Test Web Workflow",
        workflow_name_slug="test-web-workflow",
        workflow_description="Pinned by test_web_integration",
        code="async def execute_workflow(q, f=None):\n    return {}\n",
        code_hash="hash-stub",
        ui_config={"requires_text_input": True, "requires_files": False, "files": []},
        created_at=time.time(),
    )
    web_gateway._registrations[workflow_id] = reg
    return reg


def _stub_compile_workflow(workflow_id: str):
    """Named replacement for ``compile_workflow`` so a signature change in
    production fails the test instead of being silently absorbed by a lambda."""
    from api.workflow.executable import CompiledWorkflow

    return CompiledWorkflow(
        workflow_id=workflow_id,
        code="async def execute_workflow(q, f=None):\n    return {}\n",
        code_hash=f"hash-{workflow_id}",
        namespace={},
        execute_workflow=lambda q, f=None: {},
        workflow_name="Happy Web Workflow",
        workflow_description="Stub workflow used by deploy-web HTTP test",
    )


def _stub_build_combined_code(workflow_id: str):
    """Named replacement for ``build_combined_code`` returning ``(code, _)``."""
    return ("async def execute_workflow(q, f=None):\n    return {}\n", None)


async def _stub_analyze_for_ui(
    workflow_code: str,
    workflow_name: str,
    workflow_description: str,
) -> Dict[str, Any]:
    """Named replacement for ``analyze_workflow_for_ui`` — keeps signature
    explicit so a production-side rename surfaces as a TypeError, not silence."""
    return {
        "requires_text_input": True,
        "requires_files": True,
        "files": [{"key": "doc", "label": "Document"}],
    }


async def _stub_simple_description(
    workflow_description: str,
    workflow_name: str,
) -> str:
    """Named replacement for ``generate_simple_description``."""
    return "Short user-facing description"


def _patch_deploy_web_dependencies(monkeypatch) -> None:
    """Wire all four LLM/compile dependencies of ``WebGateway.register`` to
    fast deterministic stubs. Used by every deploy-web happy-path test."""
    from api.workflow import web_gateway as gw_module
    from api.workflow.core import analyzer as analyzer_module

    monkeypatch.setattr(gw_module, "compile_workflow", _stub_compile_workflow)
    monkeypatch.setattr(gw_module, "build_combined_code", _stub_build_combined_code)
    monkeypatch.setattr(analyzer_module, "analyze_workflow_for_ui", _stub_analyze_for_ui)
    monkeypatch.setattr(analyzer_module, "generate_simple_description", _stub_simple_description)


# ---------------------------------------------------------------------------
# /api/workflow/web-info — non-existent workflow path + masking
# ---------------------------------------------------------------------------

def test_web_info_returns_404_for_unregistered_workflow(client: TestClient):
    """Looking up info for a workflow that was never deployed must return 404,
    not an empty 200 — the UI's "Deploy as Web App" button relies on the 404
    to know it should show the deploy CTA rather than the share link."""
    r = client.get("/api/workflow/web-info/does-not-exist")
    assert r.status_code == 404
    assert "not deployed" in r.json()["detail"].lower()


def test_web_info_masks_access_token(client: TestClient):
    """``web-info`` must return the access token in masked form
    (``<prefix>…<suffix>``) and never the raw token. A typo collapsing the
    masking expression to the raw token would expose share links to anyone
    with read access to the deploy modal."""
    reg = _seed_registration(access_token=SEEDED_ACCESS_TOKEN)
    r = client.get(f"/api/workflow/web-info/{reg.workflow_id}")
    assert r.status_code == 200
    body = r.json()
    assert "…" in body["access_token_masked"]
    assert SEEDED_ACCESS_TOKEN not in body["access_token_masked"]
    assert SEEDED_ACCESS_TOKEN not in r.text


# ---------------------------------------------------------------------------
# /api/workflow/deploy-web — error path for unknown workflow
# ---------------------------------------------------------------------------

def test_deploy_web_returns_400_for_unknown_workflow(client: TestClient):
    """Deploying a non-existent workflow must reject as a 4xx (not 500) so the
    UI can surface a sensible error to the user. ``compile_workflow`` raises
    ``ValueError("Workflow not found: ...")`` and the route maps it to 400."""
    r = client.post("/api/workflow/deploy-web/does-not-exist")
    assert r.status_code == 400
    assert "not found" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# /api/workflow/deploy-web — happy path with stubbed compile + analyzer
# ---------------------------------------------------------------------------

def test_deploy_web_returns_valid_info(client: TestClient, monkeypatch):
    """Successful deploy returns the full registration shape: workflow_id, the
    public ``url`` with token, a token-less ``url_no_token`` for sharing, the
    raw ``access_token``, name/description, ``ui_config_summary`` (the bits
    the deploy modal renders), and a created_at timestamp. The minted token
    must round-trip — i.e., it actually authenticates the runtime route."""
    workflow_id = "wf-web-happy"
    _patch_deploy_web_dependencies(monkeypatch)

    r = client.post(f"/api/workflow/deploy-web/{workflow_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["workflow_id"] == workflow_id
    assert body["url"].endswith(f"?token={body['access_token']}")
    assert f"/app/{workflow_id}/" in body["url"]
    assert body["url_no_token"].endswith(f"/app/{workflow_id}/")
    # ``WebGateway.register`` mints via ``secrets.token_urlsafe(24)`` which
    # always returns 32 chars. Pin that floor so a regression to a smaller
    # entropy budget (e.g. ``token_urlsafe(12)`` → 16 chars) actually fails.
    assert isinstance(body["access_token"], str) and len(body["access_token"]) >= 32
    assert body["workflow_name"] == "Happy Web Workflow"
    assert body["workflow_description"] == "Short user-facing description"
    assert body["ui_config_summary"] == {
        "requires_text_input": True,
        "requires_files": True,
        "file_count": 1,
    }
    # Freshness window: timestamp must be from this test, not a stale leak.
    # 10s tolerates the slowest CI runner without losing signal.
    assert 0 < time.time() - body["created_at"] < 10

    # Round-trip: the minted access token must actually authenticate
    # ``/app/{id}/config.json``. A length-only check would pass for a stale
    # or hardcoded token.
    cfg = client.get(
        f"/app/{workflow_id}/config.json",
        params={"token": body["access_token"]},
    )
    assert cfg.status_code == 200


def test_deploy_web_rotates_access_token(client: TestClient, monkeypatch):
    """Re-clicking "Deploy as Web App" must rotate the access token AND
    invalidate the previous one — the gateway's docstring promises this
    ("older share links stop working"). Pin it: deploy twice, assert tokens
    differ, then assert the old token returns 401 against the runtime route."""
    _patch_deploy_web_dependencies(monkeypatch)

    first = client.post(f"/api/workflow/deploy-web/{ROTATION_WORKFLOW_ID}")
    assert first.status_code == 200
    old_token = first.json()["access_token"]

    second = client.post(f"/api/workflow/deploy-web/{ROTATION_WORKFLOW_ID}")
    assert second.status_code == 200
    new_token = second.json()["access_token"]

    assert old_token != new_token, "deploy must rotate the access token"

    stale = client.get(
        f"/app/{ROTATION_WORKFLOW_ID}/config.json",
        params={"token": old_token},
    )
    assert stale.status_code == 401

    fresh = client.get(
        f"/app/{ROTATION_WORKFLOW_ID}/config.json",
        params={"token": new_token},
    )
    assert fresh.status_code == 200


# ---------------------------------------------------------------------------
# /app/{id}/config.json — auth gate
# ---------------------------------------------------------------------------

def test_web_config_returns_401_without_token(client: TestClient):
    """Calling ``/app/{id}/config.json`` without ?token= and without the per-app
    cookie must return 401 even after the workflow is deployed. The config
    blob can leak file-upload schemas; this gate is the only thing keeping
    deployed-but-unshared workflows private."""
    reg = _seed_registration()
    r = client.get(f"/app/{reg.workflow_id}/config.json")
    assert r.status_code == 401


def test_web_config_returns_401_with_wrong_token(client: TestClient):
    """A request whose ``?token=`` value doesn't match the registration must
    be rejected with 401. (Status-code-only assertion — does not pin the
    constant-time comparison itself; that would need a timing test, out of
    scope.)"""
    reg = _seed_registration()
    r = client.get(
        f"/app/{reg.workflow_id}/config.json",
        params={"token": WRONG_ACCESS_TOKEN},
    )
    assert r.status_code == 401


def test_web_config_accepts_valid_query_token(client: TestClient):
    """Sanity check: with the real access token in the query string,
    ``/config.json`` returns the registration's ui_config dict. Without this
    the 401 tests above could pass even if the happy path were broken
    (always-401 regression)."""
    reg = _seed_registration()
    r = client.get(
        f"/app/{reg.workflow_id}/config.json",
        params={"token": reg.access_token},
    )
    assert r.status_code == 200
    assert r.json() == reg.ui_config


def test_web_config_accepts_valid_cookie(client: TestClient):
    """``WebGateway.verify_access`` accepts a valid token from EITHER ``?token=``
    OR the per-app ``wf_app_<id>`` cookie (the cookie is what makes the SPA's
    relative ``fetch`` calls work after first load). Pin the cookie path —
    a regression that only honored the query-string would silently break
    every shared web app after first navigation."""
    reg = _seed_registration()
    client.cookies.set(web_gateway.cookie_name(reg.workflow_id), reg.access_token)
    r = client.get(f"/app/{reg.workflow_id}/config.json")
    assert r.status_code == 200
    assert r.json() == reg.ui_config


# ---------------------------------------------------------------------------
# /app/{id}/ — runner page (cookie minting + auth gate)
# ---------------------------------------------------------------------------

def test_web_runner_page_returns_401_without_token(client: TestClient):
    """The HTML runner page sits in front of the per-app cookie. A regression
    that dropped its ``_check_app_access`` call would let any visitor who
    typed the URL get a valid scoped cookie back — the cookie path's auth
    gate gets shifted onto a now-trusting issuer. 401 here is what keeps
    deployed-but-unshared workflows private at the entry point."""
    reg = _seed_registration()
    r = client.get(f"/app/{reg.workflow_id}/")
    assert r.status_code == 401


def test_web_runner_page_mints_scoped_cookie_on_valid_token(client: TestClient):
    """With a valid ``?token=``, the runner page must (a) return 200, (b)
    set the per-app cookie scoped to ``/app/<id>``, and (c) embed the
    workflow name in the rendered HTML. Pins the cookie-issuance contract
    that ``test_web_config_accepts_valid_cookie`` consumes — without it
    the cookie test could pass against a manually-set cookie even if the
    real minting path were broken."""
    reg = _seed_registration()
    r = client.get(
        f"/app/{reg.workflow_id}/",
        params={"token": reg.access_token},
    )
    assert r.status_code == 200
    assert reg.workflow_name in r.text

    cookie_name = web_gateway.cookie_name(reg.workflow_id)
    set_cookie = r.headers.get("set-cookie", "")
    assert cookie_name in set_cookie
    assert reg.access_token in set_cookie
    assert f"Path=/app/{reg.workflow_id}" in set_cookie
    assert "HttpOnly" in set_cookie
