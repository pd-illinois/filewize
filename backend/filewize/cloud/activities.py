from datetime import UTC, datetime, timedelta
from uuid import UUID

from azure.core.exceptions import ResourceNotFoundError

from filewize.cloud.policy import AGENT_ASSESSMENTS_PENDING, evaluate, stable_id
from filewize.cloud.simulators import (
    execute_simulated_hold,
    simulated_risk,
    simulated_verification,
)
from filewize.contracts import (
    AuthorizationRequest,
    CaseCommand,
    CaseSnapshot,
    ExecutionReceipt,
    PolicyDecision,
    ProgressResult,
    ReconcileRequest,
    RiskAssessment,
    SnapshotReady,
    SnapshotRequest,
    VerificationAssessment,
)
from filewize.errors import CaseError
from filewize.protected_store import digest


def load_snapshot(runtime, data):
    ready = SnapshotReady.model_validate(data["snapshot"])
    content = runtime.store.get("snapshot", ready.snapshot_id)
    if digest(content) != ready.sha256:
        raise CaseError("snapshot_digest_mismatch")
    snapshot = CaseSnapshot.model_validate(content)
    if (
        snapshot.snapshot_id != ready.snapshot_id
        or snapshot.case_id != ready.case_id
        or snapshot.command_id != ready.command_id
        or snapshot.record_version != ready.record_version
    ):
        raise CaseError("snapshot_binding_mismatch")
    return snapshot


def _published_assessments(runtime, snapshot):
    """Return the ids of the Verification agent's assessments, or None to use the simulators."""
    try:
        pointer = runtime.store.get(
            "assessment", stable_id(snapshot.snapshot_id, "agent-assessments")
        )
        risk = RiskAssessment.model_validate(
            runtime.store.get("assessment", UUID(pointer["risk_id"]))
        )
        verification = VerificationAssessment.model_validate(
            runtime.store.get("assessment", UUID(pointer["verification_id"]))
        )
    except (ResourceNotFoundError, KeyError, ValueError):
        return None
    if (
        risk.case_id != snapshot.case_id
        or verification.case_id != snapshot.case_id
        or risk.inputs != snapshot.inputs
        or verification.inputs != snapshot.inputs
        or verification.risk_assessment_id != risk.assessment_id
    ):
        raise CaseError("agent_assessment_binding_mismatch")
    return {"risk": risk.assessment_id, "verification": verification.assessment_id}


def run_activity(runtime, operation: str, data):
    if operation == "publish":
        command = CaseCommand.model_validate(data["command"])
        message = {
            "case.progressed.v1": ProgressResult,
            "case.snapshot-requested.v1": SnapshotRequest,
            "execution.authorization-requested.v1": AuthorizationRequest,
        }[data["message"]["kind"]].model_validate(data["message"])
        runtime.publish(command, message, data.get("target_state"))
        return str(message.message_id)
    if operation in {"risk", "verification"}:
        snapshot = load_snapshot(runtime, data)
        published = _published_assessments(runtime, snapshot)
        if published is not None:
            return str(published[operation])
        if runtime.settings.workflow_require_agent_assessments:
            return AGENT_ASSESSMENTS_PENDING
        if operation == "risk":
            reference = stable_id(snapshot.command_id, "risk")
            try:
                assessment = simulated_risk(snapshot).model_dump(mode="json")
            except CaseError as exc:
                if exc.code != "simulated_scoring_unavailable":
                    raise
                assessment = {
                    "kind": "assessment.unavailable.v1",
                    "case_id": str(snapshot.case_id),
                    "inputs": snapshot.inputs.model_dump(),
                    "reason": "dependency_unavailable",
                }
        else:
            reference = stable_id(snapshot.command_id, "verification")
            assessment = simulated_verification(snapshot).model_dump(mode="json")
        runtime.store.put("assessment", reference, assessment)
        return str(reference)
    if operation == "policy":
        snapshot = load_snapshot(runtime, data)
        risk = runtime.store.get("assessment", UUID(data["risk_id"]))
        verification = VerificationAssessment.model_validate(
            runtime.store.get("assessment", UUID(data["verification_id"]))
        )
        human_id = UUID(data["human_decision_id"]) if data.get("human_decision_id") else None
        if risk.get("kind") == "assessment.unavailable.v1":
            disabled = (
                not runtime.settings.simulation_enabled
                or not snapshot.simulation_enabled
                or snapshot.inputs.policy != "synthetic-v1"
            )
            decision = PolicyDecision(
                decision_id=stable_id(snapshot.snapshot_id, f"policy:{human_id}"),
                case_id=snapshot.case_id,
                snapshot_id=snapshot.snapshot_id,
                record_version=snapshot.record_version,
                inputs=snapshot.inputs,
                risk_id=UUID(data["risk_id"]),
                verification_id=verification.assessment_id,
                action="pending" if disabled else "review",
                reason="policy_disabled" if disabled else "dependency_unavailable",
                human_decision_id=human_id,
            )
        else:
            decision = evaluate(
                snapshot,
                RiskAssessment.model_validate(risk),
                verification,
                enabled=runtime.settings.simulation_enabled,
                human_decision_id=human_id,
                auto_release_enabled=runtime.settings.auto_release_low_risk_enabled,
                auto_release_max_score=runtime.settings.auto_release_max_score,
                waive_unavailable_duplicate=runtime.settings.demo_duplicate_waiver_enabled,
            )
        runtime.store.put("policy", decision.decision_id, decision.model_dump(mode="json"))
        return {
            "policy_id": str(decision.decision_id),
            "action": decision.action,
            "reason": decision.reason,
        }
    if operation == "execute":
        command = CaseCommand.model_validate(data["command"])
        receipt = execute_simulated_hold(
            runtime.store,
            UUID(data["authorization_id"]),
            enabled=runtime.settings.simulation_enabled,
        )
        message = ExecutionReceipt(
            message_id=stable_id(receipt.authorization_id, "receipt"),
            case_id=receipt.case_id,
            correlation_id=command.correlation_id,
            created_at=receipt.executed_at,
            expires_at=receipt.executed_at + timedelta(days=7),
            command_id=command.message_id,
            operation_id=receipt.operation_id,
            receipt_id=receipt.operation_id,
        )
        runtime.publish(command, message, "HoldReleased")
        return str(message.message_id)
    if operation == "project":
        command = CaseCommand.model_validate(data["command"])
        summary = {}
        if data.get("risk_id") and data.get("verification_id"):
            risk = runtime.store.get("assessment", UUID(data["risk_id"]))
            verification = VerificationAssessment.model_validate(
                runtime.store.get("assessment", UUID(data["verification_id"]))
            )
            summary = {
                "risk_status": "unavailable" if "kind" in risk else "simulated",
                "document_status": verification.document_completeness,
                "proofing_status": verification.proofing_outcome,
                "proofing_source": verification.proofing_source,
                "return_challenge_status": verification.return_challenge_outcome,
            }
            if "score" in risk:
                summary["risk_score"] = RiskAssessment.model_validate(risk).score
        runtime.projection.update(
            command,
            data["state"],
            data["record_version"],
            data["reason"],
            **summary,
        )
        return "recorded"
    raise CaseError("unknown_cloud_activity")


def reconcile(runtime, request: ReconcileRequest, command: CaseCommand):
    try:
        runtime.store.get("receipt", request.operation_id)
    except ResourceNotFoundError:
        # An absent receipt is not permission to execute an uncertain operation.
        runtime.projection.update(
            command,
            "recovery_required",
            command.record_version,
            "execution_unconfirmed",
        )
        return "unconfirmed"
    now = datetime.now(UTC)
    message = ExecutionReceipt(
        message_id=stable_id(request.message_id, "receipt"),
        case_id=request.case_id,
        correlation_id=command.correlation_id,
        created_at=now,
        expires_at=now + timedelta(days=7),
        command_id=command.message_id,
        operation_id=request.operation_id,
        receipt_id=request.operation_id,
    )
    runtime.publish(command, message, "HoldReleased")
    return "receipt_republished"
