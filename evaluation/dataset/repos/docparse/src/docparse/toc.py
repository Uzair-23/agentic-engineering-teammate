"""Markdown heading extraction and table-of-contents rendering."""

from __future__ import annotations

from dataclasses import dataclass

from docparse.frontmatter import parse_frontmatter
from docparse.slug import slugify


@dataclass(frozen=True)
class Heading:
    """Extracted Markdown ATX heading."""

    level: int
    title: str
    anchor: str


def extract_headings(markdown: str) -> list[Heading]:
    """Extract ATX headings (`#`..`######`) from Markdown, skipping fenced code blocks."""
    headings: list[Heading] = []
    seen_counts: dict[str, int] = {}
    in_fence = False

    for line in markdown.splitlines():
        stripped = line.strip()
        # Bug (mfb-02 part 2): only toggles fence on exact "```", ignoring "```python" etc.
        if stripped == "```":
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped.startswith("#"):
            continue

        hashes, _, title_part = stripped.partition(" ")
        if not hashes or any(ch != "#" for ch in hashes) or len(hashes) > 6:
            continue
        title = title_part.strip()
        if not title:
            continue

        base_anchor = slugify(title)
        if not base_anchor:
            continue
        count = seen_counts.get(base_anchor, 0)
        seen_counts[base_anchor] = count + 1
        # Bug (bug-05): uses count + 1 on first duplicate (producing "-2" instead of "-1").
        anchor = base_anchor if count == 0 else f"{base_anchor}-{count + 1}"
        headings.append(Heading(level=len(hashes), title=title, anchor=anchor))

    return headings


def render_toc(headings: list[Heading], *, max_depth: int = 3) -> str:
    """Render headings up to `max_depth` as an indented Markdown bullet list."""
    if max_depth < 1:
        raise ValueError("max_depth must be >= 1")
    lines: list[str] = []
    for h in headings:
        if h.level > max_depth:
            continue
        indent = "  " * (h.level - 1)
        lines.append(f"{indent}- [{h.title}](#{h.anchor})")
    return "\n".join(lines)


def document_outline(markdown: str, *, max_depth: int = 3) -> tuple[dict[str, str], str]:
    """Extract frontmatter and render the TOC from the Markdown body."""
    meta, body = parse_frontmatter(markdown)
    headings = extract_headings(body)
    return meta, render_toc(headings, max_depth=max_depth)
