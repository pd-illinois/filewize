from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from filewize.agent_authority import DEMO_RELEASE_METHOD, AgentAuthority, reference
from filewize.errors import CaseError
from filewize.hold_release_tool import (
    HoldReleaseReceipt,
    ReleaseResultStatus,
    evaluation_evidence_text,
    parse_evaluation,
    release_evidence_text,
    release_hold,
)
from filewize.identity_proofing import AssuranceLevel
from filewize.release_eligibility import (
    DEMO_CHALLENGE_CODE,
    DEMO_UNCOMPARED_CODE,
    DUPLICATE_WAIVED_CODE,
    HoldStatus,
    ReleaseOutcome,
    ReleasePolicy,
)
from filewize.return_challenge import ChallengeStatus
from filewize_agents.contracts import Risk as AgentRisk
from filewize_agents.contracts import Role, Task, Tool, Usage, Versions
from test_release_eligibility import (
    ACTOR,
    CASE,
    INPUTS,
    T0,
    Clock,
    Source,
    challenge,
    extraction,
    facts,
    identity,
    make,
    tampering,
)

APPROVAL = uuid4()
KEY = uuid4()
DEMO_POLICY = ReleasePolicy(allow_demo_assurance=True, waive_unavailable_duplicate_check=True)


class Executor:
    def __init__(self, **overrides):
        self.calls = []
        self.overrides = overrides
        self.error = None

    def release(self, *, case_id, decision_id, approval_id, idempotency_key):
        self.calls.append((case_id, decision_id, approval_id, idempotency_key))
        if self.error:
            raise self.error
        values = {
            "receipt_id": uuid4(),
            "case_id": case_id,
            "decision_id": decision_id,
            "approval_id": approval_id,
            "released_at": T0,
        }
        return HoldReleaseReceipt(**(values | self.overrides))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def source():
    return Source(facts())


@pytest.fixture
def service(source, clock):
    return make(source, clock, [])


@pytest.fixture
def decision(service):
    return service.evaluate_hold_release(CASE, actor=ACTOR)


def run(service, decision, executor, approval=APPROVAL):
    return release_hold(
        service=service,
        executor=executor,
        presented=decision,
        approval_id=approval,
        idempotency_key=KEY,
        actor=ACTOR,
    )


def test_eligible_decision_with_approval_releases_in_simulation_only(service, decision):
    executor = Executor()
    result = run(service, decision, executor)
    assert result.status is ReleaseResultStatus.RELEASED_SIMULATED
    assert result.receipt.simulated is True and result.receipt.refund_paid is False
    assert executor.calls == [(CASE, decision.decision_id, APPROVAL, KEY)]
    text = release_evidence_text(result)
    assert "simulated=true" in text and "refund_paid=false" in text


def test_missing_examiner_approval_never_reaches_executor(service, decision):
    executor = Executor()
    result = run(service, decision, executor, approval=None)
    assert result.status is ReleaseResultStatus.APPROVAL_REQUIRED
    assert executor.calls == []


@pytest.mark.parametrize("bound", ["service", "executor"])
def test_unbound_seam_fails_closed(service, decision, bound):
    result = release_hold(
        service=None if bound == "service" else service,
        executor=None,
        presented=decision,
        approval_id=APPROVAL,
        idempotency_key=KEY,
        actor=ACTOR,
    )
    assert result.status is ReleaseResultStatus.UNAVAILABLE and result.receipt is None


def test_executor_failure_is_unavailable_not_success(service, decision):
    executor = Executor()
    executor.error = RuntimeError("downstream down")
    result = run(service, decision, executor)
    assert result.status is ReleaseResultStatus.UNAVAILABLE and result.receipt is None
    assert "downstream" not in result.model_dump_json()


@pytest.mark.parametrize("field", ["case_id", "decision_id", "approval_id"])
def test_receipt_for_another_subject_is_rejected(service, decision, field):
    result = run(service, decision, Executor(**{field: uuid4()}))
    assert result.status is ReleaseResultStatus.UNAVAILABLE
    assert result.code == "receipt_binding_invalid"


def test_expired_decision_is_refused(service, decision, clock):
    clock.advance(hours=1)
    executor = Executor()
    result = run(service, decision, executor)
    assert result.status is ReleaseResultStatus.NOT_ELIGIBLE
    assert result.code == "release_evaluation_expired" and executor.calls == []


def test_stale_decision_after_new_fraud_indicator_is_refused(service, decision, source):
    source.facts = facts(unresolved_fraud_indicators=["new_signal"])
    executor = Executor()
    result = run(service, decision, executor)
    assert result.status is ReleaseResultStatus.NOT_ELIGIBLE and executor.calls == []


def test_forged_eligible_decision_is_refused(service, source):
    source.facts = facts(hold_status=HoldStatus.OTHER_HOLD)
    real = service.evaluate_hold_release(CASE, actor=ACTOR)
    assert real.outcome is ReleaseOutcome.KEEP_ON_HOLD
    forged = real.model_copy(update={"outcome": ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW})
    executor = Executor()
    assert run(service, forged, executor).status is ReleaseResultStatus.NOT_ELIGIBLE
    assert executor.calls == []


def test_non_eligible_evaluation_cannot_be_released(service, source):
    source.facts = facts(identity=None)
    incomplete = service.evaluate_hold_release(CASE, actor=ACTOR)
    executor = Executor()
    result = run(service, incomplete, executor)
    assert result.status is ReleaseResultStatus.NOT_ELIGIBLE and executor.calls == []


def test_evaluation_text_round_trips_and_malformed_text_is_rejected(decision):
    text = evaluation_evidence_text(decision)
    assert parse_evaluation(text) == decision
    assert (
        parse_evaluation(text.replace('"release_authorized":false', '"release_authorized":true'))
        is None
    )
    assert parse_evaluation("not json") is None
    assert "txn-synthetic" not in text


def make_task(now):
    examiner = uuid4()
    return Task(
        task_id=uuid4(),
        chain_id=uuid4(),
        command_id=uuid4(),
        case_id=CASE,
        correlation_id=uuid4(),
        examiner_id=examiner,
        tenant_id=uuid4(),
        actor_id=examiner,
        role=Role.VERIFICATION,
        record_version=2,
        inputs=Versions(**INPUTS.model_dump()),
        audience="assigned-examiner",
        taxpayer_id=None,
        issued_at=now,
        snapshot_at=now,
        expires_at=now + timedelta(hours=1),
        used=Usage(
            tool_calls=0, model_calls=0, total_tokens=0, active_seconds=0, revisions=0, rechecks=0
        ),
        allowed_proofing_paths=("assisted_simulation",),
        synthetic=True,
    )


class Row(dict):
    pass


class Connection:
    def __init__(self, approval=None):
        self.approval = approval
        self.queries = []

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        return self

    def fetchone(self):
        return {"decision_id": self.approval} if self.approval else None


def authority(service, executor=None):
    instance = object.__new__(AgentAuthority)
    instance.release_service = service
    instance.hold_release_executor = executor
    instance.recoveries = []
    instance._recovery = lambda connection, task, code, now, source: instance.recoveries.append(
        code
    )
    return instance


def case_row(task, state="DecisionRecorded"):
    return Row(state=state, examiner_id=task.examiner_id, record_version=task.record_version)


def evaluated(instance, current):
    now = T0 + timedelta(minutes=30)
    operation = reference(current.task_id, f"tool:{Tool.EVALUATE_HOLD_RELEASE}:None")
    observation = instance._evaluate_hold_release(Connection(), current, operation, now)
    return observation, now


@pytest.fixture
def current():
    return make_task(T0 + timedelta(minutes=30))


def test_evaluate_tool_returns_internal_codes_only(service, current):
    instance = authority(service)
    observation, _ = evaluated(instance, current)
    assert observation.state == "completed"
    item = observation.evidence[0]
    assert item.kind == "release_evaluation" and not item.quotable and item.audience == "internal"
    assert parse_evaluation(item.text).outcome is ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert instance.recoveries == []


@pytest.mark.parametrize("failure", ["unbound", "no_facts", "load_error", "version_drift"])
def test_evaluate_tool_fails_closed_and_routes_to_examiner(source, clock, current, failure):
    if failure == "no_facts":
        source.facts = None
    if failure == "load_error":
        source.error = RuntimeError("down")
    if failure == "version_drift":
        source.facts = facts(inputs=INPUTS.model_copy(update={"evidence": 9}))
    instance = authority(None if failure == "unbound" else make(source, clock, []))
    observation, _ = evaluated(instance, current)
    assert observation.state == "unavailable" and not observation.evidence
    assert instance.recoveries == ["hold_release_evaluation_unavailable"]


DOC_REF = uuid4()


def flags(**overrides):
    values = {
        "simulation_enabled": True,
        "demo_assurance_enabled": True,
        "auto_release_low_risk_enabled": True,
        "auto_release_max_score": 0.2,
    }
    return SimpleNamespace(**(values | overrides))


def agent_risk(task, **overrides):
    values = {
        "assessment_id": uuid4(),
        "case_id": task.case_id,
        "inputs": task.inputs,
        "source": "ml_model",
        "model_version": "fraud-v1",
        "feature_schema_version": "features-v1",
        "score": 0.026,
        "reason_codes": ("synthetic",),
        "source_references": (uuid4(),),
        "synthetic": True,
    }
    return AgentRisk(**(values | overrides))


def route_authority(service, current, settings=None, *, risk=None, missing=None, executor=None):
    instance = authority(service, executor)
    instance.database = SimpleNamespace(settings=settings or flags())
    selected = risk or agent_risk(current)
    document = SimpleNamespace(evidence=[SimpleNamespace(reference=DOC_REF)])

    def inputs(connection, row, task, observations, now):
        if missing:
            raise CaseError(missing, 424)
        return document, selected

    instance._document_and_risk_inputs = inputs
    return instance, selected


def route(instance, current):
    operation = reference(current.task_id, f"tool:{Tool.RELEASE_HOLD}:None")
    return instance._release_hold(
        Connection(), case_row(current), current, [], operation, T0 + timedelta(minutes=30)
    )


def pending_risk_facts(**overrides):
    return facts(risk=None, **overrides)


def test_release_hold_auto_route_builds_a_demo_verification_and_requests_no_release(
    source, clock, current
):
    source.facts = pending_risk_facts()
    executor = Executor()
    instance, selected = route_authority(make(source, clock, []), current, executor=executor)
    observation = route(instance, current)
    assert observation.state == "completed"
    assert "route=auto_release_requested;" in observation.evidence[0].text
    assert "simulated=true" in observation.evidence[0].text
    verification = observation.verification
    assert verification.method_version == DEMO_RELEASE_METHOD
    assert verification.risk_assessment_id == selected.assessment_id
    assert verification.proofing_source == "provider_simulation"
    assert verification.evidence_references == (DOC_REF, observation.evidence[0].reference)
    assert instance.recoveries == [] and executor.calls == []


@pytest.mark.parametrize(
    ("settings", "code"),
    [
        (flags(simulation_enabled=False), "simulation_not_enabled"),
        (flags(demo_assurance_enabled=False), "demo_assurance_not_enabled"),
        (flags(auto_release_low_risk_enabled=False), "auto_release_not_enabled"),
    ],
)
def test_release_hold_defaults_to_the_examiner_when_a_switch_is_off(
    source, clock, current, settings, code
):
    source.facts = pending_risk_facts()
    instance, _ = route_authority(make(source, clock, []), current, settings)
    observation = route(instance, current)
    assert observation.verification is None and observation.state == "completed"
    assert "route=examiner_review;" in observation.evidence[0].text
    assert code in observation.evidence[0].text
    assert instance.recoveries == ["examiner_review_requested"]


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"score": 0.21}, "risk_above_auto_release_cap"),
        ({"source": "simulation", "feature_schema_version": None}, "risk_source_not_ml_model"),
    ],
)
def test_release_hold_never_auto_releases_above_the_cap_or_without_the_model(
    source, clock, current, override, code
):
    source.facts = pending_risk_facts()
    instance, _ = route_authority(
        make(source, clock, []), current, risk=agent_risk(current, **override)
    )
    observation = route(instance, current)
    assert observation.verification is None
    assert code in observation.evidence[0].text
    assert instance.recoveries == ["examiner_review_requested"]


@pytest.mark.parametrize(
    "stored",
    [
        {"challenge": None},
        {"challenge": challenge(status=ChallengeStatus.FAILED)},
        {"tampering": tampering(classification="MANIPULATED")},
        {"tampering": None},
        {"extraction": None},
        {"extraction": extraction(status="unavailable")},
        {"extraction": extraction(mismatch_codes=["name_mismatch"])},
        {"identity": None},
        {"duplicate_check": "duplicate"},
        {"unresolved_fraud_indicators": ["new_signal"]},
    ],
)
def test_release_hold_routes_every_missing_or_failed_input_to_the_examiner(
    source, clock, current, stored
):
    source.facts = pending_risk_facts(**stored)
    instance, _ = route_authority(make(source, clock, [], DEMO_POLICY), current)
    observation = route(instance, current)
    assert observation.verification is None and observation.state == "completed"
    assert "route=examiner_review;" in observation.evidence[0].text
    assert instance.recoveries == ["examiner_review_requested"]


def test_release_hold_demo_policy_accepts_the_labeled_demo_inputs(source, clock, current):
    source.facts = pending_risk_facts(
        identity=identity(achieved_assurance=AssuranceLevel.LIVENESS_MATCH_DEMO),
        challenge=challenge(reason_codes=[DEMO_CHALLENGE_CODE]),
        extraction=extraction(
            reason_codes=["document_number_not_compared"], review_recommendation="examiner_review"
        ),
        duplicate_check="unavailable",
    )
    instance, _ = route_authority(make(source, clock, [], DEMO_POLICY), current)
    observation = route(instance, current)
    assert observation.verification is not None
    text = observation.evidence[0].text
    for code in (DEMO_CHALLENGE_CODE, DEMO_UNCOMPARED_CODE, DUPLICATE_WAIVED_CODE):
        assert code in text


def test_release_hold_examiner_route_when_prerequisites_are_missing(source, clock, current):
    instance, _ = route_authority(
        make(source, clock, []), current, missing="proofing_prerequisites_missing"
    )
    observation = route(instance, current)
    assert observation.verification is None
    assert "proofing_prerequisites_missing" in observation.evidence[0].text
    assert instance.recoveries == ["examiner_review_requested"]


def test_release_hold_without_a_bound_evaluator_hands_off(current):
    instance, _ = route_authority(None, current)
    observation = route(instance, current)
    assert observation.verification is None
    assert "release_evaluator_not_bound" in observation.evidence[0].text


def test_release_hold_evaluator_failure_is_not_a_release(source, clock, current):
    source.error = RuntimeError("down")
    instance, _ = route_authority(make(source, clock, []), current)
    observation = route(instance, current)
    assert observation.verification is None
    assert instance.recoveries == ["examiner_review_requested"]


def test_release_hold_replay_does_not_depend_on_agent_input(source, clock, current):
    source.facts = pending_risk_facts()
    instance, _ = route_authority(make(source, clock, []), current)
    assert route(instance, current).evidence[0].reference == reference(
        current.task_id, f"tool:{Tool.RELEASE_HOLD}:None"
    )


def test_agent_actor_is_an_opaque_task_reference(current):
    assert AgentAuthority._agent_actor(current) == f"agent:Verification:{current.task_id}"
