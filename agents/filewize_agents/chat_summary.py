"""Read-only Teams chat summaries of a claim's stored Fraud or Verification result.

Purely additive and chat-only: it never calls the planner, runtime, dispatch or authority binding.
A message that names a claim reference is answered from the backend's already-sanitised
examiner evidence package, fetched with the read-only ``get_package`` command over the Examiner
exchange. The backend authorizes the individual Teams sender (examiner roster plus claim
assignment); nothing said in chat, and nothing an LLM says, grants access. Hold release is never
reachable from here, and a message never reaches a model.
"""

import asyncio
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage, TransportType
from azure.servicebus.aio import ServiceBusClient
from azure.servicebus.amqp import AmqpMessageBodyType
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import (
    AgentApplication,
    RouteRank,  # pyright: ignore[reportPrivateImportUsage]
    TurnContext,
    TurnState,
)
from pydantic import ValidationError

from .contracts import Role
from .examiner_contract import (
    CLAIM_REFERENCE,
    ExaminerCommand,
    ExaminerPrincipal,
    ExaminerReply,
    ExaminerRequest,
)
from .tls_trust import ca_source_from_env, system_trust_context

logger = logging.getLogger("filewize_agents.chat_summary")

MAX_BYTES = 65536
REQUEST_WINDOW = timedelta(seconds=25)
_NAMESPACE = re.compile(r"[a-z0-9-]+\.servicebus\.windows\.net")
_QUEUE = re.compile(r"[a-zA-Z0-9._-]{1,80}")
_REFERENCE = re.compile(rf"(?<![A-Za-z0-9-])({CLAIM_REFERENCE})(?![A-Za-z0-9-])", re.IGNORECASE)
_CODE = re.compile(r"[a-z0-9_:]{1,80}")
_TAX_ID = re.compile(r"(?<!\d)\d{3}[-\s]?\d{2}[-\s]?\d{4}(?!\d)")
_TRANSPORTS = {"websocket": TransportType.AmqpOverWebsocket, "amqp": TransportType.Amqp}

SENSITIVE_ID_REPLY = (
    "Please don't share a Social Security number or taxpayer ID in chat. "
    "Give me the claim reference (for example FW-2026-ABCD1234) instead."
)
DENIED_REPLY = (
    "I can't share a summary for that reference with you. Summaries are limited to the "
    "examiner assigned to the claim."
)
UNAVAILABLE_REPLY = (
    "I couldn't retrieve that summary right now. This is not a finding about the claim; "
    "please try again shortly or use the examiner workbench."
)
NO_PACKAGE_REPLY = (
    "There is no evidence package for that claim yet, so there is nothing to summarize. "
    "Ask the Examiner Assistant to assemble it, or open the claim in the examiner workbench."
)
FOOTER = (
    "Advisory summary of stored, synthetic results; it is not a decision. A hold is released "
    "only by an authorized examiner in the workbench, and the simulator release is never a "
    "payment."
)
_GUIDANCE = {
    Role.FRAUD: (
        "I can summarize the fraud checks recorded for a claim: the risk signal, the model "
        "source, which checks ran, and the reason codes."
    ),
    Role.VERIFICATION: (
        "I can summarize the identity-verification result recorded for a claim: the checks "
        "and their outcomes, any gaps, and the routing outcome."
    ),
}
_PROMPT = (
    " Include the claim reference, for example: “summarize FW-2026-ABCD1234”. "
    "Only the examiner assigned to the claim can see its summary."
)
_FRAUD_CHECKS = ("fraud_risk", "fraud_indicators")
_VERIFICATION_SECTIONS = (
    ("Documents", "evidence"),
    ("Identity proofing", "proofing"),
    ("Policy", "policy"),
)


class ExaminerGatewayError(Exception):
    """Content-free failure code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SummaryGateway(Protocol):
    async def get_package(self, principal: ExaminerPrincipal, reference: str) -> ExaminerReply: ...


class ServiceBusSummaryGateway:
    def __init__(
        self,
        *,
        namespace: str,
        requests: str,
        replies: str,
        client_id: UUID | None = None,
        transport: str = "websocket",
        ca_source: str = "system",
    ):
        if (
            not _NAMESPACE.fullmatch(namespace)
            or not all(_QUEUE.fullmatch(name) for name in (requests, replies))
            or requests == replies
            or transport not in _TRANSPORTS
        ):
            raise ValueError("invalid_summary_gateway_configuration")
        self.namespace, self.requests, self.replies = namespace, requests, replies
        self.client_id, self.transport, self.ca_source = client_id, transport, ca_source

    @classmethod
    def from_env(cls) -> "ServiceBusSummaryGateway | None":
        values = [
            os.environ.get(name, "").strip()
            for name in (
                "FILEWIZE_SERVICEBUS_NAMESPACE",
                "FILEWIZE_EXAMINER_REQUEST_QUEUE",
                "FILEWIZE_EXAMINER_REPLY_QUEUE",
            )
        ]
        if not all(values):
            return None
        client = os.environ.get("FILEWIZE_AUTHORITY_CLIENT_ID", "").strip()
        return cls(
            namespace=values[0],
            requests=values[1],
            replies=values[2],
            client_id=UUID(client) if client else None,
            transport=os.environ.get("FILEWIZE_SERVICEBUS_TRANSPORT", "").strip().lower()
            or "websocket",
            ca_source=ca_source_from_env(),
        )

    async def get_package(self, principal: ExaminerPrincipal, reference: str) -> ExaminerReply:
        command = ExaminerCommand(name="get_package", reference=reference)
        # Deterministic per activity so a redelivered turn collapses to one backend effect.
        message_id = uuid5(
            NAMESPACE_URL,
            f"filewize-chat-summary:{principal.tenant_id}:{principal.actor_id}:"
            f"{principal.activity_id}:{command.model_dump_json()}",
        )
        expires_at = datetime.now(UTC) + REQUEST_WINDOW
        request = ExaminerRequest(
            message_id=message_id,
            invocation_id=message_id,
            principal=principal,
            command=command,
            expires_at=expires_at,
        )
        encoded = request.model_dump_json()
        if len(encoded.encode()) > MAX_BYTES:
            raise ExaminerGatewayError("summary_request_too_large")
        try:
            tls = system_trust_context(self.ca_source)
            options = {"ssl_context": tls} if tls is not None else {}
            async with (
                asyncio.timeout(REQUEST_WINDOW.total_seconds()),
                ManagedIdentityCredential(
                    client_id=str(self.client_id) if self.client_id else None,
                    logging_enable=False,
                ) as credential,
                ServiceBusClient(
                    self.namespace,
                    credential,
                    retry_total=0,
                    logging_enable=False,
                    transport_type=_TRANSPORTS[self.transport],
                    **options,
                ) as client,
                client.get_queue_sender(self.requests) as sender,
            ):
                ttl = expires_at - datetime.now(UTC)
                await sender.send_messages(
                    ServiceBusMessage(
                        encoded,
                        message_id=str(message_id),
                        correlation_id=str(message_id),
                        content_type="application/json",
                        time_to_live=ttl,
                    )
                )
                async with client.get_queue_receiver(
                    self.replies,
                    session_id=str(message_id),
                    max_wait_time=max(ttl.total_seconds(), 1),
                    prefetch_count=0,
                ) as receiver:
                    messages = await receiver.receive_messages(max_message_count=1)
                    if not messages:
                        raise ExaminerGatewayError("summary_reply_pending")
                    message = messages[0]
                    try:
                        reply = self._reply(message, request)
                    except (ExaminerGatewayError, ValidationError):
                        await receiver.dead_letter_message(message, reason="invalid_summary_reply")
                        raise ExaminerGatewayError("summary_reply_invalid") from None
                    await receiver.complete_message(message)
        except (AzureError, TimeoutError, OSError) as error:
            # Class name only: tells TLS, DNS, auth and timeout apart without any content.
            logger.warning("chat_summary_exchange_cause=%s", type(error).__name__)
            raise ExaminerGatewayError("summary_exchange_unavailable") from None
        except ExaminerGatewayError:
            raise
        except Exception as error:
            logger.warning("chat_summary_exchange_cause=%s", type(error).__name__)
            raise ExaminerGatewayError("summary_exchange_unavailable") from None
        return reply

    @staticmethod
    def _reply(message, request: ExaminerRequest) -> ExaminerReply:
        if (
            message.body_type != AmqpMessageBodyType.DATA
            or message.content_type != "application/json"
            or str(message.message_id) != str(request.message_id)
            or str(message.correlation_id) != str(request.invocation_id)
            or str(message.session_id) != str(request.message_id)
        ):
            raise ExaminerGatewayError("summary_reply_transport_mismatch")
        body = bytearray()
        for chunk in message.body:
            if not isinstance(chunk, bytes) or len(body) + len(chunk) > MAX_BYTES:
                raise ExaminerGatewayError("summary_reply_too_large")
            body.extend(chunk)
        reply = ExaminerReply.model_validate_json(body)
        if (
            reply.request_id != request.message_id
            or reply.invocation_id != request.invocation_id
            or not datetime.now(UTC) < reply.expires_at <= request.expires_at
        ):
            raise ExaminerGatewayError("summary_reply_scope_mismatch")
        return reply


def _code(value) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _codes(values) -> list[str]:
    items = values if isinstance(values, list) else []
    return [code for value in items if (code := _code(value))]


def _checks(content: dict, names: tuple[str, ...] | None = None) -> list[str]:
    sections = content.get("sections")
    found: list[str] = []
    for items in sections.values() if isinstance(sections, dict) else []:
        for item in items if isinstance(items, list) else []:
            check, status = (
                (_code(item.get("check")), _code(item.get("status")))
                if isinstance(item, dict)
                else (None, None)
            )
            if check and status and (names is None or check in names):
                if (entry := f"{check}: {status}") not in found:
                    found.append(entry)
    return found


def _section(content: dict, key: str) -> list[str]:
    sections = content.get("sections")
    items = sections.get(key) if isinstance(sections, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if (
            isinstance(item, dict)
            and (check := _code(item.get("check")))
            and (status := _code(item.get("status")))
        ):
            out.append(f"{check}: {status}")
    return out


def _bullets(label: str, values: list[str]) -> str:
    return f"- {label}: " + ("; ".join(values) if values else "none recorded")


def _header(role: Role, reference: str, package: dict, content: dict) -> list[str]:
    name = "Fraud checks" if role == Role.FRAUD else "Verification result"
    lines = [f"{name} for {reference}"]
    if package.get("current") is False:
        lines.append("Note: this package is out of date; the claim has changed since it was built.")
    if content.get("simulation") is True:
        lines.append("Simulation: results come from the demonstration simulator.")
    return lines


def format_summary(role: Role, reference: str, result: dict) -> str | None:
    """Compose the chat text from allow-listed, pattern-checked fields only; None if unusable."""
    package = result.get("package")
    content = package.get("content") if isinstance(package, dict) else None
    if not isinstance(content, dict):
        return None
    lines = _header(role, reference, package, content)
    gaps = _codes(content.get("gaps"))
    if role == Role.FRAUD:
        risk = content.get("risk") if isinstance(content.get("risk"), dict) else None
        if risk is None:
            lines.append("- Risk signal: none recorded (no fraud risk assessment in the package)")
        else:
            score = risk.get("score")
            source = _code(risk.get("source")) or "unknown"
            version = risk.get("model_version")
            version = (
                version
                if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", version)
                else "unknown"
            )
            shown = f"{score:.2f}" if isinstance(score, (int, float)) else "unavailable"
            lines.append(
                f"- Risk signal: {shown} of 1.00 (source: {source}, model {version}). "
                "It is an uncalibrated synthetic score, not a probability of fraud."
            )
            lines.append(_bullets("Reason codes", _codes(risk.get("reason_codes"))))
        lines.append(_bullets("Checks that ran", _checks(content, _FRAUD_CHECKS)))
        fraud_gaps = [gap for gap in gaps if gap.removeprefix("check:") in _FRAUD_CHECKS]
        lines.append(_bullets("Open gaps", fraud_gaps))
    else:
        for label, key in _VERIFICATION_SECTIONS:
            lines.append(_bullets(label, _section(content, key)))
        lines.append(_bullets("Gaps", gaps))
        lines.append(
            f"- Routing outcome: {_code(content.get('outcome')) or 'unknown'}; "
            f"recommendation: {_code(content.get('recommendation')) or 'unknown'}"
        )
        lines.append(_bullets("Reason codes", _codes(content.get("reason_codes"))))
    link = result.get("workbench_link")
    if isinstance(link, str) and link.startswith("https://") and len(link) <= 300:
        lines.append(f"- Workbench: {link}")
    lines.append(
        "Limits: this reads the stored package's check statuses; it does not include "
        "per-tool detail, documents or personal data."
    )
    lines.append(FOOTER)
    return "\n".join(lines)


def _message_text(activity: Activity) -> str:
    return (activity.remove_recipient_mention() or "").strip()


def _is_teams_message(activity: Activity) -> bool:
    return (
        activity.type == "message"
        and activity.channel_id is not None
        and activity.channel_id.channel == "msteams"
        and activity.conversation is not None
    )


def _plain_text(activity: Activity) -> bool:
    # Slash commands (/help, /access, /colleague, /process) keep their existing handlers.
    return not _message_text(activity).startswith("/")


def teams_direct_message(activity: Activity) -> bool:
    return (
        _is_teams_message(activity)
        and activity.conversation.conversation_type == "personal"  # type: ignore[union-attr]
        and _plain_text(activity)
    )


def teams_group_mention(activity: Activity) -> bool:
    return (
        _is_teams_message(activity)
        and activity.conversation.conversation_type in ("groupChat", "channel")  # type: ignore[union-attr]
        and activity.recipient is not None
        and bool(activity.recipient.id)
        and any(
            mention.mentioned is not None and mention.mentioned.id == activity.recipient.id
            for mention in activity.get_mentions()
        )
        and _plain_text(activity)
    )


def principal_from_teams(activity: Activity, tenant_id: UUID) -> ExaminerPrincipal | None:
    """The individual sender, never the conversation; None unless the tenant matches."""
    try:
        sender = activity.from_property
        if (
            sender is None
            or not sender.aad_object_id
            or activity.conversation is None
            or UUID(str(activity.conversation.tenant_id)) != tenant_id
            or not activity.id
        ):
            return None
        return ExaminerPrincipal(
            tenant_id=tenant_id,
            actor_id=UUID(sender.aad_object_id),
            conversation_id=activity.conversation.id,
            activity_id=activity.id,
        )
    except (ValueError, ValidationError):
        return None


class ChatSummary:
    def __init__(self, role: Role, tenant_id: UUID, gateway: SummaryGateway):
        self.role, self.tenant_id, self.gateway = role, tenant_id, gateway

    async def reply_text(self, activity: Activity) -> str:
        text = _message_text(activity)
        if _TAX_ID.search(text):
            return SENSITIVE_ID_REPLY
        match = _REFERENCE.search(text)
        if match is None:
            return _GUIDANCE[self.role] + _PROMPT
        principal = principal_from_teams(activity, self.tenant_id)
        if principal is None:
            return DENIED_REPLY
        reference = match.group(1).upper()
        try:
            reply = await self.gateway.get_package(principal, reference)
        except (ExaminerGatewayError, ValidationError):
            logger.warning("chat_summary_unavailable", extra={"agent_role": self.role.value})
            return UNAVAILABLE_REPLY
        if reply.status == "rejected":
            logger.info(
                "chat_summary_rejected", extra={"agent_role": self.role.value, "code": reply.error}
            )
            if reply.error == "examiner_package_not_found":
                return NO_PACKAGE_REPLY
            if reply.error in (
                "examiner_not_authorized",
                "examiner_case_not_found",
                "examiner_case_ambiguous",
            ):
                return DENIED_REPLY
            return UNAVAILABLE_REPLY
        text = format_summary(self.role, reference, reply.result or {})
        if text is None:
            return UNAVAILABLE_REPLY
        logger.info("chat_summary_answered", extra={"agent_role": self.role.value})
        return text

    async def respond(self, context: TurnContext, _state: TurnState) -> None:
        # Own failure handling: a summary problem must never surface as a case-task failure.
        try:
            text = await self.reply_text(context.activity)
        except Exception:
            logger.error("chat_summary_failed", extra={"agent_role": self.role.value})
            text = UNAVAILABLE_REPLY
        await context.send_activity(text)


def _safe(selector):
    # A selector bug must never block routing of other activities (e.g. case dispatch).
    def wrapped(activity: Activity) -> bool:
        try:
            return bool(selector(activity))
        except Exception:
            return False

    return wrapped


def register_chat_summary(
    app: AgentApplication[TurnState], role: Role, tenant_id: UUID, gateway: SummaryGateway | None
) -> bool:
    """Adds the two chat routes ahead of the existing ones; False (no change) when unconfigured."""
    if gateway is None or role not in _GUIDANCE:
        return False
    handler = ChatSummary(role, tenant_id, gateway)
    for matcher in (_safe(teams_direct_message), _safe(teams_group_mention)):
        app.add_route(
            lambda context, matcher=matcher: matcher(context.activity),
            handler.respond,
            rank=RouteRank.FIRST,
        )
    return True


def gateway_from_env() -> ServiceBusSummaryGateway | None:
    """None when unconfigured or invalid, so an agent never fails to start because of this."""
    try:
        return ServiceBusSummaryGateway.from_env()
    except Exception:
        logger.warning("chat_summary_configuration_invalid")
        return None
