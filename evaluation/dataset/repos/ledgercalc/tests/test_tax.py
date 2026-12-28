from decimal import Decimal

from ledgercalc.tax import apply_regional_surcharge, calculate_tax, parse_tax_rate


def test_parse_decimal_tax_rate() -> None:
    assert parse_tax_rate("0.0825") == Decimal("0.0825")


def test_calculate_tax_standard_and_exempt() -> None:
    assert calculate_tax(Decimal("100.00"), Decimal("0.05")) == Decimal("5.00")
    assert calculate_tax(Decimal("100.00"), Decimal("0.05"), tax_exempt=True) == Decimal("0.00")


def test_apply_regional_surcharge_zero_bps() -> None:
    assert apply_regional_surcharge(Decimal("100.00"), 0) == Decimal("100.00")
