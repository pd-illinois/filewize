"""Bounded recovery through the same hired queue, without impersonating an examiner."""

from typing import Literal

from pydantic import Field

from .colleague import Command, QueueCursor
from .contracts import Contract


class ReconciliationInput(Contract):
    schema_version: Literal["1"] = "1"
    operation: Literal["reconcile_pending"] = "reconcile_pending"
    limit: int = Field(default=10, ge=1, le=25)
    max_pages: int = Field(default=3, ge=1, le=10)
    cursor: QueueCursor | None = None


async def reconcile_pending(authority, request: ReconciliationInput):
    cursor, requested, active, blocked, skipped = request.cursor, 0, 0, 0, 0
    expired, expiry_pending = 0, False
    for page_number in range(1, request.max_pages + 1):
        page = await authority.colleague_command(
            None, Command(name="reconcile"), cursor=cursor, limit=request.limit
        )
        for item in page["work"]:
            state = item["status"]
            requested += int(item.get("processing_request") == "persisted_dispatch_intent")
            active += int(state in {"accepted", "started"})
            blocked += int(state == "blocked")
        skipped += page["skipped_stale"]
        expired += page.get("expired_blocked", 0)
        expiry_pending = page.get("expiry_reconciliation_pending", False)
        pages = page_number
        cursor = QueueCursor.model_validate(page["next_cursor"]) if page["next_cursor"] else None
        if not page["has_more"] and not expiry_pending:
            break
        if page["has_more"] and cursor is None:
            raise ValueError("colleague_reconciliation_cursor_missing")
    return {
        "pages": pages,
        "processing_intents": requested,
        "active": active,
        "blocked": blocked,
        "skipped_stale": skipped,
        "expired_blocked": expired,
        "expiry_reconciliation_pending": expiry_pending,
        "remaining": cursor is not None or expiry_pending,
        "next_cursor": cursor.model_dump(mode="json") if cursor else None,
        "execution": "not_inferred",
    }
