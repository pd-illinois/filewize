"""Host the Examiner Assistant on the Foundry Activity protocol."""

import logging
import re
from functools import partial

from aiohttp import ClientError
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import configure_observability
from microsoft_agents.hosting.core import (
    AgentApplication,
    RouteRank,  # pyright: ignore[reportPrivateImportUsage]
    TurnContext,
    TurnState,
)
from pydantic import ValidationError

from .activity_routing import selector, teams_direct_message, teams_group_mention
from .assistant import Settings, answer
from .examiner_contract import ExaminerPrincipal
from .examiner_tools import build_tools
from .gateway import ExaminerGateway, ServiceBusExaminerGateway
from .guard import SENSITIVE_ID_REPLY, contains_tax_identifier

logger = logging.getLogger(__name__)

FAILURE_REPLY = (
    "Sorry, I couldn't answer that right now, and I won't guess. Please try again later or "
    "use the examiner workbench."
)
EMPTY_REPLY = (
    "I'm the Filewize Examiner Assistant. Give me a claim reference (for example "
    "FW-2026-ABC12345) and I can: assemble the evidence package from the Fraud, Verification and "
    "policy results; give an advisory recommendation (recommend release review, recommend "
    "retaining the hold, or needs more evidence) with reason codes and gaps; report the "
    "examiner decision status; and build the Word case summary. I never decide or release a hold; "
    "you do that in the examiner workbench."
)
CAPABILITY_QUESTIONS = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "help",
        "help me",
        "what can you do",
        "what can you help with",
        "what can you help me with",
        "what do you do",
        "how can you help",
        "how can you help me",
        "what are your capabilities",
    }
)


def asks_capabilities(message: str) -> bool:
    return " ".join(re.sub(r"[^a-z ]", "", message.lower()).split()) in CAPABILITY_QUESTIONS


PRIVATE_ONLY_REPLY = "I couldn't verify who is asking, so I can't share claim details here."


def teams_principal(activity) -> ExaminerPrincipal | None:
    """The sender's identity from the authenticated Activity.

    In a group the principal is still the individual sender, never the group, so the backend
    roster and assignment check applies to the person who asked.
    """
    conversation, sender = activity.conversation, activity.from_property
    if not (teams_direct_message(activity) or teams_group_mention(activity)) or sender is None:
        return None
    try:
        return ExaminerPrincipal(
            tenant_id=conversation.tenant_id,
            actor_id=sender.aad_object_id,
            conversation_id=conversation.id,
            activity_id=activity.id,
        )
    except ValidationError:
        return None


def register_handlers(
    agent: AgentApplication[TurnState],
    settings: Settings,
    gateway: ExaminerGateway | None = None,
) -> None:
    async def send_reply(context: TurnContext, text: str) -> None:
        try:
            await context.send_activity(text)
        except (ClientError, TimeoutError):
            logger.exception("Failed to send Teams reply")

    @agent.error
    async def on_error(context: TurnContext, error: Exception) -> None:
        # Never log message content.
        logger.error("Failed to answer an examiner message", exc_info=error)
        await send_reply(context, FAILURE_REPLY)

    async def respond(context: TurnContext, _state: TurnState) -> None:
        message = (TurnContext.remove_recipient_mention(context.activity) or "").strip()
        if not message or asks_capabilities(message):
            await send_reply(context, EMPTY_REPLY)
            return
        if contains_tax_identifier(message):
            await send_reply(context, SENSITIVE_ID_REPLY)
            return
        principal = teams_principal(context.activity) if gateway is not None else None
        if gateway is None or principal is None:
            await send_reply(context, PRIVATE_ONLY_REPLY)
            return
        logger.info("Answering an examiner message")
        in_group = not teams_direct_message(context.activity)
        await send_reply(
            context,
            await answer(settings, message, build_tools(gateway, principal), group=in_group),
        )

    agent.add_route(selector(teams_direct_message), respond)
    agent.add_route(selector(teams_group_mention), respond)

    async def on_unhandled(context: TurnContext, _state: TurnState) -> None:
        logger.info("Ignoring unsupported activity type=%s", context.activity.type)

    agent.add_route(lambda _context: True, on_unhandled, rank=RouteRank.LAST)


def build_app() -> ActivityAgentServerHost:
    settings = Settings.from_env()
    host = ActivityAgentServerHost(
        digital_worker=True,
        configure_observability=partial(
            configure_observability,
            instrumentation_options={"openai_agents": {"enabled": False}},
        ),
    )
    register_handlers(host.agent_app, settings, ServiceBusExaminerGateway.from_env())
    return host


def main() -> None:
    host = build_app()
    logger.info("Starting Filewize Examiner Assistant")
    host.run()
