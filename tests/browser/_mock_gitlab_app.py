"""Test shim — wraps the real FastAPI app but stubs GitLabClient.create_issue
so the browser test for the bug-reporter doesn't need a real GitLab token.

Pattern matches ``_no_auth_app.py``: we mutate module-level state AFTER
``api.main`` imports run, then re-export ``app`` for uvicorn.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock

os.environ.setdefault("GITLAB_TOKEN", "test-token-stub")

import api.main as _main  # noqa: E402

_main.GitLabClient.create_issue = AsyncMock(  # type: ignore[method-assign]
    return_value=("https://gitlab.example.com/x/-/issues/99", 99)
)

app = _main.app
