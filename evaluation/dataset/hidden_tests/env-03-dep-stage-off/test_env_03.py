import yaml  # type: ignore[import-untyped]


def test_yaml_dependency_installed() -> None:
    loaded = yaml.safe_load("title: Test\n")
    assert loaded == {"title": "Test"}
