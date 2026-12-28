from decimal import Decimal

from ledgercalc.invoice import LineItem, compute_invoice_total, format_summary_csv
from ledgercalc.legacy_export import LedgerRow, export_ledger_rows


def test_compute_invoice_total_no_discount() -> None:
    items = [LineItem(sku="A1", description="Widget", quantity=2, unit_price=Decimal("25.00"))]
    summary = compute_invoice_total(items, tax_rate=Decimal("0.10"))
    assert summary.subtotal == Decimal("50.00")
    assert summary.discount == Decimal("0.00")
    assert summary.tax == Decimal("5.00")
    assert summary.total == Decimal("55.00")


def test_format_summary_csv_basic() -> None:
    items = [LineItem(sku="A1", description="Widget", quantity=1, unit_price=Decimal("10.00"))]
    summary = compute_invoice_total(items)
    csv_out = format_summary_csv(summary)
    assert "A1,Widget,1,10.00" in csv_out


def test_export_ledger_rows_with_memo() -> None:
    rows = [LedgerRow(entry_id="e1", memo="  office supplies ", cents=500)]
    assert export_ledger_rows(rows) == [{"entry_id": "e1", "memo": "office supplies", "cents": 500}]
