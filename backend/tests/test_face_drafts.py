from uuid import UUID, uuid4

import pytest
from conftest import TAXPAYER
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.errors import CaseError
from filewize.face_drafts import (
    DRAFT_EXPIRED,
    DRAFT_TTL_SECONDS,
    INCOMPLETE,
    MAX_OPEN_DRAFTS,
    NOT_PROVIDED,
    FaceDraftService,
    TaxpayerFaceDrafts,
    build_face_drafts,
)
from filewize.face_proofing import CONSENT_VERSION, MAX_ATTEMPTS, SESSION_TTL_SECONDS
from filewize.identity_proofing import ProofingStatus
from filewize.release_store import IDENTITY, ReleaseStore
from filewize.taxpayer_face import BiometricConsent
from test_cases import filing
from test_face_proofing import ACTOR, REFERENCE, SECRET_TOKEN, Clock, FakeFace, code_of

OTHER = UUID("10000000-0000-4000-8000-000000000002")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def face():
    return FakeFace()


@pytest.fixture
def drafts(database, clock, face):
    database.settings.simulation_enabled = True
    database.settings.demo_assurance_enabled = True
    return FaceDraftService(
        database, face, lambda: REFERENCE, ReleaseStore(database, clock=clock), clock=clock
    )


def new_draft(drafts):
    draft_id, _ = drafts.create(TAXPAYER, ACTOR)
    return draft_id


def attempt(drafts, face, draft_id, **result):
    handoff = drafts.start_draft(draft_id, TAXPAYER, ACTOR)
    if result is not None:
        face.finish(handoff.session_id, **result)
    return handoff, drafts.draft_status(draft_id, TAXPAYER, handoff.transaction_ref, ACTOR)


def file_claim(database, drafts, principal, draft_id=None, key=None):
    request = filing() if draft_id is None else filing(face_draft_id=draft_id)
    case, _ = Cases(database, drafts).submit(principal, request, key or uuid4())
    return case.case_id


def identity(database, case_id):
    with database.transaction() as connection:
        return ReleaseStore.latest(connection, case_id, IDENTITY)


def rows(database, query, params=()):
    with database.transaction() as connection:
        return connection.execute(query, params).fetchall()


def test_a_verified_draft_is_copied_onto_the_case_once(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    handoff, outcome = attempt(drafts, face, draft_id)
    assert outcome.status is ProofingStatus.VERIFIED

    case_id = file_claim(database, drafts, principal, draft_id)

    result = identity(database, case_id)
    assert result.status is ProofingStatus.VERIFIED and result.simulation is True
    assert result.case_id == case_id
    copied = rows(
        database, "SELECT status FROM face_proofing_transactions WHERE case_id=%s", (case_id,)
    )
    assert [row["status"] for row in copied] == ["verified"]
    consent = rows(
        database, "SELECT consent_version FROM biometric_consents WHERE case_id=%s", (case_id,)
    )
    assert [row["consent_version"] for row in consent] == [CONSENT_VERSION]
    draft = rows(
        database, "SELECT case_id FROM face_proofing_drafts WHERE draft_id=%s", (draft_id,)
    )
    assert draft[0]["case_id"] == case_id
    stored = str(rows(database, "SELECT * FROM face_proofing_audit"))
    assert SECRET_TOKEN not in stored and handoff.session_id not in stored
    stored_case = rows(database, "SELECT filing FROM cases WHERE case_id=%s", (case_id,))
    assert "face_draft_id" not in stored_case[0]["filing"]


def test_draft_provider_diagnostics_are_opt_in_and_keep_the_result_unchanged(database, clock, face):
    service = FaceDraftService(
        database,
        face,
        lambda: REFERENCE,
        ReleaseStore(database, clock=clock),
        clock=clock,
        diagnostics_enabled=True,
    )
    draft_id = new_draft(service)
    handoff, outcome = attempt(service, face, draft_id, liveness="spoofface")
    assert outcome.status is ProofingStatus.FAILED
    diagnostic_rows = rows(
        database,
        "SELECT reason_codes FROM face_proofing_audit "
        "WHERE case_id=%s AND action='provider_diagnostic' ORDER BY occurred_at",
        (draft_id,),
    )
    assert [row["reason_codes"] for row in diagnostic_rows] == [
        ["model_missing", "reference_quality_unavailable"],
        ["attempt_index_1", "attempt_status_succeeded", "liveness_spoofface"],
    ]
    assert SECRET_TOKEN not in str(diagnostic_rows)
    assert handoff.session_id in face.deleted


def test_a_draft_is_single_use_and_a_reuse_files_nothing(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id)
    file_claim(database, drafts, principal, draft_id)
    before = rows(database, "SELECT count(*) AS n FROM cases")[0]["n"]

    with pytest.raises(CaseError) as raised:
        file_claim(database, drafts, principal, draft_id)

    assert (raised.value.code, raised.value.status) == ("face_draft_already_used", 409)
    assert rows(database, "SELECT count(*) AS n FROM cases")[0]["n"] == before


def test_an_idempotent_retry_does_not_consume_the_draft_again(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id)
    key = uuid4()
    first = file_claim(database, drafts, principal, draft_id, key)
    assert file_claim(database, drafts, principal, draft_id, key) == first
    assert rows(database, "SELECT count(*) AS n FROM face_proofing_transactions")[0]["n"] == 1


def test_another_taxpayers_draft_is_not_found_and_files_nothing(database, drafts, face):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id)
    intruder = Principal(OTHER, frozenset({"Taxpayer"}))

    with pytest.raises(CaseError) as raised:
        file_claim(database, drafts, intruder, draft_id)

    assert (raised.value.code, raised.value.status) == ("face_draft_not_found", 404)
    assert rows(database, "SELECT count(*) AS n FROM cases")[0]["n"] == 0
    assert code_of(lambda: drafts.start_draft(draft_id, OTHER, ACTOR)) == "face_draft_not_found"
    assert (
        code_of(lambda: drafts.draft_status(draft_id, OTHER, "idv_missing0000", ACTOR))
        == "face_draft_not_found"
    )


def test_filing_without_a_check_files_the_claim_for_review(database, drafts, principal):
    case_id = file_claim(database, drafts, principal)
    result = identity(database, case_id)
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert result.reason_codes == [NOT_PROVIDED]
    assert rows(database, "SELECT count(*) AS n FROM face_proofing_drafts")[0]["n"] == 0


def test_an_unfinished_draft_is_cancelled_and_filed_for_review(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    handoff = drafts.start_draft(draft_id, TAXPAYER, ACTOR)
    case_id = file_claim(database, drafts, principal, draft_id)

    result = identity(database, case_id)
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert result.reason_codes == [INCOMPLETE]
    assert handoff.session_id in face.deleted
    statuses = {
        row["status"]
        for row in rows(
            database, "SELECT status FROM face_proofing_transactions WHERE case_id=%s", (case_id,)
        )
    }
    assert statuses == {"cancelled", "review_required"}


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"liveness": "spoofface"}, ProofingStatus.FAILED),
        ({"liveness": "uncertain"}, ProofingStatus.REVIEW_REQUIRED),
    ],
)
def test_a_failed_check_is_filed_and_never_verified(
    database, drafts, face, principal, kwargs, status
):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id, **kwargs)
    case_id = file_claim(database, drafts, principal, draft_id)
    assert identity(database, case_id).status is status
    assert not rows(
        database,
        "SELECT 1 FROM face_proofing_transactions WHERE case_id=%s AND status='verified'",
        (case_id,),
    )


def test_a_mismatch_with_retries_left_files_for_review(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id, identical=False, confidence=0.1)
    case_id = file_claim(database, drafts, principal, draft_id)
    result = identity(database, case_id)
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert result.reason_codes == [INCOMPLETE]


def test_an_expired_draft_does_not_trust_a_verified_result(
    database, drafts, face, principal, clock
):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id)
    clock.advance(seconds=DRAFT_TTL_SECONDS + 1)
    case_id = file_claim(database, drafts, principal, draft_id)
    result = identity(database, case_id)
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert result.reason_codes == [DRAFT_EXPIRED]
    assert not rows(
        database,
        "SELECT 1 FROM face_proofing_transactions WHERE case_id=%s AND status='verified'",
        (case_id,),
    )


def test_an_expired_draft_cannot_start_or_poll(database, drafts, clock):
    draft_id = new_draft(drafts)
    clock.advance(seconds=DRAFT_TTL_SECONDS + 1)
    assert code_of(lambda: drafts.start_draft(draft_id, TAXPAYER, ACTOR)) == "face_draft_expired"


def test_a_pending_session_that_times_out_closes_as_expired(drafts, face, clock):
    draft_id = new_draft(drafts)
    handoff = drafts.start_draft(draft_id, TAXPAYER, ACTOR)
    clock.advance(seconds=SESSION_TTL_SECONDS + 1)
    outcome = drafts.draft_status(draft_id, TAXPAYER, handoff.transaction_ref, ACTOR)
    assert outcome.status is ProofingStatus.EXPIRED
    assert handoff.session_id in face.deleted


def test_attempts_and_open_drafts_are_limited(drafts, face):
    draft_id = new_draft(drafts)
    for _ in range(MAX_ATTEMPTS):
        drafts.start_draft(draft_id, TAXPAYER, ACTOR)
    assert code_of(lambda: drafts.start_draft(draft_id, TAXPAYER, ACTOR)) == (
        "face_attempt_limit_reached"
    )
    for _ in range(MAX_OPEN_DRAFTS - 1):
        new_draft(drafts)
    assert code_of(lambda: new_draft(drafts)) == "face_draft_limit_reached"


def test_a_verified_draft_cannot_start_again(drafts, face):
    draft_id = new_draft(drafts)
    attempt(drafts, face, draft_id)
    assert code_of(lambda: drafts.start_draft(draft_id, TAXPAYER, ACTOR)) == (
        "identity_already_verified"
    )


def test_face_outages_never_block_filing_or_fabricate_a_pass(database, drafts, face, principal):
    draft_id = new_draft(drafts)
    face.fail_create = True
    assert code_of(lambda: drafts.start_draft(draft_id, TAXPAYER, ACTOR)) == (
        "face_liveness_unavailable"
    )
    face.fail_create = False
    handoff = drafts.start_draft(draft_id, TAXPAYER, ACTOR)
    face.fail_get = True
    assert (
        code_of(lambda: drafts.draft_status(draft_id, TAXPAYER, handoff.transaction_ref, ACTOR))
        == "face_liveness_unavailable"
    )
    case_id = file_claim(database, drafts, principal, draft_id)
    assert identity(database, case_id).status is ProofingStatus.REVIEW_REQUIRED


def test_without_a_face_service_the_claim_is_still_filed_for_review(database, clock, principal):
    database.settings.simulation_enabled = True
    service = FaceDraftService(
        database, None, lambda: None, ReleaseStore(database, clock=clock), clock=clock
    )
    draft_id = new_draft(service)
    assert code_of(lambda: service.start_draft(draft_id, TAXPAYER, ACTOR)) == (
        "face_liveness_unavailable"
    )
    case_id = file_claim(database, service, principal, draft_id)
    assert identity(database, case_id).status is ProofingStatus.REVIEW_REQUIRED


def test_the_feature_is_off_by_default_and_ignores_a_draft_id(database, principal):
    database.settings.simulation_enabled = True
    assert build_face_drafts(database) is None
    case, _ = Cases(database, None).submit(principal, filing(face_draft_id=uuid4()), uuid4())
    assert identity(database, case.case_id) is None


def test_the_flag_needs_simulation_mode(database):
    database.settings.simulation_enabled = False
    database.settings.verification_requires_face_before_filing = True
    assert build_face_drafts(database) is None


def test_the_taxpayer_surface_requires_the_flag_and_the_taxpayer_role(database, drafts, face):
    off = TaxpayerFaceDrafts(None)
    taxpayer = Principal(TAXPAYER, frozenset({"Taxpayer"}))
    consent = BiometricConsent(accepted=True, consent_version=CONSENT_VERSION)
    assert code_of(lambda: off.create(taxpayer, consent)) == "face_before_filing_unavailable"
    on = TaxpayerFaceDrafts(drafts)
    examiner = Principal(TAXPAYER, frozenset({"Examiner"}))
    with pytest.raises(CaseError) as raised:
        on.create(examiner, consent)
    assert raised.value.status == 403
    stale = BiometricConsent(accepted=True, consent_version="0")
    assert code_of(lambda: on.create(taxpayer, stale)) == "consent_version_mismatch"
    draft = on.create(taxpayer, consent)
    session = on.start(taxpayer, draft.draft_id)
    face.finish(session.session_id)
    status = on.status(taxpayer, draft.draft_id, session.transaction_ref)
    assert status.status is ProofingStatus.VERIFIED


def test_draft_routes_answer_503_when_the_feature_is_off(client):
    assert (
        client.post(
            "/api/v1/face-drafts", json={"accepted": True, "consent_version": CONSENT_VERSION}
        ).status_code
        == 503
    )
