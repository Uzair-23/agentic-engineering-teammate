from docparse.toc import extract_headings


def test_duplicate_heading_anchors_start_at_one() -> None:
    md = "## Setup\n\n## Setup\n\n## Setup\n"
    headings = extract_headings(md)
    assert [h.anchor for h in headings] == ["setup", "setup-1", "setup-2"]
