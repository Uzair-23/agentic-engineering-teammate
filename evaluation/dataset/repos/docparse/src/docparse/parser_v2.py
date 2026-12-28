"""Streaming block parser v2 (preserves hard line breaks)."""

from __future__ import annotations


def normalize_paragraphs_v2(text: str) -> list[str]:
    """Split text on two or more newlines while preserving intentional line breaks."""
    paragraphs: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            if current:
                paragraphs.append("\n".join(current))
                current = []
        else:
            current.append(line.rstrip())
    if current:
        paragraphs.append("\n".join(current))
    return paragraphs
