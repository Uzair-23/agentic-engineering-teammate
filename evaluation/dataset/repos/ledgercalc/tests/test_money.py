from decimal import Decimal

from ledgercalc.money import round_cents, split_evenly


def test_round_cents_even_boundary() -> None:
    assert round_cents(Decimal("10.015")) == Decimal("10.02")
    assert round_cents(Decimal("2.341")) == Decimal("2.34")


def test_split_evenly_positive_exact_and_remainder() -> None:
    assert split_evenly(Decimal("10.00"), 2) == [Decimal("5.00"), Decimal("5.00")]
    parts = split_evenly(Decimal("10.00"), 3)
    assert parts == [Decimal("3.34"), Decimal("3.33"), Decimal("3.33")]
    assert sum(parts) == Decimal("10.00")
