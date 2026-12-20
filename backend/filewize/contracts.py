from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ErrorDetail(Contract):
    code: str


class ErrorResponse(Contract):
    error: ErrorDetail


class CaseState(StrEnum):
    SUBMITTED = "Submitted"
    ASSESSING = "Assessing"
    AWAITING_TAXPAYER = "AwaitingTaxpayer"
    NEEDS_EXAMINER = "NeedsExaminerReview"
    DECISION_RECORDED = "DecisionRecorded"
    EXECUTION_PENDING = "ExecutionPending"
    HOLD_RELEASED = "HoldReleased"
    HELD = "Held"


class AgentRole(StrEnum):
    FRAUD = "FraudScoring"
    VERIFICATION = "Verification"
    EXAMINER_ASSISTANT = "ExaminerAssistant"
    HELP = "TaxpayerHelp"


class AgentDispatchRequest(Contract):
    schema_version: Literal["1"] = "1"
    agent_role: AgentRole
    expected_record_version: int = Field(ge=1)


class AgentDispatchReference(Contract):
    schema_version: Literal["1"] = "1"
    invocation_id: UUID
    dispatch_id: UUID
    delivery: Literal["pending"] = "pending"


class InputVersions(Contract):
    filing: int = Field(ge=1)
    evidence: int = Field(ge=1)
    proofing_requirement: int = Field(ge=1)
    policy: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")


class DocumentType(StrEnum):
    W2 = "w2"
    PA40 = "pa40"
    DRIVER_LICENSE = "driver_license"


class UploadedDocument(Contract):
    document_id: UUID
    document_type: DocumentType
    content_type: Literal["application/pdf", "image/png", "image/jpeg"]
    size_bytes: int
    scan_status: Literal["not_scanned"] = "not_scanned"
    synthetic: Literal[True] = True


class DraftClaimInformation(Contract):
    full_name: str | None = None
    address: str | None = None
    total_income_cents: int | None = None
    state_refund_cents: int | None = None
    tax_year: int | None = None
    date_of_birth: date | None = None


class ClaimInformation(Contract):
    full_name: str = Field(min_length=2, max_length=160, pattern=r"\S")
    address: str = Field(min_length=5, max_length=500, pattern=r"\S")
    total_income_cents: int = Field(ge=0, le=100000000000)
    state_refund_cents: int = Field(ge=0, le=100000000)
    tax_year: int = Field(ge=2020, le=2030)
    # Reference value for the ID-document DOB comparison. Synthetic only; never
    # forwarded to agents (see agent_delivery.agent_claim_input).
    date_of_birth: date | None = None

    @field_validator("date_of_birth")
    @classmethod
    def plausible_date_of_birth(cls, value: date | None):
        if value is not None and not date(1900, 1, 1) <= value <= date.today():
            raise ValueError("date_of_birth_out_of_range")
        return value


class Pa40Correction(Contract):
    source_review_id: UUID
    wages_cents: int = Field(ge=0, le=100000000000)
    withholding_cents: int = Field(ge=0, le=100000000)


Pa40TaxYear = Literal[2020, 2021, 2022, 2023, 2024, 2025]


class Pa40Draft(Contract):
    rule_version: str = Field(pattern=r"^pa40-20[0-9]{2}-wages-v[1-9][0-9]*$")
    tax_year: Pa40TaxYear
    wages_cents: int | None
    withholding_cents: int | None
    total_withheld_cents: int | None = None
    tax_liability_cents: int | None = None
    refund_cents: int | None = None
    balance_due_cents: int | None = None


class DocumentReviewRequest(Contract):
    documents: list[UUID] = Field(min_length=2, max_length=20)
    tax_year: Pa40TaxYear | None = None
    correction: Pa40Correction | None = None


class DocumentReview(Contract):
    review_id: UUID
    information: DraftClaimInformation
    warnings: list[str]
    sources: dict[str, str]
    expires_at: AwareDatetime
    pa40_draft: Pa40Draft | None = None
    # Only the last four digits of a recognized synthetic test SSN are kept on the review.
    ssn_last4: str | None = Field(default=None, pattern=r"^\d{4}$")


class Pa40SignatureRequest(Contract):
    method: Literal["drawn", "typed"]
    declaration_accepted: Literal[True]
    # The name and address shown on the PA-40 when it was signed; filing must match them.
    full_name: str = Field(min_length=2, max_length=160, pattern=r"\S")
    address: str = Field(min_length=5, max_length=500, pattern=r"\S")
    signature_image: str | None = Field(default=None, max_length=140000)
    typed_name: str | None = Field(default=None, min_length=2, max_length=160, pattern=r"\S")

    @model_validator(mode="after")
    def one_signature_form(self):
        if (self.method == "drawn") != (self.signature_image is not None) or (
            (self.method == "typed") != (self.typed_name is not None)
        ):
            raise ValueError("signature_method_mismatch")
        return self


class Pa40Signature(Contract):
    signature_id: UUID
    review_id: UUID
    method: Literal["drawn", "typed"]
    signed_name: str
    signed_at: AwareDatetime
    declaration_version: str


class Filing(Contract):
    schema_version: Literal["1"] = "1"
    synthetic_reference: str = Field(pattern=r"^SYN-[A-Z0-9-]{3,48}$")
    tax_year: int = Field(ge=2020, le=2030)
    requested_refund_cents: int = Field(ge=0, le=100000000)
    synthetic: Literal[True] = True
    simulation_scenario: Literal[
        "unavailable",
        "clean_eligible",
        "high_risk",
        "missing_document",
        "proofing_failed",
        "provider_outage",
        "conflicting_evidence",
        "challenge_failed",
        "challenge_expired",
        "challenge_unavailable",
    ] = "unavailable"
    documents: list[UUID] = Field(default_factory=list, max_length=20)
    review_id: UUID | None = None
    confirmed_information: ClaimInformation | None = None
    information_confirmed: Literal[True] | None = None
    # A face check completed before filing. Consumed at filing and never stored on the case.
    face_draft_id: UUID | None = None


class FilingSubmission(Filing):
    documents: list[UUID] = Field(min_length=2, max_length=20)

    @model_validator(mode="after")
    def unique_documents(self):
        if len(set(self.documents)) != len(self.documents):
            raise ValueError("Document references must be unique")
        return self


class Envelope(Contract):
    schema_version: Literal["1"] = "1"
    message_id: UUID
    case_id: UUID
    correlation_id: UUID
    created_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def interval(self):
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must follow created_at")
        return self


class CaseCommand(Envelope):
    kind: Literal["case.submitted.v1"] = "case.submitted.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    record_version: int = Field(ge=1)
    inputs: InputVersions
    examiner_id: UUID


class ProgressResult(Envelope):
    kind: Literal["case.progressed.v1"] = "case.progressed.v1"
    audience: Literal["local-case-backend"] = "local-case-backend"
    command_id: UUID
    expected_record_version: int = Field(ge=1)
    inputs: InputVersions
    state: CaseState
    reason: Literal[
        "assessment_started",
        "documents_required",
        "proofing_required",
        "assessment_exception",
        "provider_unavailable",
        "human_review_required",
    ]


class AgentReport(Envelope):
    kind: Literal["agent.reported.v1"] = "agent.reported.v1"
    audience: Literal["assigned-examiner"] = "assigned-examiner"
    command_id: UUID
    inputs: InputVersions
    agent_role: AgentRole
    examiner_id: UUID
    status: Literal["pending", "completed", "incomplete", "exception"]
    reason: Literal[
        "assessment_recorded",
        "missing_evidence",
        "provider_unavailable",
        "budget_exhausted",
        "inquiry_escalated",
        "package_incomplete",
    ]
    result_reference: UUID
    evidence_references: list[UUID] = Field(default_factory=list, max_length=50)


class ResultAcknowledgment(Envelope):
    kind: Literal["case.result-acknowledged.v1"] = "case.result-acknowledged.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    result_id: UUID
    record_version: int = Field(ge=1)
    outcome: Literal["recorded"] = "recorded"


class TaxpayerCase(Contract):
    schema_version: Literal["1"] = "1"
    case_id: UUID
    synthetic_reference: str
    claim_reference: str
    tax_year: int
    submitted_at: datetime
    state: CaseState
    record_version: int
    delivery: Literal["pending", "published", "expired"]
    next_step: str
    updated_at: datetime


class SubmittedClaim(TaxpayerCase):
    confirmed_information: ClaimInformation | None
    requested_refund_cents: int
    documents: list[UploadedDocument]


class AgentWork(Contract):
    event_id: UUID
    task_id: UUID
    reference: UUID | None
    kind: str
    audience: Literal["assigned-examiner"]
    status: Literal["available", "blocked", "rejected"]
    reason: str
    expires_at: AwareDatetime


class AgentExecution(Contract):
    task_id: UUID
    lease_id: UUID
    tenant_id: UUID
    workload_id: UUID
    invocation_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    authorization_subject_id: UUID
    examiner_id: UUID
    agent_role: AgentRole
    inputs: InputVersions
    action: Literal["tool", "report"]
    tool: str | None = Field(default=None, max_length=80)
    outcome: Literal["completed", "pending", "unavailable", "incomplete", "exception"]


class AgentExecutionEvent(Contract):
    event_id: UUID
    record_version: int
    code: str
    actor_id: UUID
    source_message_id: UUID
    occurred_at: AwareDatetime
    execution: AgentExecution


class ExaminerCase(TaxpayerCase):
    examiner_id: UUID
    inputs: InputVersions
    reports: list[AgentReport]
    agent_work: list[AgentWork] = Field(default_factory=list)
    execution_events: list[AgentExecutionEvent] = Field(default_factory=list)


class RiskAssessment(Contract):
    schema_version: Literal["1"] = "1"
    assessment_id: UUID
    case_id: UUID
    inputs: InputVersions
    source: Literal["simulation", "rules_baseline", "ml_model"]
    model_version: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    feature_schema_version: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    reason_codes: list[str] = Field(min_length=1, max_length=20)
    source_references: list[UUID] = Field(min_length=1, max_length=50)
    synthetic: Literal[True] = True

    @model_validator(mode="after")
    def model_schema_binding(self):
        if (self.source == "ml_model") != (self.feature_schema_version is not None):
            raise ValueError("An ML assessment must bind its feature schema version.")
        return self


class VerificationAssessment(Contract):
    schema_version: Literal["1"] = "1"
    assessment_id: UUID
    case_id: UUID
    inputs: InputVersions
    risk_assessment_id: UUID
    evidence_references: list[UUID] = Field(max_length=50)
    document_completeness: Literal["complete", "missing", "conflicting", "unavailable"]
    proofing_outcome: Literal["not_started", "passed", "failed", "nonresponse", "unavailable"]
    proofing_source: Literal["none", "provider_simulation", "approved_provider"]
    return_challenge_outcome: Literal[
        "not_started", "passed", "failed", "expired", "unavailable"
    ] = "not_started"
    method_version: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    synthetic: Literal[True] = True

    @model_validator(mode="after")
    def proofing_is_distinct_from_documents(self):
        if self.proofing_outcome == "passed" and self.proofing_source == "none":
            raise ValueError("Document completeness is not identity proofing")
        if self.return_challenge_outcome == "passed" and (
            self.document_completeness != "complete" or self.proofing_outcome != "passed"
        ):
            raise ValueError("A return challenge cannot pass before required evidence and proofing")
        return self


class SnapshotRequest(Envelope):
    kind: Literal["case.snapshot-requested.v1"] = "case.snapshot-requested.v1"
    audience: Literal["local-case-backend"] = "local-case-backend"
    command_id: UUID
    expected_record_version: int = Field(ge=1)
    inputs: InputVersions


class CaseSnapshot(Contract):
    schema_version: Literal["1"] = "1"
    snapshot_id: UUID
    case_id: UUID
    command_id: UUID
    record_version: int
    inputs: InputVersions
    examiner_id: UUID
    state: CaseState
    filing: Filing
    holds: list[Literal["identity", "other"]]
    duplicate_check: Literal["clear", "unavailable", "duplicate"]
    simulation_enabled: bool
    state_updated_at: AwareDatetime


class SnapshotReady(Envelope):
    kind: Literal["case.snapshot-ready.v1"] = "case.snapshot-ready.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    command_id: UUID
    request_id: UUID
    snapshot_id: UUID
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    record_version: int


class PolicyDecision(Contract):
    schema_version: Literal["1"] = "1"
    decision_id: UUID
    case_id: UUID
    snapshot_id: UUID
    record_version: int
    inputs: InputVersions
    risk_id: UUID
    verification_id: UUID
    policy_version: Literal["synthetic-v1"] = "synthetic-v1"
    action: Literal["release_hold_simulated", "review", "pending"]
    reason: Literal[
        "synthetic_eligible",  # Accepted for persisted v1 artifacts; the policy no longer emits it.
        "high_risk",
        "human_approval_required",
        "missing_evidence",
        "proofing_not_passed",
        "challenge_not_passed",
        "challenge_unavailable",
        "dependency_unavailable",
        "policy_disabled",
        "incompatible_inputs",
        "outstanding_holds",
        "duplicate_not_clear",
        "authorized_examiner_release",
        "auto_release_low_risk",
    ]
    human_decision_id: UUID | None = None
    # True only when an unavailable duplicate check was waived by the explicit demo policy.
    demo_duplicate_waived: bool = False
    synthetic: Literal[True] = True


class AuthorizationRequest(Envelope):
    kind: Literal["execution.authorization-requested.v1"] = "execution.authorization-requested.v1"
    audience: Literal["local-case-backend"] = "local-case-backend"
    command_id: UUID
    expected_record_version: int
    inputs: InputVersions
    policy_decision_id: UUID
    operation_id: UUID
    human_decision_id: UUID | None = None


class ExecutionAuthorized(Envelope):
    kind: Literal["execution.authorized.v1"] = "execution.authorized.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    command_id: UUID
    request_id: UUID
    operation_id: UUID
    record_version: int
    inputs: InputVersions
    policy_decision_id: UUID
    action: Literal["release_hold_simulated"] = "release_hold_simulated"


class SimulatedReceipt(Contract):
    schema_version: Literal["1"] = "1"
    operation_id: UUID
    authorization_id: UUID
    case_id: UUID
    inputs: InputVersions
    policy_decision_id: UUID
    executed_at: AwareDatetime
    effect: Literal["synthetic_hold_released"] = "synthetic_hold_released"
    refund_paid: Literal[False] = False
    demo_duplicate_waived: bool = False
    synthetic: Literal[True] = True


class ExecutionReceipt(Envelope):
    kind: Literal["execution.receipted.v1"] = "execution.receipted.v1"
    audience: Literal["local-case-backend"] = "local-case-backend"
    command_id: UUID
    operation_id: UUID
    receipt_id: UUID


class ReconcileRequest(Envelope):
    kind: Literal["execution.reconcile-requested.v1"] = "execution.reconcile-requested.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    command_id: UUID
    operation_id: UUID


class HumanDecisionRequest(Envelope):
    kind: Literal["examiner.decision-requested.v1"] = "examiner.decision-requested.v1"
    audience: Literal["local-case-backend"] = "local-case-backend"
    command_id: UUID
    actor_id: UUID
    expected_record_version: int
    action: Literal["release_hold_simulated", "retain_hold"]
    rationale: Literal["reviewed_synthetic_evidence", "additional_review_required"]


class HumanDecisionRecorded(Envelope):
    kind: Literal["examiner.decision-recorded.v1"] = "examiner.decision-recorded.v1"
    audience: Literal["azure-case-workflow"] = "azure-case-workflow"
    command_id: UUID
    request_id: UUID
    action: Literal["release_hold_simulated", "retain_hold"]
    record_version: int
    outcome: Literal["recorded", "rejected"]
    reason: str


Inbound = Annotated[
    ProgressResult | AgentReport | SnapshotRequest | AuthorizationRequest | ExecutionReceipt,
    Field(discriminator="kind"),
]
