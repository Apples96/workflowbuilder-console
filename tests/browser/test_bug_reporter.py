"""Browser — one Playwright scenario that exercises the floating button,
modal, and submit handler end-to-end. GitLab is mocked at the Python level
via the ``_mock_gitlab_app`` shim, so the test stays offline."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator, Tuple

import pytest

from tests.browser.conftest import _start_backend


@pytest.fixture
def backend_with_mock_gitlab() -> Iterator[Tuple[str, Path]]:
    """Boots uvicorn against the GitLab-mocking shim, with GITLAB_TOKEN set so
    the endpoint passes its configuration check."""
    with _start_backend(
        env_overrides={"GITLAB_TOKEN": "test-token-stub"},
        app_target="tests.browser._mock_gitlab_app:app",
    ) as result:
        yield result


def test_bug_reporter_round_trip(backend_with_mock_gitlab, configured_page):
    """User opens the modal, types a description, submits, and sees the
    GitLab issue URL. The backend is real (the FAB, modal, submit handler,
    and /api/bug-report route all execute); only the outbound GitLab call
    is stubbed at the Python level."""
    base_url, _ = backend_with_mock_gitlab
    page = configured_page
    page.go(base_url)

    page.click("#bugReporterFab")
    page.fill("#bugDescription", "An automated browser test report — please ignore.")
    page.click("#bugSubmitBtn")

    page.wait_for_selector(
        "#bugReporterDoneView:not([hidden])",
        timeout=10_000,
    )
    href = page.locator("#bugIssueLink").get_attribute("href")
    assert href and "/issues/99" in href
