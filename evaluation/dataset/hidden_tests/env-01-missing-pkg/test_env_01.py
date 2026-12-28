import orjson  # type: ignore[import-not-found]


def test_orjson_serialization_available() -> None:
    assert orjson.dumps({"ok": True}) == b'{"ok":true}'
