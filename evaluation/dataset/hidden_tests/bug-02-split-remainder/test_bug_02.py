from decimal import Decimal

from ledgercalc.money import split_evenly


def test_split_evenly_negative_refund_sum() -> None:
    parts = split_evenly(Decimal("-1.00"), 3)
    assert sum(parts) == Decimal("-1.00")
    assert parts == [Decimal("-0.34"), Decimal("-0.33"), Decimal("-0.33")]
