"""Models — validation guards against bloated or malformed payloads from
a malicious or buggy client. The Pydantic limits are the enforcement boundary."""

import pytest
from pydantic import ValidationError

from api.models import (
    BugReportRequest,
    BugReportEnv,
    ConsoleError,
    NetworkFailure,
)


def _valid_env():
    return BugReportEnv(
        url="http://localhost",
        user_agent="UA",
        viewport="800x600",
        app_version="abc1234",
        timestamp_iso="2026-05-14T12:00:00Z",
    )


@pytest.mark.unit
def test_request_min_description_length():
    """A 9-char description must be rejected — too short to be a useful bug
    report and could be accidental form submission."""
    with pytest.raises(ValidationError):
        BugReportRequest(description="too short", env=_valid_env())


@pytest.mark.unit
def test_request_max_description_length():
    """A 10001-char description must be rejected so issues stay readable
    in GitLab and a malicious client can't bloat the body."""
    with pytest.raises(ValidationError):
        BugReportRequest(description="x" * 10001, env=_valid_env())


@pytest.mark.unit
def test_console_errors_capped_at_20():
    """More than 20 console errors gets rejected — clients are expected to
    cap their ring buffer at 20, so this catches non-conforming clients."""
    errors = [ConsoleError(ts="t", message="m") for _ in range(21)]
    with pytest.raises(ValidationError):
        BugReportRequest(description="x" * 20, console_errors=errors, env=_valid_env())


@pytest.mark.unit
def test_console_error_message_max_length():
    """An individual console error message larger than 4000 chars gets rejected,
    so issues stay readable and bounded."""
    with pytest.raises(ValidationError):
        ConsoleError(ts="t", message="x" * 4001)


@pytest.mark.unit
def test_network_failure_response_excerpt_max_length():
    """Network failure response excerpts cap at 2000 chars (frontend caps at
    500 but a misbehaving client could send more)."""
    with pytest.raises(ValidationError):
        NetworkFailure(
            ts="t",
            method="GET",
            url="http://x",
            status=500,
            response_excerpt="x" * 2001,
        )


@pytest.mark.unit
def test_minimum_valid_payload_round_trips():
    """A minimally valid payload — just description + env — must validate
    so users without an active workflow can still report bugs."""
    req = BugReportRequest(description="this is a real bug report", env=_valid_env())
    assert req.title is None
    assert req.workflow_id is None
    assert req.console_errors == []
    assert req.network_failures == []
