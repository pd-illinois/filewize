"""Host the TaxPayer Help Agent on the Foundry Activity protocol."""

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
from .gateway import HelpGateway, ServiceBusHelpGateway
from .guard import SENSITIVE_ID_REPLY, contains_tax_identifier
from .help_contract import HelpPrincipal
from .help_tools import build_tools
from .invocations import invocation_handler
from .toolbox import Settings, answer

logger = logging.getLogger(__name__)

FAILURE_REPLY = (
    "Sorry, I couldn't answer that right now, and I won't guess. Please try again later or "
    "use the secure taxpayer portal to reach your assigned examiner."
)
EMPTY_REPLY = (
    "I'm the Filewize TaxPayer Help Agent. I can answer general Pennsylvania personal income tax "
    "questions with sources from pa.gov guidance: PA-40 filing instructions, who must file, "
    "deductions and credits, Tax Forgiveness, withholding, estimated payments and penalties, and "
    "how to spot refund-scam phishing. In a private chat with me I can also show your claim's "
    "status and filing progress, what is needed next (documents or identity verification through "
    "the secure portal), which documents we have received, and pass a question to your assigned "
    'examiner if you ask. This is general information, not tax or legal advice. Try: "Who has '
    'to file a PA tax return?" or, in a private chat, "What is the status of my claim?"'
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
        "what can you answer",
        "what do you do",
        "how can you help",
        "how can you help me",
        "what are your capabilities",
    }
)


def asks_capabilities(message: str) -> bool:
    return " ".join(re.sub(r"[^a-z ]", "", message.lower()).split()) in CAPABILITY_QUESTIONS


def teams_principal(activity) -> HelpPrincipal | None:
    """The sender's identity from the authenticated Activity; only in a private 1:1 chat.

    Claim status is personal, so group chats and channels never get the status tools.
    """
    conversation, sender = activity.conversation, activity.from_property
    if not teams_direct_message(activity) or sender is None:
        return None
    try:
        return HelpPrincipal(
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
    gateway: HelpGateway | None = None,
) -> None:
    async def send_reply(context: TurnContext, text: str) -> None:
        try:
            await context.send_activity(text)
        except (ClientError, TimeoutError):
            logger.exception("Failed to send Teams reply")

    @agent.error
    async def on_error(context: TurnContext, error: Exception) -> None:
        # Never log message content; it may contain taxpayer information.
        logger.error("Failed to answer using the Foundry Toolbox", exc_info=error)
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
        status_tools = build_tools(gateway, principal) if gateway and principal else []
        logger.info("Answering a Teams message")
        await send_reply(context, await answer(settings, message, status_tools))

    for matcher in (teams_direct_message, teams_group_mention):
        agent.add_route(selector(matcher), respond)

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
    register_handlers(host.agent_app, settings, ServiceBusHelpGateway.from_env())
    host.add_route(
        "/invocations",
        invocation_handler(settings),
        methods=["POST"],
        name="filewize_portal_chat",
    )
    return host


def main() -> None:
    host = build_app()
    logger.info("Starting Filewize TaxPayer Help Agent")
    host.run()
