"""Append-only record of every change."""
from __future__ import annotations

import json
from datetime import date, datetime

from fastapi import Request
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from ..models import AuditLog


def snapshot(obj) -> dict:
    """The column values of a row, as plain JSON-safe values."""
    out = {}
    for attr in inspect(obj).mapper.column_attrs:
        value = getattr(obj, attr.key)
        if isinstance(value, (date, datetime)):
            value = value.isoformat()
        out[attr.key] = value
    return out


def audit(
    db: Session,
    request: Request | None,
    action: str,
    obj=None,
    *,
    entity: str | None = None,
    entity_id: int | None = None,
    before: dict | None = None,
    after: dict | None = None,
    summary: str = "",
    reason: str = "",
    part_of: str = "",
) -> None:
    """Record a change. Pass the row after the change, and `before` when it was edited.

    For a change to something that is not a row (a setting), pass `before` and `after`
    as plain values, so the record says what it was and what it became.

    For a delete, `summary` says in words what the entry was, `reason` why it went, and
    `part_of` what it was deleted along with: the History page shows these.
    """
    if obj is not None:
        db.flush()
        after = snapshot(obj)
        entity = entity or obj.__tablename__
        entity_id = entity_id if entity_id is not None else after.get("id")
    session = getattr(request.state, "session", None) if request is not None else None
    db.add(
        AuditLog(
            action=action,
            entity=entity or "",
            entity_id=entity_id,
            before_json=json.dumps(before) if before is not None else None,
            after_json=json.dumps(after) if after is not None else None,
            device=session.device if session else "",
            ip=session.ip if session else "",
            summary=summary[:600],
            reason=reason[:300],
            part_of=part_of[:200],
        )
    )
