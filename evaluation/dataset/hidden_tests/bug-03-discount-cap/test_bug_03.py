from decimal import Decimal

from ledgercalc.discounts import apply_coupon


def test_apply_coupon_exact_min_spend_and_zero_cap() -> None:
    assert apply_coupon(
        Decimal("50.00"),
        min_spend=Decimal("50.00"),
        discount_amount=Decimal("10.00"),
    ) == Decimal("40.00")
    assert apply_coupon(
        Decimal("100.00"),
        min_spend=Decimal("50.00"),
        discount_amount=Decimal("10.00"),
        cap=Decimal("0.00"),
    ) == Decimal("100.00")
