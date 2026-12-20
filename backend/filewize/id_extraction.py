"""Backend-only identity-document extraction for the Verification capability.

Extraction answers one question: what text did the service read? It does not
establish that a document is genuine, unaltered, or held by the applicant.
Extracted values stay in the restricted ``ExtractedIdValues`` object; the
result exposed to agents carries only field presence, confidence, and codes.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field

from filewize.contracts import Contract
from filewize.documents import validate_content
from filewize.errors import CaseError

EXTRACTOR_VERSION = "id-extraction-v2"
DOCUMENT_INTELLIGENCE_MODEL = "prebuilt-idDocument"
DRIVER_LICENSE_DOC_TYPE = "idDocument.driverLicense"
MIN_FIELD_CONFIDENCE = 0.8
RESULT_TTL = timedelta(hours=24)
RESULT_NAMESPACE = UUID("6f1d6a58-6c3c-4f0e-9d0e-5e0f1b7f2a10")
REQUIRED_FIELDS = ("name", "date_of_birth", "expiry_date", "document_number")
ALL_FIELDS = (*REQUIRED_FIELDS, "address")

ExtractionStatus = Literal["complete", "inconclusive", "unsupported", "unavailable"]


class FieldResult(Contract):
    present: bool
    confidence: float | None = Field(default=None, ge=0, le=1)
    low_confidence: bool = False


class IdExtractionResult(Contract):
    """Agent-safe result: no document bytes and no extracted values."""

    result_id: UUID
    document_id: UUID
    case_id: UUID
    analysis_type: Literal["extraction"] = "extraction"
    status: ExtractionStatus
    document_type_detected: Literal["driver_license", "other", "unknown"]
    fields: dict[str, FieldResult]
    missing_fields: list[str]
    mismatch_codes: list[str]
    reason_codes: list[str]
    review_recommendation: Literal["none_additional", "examiner_review", "assisted_route"]
    # Demo specimen waiver: fields read but under the confidence threshold that were accepted
    # for an allowlisted document. Their low_confidence flag stays true. Empty otherwise.
    waived_fields: list[str] = Field(default_factory=list)
    # OCR success is never proof of authenticity or of applicant ownership.
    authenticity_established: Literal[False] = False
    extractor_version: str
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: AwareDatetime
    expires_at: AwareDatetime


@dataclass(frozen=True)
class ExpectedIdentity:
    """Synthetic taxpayer-case values to compare against; backend-held only."""

    first_name: str
    last_name: str
    date_of_birth: date | None = None
    address: str | None = None
    document_number: str | None = None

    def __repr__(self) -> str:
        return "ExpectedIdentity(<restricted>)"

    def __post_init__(self) -> None:
        if not _tokens(self.first_name) or not _tokens(self.last_name):
            raise ValueError("expected identity needs a first and last name")


def expected_identity_from_filing(filing: dict | None) -> ExpectedIdentity:
    """Build the comparison identity from the filing's confirmed information."""
    confirmed = (filing or {}).get("confirmed_information") or {}
    tokens = [
        token for token in re.split(r"[\W_]+", str(confirmed.get("full_name") or "")) if token
    ]
    if not tokens:
        raise CaseError("extraction_expected_identity_missing", 422)
    expected_dob = confirmed.get("date_of_birth")
    try:
        return ExpectedIdentity(
            first_name=tokens[0],
            last_name=tokens[-1],
            date_of_birth=date.fromisoformat(expected_dob) if expected_dob else None,
            address=confirmed.get("address"),
            document_number=None,
        )
    except ValueError:
        raise CaseError("extraction_expected_identity_missing", 422) from None


@dataclass
class ExtractedIdValues:
    """Restricted extracted values. Never log, queue, or hand to an agent."""

    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    date_of_birth: date | None = None
    expiry_date: date | None = None
    document_number: str | None = None
    address: str | None = None
    confidences: dict[str, float | None] = field(default_factory=dict)

    def __repr__(self) -> str:
        return "ExtractedIdValues(<restricted>)"


class IdAnalyzer(Protocol):
    def analyze(self, content: bytes, content_type: str) -> dict: ...


class IdAnalyzerUnavailable(Exception):
    pass


class DocumentIntelligenceIdAnalyzer:
    """Azure AI Document Intelligence prebuilt ID analyzer.

    Not exercised by automated tests; those use fake analyzers. Using it needs
    the configured endpoint and approved identity-based access.
    """

    def __init__(self, endpoint: str):
        self.endpoint = endpoint

    def analyze(self, content: bytes, content_type: str) -> dict:
        from azure.ai.documentintelligence import DocumentIntelligenceClient
        from azure.core.exceptions import AzureError
        from azure.identity import DefaultAzureCredential

        try:
            with (
                DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
                DocumentIntelligenceClient(
                    self.endpoint, credential, logging_enable=False, retry_total=1
                ) as client,
            ):
                return (
                    client.begin_analyze_document(
                        DOCUMENT_INTELLIGENCE_MODEL,
                        content,
                        content_type=content_type,
                        connection_timeout=10,
                        read_timeout=30,
                    )
                    .result(timeout=180)
                    .as_dict()
                )
        except (AzureError, TimeoutError) as error:
            raise IdAnalyzerUnavailable from error


def _tokens(value: str | None) -> set[str]:
    return {token for token in re.split(r"[\W_]+", (value or "").casefold()) if token}


def _confidence(item: dict) -> float | None:
    """Return a valid 0..1 confidence, or None so malformed values count as low."""
    value = item.get("confidence")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0 <= value <= 1 else None


def _field_text(fields: dict, key: str) -> tuple[str | None, float | None]:
    item = fields.get(key) or {}
    text = item.get("valueString") or item.get("content")
    return (str(text).strip() if text else None), _confidence(item)


def _field_date(fields: dict, key: str) -> tuple[date | None, float | None]:
    item = fields.get(key) or {}
    raw = item.get("valueDate") or item.get("content")
    if not raw:
        return None, _confidence(item)
    raw = str(raw).strip()
    for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, pattern).date(), _confidence(item)
        except ValueError:
            continue
    return None, _confidence(item)


def normalize_driver_license(analysis: dict) -> tuple[str, ExtractedIdValues]:
    """Map a Document Intelligence response to (detected type, restricted values)."""
    documents = analysis.get("documents") or []
    if not documents:
        return "unknown", ExtractedIdValues()
    document = documents[0]
    if document.get("docType") != DRIVER_LICENSE_DOC_TYPE:
        return "other", ExtractedIdValues()
    fields = document.get("fields") or {}
    first, first_conf = _field_text(fields, "FirstName")
    last, last_conf = _field_text(fields, "LastName")
    # A name needs both parts; a missing part counts as a missing field.
    name = f"{first} {last}" if first and last else None
    # Both name parts need a confidence; a missing one makes the whole name low-confidence.
    name_conf = None if first_conf is None or last_conf is None else min(first_conf, last_conf)
    dob, dob_conf = _field_date(fields, "DateOfBirth")
    expiry, expiry_conf = _field_date(fields, "DateOfExpiration")
    number, number_conf = _field_text(fields, "DocumentNumber")
    address, address_conf = _field_text(fields, "Address")
    return "driver_license", ExtractedIdValues(
        name=name,
        first_name=first if name else None,
        last_name=last if name else None,
        date_of_birth=dob,
        expiry_date=expiry,
        document_number=number,
        address=address,
        confidences={
            "name": name_conf,
            "date_of_birth": dob_conf,
            "expiry_date": expiry_conf,
            "document_number": number_conf,
            "address": address_conf,
        },
    )


def _compact(value: str | None) -> str:
    """Casefolded alphanumerics in original order, so reordered digits never match."""
    return re.sub(r"[\W_]+", "", (value or "").casefold())


def _present(values: ExtractedIdValues, name: str) -> bool:
    return getattr(values, name) is not None


def compare_to_case(
    values: ExtractedIdValues, expected: ExpectedIdentity, today: date
) -> list[str]:
    """Return allowlisted mismatch codes; never the values compared."""
    codes: list[str] = []
    if values.name is not None:
        # Position-aware: swapped first/last names must not match. The document's
        # first-name field may carry middle names, so compare as token subsets.
        first_ok = _tokens(expected.first_name) <= _tokens(values.first_name)
        last_ok = _tokens(expected.last_name) <= _tokens(values.last_name)
        if not (first_ok and last_ok):
            codes.append("name_mismatch")
    if (
        values.date_of_birth is not None
        and expected.date_of_birth is not None
        and values.date_of_birth != expected.date_of_birth
    ):
        codes.append("date_of_birth_mismatch")
    if values.address is not None and expected.address:
        if not _tokens(expected.address) <= _tokens(values.address):
            codes.append("address_mismatch")
    if values.document_number is not None and expected.document_number:
        if _compact(values.document_number) != _compact(expected.document_number):
            codes.append("document_number_mismatch")
    if values.expiry_date is not None and values.expiry_date < today:
        codes.append("document_expired")
    return codes


def result_evidence_text(result: IdExtractionResult) -> str:
    """Compact agent-visible summary: statuses and codes only, never extracted values."""
    low = sorted(name for name, item in result.fields.items() if item.low_confidence)
    parts = [
        f"id_extraction status={result.status}",
        f"document_type={result.document_type_detected}",
        f"recommendation={result.review_recommendation}",
        f"missing={','.join(result.missing_fields) or 'none'}",
        f"low_confidence={','.join(low) or 'none'}",
        f"mismatches={','.join(result.mismatch_codes) or 'none'}",
        f"reasons={','.join(result.reason_codes) or 'none'}",
    ]
    if result.waived_fields:
        waived = ",".join(
            f"{name}:{result.fields[name].confidence}" for name in sorted(result.waived_fields)
        )
        parts.append(f"demo_specimen_waiver={waived}")
    parts.append("authenticity_established=false")
    return "; ".join(parts)


def result_id_for(
    case_id: UUID,
    document_id: UUID,
    content_sha256: str,
    case_input_version: str,
    specimen_waiver: bool = False,
) -> UUID:
    # A waived reading is a different result from an un-waived one for the same bytes.
    suffix = ":specimen-waiver" if specimen_waiver else ""
    return uuid5(
        RESULT_NAMESPACE,
        f"{case_id}:{document_id}:{content_sha256}:{case_input_version}:{EXTRACTOR_VERSION}"
        f":{MIN_FIELD_CONFIDENCE}{suffix}",
    )


def extract_id_document(
    *,
    content: bytes,
    content_type: str,
    document_id: UUID,
    case_id: UUID,
    analyzer: IdAnalyzer,
    expected: ExpectedIdentity,
    case_input_version: str,
    now: datetime | None = None,
    specimen_waiver_sha256: frozenset[str] = frozenset(),
) -> tuple[IdExtractionResult, ExtractedIdValues | None]:
    """Run extraction and return (agent-safe result, restricted values).

    Fails closed: malformed input raises ``CaseError``; analyzer failure yields
    an ``unavailable`` result that routes to assisted/examiner handling rather
    than being treated as a fraud finding. ``case_input_version`` is an opaque
    revision of the case data compared against (not the data itself), so a
    changed case produces a new ``result_id``. ``specimen_waiver_sha256`` is the
    demo allowlist: only a matching upload has its under-threshold readings waived.
    """
    validate_content(content, content_type)
    now = now or datetime.now(UTC)
    digest = hashlib.sha256(content).hexdigest()
    waiver = digest in specimen_waiver_sha256
    result_id = result_id_for(case_id, document_id, digest, case_input_version, waiver)

    def build(status, detected, fields, missing, mismatches, reasons, recommendation, waived=()):
        return IdExtractionResult(
            result_id=result_id,
            document_id=document_id,
            case_id=case_id,
            status=status,
            document_type_detected=detected,
            fields=fields,
            missing_fields=missing,
            mismatch_codes=mismatches,
            reason_codes=reasons,
            review_recommendation=recommendation,
            waived_fields=list(waived),
            extractor_version=EXTRACTOR_VERSION,
            input_sha256=digest,
            created_at=now,
            expires_at=now + RESULT_TTL,
        )

    empty = {name: FieldResult(present=False) for name in ALL_FIELDS}
    try:
        analysis = analyzer.analyze(content, content_type)
        detected, values = normalize_driver_license(analysis)
    except Exception:  # noqa: BLE001 - never surface provider internals or raw output
        return (
            build(
                "unavailable",
                "unknown",
                empty,
                list(ALL_FIELDS),
                [],
                ["extraction_unavailable"],
                "assisted_route",
            ),
            None,
        )

    if detected != "driver_license":
        reason = (
            "document_type_not_detected" if detected == "unknown" else "document_type_unsupported"
        )
        return (
            build(
                "unsupported", detected, empty, list(ALL_FIELDS), [], [reason], "examiner_review"
            ),
            None,
        )

    fields: dict[str, FieldResult] = {}
    low_confidence: list[str] = []
    waived: list[str] = []
    for name in ALL_FIELDS:
        confidence = values.confidences.get(name)
        present = _present(values, name)
        low = present and (confidence is None or confidence < MIN_FIELD_CONFIDENCE)
        fields[name] = FieldResult(present=present, confidence=confidence, low_confidence=low)
        if low and waiver:
            waived.append(name)
        elif low and name in REQUIRED_FIELDS:
            low_confidence.append(name)
    missing = [name for name in ALL_FIELDS if not fields[name].present]
    mismatches = compare_to_case(values, expected, now.date())

    reasons: list[str] = []
    reasons += [f"{name}_missing" for name in missing if name in REQUIRED_FIELDS]
    reasons += [f"{name}_low_confidence" for name in low_confidence]
    if "address" in missing:
        reasons.append("address_missing")
    if waived:
        reasons.append("demo_specimen_waiver")
    # A value that was read but not compared is unverified, not consistent.
    not_compared: list[str] = []
    if values.date_of_birth is not None and expected.date_of_birth is None:
        not_compared.append("date_of_birth_not_compared")
    if values.document_number is not None and not expected.document_number:
        not_compared.append("document_number_not_compared")
    if values.address is not None and not expected.address:
        not_compared.append("address_not_compared")
    reasons += not_compared
    # Optional address can't block completion, but a doubtful reading needs a human.
    address_doubtful = fields["address"].low_confidence and "address" not in waived
    if address_doubtful:
        reasons.append("address_low_confidence")
    required_gap = any(name in REQUIRED_FIELDS for name in missing) or low_confidence
    if required_gap:
        status: ExtractionStatus = "inconclusive"
    else:
        status = "complete"
    needs_review = (
        bool(mismatches)
        or status != "complete"
        or address_doubtful
        or "document_number_not_compared" in not_compared
        or "date_of_birth_not_compared" in not_compared
    )
    return (
        build(
            status,
            "driver_license",
            fields,
            missing,
            mismatches,
            reasons,
            "examiner_review" if needs_review else "none_additional",
            waived,
        ),
        values,
    )
