"""Why: PDF and DOCX renderers consume the same block tree. The parser is the
single source of inline-content truth between the two formats — its output
shape is a contract."""
import pytest

from api.reporting.markdown import (
    BulletList,
    CodeBlock,
    Heading,
    HorizontalRule,
    Paragraph,
    Table,
    parse,
)

pytestmark = pytest.mark.unit


def test_heading_levels_one_through_four():
    """Why: workflows produce H1-H4; lower levels are clamped/absent and the
    renderer must not see surprise levels."""
    blocks = parse("# A\n## B\n### C\n#### D")
    assert [type(b) for b in blocks] == [Heading, Heading, Heading, Heading]
    assert [b.level for b in blocks] == [1, 2, 3, 4]
    assert [b.text for b in blocks] == ["A", "B", "C", "D"]


def test_paragraph_groups_consecutive_lines():
    """Why: prose paragraphs span multiple lines but render as one block; a
    naive line-per-block parser would over-fragment the layout."""
    blocks = parse("hello\nworld\n\nnext para")
    paragraphs = [b for b in blocks if isinstance(b, Paragraph)]
    assert len(paragraphs) == 2
    assert paragraphs[0].text == "hello world"
    assert paragraphs[1].text == "next para"


def test_bullet_list_collects_items():
    """Why: bullet lists must be one Block, not N — renderers space-list
    items together, not as standalone paragraphs."""
    blocks = parse("- one\n- two\n- three")
    lists = [b for b in blocks if isinstance(b, BulletList)]
    assert len(lists) == 1
    assert lists[0].items == ["one", "two", "three"]


def test_table_captures_header_and_rows():
    """Why: tables must render as real PDF/DOCX tables, not raw `|` text;
    parser feeds renderers the header/rows split they need."""
    md = "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"
    blocks = parse(md)
    tables = [b for b in blocks if isinstance(b, Table)]
    assert len(tables) == 1
    assert tables[0].headers == ["a", "b"]
    assert tables[0].rows == [["1", "2"], ["3", "4"]]


def test_code_block_preserves_whitespace():
    """Why: code blocks are monospaced verbatim; collapsing whitespace would
    silently corrupt indentation in user-visible output."""
    md = "```\n  def f():\n      return 1\n```"
    blocks = parse(md)
    code = [b for b in blocks if isinstance(b, CodeBlock)]
    assert len(code) == 1
    assert code[0].text == "  def f():\n      return 1"


def test_horizontal_rule_emitted():
    """Why: rules separate sections inside the final-result block; renderers
    rely on this block to draw a divider."""
    blocks = parse("para\n\n---\n\nafter")
    assert any(isinstance(b, HorizontalRule) for b in blocks)


def test_inline_bold_and_italic_preserved_as_markers():
    """Why: inline spans render with format-specific styling; parser passes
    the raw markers through and each renderer applies its own style."""
    blocks = parse("plain **bold** and *italic* text")
    assert isinstance(blocks[0], Paragraph)
    assert "**bold**" in blocks[0].text
    assert "*italic*" in blocks[0].text


def test_empty_input_returns_empty_list():
    """Why: every cell may produce an empty value; the parser must not crash."""
    assert parse("") == []
    assert parse("   \n\n  ") == []
