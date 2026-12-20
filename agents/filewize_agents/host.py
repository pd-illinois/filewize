import importlib
import logging
import os
import re
from dataclasses import dataclass
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import AgentConfig, get_request_context
from microsoft_agents.activity import Activity, InvokeResponse
from microsoft_agents.hosting.core import (
    AgentApplication,
    RouteRank,  # pyright: ignore[reportPrivateImportUsage]
    TurnContext,
    TurnState,
)
from pydantic import ValidationError

from .bindings import AgentFailure, WorkflowBinding
from .chat_access import AccessStore, ChatAccess, native_store_factory
from .colleague import HELP_SOURCE_MARKER, informational_help, parse_command
from .colleague_actions import parse_action
from .contracts import Principal, Role
from .diagnostics import configure_diagnostics
from .invocations import invocation_handler, invocation_schema
from .model import FoundryPlanner
from .runtime import AgentRuntime

logger = logging.getLogger("filewize_agents")


@dataclass(frozen=True)
class Settings:
    project_endpoint: str
    model: str
    tenant_id: UUID
    binding_factory: str
    notification_sender: str | None
    notification_human_senders: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> Self:
        def required(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise AgentFailure(f"missing_configuration:{name}")
            return value

        endpoint = required("FOUNDRY_PROJECT_ENDPOINT")
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".services.ai.azure.com")
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.port not in (None, 443)
            or not re.fullmatch(r"/api/projects/[A-Za-z0-9._-]+", parsed.path)
        ):
            raise AgentFailure("invalid_commercial_foundry_endpoint")
        factory = required("FILEWIZE_BINDING_FACTORY")
        if not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*:[a-zA-Z_]\w*", factory):
            raise AgentFailure("invalid_binding_factory")
        try:
            tenant = UUID(required("FILEWIZE_TENANT_ID"))
        except ValueError:
            raise AgentFailure("invalid_tenant_configuration") from None
        sender = os.environ.get("FILEWIZE_NOTIFICATION_SENDER", "").strip()
        if sender and not re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", sender
        ):
            raise AgentFailure("invalid_notification_sender")
        # Named people (for example the examiner and the administrator) who may email an
        # agent directly. Entries only widen who may trigger the notification handler.
        humans = tuple(
            dict.fromkeys(
                item.strip()
                for item in os.environ.get("FILEWIZE_NOTIFICATION_HUMAN_SENDERS", "").split(",")
                if item.strip()
            )
        )
        if len(humans) > 10 or any(
            not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", item)
            for item in humans
        ):
            raise AgentFailure("invalid_notification_human_senders")
        return cls(
            endpoint,
            required("AZURE_AI_MODEL_DEPLOYMENT_NAME"),
            tenant,
            factory,
            sender or None,
            humans,
        )


def load_binding(settings: Settings, role: Role) -> WorkflowBinding:
    module, factory_name = settings.binding_factory.split(":")
    factory = getattr(importlib.import_module(module), factory_name)
    if not callable(factory):
        raise AgentFailure("binding_factory_not_callable")
    binding = factory(role=role)
    if not isinstance(binding, WorkflowBinding):
        raise AgentFailure("binding_contract_missing")
    return binding


def principal_from_activity(context: TurnContext, tenant_id: UUID) -> Principal:
    if context.identity is None or context.identity.allow_anonymous or not context.identity.claims:
        raise AgentFailure("private_authenticated_teams_context_required")
    return _teams_principal(context.activity, tenant_id)


def _teams_principal(
    activity: Activity,
    tenant_id: UUID,
    *,
    surface: Literal["personal", "groupChat"] = "personal",
) -> Principal:
    if (
        activity.type != "message"
        or activity.channel_id is None
        or activity.channel_id.channel != "msteams"
        or activity.conversation is None
        or activity.conversation.conversation_type != surface
        or activity.from_property is None
    ):
        raise AgentFailure("private_authenticated_teams_context_required")
    try:
        principal = Principal.model_validate(
            {
                "tenant_id": activity.conversation.tenant_id,
                "actor_id": activity.from_property.aad_object_id,
                "conversation_id": activity.conversation.id,
                "activity_id": activity.id,
            }
        )
    except ValidationError:
        raise AgentFailure("authenticated_identity_missing") from None
    if principal.tenant_id != tenant_id:
        raise AgentFailure("tenant_not_authorized")
    return principal


@dataclass(frozen=True)
class HostedHelpScope:
    """Chat control plane only, behind existing Foundry BotServiceRbac ingress.

    The digital-worker SDK's ClaimsIdentity configures OUTBOUND replies and is
    intentionally anonymous. Ingress authentication belongs to the platform, not
    those synthetic claims. Never expose the container's Activity port directly.
    """

    adapter: object
    manager_id: UUID
    agent_user_id: UUID

    def principal(
        self,
        context: TurnContext,
        tenant_id: UUID,
        *,
        manager_only: bool = True,
        surface: Literal["personal", "groupChat"] = "personal",
    ) -> Principal:
        platform = get_request_context()
        if (
            not isinstance(context, TurnContext)
            or context.adapter is not self.adapter
            or context.identity is None
            or context.identity.authentication_type != "Anonymous"
            or context.identity.claims
            or not platform.call_id
            or not platform.user_id
            or not platform.session_id
        ):
            raise AgentFailure("hosted_teams_help_ingress_required")
        # SDK-bound context is routing provenance, not a credential or a human
        # identity claim. Only the BotServiceRbac-protected deployment may opt in.
        principal = _teams_principal(context.activity, tenant_id, surface=surface)
        activity = context.activity
        if (
            manager_only
            and principal.actor_id != self.manager_id
            or not activity.is_agentic_request()
            or str(activity.get_agentic_tenant_id()) != str(tenant_id)
            or str(activity.get_agentic_user()) != str(self.agent_user_id)
        ):
            raise AgentFailure("hosted_teams_help_scope_mismatch")
        return principal


def hosted_help_scope(host: ActivityAgentServerHost, role: Role) -> HostedHelpScope | None:
    ingress = os.environ.get("FILEWIZE_TEAMS_HELP_INGRESS")
    if ingress is None or role != Role.FRAUD:
        return None
    if ingress != "foundry_bot_service_rbac" or not host.config.is_hosted:
        raise AgentFailure("hosted_teams_help_configuration_invalid")
    try:
        manager = UUID(os.environ["FILEWIZE_TEAMS_HELP_MANAGER_ID"])
        agent_user = UUID(os.environ["FILEWIZE_TEAMS_HELP_AGENT_USER_ID"])
        tenant = UUID(os.environ["FILEWIZE_TENANT_ID"])
        if manager == agent_user or UUID(os.environ["FOUNDRY_AGENT_TENANT_ID"]) != tenant:
            raise ValueError
    except (KeyError, ValueError):
        raise AgentFailure("hosted_teams_help_configuration_invalid") from None
    return HostedHelpScope(host.agent_app.adapter, manager, agent_user)


def register_handlers(
    app: AgentApplication[TurnState],
    runtime: AgentRuntime,
    tenant_id: UUID,
    role: Role,
    *,
    help_scope: HostedHelpScope | None = None,
    chat_access: ChatAccess | None = None,
) -> None:
    async def respond(context: TurnContext, _state: TurnState) -> None:
        if chat_access is not None:
            if help_scope is None:
                raise AgentFailure("hosted_teams_chat_scope_required")
            principal = help_scope.principal(context, tenant_id, manager_only=False)
            if await chat_access.respond(context, principal):
                return
        text = TurnContext.remove_recipient_mention(context.activity) or ""
        principal = (
            help_scope.principal(context, tenant_id)
            if help_scope is not None
            and role == Role.FRAUD
            and text.strip().lower() in {"/help", "/onboarding"}
            else principal_from_activity(context, tenant_id)
        )
        intent = parse_action(text) if role == Role.FRAUD else None
        if intent is not None:
            handler = getattr(runtime.binding, "colleague_action", None)
            if handler is None:
                raise AgentFailure("colleague_actions_not_bound")
            result = await handler(context, intent)
            import json

            await context.send_activity(json.dumps(result, sort_keys=True))
            return
        command = parse_command(text) if role == Role.FRAUD else None
        if command:
            if command.name == "help":
                await context.send_activity(informational_help())
                return
            handler = getattr(runtime.binding, "colleague_command", None)
            if handler is None:
                raise AgentFailure("colleague_transport_not_bound")
            result = await handler(principal, command)
            if command.name == "process":
                await context.send_activity(
                    f"Fraud work {result['reference']}: {result['status']}. "
                    "Processing intent is durable; publication is not proof of receipt/start. "
                    f"Readiness: {result['reason']}."
                )
            else:
                import json

                await context.send_activity(json.dumps(result, sort_keys=True))
            return
        task = await runtime.binding.resolve(principal, role)
        if (
            task.tenant_id != principal.tenant_id
            or task.actor_id != principal.actor_id
            or task.role != role
        ):
            raise AgentFailure("resolved_task_identity_mismatch")
        completion = await runtime.run(
            task,
            principal.activity_id,
            text,
        )
        await runtime.binding.assert_current(task)
        if role == Role.HELP and completion.report.status == "completed":
            await context.send_activity(
                "\n\n".join(finding.quotation for finding in completion.findings)
                + "\n\nSynthetic demonstration; not a case decision or identity assurance."
            )
            return
        # Case evidence stays in the protected result store, not a Teams transcript.
        await context.send_activity(
            f"{role.value}: {completion.report.status}. "
            "The case-scoped report is recorded for the assigned examiner. "
            "Synthetic/unvalidated; no case decision or payment authorized."
        )

    @app.error
    async def on_error(context: TurnContext, _error: Exception) -> None:
        # SDK/provider exceptions can embed message bodies; never log repr or traceback here.
        logger.error("agent_turn_failed", extra={"agent_role": role.value})
        diagnostic = ""
        if role == Role.FRAUD:
            reason = "unavailable"
            for permitted in (
                "private_authenticated_teams_context_required",
                "authenticated_identity_missing",
                "tenant_not_authorized",
                "hosted_teams_help_ingress_required",
                "hosted_teams_help_scope_mismatch",
            ):
                if isinstance(_error, AgentFailure) and _error.args == (permitted,):
                    reason = permitted
                    break
            diagnostic = f" Source marker: {HELP_SOURCE_MARKER}; status: {reason}."
        await context.send_activity(
            "This task could not be completed. Authorized case context, current state, "
            "configured tools and credentials are required. No successful outcome is implied."
            + diagnostic
        )

    async def unsupported(_context: TurnContext, _state: TurnState) -> None:
        logger.warning("unsupported_activity", extra={"agent_role": role.value})

    app.add_route(
        lambda context: (
            context.activity.type == "message"
            and context.activity.channel_id is not None
            and context.activity.channel_id.channel == "msteams"
            and context.activity.conversation is not None
            and context.activity.conversation.conversation_type == "personal"
        ),
        respond,
    )
    if chat_access is not None:
        if help_scope is None:
            raise AgentFailure("hosted_teams_chat_scope_required")

        async def group_access(context: TurnContext, _state: TurnState) -> None:
            principal = help_scope.principal(
                context, tenant_id, manager_only=False, surface="groupChat"
            )
            # Never fall through to case/model/effect handlers from this surface.
            await chat_access.respond(context, principal, group_admin=True)

        app.add_route(
            lambda context: (
                context.activity.type == "message"
                and context.activity.channel_id is not None
                and context.activity.channel_id.channel == "msteams"
                and context.activity.conversation is not None
                and context.activity.conversation.conversation_type == "groupChat"
                and context.activity.recipient is not None
                and bool(context.activity.recipient.id)
                and any(
                    mention.mentioned is not None
                    and mention.mentioned.id == context.activity.recipient.id
                    for mention in context.activity.get_mentions()
                )
            ),
            group_access,
        )
    dispatcher = getattr(runtime.binding, "colleague_dispatcher", None)
    if role == Role.FRAUD and dispatcher is not None:
        from .colleague_dispatcher import ACTIVITY_NAME, FraudCollaborationDispatcher

        if not isinstance(dispatcher, FraudCollaborationDispatcher):
            raise AgentFailure("colleague_dispatcher_contract_missing")

        async def colleague_invoke(context: TurnContext, _state: TurnState) -> None:
            result = await dispatcher.dispatch(context)
            await context.send_activity(
                Activity(type="invokeResponse", value=InvokeResponse(status=200, body=result))
            )

        app.add_route(
            lambda context: (
                context.activity.type == "invoke" and context.activity.name == ACTIVITY_NAME
            ),
            colleague_invoke,
        )

        async def meeting_message(context: TurnContext, _state: TurnState) -> None:
            handler = getattr(runtime.binding, "colleague_action", None)
            if dispatcher.tools is None or handler is None:
                raise AgentFailure("colleague_actions_not_bound")
            intent = parse_action(TurnContext.remove_recipient_mention(context.activity) or "")
            if intent is None:
                raise AgentFailure("colleague_explicit_meeting_command_required")
            result = await handler(context, intent)
            await context.send_activity(
                f"Authorized request {result['request_id']}: {result['state']}. "
                "No taxpayer evidence is shared here."
            )

        async def meeting_event(context: TurnContext, _state: TurnState) -> None:
            handler = getattr(runtime.binding, "colleague_meeting_event", None)
            if dispatcher.tools is None or handler is None:
                raise AgentFailure("colleague_actions_not_bound")
            result = await handler(context)
            await context.send_activity(
                Activity(type="invokeResponse", value=InvokeResponse(status=200, body=result))
            )

        app.add_route(
            lambda context: (
                context.activity.type == "message"
                and context.activity.channel_id is not None
                and context.activity.channel_id.channel == "msteams"
                and context.activity.conversation is not None
                and context.activity.conversation.conversation_type == "groupChat"
            ),
            meeting_message,
        )
        app.add_route(
            lambda context: (
                context.activity.type == "invoke"
                and context.activity.name == "filewize.meeting.event"
            ),
            meeting_event,
        )
    app.add_route(lambda _context: True, unsupported, rank=RouteRank.LAST)


def build_app(role: Role) -> ActivityAgentServerHost:
    if not AgentConfig.from_env().is_hosted:
        raise AgentFailure("foundry_hosted_runtime_required")
    configure_diagnostics()
    settings = Settings.from_env()
    binding = load_binding(settings, role)
    # No in-process exporters or content-capturing sample middleware.
    host = ActivityAgentServerHost(
        digital_worker=True,
        configure_observability=None,
        access_log=None,
    )
    dispatcher = getattr(binding, "colleague_dispatcher", None)
    if role == Role.FRAUD and dispatcher is not None:
        from .colleague_dispatcher import bind_status

        bind_status(host.agent_app, dispatcher)
    runtime = AgentRuntime(binding, FoundryPlanner(settings.project_endpoint, settings.model))
    scope = hosted_help_scope(host, role)
    access = None
    if role == Role.FRAUD and os.environ.get("FILEWIZE_TEAMS_CHAT_ACCESS_ENABLED") == "true":
        if scope is None:
            raise AgentFailure("hosted_teams_chat_scope_required")
        access = ChatAccess(
            AccessStore(native_store_factory(settings.project_endpoint), scope.manager_id),
            settings.tenant_id,
        )
    register_handlers(
        host.agent_app,
        runtime,
        settings.tenant_id,
        role,
        help_scope=scope,
        chat_access=access,
    )
    try:
        from .chat_summary import gateway_from_env, register_chat_summary

        register_chat_summary(host.agent_app, role, settings.tenant_id, gateway_from_env())
    except Exception:
        # Additive chat feature: it must never stop the agent or its dispatch path from starting.
        logger.warning("chat_summary_not_registered", extra={"agent_role": role.value})
    if role in (Role.FRAUD, Role.VERIFICATION) and settings.notification_sender:
        from .email_notifications import register_email_notifications

        register_email_notifications(
            host.agent_app,
            role,
            (settings.notification_sender, *settings.notification_human_senders),
            settings.tenant_id,
            hosted_ingress=host.config.is_hosted,
        )
    from .dispatch_notify import create_dispatch_notifier

    host.add_route(
        "/invocations",
        invocation_handler(
            runtime,
            settings.tenant_id,
            role,
            create_dispatch_notifier(host.agent_app, role, settings.tenant_id),
        ),
        methods=["POST"],
        name="filewize_invocation",
    )
    host.add_route(
        "/invocations/docs/openapi.json",
        invocation_schema,
        methods=["GET"],
        name="filewize_invocation_schema",
    )
    return host


def main(role: Role) -> None:
    build_app(role).run()
