"""Markdown → typed block tree. Hand-rolled to keep the dependency surface
small and to give the PDF and DOCX renderers a uniform input shape.

Supported constructs (the subset workflows actually emit):
- ATX headings ``#`` … ``####``
- Paragraphs (consecutive non-empty lines, joined with single spaces)
- Bullet lists (``-``, ``*``, ``•`` prefixes)
- Pipe tables with ``|---|`` separator rows
- Fenced code blocks (triple backtick)
- Horizontal rules (3+ dashes)

Inline markers (``**bold**``, ``*italic*``, single backtick code) are passed
through verbatim. The renderer-specific code is responsible for styling them
because reportlab and python-docx have different inline APIs.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Heading:
    level: int
    text: str


@dataclass
class Paragraph:
    text: str


@dataclass
class BulletList:
    items: list[str] = field(default_factory=list)


@dataclass
class Table:
    headers: list[str]
    rows: list[list[str]]


@dataclass
class CodeBlock:
    text: str


@dataclass
class HorizontalRule:
    pass


Block = Heading | Paragraph | BulletList | Table | CodeBlock | HorizontalRule


def _split_table_row(line: str) -> list[str]:
    inner = line.strip().strip("|")
    return [c.strip() for c in inner.split("|")]


def _is_table_separator(cells: list[str]) -> bool:
    return bool(cells) and all(c and set(c) <= set("-:") for c in cells)


def parse(text: str) -> list[Block]:
    """Parse ``text`` into a list of typed blocks.

    Empty input returns an empty list. Whitespace-only input returns an
    empty list too — neither produces stray blocks the renderer would
    have to filter.
    """
    if not text or not text.strip():
        return []

    lines = text.splitlines()
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line — block separator.
        if not stripped:
            i += 1
            continue

        # Fenced code block.
        if stripped.startswith("```"):
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            blocks.append(CodeBlock(text="\n".join(buf)))
            continue

        # Horizontal rule.
        if set(stripped) <= {"-"} and len(stripped) >= 3:
            blocks.append(HorizontalRule())
            i += 1
            continue

        # Headings.
        if stripped.startswith("#"):
            level = 0
            while level < len(stripped) and stripped[level] == "#":
                level += 1
            if 1 <= level <= 4 and level < len(stripped) and stripped[level] == " ":
                blocks.append(Heading(level=level, text=stripped[level + 1 :].strip()))
                i += 1
                continue

        # Pipe table — needs current line shaped like ``| ... |`` AND a
        # separator row immediately below. Without the separator we treat the
        # line as a paragraph.
        if stripped.startswith("|") and stripped.endswith("|") and i + 1 < n:
            sep_cells = _split_table_row(lines[i + 1])
            if _is_table_separator(sep_cells):
                headers = _split_table_row(line)
                rows: list[list[str]] = []
                i += 2
                while (
                    i < n
                    and lines[i].strip().startswith("|")
                    and lines[i].strip().endswith("|")
                ):
                    rows.append(_split_table_row(lines[i]))
                    i += 1
                blocks.append(Table(headers=headers, rows=rows))
                continue

        # Bullet list.
        if stripped[:2] in ("- ", "* ") or stripped.startswith("• "):
            items: list[str] = []
            while i < n:
                s = lines[i].strip()
                if s[:2] in ("- ", "* "):
                    items.append(s[2:].strip())
                elif s.startswith("• "):
                    items.append(s[2:].strip())
                else:
                    break
                i += 1
            blocks.append(BulletList(items=items))
            continue

        # Paragraph: consume consecutive non-empty, non-special lines.
        para: list[str] = [stripped]
        i += 1
        while i < n:
            s = lines[i].strip()
            if not s:
                break
            if s.startswith("#") or s.startswith("```") or s.startswith("|"):
                break
            if s[:2] in ("- ", "* ") or s.startswith("• "):
                break
            if set(s) <= {"-"} and len(s) >= 3:
                break
            para.append(s)
            i += 1
        blocks.append(Paragraph(text=" ".join(para)))

    return blocks
