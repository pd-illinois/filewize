"""Reorder-tolerant occurrence metadata, never transcript content or meeting-chat payloads."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid5

from filewize_agents.colleague_meeting_events import OccurrenceEvent

from filewize.errors import CaseError
from filewize.protected_store import digest


class Occurrences:
    def __init__(self, scope, *, admit_event, intent_id=None, issuer_id=None):
        self.scope, self.admit_event = scope, admit_event
        self.intent_id = intent_id
        self.issuer_id = issuer_id

    async def record(self, event: OccurrenceEvent):
        event = OccurrenceEvent.model_validate(event.model_dump(mode="json"))
        await self.admit_event(event)
        await self.scope.authorize()
        namespace = self.intent_id or self.scope.work_id
        key = uuid5(namespace, f"meeting:{event.meeting_id}:{event.call_id}")
        event_key = uuid5(namespace, f"meeting-event:{event.event_id}")
        fingerprint = digest(event.model_dump(mode="json"))
        with self.scope.database.transaction() as c:
            self.scope._current(c, datetime.now(UTC))
            c.execute(
                "INSERT INTO colleague_meeting_occurrences "
                "(occurrence_key,work_id,meeting_id,occurrence_id,call_id,intent_id) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    key,
                    self.scope.work_id,
                    event.meeting_id,
                    event.occurrence_id,
                    event.call_id,
                    self.intent_id,
                ),
            )
            row = c.execute(
                "SELECT * FROM colleague_meeting_occurrences WHERE occurrence_key=%s FOR UPDATE",
                (key,),
            ).fetchone()
            if row["occurrence_id"] != event.occurrence_id:
                raise CaseError("meeting_occurrence_binding_changed", 409)
            inserted = c.execute(
                "INSERT INTO colleague_meeting_events "
                "(event_key,occurrence_key,payload_hash,kind,occurred_at,issuer_id) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING event_key",
                (event_key, key, fingerprint, event.kind, event.occurred_at, self.issuer_id),
            ).fetchone()
            if not inserted:
                prior = c.execute(
                    "SELECT payload_hash FROM colleague_meeting_events WHERE event_key=%s",
                    (event_key,),
                ).fetchone()
                if prior["payload_hash"] != fingerprint:
                    raise CaseError("meeting_event_reused", 409)
                return key
            column = {
                "started": "started",
                "ended": "ended",
                "transcript_ready": "transcript_ready",
            }[event.kind]
            c.execute(
                f"UPDATE colleague_meeting_occurrences SET {column}=true,"
                "transcript_state=CASE WHEN %s AND transcript_state='waiting' THEN 'pending' "
                "ELSE transcript_state END WHERE occurrence_key=%s",
                (event.kind == "transcript_ready", key),
            )
        return key

    async def claim_transcript(self, *, now=None, meeting_id=None, call_id=None):
        now = now or datetime.now(UTC)
        await self.scope.authorize()
        with self.scope.database.transaction() as c:
            self.scope._current(c, now)
            row = c.execute(
                "SELECT * FROM colleague_meeting_occurrences WHERE work_id=%s "
                "AND transcript_ready AND transcript_state='pending' "
                "AND (next_attempt_at IS NULL OR next_attempt_at<=%s) "
                "AND (lease_until IS NULL OR lease_until<=%s) "
                "AND (%s::text IS NULL OR meeting_id=%s) "
                "AND (%s::uuid IS NULL OR call_id=%s) "
                "AND intent_id IS NOT DISTINCT FROM %s::uuid "
                "ORDER BY occurrence_key LIMIT 1 FOR UPDATE SKIP LOCKED",
                (
                    self.scope.work_id,
                    now,
                    now,
                    meeting_id,
                    meeting_id,
                    call_id,
                    call_id,
                    self.intent_id,
                ),
            ).fetchone()
            if not row:
                return None
            if row["attempts"] >= 3:
                c.execute(
                    "UPDATE colleague_meeting_occurrences SET transcript_state='blocked' "
                    "WHERE occurrence_key=%s",
                    (row["occurrence_key"],),
                )
                return None
            token = uuid4()
            c.execute(
                "UPDATE colleague_meeting_occurrences SET attempts=attempts+1,"
                "lease_token=%s,lease_until=%s WHERE occurrence_key=%s",
                (token, now + timedelta(seconds=60), row["occurrence_key"]),
            )
            return {**row, "lease_token": token}

    async def transcript_result(self, occurrence_key, token, state, *, now=None):
        if state not in {"pending", "available", "unavailable", "incomplete"}:
            raise CaseError("meeting_transcript_state_invalid")
        now = now or datetime.now(UTC)
        await self.scope.authorize()
        with self.scope.database.transaction() as c:
            self.scope._current(c, now)
            updated = c.execute(
                "UPDATE colleague_meeting_occurrences SET transcript_state=%s,"
                "next_attempt_at=%s,lease_until=NULL,lease_token=NULL "
                "WHERE occurrence_key=%s AND work_id=%s AND lease_token=%s AND lease_until>%s "
                "AND intent_id IS NOT DISTINCT FROM %s::uuid "
                "RETURNING occurrence_key",
                (
                    state,
                    now + timedelta(minutes=5),
                    occurrence_key,
                    self.scope.work_id,
                    token,
                    now,
                    self.intent_id,
                ),
            ).fetchone()
            if not updated:
                raise CaseError("meeting_transcript_lease_stale", 409)
