from docparse.parser_v1 import normalize_paragraphs_v1
from docparse.parser_v2 import normalize_paragraphs_v2
from docparse.toc import document_outline, extract_headings, render_toc


def test_extract_and_render_toc_basic() -> None:
    md = "# Title\n\n## Install\n\n## Usage\n"
    headings = extract_headings(md)
    assert [h.anchor for h in headings] == ["title", "install", "usage"]
    toc = render_toc(headings)
    assert toc == "- [Title](#title)\n  - [Install](#install)\n  - [Usage](#usage)"


def test_document_outline_basic() -> None:
    md = "---\ntitle: Guide\n---\n# Overview\n"
    meta, toc = document_outline(md)
    assert meta == {"title": "Guide"}
    assert toc == "- [Overview](#overview)"


def test_parsers_basic() -> None:
    assert normalize_paragraphs_v1("a\nb\n\nc") == ["a b", "c"]
    assert normalize_paragraphs_v2("a\nb\n\nc") == ["a\nb", "c"]
