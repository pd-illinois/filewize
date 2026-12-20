"""Opt-in Activity boundary; a local contract, not proof of Foundry routine support."""

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError

from .bindings import AgentFailure
from .colleague_graph import AgentUserToken, HiredGraph
from .colleague_notifications import PrivateStatus, deliver_status_once
from .colleague_reconciliation import ReconciliationInput, reconcile_pending
from .contracts import Contract, Role
from .fraud_collaboration_config import collaboration_setting, required_collaboration_setting

ACTIVITY_NAME = "filewize.colleague"


class StatusInput(Contract):
    schema_version: Literal["1"]
    operation: Literal["deliver_status"]


INPUT = TypeAdapter(Annotated[ReconciliationInput | StatusInput, Field(discriminator="operation")])


@dataclass(frozen=True)
class HiredContext:
    tenant_id: UUID
    instance_id: UUID
    agent_user_id: UUID
    workload_id: UUID
    manager_id: UUID
    verified_until: datetime

    def check(self, context, authority):
        self.check_identity(context, authority)
        if context.activity.type != "invoke" or context.activity.name != ACTIVITY_NAME:
            raise AgentFailure("colleague_hired_context_required")

    def check_identity(self, context, authority):
        activity = context.activity
        if (
            collaboration_setting("ENABLED") != "true"
            or self.verified_until.tzinfo is None
            or self.verified_until <= datetime.now(UTC)
            or len({self.manager_id, self.agent_user_id, self.workload_id}) != 3
            or authority.role != Role.FRAUD
            or authority.client_id != self.workload_id
            or context.identity is None
            or context.identity.allow_anonymous
            or not context.identity.claims
            or not activity.is_agentic_request()
            or str(activity.get_agentic_tenant_id()) != str(self.tenant_id)
            or str(activity.get_agentic_instance_id()) != str(self.instance_id)
            or str(activity.get_agentic_user()) != str(self.agent_user_id)
        ):
            raise AgentFailure("colleague_hired_context_required")


class FraudCollaborationDispatcher:
    def __init__(self, authority, scope: HiredContext, *, status_factory=None):
        self.authority, self.scope = authority, scope
        self.status_factory = status_factory
        self.tools = None

    async def dispatch(self, context):
        self.scope.check(context, self.authority)
        try:
            value = context.activity.value
            if not isinstance(value, dict) or len(json.dumps(value).encode()) > 4096:
                raise ValueError
            request = INPUT.validate_python(value)
        except (ValidationError, TypeError, ValueError):
            raise AgentFailure("colleague_operation_invalid") from None
        if isinstance(request, ReconciliationInput):
            return await reconcile_pending(self.authority, request)
        # No authority intent is claimed until the actual per-turn Graph sender is bound.
        if self.status_factory is None:
            raise AgentFailure("colleague_status_hired_token_binding_missing")
        sender = self.status_factory(context)
        if (
            not isinstance(sender, PrivateStatus)
            or sender.manager_id != str(self.scope.manager_id)
            or sender.agent_user_id != str(self.scope.agent_user_id)
        ):
            raise AgentFailure("colleague_status_binding_mismatch")
        return await deliver_status_once(self.authority, sender)


ColleagueDispatcher = FraudCollaborationDispatcher


def create_dispatcher(authority):
    try:
        scope = HiredContext(
            *(
                UUID(required_collaboration_setting(field))
                for field in (
                    "TENANT_ID",
                    "HIRED_INSTANCE_ID",
                    "AGENT_USER_ID",
                    "WORKLOAD_ID",
                    "MANAGER_ID",
                )
            ),
            datetime.fromisoformat(required_collaboration_setting("BINDING_VALID_UNTIL")),
        )
        if scope.tenant_id != UUID(os.environ["FILEWIZE_TENANT_ID"]):
            raise ValueError
    except (KeyError, ValueError):
        raise AgentFailure("colleague_dispatcher_binding_invalid") from None
    return FraudCollaborationDispatcher(authority, scope)


def bind_status(app, dispatcher):
    from .colleague_tools import ColleagueTools

    dispatcher.tools = ColleagueTools(
        dispatcher.authority, dispatcher.scope, lambda: app.auth.connection_manager
    )
    chat_id = (collaboration_setting("PRIVATE_CHAT_ID", "") or "").strip()
    if not chat_id:
        return
    if len(chat_id) > 256:
        raise AgentFailure("colleague_private_chat_invalid")
    connections = app.auth.connection_manager
    scope = dispatcher.scope

    def factory(context):
        token = AgentUserToken.from_connections(
            connections,
            context,
            tenant_id=scope.tenant_id,
            instance_id=scope.instance_id,
            user_id=scope.agent_user_id,
        )
        return PrivateStatus(
            HiredGraph(token, user_id=scope.agent_user_id),
            chat_id=chat_id,
            manager_id=scope.manager_id,
            agent_user_id=scope.agent_user_id,
        )

    dispatcher.status_factory = factory
