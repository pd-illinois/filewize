"""Examiner Assistant exchange contract.

Self-contained (pydantic only) because the hosted Examiner Assistant ships it as a byte-identical
copy at agents/examiner-assistant-agent/agent/examiner_contract.py; a test keeps the two in sync.

Every command is read-only or assembly-only. There is deliberately no command that records a
decision, releases a hold or changes a claim: the examiner decides in the workbench under their
own sign-in. The request names a claim by its reference, never by an internal case identifier.
"""

import re
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

CLAIM_REFERENCE = r"(?:FW-\d{4}-[A-F0-9]{8}|SYN-[A-Z0-9-]{1,80})"


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExaminerPrincipal(_Contract):
    tenant_id: UUID
    actor_id: UUID
    conversation_id: str = Field(min_length=1, max_length=512)
    activity_id: str = Field(min_length=1, max_length=512)


class ExaminerCommand(_Contract):
    name: Literal["get_package", "build_package", "decision_status", "build_summary"]
    reference: str

    @model_validator(mode="after")
    def fields(self):
        if not re.fullmatch(CLAIM_REFERENCE, self.reference):
            raise ValueError("examiner_reference_invalid")
        return self


class ExaminerRequest(_Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["examiner.request.v1"] = "examiner.request.v1"
    message_id: UUID
    invocation_id: UUID
    principal: ExaminerPrincipal
    expires_at: AwareDatetime
    command: ExaminerCommand


class ExaminerReply(_Contract):
    schema_version: Literal["1"] = "1"
    kind: Literal["examiner.reply.v1"] = "examiner.reply.v1"
    request_id: UUID
    invocation_id: UUID
    expires_at: AwareDatetime
    status: Literal["committed", "rejected"]
    result: dict | None = None
    error: (
        Literal[
            "examiner_not_authorized",
            "examiner_unavailable",
            "examiner_case_not_found",
            "examiner_case_ambiguous",
            "examiner_package_not_found",
            "examiner_package_unavailable",
            "examiner_summary_unavailable",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def fields(self):
        if (self.status == "committed") != (self.result is not None and self.error is None):
            raise ValueError("invalid_examiner_reply")
        if self.status == "rejected" and (self.error is None or self.result is not None):
            raise ValueError("invalid_examiner_reply")
        return self
