"""Versioned request/reply contracts for exclusive role-scoped Service Bus queues."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, model_validator

from .contracts import Action, Completion, Contract, Task, Usage


class AuthorityRequest(Contract):
    schema_version: Literal["1"] = "1"
    message_id: UUID
    invocation_id: UUID
    dispatch_id: UUID
    expires_at: AwareDatetime
    operation: Literal["resolve_dispatch", "begin", "assert_current", "reserve", "invoke", "commit"]
    task: Task | None = None
    lease: UUID | None = None
    operation_id: UUID | None = None
    charge: Usage | None = None
    action: Action | None = None
    completion: Completion | None = None

    @model_validator(mode="after")
    def operation_fields(self) -> Self:
        required = {
            "resolve_dispatch": set(),
            "begin": {"task"},
            "assert_current": {"task", "lease"},
            "reserve": {"task", "lease", "operation_id", "charge"},
            "invoke": {"task", "lease", "operation_id", "action"},
            "commit": {"task", "lease", "completion"},
        }[self.operation]
        actual = {
            name
            for name in ("task", "lease", "operation_id", "charge", "action", "completion")
            if getattr(self, name) is not None
        }
        if actual != required:
            raise ValueError("authority_operation_fields_mismatch")
        return self


class AuthorityReply(Contract):
    schema_version: Literal["1"] = "1"
    request_id: UUID
    invocation_id: UUID
    dispatch_id: UUID
    expires_at: AwareDatetime
    status: Literal["committed", "rejected"]
    result: dict | None = None
    error: Literal["authority_rejected", "provider_not_admitted"] | None = None

    @model_validator(mode="after")
    def acknowledgment(self) -> Self:
        if self.status == "committed":
            if self.result is None or self.error is not None:
                raise ValueError("invalid_authority_acknowledgment")
        elif self.error is None or self.result is not None:
            raise ValueError("invalid_authority_rejection")
        return self
