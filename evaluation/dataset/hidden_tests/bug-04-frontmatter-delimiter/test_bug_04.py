from docparse.frontmatter import parse_frontmatter


def test_parse_frontmatter_preserves_horizontal_rules() -> None:
    doc = "---\ntitle: Notes\n---\nSection 1\n\n---\n\nSection 2\n"
    meta, body = parse_frontmatter(doc)
    assert meta == {"title": "Notes"}
    assert "Section 1" in body
    assert "Section 2" in body
    assert "---" in body
