"""Durable verification results and the DB-backed release facts source (fake database)."""

import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from azure.core.exceptions import ResourceNotFoundError, ServiceRequestError
from filewize.errors import CaseError
from filewize.release_eligibility import HoldStatus, ReleaseEligibilityService, ReleaseOutcome
from filewize.release_facts import DbReleaseFactsSource, build_release_service, hold_status
from filewize.release_store import CHALLENGE, IDENTITY, TAMPERING, ReleaseStore
from test_release_eligibility import (
    ACTOR,
    CASE,
    INPUTS,
    Clock,
    challenge,
    extraction,
    identity,
    risk,
    tampering,
)


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeDatabase:
    """Routes the handful of statements the store and facts source issue."""

    def __init__(self, controls=None):
        self.settings = SimpleNamespace(
            simulation_enabled=True,
            demo_assurance_enabled=False,
            demo_duplicate_waiver_enabled=False,
            specimen_waiver_digests=frozenset(),
        )
        self.results = []
        self.audit = []
        self.case = {
            "case_id": CASE,
            "examiner_id": uuid4(),
            "taxpayer_id": uuid4(),
            "inputs": INPUTS.model_dump(),
            "controls": controls
            if controls is not None
            else {"holds": ["identity"], "duplicate_check": "clear"},
            "record_version": 1,
        }
        self.inquiry_open = False
        self.escalation_open = False
        self.representative = None
        self.statements = []

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if sql.startswith("INSERT INTO verification_results"):
            record_id, case_id, kind, version, payload, sha, recorded_at = params
            if all(row["record_id"] != record_id for row in self.results):
                self.results.append(
                    {
                        "record_id": record_id,
                        "case_id": case_id,
                        "kind": kind,
                        "evidence_version": version,
                        "payload": json.loads(json.dumps(payload.obj)),
                        "recorded_at": recorded_at,
                    }
                )
            return Cursor([])
        if sql.startswith("INSERT INTO release_eligibility_audit"):
            self.audit.append(params)
            return Cursor([])
        if "FROM verification_results" in sql:
            case_id, kind = params
            rows = [r for r in self.results if r["case_id"] == case_id and r["kind"] == kind]
            rows.sort(key=lambda r: (r["recorded_at"], str(r["record_id"])), reverse=True)
            return Cursor(rows[:1])
        if "FROM cases" in sql:
            return Cursor([self.case] if params[0] == self.case["case_id"] else [])
        if "FROM taxpayer_inquiries" in sql:
            return Cursor([{"?column?": 1}] if self.inquiry_open else [])
        if "FROM supervisor_escalations" in sql:
            return Cursor([{"?column?": 1}] if self.escalation_open else [])
        if "FROM case_representatives" in sql:
            return Cursor([{"route": self.representative}] if self.representative else [])
        raise AssertionError(sql)


class Verification:
    document_completeness = "complete"


ASSESSED_RISK = risk()


def make_source(database, clock, *, extraction_result=None, assessed=True):
    assessments = (
        (lambda connection, case, now: (ASSESSED_RISK, Verification()))
        if assessed
        else (lambda *a: None)
    )
    return DbReleaseFactsSource(
        database,
        ReleaseStore(database, clock=clock),
        clock=clock,
        assessments=assessments,
        extraction_reader=lambda settings, connection, case, now: extraction_result,
    )


def seed_all(database, clock):
    store = ReleaseStore(database, clock=clock)
    store.record_identity(identity(), INPUTS.evidence)
    store.record_challenge(challenge())
    store.record_tampering(CASE, INPUTS.evidence, tampering())


def test_record_is_idempotent_and_changed_result_is_a_new_row():
    database, clock = FakeDatabase(), Clock()
    store = ReleaseStore(database, clock=clock)
    result = identity()
    assert store.record_identity(result, 3) == store.record_identity(result, 3)
    assert len(database.results) == 1
    clock.advance(seconds=1)
    store.record_identity(identity(updated_at=result.updated_at.replace(minute=9)), 3)
    assert len(database.results) == 2


def test_latest_returns_newest_validated_model_or_none():
    database, clock = FakeDatabase(), Clock()
    store = ReleaseStore(database, clock=clock)
    assert store.latest(database, CASE, IDENTITY) is None
    first = identity()
    store.record_identity(first, 3)
    clock.advance(seconds=1)
    second = identity(result_id=uuid4())
    store.record_identity(second, 3)
    assert store.latest(database, CASE, IDENTITY).result_id == second.result_id
    assert store.latest(database, CASE, CHALLENGE) is None


def test_corrupt_stored_result_raises_instead_of_reading_as_absent():
    database, clock = FakeDatabase(), Clock()
    ReleaseStore(database, clock=clock).record_tampering(CASE, 3, tampering())
    database.results[0]["payload"]["classification"] = "FINE"
    with pytest.raises(CaseError) as raised:
        ReleaseStore.latest(database, CASE, TAMPERING)
    assert raised.value.code == "verification_result_invalid"


def test_invalid_evidence_version_is_rejected_and_nothing_is_written():
    database = FakeDatabase()
    with pytest.raises(CaseError):
        ReleaseStore(database).record_tampering(CASE, 0, tampering())
    assert database.results == []


def test_stored_payloads_contain_only_agent_safe_fields():
    database, clock = FakeDatabase(), Clock()
    seed_all(database, clock)
    stored = json.dumps([row["payload"] for row in database.results]).lower()
    for forbidden in ("token", "assertion_jwt", "image", "license_number", "date_of_birth"):
        assert forbidden not in stored


@pytest.mark.parametrize(
    ("controls", "expected"),
    [
        ({"holds": ["identity"]}, HoldStatus.IDENTITY_HOLD),
        ({"holds": []}, HoldStatus.NO_HOLD),
        ({"holds": ["identity", "fraud"]}, HoldStatus.OTHER_HOLD),
        ({"holds": "identity"}, HoldStatus.UNKNOWN),
        ({"holds": [1]}, HoldStatus.UNKNOWN),
        ({}, HoldStatus.UNKNOWN),
        (None, HoldStatus.UNKNOWN),
    ],
)
def test_hold_status_mapping_never_invents_no_hold(controls, expected):
    assert hold_status(controls) is expected


def test_missing_case_loads_nothing():
    database = FakeDatabase()
    assert make_source(database, Clock()).load(uuid4()) is None


def test_unrecognised_duplicate_state_is_unavailable():
    database = FakeDatabase({"holds": ["identity"], "duplicate_check": "maybe"})
    assert make_source(database, Clock()).load(CASE).duplicate_check == "unavailable"


def test_open_examiner_work_and_conflicting_documents_are_surfaced():
    database = FakeDatabase()
    database.inquiry_open = database.escalation_open = True
    source = make_source(database, Clock())
    source._assessments = lambda *a: (risk(), SimpleNamespace(document_completeness="conflicting"))
    facts = source.load(CASE)
    assert facts.unresolved_fraud_indicators == ["conflicting_document_data"]
    assert facts.outstanding_examiner_requirements == [
        "taxpayer_inquiry_open",
        "supervisor_escalation_open",
    ]


def test_representative_filing_forces_review_and_is_never_identity_proof():
    for route in ("taxpayer_authorized", "attested_only"):
        database, clock = FakeDatabase(), Clock()
        seed_all(database, clock)
        database.representative = route
        service = service_for(database, clock, extraction_result=extraction())
        decision = service.evaluate_hold_release(CASE, actor=ACTOR)
        assert decision.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
        assert "examiner_requirement_outstanding" in decision.reason_codes
        assert make_source(database, clock, extraction_result=extraction()).load(
            CASE
        ).outstanding_examiner_requirements == [f"representative_filing_{route}"]


def test_missing_assessments_leave_risk_absent():
    assert make_source(FakeDatabase(), Clock(), assessed=False).load(CASE).risk is None


def test_loading_is_read_only():
    database, clock = FakeDatabase(), Clock()
    make_source(database, clock).load(CASE)
    assert all(sql.lstrip().upper().startswith("SELECT") for sql, _ in database.statements)


def service_for(database, clock, **kwargs):
    store = ReleaseStore(database, clock=clock)
    return ReleaseEligibilityService(
        facts=make_source(database, clock, **kwargs), clock=clock, audit=store.record_audit
    )


def test_nothing_stored_is_verification_incomplete_and_audited():
    database, clock = FakeDatabase(), Clock()
    decision = service_for(database, clock).evaluate_hold_release(CASE, actor=ACTOR)
    assert decision.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert {"identity_proofing_not_started", "return_challenge_not_started"} <= set(
        decision.reason_codes
    )
    assert len(database.audit) == 1


def test_full_stored_evidence_is_eligible_for_review_only_and_recheck_matches():
    database, clock = FakeDatabase(), Clock()
    seed_all(database, clock)
    service = service_for(database, clock, extraction_result=extraction())
    decision = service.evaluate_hold_release(CASE, actor=ACTOR)
    assert decision.outcome is ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert decision.release_authorized is False
    assert service.require_current_eligibility(decision, actor=ACTOR).decision_id == (
        decision.decision_id
    )
    assert len(database.audit) == 2


def test_new_fraud_signal_after_evaluation_makes_the_decision_stale():
    database, clock = FakeDatabase(), Clock()
    seed_all(database, clock)
    service = service_for(database, clock, extraction_result=extraction())
    decision = service.evaluate_hold_release(CASE, actor=ACTOR)
    database.escalation_open = True
    with pytest.raises(CaseError) as raised:
        service.require_current_eligibility(decision, actor=ACTOR)
    assert raised.value.code == "stale_release_evaluation"


def test_missing_extraction_blocks_eligibility():
    database, clock = FakeDatabase(), Clock()
    seed_all(database, clock)
    decision = service_for(database, clock).evaluate_hold_release(CASE, actor=ACTOR)
    assert decision.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert "document_extraction_missing" in decision.reason_codes


def test_corrupt_stored_result_fails_closed_through_the_service():
    database, clock = FakeDatabase(), Clock()
    seed_all(database, clock)
    database.results[0]["payload"] = {"bad": True}
    decision = service_for(database, clock, extraction_result=extraction()).evaluate_hold_release(
        CASE, actor=ACTOR
    )
    assert decision.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert len(database.audit) == 1


class FakeProtected:
    def __init__(self, items=None, error=None):
        self.items, self.error, self.requested = items or {}, error, []

    def __call__(self, settings):
        @contextmanager
        def opened():
            yield self

        return opened()

    def get(self, container, key):
        assert container == "id_extraction"
        self.requested.append(key)
        if self.error:
            raise self.error
        if key not in self.items:
            raise ResourceNotFoundError("missing")
        return self.items[key].model_dump(mode="json")


def pointed(database, clock, result, *, evidence=INPUTS.evidence):
    ReleaseStore(database, clock=clock).record_extraction(
        CASE, evidence, result.document_id, result.result_id
    )


def read_extraction(database, clock, protected):
    from filewize.release_facts import read_cached_extraction

    return read_cached_extraction(
        database.settings, database, database.case, clock(), store_factory=protected
    )


def test_extraction_pointer_survives_a_record_version_bump():
    database, clock = FakeDatabase(), Clock()
    result = extraction()
    pointed(database, clock, result)
    database.case["record_version"] = 9
    assert read_extraction(database, clock, FakeProtected({result.result_id: result})) == result


def test_extraction_pointer_for_older_evidence_is_stale():
    database, clock = FakeDatabase(), Clock()
    result = extraction()
    pointed(database, clock, result, evidence=INPUTS.evidence - 1)
    protected = FakeProtected({result.result_id: result})
    assert read_extraction(database, clock, protected) is None
    assert protected.requested == []


def test_extraction_without_pointer_or_with_missing_expired_or_foreign_result_is_absent():
    database, clock = FakeDatabase(), Clock()
    assert read_extraction(database, clock, FakeProtected()) is None

    result = extraction()
    pointed(database, clock, result)
    assert read_extraction(database, clock, FakeProtected()) is None
    expired = result.model_copy(update={"expires_at": clock() - timedelta(seconds=1)})
    assert read_extraction(database, clock, FakeProtected({result.result_id: expired})) is None
    foreign = result.model_copy(update={"case_id": uuid4()})
    assert read_extraction(database, clock, FakeProtected({result.result_id: foreign})) is None
    other_document = result.model_copy(update={"document_id": uuid4()})
    assert (
        read_extraction(database, clock, FakeProtected({result.result_id: other_document})) is None
    )


def test_protected_store_failure_reads_extraction_as_absent():
    database, clock = FakeDatabase(), Clock()
    result = extraction()
    pointed(database, clock, result)
    unreachable = FakeProtected(error=ServiceRequestError("unreachable"))
    assert read_extraction(database, clock, unreachable) is None


def test_extraction_pointer_holds_only_opaque_references():
    database, clock = FakeDatabase(), Clock()
    pointed(database, clock, extraction())
    assert set(database.results[0]["payload"]) == {
        "case_id",
        "evidence_version",
        "document_id",
        "result_id",
    }


class FakeService:
    def __init__(self, decision=None, error=None):
        self.decision, self.error, self.calls = decision, error, []

    def evaluate_hold_release(self, case_id, *, actor):
        self.calls.append((case_id, actor))
        if self.error:
            raise self.error
        return self.decision


def gate(service):
    from filewize.hybrid import HybridLedger

    ledger = HybridLedger(
        SimpleNamespace(settings=SimpleNamespace()),
        None,
        release_service_factory=lambda db: service,
    )
    return ledger._require_release_eligibility


def decision_of(outcome, evidence_version=3):
    return SimpleNamespace(outcome=outcome, evidence_version=evidence_version)


def test_gate_passes_only_for_eligible_for_release_review():
    service = FakeService(decision_of(ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW))
    gate(service)(CASE)
    assert service.calls == [(CASE, "backend:hybrid_authorize")]


@pytest.mark.parametrize(
    "outcome",
    [
        ReleaseOutcome.KEEP_ON_HOLD,
        ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
        ReleaseOutcome.VERIFICATION_INCOMPLETE,
    ],
)
def test_gate_refuses_every_other_outcome_without_retry(outcome):
    with pytest.raises(CaseError) as raised:
        gate(FakeService(decision_of(outcome)))(CASE)
    assert (raised.value.code, raised.value.status) == ("release_eligibility_not_met", 409)


def test_gate_treats_unavailable_facts_and_service_errors_as_retryable_refusals():
    unavailable = decision_of(ReleaseOutcome.VERIFICATION_INCOMPLETE, evidence_version=None)
    for service in (FakeService(unavailable), FakeService(error=RuntimeError("audit down"))):
        with pytest.raises(CaseError) as raised:
            gate(service)(CASE)
        assert (raised.value.code, raised.value.status) == (
            "release_eligibility_unavailable",
            503,
        )


def test_gate_is_off_by_default():
    from filewize.config import Settings

    assert Settings().release_eligibility_gate_enabled is False


def test_service_builder_follows_the_simulation_setting():
    database = FakeDatabase()
    service = build_release_service(database)
    assert service._policy.simulation_mode is True
    database.settings.simulation_enabled = False
    assert build_release_service(database)._policy.simulation_mode is False


def test_authority_binds_release_service_per_database_and_bound_copy_keeps_it():
    from filewize.agent_authority import AgentAuthority
    from filewize.agent_exchange import AuthorityProcessor, TransactionDatabase
    from filewize.release_facts import build_release_service

    database = FakeDatabase()
    database.settings.fraud_scoring_endpoint_url = None
    database.settings.document_tampering_endpoint_url = None
    database.settings.document_intelligence_endpoint = None
    authority = AgentAuthority(database, release_service_factory=build_release_service)
    assert authority.release_service is not None
    assert authority.hold_release_executor is None
    bound = AuthorityProcessor(authority)._bound(object())
    assert isinstance(bound.database, TransactionDatabase)
    assert bound.release_service is not None
    assert bound.release_service is not authority.release_service
    assert bound.hold_release_executor is None

    unbound = AgentAuthority(database)
    assert unbound.release_service is None
    assert AuthorityProcessor(unbound)._bound(object()).release_service is None


class GrantConnection:
    def __init__(self, elevated=()):
        self.granted = []
        self.elevated = set(elevated)
        self._allowed = False

    def execute(self, query, params=None):
        if params is None:
            self.granted.append(query.as_string(None))
        else:
            self._allowed = params[2] in self.elevated
        return self

    def fetchone(self):
        return {"allowed": self._allowed}


def test_release_evidence_grants_are_append_only_for_the_three_writers():
    from filewize.cloud.bootstrap import grant_release_evidence

    connection = GrantConnection()
    grant_release_evidence(connection)
    assert len(connection.granted) == 6
    assert all(item.startswith("GRANT SELECT,INSERT ON TABLE") for item in connection.granted)
    roles = {item.rsplit(" TO ", 1)[1] for item in connection.granted}
    assert roles == {
        '"filewize_cloud_portal"',
        '"filewize_cloud_exchange"',
        '"filewize_cloud_dispatcher"',
    }


@pytest.mark.parametrize("privilege", ["UPDATE", "DELETE", "TRUNCATE"])
def test_release_evidence_grant_fails_closed_if_a_role_can_rewrite_history(privilege):
    from filewize.cloud.bootstrap import grant_release_evidence

    with pytest.raises(CaseError) as error:
        grant_release_evidence(GrantConnection(elevated={privilege}))
    assert error.value.code == "cloud_bootstrap_role_elevated"
