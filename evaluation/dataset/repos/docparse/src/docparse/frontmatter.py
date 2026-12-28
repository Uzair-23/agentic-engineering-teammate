"""Simple key-value frontmatter parser for Markdown documents."""

from __future__ import annotations


def _parse_kv_lines(header_block: str) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for raw_line in header_block.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        # Bug (mis-02): split(":") without maxsplit=1 crashes on colons in values.
        key, value = stripped.split(":")
        metadata[key.strip()] = value.strip()
    return metadata


def extract_body(text: str) -> str:
    """Return the Markdown body after YAML-style `---` frontmatter, if present."""
    _, body = parse_frontmatter(text)
    return body


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse leading `---` delimited frontmatter and return `(metadata, body)`."""
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text

    # Bug (bug-04 & mfb-02 part 1): splitting on raw "---" and taking parts[2]
    # truncates the body at the first Markdown horizontal rule "---".
    parts = text.split("---")
    if len(parts) < 3:
        return {}, text
    header_block = parts[1]
    body = parts[2]
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    return _parse_kv_lines(header_block), body
