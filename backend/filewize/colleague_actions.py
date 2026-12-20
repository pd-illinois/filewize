"""Server-owned human intent grants over the existing exclusive hired-Fraud queue."""

import asyncio
from datetime import UTC, datetime, timedelta

from filewize_agents.bindings import AgentFailure
from filewize_agents.colleague import ColleagueReply
from filewize_agents.colleague_actions import (
    ActionGrant,
    ActionIntent,
    ActionRequest,
    MeetingResource,
    adapter_digest,
    adapter_request,
    canonical_hash,
    load_policy,
)
from psycopg.types.json import Jsonb

from filewize.agent_delivery import input_digest
from filewize.colleague import FraudCollaborationService
from filewize.colleague_effects import Effects
from filewize.colleague_meetings import Occurrences
from filewize.errors import CaseError


class Actions:
    def __init__(self, database, binding):
        self.database, self.binding = database, binding

    def handle(self, request, *, queue_role, workload, now=None):
        return asyncio.run(
            self.handle_async(request, queue_role=queue_role, workload=workload, now=now)
        )

    async def handle_async(self, request, *, queue_role, workload, now=None):
        from filewize.agent_exchange import TransactionDatabase

        request = ActionRequest.model_validate(request.model_dump(mode="json"))
        now = now or datetime.now(UTC)
        if not now < request.expires_at <= now + timedelta(seconds=30):
            raise CaseError("colleague_action_expired", 403)
        self.binding.check(self.database, queue_role, workload, now)
        try:
            with self.database.transaction() as c:
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (f"filewize-colleague-action:{request.request_id}",),
                )
                # All grant checks/effects/replies share one transaction and current-case locks.
                bound = Actions(TransactionDatabase(self.database, c), self.binding)
                fingerprint = canonical_hash(request.model_dump(mode="json"))
                prior = c.execute(
                    "SELECT q.intent_hash,r.payload FROM colleague_requests q "
                    "JOIN colleague_replies r ON r.request_id=q.request_id WHERE q.request_id=%s",
                    (request.message_id,),
                ).fetchone()
                if prior and prior["intent_hash"] != fingerprint:
                    raise CaseError("colleague_action_message_reused", 403)
                result, row = await bound._execute(
                    c, request, now, cached=prior["payload"]["result"] if prior else None
                )
                if not prior:
                    inserted = c.execute(
                        "INSERT INTO colleague_requests "
                        "(request_id,intent_hash,actor_id,workload_id,work_id,"
                        "caller_kind,created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT DO NOTHING RETURNING request_id",
                        (
                            request.message_id,
                            fingerprint,
                            self.binding.manager_id if request.principal else workload,
                            workload,
                            row["work_id"],
                            "examiner_activity" if request.principal else "hired_transport",
                            now,
                        ),
                    ).fetchone()
                    if not inserted:
                        raise CaseError("colleague_action_message_reused", 403)
                reply = ColleagueReply(
                    request_id=request.message_id,
                    invocation_id=request.invocation_id,
                    expires_at=request.expires_at,
                    status="committed",
                    result=result,
                )
                c.execute(
                    "INSERT INTO colleague_replies(request_id,payload,expires_at) VALUES(%s,%s,%s) "
                    "ON CONFLICT(request_id) DO UPDATE SET payload=EXCLUDED.payload,"
                    "expires_at=EXCLUDED.expires_at,published_at=NULL",
                    (request.message_id, Jsonb(reply.model_dump(mode="json")), request.expires_at),
                )
            return reply
        except AgentFailure:
            raise CaseError("colleague_action_not_admitted", 403) from None

    def _active(self, c, row, request, now):
        if (
            row["manager_id"] != self.binding.manager_id
            or row["agent_user_id"] != self.binding.agent_user_id
            or row["workload_id"] != self.binding.workload_id
            or row["tenant_id"] != self.binding.tenant_id
            or row["expires_at"] <= now
            or row["policy_hash"] != request.policy_hash
            or row["request_digest"] != request.request_digest
        ):
            raise CaseError("colleague_action_grant_invalid", 403)
        policy = load_policy()
        if policy.sha256 != row["policy_hash"]:
            raise CaseError("colleague_action_policy_changed", 403)
        intent = ActionIntent.model_validate(row["intent"])
        resource = policy.resource(intent.resource)
        case = c.execute(
            "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (row["case_id"],)
        ).fetchone()
        if (
            not case
            or case["examiner_id"] != self.binding.manager_id
            or case["record_version"] != row["case_version"]
            or resource.case_id != case["case_id"]
            or input_digest(c, case) != row["input_digest"]
        ):
            raise CaseError("colleague_action_case_changed", 403)
        FraudCollaborationService(self.database, self.binding)._work(c, case, now)
        return resource, intent

    def _admit(self, c, request, now):
        principal, intent = request.principal, request.intent
        if (
            principal.tenant_id != self.binding.tenant_id
            or principal.actor_id != self.binding.manager_id
        ):
            raise CaseError("colleague_action_examiner_required", 403)
        policy = load_policy()
        resource = policy.resource(intent.resource)
        if policy.sha256 != request.policy_hash:
            raise CaseError("colleague_action_policy_changed", 403)
        cases = c.execute(
            "SELECT * FROM cases WHERE examiner_id=%s AND "
            "(claim_reference=%s OR filing->>'synthetic_reference'=%s) "
            "ORDER BY case_id LIMIT 2 FOR UPDATE",
            (principal.actor_id, intent.reference, intent.reference),
        ).fetchall()
        if len(cases) != 1:
            raise CaseError("colleague_action_case_not_found", 403)
        case = cases[0]
        if case["case_id"] != resource.case_id or case["record_version"] != intent.case_version:
            raise CaseError("colleague_action_case_changed", 403)
        if (
            isinstance(resource, MeetingResource)
            and not {self.binding.manager_id, self.binding.agent_user_id}
            <= resource.participant_ids
        ):
            raise CaseError("colleague_meeting_audience_not_admitted", 403)
        if isinstance(resource, MeetingResource) and resource.event_issuer_ids & {
            self.binding.manager_id,
            self.binding.agent_user_id,
            self.binding.workload_id,
        }:
            raise CaseError("colleague_meeting_event_issuer_invalid", 403)
        if intent.operation == "meeting_chat" and (
            not isinstance(resource, MeetingResource)
            or principal.conversation_id != resource.chat_id
            or principal.activity_id != intent.addressed_activity_id
        ):
            raise CaseError("colleague_addressed_meeting_required", 403)
        compiled = adapter_request(
            resource, intent, manager_id=self.binding.manager_id, case_id=case["case_id"]
        )
        if adapter_digest(resource, compiled) != request.request_digest:
            raise CaseError("colleague_action_intent_mismatch", 403)
        work = FraudCollaborationService(self.database, self.binding)._work(c, case, now)
        prior = c.execute(
            "SELECT * FROM colleague_action_intents WHERE request_id=%s",
            (intent.request_id,),
        ).fetchone()
        if prior:
            if prior["intent"] != intent.model_dump(mode="json"):
                raise CaseError("colleague_action_request_reused", 403)
            self._active(c, prior, request, now)
            return prior
        return c.execute(
            "INSERT INTO colleague_action_intents VALUES "
            "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
            (
                intent.request_id,
                work["work_id"],
                case["case_id"],
                self.binding.tenant_id,
                self.binding.manager_id,
                self.binding.agent_user_id,
                self.binding.workload_id,
                case["record_version"],
                work["input_digest"],
                policy.sha256,
                request.request_digest,
                Jsonb(intent.model_dump(mode="json")),
                Jsonb(principal.model_dump(mode="json")),
                now,
                min(now + timedelta(minutes=15), self.binding.verified_until, work["expires_at"]),
            ),
        ).fetchone()

    async def _execute(self, c, request, now, *, cached=None):
        if request.operation == "admit":
            row = self._admit(c, request, now)
        else:
            row = c.execute(
                "SELECT * FROM colleague_action_intents WHERE request_id=%s",
                (request.request_id,),
            ).fetchone()
            if not row:
                raise CaseError("colleague_explicit_intent_missing", 403)
        # A late effect receipt cannot grant another action/read after reassignment.
        late_receipt = request.operation == "record"
        if late_receipt:
            if (
                row["workload_id"] != self.binding.workload_id
                or row["agent_user_id"] != self.binding.agent_user_id
                or row["request_digest"] != request.request_digest
                or row["policy_hash"] != request.policy_hash
            ):
                raise CaseError("colleague_action_receipt_invalid", 403)
            resource, intent = None, ActionIntent.model_validate(row["intent"])
        else:
            resource, intent = self._active(c, row, request, now)
        if cached is not None and request.operation != "admit":
            return cached, row

        async def authorize():
            self._active(c, row, request, datetime.now(UTC))

        kind = {"word_edit": "word", "planner_create": "planner"}.get(intent.operation, "meeting")
        effects = Effects(
            self.database,
            self.binding,
            work_id=row["work_id"],
            case_version=row["case_version"],
            request_id=row["request_id"],
            request_digest=row["request_digest"],
            kind=kind,
            authorize=authorize,
        )
        if request.operation in {"admit", "authorize"}:
            state = c.execute(
                "SELECT state FROM colleague_effects WHERE request_id=%s", (row["request_id"],)
            ).fetchone()
            return ActionGrant(
                intent=intent,
                case_id=row["case_id"],
                work_id=row["work_id"],
                case_version=row["case_version"],
                manager_id=row["manager_id"],
                agent_user_id=row["agent_user_id"],
                tenant_id=row["tenant_id"],
                policy_hash=row["policy_hash"],
                request_digest=row["request_digest"],
                expires_at=row["expires_at"],
                effect_state=state["state"] if state else None,
            ).model_dump(mode="json"), row
        if request.operation == "begin":
            await effects.begin(row["request_id"], row["request_digest"])
            return {}, row
        if request.operation == "prepare":
            if request.receipt.state != "reserved" or request.receipt.outcome is not None:
                raise CaseError("colleague_prepare_invalid", 403)
            await effects.prepare(row["request_id"], **request.receipt.metadata)
            return {}, row
        if request.operation == "record":
            receipt = request.receipt
            if receipt.state == "reserved":
                raise CaseError("colleague_receipt_cannot_prepare", 403)
            await effects.record(
                row["request_id"],
                state=receipt.state,
                outcome=receipt.outcome,
                provider_id=receipt.provider_id,
                metadata=receipt.metadata,
            )
            return {}, row
        if request.operation == "inspect":
            effect = await effects.inspect()
            return {"effect": effect}, row
        if not isinstance(resource, MeetingResource) or intent.operation != "meeting_transcripts":
            raise CaseError("colleague_meeting_intent_required", 403)

        async def admit_event(event):
            admission = request.event
            if (
                admission.issuer_id not in resource.event_issuer_ids
                or admission.conversation_id != resource.chat_id
                or event.meeting_id != resource.meeting_id
                or event.occurrence_id != resource.occurrence_id
                or event.call_id != resource.call_id
                or event.occurred_at > datetime.now(UTC) + timedelta(minutes=5)
            ):
                raise CaseError("colleague_meeting_event_not_admitted", 403)

        occurrences = Occurrences(
            effects,
            admit_event=admit_event,
            intent_id=row["request_id"],
            issuer_id=request.event.issuer_id if request.event else None,
        )
        if request.operation == "meeting_event":
            key = await occurrences.record(request.event.event)
            existing = await effects.inspect()
            if (
                existing
                and existing["state"] == "completed"
                and existing["metadata"].get("transcript_state") == "available"
            ):
                c.execute(
                    "UPDATE colleague_meeting_occurrences SET transcript_state='available' "
                    "WHERE occurrence_key=%s",
                    (key,),
                )
                return {
                    "occurrence_key": str(key),
                    "lease_token": None,
                    "transcript_state": "available",
                }, row
            lease = await occurrences.claim_transcript(
                meeting_id=resource.meeting_id, call_id=resource.call_id
            )
            current_state = c.execute(
                "SELECT transcript_state FROM colleague_meeting_occurrences "
                "WHERE occurrence_key=%s",
                (key,),
            ).fetchone()["transcript_state"]
            return {
                "occurrence_key": str(key),
                "lease_token": str(lease["lease_token"]) if lease else None,
                "transcript_state": current_state,
            }, row
        if request.operation == "transcript_result":
            key = c.execute(
                "SELECT occurrence_key FROM colleague_meeting_occurrences "
                "WHERE occurrence_key=%s AND work_id=%s AND meeting_id=%s AND call_id=%s "
                "AND intent_id=%s",
                (
                    request.occurrence_key,
                    row["work_id"],
                    resource.meeting_id,
                    resource.call_id,
                    row["request_id"],
                ),
            ).fetchone()
            if not key:
                raise CaseError("colleague_meeting_occurrence_mismatch", 403)
            await occurrences.transcript_result(
                request.occurrence_key, request.lease_token, request.transcript_state
            )
            return {}, row
        raise CaseError("colleague_action_not_supported", 403)
