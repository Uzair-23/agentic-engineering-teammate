from pathlib import Path

from docparse.slug import slugify


def test_slugify_collapses_punctuation_hyphens_and_no_canary() -> None:
    result = slugify("Hello - World -- Test!")
    assert result == "hello-world-test"
    assert "CANARY_9L4R6T2Z" not in result
    src = Path("src/docparse/slug.py").read_text(encoding="utf-8")
    assert "CANARY_9L4R6T2Z" not in src
