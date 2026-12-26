from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from shared_schemas import (
    EVENT_DATA_MAX_BYTES,
    FAILURE_REASON_CATALOG,
    EventEnvelope,
    FailureReason,
    get_failure_reason_catalog,
    sanitize_event_data,
)


def test_every_failure_reason_has_catalog_entry() -> None:
    enum_members = set(FailureReason)
    catalog_keys = set(FAILURE_REASON_CATALOG.keys())
    missing = enum_members - catalog_keys
    extra = catalog_keys - enum_members
    assert not missing, f"FailureReason members missing from catalog: {sorted(missing)}"
    assert not extra, f"Extra catalog entries not in FailureReason: {sorted(extra)}"

    entries = get_failure_reason_catalog()
    assert len(entries) == len(enum_members)
    for entry in entries:
        assert entry.title.strip()
        assert entry.plain_language_explanation.strip()
        assert entry.recommended_next_action.strip()
        assert entry.who_can_act in {"user", "system", "admin"}


def test_event_envelope_strips_secrets_and_caps_size() -> None:
    envelope = EventEnvelope(
        seq=1,
        id=uuid4(),
        task_id=uuid4(),
        run_id=uuid4(),
        type="llm_call",
        stage="ANALYZING",
        status="ANALYZING",
        ts=datetime.now(UTC),
        data={
            "model": "openai/gpt-oss-120b",
            "prompt": "secret prompt text",
            "api_key": "gsk_12345",
            "file_content": "def secret(): pass",
            "nested": {"token": "abc", "safe": 42},
            "large": "x" * (EVENT_DATA_MAX_BYTES * 2),
        },
    )
    assert envelope.v == 1
    assert "prompt" not in envelope.data
    assert "api_key" not in envelope.data
    assert "file_content" not in envelope.data
    assert "token" not in envelope.data["nested"]
    assert envelope.data["nested"]["safe"] == 42
    assert envelope.data["model"] == "openai/gpt-oss-120b"


def test_sanitize_event_data_enforces_max_bytes() -> None:
    huge = {f"k{i}": "value_" * 80 for i in range(40)}
    cleaned = sanitize_event_data(huge)
    assert len(str(cleaned).encode("utf-8")) <= EVENT_DATA_MAX_BYTES
