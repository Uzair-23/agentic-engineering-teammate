from decimal import Decimal

from ledgercalc.money import round_cents


def test_round_cents_half_up_ties() -> None:
    assert round_cents(Decimal("10.005")) == Decimal("10.01")
    assert round_cents(Decimal("10.025")) == Decimal("10.03")
    assert round_cents(Decimal("-1.005")) == Decimal("-1.01")
