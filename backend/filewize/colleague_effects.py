"""Durable reservations for explicitly authorized colleague effects, never an approval port."""

import re
from datetime import UTC, datetime
from uuid import UUID

from psycopg.types.json import Jsonb

from filewize.agent_delivery import input_digest
from filewize.colleague import HiredBinding
from filewize.errors import CaseError

METADATA = {
    "before_etag",
    "after_etag",
    "before_sha256",
    "after_sha256",
    "editor_tenant_id",
    "editor_object_id",
    "graph_editor_id",
    "occurrence_id",
    "transcript_state",
    "transcript_sha256",
    "transcript_count",
}


class Effects:
    def __init__(
        self,
        database,
        binding: HiredBinding,
        *,
        work_id: UUID,
        case_version: int,
        request_id: UUID,
        request_digest: str,
        kind: str,
        authorize,
    ):
        self.database, self.binding = database, binding
        self.work_id, self.case_version = work_id, case_version
        self.request_id, self.request_digest, self.kind = request_id, request_digest, kind
        self.authorize = authorize
        if kind not in {"word", "planner", "meeting"} or not re.fullmatch(
            r"[0-9a-f]{64}", request_digest
        ):
            raise CaseError("colleague_effect_invalid")

    def _current(self, c, now):
        from filewize_agents.contracts import Role

        self.binding.check(self.database, Role.FRAUD, self.binding.workload_id, now)
        meta = c.execute(
            "SELECT case_id FROM agent_delivery_work WHERE work_id=%s", (self.work_id,)
        ).fetchone()
        if not meta:
            raise CaseError("colleague_effect_not_authorized", 403)
        case = c.execute(
            "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (meta["case_id"],)
        ).fetchone()
        work = c.execute(
            "SELECT * FROM agent_delivery_work WHERE work_id=%s FOR UPDATE", (self.work_id,)
        ).fetchone()
        if (
            work["role"] != "FraudScoring"
            or work["examiner_id"] != self.binding.manager_id
            or case["examiner_id"] != self.binding.manager_id
            or case["record_version"] != self.case_version
            or case["inputs"] != work["inputs"]
            or input_digest(c, case) != work["input_digest"]
        ):
            raise CaseError("colleague_effect_not_authorized", 403)

    async def begin(self, request_id, request_digest):
        if request_id != self.request_id or request_digest != self.request_digest:
            raise CaseError("colleague_effect_intent_mismatch", 409)
        # Trusted port validates explicit instructions, resource scope and original exclusion.
        await self.authorize()
        now = datetime.now(UTC)
        with self.database.transaction() as c:
            self._current(c, now)
            inserted = c.execute(
                "INSERT INTO colleague_effects "
                "(request_id,work_id,effect_kind,workload_id,agent_user_id,manager_id,"
                "case_version,intent_hash,state,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'reserved',%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING request_id",
                (
                    request_id,
                    self.work_id,
                    self.kind,
                    self.binding.workload_id,
                    self.binding.agent_user_id,
                    self.binding.manager_id,
                    self.case_version,
                    request_digest,
                    now,
                    now,
                ),
            ).fetchone()
            if not inserted:
                raise CaseError("colleague_effect_already_reserved", 409)

    async def prepare(self, request_id, **metadata):
        await self.record(request_id, state="reserved", metadata=metadata)

    async def record(
        self, request_id, *, state=None, outcome=None, provider_id=None, metadata=None, result=None
    ):
        now = datetime.now(UTC)
        if request_id != self.request_id:
            raise CaseError("colleague_effect_intent_mismatch", 409)
        if outcome:
            if outcome not in {"verified", "conflict", "uncertain"}:
                raise CaseError("colleague_effect_record_invalid")
            state = {"verified": "completed", "conflict": "blocked", "uncertain": "uncertain"}[
                outcome
            ]
        if result is not None:
            metadata = {
                name: str(getattr(result, name)) for name in METADATA if hasattr(result, name)
            }
        metadata = metadata or {}
        if (
            state not in {"reserved", "partial", "completed", "uncertain", "blocked"}
            or set(metadata) - METADATA
            or any(not isinstance(value, str) or len(value) > 1024 for value in metadata.values())
            or (
                provider_id is not None
                and (not isinstance(provider_id, str) or not 1 <= len(provider_id) <= 200)
            )
        ):
            raise CaseError("colleague_effect_record_invalid")
        # Receipts remain recordable after reassignment; this never grants another external action.
        with self.database.transaction() as c:
            row = c.execute(
                "SELECT * FROM colleague_effects WHERE request_id=%s FOR UPDATE", (request_id,)
            ).fetchone()
            if not row or (
                row["work_id"] != self.work_id
                or row["intent_hash"] != self.request_digest
                or row["effect_kind"] != self.kind
            ):
                raise CaseError("colleague_effect_not_reserved", 409)
            if row["provider_id"] and provider_id not in {None, row["provider_id"]}:
                raise CaseError("colleague_effect_provider_conflict", 409)
            if row["state"] == "completed":
                return
            if state == "reserved" and row["state"] != "reserved":
                raise CaseError("colleague_effect_unsafe_retry", 409)
            c.execute(
                "UPDATE colleague_effects SET state=%s,provider_id=COALESCE(provider_id,%s),"
                "metadata=metadata||%s,updated_at=%s WHERE request_id=%s",
                (state, provider_id, Jsonb(metadata), now, request_id),
            )

    async def inspect(self):
        await self.authorize()
        with self.database.transaction() as c:
            self._current(c, datetime.now(UTC))
            return c.execute(
                "SELECT state,provider_id,metadata FROM colleague_effects "
                "WHERE request_id=%s AND work_id=%s AND intent_hash=%s",
                (self.request_id, self.work_id, self.request_digest),
            ).fetchone()
