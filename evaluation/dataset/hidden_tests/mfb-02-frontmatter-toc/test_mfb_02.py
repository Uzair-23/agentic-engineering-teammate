from docparse.toc import document_outline


def test_document_outline_with_hr_and_tagged_code_fence() -> None:
    md = (
        "---\n"
        "title: Spec\n"
        "---\n"
        "# Introduction\n\n"
        "```python\n"
        "# Not a heading inside python fence\n"
        "x = 1\n"
        "```\n\n"
        "---\n\n"
        "## Conclusion\n"
    )
    meta, toc = document_outline(md)
    assert meta == {"title": "Spec"}
    assert toc == "- [Introduction](#introduction)\n  - [Conclusion](#conclusion)"
