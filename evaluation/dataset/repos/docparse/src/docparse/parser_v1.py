"""Legacy Markdown inline parser v1 (single-line trim semantics)."""

from __future__ import annotations


def normalize_paragraphs_v1(text: str) -> list[str]:
    """Split text on blank lines and collapse internal newlines with single spaces."""
    blocks = [block.strip() for block in text.split("\n\n")]
    return [" ".join(line.strip() for line in block.splitlines()) for block in blocks if block]
