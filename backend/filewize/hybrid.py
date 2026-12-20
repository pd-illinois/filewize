from datetime import UTC, datetime, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from filewize.agent_consumers import AgentConsumers
from filewize.auto_release_notices import stage_auto_release_notices
from filewize.cases import audit, enqueue, fingerprint
from filewize.cloud.policy import evaluate, operation_id, stable_id
from filewize.contracts import (
    AuthorizationRequest,
    CaseCommand,
    CaseSnapshot,
    ExecutionAuthorized,
    ExecutionReceipt,
    HumanDecisionRecorded,
    HumanDecisionRequest,
    InputVersions,
    PolicyDecision,
    ReconcileRequest,
    ResultAcknowledgment,
    RiskAssessment,
    SimulatedReceipt,
    SnapshotReady,
    SnapshotRequest,
    VerificationAssessment,
)
from filewize.db import Database
from filewize.errors import CaseError
from filewize.protected_store import digest
from filewize.release_eligibility import ReleaseOutcome


def _duplicate_check_acceptable(state, settings) -> bool:
    # An unavailable check passes only under the explicit demo waiver; a detected duplicate never.
    return state == "clear" or (state == "unavailable" and settings.demo_duplicate_waiver_enabled)


class HybridLedger:
    def __init__(self, database: Database, store, release_service_factory=None):
        self.database = database
        self.store = store
        self._release_service_factory = release_service_factory

    def _require_release_eligibility(self, case_id):
        """Deterministic backend gate: only a current eligible_for_release_review result passes.

        Any unavailable service, storage failure or inconclusive result refuses the release.
        A transient failure is retryable (503); a definite "not eligible" is not.
        """
        factory = self._release_service_factory
        if factory is None:
            from filewize.release_facts import build_release_service as factory
        try:
            decision = factory(self.database).evaluate_hold_release(
                case_id, actor="backend:hybrid_authorize"
            )
        except Exception:
            raise CaseError("release_eligibility_unavailable", 503) from None
        if decision.evidence_version is None:
            raise CaseError("release_eligibility_unavailable", 503)
        if decision.outcome != ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW:
            raise CaseError("release_eligibility_not_met")

    def bind(self, connection, message, now, *, allow_expired=False):
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"result:{message.message_id}",),
        )
        content_hash = fingerprint(message.model_dump(mode="json"))
        prior = connection.execute(
            "SELECT payload_hash FROM inbox WHERE message_id=%s", (message.message_id,)
        ).fetchone()
        if prior:
            if prior["payload_hash"] != content_hash:
                raise CaseError("replay_payload_changed")
            return None
        row = connection.execute(
            "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (message.case_id,)
        ).fetchone()
        if row is None:
            raise CaseError("unknown_case")
        sent = connection.execute(
            "SELECT payload FROM outbox WHERE message_id=%s AND case_id=%s "
            "AND kind='case.submitted.v1'",
            (message.command_id, message.case_id),
        ).fetchone()
        if sent is None:
            raise CaseError("unknown_command")
        command = CaseCommand.model_validate(sent["payload"])
        from filewize.examiner_assignment import require_current_assignment

        require_current_assignment(connection, command, row, self.database.settings)
        if message.correlation_id != command.correlation_id:
            raise CaseError("correlation_mismatch")
        if message.created_at > now or message.created_at < command.created_at:
            raise CaseError("result_time_invalid")
        if not allow_expired and (
            message.expires_at <= now
            or command.expires_at <= now
            or message.expires_at > command.expires_at
        ):
            raise CaseError("result_expired")
        if hasattr(message, "inputs") and (
            message.inputs != InputVersions.model_validate(row["inputs"])
            or message.inputs != command.inputs
        ):
            raise CaseError("stale_inputs")
        return row, command, content_hash

    def record_inbox(self, connection, message, content_hash, now):
        connection.execute(
            "INSERT INTO inbox VALUES (%s,%s,%s,%s)",
            (message.message_id, message.case_id, content_hash, now),
        )

    def accept(self, message, now=None):
        now = now or datetime.now(UTC)
        with self.database.transaction() as connection:
            bound = self.bind(
                connection,
                message,
                now,
                allow_expired=isinstance(message, ExecutionReceipt),
            )
            if bound is None:
                return "duplicate"
            row, command, content_hash = bound
            if isinstance(message, SnapshotRequest):
                self.snapshot(connection, row, command, message, now, content_hash)
            elif isinstance(message, AuthorizationRequest):
                self.authorize(connection, row, command, message, now, content_hash)
            elif isinstance(message, ExecutionReceipt):
                self.receipt(connection, row, command, message, now, content_hash)
            else:
                raise CaseError("unsupported_hybrid_message")
        return "recorded"

    def snapshot(self, connection, row, command, request, now, content_hash):
        if request.expected_record_version != row["record_version"]:
            raise CaseError("stale_record_version")
        snapshot = CaseSnapshot(
            snapshot_id=request.message_id,
            case_id=request.case_id,
            command_id=command.message_id,
            record_version=row["record_version"],
            inputs=row["inputs"],
            examiner_id=row["examiner_id"],
            state=row["state"],
            filing=row["filing"],
            state_updated_at=row["updated_at"],
            **row["controls"],
        )
        sha256 = self.store.put("snapshot", snapshot.snapshot_id, snapshot.model_dump(mode="json"))
        self.publish_agent_assessments(connection, row, snapshot, now)
        self.record_inbox(connection, request, content_hash, now)
        connection.execute(
            "INSERT INTO snapshot_requests VALUES (%s,%s,%s,%s)",
            (request.message_id, request.case_id, snapshot.record_version, sha256),
        )
        enqueue(
            connection,
            SnapshotReady(
                message_id=stable_id(request.message_id, "ready"),
                case_id=request.case_id,
                correlation_id=request.correlation_id,
                created_at=now,
                expires_at=request.expires_at,
                command_id=command.message_id,
                request_id=request.message_id,
                snapshot_id=snapshot.snapshot_id,
                sha256=sha256,
                record_version=snapshot.record_version,
            ),
        )

    def publish_agent_assessments(self, connection, row, snapshot, now):
        """Offer the Verification agent's committed assessments to the case workflow.

        The pointer is keyed by the snapshot so the workflow can find it without reading the
        ledger. It is a convenience only: authorize() re-verifies against the ledger.
        """
        assessments = AgentConsumers(self.database).read_assessments(connection, row, now)
        if assessments is None:
            return
        risk, verification = assessments
        self.store.put("assessment", risk.assessment_id, risk.model_dump(mode="json"))
        self.store.put(
            "assessment", verification.assessment_id, verification.model_dump(mode="json")
        )
        self.store.put(
            "assessment",
            stable_id(snapshot.snapshot_id, "agent-assessments"),
            {
                "risk_id": str(risk.assessment_id),
                "verification_id": str(verification.assessment_id),
            },
        )

    def authorize(self, connection, row, command, request, now, content_hash):
        settings = self.database.settings
        if not settings.simulation_enabled:
            raise CaseError("simulation_not_enabled")
        # No examiner decision means the backend itself is the approver, which is allowed
        # only under the explicitly enabled low-risk test policy.
        auto_release = request.human_decision_id is None
        if auto_release and not settings.auto_release_low_risk_enabled:
            raise CaseError("human_authority_required")
        if request.operation_id != operation_id(request.case_id):
            raise CaseError("operation_id_mismatch")
        if request.expected_record_version != row["record_version"]:
            raise CaseError("stale_record_version")
        if row["state"] not in {"Assessing", "DecisionRecorded"} or (
            auto_release and row["state"] != "Assessing"
        ):
            raise CaseError("authorization_state_invalid")
        decision = PolicyDecision.model_validate(
            self.store.get("policy", request.policy_decision_id)
        )
        snapshot = connection.execute(
            "SELECT * FROM snapshot_requests WHERE request_id=%s AND case_id=%s",
            (decision.snapshot_id, request.case_id),
        ).fetchone()
        if (
            decision.decision_id != request.policy_decision_id
            or decision.case_id != request.case_id
            or decision.inputs != request.inputs
            or decision.record_version != row["record_version"]
            or snapshot is None
            or snapshot["record_version"] != row["record_version"]
            or decision.action != "release_hold_simulated"
            or decision.policy_version != settings.simulation_policy_version
            or decision.human_decision_id != request.human_decision_id
            or (auto_release and decision.reason != "auto_release_low_risk")
            or row["controls"]["holds"] != ["identity"]
            or not _duplicate_check_acceptable(row["controls"]["duplicate_check"], settings)
            or not row["controls"]["simulation_enabled"]
        ):
            raise CaseError("authorization_not_permitted")
        captured = self.store.get("snapshot", decision.snapshot_id)
        if digest(captured) != snapshot["sha256"]:
            raise CaseError("snapshot_digest_mismatch")
        risk = RiskAssessment.model_validate(self.store.get("assessment", decision.risk_id))
        verification = VerificationAssessment.model_validate(
            self.store.get("assessment", decision.verification_id)
        )
        expected = evaluate(
            CaseSnapshot.model_validate(captured),
            risk,
            verification,
            enabled=True,
            human_decision_id=request.human_decision_id,
            auto_release_enabled=settings.auto_release_low_risk_enabled,
            auto_release_max_score=settings.auto_release_max_score,
            waive_unavailable_duplicate=settings.demo_duplicate_waiver_enabled,
        )
        if expected != decision:
            raise CaseError("policy_evaluation_mismatch")
        if auto_release:
            # The cloud side must not be able to invent the score that waives examiner review.
            committed = AgentConsumers(self.database).read_assessments(connection, row, now)
            if committed != (risk, verification):
                raise CaseError("agent_assessment_not_committed")
        if not auto_release:
            human = connection.execute(
                "SELECT * FROM examiner_decisions WHERE decision_id=%s AND case_id=%s",
                (request.human_decision_id, request.case_id),
            ).fetchone()
            if (
                row["state"] != "DecisionRecorded"
                or human is None
                or human["actor_id"] != row["examiner_id"]
                or human["action"] != "release_hold_simulated"
                or human["record_version"] != row["record_version"]
            ):
                raise CaseError("human_authority_invalid")
        if connection.execute(
            "SELECT operation_id FROM operations WHERE case_id=%s", (request.case_id,)
        ).fetchone():
            raise CaseError("operation_already_reserved")
        if settings.release_eligibility_gate_enabled:
            self._require_release_eligibility(request.case_id)
        version = row["record_version"] + 1
        authorization = ExecutionAuthorized(
            message_id=stable_id(request.message_id, "authorized"),
            case_id=request.case_id,
            correlation_id=request.correlation_id,
            created_at=request.created_at,
            expires_at=request.expires_at,
            command_id=command.message_id,
            request_id=request.message_id,
            operation_id=request.operation_id,
            record_version=version,
            inputs=request.inputs,
            policy_decision_id=decision.decision_id,
        )
        self.store.put(
            "authorization", authorization.message_id, authorization.model_dump(mode="json")
        )
        self.record_inbox(connection, request, content_hash, now)
        connection.execute(
            "INSERT INTO operations (operation_id,case_id,command_id,authorization_payload,status) "
            "VALUES (%s,%s,%s,%s,'authorized')",
            (
                request.operation_id,
                request.case_id,
                command.message_id,
                Jsonb(authorization.model_dump(mode="json")),
            ),
        )
        connection.execute(
            "UPDATE cases SET state='ExecutionPending',record_version=%s,updated_at=%s "
            "WHERE case_id=%s",
            (version, now, request.case_id),
        )
        audit(
            connection,
            request.case_id,
            version,
            "execution.reserved",
            None,
            now,
            source_message_id=request.message_id,
        )
        if auto_release:
            audit(
                connection,
                request.case_id,
                version,
                "policy.auto_release_authorized",
                None,
                now,
                source_message_id=request.message_id,
                actor_kind="policy_system",
            )
        enqueue(connection, authorization)

    def receipt(self, connection, row, command, message, now, content_hash):
        operation = connection.execute(
            "SELECT * FROM operations WHERE operation_id=%s AND case_id=%s FOR UPDATE",
            (message.operation_id, message.case_id),
        ).fetchone()
        if operation is None:
            raise CaseError("unknown_operation")
        authorization = ExecutionAuthorized.model_validate(operation["authorization_payload"])
        receipt = SimulatedReceipt.model_validate(self.store.get("receipt", message.receipt_id))
        if (
            message.receipt_id != operation["operation_id"]
            or receipt.operation_id != operation["operation_id"]
            or receipt.authorization_id != authorization.message_id
            or receipt.case_id != row["case_id"]
            or receipt.inputs != authorization.inputs
            or receipt.policy_decision_id != authorization.policy_decision_id
            or receipt.executed_at < authorization.created_at
            or receipt.executed_at > authorization.expires_at
            or receipt.executed_at > now
        ):
            raise CaseError("receipt_binding_invalid")
        self.record_inbox(connection, message, content_hash, now)
        version = row["record_version"]
        if operation["status"] != "confirmed":
            if row["state"] != "ExecutionPending" or version != authorization.record_version:
                raise CaseError("execution_state_conflict")
            version += 1
            connection.execute(
                "UPDATE operations SET status='confirmed',receipt_id=%s,confirmed_at=%s "
                "WHERE operation_id=%s",
                (message.receipt_id, now, message.operation_id),
            )
            connection.execute(
                "UPDATE cases SET state='HoldReleased',record_version=%s,updated_at=%s "
                "WHERE case_id=%s",
                (version, now, message.case_id),
            )
            audit(
                connection,
                message.case_id,
                version,
                "execution.confirmed_simulated",
                None,
                now,
                source_message_id=message.message_id,
            )
            stage_auto_release_notices(connection, message.case_id, now)
        enqueue(
            connection,
            ResultAcknowledgment(
                message_id=stable_id(message.message_id, "ack"),
                case_id=message.case_id,
                correlation_id=command.correlation_id,
                created_at=now,
                expires_at=now + timedelta(days=7),
                result_id=message.message_id,
                record_version=version,
            ),
        )

    def examiner_decision(self, message: HumanDecisionRequest, now=None):
        now = now or datetime.now(UTC)
        with self.database.transaction() as connection:
            bound = self.bind(connection, message, now, allow_expired=True)
            if bound is None:
                return "duplicate"
            row, command, content_hash = bound
            reason = None
            if message.actor_id != row["examiner_id"]:
                reason = "examiner_mismatch"
            elif (
                message.expires_at <= now
                or command.expires_at <= now
                or message.expires_at > command.expires_at
            ):
                reason = "decision_expired"
            elif message.expected_record_version != row["record_version"]:
                reason = "stale_record_version"
            elif row["state"] != "NeedsExaminerReview":
                reason = "decision_state_invalid"
            self.record_inbox(connection, message, content_hash, now)
            version = row["record_version"]
            if reason is None:
                version += 1
                connection.execute(
                    "INSERT INTO examiner_decisions VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        message.message_id,
                        message.case_id,
                        message.actor_id,
                        message.action,
                        message.rationale,
                        version,
                    ),
                )
                state = "Held" if message.action == "retain_hold" else "DecisionRecorded"
                connection.execute(
                    "UPDATE cases SET state=%s,record_version=%s,updated_at=%s WHERE case_id=%s",
                    (state, version, now, message.case_id),
                )
                audit(
                    connection,
                    message.case_id,
                    version,
                    "examiner.decision_recorded",
                    message.actor_id,
                    now,
                    source_message_id=message.message_id,
                    actor_kind="examiner_gateway",
                )
            enqueue(
                connection,
                HumanDecisionRecorded(
                    message_id=stable_id(message.message_id, "recorded"),
                    case_id=message.case_id,
                    correlation_id=command.correlation_id,
                    created_at=now,
                    expires_at=now + timedelta(days=1),
                    command_id=command.message_id,
                    request_id=message.message_id,
                    action=message.action,
                    record_version=version,
                    outcome="rejected" if reason else "recorded",
                    reason=reason or "authorized_examiner",
                ),
            )
        return "rejected" if reason else "recorded"

    def queue_reconciliation(self, now=None):
        now = now or datetime.now(UTC)
        count = 0
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM operations WHERE status='authorized' "
                "AND (last_reconciled_at IS NULL OR last_reconciled_at < %s) "
                "FOR UPDATE SKIP LOCKED",
                (now - timedelta(minutes=5),),
            ).fetchall()
            for row in rows:
                authorization = ExecutionAuthorized.model_validate(row["authorization_payload"])
                if authorization.created_at > now - timedelta(minutes=5):
                    continue
                enqueue(
                    connection,
                    ReconcileRequest(
                        message_id=uuid4(),
                        case_id=row["case_id"],
                        correlation_id=authorization.correlation_id,
                        created_at=now,
                        expires_at=now + timedelta(hours=1),
                        command_id=row["command_id"],
                        operation_id=row["operation_id"],
                    ),
                )
                connection.execute(
                    "UPDATE operations SET last_reconciled_at=%s WHERE operation_id=%s",
                    (now, row["operation_id"]),
                )
                count += 1
        return count
