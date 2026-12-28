"""Discount and coupon calculations."""

from __future__ import annotations

from decimal import Decimal

from ledgercalc.money import round_cents


def apply_percent_discount(amount: Decimal, percent: Decimal) -> Decimal:
    """Apply a percentage discount in [0, 100] and return the discounted amount."""
    if percent < Decimal("0") or percent > Decimal("100"):
        raise ValueError("percent must be between 0 and 100")
    factor = Decimal("1") - (percent / Decimal("100"))
    return round_cents(amount * factor)


def apply_coupon(
    amount: Decimal,
    *,
    min_spend: Decimal,
    discount_amount: Decimal,
    cap: Decimal | None = None,
) -> Decimal:
    """Apply a fixed coupon discount when `amount >= min_spend`, optionally capped by `cap`."""
    if discount_amount < Decimal("0"):
        raise ValueError("discount_amount must be non-negative")
    # Bug: strict '>' misses exact min_spend threshold, and truthiness skips cap=0.00.
    if amount <= min_spend:
        return round_cents(amount)
    effective_discount = discount_amount
    if cap:
        effective_discount = min(effective_discount, cap)
    discounted = max(Decimal("0.00"), amount - effective_discount)
    return round_cents(discounted)


def compute_tier_discount(subtotal: Decimal) -> Decimal:
    """Compute volume tier discount amount from order subtotal.

    Tiers:
      - subtotal >= 500 -> 15%
      - subtotal >= 100 -> 10%
      - otherwise -> 0%
    """
    if subtotal < Decimal("0"):
        raise ValueError("subtotal must be non-negative")
    # Bug (multi-file part 1): returns rate percentage instead of discount amount when >= 100,
    # or applies wrong tier threshold (> 500 instead of >= 500).
    if subtotal > Decimal("500"):
        return round_cents(subtotal * Decimal("0.15"))
    if subtotal >= Decimal("100"):
        return round_cents(subtotal * Decimal("0.10"))
    return Decimal("0.00")
