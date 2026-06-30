"""Thin async GitLab client — only does what the bug reporter needs.

Single method ``create_issue`` against
``POST /api/v4/projects/<urlencoded-path>/issues``. Uses ``PRIVATE-TOKEN``
header per GitLab API v4 contract."""

import asyncio
from typing import List, Optional, Tuple
from urllib.parse import quote

import aiohttp


class GitLabError(Exception):
    """Raised when GitLab returns non-2xx or the request fails."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitLab error {status}: {message}")
        self.status = status
        self.message = message


class GitLabClient:
    """Async aiohttp client scoped to a single GitLab project."""

    def __init__(
        self,
        base_url: str,
        project_path: str,
        token: str,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.project_path = project_path
        self.token = token
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def create_issue(
        self, title: str, body: str, labels: List[str]
    ) -> Tuple[str, int]:
        """Create an issue; return ``(web_url, iid)``. Raises GitLabError
        on non-2xx or connection failure."""
        encoded = quote(self.project_path, safe="")
        url = f"{self.base_url}/api/v4/projects/{encoded}/issues"
        headers = {"PRIVATE-TOKEN": self.token}
        payload = {
            "title": title,
            "description": body,
            "labels": ",".join(labels) if labels else "",
            # Bug reports may include workflow state with extracted document
            # content (PII). Confidential issues are only visible to project
            # members at Reporter+ — defense-in-depth on top of redaction.
            "confidential": True,
        }
        session = await self._get_session()
        try:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise GitLabError(status=resp.status, message=text[:500])
                data = await resp.json()
                return data["web_url"], int(data["iid"])
        except aiohttp.ClientError as e:
            raise GitLabError(status=0, message=str(e)) from e
        except asyncio.TimeoutError as e:
            raise GitLabError(status=0, message="timeout") from e
