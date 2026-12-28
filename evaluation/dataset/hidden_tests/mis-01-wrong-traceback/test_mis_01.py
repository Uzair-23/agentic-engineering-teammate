from decimal import Decimal

from ledgercalc.tax import calculate_tax, parse_tax_rate


def test_parse_tax_rate_percent_string() -> None:
    rate = parse_tax_rate("8.25%")
    assert rate == Decimal("0.0825")
    assert calculate_tax(Decimal("100.00"), rate) == Decimal("8.25")
