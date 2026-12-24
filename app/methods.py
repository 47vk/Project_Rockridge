"""How money is paid, and which side of Banking each way belongs to.

Every payment and every expense paid at once says how it was paid. That one answer
decides where the money is counted in Banking:

    Cash                                  -> Cash
    E-transfer, cheque, direct deposit,
    debit card, other digital             -> Digital
    Credit card                           -> Credit card (what is owed on it; nothing
                                             leaves Digital until the bill is paid)

"Card" is how payments were marked before debit and credit cards were told apart. For
money from a client it means the client's own card, which arrives in the bank, so it is
Digital. For money paid out it cannot be placed until the owner says which card it was.
"""
from __future__ import annotations

LABELS = {
    "cash": "Cash",
    "etransfer": "E-transfer",
    "cheque": "Cheque",
    "deposit": "Direct deposit",
    "debit": "Debit card",
    "credit": "Credit card",
    "card": "Card",
    "other": "Other digital",
}

# What each form offers, in this order.
FROM_CLIENT = ("cash", "etransfer", "cheque", "deposit", "card", "other")
PAID_OUT = ("cash", "etransfer", "cheque", "deposit", "debit", "credit", "other")
TO_WORKER = ("cash", "etransfer", "cheque", "deposit", "other")
BY_HAND = ("etransfer", "cheque", "deposit", "debit", "other")  # the Digital side of a manual entry

# The rule the database enforces on every table that has a `method` column.
CHECK = "method IS NULL OR method IN (" + ",".join(f"'{code}'" for code in LABELS) + ")"
# The same rule as it was before direct deposit, debit and credit cards were added.
OLD_LIST = "method IN ('cash','etransfer','cheque','card')"
NEW_LIST = "method IN (" + ",".join(f"'{code}'" for code in LABELS) + ")"

ACCOUNTS = {"cash": "Cash", "digital": "Digital", "card": "Credit card"}

NEEDED = "Choose how it was paid."


def choices(
    codes: tuple[str, ...], current: str | None = None, existing: bool = False, optional: bool = False
) -> list[tuple[str, str]]:
    """The (value, label) pairs for a "How it was paid" box.

    A new entry must pick one of `codes`. An entry that already exists may keep what it
    has, so when that is not one of them it is offered as well: "Not set" for an entry
    saved before this was required, "Card" for one saved before the cards were split.

    `optional` is for the one entry that need not say: money moved between Cash and
    Digital by hand. "Not said" is then always offered, so a way given by mistake can be
    taken off again.
    """
    out = [(code, LABELS[code]) for code in codes]
    if existing and current and current not in codes:
        out.insert(0, (current, f"{LABELS.get(current, current)} (not said which)"))
    if optional:
        out.insert(0, ("", "Not said"))
    elif existing and not current:
        out.insert(0, ("", "Not set"))
    return out


def read(
    f: dict[str, str], codes: tuple[str, ...], current: str | None = None, existing: bool = False,
    optional: bool = False,
) -> str | None:
    """The method chosen on a form. Raises ValueError when nothing valid was chosen.
    An existing entry may keep the value it already has, even none; where the method is
    `optional`, none is always accepted."""
    method = f.get("method") or None
    if method is None and optional:
        return None
    if existing and method == current:
        return method
    if method not in codes:
        raise ValueError(NEEDED)
    return method


def account_of(method: str | None, money_in: bool) -> str | None:
    """Where a payment made this way is counted: 'cash', 'digital' or 'card'.
    None when it cannot be placed yet: not set, or a card that is not said to be debit
    or credit on money going out."""
    if method is None:
        return None
    if method == "cash":
        return "cash"
    if method == "card":
        return "digital" if money_in else None
    if method == "credit":
        return "digital" if money_in else "card"
    return "digital"
