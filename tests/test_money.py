import pytest

from app.money import day_pay, format_cents, parse_cents, plain_amount


@pytest.mark.parametrize(
    "text, cents",
    [("12", 1200), ("12.5", 1250), ("$1,234.56", 123456), (" 80.00 ", 8000), ("0.01", 1)],
)
def test_parse_cents(text, cents):
    assert parse_cents(text) == cents


@pytest.mark.parametrize("text", ["", "abc", "1.234", "-5", "0", "nan", "1e400"])
def test_parse_cents_rejects(text):
    with pytest.raises(ValueError):
        parse_cents(text)


def test_parse_cents_zero_when_allowed():
    assert parse_cents("0", allow_zero=True) == 0


def test_format_cents():
    assert format_cents(123456) == "$1,234.56"
    assert format_cents(5) == "$0.05"
    assert format_cents(-21500) == "−$215.00"
    assert format_cents(None) == "—"


def test_plain_amount():
    assert plain_amount(123456) == "1234.56"
    assert plain_amount(-5) == "-0.05"
    assert plain_amount(None) == ""


def test_day_pay_full_and_half():
    assert day_pay(20000, 2) == 20000
    assert day_pay(20000, 1) == 10000
    # An odd cent rounds half up, so the worker is never short.
    assert day_pay(20001, 1) == 10001
    with pytest.raises(ValueError):
        day_pay(20000, 3)
