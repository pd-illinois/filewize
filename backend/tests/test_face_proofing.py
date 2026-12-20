from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.cases import Cases
from filewize.errors import CaseError
from filewize.face_liveness import FaceLivenessClient, FaceServiceError, FaceSession
from filewize.face_proofing import (
    CONSENT_VERSION,
    MAX_ATTEMPTS,
    SESSION_TTL_SECONDS,
    FaceProofingService,
)
from filewize.identity_proofing import ProofingStatus
from filewize.release_eligibility import DEMO_CHALLENGE_CODE
from filewize.release_store import CHALLENGE, IDENTITY, ReleaseStore
from filewize.return_challenge import ChallengeStatus
from test_cases import filing

ACTOR = "taxpayer:synthetic-subject"
SECRET_TOKEN = "browser-auth-token-never-stored"
REFERENCE = b"\x89PNG synthetic reference"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(milliseconds=1)
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class FakeFace(FaceLivenessClient):
    def __init__(self):
        self.created = []
        self.deleted = []
        self.sessions = {}
        self.fail_create = False
        self.fail_get = False

    def create_session(self, *, reference_image, device_correlation_id, ttl_seconds, mode):
        if self.fail_create:
            raise FaceServiceError(reason_code="face_service_unavailable")
        session_id = str(uuid4())
        self.created.append((reference_image, ttl_seconds))
        self.sessions[session_id] = {"status": "NotStarted"}
        return FaceSession(session_id, SECRET_TOKEN)

    def get_session(self, session_id):
        if self.fail_get:
            raise FaceServiceError(reason_code="face_service_unavailable")
        return self.sessions[session_id]

    def delete_session(self, session_id):
        self.deleted.append(session_id)

    def finish(self, session_id, *, liveness="realface", identical=True, confidence=0.9):
        result = {"livenessDecision": liveness}
        if liveness == "realface":
            result["verifyResult"] = {"isIdentical": identical, "matchConfidence": confidence}
        self.sessions[session_id] = {
            "status": "ResultAvailable",
            "results": {
                "attempts": [{"attemptId": 1, "attemptStatus": "Succeeded", "result": result}]
            },
        }


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def face():
    return FakeFace()


@pytest.fixture
def case_id(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    return case.case_id


def build(database, clock, face, reference=lambda: REFERENCE):
    return FaceProofingService(
        database, face, reference, ReleaseStore(database, clock=clock), clock=clock
    )


@pytest.fixture
def service(database, clock, face):
    return build(database, clock, face)


def consented(service, case_id):
    service.record_consent(case_id, ACTOR)


def code_of(call):
    with pytest.raises(CaseError) as raised:
        call()
    return raised.value.code


def audit(database, case_id):
    with database.transaction() as connection:
        return connection.execute(
            "SELECT action, outcome, reason_codes FROM face_proofing_audit WHERE case_id=%s "
            "ORDER BY occurred_at, event_id",
            (case_id,),
        ).fetchall()


def latest_identity(database, case_id):
    with database.transaction() as connection:
        return ReleaseStore.latest(connection, case_id, IDENTITY)


def test_start_requires_consent_and_audits_the_refusal(database, service, face, case_id):
    assert code_of(lambda: service.start(case_id, 1, ACTOR)) == "biometric_consent_required"
    assert face.created == []
    assert [row["action"] for row in audit(database, case_id)] == ["start_refused"]


def test_consent_is_recorded_once_per_version(database, service, case_id):
    consented(service, case_id)
    consented(service, case_id)
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT consent_version FROM biometric_consents WHERE case_id=%s", (case_id,)
        ).fetchall()
    assert [row["consent_version"] for row in rows] == [CONSENT_VERSION]


def test_a_real_matching_face_verifies_and_records_an_agent_safe_demo_result(
    database, service, face, case_id
):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    assert handoff.auth_token == SECRET_TOKEN
    assert SECRET_TOKEN not in repr(handoff)
    assert face.created == [(REFERENCE, SESSION_TTL_SECONDS)]
    pending = latest_identity(database, case_id)
    assert pending.status is ProofingStatus.PENDING
    assert pending.required_assurance.value == "liveness_match_demo"

    face.finish(handoff.session_id)
    outcome = service.status(case_id, 1, handoff.transaction_ref, ACTOR)

    assert outcome.status is ProofingStatus.VERIFIED
    result = latest_identity(database, case_id)
    assert result.status is ProofingStatus.VERIFIED
    assert result.simulation is True
    assert result.achieved_assurance.value == "liveness_match_demo"
    assert result.assertion_validation.valid
    assert result.return_challenge_satisfied is False
    assert handoff.session_id in face.deleted
    stored = str(audit(database, case_id)) + str(result.model_dump(mode="json"))
    assert SECRET_TOKEN not in stored and handoff.session_id not in stored
    assert "provider_diagnostic" not in stored


def latest_challenge(database, case_id):
    with database.transaction() as connection:
        return ReleaseStore.latest(connection, case_id, CHALLENGE)


def test_opt_in_provider_diagnostics_are_protected_and_do_not_change_outcome(
    database, clock, face, case_id
):
    service = FaceProofingService(
        database,
        face,
        lambda: REFERENCE,
        ReleaseStore(database, clock=clock),
        clock=clock,
        diagnostics_enabled=True,
    )
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    pending = service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    assert pending.status is ProofingStatus.PENDING
    assert not [row for row in audit(database, case_id) if row["action"] == "provider_diagnostic"]
    face.finish(handoff.session_id, liveness="spoofface")
    face.sessions[handoff.session_id]["authToken"] = SECRET_TOKEN
    face.sessions[handoff.session_id]["results"]["verifyReferences"] = [
        {"qualityForRecognition": "low", "image": "synthetic-image-secret"}
    ]

    outcome = service.status(case_id, 1, handoff.transaction_ref, ACTOR)

    assert outcome.status is ProofingStatus.FAILED
    diagnostics = [
        row for row in audit(database, case_id) if row["action"] == "provider_diagnostic"
    ]
    assert [row["reason_codes"] for row in diagnostics] == [
        ["model_missing", "reference_quality_low"],
        ["attempt_index_1", "attempt_status_succeeded", "liveness_spoofface"],
    ]
    assert SECRET_TOKEN not in str(diagnostics)
    assert "synthetic-image-secret" not in str(diagnostics)
    assert handoff.session_id in face.deleted
    repeated = service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    assert repeated.status is ProofingStatus.FAILED
    assert [row for row in audit(database, case_id) if row["action"] == "provider_diagnostic"] == (
        diagnostics
    )


def verify(service, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id)
    return service.status(case_id, 1, handoff.transaction_ref, ACTOR)


def test_demo_switch_off_records_no_return_challenge(database, service, face, case_id):
    database.settings.simulation_enabled = True
    assert verify(service, face, case_id).status is ProofingStatus.VERIFIED
    assert latest_challenge(database, case_id) is None


def test_demo_switch_records_a_labelled_challenge_that_follows_the_identity_result(
    database, service, face, case_id
):
    database.settings.simulation_enabled = True
    database.settings.demo_assurance_enabled = True
    assert verify(service, face, case_id).status is ProofingStatus.VERIFIED
    challenge = latest_challenge(database, case_id)
    identity = latest_identity(database, case_id)
    assert challenge.status is ChallengeStatus.PASSED
    assert challenge.reason_codes == [DEMO_CHALLENGE_CODE]
    assert challenge.simulation is True
    assert challenge.created_at >= identity.updated_at
    assert challenge.evidence_version == 1


def test_demo_switch_needs_simulation_mode(database, service, face, case_id):
    database.settings.simulation_enabled = False
    database.settings.demo_assurance_enabled = True
    verify(service, face, case_id)
    assert latest_challenge(database, case_id) is None


def test_a_spoof_records_no_demo_challenge(database, service, face, case_id):
    database.settings.simulation_enabled = True
    database.settings.demo_assurance_enabled = True
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id, liveness="spoofattack")
    assert service.status(case_id, 1, handoff.transaction_ref, ACTOR).status is not (
        ProofingStatus.VERIFIED
    )
    assert latest_challenge(database, case_id) is None


def test_a_verified_transaction_is_final_and_status_replays_without_the_face_service(
    service, face, case_id
):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id)
    service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    face.fail_get = True
    assert service.status(case_id, 1, handoff.transaction_ref, ACTOR).status is (
        ProofingStatus.VERIFIED
    )
    assert code_of(lambda: service.start(case_id, 1, ACTOR)) == "identity_already_verified"


def test_a_pending_session_stays_pending(service, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    assert service.status(case_id, 1, handoff.transaction_ref, ACTOR).status is (
        ProofingStatus.PENDING
    )


@pytest.mark.parametrize(
    ("kwargs", "status", "reason"),
    [
        ({"identical": False, "confidence": 0.2}, ProofingStatus.FAILED, "face_match_failed"),
        ({"liveness": "spoofface"}, ProofingStatus.FAILED, "liveness_spoof_suspected"),
        ({"liveness": "uncertain"}, ProofingStatus.REVIEW_REQUIRED, "liveness_uncertain"),
    ],
)
def test_non_passing_results_are_never_verified(
    database, service, face, case_id, kwargs, status, reason
):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id, **kwargs)
    outcome = service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    assert (outcome.status, outcome.reason_codes) == (status, [reason])
    assert latest_identity(database, case_id).status is status
    assert handoff.session_id in face.deleted


def test_a_spoof_ends_the_route_and_requires_review(service, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id, liveness="spoofface")
    service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    assert code_of(lambda: service.start(case_id, 1, ACTOR)) == "face_attempt_requires_review"


def test_restarting_supersedes_the_pending_attempt_and_counts_towards_the_limit(
    database, service, face, case_id
):
    consented(service, case_id)
    first = service.start(case_id, 1, ACTOR)
    second = service.start(case_id, 1, ACTOR)
    assert first.transaction_ref != second.transaction_ref
    assert first.session_id in face.deleted
    assert service.status(case_id, 1, first.transaction_ref, ACTOR).status is (
        ProofingStatus.CANCELLED
    )
    third = service.start(case_id, 1, ACTOR)
    assert third.transaction_ref
    error = code_of(lambda: service.start(case_id, 1, ACTOR))
    assert error == "face_attempt_limit_reached" and MAX_ATTEMPTS == 3
    with database.transaction() as connection:
        pending = connection.execute(
            "SELECT count(*) AS n FROM face_proofing_transactions "
            "WHERE case_id=%s AND status='pending'",
            (case_id,),
        ).fetchone()["n"]
    assert pending == 1


def test_an_expired_session_closes_as_expired_not_fraud(database, service, clock, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    clock.advance(seconds=SESSION_TTL_SECONDS + 1)
    outcome = service.status(case_id, 1, handoff.transaction_ref, ACTOR)
    assert outcome.status is ProofingStatus.EXPIRED
    assert latest_identity(database, case_id).status is ProofingStatus.EXPIRED
    assert handoff.session_id in face.deleted


def test_face_outage_at_start_is_unavailable_and_audited(database, service, face, case_id):
    consented(service, case_id)
    face.fail_create = True
    assert code_of(lambda: service.start(case_id, 1, ACTOR)) == "face_liveness_unavailable"
    assert audit(database, case_id)[-1]["action"] == "start_unavailable"
    with database.transaction() as connection:
        assert ReleaseStore.latest(connection, case_id, IDENTITY) is None


def test_missing_reference_image_is_unavailable(database, clock, face, case_id):
    service = build(database, clock, face, reference=lambda: None)
    consented(service, case_id)
    assert code_of(lambda: service.start(case_id, 1, ACTOR)) == "face_liveness_unavailable"
    assert face.created == []


def test_face_outage_while_polling_leaves_the_attempt_pending(database, service, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.fail_get = True
    assert (
        code_of(lambda: service.status(case_id, 1, handoff.transaction_ref, ACTOR))
        == "face_liveness_unavailable"
    )
    face.fail_get = False
    face.finish(handoff.session_id)
    assert service.status(case_id, 1, handoff.transaction_ref, ACTOR).status is (
        ProofingStatus.VERIFIED
    )
    assert "poll_unavailable" in [row["action"] for row in audit(database, case_id)]


def test_a_changed_evidence_version_cancels_the_attempt(database, service, face, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    face.finish(handoff.session_id)
    assert (
        code_of(lambda: service.status(case_id, 2, handoff.transaction_ref, ACTOR))
        == "stale_evidence_version"
    )
    assert latest_identity(database, case_id).status is ProofingStatus.CANCELLED


def test_an_unknown_transaction_or_another_case_is_not_found(database, principal, service, case_id):
    consented(service, case_id)
    handoff = service.start(case_id, 1, ACTOR)
    other, _ = Cases(database).submit(principal, filing(), uuid4())
    assert (
        code_of(lambda: service.status(other.case_id, 1, handoff.transaction_ref, ACTOR))
        == "transaction_not_found"
    )
    assert code_of(lambda: service.status(case_id, 1, "idv_missing0000", ACTOR)) == (
        "transaction_not_found"
    )


def test_a_database_outage_fails_closed_with_503(database, clock, face, case_id):
    service = build(database, clock, face)
    consented(service, case_id)

    class Broken:
        settings = database.settings

        def transaction(self):
            import psycopg

            raise psycopg.OperationalError("down")

    broken = FaceProofingService(Broken(), face, lambda: REFERENCE, ReleaseStore(database))
    error = code_of(lambda: broken.start(case_id, 1, ACTOR))
    assert error == "face_store_unavailable"
