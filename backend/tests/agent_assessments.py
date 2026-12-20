"""Synthetic helper: commit a completed Verification-agent assessment for a started case."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from conftest import EXAMINER
from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation, reference
from filewize.auth import Principal as UserPrincipal
from filewize.contracts import RiskAssessment, VerificationAssessment
from filewize_agents.contracts import (
    Evidence,
    Observation,
    Principal,
    Risk,
    Role,
    Tool,
    Verification,
)
from psycopg.types.json import Jsonb
from test_agent_binding import incomplete
from test_vertical_slice import start


def commit_verification_assessment(database, principal, *, score=0.1, scenario="clean_eligible"):
    database.settings.tenant_id = uuid4()
    case, command, store, ledger = start(database, principal, scenario)
    service = AgentAuthority(
        database, workloads={role: uuid4() for role in Role}, operations_owner=EXAMINER
    )
    conversation = str(uuid4())
    service.grant(
        UserPrincipal(EXAMINER, frozenset({"Examiner"})),
        case.case_id,
        Role.VERIFICATION,
        conversation,
    )
    identity = AuthenticatedInvocation(
        tenant_id=database.settings.tenant_id,
        actor_id=EXAMINER,
        workload_id=service.workloads[Role.VERIFICATION],
        role=Role.VERIFICATION,
        conversation_id=conversation,
        activity_id=str(uuid4()),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    caller = Principal(
        tenant_id=identity.tenant_id,
        actor_id=EXAMINER,
        conversation_id=conversation,
        activity_id=identity.activity_id,
    )
    task = service.resolve(identity, caller, Role.VERIFICATION)
    lease = service.begin(identity, task, caller.activity_id)
    evidence_id = uuid4()
    evidence = Evidence(
        reference=evidence_id,
        case_id=task.case_id,
        inputs=task.inputs,
        record_version=task.record_version,
        audience="internal",
        kind="documents",
        text="Synthetic test evidence",
        quotable=False,
        expires_at=task.expires_at,
    )
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        source="ml_model",
        model_version="synthetic-test",
        feature_schema_version="tax-fraud-features-v1",
        score=score,
        reason_codes=("synthetic_test",),
        source_references=(evidence_id,),
        synthetic=True,
    )
    verification = Verification(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        risk_assessment_id=risk.assessment_id,
        evidence_references=(evidence_id,),
        document_completeness="complete",
        proofing_outcome="passed",
        proofing_source="provider_simulation",
        return_challenge_outcome="passed",
        method_version="synthetic-test",
        synthetic=True,
    )
    observations = (
        Observation(tool=Tool.DOCUMENTS, state="completed", evidence=(evidence,)),
        Observation(tool=Tool.RISK, state="completed", evidence=(), risk=risk),
        Observation(
            tool=Tool.PROOFING_RESULT, state="completed", evidence=(), verification=verification
        ),
    )
    with database.transaction() as connection:
        for observation in observations:
            connection.execute(
                "INSERT INTO agent_operations VALUES (%s,%s,%s,%s)",
                (
                    uuid4(),
                    task.task_id,
                    "synthetic-test",
                    Jsonb(observation.model_dump(mode="json")),
                ),
            )
    draft = incomplete(task)
    handoff = draft.handoffs[0].model_copy(
        update={
            "handoff_id": reference(task.task_id, "handoff:case-workflow:assessment_ready"),
            "target": "case-workflow",
            "action": "assessment_ready",
        }
    )
    completion = draft.model_copy(
        update={
            "report": draft.report.model_copy(
                update={"status": "completed", "reason": "assessment_recorded"}
            ),
            "gaps": (),
            "risk": risk,
            "verification": verification,
            "handoffs": (handoff,),
        }
    )
    service.commit(identity, task, lease, completion)
    return (
        case,
        command,
        store,
        ledger,
        task,
        RiskAssessment.model_validate(risk.model_dump(mode="json")),
        VerificationAssessment.model_validate(verification.model_dump(mode="json")),
    )
