"""Local ledger consumers, not agent dispatch or a hosted invocation transport."""

import logging
from datetime import UTC, datetime

from filewize_agents.contracts import Completion, Handoff, Observation, Role, Task, Tool
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from filewize.agent_authority import reference
from filewize.agent_delivery import bound_version_current, claim_input, safe_tool_input
from filewize.cases import CASE_SELECT, fingerprint
from filewize.contracts import AgentReport, RiskAssessment, VerificationAssessment
from filewize.errors import CaseError

logger = logging.getLogger("filewize.agent_consumers")


class AgentConsumers:
    def __init__(self, database):
        self.database = database

    def read_risk_handoff(self, connection, case, task, now):
        source_row = connection.execute(
            "SELECT * FROM agent_tasks WHERE chain_id=%s AND role=%s",
            (task.chain_id, Role.FRAUD.value),
        ).fetchone()
        if source_row is None or source_row["status"] != "completed":
            return None
        try:
            source = Task.model_validate(source_row["payload"])
            handoff_id = reference(source.task_id, "handoff:Verification:risk_ready")
            event = connection.execute(
                "SELECT * FROM agent_binding_outbox WHERE event_id=%s",
                (reference(source.task_id, f"agent.handoff.ready:{handoff_id}"),),
            ).fetchone()
            if (
                source.task_id != source_row["task_id"]
                or source.case_id != source_row["case_id"]
                or source.chain_id != source_row["chain_id"]
                or source.actor_id != source_row["actor_id"]
                or source.role != Role.FRAUD
                or source.trigger != "submission"
                or source.case_id != task.case_id
                or source.chain_id != task.chain_id
                or source.command_id != task.command_id
                or source.correlation_id != task.correlation_id
                or source.examiner_id != task.examiner_id
                or source.tenant_id != task.tenant_id
                or source.actor_id != case["taxpayer_id"]
                or not bound_version_current(source.record_version, case)
                or not bound_version_current(task.record_version, case)
                or source.inputs != task.inputs
                or source.expires_at != task.expires_at
                or (source.work_id is None and now >= source.expires_at)
                or event is None
                or event["case_id"] != task.case_id
                or event["task_id"] != source.task_id
                or event["examiner_id"] != task.examiner_id
                or event["kind"] != "agent.handoff.ready"
                or event["reference"] != handoff_id
                or event["expires_at"] != source.expires_at
            ):
                raise CaseError("risk_handoff_binding_invalid")
            self._artifact(connection, event, source)
            completion = Completion.model_validate(
                connection.execute(
                    "SELECT payload FROM agent_completions WHERE task_id=%s", (source.task_id,)
                ).fetchone()["payload"]
            )
            operations = {
                row["operation_id"]: Observation.model_validate(row["observation"])
                for row in connection.execute(
                    "SELECT operation_id,observation FROM agent_operations WHERE task_id=%s",
                    (source.task_id,),
                ).fetchall()
            }
            features = operations.get(reference(source.task_id, f"tool:{Tool.FEATURES}:None"))
            score = operations.get(reference(source.task_id, f"tool:{Tool.SCORE}:None"))
            risk = completion.risk
            if (
                completion.report.status != "completed"
                or not any(
                    item.handoff_id == handoff_id
                    and item.target == "Verification"
                    and item.action == "risk_ready"
                    for item in completion.handoffs
                )
                or risk is None
                or risk.case_id != task.case_id
                or risk.inputs != task.inputs
                or features is None
                or features.tool != Tool.FEATURES
                or features.state != "completed"
                or score is None
                or score.tool != Tool.SCORE
                or score.state != "completed"
                or score.risk != risk
            ):
                raise CaseError("risk_handoff_binding_invalid")
            evidence = {item.reference: item for item in features.evidence}
            if not set(risk.source_references) <= evidence.keys():
                raise CaseError("risk_handoff_binding_invalid")
            snapshot = claim_input(connection, case, source, now)
            if snapshot.work_id != source.work_id or snapshot.input_digest != source.input_digest:
                raise CaseError("risk_handoff_binding_invalid")
            expected = safe_tool_input(snapshot)
            sources = tuple(evidence[ref] for ref in risk.source_references)
            if any(
                item.case_id != task.case_id
                or item.inputs != task.inputs
                or item.record_version != source.record_version
                or item.kind != "features"
                or item.audience != "internal"
                or item.quotable
                or not now < item.expires_at <= task.expires_at
                or item.text != expected
                for item in sources
            ):
                raise CaseError("risk_handoff_binding_invalid")
            # Fraud ran at the submitted version and Verification at the workflow's Assessing
            # version; the evidence is re-bound so every later check against this task still holds.
            sources = tuple(
                item.model_copy(update={"record_version": task.record_version}) for item in sources
            )
            return Observation(tool=Tool.RISK, state="completed", evidence=sources, risk=risk)
        except ValidationError:
            raise CaseError("risk_handoff_binding_invalid") from None

    def _artifact(self, connection, event, task):
        if event["kind"] == "agent.recovery.required":
            recovery = connection.execute(
                "SELECT * FROM agent_recovery_tasks WHERE recovery_id=%s",
                (event["reference"],),
            ).fetchone()
            if (
                recovery is None
                or recovery["task_id"] != task.task_id
                or recovery["examiner_id"] != task.examiner_id
            ):
                raise CaseError("agent_recovery_binding_invalid")
            return "available", "agent_recovery_projected"
        completion, report = self._verified_completion(connection, task)
        if event["kind"] == "agent.report.ready":
            if event["reference"] != report.message_id:
                raise CaseError("agent_report_binding_invalid")
            return "available", "agent_report_projected"
        if event["kind"] != "agent.handoff.ready":
            raise CaseError("agent_event_kind_not_supported")
        handoff = self._verified_handoff(connection, task, completion, event["reference"])
        if (handoff.target, handoff.action) == ("assigned-examiner", "human_review"):
            return "available", "agent_human_review_projected"
        if (
            task.role == Role.EXAMINER
            and handoff.target in {"FraudScoring", "Verification"}
            and handoff.action == "targeted_recheck"
        ):
            return "blocked", "agent_recheck_attestation_not_bound"
        return "blocked", "agent_downstream_protocol_not_bound"

    def _verified_completion(self, connection, task):
        stored = connection.execute(
            "SELECT * FROM agent_completions WHERE task_id=%s", (task.task_id,)
        ).fetchone()
        if not stored:
            raise CaseError("agent_completion_not_committed")
        if stored["canonical_hash"] is None:
            raise CaseError("agent_completion_integrity_unavailable")
        if fingerprint(stored["payload"]) != stored["canonical_hash"]:
            raise CaseError("agent_completion_integrity_mismatch")
        completion = Completion.model_validate(stored["payload"])
        if (
            completion.task_id != task.task_id
            or completion.case_id != task.case_id
            or completion.chain_id != task.chain_id
            or completion.inputs != task.inputs
            or completion.record_version != task.record_version
            or completion.result_id != reference(task.task_id, "result")
            or stored["result_id"] != completion.result_id
        ):
            raise CaseError("agent_completion_binding_invalid")
        report_row = connection.execute(
            "SELECT * FROM agent_reports WHERE message_id=%s",
            (completion.report.message_id,),
        ).fetchone()
        inbox = connection.execute(
            "SELECT * FROM inbox WHERE message_id=%s", (completion.report.message_id,)
        ).fetchone()
        report = AgentReport.model_validate(completion.report.model_dump(mode="json"))
        if (
            report_row is None
            or inbox is None
            or report_row["case_id"] != task.case_id
            or report_row["examiner_id"] != task.examiner_id
            or report_row["role"] != task.role.value
            or report_row["payload"] != report.model_dump(mode="json")
            or inbox["case_id"] != task.case_id
            or inbox["payload_hash"] != fingerprint(report.model_dump(mode="json"))
            or report.examiner_id != task.examiner_id
            or report.case_id != task.case_id
            or report.command_id != task.command_id
            or report.correlation_id != task.correlation_id
            or report.inputs.model_dump() != task.inputs.model_dump()
            or report.agent_role != task.role
            or report.result_reference != completion.result_id
        ):
            raise CaseError("agent_report_binding_invalid")
        return completion, report

    def _verified_handoff(self, connection, task, completion, handoff_id):
        row = connection.execute(
            "SELECT * FROM agent_handoffs WHERE handoff_id=%s", (handoff_id,)
        ).fetchone()
        if row is None or row["task_id"] != task.task_id:
            raise CaseError("agent_handoff_binding_invalid")
        handoff = Handoff.model_validate(row["payload"])
        if handoff not in completion.handoffs or (
            handoff.handoff_id != handoff_id
            or handoff.case_id != task.case_id
            or handoff.task_id != task.task_id
            or handoff.chain_id != task.chain_id
            or handoff.examiner_id != task.examiner_id
            or handoff.source_role != task.role
            or handoff.inputs != task.inputs
            or handoff.result_reference != completion.result_id
            or handoff.deadline != task.expires_at
        ):
            raise CaseError("agent_handoff_binding_invalid")
        return handoff

    def read_assessments(self, connection, case, now):
        """Return the Verification agent's committed (risk, verification) for the case workflow.

        Anything missing, stale or misbound returns None so the caller falls back to a path
        that can never auto-release. Values are re-read from the ledger, never from a caller.
        """
        row = connection.execute(
            "SELECT t.* FROM agent_tasks t JOIN agent_chains c ON c.chain_id=t.chain_id "
            "WHERE t.case_id=%s AND t.role=%s AND t.status='completed' AND NOT c.revoked",
            (case["case_id"], Role.VERIFICATION.value),
        ).fetchone()
        if row is None:
            return None
        try:
            task = Task.model_validate(row["payload"])
            if (
                task.task_id != row["task_id"]
                or task.role != Role.VERIFICATION
                or task.case_id != case["case_id"]
                or task.actor_id != row["actor_id"]
                or task.examiner_id != case["examiner_id"]
                or task.tenant_id != self.database.settings.tenant_id
                or task.inputs.model_dump() != case["inputs"]
                or task.actor_id
                != (case["taxpayer_id"] if task.trigger == "submission" else case["examiner_id"])
                or (task.work_id is None and now >= task.expires_at)
                or task.chain_id != row["chain_id"]
            ):
                return None
            completion, _ = self._verified_completion(connection, task)
            handoff_id = reference(task.task_id, "handoff:case-workflow:assessment_ready")
            self._verified_handoff(connection, task, completion, handoff_id)
            risk, verification = completion.risk, completion.verification
            if (
                completion.report.status != "completed"
                or risk is None
                or verification is None
                or verification.risk_assessment_id != risk.assessment_id
                or risk.case_id != task.case_id
                or verification.case_id != task.case_id
                or risk.inputs != task.inputs
                or verification.inputs != task.inputs
            ):
                return None
            return (
                RiskAssessment.model_validate(risk.model_dump(mode="json")),
                VerificationAssessment.model_validate(verification.model_dump(mode="json")),
            )
        except (CaseError, ValidationError):
            return None

    @staticmethod
    def _event_deadline(event, case, work_id):
        """Work-bound events outlive the case command window; only their own expiry applies."""
        if work_id is not None:
            return event["expires_at"]
        return min(event["expires_at"], case["expires_at"])

    def _project(self, connection, event, case, task_row, status, reason, now):
        connection.execute(
            "INSERT INTO agent_work_items VALUES "
            "(%s,%s,%s,%s,%s,%s,'assigned-examiner',%s,%s,%s,%s,%s,%s)",
            (
                event["event_id"],
                case["case_id"],
                task_row["task_id"],
                case["examiner_id"],
                event["reference"] if status != "rejected" else None,
                event["kind"] if status != "rejected" else "agent.recovery.required",
                case["record_version"],
                Jsonb(case["inputs"]),
                status,
                reason,
                self._event_deadline(event, case, task_row["payload"].get("work_id")),
                now,
            ),
        )

    def consume(self, event_id=None, *, now=None):
        """Return only after local projection/receipt commit, never a remote-business ack."""
        now = now or datetime.now(UTC)
        with self.database.transaction() as connection:
            event = connection.execute(
                "SELECT * FROM agent_binding_outbox "
                + ("WHERE event_id=%s " if event_id else "WHERE consumed_at IS NULL ")
                + "ORDER BY expires_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED",
                (event_id,) if event_id else (),
            ).fetchone()
            if event is None:
                return "idle"
            intent = {
                key: value.isoformat() if key == "expires_at" else str(value)
                for key, value in event.items()
                if key not in {"consumed_at", "acknowledged_at"}
            }
            event_hash = fingerprint(intent)
            receipt = connection.execute(
                "SELECT * FROM agent_consumer_receipts WHERE event_id=%s",
                (event["event_id"],),
            ).fetchone()
            if receipt:
                if receipt["event_hash"] != event_hash:
                    raise CaseError("agent_outbox_replay_changed")
                return receipt["disposition"]
            task_row = connection.execute(
                "SELECT * FROM agent_tasks WHERE task_id=%s", (event["task_id"],)
            ).fetchone()
            case = connection.execute(
                CASE_SELECT + "WHERE c.case_id=%s FOR UPDATE OF c",
                (task_row["case_id"],),
            ).fetchone()
            status, reason = "rejected", "invalid_agent_artifact"
            try:
                task = Task.model_validate(task_row["payload"])
                chain = connection.execute(
                    "SELECT * FROM agent_chains WHERE chain_id=%s", (task_row["chain_id"],)
                ).fetchone()
                if (
                    task.case_id != case["case_id"]
                    or task.task_id != task_row["task_id"]
                    or task.chain_id != task_row["chain_id"]
                    or task_row["actor_id"] != task.actor_id
                    or task_row["role"] != task.role.value
                    or chain["case_id"] != case["case_id"]
                    or chain["tenant_id"] != task.tenant_id
                    or chain["examiner_id"] != task.examiner_id
                    or chain["inputs"] != case["inputs"]
                    or event["case_id"] != case["case_id"]
                    or event["examiner_id"] != task.examiner_id
                    or event["event_id"]
                    != reference(task.task_id, f"{event['kind']}:{event['reference']}")
                    or task.examiner_id != case["examiner_id"]
                    or task.tenant_id != self.database.settings.tenant_id
                    or not bound_version_current(task.record_version, case)
                    or task.inputs.model_dump() != case["inputs"]
                    or task.actor_id
                    != (
                        case["taxpayer_id"]
                        if task.role == Role.HELP or task.trigger == "submission"
                        else case["examiner_id"]
                    )
                    or chain["revoked"]
                    or (
                        event["kind"] != "agent.recovery.required"
                        and task_row["status"] != "completed"
                    )
                    or task_row["status"] == "revoked"
                    or event["expires_at"] != task.expires_at
                ):
                    raise CaseError("agent_event_stale_or_misbound")
                if self._event_deadline(event, case, task.work_id) <= now:
                    raise CaseError("agent_event_expired")
                status, reason = self._artifact(connection, event, task)
            except CaseError as exc:
                reason = exc.code
            except ValidationError:
                reason = "invalid_agent_artifact"
            self._project(connection, event, case, task_row, status, reason, now)
            connection.execute(
                "INSERT INTO agent_consumer_receipts VALUES (%s,%s,%s,%s,%s)",
                (event["event_id"], event_hash, status, reason, now),
            )
            connection.execute(
                "UPDATE agent_binding_outbox SET consumed_at=%s,acknowledged_at=%s "
                "WHERE event_id=%s",
                (now, now if status == "available" else None, event["event_id"]),
            )
        logger.info("agent_event_consumed disposition=%s code=%s", status, reason)
        return status
