"""Truncation keeps issue bodies readable in GitLab and bounds the byte size
of every field. Cell outputs in particular can be 20-100KB."""

import pytest

from api.workflow.bug_report.truncate import truncate_text


@pytest.mark.unit
def test_short_text_passes_through():
    """Text under the limit must not be touched at all — no marker appended."""
    assert truncate_text("hello world", limit=5000) == "hello world"


@pytest.mark.unit
def test_long_text_truncated_to_half_with_suffix():
    """Text over the limit is cut to ``limit // 2`` and gets a marker line
    with the original byte count, so the LLM debugger knows real size."""
    text = "x" * 5001
    out = truncate_text(text, limit=5000)
    assert out.startswith("x" * 2500)
    assert "truncated" in out
    assert "5001" in out
    assert len(out) < 5001  # smaller than original


@pytest.mark.unit
def test_truncation_marker_exact_format():
    """The marker line is parsed by humans and the LLM debugger — keep it
    stable so downstream tooling doesn't break."""
    text = "abc" * 10000  # 30000 chars
    out = truncate_text(text, limit=5000)
    assert out.endswith("...truncated, 30000 bytes total")


@pytest.mark.unit
def test_handles_none():
    """None passes through — caller-side convenience."""
    assert truncate_text(None, limit=5000) is None


@pytest.mark.unit
def test_handles_empty():
    """Empty string passes through unchanged."""
    assert truncate_text("", limit=5000) == ""
