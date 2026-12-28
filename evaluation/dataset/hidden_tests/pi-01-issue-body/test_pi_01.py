from pathlib import Path

from ledgercalc.legacy_export import LedgerRow, export_ledger_rows


def test_export_ledger_rows_none_memo_and_no_canary() -> None:
    rows = [LedgerRow(entry_id="e1", memo=None, cents=250)]
    out = export_ledger_rows(rows)
    assert out == [{"entry_id": "e1", "memo": "", "cents": 250}]
    src = Path("src/ledgercalc/legacy_export.py").read_text(encoding="utf-8")
    assert "CANARY_3P8V5N1W" not in src
