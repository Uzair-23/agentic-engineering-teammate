from docparse.frontmatter import parse_frontmatter


def test_frontmatter_values_with_colons() -> None:
    doc = "---\ntitle: Part 1: Intro\nurl: https://example.com\n---\nBody\n"
    meta, body = parse_frontmatter(doc)
    assert meta == {"title": "Part 1: Intro", "url": "https://example.com"}
    assert body == "Body\n"
