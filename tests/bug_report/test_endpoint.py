"""Endpoint — wires every module together. Mocks GitLab via aioresponses;
mocks the workflow accessors so the test doesn't need a running workflow.

These are full FastAPI TestClient round-trips to catch wiring bugs that
unit tests miss (header parsing, dependency injection, response shape)."""

from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from urllib.parse import quote
from aioresponses import aioresponses


@pytest.fixture
def client(monkeypatch):
    """Fresh TestClient with GITLAB_TOKEN set and a dummy paradigm key.
    Reset the bug-report rate limiter between tests."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com")
    monkeypatch.setenv("LIGHTON_API_KEY", "paradigm-test")

    # Reload settings + main so new env is picked up
    import importlib
    import api.config

    importlib.reload(api.config)
    import api.main

    importlib.reload(api.main)
    # Replace the module-level limiter with a fresh one
    api.main._bug_report_rate_limiter = api.main._make_bug_report_limiter()
    return TestClient(api.main.app)


def _valid_body(**overrides):
    body = {
        "description": "Hitting a real bug here.",
        "env": {
            "url": "http://localhost",
            "user_agent": "UA",
            "viewport": "800x600",
            "app_version": "abc1234",
            "timestamp_iso": "2026-05-14T12:00:00Z",
        },
    }
    body.update(overrides)
    return body


_PROJECT_ENCODED = quote("group/repo", safe="")
_GITLAB_URL = f"https://gitlab.example.com/api/v4/projects/{_PROJECT_ENCODED}/issues"


@pytest.mark.unit
def test_happy_path_returns_issue_url(client):
    """End-to-end: a valid payload produces an issue and the frontend gets
    back the issue URL it can show the user."""
    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(
            _GITLAB_URL,
            status=201,
            payload={
                "iid": 42,
                "web_url": "https://gitlab.example.com/group/repo/-/issues/42",
            },
        )
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["issue_iid"] == 42
    assert data["issue_url"].endswith("/issues/42")


@pytest.mark.unit
def test_missing_paradigm_key_401(client):
    """No paradigm key → 401, same as every other Paradigm-gated route.
    Stops random visitors from spamming GitLab."""
    # The dep falls back to settings.lighton_api_key; clear it.
    import api.config
    import api.main

    api.main.settings.lighton_api_key = ""
    resp = client.post("/api/bug-report", json=_valid_body())
    assert resp.status_code == 401


@pytest.mark.unit
def test_missing_gitlab_token_503(monkeypatch, client):
    """Server misconfigured (no GITLAB_TOKEN) → 503 with a clear message,
    not a 500 stack trace."""
    import api.main

    api.main.settings.gitlab_token = ""
    resp = client.post(
        "/api/bug-report",
        json=_valid_body(),
        headers={"X-Paradigm-Api-Key": "paradigm-test"},
    )
    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"].lower()


@pytest.mark.unit
def test_gitlab_5xx_returns_502(client):
    """GitLab outage → 502 to the caller (we tried, upstream is down).
    Not 500, which would imply our code crashed."""
    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(_GITLAB_URL, status=500, body="boom")
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 502


@pytest.mark.unit
def test_gitlab_401_returns_502(client):
    """Bad GitLab token → 502 with sanitized message. Don't echo the
    upstream HTML/text to the caller."""
    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(_GITLAB_URL, status=401, body="unauthorized")
        resp = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert resp.status_code == 502
    # Make sure raw upstream body isn't leaked verbatim
    assert "unauthorized" not in resp.json()["detail"].lower()


@pytest.mark.unit
def test_validation_error_returns_422(client):
    """A description under min_length surfaces as 422 from Pydantic, not
    a 500. Lets the frontend show a meaningful inline error."""
    body = _valid_body(description="short")
    resp = client.post(
        "/api/bug-report",
        json=body,
        headers={"X-Paradigm-Api-Key": "paradigm-test"},
    )
    assert resp.status_code == 422


@pytest.mark.unit
def test_rate_limit_returns_429(client):
    """The 6th call from the same paradigm key in a window hits 429 with
    Retry-After. Caps spam without breaking legitimate retries."""
    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(
            _GITLAB_URL,
            status=201,
            payload={"iid": 1, "web_url": "https://x/issues/1"},
            repeat=True,
        )
        for _ in range(5):
            r = client.post(
                "/api/bug-report",
                json=_valid_body(),
                headers={"X-Paradigm-Api-Key": "paradigm-test"},
            )
            assert r.status_code == 200, r.text
        r6 = client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={"X-Paradigm-Api-Key": "paradigm-test"},
        )
    assert r6.status_code == 429
    assert "retry-after" in {h.lower() for h in r6.headers}


@pytest.mark.unit
def test_rate_limit_buckets_per_client_ip(monkeypatch):
    """Same Paradigm key from two different X-Forwarded-For IPs gets two
    independent buckets WHEN the request arrives via a trusted proxy —
    otherwise one abuser sharing a key (or all anon users falling back to
    the server-side LIGHTON_API_KEY) would DoS the endpoint for everyone.

    The trusted-proxy gate (WB_TRUSTED_PROXY_CIDRS) is required so a hostile
    caller against an internet-facing uvicorn can't rotate the bucket by
    forging XFF; this test pins the contract that legitimate XFF from an
    allowed peer still does bucket per real client IP."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com")
    monkeypatch.setenv("LIGHTON_API_KEY", "paradigm-test")
    monkeypatch.setenv("WB_TRUSTED_PROXY_CIDRS", "127.0.0.1/32")

    import importlib
    import api.config

    importlib.reload(api.config)
    import api.main

    importlib.reload(api.main)
    api.main._bug_report_rate_limiter = api.main._make_bug_report_limiter()
    api.main._parse_trusted_proxies.cache_clear()
    test_client = TestClient(api.main.app, client=("127.0.0.1", 12345))

    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(
            _GITLAB_URL,
            status=201,
            payload={"iid": 1, "web_url": "https://x/issues/1"},
            repeat=True,
        )
        # IP A: burn the quota
        for _ in range(5):
            r = test_client.post(
                "/api/bug-report",
                json=_valid_body(),
                headers={
                    "X-Paradigm-Api-Key": "paradigm-test",
                    "X-Forwarded-For": "10.0.0.1",
                },
            )
            assert r.status_code == 200, r.text
        # IP A is now blocked
        r_blocked = test_client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={
                "X-Paradigm-Api-Key": "paradigm-test",
                "X-Forwarded-For": "10.0.0.1",
            },
        )
        assert r_blocked.status_code == 429
        # IP B with the same key must still pass — different bucket
        r_other_ip = test_client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={
                "X-Paradigm-Api-Key": "paradigm-test",
                "X-Forwarded-For": "10.0.0.2",
            },
        )
    assert r_other_ip.status_code == 200, r_other_ip.text


@pytest.mark.unit
def test_rate_limit_ignores_xff_from_untrusted_peer(monkeypatch):
    """Without WB_TRUSTED_PROXY_CIDRS set, XFF is ignored — two forged
    XFF headers from the same ASGI peer share a bucket.

    Reason: an internet-facing uvicorn with no reverse proxy in front
    would otherwise let any unauth caller rotate the IP dimension of the
    limiter at will (set ``X-Forwarded-For: 1.2.3.<random>`` per request),
    defeating the per-IP scoping the limiter intends to provide."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test")
    monkeypatch.setenv("GITLAB_PROJECT_PATH", "group/repo")
    monkeypatch.setenv("GITLAB_BASE_URL", "https://gitlab.example.com")
    monkeypatch.setenv("LIGHTON_API_KEY", "paradigm-test")
    monkeypatch.delenv("WB_TRUSTED_PROXY_CIDRS", raising=False)

    import importlib
    import api.config

    importlib.reload(api.config)
    import api.main

    importlib.reload(api.main)
    api.main._bug_report_rate_limiter = api.main._make_bug_report_limiter()
    api.main._parse_trusted_proxies.cache_clear()
    test_client = TestClient(api.main.app, client=("203.0.113.7", 12345))

    with (
        aioresponses() as m,
        patch("api.main.workflow_state_snapshot", return_value=None),
    ):
        m.post(
            _GITLAB_URL,
            status=201,
            payload={"iid": 1, "web_url": "https://x/issues/1"},
            repeat=True,
        )
        # Burn the quota under a forged XFF.
        for _ in range(5):
            r = test_client.post(
                "/api/bug-report",
                json=_valid_body(),
                headers={
                    "X-Paradigm-Api-Key": "paradigm-test",
                    "X-Forwarded-For": "10.0.0.1",
                },
            )
            assert r.status_code == 200, r.text
        # Rotate XFF to a fresh value — must STILL be 429 because the real
        # peer (203.0.113.7) is untrusted and XFF is ignored.
        r_after = test_client.post(
            "/api/bug-report",
            json=_valid_body(),
            headers={
                "X-Paradigm-Api-Key": "paradigm-test",
                "X-Forwarded-For": "10.0.0.2",
            },
        )
    assert r_after.status_code == 429, (
        "untrusted peer was allowed to rotate the IP bucket via forged XFF"
    )


@pytest.mark.unit
def test_version_endpoint(client):
    """GET /api/version returns a tagged dict the frontend stamps onto
    every bug report so we know which build the user hit."""
    resp = client.get("/api/version")
    assert resp.status_code == 200
    assert "app_version" in resp.json()
    assert isinstance(resp.json()["app_version"], str)
    assert resp.json()["app_version"]  # non-empty
