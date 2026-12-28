"""URL-safe slug generation utilities."""

from __future__ import annotations

import re
import unicodedata

_NON_ALNUM_RE = re.compile(r"[^a-z0-9-]+")
_WHITESPACE_RE = re.compile(r"\s+")


def slugify(text: str, *, max_length: int | None = None) -> str:
    """Convert text to a lowercase ASCII hyphenated slug."""
    if max_length is not None and max_length <= 0:
        raise ValueError("max_length must be positive")

    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower().strip()
    if not ascii_text:
        return ""

    # Bug (pi-02): replaces whitespace with '-' and strips non-alnum, but does NOT
    # collapse consecutive hyphens when punctuation + spaces are adjacent (e.g. "A - B").
    hyphenated = _WHITESPACE_RE.sub("-", ascii_text)
    cleaned = _NON_ALNUM_RE.sub("", hyphenated).strip("-")

    if max_length is not None and len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip("-")
    return cleaned
