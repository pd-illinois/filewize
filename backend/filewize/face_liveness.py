"""Azure Face liveness-with-verify adapter for the identity-proofing step (demo only).

What this establishes: a live person was present at the camera (not a printout or a
screen replay, as classified by Azure Face) and that face matched a reference
photo. It is NOT NIST IAL2, it is not a government ID check, and it never says the
applicant owns a real identity. Results carry ``simulation=True`` and the
``liveness_match_demo`` assurance label, which ranks below IAL2.

Trust model: Azure Face does not issue a signed assertion. The decision is read
server-to-server over TLS with Entra auth, and this adapter then signs its own
assertion so the Phase 5 service applies the same issuer/audience/nonce/transaction/
expiry checks as for any provider. The signature proves the assertion came from this
adapter, not from Microsoft. The browser SDK never reports the decision to us.

Fail-closed rules: anything missing, malformed, or inconclusive is never a pass. A
single ``spoofface`` classification in any attempt ends the transaction, so an
applicant cannot retry a printout until it passes. Failure or outage is a
pending/assisted/examiner route, never a fraud finding.

Privacy: the reference photo is supplied by an injected loader, sent only to the Face
service, and never stored, logged, or returned. The Face session is deleted once a
terminal result is read.
"""

import json
import re
import secrets
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from filewize.identity_proofing import (
    AssuranceLevel,
    HmacAssertionVerifier,
    ProviderPoll,
    ProviderStartRequest,
    ProviderUnavailable,
)

FACE_API_VERSION = "v1.2"
FACE_SCOPE = "https://cognitiveservices.azure.com/.default"
FACE_HOST_SUFFIX = ".cognitiveservices.azure.com"
MIN_SESSION_TTL_SECONDS = 60
MAX_SESSION_TTL_SECONDS = 600
DEFAULT_MIN_MATCH_CONFIDENCE = 0.5
ASSERTION_LIFETIME_SECONDS = 300
_SESSION_ID = re.compile(r"^[0-9a-fA-F-]{36}$")
_ERROR_CODE = re.compile(r"^[A-Za-z]{1,64}$")

LivenessMode = Literal["Passive", "PassiveActive"]


class FaceServiceError(ProviderUnavailable):
    """The Face service refused, failed, or could not be reached."""


@dataclass(frozen=True)
class FaceSession:
    session_id: str
    auth_token: str = field(repr=False)


class FaceLivenessClient:
    """Protocol-style base for the Face REST surface the adapter needs."""

    def create_session(
        self,
        *,
        reference_image: bytes,
        device_correlation_id: str,
        ttl_seconds: int,
        mode: LivenessMode,
    ) -> FaceSession:
        raise NotImplementedError

    def get_session(self, session_id: str) -> dict:
        raise NotImplementedError

    def delete_session(self, session_id: str) -> None:
        raise NotImplementedError


Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


def _urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise FaceServiceError(reason_code="face_service_unavailable") from error


def _default_token_provider() -> str:
    from azure.identity import DefaultAzureCredential

    with DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential:
        return credential.get_token(FACE_SCOPE).token


class AzureFaceRestClient(FaceLivenessClient):
    """Face liveness-with-verify over REST with Entra (bearer) auth.

    Not exercised against the real service by automated tests. Using it needs the
    subscription's Face Limited Access approval and a data-plane role on the resource.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        token_provider: Callable[[], str] | None = None,
        transport: Transport | None = None,
        min_match_confidence: float | None = None,
    ):
        parsed = urlparse(endpoint)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host.endswith(FACE_HOST_SUFFIX):
            raise ValueError("endpoint must be an https *.cognitiveservices.azure.com URL")
        self._base = f"https://{host}/face/{FACE_API_VERSION}/detectLivenessWithVerify-sessions"
        self._token = token_provider or _default_token_provider
        self._transport = transport or _urllib_transport
        self._min_match = min_match_confidence

    def create_session(
        self,
        *,
        reference_image: bytes,
        device_correlation_id: str,
        ttl_seconds: int,
        mode: LivenessMode,
    ) -> FaceSession:
        boundary = secrets.token_hex(16)
        fields = {
            "livenessOperationMode": mode,
            "deviceCorrelationId": device_correlation_id,
            "authTokenTimeToLiveInSeconds": str(ttl_seconds),
            "enableSessionImage": "false",
        }
        if self._min_match is not None:
            fields["verifyConfidenceThreshold"] = str(self._min_match)
        parts = [
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode()
            for name, value in fields.items()
        ]
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="verifyImage"; '
                'filename="reference.jpg"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + reference_image
            + f"\r\n--{boundary}--\r\n".encode()
        )
        body = self._call(
            "POST",
            self._base,
            body=b"".join(parts),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        session_id, token = body.get("sessionId"), body.get("authToken")
        if not (isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id)):
            raise FaceServiceError(reason_code="face_response_invalid")
        if not isinstance(token, str) or not token:
            raise FaceServiceError(reason_code="face_response_invalid")
        return FaceSession(session_id, token)

    def get_session(self, session_id: str) -> dict:
        return self._call("GET", self._session_url(session_id))

    def delete_session(self, session_id: str) -> None:
        self._call("DELETE", self._session_url(session_id), expect_json=False)

    def _session_url(self, session_id: str) -> str:
        if not _SESSION_ID.fullmatch(session_id):
            raise FaceServiceError(reason_code="face_response_invalid")
        return f"{self._base}/{session_id}"

    def _call(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        expect_json: bool = True,
    ) -> dict:
        try:
            headers = {"Authorization": f"Bearer {self._token()}"}
        except Exception as error:
            raise FaceServiceError(reason_code="face_auth_unavailable") from error
        if content_type:
            headers["Content-Type"] = content_type
        status, payload = self._transport(method, url, headers, body)
        if status in (401, 403):
            # 403 also covers a subscription without Limited Access approval.
            raise FaceServiceError(reason_code="face_access_denied")
        if status == 404:
            raise FaceServiceError(reason_code="face_session_not_found")
        if status == 429 or status >= 500:
            raise FaceServiceError(reason_code="face_service_unavailable")
        if not 200 <= status < 300:
            raise FaceServiceError(reason_code="face_request_rejected")
        if not expect_json:
            return {}
        try:
            parsed = json.loads(payload)
        except ValueError as error:
            raise FaceServiceError(reason_code="face_response_invalid") from error
        if not isinstance(parsed, dict):
            raise FaceServiceError(reason_code="face_response_invalid")
        return parsed


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def provider_diagnostic_codes(session: dict) -> list[list[str]]:
    """Project provider data to bounded, allowlisted codes for the protected face audit."""
    results = session.get("results")
    results = results if isinstance(results, dict) else {}
    models = {"2024-11-15": "2024_11_15", "2025-05-20": "2025_05_20"}
    model = session.get("modelVersion")
    codes = [f"model_{models.get(model, 'other')}" if isinstance(model, str) else "model_missing"]
    references = results.get("verifyReferences")
    references = references if isinstance(references, list) else []
    qualities = {
        reference.get("qualityForRecognition")
        for reference in references[:16]
        if isinstance(reference, dict)
        and reference.get("qualityForRecognition") in ("low", "medium", "high")
    }
    codes.extend(f"reference_quality_{quality}" for quality in sorted(qualities))
    if not qualities:
        codes.append("reference_quality_unavailable")
    rows = [codes]
    attempts = results.get("attempts")
    if not isinstance(attempts, list):
        return [*rows, ["attempts_unavailable"]]
    states = {
        "NotStarted": "not_started",
        "Running": "running",
        "Succeeded": "succeeded",
        "Failed": "failed",
        "Canceled": "canceled",
    }
    decisions = {"realface", "spoofface", "uncertain"}
    error_codes = {"FaceWithMaskDetected": "face_with_mask_detected"}
    for index, attempt in enumerate(attempts[:16], start=1):
        if not isinstance(attempt, dict):
            rows.append([f"attempt_index_{index}", "attempt_invalid"])
            continue
        state = attempt.get("attemptStatus")
        state_code = states.get(state, "unknown") if isinstance(state, str) else "unknown"
        result = attempt.get("result")
        decision = result.get("livenessDecision") if isinstance(result, dict) else None
        decision_code = (
            decision if isinstance(decision, str) and decision in decisions else "unknown"
        )
        attempt_codes = [
            f"attempt_index_{index}",
            f"attempt_status_{state_code}",
            f"liveness_{decision_code}",
        ]
        error = attempt.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if code is not None:
            mapped = error_codes.get(code, "other") if isinstance(code, str) else "other"
            attempt_codes.append(f"provider_error_{mapped}")
        rows.append(attempt_codes)
    if len(attempts) > 16:
        rows.append(["attempts_truncated"])
    return rows


def decide_session(
    session: dict, *, min_match_confidence: float = DEFAULT_MIN_MATCH_CONFIDENCE
) -> tuple[Literal["pending", "verified", "failed", "review_required"], str | None]:
    """Map a Face session to a decision. Only a real face that matches can verify."""
    status = session.get("status")
    results = session.get("results")
    raw = results.get("attempts") if isinstance(results, dict) else None
    attempts = [
        a
        for a in (raw if isinstance(raw, list) else [])
        if isinstance(a, dict) and isinstance(a.get("attemptId"), int)
    ]

    def decision_of(attempt: dict) -> str | None:
        result = attempt.get("result")
        value = result.get("livenessDecision") if isinstance(result, dict) else None
        return value if isinstance(value, str) else None

    # Any spoof classification is final, even if a later attempt looks real.
    if any(decision_of(a) == "spoofface" for a in attempts):
        return "failed", "liveness_spoof_suspected"
    if status == "Canceled":
        return "review_required", "face_session_canceled"

    latest = max(attempts, key=lambda a: a["attemptId"], default=None)
    if latest is None:
        if status in ("NotStarted", "Running"):
            return "pending", None
        if status == "Failed":
            return "review_required", "face_session_failed"
        return "review_required", "face_result_missing"

    attempt_status = latest.get("attemptStatus")
    if attempt_status in ("NotStarted", "Running"):
        return "pending", None
    if attempt_status == "Failed":
        if status in ("NotStarted", "Running"):
            return "pending", None  # the applicant may retry within the session
        error = latest.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        suffix = (
            code.lower() if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else "unknown"
        )
        return "review_required", f"face_attempt_failed_{suffix}"
    if attempt_status != "Succeeded":
        return "review_required", "face_result_unparseable"

    liveness = decision_of(latest)
    if liveness == "uncertain":
        return "review_required", "liveness_uncertain"
    if liveness != "realface":
        return "review_required", "face_result_unparseable"
    verify = latest["result"].get("verifyResult")
    if not isinstance(verify, dict) or not isinstance(verify.get("isIdentical"), bool):
        return "review_required", "face_match_missing"
    confidence = verify.get("matchConfidence")
    if not _is_number(confidence) or not 0 <= confidence <= 1:
        return "review_required", "face_match_missing"
    if verify["isIdentical"] is not True or confidence < min_match_confidence:
        return "failed", "face_match_failed"
    return "verified", None


class AzureFaceLivenessProvider:
    """Demo identity provider backed by Azure Face liveness-with-verify."""

    name = "azure-face-liveness-demo"
    version = f"face-{FACE_API_VERSION}-liveness-verify"
    issuer = "https://filewize.invalid/face-liveness-adapter"
    audience = "filewize-verification"
    simulation = True

    def __init__(
        self,
        client: FaceLivenessClient,
        *,
        reference_image: Callable[[UUID], bytes | None],
        consent_recorded: Callable[[UUID], bool],
        key: bytes | None = None,
        mode: LivenessMode = "PassiveActive",
        min_match_confidence: float = DEFAULT_MIN_MATCH_CONFIDENCE,
        clock: Callable[[], datetime] | None = None,
    ):
        self._client = client
        self._reference_image = reference_image
        self._consent_recorded = consent_recorded
        self.verifier = HmacAssertionVerifier(key or secrets.token_bytes(32))
        self._mode = mode
        self._min_match = min_match_confidence
        self._clock = clock or (lambda: datetime.now(UTC))
        self._open: dict[str, dict] = {}

    def start(self, request: ProviderStartRequest) -> None:
        if not self._consent_recorded(request.case_id):
            raise ProviderUnavailable(reason_code="biometric_consent_missing")
        image = self._reference_image(request.case_id)
        if not image:
            raise ProviderUnavailable(reason_code="reference_image_unavailable")
        remaining = int((request.expires_at - self._clock()).total_seconds())
        ttl = max(MIN_SESSION_TTL_SECONDS, min(MAX_SESSION_TTL_SECONDS, remaining))
        # The case id is internal and stays out of the Face request.
        session = self._client.create_session(
            reference_image=image,
            device_correlation_id=str(UUID(bytes=secrets.token_bytes(16), version=4)),
            ttl_seconds=ttl,
            mode=self._mode,
        )
        self._open[request.transaction_ref] = {"request": request, "session": session}

    def session_handoff(self, transaction_ref: str) -> FaceSession:
        """One-time browser session credentials for the portal backend. Never for agents."""
        entry = self._open.get(transaction_ref)
        if entry is None or entry.get("handed_off"):
            raise FaceServiceError(reason_code="face_session_not_found")
        entry["handed_off"] = True
        return entry["session"]

    def poll(self, transaction_ref: str) -> ProviderPoll:
        entry = self._open.get(transaction_ref)
        if entry is None:
            raise ProviderUnavailable("unknown transaction")
        session: FaceSession = entry["session"]
        result = self._client.get_session(session.session_id)
        decision, reason = decide_session(result, min_match_confidence=self._min_match)
        if decision == "pending":
            return ProviderPoll("pending")
        self._finish(transaction_ref)
        if decision == "verified":
            return ProviderPoll("verified", assertion=self._issue(entry["request"]))
        return ProviderPoll(decision, reason_code=reason)

    def cancel(self, transaction_ref: str) -> None:
        self._finish(transaction_ref)

    def _finish(self, transaction_ref: str) -> None:
        entry = self._open.pop(transaction_ref, None)
        if entry is None:
            return
        try:
            self._client.delete_session(entry["session"].session_id)
        except Exception:
            pass  # the session is short-lived and holds no stored session image

    def _issue(self, request: ProviderStartRequest) -> str:
        now = int(self._clock().timestamp())
        return self.verifier.sign(
            {
                "iss": self.issuer,
                "aud": self.audience,
                "iat": now,
                "exp": now + ASSERTION_LIFETIME_SECONDS,
                "nonce": request.nonce,
                "txn": request.transaction_ref,
                "ial": AssuranceLevel.LIVENESS_MATCH_DEMO.value,
            }
        )
