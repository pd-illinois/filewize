from enum import StrEnum
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Role(StrEnum):
    FRAUD = "FraudScoring"
    VERIFICATION = "Verification"
    EXAMINER = "ExaminerAssistant"
    HELP = "TaxpayerHelp"


class Tool(StrEnum):
    FEATURES = "read_features"
    SCORE = "score_simulated"
    REFRESH = "request_feature_refresh"
    FILING_SIGNALS = "read_filing_signals"
    DEVICE_SIGNALS = "read_device_signals"
    HISTORY_SIGNALS = "read_history_signals"
    DOCUMENTS = "read_document_completeness"
    RISK = "read_risk_handoff"
    PROOFING = "request_simulated_proofing"
    PROOFING_RESULT = "read_simulated_proofing"
    ID_EXTRACTION = "read_id_extraction"
    TAMPERING = "assess_document_tampering"
    RELEASE_EVALUATION = "request_policy_evaluation"
    EVALUATE_HOLD_RELEASE = "evaluate_hold_release"
    REQUEST_EXAMINER_REVIEW = "request_examiner_review"
    RELEASE_HOLD = "release_hold"
    ORIGINALS = "read_original_evidence"
    ASSESSMENTS = "read_assessments"
    GUIDANCE = "read_approved_guidance"
    COUNTEREVIDENCE = "read_counterevidence"
    SAFE_STATUS = "read_taxpayer_safe_status"
    INQUIRY = "request_human_inquiry"


class Versions(Contract):
    filing: int = Field(ge=1)
    evidence: int = Field(ge=1)
    proofing_requirement: int = Field(ge=1)
    policy: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")


class Usage(Contract):
    tool_calls: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    active_seconds: float = Field(ge=0, allow_inf_nan=False)
    revisions: int = Field(ge=0)
    rechecks: int = Field(ge=0)


class Principal(Contract):
    tenant_id: UUID
    actor_id: UUID
    conversation_id: str = Field(min_length=1, max_length=512)
    activity_id: str = Field(min_length=1, max_length=512)


class Task(Contract):
    schema_version: Literal["1"] = "1"
    task_id: UUID
    chain_id: UUID
    command_id: UUID
    case_id: UUID
    correlation_id: UUID
    examiner_id: UUID
    tenant_id: UUID
    actor_id: UUID
    role: Role
    record_version: int = Field(ge=1)
    inputs: Versions
    audience: Literal["assigned-examiner", "taxpayer"]
    taxpayer_id: UUID | None
    issued_at: AwareDatetime
    snapshot_at: AwareDatetime
    expires_at: AwareDatetime
    used: Usage
    allowed_proofing_paths: tuple[Literal["assisted_simulation", "portal_simulation"], ...]
    synthetic: Literal[True]
    trigger: Literal["examiner", "submission"] = "examiner"
    initiating_actor_id: UUID | None = None
    work_id: UUID | None = None
    input_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def binding(self) -> Self:
        if not self.issued_at <= self.snapshot_at < self.expires_at:
            raise ValueError("invalid_task_interval")
        if self.audience == "taxpayer" and (
            self.role != Role.HELP or self.taxpayer_id != self.actor_id
        ):
            raise ValueError("invalid_taxpayer_binding")
        if self.trigger == "submission":
            if (
                self.role not in {Role.FRAUD, Role.VERIFICATION}
                or self.audience != "assigned-examiner"
                or self.actor_id != self.initiating_actor_id
                or not self.work_id
                or not self.input_digest
            ):
                raise ValueError("invalid_submission_binding")
        elif self.audience == "assigned-examiner" and self.actor_id != self.examiner_id:
            raise ValueError("invalid_examiner_binding")
        return self


class Evidence(Contract):
    reference: UUID
    case_id: UUID
    inputs: Versions
    record_version: int = Field(ge=1)
    audience: Literal["internal", "taxpayer-safe"]
    kind: Literal[
        "features",
        "risk",
        "documents",
        "original",
        "id_extraction",
        "document_tampering",
        "release_evaluation",
        "release_outcome",
        "proofing",
        "guidance",
        "counterevidence",
        "safe_status",
        "request",
    ]
    text: str = Field(min_length=1, max_length=8000)
    # Only the protected publisher can approve text for extractive user-facing output.
    quotable: bool
    expires_at: AwareDatetime


class Risk(Contract):
    assessment_id: UUID
    case_id: UUID
    inputs: Versions
    source: Literal["simulation", "ml_model"]
    model_version: str = Field(min_length=1, max_length=80)
    feature_schema_version: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    reason_codes: tuple[str, ...] = Field(min_length=1, max_length=20)
    source_references: tuple[UUID, ...] = Field(min_length=1, max_length=50)
    synthetic: Literal[True]

    @model_validator(mode="after")
    def model_schema_binding(self) -> Self:
        if (self.source == "ml_model") != (self.feature_schema_version is not None):
            raise ValueError("An ML assessment must bind its feature schema version.")
        return self


class Verification(Contract):
    assessment_id: UUID
    case_id: UUID
    inputs: Versions
    risk_assessment_id: UUID
    evidence_references: tuple[UUID, ...] = Field(max_length=50)
    document_completeness: Literal["complete", "missing", "conflicting", "unavailable"]
    proofing_outcome: Literal["not_started", "passed", "failed", "nonresponse", "unavailable"]
    proofing_source: Literal["none", "provider_simulation"]
    return_challenge_outcome: Literal[
        "not_started", "passed", "failed", "expired", "unavailable"
    ] = "not_started"
    method_version: str = Field(min_length=1, max_length=80)
    synthetic: Literal[True]

    @model_validator(mode="after")
    def proofing_is_not_a_tax_form(self) -> Self:
        if self.proofing_outcome == "passed" and self.proofing_source != "provider_simulation":
            raise ValueError("documents_are_not_identity_proof")
        if self.return_challenge_outcome == "passed" and (
            self.document_completeness != "complete" or self.proofing_outcome != "passed"
        ):
            raise ValueError("challenge_prerequisites_missing")
        return self


class Observation(Contract):
    tool: Tool
    evidence: tuple[Evidence, ...] = Field(max_length=50)
    risk: Risk | None = None
    verification: Verification | None = None
    state: Literal["completed", "pending", "unavailable"]
    request_reference: UUID | None = None


class Finding(Contract):
    reference: UUID
    quotation: str = Field(min_length=1, max_length=1000)
    section: Literal["evidence", "risk", "proofing", "policy", "counterevidence", "next_step"]


class Action(Contract):
    kind: Literal["tool", "finish", "recheck"]
    tool: Tool | None
    proofing_path: Literal["assisted_simulation", "portal_simulation"] | None
    findings: tuple[Finding, ...] = Field(max_length=20)
    gaps: tuple[
        Literal[
            "missing_evidence",
            "missing_risk",
            "missing_proofing",
            "contradiction",
            "unsupported_request",
            "human_required",
            "dependency_unavailable",
        ],
        ...,
    ] = Field(max_length=10)
    recheck_role: Literal["FraudScoring", "Verification"] | None

    @model_validator(mode="after")
    def shape(self) -> Self:
        if (self.kind == "tool") != (self.tool is not None):
            raise ValueError("tool_action_mismatch")
        if (self.kind == "recheck") != (self.recheck_role is not None):
            raise ValueError("recheck_action_mismatch")
        if self.proofing_path is not None and self.tool != Tool.PROOFING:
            raise ValueError("unexpected_proofing_path")
        if self.kind != "finish" and self.findings:
            raise ValueError("findings_only_permitted_on_finish")
        if self.kind == "tool" and self.gaps:
            raise ValueError("tool_arguments_are_scope_free")
        return self


class ModelTurn(Contract):
    action: Action
    total_tokens: int = Field(ge=1)


ReportStatus = Literal["pending", "completed", "incomplete", "exception"]
ReportReason = Literal[
    "assessment_recorded",
    "missing_evidence",
    "provider_unavailable",
    "budget_exhausted",
    "inquiry_escalated",
    "package_incomplete",
]
HandoffTarget = Literal["Verification", "FraudScoring", "assigned-examiner", "case-workflow"]
HandoffAction = Literal["risk_ready", "assessment_ready", "targeted_recheck", "human_review"]


class Report(Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["agent.reported.v1"] = "agent.reported.v1"
    audience: Literal["assigned-examiner"] = "assigned-examiner"
    message_id: UUID
    case_id: UUID
    correlation_id: UUID
    created_at: AwareDatetime
    expires_at: AwareDatetime
    command_id: UUID
    inputs: Versions
    agent_role: Role
    examiner_id: UUID
    status: ReportStatus
    reason: ReportReason
    result_reference: UUID
    evidence_references: tuple[UUID, ...] = Field(max_length=50)


class Handoff(Contract):
    handoff_id: UUID
    case_id: UUID
    task_id: UUID
    chain_id: UUID
    source_role: Role
    target: HandoffTarget
    action: HandoffAction
    inputs: Versions
    examiner_id: UUID
    result_reference: UUID
    deadline: AwareDatetime
    acknowledgment: Literal["pending"] = "pending"


class Completion(Contract):
    schema_version: Literal["1"] = "1"
    result_id: UUID
    task_id: UUID
    chain_id: UUID
    case_id: UUID
    record_version: int
    inputs: Versions
    report: Report
    findings: tuple[Finding, ...]
    gaps: tuple[str, ...]
    risk: Risk | None
    verification: Verification | None
    handoffs: tuple[Handoff, ...]
    package_ready: bool
    event_kind: Literal["review.package-ready.v1"] | None
    non_authoritative: Literal[True] = True
    qualification: Literal["synthetic_unvalidated"] = "synthetic_unvalidated"
