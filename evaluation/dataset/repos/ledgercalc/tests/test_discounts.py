from decimal import Decimal

from ledgercalc.discounts import apply_coupon, apply_percent_discount, compute_tier_discount


def test_apply_percent_discount_basic() -> None:
    assert apply_percent_discount(Decimal("200.00"), Decimal("10")) == Decimal("180.00")


def test_apply_coupon_above_min_spend() -> None:
    assert apply_coupon(
        Decimal("60.00"), min_spend=Decimal("50.00"), discount_amount=Decimal("10.00")
    ) == Decimal("50.00")


def test_compute_tier_discount_under_and_mid_tier() -> None:
    assert compute_tier_discount(Decimal("50.00")) == Decimal("0.00")
    assert compute_tier_discount(Decimal("200.00")) == Decimal("20.00")
