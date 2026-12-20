import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from filewize.auth import Principal
from filewize.contracts import (
    AgentExecution,
    AgentReport,
    CaseCommand,
    CaseState,
    ExaminerCase,
    Filing,
    InputVersions,
    ProgressResult,
    ResultAcknowledgment,
    SubmittedClaim,
    TaxpayerCase,
)
from filewize.db import Database
from filewize.document_reviews import validate_review
from filewize.documents import receipt, validate_attachments
from filewize.errors import CaseError
from filewize.examiner_assignment import choose_examiner, require_current_assignment
from filewize.expiry import NO_EXPIRY


def fingerprint(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def require_role(principal: Principal, role: str):
    if role not in principal.roles:
        raise CaseError("role_not_permitted", 403)


def enqueue(connection, message):
    connection.execute(
        "INSERT INTO outbox (message_id, case_id, kind, payload, expires_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (
            message.message_id,
            message.case_id,
            message.kind,
            Jsonb(message.model_dump(mode="json")),
            message.expires_at,
        ),
    )


def audit(
    connection,
    case_id: UUID,
    version: int,
    code: str,
    actor: UUID | None,
    now: datetime,
    source_message_id: UUID | None = None,
    actor_kind: str | None = None,
    execution: AgentExecution | None = None,
):
    if execution is not None and (actor_kind != "agent_workload" or actor != execution.workload_id):
        raise CaseError("agent_execution_attribution_mismatch", 403)
    connection.execute(
        "INSERT INTO case_events "
        "(event_id,case_id,record_version,code,actor_id,actor_kind,source_message_id,"
        "occurred_at,execution) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            uuid4(),
            case_id,
            version,
            code,
            actor,
            actor_kind or ("taxpayer" if actor is not None else "workflow_transport"),
            source_message_id,
            now,
            Jsonb(execution.model_dump(mode="json")) if execution is not None else None,
        ),
    )


def safe_projection(row, now: datetime) -> TaxpayerCase:
    if row["expires_at"] <= now and row["state"] not in {
        CaseState.NEEDS_EXAMINER,
        CaseState.HOLD_RELEASED,
        CaseState.HELD,
    }:
        delivery = "expired"
    elif row["published_at"]:
        delivery = "published"
    elif row["expires_at"] <= now:
        delivery = "expired"
    else:
        delivery = "pending"
    next_step = {
        "Submitted": "Your filing is saved. Cloud assessment has not been confirmed.",
        "Assessing": "Assessment is in progress. No release or refund has been authorized.",
        "AwaitingTaxpayer": (
            "Verification needs attention. Secure action details are not yet available."
        ),
        "NeedsExaminerReview": "An assigned examiner must review your case.",
        "DecisionRecorded": "The examiner decision is recorded; execution is not confirmed.",
        "ExecutionPending": "Hold release is pending confirmation. No refund is paid.",
        "HoldReleased": "The project simulator confirmed a hold release. No refund was paid.",
        "Held": ("Your case remains on hold for examiner follow-up. This is not a fraud finding."),
    }[row["state"]]
    if delivery == "expired":
        next_step = "The assessment response window expired. Your case needs controlled recovery."
    if row.get("assignment_follow_up"):
        next_step = (
            "Your claim remains saved. Controlled examiner follow-up is required "
            "before assessment resumes."
        )
    return TaxpayerCase(
        case_id=row["case_id"],
        synthetic_reference=row["filing"]["synthetic_reference"],
        claim_reference=row["claim_reference"],
        tax_year=row["filing"]["tax_year"],
        submitted_at=row["created_at"],
        state=row["state"],
        record_version=row["record_version"],
        delivery=delivery,
        next_step=next_step,
        updated_at=row["updated_at"],
    )


CASE_SELECT = (
    "SELECT c.*, o.published_at, o.expires_at FROM cases c "
    "JOIN outbox o ON o.case_id = c.case_id AND o.kind = 'case.submitted.v1' "
)


class Cases:
    def __init__(self, database: Database, face_drafts=None):
        self.database = database
        self._face_drafts = face_drafts

    def project(self, connection, row, now):
        if self.database.settings.supervisor_project_id:
            transfer = connection.execute(
                "SELECT 1 FROM supervisor_assignments WHERE case_id=%s", (row["case_id"],)
            ).fetchone()
            row = {**row, "assignment_follow_up": bool(transfer)}
        return safe_projection(row, now)

    def submit(self, principal: Principal, filing: Filing, key: UUID) -> tuple[TaxpayerCase, bool]:
        require_role(principal, "Taxpayer")
        now = datetime.now(UTC)
        # The face draft is a one-time attachment, not filing content: a retry with the same key
        # must hash the same whichever draft it carries.
        content = filing.model_dump(mode="json", exclude={"face_draft_id"})
        digest = fingerprint(content)
        with self.database.transaction() as connection:
            # Serialize only this subject/key; retries cannot create two cases or outbox events.
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"submission:{principal.subject}:{key}",),
            )
            existing = connection.execute(
                CASE_SELECT + "WHERE c.taxpayer_id = %s AND c.idempotency_key = %s",
                (principal.subject, key),
            ).fetchone()
            if existing:
                if existing["filing_hash"] != digest:
                    raise CaseError("idempotency_key_reused")
                return safe_projection(existing, now), False
            attachments = (
                validate_attachments(connection, principal, filing.documents)
                if filing.documents
                else []
            )
            generated_pa40 = bool(attachments) and not any(
                item["document_type"] == "pa40" for item in attachments
            )
            validate_review(connection, principal, filing, now, require_pa40=generated_pa40)
            examiner = choose_examiner(
                connection, now, self.database.settings.examiner_roster_max_age_seconds
            )
            case_id = uuid4()
            simulation = self.database.settings.simulation_enabled
            inputs = InputVersions(
                filing=1,
                evidence=1,
                proofing_requirement=1,
                policy=self.database.settings.simulation_policy_version
                if simulation
                else "pending",
            )
            controls = {
                "holds": ["identity"],
                "duplicate_check": (
                    "clear"
                    if simulation and filing.simulation_scenario != "unavailable"
                    else "unavailable"
                ),
                "simulation_enabled": simulation,
            }
            connection.execute(
                "INSERT INTO cases (case_id,taxpayer_id,examiner_id,idempotency_key,filing_hash,"
                "filing,inputs,state,record_version,created_at,updated_at,controls) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    case_id,
                    principal.subject,
                    examiner,
                    key,
                    digest,
                    Jsonb(content),
                    Jsonb(inputs.model_dump()),
                    CaseState.SUBMITTED,
                    1,
                    now,
                    now,
                    Jsonb(controls),
                ),
            )
            if filing.documents:
                connection.execute(
                    "UPDATE uploaded_documents SET case_id = %s WHERE document_id = ANY(%s) "
                    "AND taxpayer_id = %s",
                    (case_id, filing.documents, principal.subject),
                )
            if self._face_drafts is not None:
                # Any failure here rolls back the whole filing; a missing or failed check files
                # the claim with that fact attached so the policy routes it to an examiner.
                actor = f"taxpayer:{principal.subject}"
                if filing.face_draft_id is None:
                    self._face_drafts.file_without_check(connection, case_id, 1, actor)
                else:
                    self._face_drafts.consume(
                        connection, filing.face_draft_id, principal.subject, case_id, 1, actor
                    )
            command = CaseCommand(
                message_id=uuid4(),
                case_id=case_id,
                correlation_id=uuid4(),
                created_at=now,
                expires_at=NO_EXPIRY,
                record_version=1,
                inputs=inputs,
                examiner_id=examiner,
            )
            if filing.documents and simulation:
                # Stand-in for the malware scanner that has no implementation yet: the verdict is
                # hash-bound, labelled synthetic, never written outside simulation, and valid only
                # for the workflow's own lifetime. It inspects nothing about the content.
                connection.execute(
                    "INSERT INTO document_admissions "
                    "SELECT document_id,content_sha256,'clean',"
                    "'synthetic-simulation-v1',true,%s,%s "
                    "FROM uploaded_documents WHERE case_id=%s",
                    (now, command.expires_at, case_id),
                )
            enqueue(connection, command)
            from filewize.agent_delivery import enqueue_work

            stored_case = connection.execute(
                "SELECT * FROM cases WHERE case_id=%s", (case_id,)
            ).fetchone()
            enqueue_work(connection, stored_case, NO_EXPIRY)
            from filewize.examiner_notifications import stage_submission

            stage_submission(connection, stored_case, command, now)
            audit(connection, case_id, 1, "case.submitted", principal.subject, now)
            row = connection.execute(CASE_SELECT + "WHERE c.case_id = %s", (case_id,)).fetchone()
            return safe_projection(row, now), True

    def list_taxpayer(self, principal: Principal) -> list[TaxpayerCase]:
        require_role(principal, "Taxpayer")
        with self.database.transaction() as connection:
            rows = connection.execute(
                CASE_SELECT + "WHERE c.taxpayer_id = %s ORDER BY c.created_at DESC LIMIT 100",
                (principal.subject,),
            ).fetchall()
            return [self.project(connection, row, datetime.now(UTC)) for row in rows]

    def get(self, principal: Principal, case_id: UUID, *, examiner: bool = False):
        require_role(principal, "Examiner" if examiner else "Taxpayer")
        with self.database.transaction() as connection:
            row = connection.execute(
                CASE_SELECT
                + "WHERE c.case_id = %s AND "
                + ("c.examiner_id = %s" if examiner else "c.taxpayer_id = %s"),
                (case_id, principal.subject),
            ).fetchone()
            if row is None:
                raise CaseError("case_not_found", 404)
            safe = self.project(connection, row, datetime.now(UTC))
            if not examiner:
                return safe
            reports = connection.execute(
                "SELECT payload FROM agent_reports WHERE case_id = %s AND examiner_id = %s",
                (case_id, principal.subject),
            ).fetchall()
            work = connection.execute(
                "SELECT event_id,task_id,reference,kind,audience,status,reason,expires_at,"
                "record_version,inputs FROM agent_work_items "
                "WHERE case_id=%s AND examiner_id=%s ORDER BY created_at,event_id LIMIT 100",
                (case_id, principal.subject),
            ).fetchall()
            for item in work:
                version = item.pop("record_version")
                inputs = item.pop("inputs")
                if (
                    version != row["record_version"]
                    or inputs != row["inputs"]
                    or item["expires_at"] <= datetime.now(UTC)
                ):
                    item.update(status="rejected", reason="agent_projection_stale")
            execution_events = connection.execute(
                "SELECT event_id,record_version,code,actor_id,source_message_id,occurred_at,"
                "execution FROM case_events WHERE case_id=%s AND actor_kind='agent_workload' "
                "AND execution IS NOT NULL ORDER BY occurred_at,event_id LIMIT 100",
                (case_id,),
            ).fetchall()
            return ExaminerCase(
                **safe.model_dump(),
                examiner_id=row["examiner_id"],
                inputs=row["inputs"],
                reports=[AgentReport.model_validate(report["payload"]) for report in reports],
                agent_work=work,
                execution_events=execution_events,
            )

    def submission(self, principal: Principal, case_id: UUID) -> SubmittedClaim:
        require_role(principal, "Taxpayer")
        with self.database.transaction() as connection:
            row = connection.execute(
                CASE_SELECT + "WHERE c.case_id = %s AND c.taxpayer_id = %s",
                (case_id, principal.subject),
            ).fetchone()
            if row is None:
                raise CaseError("case_not_found", 404)
            documents = connection.execute(
                "SELECT * FROM uploaded_documents WHERE case_id = %s AND taxpayer_id = %s "
                "ORDER BY uploaded_at, document_id",
                (case_id, principal.subject),
            ).fetchall()
            return SubmittedClaim(
                **self.project(connection, row, datetime.now(UTC)).model_dump(),
                confirmed_information=row["filing"].get("confirmed_information"),
                requested_refund_cents=row["filing"]["requested_refund_cents"],
                documents=[receipt(document) for document in documents],
            )

    def accept_result(
        self, result: ProgressResult | AgentReport, now: datetime | None = None
    ) -> str:
        now = now or datetime.now(UTC)
        digest = fingerprint(result.model_dump(mode="json"))
        with self.database.transaction() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"result:{result.message_id}",),
            )
            existing = connection.execute(
                "SELECT payload_hash FROM inbox WHERE message_id = %s", (result.message_id,)
            ).fetchone()
            if existing:
                if existing["payload_hash"] != digest:
                    raise CaseError("replay_payload_changed")
                return "duplicate"
            row = connection.execute(
                "SELECT * FROM cases WHERE case_id = %s FOR UPDATE", (result.case_id,)
            ).fetchone()
            if row is None:
                raise CaseError("unknown_case")
            sent = connection.execute(
                "SELECT payload FROM outbox WHERE message_id = %s AND case_id = %s "
                "AND kind = 'case.submitted.v1'",
                (result.command_id, result.case_id),
            ).fetchone()
            if sent is None:
                raise CaseError("unknown_command")
            command = CaseCommand.model_validate(sent["payload"])
            require_current_assignment(connection, command, row, self.database.settings)
            if result.correlation_id != command.correlation_id:
                raise CaseError("correlation_mismatch")
            if result.expires_at <= now or command.expires_at <= now:
                raise CaseError("result_expired")
            if (
                result.created_at > now
                or result.created_at < command.created_at
                or result.expires_at > command.expires_at
            ):
                raise CaseError("result_time_invalid")
            if (
                result.inputs != InputVersions.model_validate(row["inputs"])
                or result.inputs != command.inputs
            ):
                raise CaseError("stale_inputs")
            version = row["record_version"]
            if isinstance(result, ProgressResult):
                if result.expected_record_version != version:
                    raise CaseError("stale_record_version")
                transitions = {
                    "Submitted": {"Assessing", "NeedsExaminerReview"},
                    "Assessing": {"AwaitingTaxpayer", "NeedsExaminerReview"},
                    "AwaitingTaxpayer": {"Assessing", "NeedsExaminerReview"},
                    "NeedsExaminerReview": set(),
                }
                if result.state not in transitions[row["state"]]:
                    raise CaseError("transition_not_permitted")
                allowed_reasons = {
                    "Assessing": {"assessment_started"},
                    "AwaitingTaxpayer": {"documents_required", "proofing_required"},
                    "NeedsExaminerReview": {
                        "assessment_exception",
                        "provider_unavailable",
                        "human_review_required",
                    },
                }
                if result.reason not in allowed_reasons[result.state]:
                    raise CaseError("reason_not_permitted")
                version += 1
                connection.execute(
                    "UPDATE cases SET state = %s, record_version = %s, updated_at = %s, "
                    "action_reason = %s WHERE case_id = %s",
                    (
                        result.state,
                        version,
                        now,
                        result.reason if result.state == CaseState.AWAITING_TAXPAYER else None,
                        result.case_id,
                    ),
                )
            elif result.examiner_id != row["examiner_id"]:
                raise CaseError("examiner_mismatch")
            connection.execute(
                "INSERT INTO inbox VALUES (%s, %s, %s, %s)",
                (result.message_id, result.case_id, digest, now),
            )
            if isinstance(result, AgentReport):
                connection.execute(
                    "INSERT INTO agent_reports VALUES (%s, %s, %s, %s, %s)",
                    (
                        result.message_id,
                        result.case_id,
                        result.examiner_id,
                        result.agent_role,
                        Jsonb(result.model_dump(mode="json")),
                    ),
                )
            audit(
                connection,
                result.case_id,
                version,
                result.kind,
                None,
                now,
                source_message_id=result.message_id,
            )
            enqueue(
                connection,
                ResultAcknowledgment(
                    message_id=uuid4(),
                    case_id=result.case_id,
                    correlation_id=result.correlation_id,
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                    result_id=result.message_id,
                    record_version=version,
                ),
            )
        return "recorded"
