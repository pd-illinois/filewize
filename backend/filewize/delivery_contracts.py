from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime

from filewize.contracts import (
    ClaimInformation,
    Contract,
    DocumentType,
    DraftClaimInformation,
    InputVersions,
)

DeliveryStatus = Literal["queued", "accepted", "started", "blocked", "retrying", "completed"]
DeliveryReason = Literal[
    "awaiting_hired_dispatch",
    "hired_route_unverified",
    "agent_acknowledged",
    "lease_acquired",
    "transport_unavailable",
    "dispatch_expired",
    "lease_expired",
    "acknowledgment_expired",
    "dispatch_attempts_exhausted",
    "stale_inputs",
    "task_context_conflict",
    "evidence_not_admitted",
    "document_observations_unavailable",
    "provider_unavailable",
    "report_recorded",
    "incomplete_report_recorded",
]


class DeliveryEvent(Contract):
    sequence: int
    event_id: UUID
    status: DeliveryStatus
    reason: DeliveryReason
    occurred_at: AwareDatetime
    executor_id: UUID | None
    invocation_hash: str | None


class AgentWork(Contract):
    work_id: UUID
    role: Literal["FraudScoring", "Verification"]
    record_version: int
    inputs: InputVersions
    input_digest: str
    initiating_actor_id: UUID
    examiner_id: UUID
    executor_id: UUID | None
    status: DeliveryStatus
    reason: DeliveryReason
    queued_at: AwareDatetime
    accepted_at: AwareDatetime | None
    started_at: AwareDatetime | None
    lease_expires_at: AwareDatetime | None
    completed_at: AwareDatetime | None
    expires_at: AwareDatetime
    published_at: AwareDatetime | None
    next_attempt_at: AwareDatetime | None
    attempts: int
    task_id: UUID | None
    current: bool
    events: list[DeliveryEvent]


class AgentWorkList(Contract):
    schema_version: Literal["1"] = "1"
    case_id: UUID
    record_version: int
    inputs: InputVersions
    dispatch_gate: Literal["hired_route_unverified"] = "hired_route_unverified"
    work: list[AgentWork]


class InputDocument(Contract):
    document_id: UUID
    document_type: DocumentType
    content_type: str
    content_sha256: str
    size_bytes: int
    uploaded_at: AwareDatetime
    tax_year: int | None = None
    page_count: int | None = None
    scan_status: Literal["not_scanned", "clean", "rejected"] = "not_scanned"
    admitted: bool
    admission_expires_at: AwareDatetime | None = None


class RetainedReviewSummary(Contract):
    review_id: UUID
    document_ids: list[UUID]
    information: DraftClaimInformation
    sources: dict[str, str]
    warning_count: int
    provenance: Literal["persisted_pre_submission_review_summary"] = (
        "persisted_pre_submission_review_summary"
    )
    field_confidences: None = None
    page_citations: None = None
    provider_version: None = None
    observed_at: None = None


class AgentClaimInput(Contract):
    schema_version: Literal["1"] = "1"
    work_id: UUID
    case_id: UUID
    tenant_id: UUID
    role: Literal["FraudScoring", "Verification"]
    record_version: int
    inputs: InputVersions
    input_digest: str
    initiating_actor_id: UUID
    examiner_id: UUID
    submission_reference: str
    submitted_at: AwareDatetime
    confirmed_information: ClaimInformation | None
    information_provenance: Literal["taxpayer_confirmed_declaration"] = (
        "taxpayer_confirmed_declaration"
    )
    documents: list[InputDocument]
    retained_review_summary: RetainedReviewSummary | None = None
    document_observations: tuple[()] = ()
    gaps: list[str]
