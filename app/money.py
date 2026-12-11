"""Money is whole cents in integers everywhere. These helpers are the only place
that converts between what a person types or reads and those integers."""
from __future__ import annotations

import re

MAX_CENTS = 10**11  # $1 billion: anything larger is a typo
_AMOUNT = re.compile(r"\d+(\.\d*)?|\.\d+")


def parse_cents(text: str | None, *, allow_zero: bool = False) -> int:
    """Turn '1,234.50' or '$80' into cents. Raises ValueError with a readable message."""
    cleaned = (text or "").strip().replace("$", "").replace(",", "").replace(" ", "")
    if not cleaned:
        raise ValueError("Enter an amount.")
    if cleaned.startswith("-"):
        raise ValueError("Enter the amount without a minus sign.")
    # Plain digits with an optional decimal point only: no exponents, no words.
    if not _AMOUNT.fullmatch(cleaned):
        raise ValueError(f"'{text}' is not a valid amount.")
    whole, _, decimals = cleaned.partition(".")
    if len(decimals) > 2:
        raise ValueError("Use at most two decimal places.")
    if len(whole) > 10:
        raise ValueError("That amount is too large.")
    cents = int(whole or "0") * 100 + int(decimals.ljust(2, "0") or "0")
    if cents == 0 and not allow_zero:
        raise ValueError("The amount cannot be zero.")
    if cents > MAX_CENTS:
        raise ValueError("That amount is too large.")
    return cents


def format_cents(cents: int | None) -> str:
    """12345 -> '$123.45'; negatives use a real minus sign; None -> an em dash."""
    if cents is None:
        return "—"
    sign = "−" if cents < 0 else ""
    dollars, rem = divmod(abs(int(cents)), 100)
    return f"{sign}${dollars:,}.{rem:02d}"


def plain_amount(cents: int | None) -> str:
    """12345 -> '123.45', for form fields and CSV."""
    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    dollars, rem = divmod(abs(int(cents)), 100)
    return f"{sign}{dollars}.{rem:02d}"


def day_pay(rate_cents: int, half_days: int) -> int:
    """Pay for a full day (2 half-days) or a half day (1), rounded half up to the cent."""
    if half_days not in (1, 2):
        raise ValueError("A day is either half or full.")
    return (rate_cents * half_days + 1) // 2
