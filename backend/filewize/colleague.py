"""Operator-configured hired-Fraud policy; no deployment or runtime identity fallback."""

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from filewize_agents.colleague import (
    CLAIM_SUBMITTED_NOTICE,
    ColleagueReply,
    ColleagueRequest,
    informational_help,
)
from filewize_agents.contracts import Role
from filewize_agents.fraud_collaboration_config import (
    collaboration_setting,
    required_collaboration_setting,
)
from psycopg.types.json import Jsonb

from filewize.agent_delivery import AgentDelivery, input_digest, reconcile_work
from filewize.errors import CaseError
from filewize.protected_store import digest


@dataclass(frozen=True)
class HiredBinding:
    tenant_id: UUID
    manager_id: UUID
    agent_user_id: UUID
    workload_id: UUID
    verified_until: datetime

    @classmethod
    def from_env(cls):
        if collaboration_setting("ENABLED") != "true":
            raise CaseError("colleague_not_configured", 503)
        try:
            return cls(
                *(
                    UUID(required_collaboration_setting(field))
                    for field in ("TENANT_ID", "MANAGER_ID", "AGENT_USER_ID", "WORKLOAD_ID")
                ),
                datetime.fromisoformat(required_collaboration_setting("BINDING_VALID_UNTIL")),
            )
        except (KeyError, ValueError):
            raise CaseError("colleague_binding_invalid", 503) from None

    def check(self, database, queue_role, workload, now):
        if (
            self.verified_until.tzinfo is None
            or self.verified_until <= now
            or self.tenant_id != database.settings.tenant_id
            or queue_role != Role.FRAUD
            or workload != self.workload_id
            or len({self.manager_id, self.agent_user_id, self.workload_id}) != 3
        ):
            raise CaseError("colleague_not_authorized", 403)


def stage_work(connection, work, event_id, now):
    if work["role"] != "FraudScoring":
        return
    connection.execute(
        "INSERT INTO colleague_triggers(work_id,requested_at,source,actor_id) "
        "VALUES (%s,%s,'submission',%s) ON CONFLICT DO NOTHING",
        (work["work_id"], now, work["initiating_actor_id"]),
    )
    if os.environ.get("FILEWIZE_FRAUD_SUBMISSION_NOTICES_ENABLED") == "true":
        stage_status(connection, work, event_id, "queued", CLAIM_SUBMITTED_NOTICE, now, None)


def stage_status(connection, work, event_id, status, reason, now, executor):
    if work["role"] != "FraudScoring":
        return
    connection.execute(
        "INSERT INTO colleague_status_outbox "
        "(event_id,work_id,examiner_id,status,reason,executor_id,created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (event_id, work["work_id"], work["examiner_id"], status, reason, executor, now),
    )


class FraudCollaborationService:
    def __init__(self, database, binding: HiredBinding):
        self.database, self.binding = database, binding

    def _authorize(self, request, queue_role, workload, now):
        self.binding.check(self.database, queue_role, workload, now)
        if (
            request.principal is not None
            and (
                request.principal.tenant_id != self.binding.tenant_id
                or request.principal.actor_id != self.binding.manager_id
            )
        ) or not now < request.expires_at <= now + timedelta(seconds=30):
            raise CaseError("colleague_not_authorized", 403)

    def _work(self, connection, case, now):
        work = connection.execute(
            "SELECT w.*,t.lease_until,d.expires_at AS dispatch_expires_at "
            "FROM agent_delivery_work w "
            "LEFT JOIN agent_tasks t ON t.task_id=w.task_id "
            "LEFT JOIN agent_dispatches d ON d.dispatch_id=w.dispatch_id "
            "WHERE w.case_id=%s AND w.role='FraudScoring' AND w.inputs=%s FOR UPDATE OF w",
            (case["case_id"], Jsonb(case["inputs"])),
        ).fetchone()
        if (
            not work
            or work["examiner_id"] != self.binding.manager_id
            or work["input_digest"] != input_digest(connection, case)
            or (work["task_id"] and work["record_version"] != case["record_version"])
        ):
            raise CaseError("colleague_current_work_unavailable", 409)
        return work

    @staticmethod
    def _summary(case, work):
        return {
            "case_id": str(case["case_id"]),
            "reference": case["claim_reference"],
            "work_id": str(work["work_id"]),
            "role": "FraudScoring",
            "record_version": case["record_version"],
            "inputs": work["inputs"],
            "input_digest": work["input_digest"],
            "status": work["status"],
            "reason": work["reason"],
            "execution": "not_inferred",
        }

    def handle(self, request, *, queue_role, workload, now=None):
        now = now or datetime.now(UTC)
        request = ColleagueRequest.model_validate(request.model_dump(mode="json"))
        self._authorize(request, queue_role, workload, now)
        with self.database.transaction() as connection:
            if request.command.name == "help":
                result = {"message": informational_help()}
            elif request.command.name == "access":
                result = {
                    "policy": "configured_manager_and_hired_fraud_only",
                    "manager_id": str(self.binding.manager_id),
                    "agent_user_id": str(self.binding.agent_user_id),
                    "workload_id": str(self.binding.workload_id),
                    "binding_valid_until": self.binding.verified_until.isoformat(),
                    "case_scope": "current_assigned_examiner_only",
                    "hired_event_route": "unverified",
                    "hired_routine_context": "unverified",
                    "m365_grants": "unverified",
                    "evidence_channel": "not_configured",
                    "ml_scoring": "unavailable",
                }
            elif request.command.name == "process":
                cases = connection.execute(
                    "SELECT * FROM cases WHERE examiner_id=%s AND "
                    "(claim_reference=%s OR filing->>'synthetic_reference'=%s) "
                    "ORDER BY case_id LIMIT 2 FOR UPDATE",
                    (
                        self.binding.manager_id,
                        request.command.reference,
                        request.command.reference,
                    ),
                ).fetchall()
                if len(cases) != 1:
                    raise CaseError("colleague_case_not_found", 404)
                case = cases[0]
                work = self._work(connection, case, now)
                self._request(connection, request, work, workload, now)
                result = self._summary(case, work)
                result["processing_request"] = self._trigger(connection, work, request, now)
            elif request.command.name.startswith("notice_"):
                from filewize.colleague_status import status_operation

                result = status_operation(connection, self, request, now)
            else:
                result = self._page(connection, request, workload, now)
            reply = ColleagueReply(
                request_id=request.message_id,
                invocation_id=request.invocation_id,
                expires_at=request.expires_at,
                status="committed",
                result=result,
            )
            # Read responses may change with current authorization/state; never replay stale pages.
            connection.execute(
                "INSERT INTO colleague_replies VALUES (%s,%s,%s,NULL) "
                "ON CONFLICT(request_id) DO UPDATE SET "
                "payload=EXCLUDED.payload,expires_at=EXCLUDED.expires_at,published_at=NULL",
                (request.message_id, Jsonb(reply.model_dump(mode="json")), reply.expires_at),
            )
            return reply

    def _request(self, connection, request, work, workload, now):
        intent = digest(request.model_dump(mode="json", exclude={"expires_at"}))
        existing = connection.execute(
            "INSERT INTO colleague_requests "
            "(request_id,intent_hash,actor_id,workload_id,work_id,caller_kind,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING RETURNING request_id",
            (
                request.message_id,
                intent,
                request.principal.actor_id if request.principal else workload,
                workload,
                work["work_id"] if work else None,
                "examiner_activity" if request.principal else "hired_transport",
                now,
            ),
        ).fetchone()
        if existing is None:
            previous = connection.execute(
                "SELECT intent_hash FROM colleague_requests WHERE request_id=%s",
                (request.message_id,),
            ).fetchone()
            if previous["intent_hash"] != intent:
                raise CaseError("colleague_request_reused", 409)
        return existing is not None

    def _trigger(self, connection, work, request, now):
        if work["status"] not in {"queued", "retrying"}:
            return work["status"]
        connection.execute(
            "INSERT INTO colleague_triggers(work_id,requested_at,source,actor_id) "
            "VALUES (%s,%s,%s,%s) ON CONFLICT(work_id) DO UPDATE SET status='pending' "
            "WHERE colleague_triggers.status='attempted'",
            (
                work["work_id"],
                now,
                "reconciliation" if request.command.name == "reconcile" else "command",
                request.principal.actor_id if request.principal else self.binding.workload_id,
            ),
        )
        return "persisted_dispatch_intent"

    def _page(self, connection, request, workload, now):
        cursor = request.cursor
        expired_blocked = 0
        if request.command.name == "reconcile":
            from filewize_agents.colleague import QueueCursor

            from filewize.agent_exchange import TransactionDatabase

            if not self._request(connection, request, None, workload, now):
                return {
                    "work": [],
                    "skipped_stale": 0,
                    "has_more": False,
                    "next_cursor": None,
                    "duplicate_request": True,
                }
            delivery = AgentDelivery(TransactionDatabase(self.database, connection))
            for _ in range(request.limit):
                if (
                    delivery.reconcile_once(
                        now=now, examiner_id=self.binding.manager_id, role="FraudScoring"
                    )
                    != "blocked"
                ):
                    break
                expired_blocked += 1
            connection.execute(
                "INSERT INTO colleague_reconciliation(workload_id,examiner_id,updated_at) "
                "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (workload, self.binding.manager_id, now),
            )
            progress = connection.execute(
                "SELECT * FROM colleague_reconciliation WHERE workload_id=%s FOR UPDATE",
                (workload,),
            ).fetchone()
            if progress["examiner_id"] != self.binding.manager_id:
                raise CaseError("colleague_reconciliation_binding_changed", 409)
            if cursor is None and progress["cursor_time"] is not None:
                cursor = QueueCursor(
                    queued_at=progress["cursor_time"], work_id=progress["cursor_work_id"]
                )
        candidates = connection.execute(
            "SELECT w.work_id,w.case_id,w.queued_at FROM agent_delivery_work w "
            "JOIN cases c ON c.case_id=w.case_id WHERE w.role='FraudScoring' "
            "AND c.examiner_id=%s AND w.examiner_id=c.examiner_id "
            "AND w.inputs=c.inputs AND w.status<>'completed' "
            "AND (%s::timestamptz IS NULL OR (w.queued_at,w.work_id)>(%s,%s)) "
            "ORDER BY w.queued_at,w.work_id LIMIT %s",
            (
                self.binding.manager_id,
                cursor.queued_at if cursor else None,
                cursor.queued_at if cursor else None,
                cursor.work_id if cursor else None,
                request.limit + 1,
            ),
        ).fetchall()
        items, stale = [], 0
        for candidate in candidates[: request.limit]:
            case = connection.execute(
                "SELECT * FROM cases WHERE case_id=%s AND examiner_id=%s FOR UPDATE",
                (candidate["case_id"], self.binding.manager_id),
            ).fetchone()
            if not case:
                stale += 1
                continue
            try:
                work = self._work(connection, case, now)
            except CaseError as error:
                if error.code != "colleague_current_work_unavailable":
                    raise
                stale += 1
                continue
            item = self._summary(case, work)
            if request.command.name == "reconcile":
                if reconcile_work(connection, case, work, now) == "blocked":
                    work = self._work(connection, case, now)
                    item = self._summary(case, work)
                item["processing_request"] = self._trigger(connection, work, request, now)
            items.append(item)
        last = candidates[request.limit - 1] if len(candidates) >= request.limit else None
        more = len(candidates) > request.limit
        if request.command.name == "reconcile":
            connection.execute(
                "UPDATE colleague_reconciliation SET cursor_time=%s,cursor_work_id=%s,"
                "updated_at=%s WHERE workload_id=%s",
                (
                    last["queued_at"] if more else None,
                    last["work_id"] if more else None,
                    now,
                    workload,
                ),
            )
        return {
            "work": items,
            "skipped_stale": stale,
            "has_more": more,
            "next_cursor": {
                "queued_at": last["queued_at"].isoformat(),
                "work_id": str(last["work_id"]),
            }
            if last and len(candidates) > request.limit
            else None,
            "dispatch_gate": "hired_route_unverified",
            "expired_blocked": expired_blocked,
            "expiry_reconciliation_pending": (
                request.command.name == "reconcile" and expired_blocked == request.limit
            ),
        }

    def run_once(self, processor, route=None, *, now=None):
        now = now or datetime.now(UTC)
        self.binding.check(
            self.database, Role.FRAUD, processor.authority.workloads.get(Role.FRAUD), now
        )
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT r.work_id FROM colleague_triggers r JOIN agent_delivery_work w "
                "ON w.work_id=r.work_id JOIN cases c ON c.case_id=w.case_id "
                "WHERE r.status='pending' AND w.examiner_id=%s AND c.examiner_id=w.examiner_id "
                "AND w.status IN ('queued','retrying') "
                "AND (w.next_attempt_at IS NULL OR w.next_attempt_at<=%s) "
                "ORDER BY r.requested_at,r.work_id LIMIT 1 FOR UPDATE OF r SKIP LOCKED",
                (self.binding.manager_id, now),
            ).fetchone()
            if not row:
                return "idle"
        outcome = AgentDelivery(self.database).dispatch_once(
            processor, route, now=now, work_id=row["work_id"], role="FraudScoring"
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE colleague_triggers SET status=%s,outcome=%s WHERE work_id=%s",
                (
                    "blocked"
                    if outcome == "blocked"
                    else "pending"
                    if outcome in {"retrying", "published", "idle"}
                    else "attempted",
                    outcome,
                    row["work_id"],
                ),
            )
        return outcome


ColleagueService = FraudCollaborationService


def publish_reply(database, sender, *, queue_role, now=None):
    if queue_role != Role.FRAUD or collaboration_setting("ENABLED") != "true":
        return False
    now = now or datetime.now(UTC)
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM colleague_replies WHERE published_at IS NULL AND expires_at>%s "
            "ORDER BY expires_at LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now,),
        ).fetchone()
        if not row:
            return False
        sender.send(row["payload"], row["expires_at"] - now)
        connection.execute(
            "UPDATE colleague_replies SET published_at=%s WHERE request_id=%s",
            (now, row["request_id"]),
        )
        return True
