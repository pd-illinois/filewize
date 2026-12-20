"""Deterministic personal-Teams commands and private queue exchange contracts."""

import re
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from .bindings import AgentFailure
from .contracts import Contract, Principal
from .fraud_collaboration_config import collaboration_setting

HELP = (
    "Here's how I work:\n\n"
    "- **Access**: Only people you approve can chat with me. Choose someone with "
    "Teams' **@mention people picker**: `/access add @Jane Doe`. "
    "`/access remove @Jane Doe` revokes chat access. In a group, @mention me "
    "before either command; group replies never include the access list. "
    "`/access list` shows who's approved in our private chat. "
    "You (the manager) always have access.\n"
)
REFERENCE = r"(?:FW-\d{4}-[A-F0-9]{8}|SYN-[A-Z0-9-]{1,80})"
CLAIM_SUBMITTED_NOTICE = "claim_submitted"
HELP_SOURCE_MARKER = "fraud-chat-20261118-r2"


def informational_help() -> str:
    tools = (
        "Protected tools still need separate case and resource authorization; "
        "configuration alone is not proof of access."
        if collaboration_setting("ENABLED") == "true"
        else "Word report edits, Planner follow-ups and scheduled meeting actions "
        "are not activated yet."
    )
    return (
        f"{HELP}- **Tools**: {tools} Excel, mailbox processing and unrestricted "
        "SharePoint access are not enabled.\n"
        "- **Case work**: Chat approval does not assign a case or authorize an "
        "assessment, document access or payment. Automatic processing is off.\n"
        "- Run `/help` or `/onboarding` any time to see this message again.\n\n"
        "_Filewize Fraud | build 0.1.7_"
    )


class Command(Contract):
    name: Literal[
        "help",
        "access",
        "process",
        "queue",
        "reconcile",
        "notice_next",
        "notice_check",
        "notice_ack",
    ]
    reference: str | None = Field(default=None, pattern=f"^{REFERENCE}$")

    @model_validator(mode="after")
    def fields(self):
        if (self.name == "process") != (self.reference is not None):
            raise ValueError("command_reference_mismatch")
        return self


def parse_command(text: str) -> Command | None:
    text = text.strip()
    if not text.startswith("/"):
        return None
    if text.lower() in {"/help", "/onboarding"}:
        return Command(name="help")
    if text == "/access list":
        return Command(name="access")
    match = re.fullmatch(rf"/process case ({REFERENCE})", text)
    if match:
        return Command(name="process", reference=match[1])
    raise AgentFailure("unsupported_colleague_command")


class QueueCursor(Contract):
    queued_at: AwareDatetime
    work_id: UUID


class NoticeReceipt(Contract):
    event_id: UUID
    token: UUID
    outcome: Literal["sent", "uncertain", "retry", "blocked"] | None = None
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def fields(self):
        if (self.outcome == "sent") != (self.provider_id is not None):
            raise ValueError("notice_provider_id_mismatch")
        return self


class ColleagueRequest(Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["fraud.colleague.request.v1"] = "fraud.colleague.request.v1"
    message_id: UUID
    invocation_id: UUID
    principal: Principal | None = None
    expires_at: AwareDatetime
    command: Command
    cursor: QueueCursor | None = None
    limit: int = Field(default=10, ge=1, le=25)
    notice: NoticeReceipt | None = None

    @model_validator(mode="after")
    def fields(self):
        if self.cursor and self.command.name not in {"queue", "reconcile"}:
            raise ValueError("command_cursor_not_permitted")
        if self.principal is None and self.command.name in {"help", "access", "process"}:
            raise ValueError("commanding_examiner_required")
        if (self.command.name in {"notice_check", "notice_ack"}) != (self.notice is not None):
            raise ValueError("notice_receipt_mismatch")
        if self.notice and (
            (self.command.name == "notice_ack") != (self.notice.outcome is not None)
        ):
            raise ValueError("notice_outcome_mismatch")
        return self


class ColleagueReply(Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["fraud.colleague.reply.v1"] = "fraud.colleague.reply.v1"
    request_id: UUID
    invocation_id: UUID
    expires_at: AwareDatetime
    status: Literal["committed", "rejected"]
    result: dict | None = None
    error: Literal["colleague_not_authorized", "colleague_unavailable"] | None = None

    @model_validator(mode="after")
    def fields(self):
        if (self.status == "committed") != (self.result is not None and self.error is None):
            raise ValueError("invalid_colleague_reply")
        if self.status == "rejected" and (self.error is None or self.result is not None):
            raise ValueError("invalid_colleague_reply")
        return self
