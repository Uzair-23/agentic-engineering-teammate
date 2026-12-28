from docparse.frontmatter import extract_body, parse_frontmatter


def test_parse_frontmatter_basic() -> None:
    doc = "---\ntitle: Getting Started\nauthor: Ada\n---\n# Intro\nHello\n"
    meta, body = parse_frontmatter(doc)
    assert meta == {"title": "Getting Started", "author": "Ada"}
    assert body == "# Intro\nHello\n"


def test_extract_body_without_frontmatter() -> None:
    doc = "# Just Markdown\nNo header here.\n"
    assert extract_body(doc) == doc
