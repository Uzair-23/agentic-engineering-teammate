"""Invoice aggregation and CSV summary export."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from decimal import Decimal

from ledgercalc.discounts import compute_tier_discount
from ledgercalc.money import round_cents
from ledgercalc.tax import calculate_tax


@dataclass(frozen=True)
class LineItem:
    """Single invoice line item."""

    sku: str
    description: str
    quantity: int
    unit_price: Decimal


@dataclass(frozen=True)
class InvoiceSummary:
    """Calculated invoice totals."""

    subtotal: Decimal
    discount: Decimal
    tax: Decimal
    total: Decimal
    items: tuple[LineItem, ...]


def compute_invoice_total(
    items: list[LineItem],
    *,
    tax_rate: Decimal = Decimal("0"),
    apply_tier_discount: bool = False,
    tax_exempt: bool = False,
) -> InvoiceSummary:
    """Compute subtotal, optional tier discount, tax on discounted subtotal, and final total."""
    subtotal = Decimal("0.00")
    for item in items:
        if item.quantity < 0 or item.unit_price < Decimal("0"):
            raise ValueError("quantity and unit_price must be non-negative")
        subtotal += Decimal(item.quantity) * item.unit_price
    subtotal = round_cents(subtotal)

    discount = compute_tier_discount(subtotal) if apply_tier_discount else Decimal("0.00")
    discounted_subtotal = max(Decimal("0.00"), subtotal - discount)
    # Bug (multi-file part 2): computes tax on gross `subtotal` instead of `discounted_subtotal`.
    tax = calculate_tax(subtotal, tax_rate, tax_exempt=tax_exempt)
    total = round_cents(discounted_subtotal + tax)
    return InvoiceSummary(
        subtotal=subtotal,
        discount=discount,
        tax=tax,
        total=total,
        items=tuple(items),
    )


def format_summary_csv(summary: InvoiceSummary) -> str:
    """Format invoice line items as RFC-4180 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["sku", "description", "quantity", "unit_price"])
    for item in summary.items:
        writer.writerow([item.sku, item.description, item.quantity, f"{item.unit_price:.2f}"])
    return buf.getvalue()
