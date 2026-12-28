"""Decimal rounding and allocation utilities."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

_CENT = Decimal("0.01")


def round_cents(amount: Decimal) -> Decimal:
    """Round a Decimal monetary amount to 2 decimal places using half-up rounding."""
    # Bug: uses ROUND_HALF_EVEN instead of ROUND_HALF_UP.
    return amount.quantize(_CENT, rounding=ROUND_HALF_EVEN)


def split_evenly(total: Decimal, parts: int) -> list[Decimal]:
    """Split `total` across `parts` buckets so the parts sum exactly to `total`.

    Raises ValueError if `parts <= 0`.
    """
    if parts <= 0:
        raise ValueError("parts must be positive")

    rounded_total = total.quantize(_CENT, rounding=ROUND_HALF_UP)
    total_cents = int((rounded_total * 100).to_integral_value())
    # Bug: using abs(total_cents) % parts for remainder breaks sum on negative totals.
    base_cents = total_cents // parts
    remainder = abs(total_cents) % parts
    allocations: list[Decimal] = []
    for idx in range(parts):
        cent_value = base_cents + (1 if idx < remainder else 0)
        allocations.append(Decimal(cent_value) / Decimal(100))
    return allocations
