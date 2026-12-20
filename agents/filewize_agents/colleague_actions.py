"""Metadata-only explicit actions and an operator-owned, disabled-by-default allowlist."""

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, ValidationError, model_validator

from .bindings import AgentFailure
from .colleague import REFERENCE
from .colleague_meeting_events import OccurrenceEvent
from .contracts import Contract, Principal
from .fraud_collaboration_config import collaboration_setting

Alias = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=512)]
METADATA = {
    "before_etag",
    "after_etag",
    "before_sha256",
    "after_sha256",
    "editor_tenant_id",
    "editor_object_id",
    "graph_editor_id",
    "occurrence_id",
    "transcript_state",
    "transcript_sha256",
    "transcript_count",
}


def canonical_hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class Edit(Contract):
    paragraph_index: int = Field(ge=0, le=10000)
    run_index: int = Field(ge=0, le=10000)
    expected_paragraph_text: str = Field(min_length=1, max_length=4000)
    old_text: str = Field(min_length=1, max_length=2000)
    new_text: str = Field(max_length=2000)


class Resource(Contract):
    alias: Alias
    case_id: UUID


class WordResource(Resource):
    kind: Literal["word"]
    purpose: Literal["working_report"]
    site_id: Identifier
    drive_id: Identifier
    item_id: Identifier
    document_name: str = Field(pattern=r"^[^/\\]{1,160}\.docx$")
    download_host: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*\.sharepoint\.com$")
    expected_etag: str = Field(min_length=3, max_length=200)
    edits: dict[Alias, list[Edit]] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def bounded_edits(self):
        if any(not 1 <= len(edits) <= 10 for edits in self.edits.values()):
            raise ValueError("word_edits_invalid")
        return self


class PlannerResource(Resource):
    kind: Literal["planner"]
    group_id: UUID
    plan_id: Identifier
    bucket_id: Identifier
    report_origin: Identifier
    report_url: Identifier
    assignee_id: UUID


class MeetingResource(Resource):
    kind: Literal["meeting"]
    calendar_event_id: Identifier
    meeting_id: Identifier
    occurrence_id: Identifier
    call_id: UUID
    organizer_id: UUID
    manager_email: Identifier
    agent_email: Identifier
    chat_id: Identifier
    join_url: str = Field(pattern=r"^https://teams\.microsoft\.com/.{1,1800}$")
    participant_ids: frozenset[UUID] = Field(min_length=2, max_length=20)
    agent_mention_id: Identifier
    event_issuer_ids: frozenset[UUID] = Field(default_factory=frozenset, max_length=5)


class Policy(Contract):
    schema_version: Literal["1"]
    enabled: bool = False
    resources: list[
        Annotated[WordResource | PlannerResource | MeetingResource, Field(discriminator="kind")]
    ] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def unique_resources(self):
        if len({resource.alias for resource in self.resources}) != len(self.resources):
            raise ValueError("resource_alias_reused")
        return self

    @property
    def sha256(self):
        # Sets must be stable across processes; JSON mode encodes them as lists.
        def ordered(value):
            if isinstance(value, dict):
                return {key: ordered(item) for key, item in value.items()}
            if isinstance(value, (set, frozenset)):
                return sorted(str(item) for item in value)
            if isinstance(value, list):
                return [ordered(item) for item in value]
            return value

        return canonical_hash(ordered(self.model_dump(mode="python")))

    def resource(self, alias):
        matches = [resource for resource in self.resources if resource.alias == alias]
        if not self.enabled or len(matches) != 1:
            raise AgentFailure("colleague_resource_not_admitted")
        return matches[0]


def load_policy():
    path = collaboration_setting("ACTIONS_FILE", "")
    if not path:
        raise AgentFailure("colleague_actions_not_configured")
    try:
        file = Path(path)
        if not file.is_absolute() or file.stat().st_size > 128 * 1024:
            raise ValueError
        policy = Policy.model_validate_json(file.read_bytes())
        if not policy.enabled:
            raise ValueError
        return policy
    except (OSError, ValueError, ValidationError):
        raise AgentFailure("colleague_action_policy_unavailable") from None


class ActionIntent(Contract):
    request_id: UUID
    reference: str = Field(pattern=f"^{REFERENCE}$")
    case_version: int = Field(ge=1)
    resource: Alias
    operation: Literal[
        "word_edit", "planner_create", "meeting_accept", "meeting_chat", "meeting_transcripts"
    ]
    edit: Alias | None = None
    addressed_activity_id: Identifier | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.operation == "word_edit") != (self.edit is not None):
            raise ValueError("word_edit_selection_required")
        if (self.operation == "meeting_chat") != (self.addressed_activity_id is not None):
            raise ValueError("addressed_meeting_activity_required")
        return self


def parse_action(text):
    prefix = "/colleague "
    if not text.strip().startswith(prefix):
        return None
    raw = text.strip()[len(prefix) :]
    if len(raw.encode()) > 4096:
        raise AgentFailure("colleague_action_invalid")
    try:
        # The host, never caller JSON, attaches an addressed meeting activity ID.
        value = json.loads(raw)
        if not isinstance(value, dict) or "addressed_activity_id" in value:
            raise ValueError
        if value.get("operation") == "meeting_chat":
            value["addressed_activity_id"] = "host-attestation-required"
        return ActionIntent.model_validate(value)
    except (ValueError, ValidationError):
        raise AgentFailure("colleague_action_invalid") from None


class EffectReceipt(Contract):
    state: Literal["reserved", "partial", "completed", "uncertain", "blocked"] | None = None
    outcome: Literal["verified", "conflict", "uncertain"] | None = None
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)
    metadata: dict[str, str] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def safe_metadata(self):
        if (self.state is None) == (self.outcome is None):
            raise ValueError("effect_transition_required")
        if set(self.metadata) - METADATA or any(
            len(value) > 1024 for value in self.metadata.values()
        ):
            raise ValueError("effect_metadata_not_permitted")
        for name, value in self.metadata.items():
            if name.endswith("_sha256") and not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("effect_hash_invalid")
            if name == "transcript_state" and value not in {
                "pending",
                "available",
                "unavailable",
                "incomplete",
            }:
                raise ValueError("transcript_state_invalid")
            if name == "transcript_count" and not re.fullmatch(r"(?:[0-9]|10)", value):
                raise ValueError("transcript_count_invalid")
        return self


class EventAdmission(Contract):
    event: OccurrenceEvent
    issuer_id: UUID
    conversation_id: Identifier


class ActionRequest(Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["fraud.colleague.action.request.v1"] = "fraud.colleague.action.request.v1"
    message_id: UUID
    invocation_id: UUID
    expires_at: AwareDatetime
    operation: Literal[
        "admit",
        "authorize",
        "begin",
        "prepare",
        "record",
        "inspect",
        "meeting_event",
        "transcript_result",
    ]
    request_id: UUID
    policy_hash: Hash
    request_digest: Hash
    intent: ActionIntent | None = None
    principal: Principal | None = None
    receipt: EffectReceipt | None = None
    event: EventAdmission | None = None
    occurrence_key: UUID | None = None
    lease_token: UUID | None = None
    transcript_state: Literal["pending", "available", "unavailable", "incomplete"] | None = None

    @model_validator(mode="after")
    def shape(self):
        if (self.operation == "admit") != (self.intent is not None and self.principal is not None):
            raise ValueError("explicit_authenticated_intent_required")
        if self.operation != "admit" and (self.intent is not None or self.principal is not None):
            raise ValueError("principal_not_permitted")
        if self.intent and self.intent.request_id != self.request_id:
            raise ValueError("action_request_mismatch")
        if (self.operation in {"prepare", "record"}) != (self.receipt is not None):
            raise ValueError("receipt_mismatch")
        if (self.operation == "meeting_event") != (self.event is not None):
            raise ValueError("event_mismatch")
        transcript = (self.occurrence_key, self.lease_token, self.transcript_state)
        if any(value is not None for value in transcript) != (
            self.operation == "transcript_result"
        ):
            raise ValueError("transcript_lease_mismatch")
        if self.operation == "transcript_result" and any(value is None for value in transcript):
            raise ValueError("transcript_lease_required")
        return self


class ActionGrant(Contract):
    intent: ActionIntent
    case_id: UUID
    work_id: UUID
    case_version: int
    manager_id: UUID
    agent_user_id: UUID
    tenant_id: UUID
    policy_hash: Hash
    request_digest: Hash
    expires_at: AwareDatetime
    effect_state: str | None = None


def adapter_request(resource, intent, *, manager_id, case_id):
    """Construct only the exact configured operation; no body comes from case/model text."""
    instruction = f"Explicit examiner request {intent.request_id} for {intent.operation}."
    if isinstance(resource, WordResource) and intent.operation == "word_edit":
        from .colleague_word import ReportDestination, RunTextEdit, WorkingReportRequest

        if intent.edit not in resource.edits:
            raise AgentFailure("colleague_edit_not_admitted")
        return WorkingReportRequest(
            case_id=case_id,
            case_version=intent.case_version,
            manager_id=manager_id,
            request_id=intent.request_id,
            destination=ReportDestination(
                resource.site_id, resource.drive_id, resource.item_id, resource.document_name
            ),
            expected_etag=resource.expected_etag,
            instruction=instruction,
            edits=tuple(RunTextEdit(**edit.model_dump()) for edit in resource.edits[intent.edit]),
        )
    if isinstance(resource, PlannerResource) and intent.operation == "planner_create":
        from .colleague_planner import PlannerRequest

        return PlannerRequest(
            intent.request_id,
            case_id,
            intent.case_version,
            manager_id,
            intent.reference,
            resource.report_url,
            resource.assignee_id,
            instruction,
        )
    if isinstance(resource, MeetingResource) and intent.operation.startswith("meeting_"):
        from .colleague_meetings import MeetingRequest

        return MeetingRequest(
            intent.request_id,
            case_id,
            intent.case_version,
            manager_id,
            resource.calendar_event_id,
            resource.meeting_id,
            resource.occurrence_id,
            resource.call_id,
            {
                "meeting_accept": "accept_invitation",
                "meeting_chat": "chat",
                "meeting_transcripts": "transcripts",
            }[intent.operation],
            intent.addressed_activity_id,
        )
    raise AgentFailure("colleague_resource_action_mismatch")


def adapter_digest(resource, request):
    from dataclasses import asdict

    if isinstance(resource, WordResource):
        from .colleague_word import working_report_digest

        return working_report_digest(request)
    if isinstance(resource, PlannerResource):
        from .colleague_planner import PlannerDestination

        destination = PlannerDestination(
            resource.group_id, resource.plan_id, resource.bucket_id, resource.report_origin
        )
        return canonical_hash({"request": asdict(request), "destination": asdict(destination)})
    return canonical_hash(asdict(request))
