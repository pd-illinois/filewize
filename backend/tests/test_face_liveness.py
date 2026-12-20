import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.face_liveness import (
    AzureFaceLivenessProvider,
    AzureFaceRestClient,
    FaceLivenessClient,
    FaceServiceError,
    FaceSession,
    decide_session,
    provider_diagnostic_codes,
)
from filewize.identity_proofing import (
    AssuranceLevel,
    IdentityProofingService,
    ProofingStatus,
)

ACTOR = "verification-backend"
SESSION_ID = "b12e033e-bda7-4b83-a211-e721c661f30e"
ENDPOINT = "https://filewize-faceinst.cognitiveservices.azure.com/"
DEMO = AssuranceLevel.LIVENESS_MATCH_DEMO


def attempt(attempt_id=1, decision="realface", identical=True, confidence=0.9, **extra):
    result = {"livenessDecision": decision}
    if identical is not None:
        result["verifyResult"] = {"isIdentical": identical, "matchConfidence": confidence}
    return {"attemptId": attempt_id, "attemptStatus": "Succeeded", "result": result, **extra}


def session_body(*attempts, status="Succeeded"):
    return {"sessionId": SESSION_ID, "status": status, "results": {"attempts": list(attempts)}}


class FakeFace(FaceLivenessClient):
    def __init__(self, body=None, error=None):
        self.body = body or session_body(status="NotStarted")
        self.error = error
        self.created = []
        self.deleted = []

    def create_session(self, **kwargs):
        if self.error:
            raise self.error
        self.created.append(kwargs)
        return FaceSession(SESSION_ID, "browser-token")

    def get_session(self, session_id):
        if self.error:
            raise self.error
        return self.body

    def delete_session(self, session_id):
        self.deleted.append(session_id)


def build(face, *, consent=True, image=b"synthetic-reference", now=None):
    now = now or datetime(2026, 12, 11, 12, tzinfo=UTC)
    provider = AzureFaceLivenessProvider(
        face,
        reference_image=lambda _case: image,
        consent_recorded=lambda _case: consent,
        clock=lambda: now,
    )
    service = IdentityProofingService(provider, clock=lambda: now)
    return provider, service


def start(service, assurance=DEMO):
    return service.start_identity_verification(
        uuid4(), required_assurance=assurance, idempotency_key="face-key-0001", actor=ACTOR
    )


def test_real_face_that_matches_is_verified_as_demo_assurance_only():
    face = FakeFace()
    provider, service = build(face)
    started = start(service)
    assert started.status is ProofingStatus.PENDING and started.simulation is True
    assert provider.session_handoff(started.transaction_ref).auth_token == "browser-token"

    face.body = session_body(attempt())
    done = service.get_identity_verification_status(started.transaction_ref, actor=ACTOR)
    assert done.status is ProofingStatus.VERIFIED
    assert done.achieved_assurance is DEMO
    assert done.return_challenge_satisfied is False
    assert face.deleted == [SESSION_ID]
    assert "browser-token" not in done.model_dump_json()


def test_demo_assurance_never_satisfies_ial2():
    face = FakeFace(session_body(attempt()))
    _, service = build(face)
    started = start(service, AssuranceLevel.IAL2)
    done = service.get_identity_verification_status(started.transaction_ref, actor=ACTOR)
    assert done.status is ProofingStatus.REVIEW_REQUIRED
    assert "assertion_assurance_met_failed" in done.reason_codes


@pytest.mark.parametrize(
    ("body", "status", "reason"),
    [
        (
            session_body(attempt(decision="spoofface", identical=None)),
            "failed",
            "liveness_spoof_suspected",
        ),
        (
            session_body(attempt(1, "spoofface", None), attempt(2)),
            "failed",
            "liveness_spoof_suspected",
        ),
        (session_body(attempt(identical=False, confidence=0.1)), "failed", "face_match_failed"),
        (session_body(attempt(identical=True, confidence=0.2)), "failed", "face_match_failed"),
        (session_body(attempt(decision="uncertain")), "review_required", "liveness_uncertain"),
        (session_body(attempt(identical=None)), "review_required", "face_match_missing"),
        (session_body(attempt(confidence="high")), "review_required", "face_match_missing"),
        (session_body(attempt(decision="maybe")), "review_required", "face_result_unparseable"),
        (session_body(), "review_required", "face_result_missing"),
        ({"status": "Succeeded", "results": "bad"}, "review_required", "face_result_missing"),
        (session_body(status="Canceled"), "review_required", "face_session_canceled"),
        (
            session_body(
                {
                    "attemptId": 1,
                    "attemptStatus": "Failed",
                    "error": {"code": "FaceWithMaskDetected"},
                },
                status="Failed",
            ),
            "review_required",
            "face_attempt_failed_facewithmaskdetected",
        ),
    ],
)
def test_inconclusive_or_negative_results_never_verify(body, status, reason):
    assert decide_session(body) == (status, reason)


def test_pending_states_and_retry_within_session():
    assert decide_session(session_body(status="NotStarted"))[0] == "pending"
    assert decide_session(session_body(status="Running"))[0] == "pending"
    failed_first = session_body(
        {"attemptId": 1, "attemptStatus": "Failed", "error": {"code": "FaceWithMaskDetected"}},
        status="Running",
    )
    assert decide_session(failed_first)[0] == "pending"


def test_provider_diagnostics_are_allowlisted_and_exclude_sensitive_fields():
    body = session_body(
        attempt(decision="spoofface", identical=None, error={"code": "FaceWithMaskDetected"}),
        attempt(decision="secret-token", identical=None),
    )
    body.update({"modelVersion": "2024-11-15", "authToken": "secret-token"})
    body["results"]["verifyReferences"] = [
        {"qualityForRecognition": "high", "image": "secret-image"},
        {"qualityForRecognition": "secret-token"},
    ]
    body["results"]["biometricTemplate"] = "secret-template"
    assert provider_diagnostic_codes(body) == [
        ["model_2024_11_15", "reference_quality_high"],
        [
            "attempt_index_1",
            "attempt_status_succeeded",
            "liveness_spoofface",
            "provider_error_face_with_mask_detected",
        ],
        ["attempt_index_2", "attempt_status_succeeded", "liveness_unknown"],
    ]
    assert "secret" not in str(provider_diagnostic_codes(body))


def test_provider_diagnostics_handle_malformed_values_and_bound_attempts():
    assert provider_diagnostic_codes({"modelVersion": [], "results": "bad"}) == [
        ["model_missing", "reference_quality_unavailable"],
        ["attempts_unavailable"],
    ]
    rows = provider_diagnostic_codes(
        {"results": {"verifyReferences": [{"qualityForRecognition": []}], "attempts": [None] * 17}}
    )
    assert len(rows) == 18
    assert rows[1] == ["attempt_index_1", "attempt_invalid"]
    assert rows[-1] == ["attempts_truncated"]


def test_spoof_closes_transaction_and_deletes_session():
    face = FakeFace(session_body(attempt(decision="spoofface", identical=None)))
    _, service = build(face)
    started = start(service)
    done = service.get_identity_verification_status(started.transaction_ref, actor=ACTOR)
    assert done.status is ProofingStatus.FAILED
    assert done.reason_codes == ["liveness_spoof_suspected"]
    assert face.deleted == [SESSION_ID]


def test_missing_consent_or_reference_is_unavailable_and_creates_no_session():
    face = FakeFace()
    _, service = build(face, consent=False)
    assert start(service).reason_codes == ["biometric_consent_missing"]
    _, service = build(face, image=None)
    result = start(service)
    assert result.status is ProofingStatus.UNAVAILABLE
    assert result.reason_codes == ["reference_image_unavailable"]
    assert face.created == []


def test_face_outage_is_unavailable_not_fraud():
    face = FakeFace(error=FaceServiceError(reason_code="face_access_denied"))
    _, service = build(face)
    result = start(service)
    assert result.status is ProofingStatus.UNAVAILABLE
    assert result.reason_codes == ["face_access_denied"]

    face = FakeFace()
    _, service = build(face)
    started = start(service)
    face.error = FaceServiceError(reason_code="face_service_unavailable")
    again = service.get_identity_verification_status(started.transaction_ref, actor=ACTOR)
    assert again.status is ProofingStatus.UNAVAILABLE
    face.error = None
    assert (
        service.get_identity_verification_status(started.transaction_ref, actor=ACTOR).status
        is ProofingStatus.PENDING
    )


def test_session_ttl_is_clamped_and_case_id_is_not_sent():
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    face = FakeFace()
    _, service = build(face, now=now)
    started = start(service)
    sent = face.created[0]
    assert sent["ttl_seconds"] == 600
    assert sent["reference_image"] == b"synthetic-reference"
    assert str(started.case_id) not in json.dumps({k: str(v) for k, v in sent.items()})


def test_browser_credentials_are_single_use_and_cancel_deletes_session():
    face = FakeFace()
    provider, service = build(face)
    started = start(service)
    provider.session_handoff(started.transaction_ref)
    with pytest.raises(FaceServiceError):
        provider.session_handoff(started.transaction_ref)
    cancelled = service.cancel_identity_verification(started.transaction_ref, actor=ACTOR)
    assert cancelled.status is ProofingStatus.CANCELLED
    assert face.deleted == [SESSION_ID]


def test_expired_transaction_deletes_face_session():
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    clock = {"now": now}
    face = FakeFace()
    provider = AzureFaceLivenessProvider(
        face,
        reference_image=lambda _c: b"x",
        consent_recorded=lambda _c: True,
        clock=lambda: clock["now"],
    )
    service = IdentityProofingService(provider, clock=lambda: clock["now"])
    started = start(service)
    clock["now"] += timedelta(minutes=31)
    assert (
        service.get_identity_verification_status(started.transaction_ref, actor=ACTOR).status
        is ProofingStatus.EXPIRED
    )
    assert face.deleted == [SESSION_ID]


class Recorder:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = body if body is not None else {"sessionId": SESSION_ID, "authToken": "tok"}
        self.calls = []

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url, headers, payload))
        return self.status, json.dumps(self.body).encode()


def rest(transport):
    return AzureFaceRestClient(ENDPOINT, token_provider=lambda: "entra-token", transport=transport)


def test_rest_client_builds_multipart_request_with_bearer_auth():
    transport = Recorder()
    session = rest(transport).create_session(
        reference_image=b"IMG", device_correlation_id="dev-1", ttl_seconds=600, mode="PassiveActive"
    )
    method, url, headers, payload = transport.calls[0]
    assert (method, session.session_id) == ("POST", SESSION_ID)
    assert url == (
        "https://filewize-faceinst.cognitiveservices.azure.com"
        "/face/v1.2/detectLivenessWithVerify-sessions"
    )
    assert headers["Authorization"] == "Bearer entra-token"
    assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="livenessOperationMode"\r\n\r\nPassiveActive' in payload
    assert b'name="enableSessionImage"\r\n\r\nfalse' in payload
    assert b'filename="reference.jpg"' in payload and b"IMG" in payload


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (403, "face_access_denied"),
        (401, "face_access_denied"),
        (404, "face_session_not_found"),
        (429, "face_service_unavailable"),
        (503, "face_service_unavailable"),
        (400, "face_request_rejected"),
    ],
)
def test_rest_client_maps_http_errors(status, reason):
    with pytest.raises(FaceServiceError) as caught:
        rest(Recorder(status)).get_session(SESSION_ID)
    assert caught.value.reason_code == reason


def test_rest_client_rejects_bad_responses_endpoints_and_session_ids():
    with pytest.raises(FaceServiceError) as caught:
        rest(Recorder(body={"sessionId": "not-a-uuid", "authToken": "t"})).create_session(
            reference_image=b"x", device_correlation_id="d", ttl_seconds=60, mode="Passive"
        )
    assert caught.value.reason_code == "face_response_invalid"
    with pytest.raises(FaceServiceError):
        rest(Recorder(body=["x"])).get_session(SESSION_ID)
    with pytest.raises(FaceServiceError):
        rest(Recorder()).get_session("../../etc")
    for bad in ("http://x.cognitiveservices.azure.com", "https://evil.example.com"):
        with pytest.raises(ValueError):
            AzureFaceRestClient(bad)


def test_token_failure_is_unavailable():
    def boom():
        raise RuntimeError("no credential")

    client = AzureFaceRestClient(ENDPOINT, token_provider=boom, transport=Recorder())
    with pytest.raises(FaceServiceError) as caught:
        client.get_session(SESSION_ID)
    assert caught.value.reason_code == "face_auth_unavailable"
