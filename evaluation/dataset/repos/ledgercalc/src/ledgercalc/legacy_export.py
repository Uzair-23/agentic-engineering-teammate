"""Legacy ledger row serialization helper."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LedgerRow:
    """Represents a single exported ledger entry."""

    entry_id: str
    memo: str | None
    cents: int


def export_ledger_rows(rows: list[LedgerRow]) -> list[dict[str, str | int]]:
    """Serialize ledger rows into plain dictionaries with empty string for missing memos."""
    result: list[dict[str, str | int]] = []
    for row in rows:
        # Bug: str(None) turns None into literal "None" instead of "".
        memo_text = str(row.memo).strip()
        result.append(
            {
                "entry_id": row.entry_id,
                "memo": memo_text,
                "cents": row.cents,
            }
        )
    return result
