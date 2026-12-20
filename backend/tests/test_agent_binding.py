import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation, reference, zero
from filewize.auth import Principal as UserPrincipal
from filewize.cloud.agent_binding import ProtectedAgentBinding, create_binding
from filewize.errors import CaseError
from filewize_agents.bindings import AgentFailure, CommitUnconfirmed, WorkflowBinding
from filewize_agents.contracts import (
    Action,
    Completion,
    Evidence,
    Finding,
    Handoff,
    Observation,
    Principal,
    Report,
    Risk,
    Role,
    Tool,
    Verification,
)
from psycopg.types.json import Jsonb
from test_vertical_slice import start


@pytest.fixture
def setup(database, principal):
    database.settings.tenant_id = uuid4()
    case, _, _, _ = start(database, principal)
    owner = UserPrincipal(EXAMINER, frozenset({"Examiner"}))
    workloads = {role: uuid4() for role in Role}
    service = AgentAuthority(database, workloads=workloads, operations_owner=EXAMINER)
    return service, database, principal, owner, case


def admitted(setup, role=Role.FRAUD, *, conversation=None):
    service, database, taxpayer, owner, case = setup
    conversation = conversation or str(uuid4())
    service.grant(owner, case.case_id, role, conversation)
    actor = taxpayer.subject if role == Role.HELP else EXAMINER
    identity = AuthenticatedInvocation(
        tenant_id=database.settings.tenant_id,
        actor_id=actor,
        workload_id=service.workloads[role],
        role=role,
        conversation_id=conversation,
        activity_id=str(uuid4()),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    principal = Principal(
        tenant_id=identity.tenant_id,
        actor_id=actor,
        conversation_id=conversation,
        activity_id=identity.activity_id,
    )
    task = service.resolve(identity, principal, role)
    lease = service.begin(identity, task, principal.activity_id)
    return identity, principal, task, lease


def charge(**values):
    return zero().model_copy(update=values)


def action(tool):
    return Action(
        kind="tool", tool=tool, proofing_path=None, findings=(), gaps=(), recheck_role=None
    )


def incomplete(task, *, findings=()):
    result_id = reference(task.task_id, "result")
    report = Report(
        message_id=reference(task.task_id, "report"),
        case_id=task.case_id,
        correlation_id=task.correlation_id,
        created_at=datetime.now(UTC),
        expires_at=task.expires_at,
        command_id=task.command_id,
        inputs=task.inputs,
        agent_role=task.role,
        examiner_id=task.examiner_id,
        status="incomplete",
        reason="provider_unavailable",
        result_reference=result_id,
        evidence_references=tuple(item.reference for item in findings),
    )
    handoff = Handoff(
        handoff_id=reference(task.task_id, "handoff:assigned-examiner:human_review"),
        case_id=task.case_id,
        task_id=task.task_id,
        chain_id=task.chain_id,
        source_role=task.role,
        target="assigned-examiner",
        action="human_review",
        inputs=task.inputs,
        examiner_id=task.examiner_id,
        result_reference=result_id,
        deadline=task.expires_at,
    )
    return Completion(
        result_id=result_id,
        task_id=task.task_id,
        chain_id=task.chain_id,
        case_id=task.case_id,
        record_version=task.record_version,
        inputs=task.inputs,
        report=report,
        findings=findings,
        gaps=("dependency_unavailable",),
        risk=None,
        verification=None,
        handoffs=(handoff,),
        package_ready=False,
        event_kind=None,
    )


def test_mock_proofing_does_not_admit_examiner_tasks(setup):
    service, database, *_ = setup
    database.settings.simulation_enabled = True
    database.settings.verification_mock_proofing_enabled = True
    identity, _, task, lease = admitted(setup, Role.VERIFICATION)
    assert task.trigger == "examiner"
    assert not task.allowed_proofing_paths
    proofing = action(Tool.PROOFING).model_copy(update={"proofing_path": "assisted_simulation"})
    with pytest.raises(CaseError, match="agent_provider_not_admitted"):
        service.invoke(
            identity,
            task,
            lease,
            proofing,
            reference(task.task_id, f"tool:{Tool.PROOFING}:assisted_simulation"),
        )


def counts(database):
    names = ("agent_completions", "agent_reports", "agent_handoffs", "agent_binding_outbox")
    with database.transaction() as connection:
        return tuple(
            connection.execute(f"SELECT count(*) AS n FROM {name}").fetchone()["n"]
            for name in names
        )


def test_resolution_uses_registered_actor_workload_context_not_message_choices(setup):
    service, database, _, owner, case = setup
    identity, principal, task, _ = admitted(setup)
    for changed in (
        replace(identity, actor_id=OTHER_EXAMINER),
        replace(identity, workload_id=uuid4()),
        replace(identity, tenant_id=uuid4()),
        replace(identity, conversation_id="another-conversation"),
    ):
        with pytest.raises(CaseError, match="agent_identity_mismatch"):
            service.resolve(changed, principal, Role.FRAUD)
    with pytest.raises(CaseError, match="agent_context_not_bound"):
        service.resolve(
            replace(identity, conversation_id="unknown"),
            principal.model_copy(update={"conversation_id": "unknown"}),
            Role.FRAUD,
        )
    with pytest.raises(CaseError, match="case_not_found"):
        service.grant(
            UserPrincipal(OTHER_EXAMINER, frozenset({"Examiner"})),
            case.case_id,
            Role.FRAUD,
            "arbitrary",
        )
    with database.transaction() as connection:
        assert (
            connection.execute("SELECT count(*) AS n FROM agent_admission_failures").fetchone()["n"]
            == 3
        )
    assert task.examiner_id == owner.subject


def test_usage_accumulates_across_roles_and_new_grants_never_reset_it(setup):
    service, _, _, _, _ = setup
    identity, _, task, lease = admitted(setup)
    used = service.reserve(identity, task, lease, uuid4(), charge(total_tokens=400))
    assert used.total_tokens == 400
    _, _, second, _ = admitted(setup, Role.VERIFICATION)
    assert second.chain_id == task.chain_id and second.used.total_tokens == 400
    _, _, third, _ = admitted(setup, Role.HELP, conversation="new")
    assert third.used.total_tokens == 400


def test_shared_workload_identity_cannot_erase_role_boundary(setup):
    _, database, *_ = setup
    workload = uuid4()
    with pytest.raises(ValueError, match="distinct workload identities"):
        AgentAuthority(
            database,
            workloads={Role.FRAUD: workload, Role.EXAMINER: workload},
            operations_owner=EXAMINER,
        )


def test_conversation_cannot_be_rebound_to_another_case(setup):
    service, database, taxpayer, owner, _ = setup
    identity, principal, task, _ = admitted(setup)
    other, *_ = start(database, taxpayer)
    with pytest.raises(CaseError, match="conversation_already_bound"):
        service.grant(owner, other.case_id, Role.FRAUD, identity.conversation_id)
    assert service.resolve(identity, principal, Role.FRAUD).case_id == task.case_id
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM agent_chains").fetchone()["n"] == 1


def test_negative_budget_charge_cannot_refund_reserved_usage(setup):
    service, _, *_ = setup
    identity, _, task, lease = admitted(setup)
    service.reserve(identity, task, lease, uuid4(), charge(total_tokens=400))
    with pytest.raises(CaseError, match="invalid_budget_charge"):
        service.reserve(identity, task, lease, uuid4(), charge(total_tokens=-400))
    assert service.reserve(identity, task, lease, uuid4(), zero()).total_tokens == 400


def test_aggregate_reservation_deduplicates_retries_without_capping_usage(setup):
    service, _, *_ = setup
    identity, _, task, lease = admitted(setup)
    other_identity, _, other, other_lease = admitted(setup, Role.VERIFICATION)

    def reserve(index):
        chosen = (identity, task, lease) if index % 2 else (other_identity, other, other_lease)
        return service.reserve(*chosen, uuid4(), charge(tool_calls=1)).tool_calls

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(reserve, range(16)))
    assert all(isinstance(value, int) for value in outcomes)
    assert service.reserve(identity, task, lease, uuid4(), zero()).tool_calls == 16
    reservation = uuid4()
    first = service.reserve(identity, task, lease, reservation, charge(active_seconds=0.1))
    again = service.reserve(identity, task, lease, reservation, charge(active_seconds=0.1))
    assert first == again and again.active_seconds == 0.1
    with pytest.raises(CaseError, match="budget_reservation_reused"):
        service.reserve(identity, task, lease, reservation, charge(active_seconds=0.2))


def test_stale_lease_activity_replay_and_task_tampering_are_rejected(setup):
    service, database, *_ = setup
    identity, principal, task, lease = admitted(setup)
    now = datetime.now(UTC) + timedelta(seconds=2)
    # Elapsed time alone never invalidates the current lease.
    service.assert_current(identity, task, lease, now)
    busy = replace(identity, activity_id=str(uuid4()))
    with pytest.raises(CaseError, match="agent_task_busy"):
        service.begin(busy, task, busy.activity_id, now)
    with database.transaction() as connection:
        connection.execute("UPDATE agent_tasks SET status='ready'")
    with pytest.raises(CaseError, match="agent_invocation_replayed"):
        service.begin(identity, task, principal.activity_id, now)
    fresh = replace(identity, activity_id=str(uuid4()))
    new_lease = service.begin(fresh, task, fresh.activity_id, now)
    assert new_lease != lease
    with pytest.raises(CaseError, match="agent_lease_stale"):
        service.reserve(identity, task, lease, uuid4(), zero(), now)
    with pytest.raises(CaseError, match="agent_task_payload_changed"):
        service.reserve(
            fresh,
            task.model_copy(update={"examiner_id": OTHER_EXAMINER}),
            new_lease,
            uuid4(),
            zero(),
            now,
        )
    with pytest.raises(CaseError, match="agent_lease_stale"):
        service.reserve(fresh, task, None, uuid4(), zero(), now)


@pytest.mark.parametrize("change", ["inputs", "record_version", "examiner_id", "revoked"])
def test_current_authority_rechecks_versions_assignment_and_revocation(setup, change):
    service, database, _, owner, case = setup
    identity, _, task, lease = admitted(setup)
    if change == "revoked":
        service.revoke(owner, case.case_id)
    else:
        with database.transaction() as connection:
            if change == "inputs":
                connection.execute("UPDATE cases SET inputs=jsonb_set(inputs,'{evidence}','2')")
            elif change == "record_version":
                connection.execute("UPDATE cases SET record_version=record_version+1")
            else:
                connection.execute("UPDATE cases SET examiner_id=%s", (OTHER_EXAMINER,))
    with pytest.raises(CaseError, match="agent_task_stale_or_revoked"):
        service.assert_current(identity, task, lease)
    assert counts(database) == (0, 0, 0, 0)


def test_help_reads_only_server_safe_projection_and_cannot_fetch_risk(setup):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.HELP)
    tool = action(Tool.SAFE_STATUS)
    operation = reference(task.task_id, "tool:read_taxpayer_safe_status:None")
    with pytest.raises(CaseError, match="tool_budget_reservation_required"):
        service.invoke(identity, task, lease, tool, operation)
    service.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    result = service.invoke(identity, task, lease, tool, operation)
    assert result == service.invoke(identity, task, lease, tool, operation)
    assert result.risk is None and result.verification is None
    assert result.evidence[0].audience == "taxpayer-safe"
    assert result.evidence[0].kind == "safe_status"
    assert str(task.examiner_id) not in result.model_dump_json()
    assert "score" not in result.evidence[0].text
    with pytest.raises(CaseError, match="agent_tool_not_permitted"):
        service.invoke(identity, task, lease, action(Tool.RISK), uuid4())
    finding = Finding(
        reference=operation, quotation="An internal fraud score is low.", section="next_step"
    )
    with pytest.raises(CaseError, match="agent_citation_not_authorized"):
        service.commit(identity, task, lease, incomplete(task, findings=(finding,)))
    with database.transaction() as connection:
        connection.execute("UPDATE cases SET state='Held' WHERE case_id=%s", (task.case_id,))
    with pytest.raises(CaseError, match="agent_status_changed"):
        service.invoke(identity, task, lease, tool, operation)


def test_unbound_guidance_is_persisted_unavailable_with_owned_recovery(setup):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.HELP)
    service.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    observation = service.invoke(
        identity,
        task,
        lease,
        action(Tool.GUIDANCE),
        reference(task.task_id, "tool:read_approved_guidance:None"),
    )
    assert observation.state == "unavailable" and not observation.evidence
    with database.transaction() as connection:
        recovery = connection.execute("SELECT * FROM agent_recovery_tasks").fetchone()
        assert recovery["examiner_id"] == EXAMINER
    completion = incomplete(task)
    with pytest.raises(CaseError, match="agent_completion_prerequisites_missing"):
        service.commit(
            identity,
            task,
            lease,
            completion.model_copy(
                update={
                    "report": completion.report.model_copy(update={"status": "completed"}),
                    "gaps": (),
                    "handoffs": (),
                }
            ),
        )


@pytest.mark.parametrize(
    "outcome,change",
    [
        ("not_started", "none"),
        ("failed", "none"),
        ("expired", "none"),
        ("unavailable", "none"),
        ("passed", "none"),
        ("passed", "missing_risk"),
        ("passed", "risk_pending"),
        ("passed", "wrong_risk"),
        ("passed", "stale_risk"),
        ("passed", "cross_case_verification"),
        ("passed", "stale_verification"),
        ("passed", "verification_pending"),
    ],
)
def test_policy_evaluation_requires_passed_return_challenge(setup, outcome, change):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.VERIFICATION)
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=(
            task.inputs.model_copy(update={"evidence": task.inputs.evidence + 1})
            if change == "stale_risk"
            else task.inputs
        ),
        source="simulation",
        model_version="synthetic-test",
        score=0.1,
        reason_codes=("synthetic_test",),
        source_references=(uuid4(),),
        synthetic=True,
    )
    verification = Verification(
        assessment_id=uuid4(),
        case_id=uuid4() if change == "cross_case_verification" else task.case_id,
        inputs=(
            task.inputs.model_copy(update={"evidence": task.inputs.evidence + 1})
            if change == "stale_verification"
            else task.inputs
        ),
        risk_assessment_id=uuid4() if change == "wrong_risk" else risk.assessment_id,
        evidence_references=(uuid4(),),
        document_completeness="complete",
        proofing_outcome="passed",
        proofing_source="provider_simulation",
        return_challenge_outcome=outcome,
        method_version="synthetic-test",
        synthetic=True,
    )
    observation = Observation(
        tool=Tool.PROOFING_RESULT,
        state="pending" if change == "verification_pending" else "completed",
        evidence=(),
        verification=verification,
    )
    risk_observation = Observation(
        tool=Tool.RISK,
        state="pending" if change == "risk_pending" else "completed",
        evidence=(),
        risk=risk,
    )
    with database.transaction() as connection:
        observations = [observation] + ([] if change == "missing_risk" else [risk_observation])
        for item in observations:
            connection.execute(
                "INSERT INTO agent_operations VALUES (%s,%s,%s,%s)",
                (uuid4(), task.task_id, "synthetic-test", Jsonb(item.model_dump(mode="json"))),
            )
    service.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    operation = reference(task.task_id, f"tool:{Tool.RELEASE_EVALUATION}:None")
    if outcome == "passed" and change == "none":
        result = service.invoke(identity, task, lease, action(Tool.RELEASE_EVALUATION), operation)
        assert result.state == "unavailable"
    else:
        with pytest.raises(CaseError, match="policy_evaluation_prerequisites_missing"):
            service.invoke(identity, task, lease, action(Tool.RELEASE_EVALUATION), operation)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "proofing_failed",
        "missing_document",
        "challenge_failed",
        "challenge_expired",
        "challenge_missing",
        "wrong_risk",
        "wrong_risk_inputs",
        "missing_source",
        "empty_sources",
        "expired_source",
        "stale_source",
        "cross_case_source",
    ],
)
def test_verification_completion_requires_current_compatible_observations(setup, change):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.VERIFICATION)
    evidence_id = uuid4()
    evidence = Evidence(
        reference=evidence_id,
        case_id=uuid4() if change == "cross_case_source" else task.case_id,
        inputs=task.inputs,
        record_version=task.record_version + 1 if change == "stale_source" else task.record_version,
        audience="internal",
        kind="documents",
        text="Synthetic test evidence",
        quotable=False,
        expires_at=(
            datetime.now(UTC) - timedelta(seconds=1)
            if change == "expired_source"
            else task.expires_at
        ),
    )
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=(
            task.inputs.model_copy(update={"evidence": task.inputs.evidence + 1})
            if change == "wrong_risk_inputs"
            else task.inputs
        ),
        source="simulation",
        model_version="synthetic-test",
        score=0.1,
        reason_codes=("synthetic_test",),
        source_references=(evidence_id,),
        synthetic=True,
    )
    verification = Verification(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        risk_assessment_id=uuid4() if change == "wrong_risk" else risk.assessment_id,
        evidence_references=(
            ()
            if change == "empty_sources"
            else (uuid4() if change == "missing_source" else evidence_id,)
        ),
        document_completeness="missing" if change == "missing_document" else "complete",
        proofing_outcome="failed" if change == "proofing_failed" else "passed",
        proofing_source="provider_simulation",
        return_challenge_outcome=(
            "not_started"
            if change in {"proofing_failed", "missing_document", "challenge_missing"}
            else "failed"
            if change == "challenge_failed"
            else "expired"
            if change == "challenge_expired"
            else "passed"
        ),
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
    if change == "none":
        assert service.commit(identity, task, lease, completion) == completion.result_id
    else:
        with pytest.raises(CaseError, match="agent_completion_prerequisites_missing"):
            service.commit(identity, task, lease, completion)
        assert counts(database) == (0, 0, 0, 0)


def release_completion(setup, *, auto, source="ml_model", score=0.026, flags=True):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.VERIFICATION)
    settings = database.settings
    settings.simulation_enabled = flags
    settings.demo_assurance_enabled = flags
    settings.auto_release_low_risk_enabled = flags
    document = Evidence(
        reference=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        record_version=task.record_version,
        audience="internal",
        kind="documents",
        text="Synthetic test evidence",
        quotable=False,
        expires_at=task.expires_at,
    )
    outcome = document.model_copy(
        update={
            "reference": uuid4(),
            "kind": "release_outcome",
            "text": (
                f"route={'auto_release_requested' if auto else 'examiner_review'}; simulated=true"
            ),
        }
    )
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        source=source,
        model_version="synthetic-test",
        feature_schema_version="features-v1" if source == "ml_model" else None,
        score=score,
        reason_codes=("synthetic_test",),
        source_references=(document.reference,),
        synthetic=True,
    )
    verification = Verification(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        risk_assessment_id=risk.assessment_id,
        evidence_references=(document.reference, outcome.reference),
        document_completeness="complete",
        proofing_outcome="passed",
        proofing_source="provider_simulation",
        return_challenge_outcome="passed",
        method_version="demo-face-liveness-release-v1",
        synthetic=True,
    )
    observations = (
        Observation(tool=Tool.DOCUMENTS, state="completed", evidence=(document,)),
        Observation(tool=Tool.RISK, state="completed", evidence=(), risk=risk),
        Observation(
            tool=Tool.RELEASE_HOLD,
            state="completed",
            evidence=(outcome,),
            verification=verification,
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
    return service, identity, task, lease, completion, database


def test_release_hold_completion_is_accepted_only_for_a_backend_built_low_risk_demo_route(setup):
    service, identity, task, lease, completion, _ = release_completion(setup, auto=True)
    assert service.commit(identity, task, lease, completion) == completion.result_id


@pytest.mark.parametrize(
    "forged",
    [
        {"auto": False},
        {"auto": True, "flags": False},
        {"auto": True, "score": 0.21},
        {"auto": True, "source": "simulation"},
    ],
)
def test_release_hold_completion_cannot_be_forged_into_a_release(setup, forged):
    service, identity, task, lease, completion, database = release_completion(setup, **forged)
    with pytest.raises(CaseError, match="agent_completion_prerequisites_missing"):
        service.commit(identity, task, lease, completion)
    assert counts(database) == (0, 0, 0, 0)


def test_completion_report_handoffs_outbox_are_one_acknowledged_transaction(setup):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup)
    completion = incomplete(task)
    assert service.commit(identity, task, lease, completion) == completion.result_id
    assert service.commit(identity, task, lease, completion) == completion.result_id
    assert counts(database) == (1, 1, 1, 3)
    service.assert_current(identity, task, lease)  # Host's post-commit freshness check.
    with database.transaction() as connection:
        stored = connection.execute("SELECT payload FROM agent_handoffs").fetchone()["payload"]
        assert "remaining" not in stored
        assert (
            connection.execute("SELECT record_version FROM cases").fetchone()["record_version"]
            == task.record_version
        )
    with pytest.raises(CaseError, match="agent_completion_replay_changed"):
        service.commit(identity, task, lease, completion.model_copy(update={"gaps": ("changed",)}))
    with pytest.raises(CaseError, match="agent_task_completed"):
        service.begin(identity, task, identity.activity_id)


def test_completion_failure_rolls_back_every_business_record(setup, monkeypatch):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup)

    def fail(*_args):
        raise CaseError("test_outbox_failure")

    monkeypatch.setattr(service, "_outbox", fail)
    with pytest.raises(CaseError, match="test_outbox_failure"):
        service.commit(identity, task, lease, incomplete(task))
    assert counts(database) == (0, 0, 0, 0)
    with database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT count(*) n FROM case_events WHERE actor_kind='agent_workload'"
            ).fetchone()["n"]
            == 0
        )


def test_execution_audit_separates_workload_from_examiner_and_preserves_retries(setup):
    from filewize.agent_authority import hashed
    from filewize.cases import Cases

    service, database, taxpayer, owner, case = setup
    identity, _, task, lease = admitted(setup)
    operation = reference(task.task_id, f"tool:{Tool.FEATURES}:None")
    service.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    observation = service.invoke(identity, task, lease, action(Tool.FEATURES), operation)
    assert service.invoke(identity, task, lease, action(Tool.FEATURES), operation) == observation
    completion = incomplete(task)
    service.commit(identity, task, lease, completion)
    service.commit(identity, task, lease, completion)
    events = Cases(database).get(owner, case.case_id, examiner=True).execution_events
    assert len(events) == 2
    for event in events:
        assert event.actor_id == identity.workload_id != owner.subject
        assert event.execution.workload_id == identity.workload_id
        assert event.execution.tenant_id == identity.tenant_id
        assert event.execution.authorization_subject_id == owner.subject
        assert event.execution.examiner_id == owner.subject
        assert event.execution.task_id == task.task_id
        assert event.execution.lease_id == lease
        assert event.execution.invocation_hash == hashed(identity.activity_id)
        assert event.execution.inputs.model_dump() == task.inputs.model_dump()
        assert event.record_version == task.record_version
    assert events[0].source_message_id == operation
    assert events[0].execution.tool == Tool.FEATURES.value
    assert events[0].execution.outcome == "unavailable"
    assert events[1].source_message_id == completion.report.message_id
    assert events[1].execution.action == "report"
    assert events[1].execution.outcome == "incomplete"
    with pytest.raises(CaseError, match="agent_identity_mismatch"):
        service.commit(replace(identity, workload_id=owner.subject), task, lease, completion)
    assert len(Cases(database).get(owner, case.case_id, examiner=True).execution_events) == 2
    assert "execution_events" not in Cases(database).get(taxpayer, case.case_id).model_dump()
    with pytest.raises(CaseError, match="case_not_found"):
        Cases(database).get(
            UserPrincipal(OTHER_EXAMINER, frozenset({"Examiner"})), case.case_id, examiner=True
        )


def test_report_attribution_and_human_handoff_cannot_be_forged(setup):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup)
    completion = incomplete(task)
    for changed in (
        completion.model_copy(
            update={
                "report": completion.report.model_copy(
                    update={
                        "examiner_id": OTHER_EXAMINER,
                    }
                )
            }
        ),
        completion.model_copy(update={"handoffs": ()}),
        completion.model_copy(
            update={"package_ready": True, "event_kind": "review.package-ready.v1"}
        ),
        completion.model_copy(update={"non_authoritative": False}),
        completion.model_copy(update={"gaps": ("raw arbitrary conversation content",)}),
    ):
        with pytest.raises(CaseError):
            service.commit(identity, task, lease, changed)
    assert counts(database) == (0, 0, 0, 0)


def test_taxpayer_help_cannot_persist_unobserved_fraud_assessment(setup):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, Role.HELP)
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        source="simulation",
        model_version="synthetic-v1",
        score=0.1,
        reason_codes=("fabricated",),
        source_references=(uuid4(),),
        synthetic=True,
    )
    with pytest.raises(CaseError, match="agent_assessment_not_observed"):
        service.commit(identity, task, lease, incomplete(task).model_copy(update={"risk": risk}))
    assert counts(database) == (0, 0, 0, 0)


class TestPort:
    """Test-only protected round-trip fixture, never a deployable gateway/DB adapter."""

    __test__ = False

    def __init__(self, service, identity):
        self.service, self.identity, self.lose_ack = service, identity, False
        self.failure = TimeoutError

    async def resolve(self, principal, role):
        return self.service.resolve(self.identity, principal, role)

    async def begin(self, task, invocation):
        return self.service.begin(self.identity, task, invocation)

    async def assert_current(self, task, lease):
        self.service.assert_current(self.identity, task, lease)

    async def reserve(self, task, lease, reservation, charge):
        return self.service.reserve(self.identity, task, lease, reservation, charge)

    async def commit(self, task, lease, completion):
        result = self.service.commit(self.identity, task, lease, completion)
        if self.lose_ack:
            raise self.failure
        return result


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError])
def test_cloud_binding_matches_actual_protocol_and_does_not_invent_commit_success(setup, failure):
    service, database, *_ = setup
    identity, principal, _, _ = admitted(setup)
    # A new activity on a task whose earlier run is no longer active, rather than a replay.
    with database.transaction() as connection:
        connection.execute("UPDATE agent_tasks SET status='ready'")
    identity = replace(identity, activity_id=str(uuid4()))
    principal = principal.model_copy(update={"activity_id": identity.activity_id})
    port = TestPort(service, identity)
    port.failure = failure
    binding = ProtectedAgentBinding(role=Role.FRAUD, authority=port)
    assert isinstance(binding, WorkflowBinding)

    async def run():
        task = await binding.resolve(principal, Role.FRAUD)
        await binding.begin(task, principal.activity_id)
        assert (await binding.reserve(task, charge(total_tokens=100))).total_tokens == 100
        completion = incomplete(task)
        port.lose_ack = True
        with pytest.raises(CommitUnconfirmed):
            await binding.commit(task, completion)
        assert counts(database) == (1, 1, 1, 3)
        port.lose_ack = False
        assert await binding.commit(task, completion) == completion.result_id
        await binding.assert_current(task)
        with pytest.raises(AgentFailure, match="agent_identity_mismatch"):
            await binding.resolve(principal.model_copy(update={"actor_id": uuid4()}), Role.FRAUD)
        with pytest.raises(AgentFailure, match="agent_turn_not_bound"):
            await binding.assert_current(task)

    asyncio.run(run())


def test_shared_binding_keeps_turns_and_concurrent_reservations_isolated(setup):
    service, database, taxpayer, owner, _ = setup
    first, first_principal, *_ = admitted(setup)
    other, *_ = start(database, taxpayer)
    other_setup = (service, database, taxpayer, owner, other)
    second, second_principal, *_ = admitted(other_setup)
    with database.transaction() as connection:
        connection.execute("UPDATE agent_tasks SET status='ready'")
    identities, principals = {}, []
    for identity, principal in ((first, first_principal), (second, second_principal)):
        identity = replace(identity, activity_id=str(uuid4()))
        identities[identity.activity_id] = identity
        principals.append(principal.model_copy(update={"activity_id": identity.activity_id}))

    class ConcurrentPort(TestPort):
        def __init__(self):
            self.service, self.lose_ack = service, False
            self.context = ContextVar("test_attested_context")

        @property
        def identity(self):
            return self.context.get()

        async def resolve(self, principal, role):
            self.context.set(identities[principal.activity_id])
            await asyncio.sleep(0)
            return await super().resolve(principal, role)

        async def reserve(self, *args):
            await asyncio.sleep(0)
            return await super().reserve(*args)

    binding = ProtectedAgentBinding(role=Role.FRAUD, authority=ConcurrentPort())

    async def turn(principal):
        task = await binding.resolve(principal, Role.FRAUD)
        await asyncio.sleep(0)
        await binding.begin(task, principal.activity_id)
        reservations = await asyncio.gather(
            binding.reserve(task, charge(total_tokens=100)),
            binding.reserve(task, charge(total_tokens=100)),
        )
        assert [usage.total_tokens for usage in reservations] == [100, 200]
        await binding.assert_current(task)
        return task.task_id

    async def run():
        return await asyncio.gather(*(turn(principal) for principal in principals))

    assert len(set(asyncio.run(run()))) == 2
    with database.transaction() as connection:
        assert [
            row["used"]["total_tokens"]
            for row in connection.execute("SELECT used FROM agent_chains")
        ] == [200, 200]


def test_default_binding_factory_and_unbound_identity_transport_fail_closed():
    with pytest.raises(AgentFailure, match="identity_and_transport_not_bound"):
        create_binding(role=Role.HELP)
    principal = Principal(
        tenant_id=uuid4(),
        actor_id=uuid4(),
        conversation_id="unknown",
        activity_id="untrusted",
    )
    with pytest.raises(AgentFailure, match="identity_and_transport_not_bound"):
        asyncio.run(ProtectedAgentBinding(role=Role.HELP).resolve(principal, Role.HELP))
