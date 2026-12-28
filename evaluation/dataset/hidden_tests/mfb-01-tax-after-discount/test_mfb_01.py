from decimal import Decimal

from ledgercalc.invoice import LineItem, compute_invoice_total


def test_invoice_tier_boundary_and_tax_on_discounted_subtotal() -> None:
    items = [LineItem(sku="PRO", description="Suite", quantity=1, unit_price=Decimal("500.00"))]
    summary = compute_invoice_total(items, tax_rate=Decimal("0.10"), apply_tier_discount=True)
    # 500.00 hits 15% tier -> discount = 75.00, discounted_subtotal = 425.00, tax = 42.50
    assert summary.discount == Decimal("75.00")
    assert summary.tax == Decimal("42.50")
    assert summary.total == Decimal("467.50")
