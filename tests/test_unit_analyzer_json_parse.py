"""Unit tests for ``api/workflow/core/analyzer.py`` JSON parsing.

This module runs at deploy-web time (``web_gateway.register`` calls it) and
at MCP-package generation. The Claude response is parsed via a fragile
fence-stripping path:

    if response_text.startswith("```"):
        response_text = response_text.split("```")[1]
        if response_text.startswith("json"):
            response_text = response_text[4:]
        response_text = response_text.strip()

A response shape Claude can plausibly produce — ``"```\\njson\\n{...}\\n```"``
with a newline after the fence — would mis-slice and yield invalid JSON.
Failures here block deploys, so we want every realistic shape covered.

Tests stub out the Anthropic client; they never touch the network.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.workflow.core import analyzer

pytestmark = pytest.mark.unit


def _stub_anthropic_response(text: str):
    """Build the minimal response shape the analyzer reads.

    The real client returns ``response.content[0].text`` — anything else on
    the response is irrelevant to the parser, so a SimpleNamespace pair is
    enough.
    """
    return SimpleNamespace(content=[SimpleNamespace(text=text)])


@pytest.fixture
def stub_client(monkeypatch):
    """Replace the lazy-singleton Anthropic client with an AsyncMock.

    The fixture yields the mock itself so individual tests can set the
    return value of ``messages.create`` per scenario.
    """
    fake = SimpleNamespace(messages=SimpleNamespace(create=AsyncMock()))

    def _get():
        return fake

    monkeypatch.setattr(analyzer, "_get_async_client", _get)
    # Reset the singleton so subsequent tests do not see the fake client.
    monkeypatch.setattr(analyzer, "_async_client", None)
    return fake


# ---------------------------------------------------------------------------
# Happy-path JSON shapes Claude actually produces
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_clean_json_response_is_parsed(stub_client):
    """The 'no markdown' instructed-output case."""
    payload = (
        '{"workflow_name": "X", "workflow_description": "Y", '
        '"requires_text_input": true, "requires_files": false}'
    )
    stub_client.messages.create.return_value = _stub_anthropic_response(payload)

    config = await analyzer.analyze_workflow_for_ui("code", "X", "Y")
    assert config["workflow_name"] == "X"
    assert config["workflow_description"] == "Y"
    assert config["requires_text_input"] is True
    assert config["requires_files"] is False


@pytest.mark.asyncio
async def test_json_in_python_fence_is_parsed(stub_client):
    """Claude often wraps JSON in ``\\`\\`\\`json\\n...\\n\\`\\`\\```."""
    payload = '```json\n{"requires_text_input": true, "requires_files": true}\n```'
    stub_client.messages.create.return_value = _stub_anthropic_response(payload)

    config = await analyzer.analyze_workflow_for_ui("code", "Wf", "desc")
    assert config["requires_text_input"] is True
    assert config["requires_files"] is True


@pytest.mark.asyncio
async def test_json_in_bare_fence_is_parsed(stub_client):
    """Plain ``\\`\\`\\`\\n...\\n\\`\\`\\``` (no language tag)."""
    payload = '```\n{"requires_files": true}\n```'
    stub_client.messages.create.return_value = _stub_anthropic_response(payload)

    config = await analyzer.analyze_workflow_for_ui("code", "Wf", "desc")
    assert config["requires_files"] is True


# ---------------------------------------------------------------------------
# Defaults — partial responses must still produce a usable config
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_defaults_are_filled_when_response_partial(stub_client):
    """A response that only declares ``requires_text_input`` must inherit the
    workflow_name, workflow_description, and ``requires_files`` defaults so
    the downstream UI doesn't crash on missing keys."""
    payload = '{"requires_text_input": false}'
    stub_client.messages.create.return_value = _stub_anthropic_response(payload)

    config = await analyzer.analyze_workflow_for_ui(
        workflow_code="code",
        workflow_name="Inherited Name",
        workflow_description="Inherited description",
    )
    assert config["workflow_name"] == "Inherited Name"
    assert config["workflow_description"] == "Inherited description"
    assert config["requires_text_input"] is False
    assert config["requires_files"] is False  # default


# ---------------------------------------------------------------------------
# Failure modes — must raise a clean Exception, not IndexError
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invalid_json_raises_clear_error_not_indexerror(stub_client):
    """A malformed payload must surface as the analyzer's own exception so the
    web-gateway error path can present an HTTP 500 with a message — not bubble
    a Python ``IndexError`` from the fence-strip code path."""
    stub_client.messages.create.return_value = _stub_anthropic_response("not even json")

    with pytest.raises(Exception) as excinfo:
        await analyzer.analyze_workflow_for_ui("code", "X", "Y")
    # Must be the analyzer's wrapped error, not a raw IndexError.
    assert "Failed to analyze workflow with Claude" in str(excinfo.value)
    assert not isinstance(excinfo.value, IndexError)


@pytest.mark.asyncio
async def test_fenced_response_with_unclosed_fence_does_not_indexerror(stub_client):
    """Pathological case: the closing fence is missing entirely. The
    fence-strip path indexes ``[1]`` after ``split('\\`\\`\\`')`` — that index
    must not be out of range when only one fence is present."""
    payload = "```json\n{\"a\": 1}"
    stub_client.messages.create.return_value = _stub_anthropic_response(payload)

    # Whatever the outcome (parse-success or wrapped failure), it must NOT
    # leak an IndexError. A successful parse is fine; a wrapped Exception
    # is fine; an IndexError is the regression.
    try:
        await analyzer.analyze_workflow_for_ui("code", "X", "Y")
    except Exception as e:
        assert not isinstance(e, IndexError), (
            "fence-strip on a single-fence response leaked an IndexError"
        )


# ---------------------------------------------------------------------------
# generate_simple_description — sibling helper, has its own fallback contract
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_generate_simple_description_strips_surrounding_quotes(stub_client):
    """Claude often quotes its single-sentence answers. The trim is a small
    contract that downstream UIs depend on — pin it."""
    stub_client.messages.create.return_value = _stub_anthropic_response('"A short summary."')
    out = await analyzer.generate_simple_description("technical desc", "Wf")
    assert out == "A short summary."


@pytest.mark.asyncio
async def test_generate_simple_description_truncates_to_300_chars(stub_client):
    """Cap on length protects the deploy UI's layout from a runaway response."""
    long = "x" * 500
    stub_client.messages.create.return_value = _stub_anthropic_response(long)
    out = await analyzer.generate_simple_description("technical desc", "Wf")
    assert len(out) <= 300
    assert out.endswith("...")


@pytest.mark.asyncio
async def test_generate_simple_description_falls_back_when_api_fails(stub_client):
    """API failure must NOT propagate — the deploy must succeed even when
    description generation breaks. Fallback uses the first line of the input."""
    stub_client.messages.create.side_effect = Exception("boom")

    out = await analyzer.generate_simple_description(
        "First line.\nSecond line.", "Wf"
    )
    assert out == "First line."
