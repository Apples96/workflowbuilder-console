"""Unit tests for the web app gateway.

This is the deploy-web path that triggered the production combiner bug. The
gateway:
  - reads ``frontend_index.html`` and rewrites the API_BASE marker so the
    served page talks to ``/app/<id>`` instead of localhost,
  - extracts a final-result string from arbitrary workflow output dicts,
  - provides a slugify helper used in URLs,
  - holds a per-process ``WebRegistration`` cache.

Tests here pin the contract for those pure functions. The IO-heavy paths
(``register``, ``upload_and_execute``, ``build_download_zip``) call into
Anthropic / Paradigm / the package generator and are intentionally out of
scope for unit tests — they are validated by the eval and integration suites.
"""

import json
import time

import pytest

from api.workflow.web_gateway import (
    WebGateway,
    WebRegistration,
    _extract_final_result,
    _slugify_url,
)

pytestmark = pytest.mark.unit


def _make_reg(
    *,
    workflow_id="wf-123",
    workflow_name="My Workflow",
    workflow_description="A short description.",
    code="# combined code",
    ui_config=None,
):
    return WebRegistration(
        workflow_id=workflow_id,
        access_token="token-abc",
        workflow_name=workflow_name,
        workflow_name_slug="my-workflow",
        workflow_description=workflow_description,
        code=code,
        code_hash="hash-xyz",
        ui_config=ui_config or {},
        created_at=time.time(),
    )


# ---------------------------------------------------------------------------
# render_index_html — the marker is what makes the live app addressable
# ---------------------------------------------------------------------------

def test_render_index_html_rewrites_api_base_to_app_prefix():
    gw = WebGateway()
    reg = _make_reg(workflow_id="wf-abc-123")
    html = gw.render_index_html(reg)

    # The original localhost marker must be gone — its persistence would mean
    # the deployed page tries to call the dev backend instead of /app/<id>.
    assert "const API_BASE = 'http://localhost:8000';" not in html
    # And the rewritten one must be present.
    assert "const API_BASE = '/app/wf-abc-123';" in html


def test_render_index_html_substitutes_workflow_name_and_description():
    gw = WebGateway()
    reg = _make_reg(
        workflow_name="Pipeline Z", workflow_description="Does Z things."
    )
    html = gw.render_index_html(reg)
    assert "Pipeline Z" in html
    assert "Does Z things." in html
    # Placeholders must not survive substitution.
    assert "{{WORKFLOW_NAME}}" not in html
    assert "{{WORKFLOW_DESCRIPTION}}" not in html


def test_render_index_html_handles_none_description_without_crashing():
    """The template substitution must tolerate ``workflow_description = ''`` —
    it's an explicit fallback inside ``register()``."""
    gw = WebGateway()
    reg = _make_reg(workflow_description="")
    html = gw.render_index_html(reg)
    assert "{{WORKFLOW_DESCRIPTION}}" not in html


# ---------------------------------------------------------------------------
# _extract_final_result — priority order matters for /app/{id}/execute
# ---------------------------------------------------------------------------

def test_extract_final_result_passthrough_for_strings():
    assert _extract_final_result("hello") == "hello"


def test_extract_final_result_prefers_known_keys_in_priority_order():
    """``final_result`` outranks ``report``, which outranks ``summary``, etc."""
    result = {
        "summary": "summary-text",
        "report": "report-text",
        "final_result": "final-text",
    }
    assert _extract_final_result(result) == "final-text"

    # Drop the top key — next priority wins.
    result.pop("final_result")
    assert _extract_final_result(result) == "report-text"


def test_extract_final_result_serialises_non_string_values():
    """If a known key holds a dict/list, return JSON — not ``repr``.
    The runner template relies on JSON-shaped output for the browser."""
    out = _extract_final_result({"final_result": {"nested": "value"}})
    parsed = json.loads(out)
    assert parsed == {"nested": "value"}


def test_extract_final_result_falls_back_to_long_string_value():
    """When no known key matches, the gateway scans for a long string
    value at the bottom of the dict — covers workflows that store their
    final markdown under an arbitrary key."""
    long_text = "x" * 100
    result = {"misc": "short", "report_body": long_text}
    assert _extract_final_result(result) == long_text


def test_extract_final_result_dumps_json_when_no_string_present():
    """Dict with no string > 50 chars should JSON-dump the whole thing
    rather than return the bare ``repr()`` (which the browser can't render)."""
    out = _extract_final_result({"counts": {"a": 1, "b": 2}})
    parsed = json.loads(out)
    assert parsed == {"counts": {"a": 1, "b": 2}}


def test_extract_final_result_handles_non_dict_non_string():
    """An int / list / arbitrary object must still produce a string."""
    assert _extract_final_result(42) == "42"
    assert isinstance(_extract_final_result([1, 2, 3]), str)


# ---------------------------------------------------------------------------
# _slugify_url
# ---------------------------------------------------------------------------

def test_slugify_url_lowercases_and_strips_specials():
    assert _slugify_url("My Workflow!") == "my-workflow"
    assert _slugify_url("DC4 / RIB Compliance") == "dc4-rib-compliance"


def test_slugify_url_falls_back_for_empty_or_garbage_input():
    assert _slugify_url("") == "workflow"
    assert _slugify_url("!!!") == "workflow"
    assert _slugify_url(None) == "workflow"  # type: ignore[arg-type]


def test_slugify_url_caps_length_at_50():
    name = "x" * 200
    assert len(_slugify_url(name)) == 50


# ---------------------------------------------------------------------------
# Registration cache — no Redis configured ⇒ in-process only
# ---------------------------------------------------------------------------

def test_registration_round_trips_in_memory_cache():
    gw = WebGateway()
    reg = _make_reg(workflow_id="wf-mem")
    gw._save_registration(reg)
    fetched = gw.get_registration("wf-mem")
    assert fetched is not None
    assert fetched.workflow_id == "wf-mem"
    assert fetched.access_token == "token-abc"


def test_get_registration_returns_none_for_unknown_id():
    gw = WebGateway()
    assert gw.get_registration("missing") is None


# ---------------------------------------------------------------------------
# verify_access — the only auth boundary on the live /app routes
# ---------------------------------------------------------------------------

def test_verify_access_accepts_matching_token_via_query_or_cookie():
    gw = WebGateway()
    reg = _make_reg(workflow_id="wf-auth")
    gw._save_registration(reg)
    assert gw.verify_access("wf-auth", "token-abc", None)
    assert gw.verify_access("wf-auth", None, "token-abc")
    assert gw.verify_access("wf-auth", "wrong", "token-abc")


def test_verify_access_rejects_mismatched_or_missing_token():
    gw = WebGateway()
    reg = _make_reg(workflow_id="wf-auth")
    gw._save_registration(reg)
    assert not gw.verify_access("wf-auth", "wrong", "wrong")
    assert not gw.verify_access("wf-auth", None, None)
    assert not gw.verify_access("wf-auth", "", "")


def test_verify_access_returns_false_for_unregistered_workflow():
    """Auth must fail closed — an unknown workflow is not a public one."""
    gw = WebGateway()
    assert not gw.verify_access("unknown", "anything", None)


# ---------------------------------------------------------------------------
# cookie_name — must be a valid HTTP cookie token
# ---------------------------------------------------------------------------

def test_cookie_name_strips_dashes_from_workflow_id():
    gw = WebGateway()
    cookie = gw.cookie_name("12345678-abcd-efgh-ijkl-mnopqrstuvwx")
    assert cookie == "wf_app_12345678abcdefghijklmnopqrstuvwx"
    assert "-" not in cookie  # invalid in cookie token chars


def test_render_config_json_returns_cached_ui_config_unchanged():
    """The download path serves the exact same dict the live page sees —
    a divergence here would break the 'live and ZIP carry the same UI'
    invariant called out in the gateway's module docstring."""
    gw = WebGateway()
    cfg = {"requires_text_input": False, "files": [{"label": "doc"}]}
    reg = _make_reg(ui_config=cfg)
    assert gw.render_config_json(reg) is cfg
