"""Examiner evidence package assembly against a disposable PostgreSQL database."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg
import pytest
from filewize.cases import Cases
from filewize.contracts import Filing, InputVersions
from filewize.errors import CaseError
from filewize.examiner_packages import ExaminerPackageService, Recommendation
from filewize.release_eligibility import HoldStatus, ReleaseFacts, ReleaseOutcome
from test_release_eligibility import (
    Clock,
    Source,
    challenge,
    extraction,
    identity,
    risk,
    tampering,
)

ACTOR = "examiner-assistant-backend"


@pytest.fixture
def case(database, principal):
    created, _ = Cases(database).submit(
        principal,
        Filing(synthetic_reference="SYN-PACKAGE-TEST", tax_year=2025, requested_refund_cents=50000),
        uuid4(),
    )
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT inputs FROM cases WHERE case_id=%s", (created.case_id,)
        ).fetchone()
    return SimpleNamespace(
        case_id=created.case_id,
        state=created.state,
        inputs=InputVersions.model_validate(row["inputs"]),
    )


def facts_for(case, **overrides) -> ReleaseFacts:
    case_id = UUID(str(case.case_id))
    values = {
        "case_id": case_id,
        "inputs": case.inputs,
        "hold_status": HoldStatus.IDENTITY_HOLD,
        "duplicate_check": "clear",
        "risk": risk(case_id=case_id, inputs=case.inputs),
        "identity": identity(case_id=case_id),
        "extraction": extraction(case_id=case_id),
        "tampering": tampering(),
        "challenge": challenge(case_id=case_id, evidence_version=case.inputs.evidence),
    }
    return ReleaseFacts(**(values | overrides))


def service(database, source, clock=None):
    return ExaminerPackageService(database, source, clock=clock or Clock())


def audit_actions(database, case_id):
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT action FROM examiner_package_audit WHERE case_id=%s ORDER BY occurred_at",
            (case_id,),
        ).fetchall()
    return [row["action"] for row in rows]


def test_complete_evidence_recommends_release_review_without_releasing(database, case):
    stored = service(database, Source(facts_for(case))).assemble(case.case_id, actor=ACTOR)
    assert stored.status == "ready"
    assert stored.recommendation is Recommendation.RELEASE_REVIEW
    assert stored.content.outcome is ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW
    assert stored.current and stored.package_version == 1
    assert set(stored.content.sections) == {
        "evidence",
        "risk",
        "proofing",
        "policy",
        "counterevidence",
    }
    assert stored.content.sections["counterevidence"]
    with database.transaction() as connection:
        state = connection.execute(
            "SELECT state FROM cases WHERE case_id=%s", (case.case_id,)
        ).fetchone()["state"]
    assert state == case.state.value


def test_repeat_assembly_is_idempotent_and_audited(database, case):
    packages = service(database, Source(facts_for(case)))
    first = packages.assemble(case.case_id, actor=ACTOR)
    second = packages.assemble(case.case_id, actor=ACTOR)
    assert second.package_id == first.package_id and second.package_version == 1
    assert audit_actions(database, case.case_id) == ["package_assembled", "package_reused"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"identity": None},
        {"challenge": None},
        {"extraction": None},
        {"risk": None},
    ],
)
def test_missing_results_ask_for_more_evidence_and_are_not_framed_as_fraud(
    database, case, overrides
):
    stored = service(database, Source(facts_for(case, **overrides))).assemble(
        case.case_id, actor=ACTOR
    )
    assert stored.status == "incomplete" and stored.content.gaps
    assert stored.recommendation is Recommendation.NEEDS_MORE_EVIDENCE
    assert stored.recommendation is not Recommendation.RETAIN_HOLD


def test_unresolved_fraud_indicator_recommends_retaining_hold(database, case):
    stored = service(
        database, Source(facts_for(case, unresolved_fraud_indicators=["synthetic_indicator"]))
    ).assemble(case.case_id, actor=ACTOR)
    assert stored.recommendation is Recommendation.RETAIN_HOLD
    assert stored.content.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW


def test_manipulated_document_recommends_retaining_hold(database, case):
    stored = service(
        database, Source(facts_for(case, tampering=tampering(classification="MANIPULATED")))
    ).assemble(case.case_id, actor=ACTOR)
    assert stored.recommendation is Recommendation.RETAIN_HOLD


def test_stale_results_never_support_release(database, case):
    clock = Clock()
    clock.advance(days=3)
    stored = service(database, Source(facts_for(case)), clock).assemble(case.case_id, actor=ACTOR)
    assert stored.recommendation is not Recommendation.RELEASE_REVIEW


def test_case_change_makes_package_stale_and_new_assembly_versions_it(database, case):
    packages = service(database, Source(facts_for(case)))
    first = packages.assemble(case.case_id, actor=ACTOR)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s", (case.case_id,)
        )
    assert packages.latest(case.case_id).current is False
    second = packages.assemble(case.case_id, actor=ACTOR)
    assert second.package_version == 2 and second.current
    assert packages.get(case.case_id, first.package_id).current is False


def test_unavailable_facts_fail_closed_without_storing_a_package(database, case):
    source = Source(facts_for(case))
    source.error = RuntimeError("synthetic outage")
    with pytest.raises(CaseError) as error:
        service(database, source).assemble(case.case_id, actor=ACTOR)
    assert error.value.code == "package_facts_unavailable"
    assert service(database, source).latest(case.case_id) is None
    assert audit_actions(database, case.case_id) == []


def test_unknown_case_is_not_found(database):
    with pytest.raises(CaseError) as error:
        service(database, Source(None)).assemble(uuid4(), actor=ACTOR)
    assert error.value.code == "case_not_found"


def test_packages_and_audit_are_immutable(database, case):
    service(database, Source(facts_for(case))).assemble(case.case_id, actor=ACTOR)
    for statement in (
        "UPDATE examiner_packages SET status='ready'",
        "DELETE FROM examiner_packages",
        "DELETE FROM examiner_package_audit",
    ):
        with pytest.raises(psycopg.errors.RaiseException), database.transaction() as connection:
            connection.execute(statement)


def test_package_holds_references_not_sensitive_values(database, case):
    stored = service(database, Source(facts_for(case))).assemble(case.case_id, actor=ACTOR)
    text = stored.content.model_dump_json()
    for forbidden in ("transaction_ref", "return_ref", "input_sha256", "fields", "token"):
        assert forbidden not in text
    assert stored.content.synthetic is True
