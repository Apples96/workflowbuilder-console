"""Unit tests for the enhancer's user-content assembly (str vs document blocks).

``WorkflowEnhancer.enhance_workflow_description`` now accepts either typed text
(a ``str``) or a list of Claude content blocks (an uploaded PDF/Word document).
This is the central backend change of the document-upload feature, so its
assembly contract is worth pinning directly:

- a string is wrapped as a single ``"Raw workflow description: …"`` text block
  (unchanged behavior — text inputs must take the identical path as before);
- a block list is forwarded as-is so the native ``document`` block reaches Claude;
- ``output_example`` is appended as a trailing text block in both shapes;
- an empty enhancement for a *document* fails loudly (no placeholder), while a
  *text* input falls back to the original text.

The Anthropic client is faked — no network, no key.
"""

from __future__ import annotations

import pytest

from api.workflow.core.enhancer import WorkflowEnhancer

pytestmark = pytest.mark.unit


class _Block:
    def __init__(self, text: str):
        self.type = "text"
        self.text = text


class _Resp:
    def __init__(self, text: str):
        self.content = [_Block(text)]


class _FakeMessages:
    """Captures the create() kwargs and returns a canned response."""

    def __init__(self, captured: dict, reply: str):
        self._captured = captured
        self._reply = reply

    def create(self, **kwargs):
        self._captured.update(kwargs)
        return _Resp(self._reply)


class _FakeClient:
    def __init__(self, captured: dict, reply: str):
        self.messages = _FakeMessages(captured, reply)


def _enhancer(captured: dict, reply: str = "ENHANCED OUTPUT") -> WorkflowEnhancer:
    """An enhancer with a faked client and a stubbed system prompt (no file load)."""
    enh = WorkflowEnhancer.__new__(WorkflowEnhancer)
    enh.anthropic_client = _FakeClient(captured, reply)
    enh._enhancement_prompt = "SYSTEM PROMPT"
    return enh


def _sent_content(captured: dict) -> list:
    return captured["messages"][0]["content"]


async def test_string_input_wrapped_as_single_text_block():
    """Typed text must reach Claude wrapped exactly as before — one text block
    prefixed 'Raw workflow description:' — so existing behavior is unchanged."""
    captured: dict = {}
    await _enhancer(captured).enhance_workflow_description("search then summarize")
    content = _sent_content(captured)
    assert content == [
        {"type": "text", "text": "Raw workflow description: search then summarize"}
    ]


async def test_document_blocks_forwarded_verbatim():
    """An uploaded document's content blocks must be passed through unchanged so
    the native PDF document block (with its base64 payload) reaches Claude."""
    captured: dict = {}
    blocks = [
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": "QQ==",
            },
        },
        {
            "type": "text",
            "text": "The workflow description is contained in the attached document.",
        },
    ]
    await _enhancer(captured).enhance_workflow_description(list(blocks))
    assert _sent_content(captured) == blocks


async def test_output_example_appended_for_both_shapes():
    """The output example must be appended as a trailing text block regardless of
    whether the input was text or a document."""
    captured_text: dict = {}
    await _enhancer(captured_text).enhance_workflow_description(
        "do x", output_example="FINAL: a table"
    )
    text_content = _sent_content(captured_text)
    assert len(text_content) == 2
    assert "USER-PROVIDED OUTPUT EXAMPLE" in text_content[-1]["text"]
    assert "FINAL: a table" in text_content[-1]["text"]

    captured_doc: dict = {}
    await _enhancer(captured_doc).enhance_workflow_description(
        [{"type": "text", "text": "doc"}], output_example="FINAL: a table"
    )
    doc_content = _sent_content(captured_doc)
    assert doc_content[-1]["text"].startswith("\n\n## USER-PROVIDED OUTPUT EXAMPLE")


async def test_empty_result_for_document_fails_loudly():
    """An empty enhancement for a document has no faithful fallback — it must
    raise, not feed a placeholder string into the planner (CLAUDE.md: fail loudly)."""
    captured: dict = {}
    enh = _enhancer(captured, reply="   ")  # whitespace → empty after strip()
    with pytest.raises(Exception) as exc:
        await enh.enhance_workflow_description([{"type": "text", "text": "doc"}])
    assert "empty" in str(exc.value).lower()


async def test_empty_result_for_text_falls_back_to_original():
    """Empty enhancement for typed text reuses the original text (a faithful
    fallback) rather than failing — the text IS the real description."""
    captured: dict = {}
    enh = _enhancer(captured, reply="")
    result = await enh.enhance_workflow_description("my original description")
    assert result["enhanced_description"] == "my original description"
