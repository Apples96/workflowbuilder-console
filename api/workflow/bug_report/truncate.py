"""String truncation with a stable marker line.

Keeps the bug-report issue body bounded even when individual cell outputs or
tracebacks are huge. The marker line preserves the original size so a reader
(human or LLM) knows how much was dropped."""

from typing import Optional


def truncate_text(text: Optional[str], limit: int) -> Optional[str]:
    """If ``text`` exceeds ``limit`` chars, cut to ``limit // 2`` and append
    a marker line. Returns the input unchanged otherwise (including ``None``)."""
    if text is None:
        return None
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    return f"{head}\n...truncated, {len(text)} bytes total"
