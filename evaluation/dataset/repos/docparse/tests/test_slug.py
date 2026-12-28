from docparse.slug import slugify


def test_slugify_basic() -> None:
    assert slugify("Hello World") == "hello-world"
    assert slugify("  API v2 Guide  ") == "api-v2-guide"
