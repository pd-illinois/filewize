"""Taxpayer Help exchange contract.

Self-contained (pydantic only) because the hosted Help agent ships it as a byte-identical copy
at agents/taxpayer-help-agent/agent/help_contract.py; a test keeps the two files in sync.

The request never carries a case identifier or free text. The backend derives the taxpayer's own
cases from the asserted principal, and the reply is limited to the taxpayer-safe projection.
"""

import re
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

CLAIM_REFERENCE = r"(?:FW-\d{4}-[A-F0-9]{8}|SYN-[A-Z0-9-]{1,80})"
InquiryCategory = Literal["claim_status", "verification_help", "other"]
ActionRequired = Literal[
    "none",
    "taxpayer_verification",
    "examiner_follow_up",
]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HelpPrincipal(_Contract):
    tenant_id: UUID
    actor_id: UUID
    conversation_id: str = Field(min_length=1, max_length=512)
    activity_id: str = Field(min_length=1, max_length=512)


class HelpCommand(_Contract):
    name: Literal["claim_status", "verification_request", "inquiry"]
    reference: str | None = None
    category: InquiryCategory | None = None

    @model_validator(mode="after")
    def fields(self):
        if self.reference is not None and not re.fullmatch(CLAIM_REFERENCE, self.reference):
            raise ValueError("help_reference_invalid")
        if (self.name == "inquiry") != (self.category is not None):
            raise ValueError("help_category_mismatch")
        return self


class HelpRequest(_Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["help.request.v1"] = "help.request.v1"
    message_id: UUID
    invocation_id: UUID
    principal: HelpPrincipal
    expires_at: AwareDatetime
    command: HelpCommand


class HelpReply(_Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["help.reply.v1"] = "help.reply.v1"
    request_id: UUID
    invocation_id: UUID
    expires_at: AwareDatetime
    status: Literal["committed", "rejected"]
    result: dict | None = None
    error: (
        Literal[
            "help_not_authorized",
            "help_unavailable",
            "help_case_not_found",
            "help_case_ambiguous",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def fields(self):
        if (self.status == "committed") != (self.result is not None and self.error is None):
            raise ValueError("invalid_help_reply")
        if self.status == "rejected" and (self.error is None or self.result is not None):
            raise ValueError("invalid_help_reply")
        return self
