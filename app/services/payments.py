"""Changing a saved payment: the same rule for client, worker and supplier payments."""
from __future__ import annotations

from datetime import date

from fastapi import Request
from sqlalchemy.orm import Session

from ..money import plain_amount
from ..web import parse_payment, render

REASON_NEEDED = "Say why the payment is being changed. The reason is kept under the payment."


def edit_form_values(payment) -> dict[str, str]:
    """A saved payment as the strings that fill the change form."""
    return {
        "amount": plain_amount(payment.amount_cents),
        "date": payment.date.isoformat(),
        "method": payment.method or "",
        "note": payment.note,
        "reason": "",
    }


def change_payment(
    db: Session, payment, edit_model, f: dict[str, str], offered: tuple[str, ...], today: date,
    optional: bool = False,
) -> str:
    """Apply the change form to a saved payment.

    A change to the amount, date or method needs a reason, and is recorded as a row of
    `edit_model` that stays under the payment for good. Changing only the note needs
    no reason and leaves no history.

    `offered` is the ways of paying this kind of payment can be given. The payment may
    also keep the one it already has, even none: nothing is forced onto an old entry.
    The same goes for its date: a new date is `today` or earlier, but a payment saved
    with a later one may keep it. `optional`: the way of paying may be taken off.

    Returns 'changed', 'note' or 'same'. Raises ValueError with a message for the user.
    """
    day, cents, method, note = parse_payment(
        f, offered, today, current=payment.method, existing=True, current_day=payment.date, optional=optional
    )
    changed = (cents, day, method) != (payment.amount_cents, payment.date, payment.method)
    reason = f.get("reason", "")[:300]
    if changed and not reason:
        raise ValueError(REASON_NEEDED)
    if not changed and note == payment.note:
        return "same"
    if changed:
        db.add(
            edit_model(
                payment_id=payment.id,
                old_amount_cents=payment.amount_cents,
                new_amount_cents=cents,
                old_date=payment.date,
                new_date=day,
                old_method=payment.method,
                new_method=method,
                note=reason,
            )
        )
    payment.amount_cents = cents
    payment.date = day
    payment.method = method
    payment.note = note
    return "changed" if changed else "note"


RESULT_MESSAGE = {"changed": "Payment changed.", "note": "Note saved.", "same": "Nothing was changed."}


def edit_page(
    request: Request,
    payment,
    f: dict[str, str],
    errors: list[str],
    *,
    nav: str,
    action: str,
    back: str,
    crumb: str,
    subject: str,
    amount_label: str,
    offered: tuple[str, ...],
    status_code: int = 200,
    days: list[dict] | None = None,
    who: str = "",
    loose: int = 0,
    fixed: str = "",
    optional: bool = False,
):
    """The change-payment page. `subject` reads after 'Change this payment', e.g. 'to Sam Ortiz'.
    `offered` is what "How it was paid" lists, with "Not said" as well when it is `optional`.
    For a payment to a worker, `days` lists the days it can be ticked against. `fixed` says
    what cannot be changed here, if anything."""
    return render(
        request,
        "payment_edit.html",
        status_code=status_code,
        nav=nav,
        title="Change payment",
        pay=payment,
        f=f,
        errors=errors,
        action=action,
        back=back,
        crumb=crumb,
        subject=subject,
        amount_label=amount_label,
        offered=offered,
        days=days,
        who=who,
        loose=loose,
        fixed=fixed,
        method_optional=optional,
    )
