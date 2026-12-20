import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field, model_validator

from filewize.cases import safe_projection
from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.examiner_notifications import ExaminerSubmission, SubmissionDocument

ACTIVE_STATES = {"Submitted", "Assessing", "AwaitingTaxpayer", "NeedsExaminerReview"}


class SupervisorAction(Contract):
    request_id: UUID
    expected_record_version: int = Field(ge=1)
    action: Literal["escalate", "review", "return", "resolve", "reassign"]
    reason_code: Literal[
        "workload_balance",
        "examiner_unavailable",
        "assessment_exception",
        "evidence_question",
        "policy_question",
        "follow_up",
    ]
    reason: str = Field(min_length=5, max_length=1000, pattern=r"\S")
    target_examiner_id: UUID | None = None
    escalation_id: UUID | None = None
    expected_escalation_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def action_fields(self):
        if (self.action == "reassign") != (self.target_examiner_id is not None):
            raise ValueError("A reassignment requires exactly one target examiner")
        reviewing = self.action in {"review", "return", "resolve"}
        if reviewing != (self.escalation_id is not None):
            raise ValueError("An intervention requires an escalation")
        if reviewing != (self.expected_escalation_version is not None):
            raise ValueError("An intervention requires its current escalation version")
        return self


class SupervisorCommand(Contract):
    project_id: UUID
    case_id: UUID
    actor_id: UUID
    actor_role: Literal["Supervisor", "Examiner"]
    created_at: AwareDatetime
    expires_at: AwareDatetime
    intent: SupervisorAction

    @model_validator(mode="after")
    def binding(self):
        if not timedelta(0) < self.expires_at - self.created_at <= timedelta(minutes=5):
            raise ValueError("Supervisor commands have a maximum five-minute lifetime")
        if (self.intent.action == "escalate") != (self.actor_role == "Examiner"):
            raise ValueError("Examiner escalation and supervisor intervention are separate")
        return self


class SupervisorSnapshot(Contract):
    project_id: UUID
    submission: ExaminerSubmission
    examiner_name: str
    operational_deadline: AwareDatetime
    assignment_follow_up: bool
    escalations: list[dict]
    history: list[dict]
    assessments: list[dict] = Field(default_factory=list)


def command_digest(command):
    return hashlib.sha256(command.model_dump_json().encode()).hexdigest()


class SupervisorLedger:
    def __init__(self, database):
        self.database = database

    def scope(self, connection):
        row = connection.execute("SELECT project_id FROM supervisor_project").fetchone()
        if (
            self.database.settings.supervisor_project_id is None
            or row is None
            or row["project_id"] != self.database.settings.supervisor_project_id
        ):
            raise CaseError("supervisor_scope_not_configured", 503)
        return row["project_id"]

    def apply(self, command: SupervisorCommand, now=None):
        now = now or datetime.now(UTC)
        with self.database.transaction() as connection:
            project = self.scope(connection)
            if command.project_id != project:
                raise CaseError("supervisor_scope_mismatch", 403)
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"supervisor:{command.intent.request_id}",),
            )
            previous = connection.execute(
                "SELECT * FROM supervisor_commands WHERE request_id=%s",
                (command.intent.request_id,),
            ).fetchone()
            digest = command_digest(command)
            if previous:
                if previous["intent_hash"] != digest:
                    raise CaseError("idempotency_key_reused")
                return previous["outcome"]
            try:
                # Roll back a rejected mutation without losing the durable rejection.
                with connection.transaction():
                    result = self._apply(connection, command, now)
            except CaseError as error:
                if error.status == 503:
                    raise
                result = {"status": "rejected", "code": error.code}
            connection.execute(
                "INSERT INTO supervisor_commands VALUES (%s,%s,%s,%s,%s)",
                (command.intent.request_id, project, digest, Jsonb(result), now),
            )
            return result

    def _apply(self, connection, command, now):
        intent = command.intent
        if command.created_at > now or command.expires_at <= now:
            raise CaseError("supervisor_request_expired")
        row = connection.execute(
            "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (command.case_id,)
        ).fetchone()
        if row is None:
            raise CaseError("case_not_found", 404)
        if intent.expected_record_version != row["record_version"]:
            raise CaseError("stale_record_version")
        if row["state"] not in ACTIVE_STATES:
            raise CaseError("supervisor_case_not_actionable")
        if command.actor_role == "Examiner" and command.actor_id != row["examiner_id"]:
            raise CaseError("examiner_mismatch", 403)
        if intent.action == "escalate":
            if connection.execute(
                "SELECT 1 FROM supervisor_escalations WHERE case_id=%s "
                "AND status IN ('requested','under_review')",
                (command.case_id,),
            ).fetchone():
                raise CaseError("escalation_already_open")
            connection.execute(
                "INSERT INTO supervisor_escalations "
                "(escalation_id,case_id,requester_id,status,version,reason_code,question,"
                "created_at,updated_at) VALUES (%s,%s,%s,'requested',1,%s,%s,%s,%s)",
                (
                    intent.request_id,
                    command.case_id,
                    command.actor_id,
                    intent.reason_code,
                    intent.reason,
                    now,
                    now,
                ),
            )
        elif intent.action == "reassign":
            if not self.database.settings.supervisor_reassignment_enabled:
                raise CaseError("supervisor_reassignment_not_activated")
            if intent.target_examiner_id == row["examiner_id"]:
                raise CaseError("examiner_unchanged")
            target = connection.execute(
                "SELECT * FROM examiner_roster WHERE examiner_id=%s FOR SHARE",
                (intent.target_examiner_id,),
            ).fetchone()
            age = timedelta(seconds=self.database.settings.examiner_roster_max_age_seconds)
            if (
                target is None
                or not target["eligible"]
                or not now - age <= target["verified_at"] <= now
            ):
                raise CaseError("target_examiner_ineligible")
            if connection.execute(
                "SELECT 1 FROM operations WHERE case_id=%s", (command.case_id,)
            ).fetchone():
                raise CaseError("execution_prevents_reassignment")
            connection.execute(
                "UPDATE cases SET examiner_id=%s,record_version=record_version+1,updated_at=%s "
                "WHERE case_id=%s",
                (intent.target_examiner_id, now, command.case_id),
            )
            connection.execute(
                "INSERT INTO supervisor_assignments VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(case_id) DO UPDATE SET request_id=EXCLUDED.request_id,"
                "previous_examiner_id=EXCLUDED.previous_examiner_id,"
                "examiner_id=EXCLUDED.examiner_id,record_version=EXCLUDED.record_version,"
                "changed_at=EXCLUDED.changed_at",
                (
                    command.case_id,
                    intent.request_id,
                    row["examiner_id"],
                    intent.target_examiner_id,
                    row["record_version"] + 1,
                    now,
                ),
            )
        else:
            escalation = connection.execute(
                "SELECT * FROM supervisor_escalations WHERE escalation_id=%s "
                "AND case_id=%s FOR UPDATE",
                (intent.escalation_id, command.case_id),
            ).fetchone()
            if escalation is None:
                raise CaseError("escalation_not_found", 404)
            if escalation["version"] != intent.expected_escalation_version:
                raise CaseError("stale_escalation_version")
            if escalation["status"] not in {"requested", "under_review"}:
                raise CaseError("escalation_closed")
            if escalation["supervisor_id"] not in (None, command.actor_id):
                raise CaseError("escalation_owned_by_another_supervisor")
            status = {"review": "under_review", "return": "returned", "resolve": "resolved"}[
                intent.action
            ]
            connection.execute(
                "UPDATE supervisor_escalations SET status=%s,supervisor_id=%s,"
                "guidance=%s,version=version+1,updated_at=%s WHERE escalation_id=%s",
                (status, command.actor_id, intent.reason, now, intent.escalation_id),
            )
        connection.execute(
            "INSERT INTO supervisor_history VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                intent.request_id,
                command.case_id,
                command.actor_id,
                command.actor_role,
                intent.action,
                intent.reason_code,
                intent.reason,
                row["examiner_id"] if intent.action == "reassign" else None,
                intent.target_examiner_id,
                now,
            ),
        )
        return {"status": "recorded", "code": "supervisor_action_recorded"}

    def snapshots(self, names=None):
        names = names or {}
        now = datetime.now(UTC)
        with self.database.transaction() as connection:
            project = self.scope(connection)
            rows = connection.execute(
                "SELECT c.*,o.expires_at,o.published_at FROM cases c JOIN outbox o "
                "ON o.case_id=c.case_id AND o.kind='case.submitted.v1' "
                "ORDER BY c.created_at,c.case_id LIMIT 10001"
            ).fetchall()
            if len(rows) > 10_000:
                raise CaseError("supervisor_projection_limit_exceeded", 503)
            result = []
            for row in rows:
                documents = connection.execute(
                    "SELECT * FROM uploaded_documents WHERE case_id=%s "
                    "ORDER BY uploaded_at,document_id",
                    (row["case_id"],),
                ).fetchall()
                escalations = connection.execute(
                    "SELECT * FROM supervisor_escalations WHERE case_id=%s "
                    "ORDER BY created_at,escalation_id LIMIT 1001",
                    (row["case_id"],),
                ).fetchall()
                history = connection.execute(
                    "SELECT event_id,actor_id,actor_role,action,reason_code,reason,occurred_at,"
                    "previous_examiner_id,examiner_id FROM supervisor_history WHERE case_id=%s "
                    "ORDER BY occurred_at,event_id LIMIT 1001",
                    (row["case_id"],),
                ).fetchall()
                workflow = connection.execute(
                    "SELECT event_id,actor_id,actor_kind AS actor_role,code AS action,"
                    "code AS reason,occurred_at,record_version FROM case_events "
                    "WHERE case_id=%s ORDER BY occurred_at,event_id LIMIT 1001",
                    (row["case_id"],),
                ).fetchall()
                if len(escalations) > 1000 or len(history) + len(workflow) > 1000:
                    raise CaseError("supervisor_history_limit_exceeded", 503)
                transfer = connection.execute(
                    "SELECT 1 FROM supervisor_assignments WHERE case_id=%s", (row["case_id"],)
                ).fetchone()
                reports = connection.execute(
                    "SELECT payload->>'agent_role' AS role,payload->>'status' AS status,"
                    "payload->>'reason' AS reason,payload->>'created_at' AS created_at "
                    "FROM agent_reports WHERE case_id=%s ORDER BY message_id LIMIT 101",
                    (row["case_id"],),
                ).fetchall()
                if len(reports) > 100:
                    raise CaseError("supervisor_assessment_limit_exceeded", 503)
                result.append(
                    SupervisorSnapshot(
                        project_id=project,
                        submission=ExaminerSubmission(
                            case=safe_projection(
                                {**row, "assignment_follow_up": bool(transfer)}, now
                            ),
                            examiner_id=row["examiner_id"],
                            confirmed_information=row["filing"].get("confirmed_information"),
                            requested_refund_cents=row["filing"]["requested_refund_cents"],
                            documents=[
                                SubmissionDocument(
                                    **{
                                        key: document[key]
                                        for key in (
                                            "document_id",
                                            "document_type",
                                            "content_type",
                                            "size_bytes",
                                            "taxpayer_id",
                                            "content_sha256",
                                        )
                                    }
                                )
                                for document in documents
                            ],
                            notify=False,
                        ),
                        examiner_name=names.get(str(row["examiner_id"]), "Assigned examiner"),
                        operational_deadline=row["expires_at"],
                        assignment_follow_up=bool(transfer),
                        assessments=[
                            {
                                **report,
                                "authority": "historical_not_revalidated"
                                if transfer
                                else "admitted_report_metadata",
                            }
                            for report in reports
                        ],
                        escalations=json.loads(json.dumps(escalations, default=str)),
                        history=json.loads(
                            json.dumps(
                                sorted(
                                    history + workflow,
                                    key=lambda item: (item["occurred_at"], str(item["event_id"])),
                                ),
                                default=str,
                            )
                        ),
                    )
                )
            return result
