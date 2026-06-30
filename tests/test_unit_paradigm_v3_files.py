"""Unit tests for the v3 migration of ``ParadigmClient`` file operations.

Regression guard for the upload 403 bug: the live backend used to upload via
``POST /api/v2/files`` with no workspace, which defaults to the *company*
workspace and returns ``403 Permission denied`` for users without
company-workspace write rights. The fix moves uploads to ``POST /api/v3/files``
and targets the caller's *personal* workspace by default (the one a user can
always write to). These tests pin that behaviour so it can't silently regress
back to v2 / the company default.

The aiohttp layer is faked at ``_get_session`` so the tests need no network and
no API key — they assert which endpoints are hit, that ``workspace_id`` is sent,
and that real v3 response shapes still validate into the response models.
"""

import json

import pytest

from api.models import FileInfoResponse, FileUploadResponse
from api.paradigm_client import ParadigmClient

pytestmark = pytest.mark.unit


class _FakeResp:
    """Async-context-manager stand-in for an aiohttp response."""

    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def text(self):
        return json.dumps(self._payload)

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """Records requests and replies from a ``(METHOD, url_substring) -> resp`` map."""

    def __init__(self, routes):
        self._routes = routes
        self.calls = []  # list of (method, url, data_or_params)

    closed = False

    async def close(self):
        pass

    def _match(self, method, url):
        for (m, substr), resp in self._routes.items():
            if m == method and substr in url:
                return resp
        raise AssertionError(f"No fake route for {method} {url}")

    def post(self, url, data=None, headers=None, **kw):
        self.calls.append(("POST", url, data))
        return self._match("POST", url)

    def get(self, url, params=None, headers=None, **kw):
        self.calls.append(("GET", url, params))
        return self._match("GET", url)

    def delete(self, url, headers=None, **kw):
        self.calls.append(("DELETE", url, None))
        return self._match("DELETE", url)


def _formdata_value(data, name):
    """Pull a field value out of an aiohttp ``FormData`` by field name."""
    for type_options, _headers, value in data._fields:
        if type_options.get("name") == name:
            return value
    return None


# A realistic POST /api/v3/files 201 body (trimmed): note it has NO `bytes` and
# NO `purpose`, and `created_at` is an ISO string — the exact shape that broke
# the old v2-only response models.
_V3_UPLOAD_BODY = {
    "id": 123,
    "filename": "doc.pdf",
    "workspace": {"id": 7, "name": "Personal", "workspace_type": "personal"},
    "extension": "pdf",
    "created_at": "2026-06-24T10:00:00Z",
    "updated_at": "2026-06-24T10:00:00Z",
    "total_pages": 3,
    "tags": [],
    "upload_session_uuid": "abc-123",
    "status": "pending",
}

_WORKSPACES_BODY = {
    "results": [
        {"id": 1, "name": "ACME", "workspace_type": "company"},
        {"id": 7, "name": "Personal", "workspace_type": "personal"},
    ]
}


@pytest.mark.asyncio
async def test_upload_targets_v3_and_resolves_personal_workspace():
    """Default upload must hit /api/v3/files and write to the *personal*
    workspace (id 7), never the company workspace (id 1) — that is the 403 fix."""
    client = ParadigmClient(api_key="test-key")
    session = _FakeSession(
        {
            ("GET", "/api/v3/workspaces"): _FakeResp(200, _WORKSPACES_BODY),
            ("POST", "/api/v3/files"): _FakeResp(201, _V3_UPLOAD_BODY),
        }
    )
    client._session = session

    result = await client.upload_file(file_content=b"%PDF-1.4", filename="doc.pdf")

    assert result["id"] == 123
    methods_urls = [(m, u) for m, u, _ in session.calls]
    assert any(m == "POST" and u.endswith("/api/v3/files") for m, u in methods_urls), (
        "upload must POST to the v3 files endpoint, not v2"
    )
    assert any(m == "GET" and "/api/v3/workspaces" in u for m, u in methods_urls), (
        "with no workspace pinned, upload must auto-discover the workspace"
    )

    post_data = next(d for m, _u, d in session.calls if m == "POST")
    assert _formdata_value(post_data, "workspace_id") == "7", (
        "must upload to the personal workspace (7), not the company one (1)"
    )
    assert _formdata_value(post_data, "purpose") is None, (
        "v3 keys uploads by workspace_id; the v2 `purpose` field must be gone"
    )


@pytest.mark.asyncio
async def test_explicit_workspace_skips_discovery():
    """A pinned workspace_id (e.g. LIGHTON_WORKSPACE_ID) must be used verbatim
    and must not trigger a workspaces lookup."""
    client = ParadigmClient(api_key="test-key", workspace_id=42)
    session = _FakeSession({("POST", "/api/v3/files"): _FakeResp(201, _V3_UPLOAD_BODY)})
    client._session = session

    await client.upload_file(file_content=b"x", filename="doc.pdf")

    assert all("/api/v3/workspaces" not in u for _m, u, _d in session.calls), (
        "an explicit workspace_id must not cause a workspace discovery call"
    )
    post_data = next(d for m, _u, d in session.calls if m == "POST")
    assert _formdata_value(post_data, "workspace_id") == "42"


@pytest.mark.asyncio
async def test_get_and_delete_use_v3_endpoints():
    """get_file / delete_file must address the v3 files resource so they stay
    consistent with where uploads now land."""
    client = ParadigmClient(api_key="test-key")
    session = _FakeSession(
        {
            ("GET", "/api/v3/files/123"): _FakeResp(200, _V3_UPLOAD_BODY),
            ("DELETE", "/api/v3/files/123"): _FakeResp(204, {}),
        }
    )
    client._session = session

    await client.get_file(123)
    assert await client.delete_file(123) is True

    urls = [u for _m, u, _d in session.calls]
    assert all("/api/v2/files" not in u for u in urls), "no file op may use v2"
    assert any("/api/v3/files/123" in u for u in urls)


def test_v3_upload_body_validates_into_response_models():
    """The v3 upload body (no `bytes`, no `purpose`, ISO `created_at`) must
    validate — the models previously required those v2-only fields and would
    have raised, turning a successful upload into a 500."""
    upload = FileUploadResponse(**_V3_UPLOAD_BODY)
    assert upload.id == 123
    assert upload.bytes is None  # v3 omits it; must not be required
    assert upload.created_at == "2026-06-24T10:00:00Z"  # ISO string, not int

    info = FileInfoResponse(**_V3_UPLOAD_BODY)
    assert info.purpose is None  # v3 omits it; must not be required
