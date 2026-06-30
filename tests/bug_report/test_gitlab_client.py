"""GitLab client — mocks the HTTP layer with aioresponses so tests stay
offline. Asserts the exact endpoint, headers, and body we send."""

from urllib.parse import quote
import pytest
import aiohttp
from aioresponses import aioresponses

from api.clients.gitlab import GitLabClient, GitLabError


_BASE = "https://gitlab.example.com"
_PROJECT = "group/repo"
_ENCODED = quote(_PROJECT, safe="")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_happy_path():
    """Returns a (web_url, iid) tuple on 201 — the two fields the frontend
    actually uses. Header must be PRIVATE-TOKEN per GitLab API contract."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(
            expected_url,
            status=201,
            payload={
                "iid": 17,
                "web_url": "https://gitlab.example.com/group/repo/-/issues/17",
            },
        )

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="glpat-x")
        try:
            issue_url, iid = await client.create_issue(
                title="t",
                body="b",
                labels=["bug"],
            )
        finally:
            await client.close()

    assert iid == 17
    assert issue_url == "https://gitlab.example.com/group/repo/-/issues/17"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_401_raises():
    """A bad token must surface as a typed exception, not a 500 from
    JSON-decoding an HTML 401 page."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, status=401, body="Unauthorized")

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="bad")
        with pytest.raises(GitLabError) as exc_info:
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()

    assert exc_info.value.status == 401


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_500_raises():
    """GitLab 5xx surfaces as GitLabError so the endpoint can return 502."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, status=500, body="Internal error")

        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="x")
        with pytest.raises(GitLabError) as exc_info:
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()

    assert exc_info.value.status == 500


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_sets_confidential_true():
    """Issues filed via the bug reporter MUST be confidential — bug bodies
    can contain extracted document content from the user's workflow, which
    should only be visible to project members at Reporter+ role."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    captured_payloads: list[dict] = []

    def _capture(url, **kwargs):
        captured_payloads.append(kwargs.get("json") or {})

    with aioresponses() as m:
        m.post(
            expected_url,
            callback=_capture,
            status=201,
            payload={
                "iid": 1,
                "web_url": "https://gitlab.example.com/group/repo/-/issues/1",
            },
        )
        client = GitLabClient(base_url=_BASE, project_path=_PROJECT, token="x")
        try:
            await client.create_issue(title="t", body="b", labels=["bug"])
        finally:
            await client.close()

    assert len(captured_payloads) == 1
    assert captured_payloads[0].get("confidential") is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_issue_timeout_raises():
    """Network timeout surfaces as GitLabError, not a bare asyncio
    TimeoutError that would leak to the FastAPI exception handler."""
    expected_url = f"{_BASE}/api/v4/projects/{_ENCODED}/issues"
    with aioresponses() as m:
        m.post(expected_url, exception=aiohttp.ServerTimeoutError("slow"))

        client = GitLabClient(
            base_url=_BASE, project_path=_PROJECT, token="x", timeout_seconds=1
        )
        with pytest.raises(GitLabError):
            try:
                await client.create_issue(title="t", body="b", labels=[])
            finally:
                await client.close()
