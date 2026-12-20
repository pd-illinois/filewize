"""Authenticated Service Bus gateway to the backend Examiner Assistant exchange.

The agent sends a fixed command (a claim reference) plus the Teams principal and receives the
advisory evidence package. The backend authorizes by the exclusive queue RBAC of the hired
workload plus the examiner roster and claim assignment, and trusts nothing the model says.
"""

import asyncio
import logging
import os
import re
import ssl
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage, TransportType
from azure.servicebus.aio import ServiceBusClient
from azure.servicebus.amqp import AmqpMessageBodyType
from pydantic import ValidationError

from .examiner_contract import (
    ExaminerCommand,
    ExaminerPrincipal,
    ExaminerReply,
    ExaminerRequest,
)

MAX_BYTES = 65536
REQUEST_WINDOW = timedelta(seconds=25)
_QUEUE = re.compile(r"[a-zA-Z0-9._-]{1,80}")
_NAMESPACE = re.compile(r"[a-z0-9-]+\.servicebus\.windows\.net")

logger = logging.getLogger(__name__)

# The hosted egress refuses raw AMQP (5671) and re-signs TLS with a proxy CA that is in the system
# store but not in certifi. Websocket uses 443; verification stays on and only the trust source
# changes. FILEWIZE_SERVICEBUS_TRANSPORT=amqp and FILEWIZE_TLS_CA_SOURCE=certifi revert each.
_TRANSPORTS = {"websocket": TransportType.AmqpOverWebsocket, "amqp": TransportType.Amqp}
_CA_SOURCES = ("system", "certifi")


def _transport_from_env() -> str:
    value = os.environ.get("FILEWIZE_SERVICEBUS_TRANSPORT", "").strip().lower() or "websocket"
    if value not in _TRANSPORTS:
        raise ValueError("FILEWIZE_SERVICEBUS_TRANSPORT must be websocket or amqp.")
    return value


def _ca_source_from_env() -> str:
    value = os.environ.get("FILEWIZE_TLS_CA_SOURCE", "").strip().lower() or "system"
    if value not in _CA_SOURCES:
        raise ValueError("FILEWIZE_TLS_CA_SOURCE must be system or certifi.")
    return value


def _tls_options(ca_source: str) -> dict:
    if ca_source == "certifi":
        return {}
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if context.cert_store_stats()["x509_ca"] < 1 and not (
        paths.capath and os.path.isdir(paths.capath) and os.listdir(paths.capath)
    ):
        raise ExaminerGatewayError("system_ca_bundle_unavailable")
    return {"ssl_context": context}


class ExaminerGatewayError(Exception):
    """A safe, content-free failure code; never carries message or case data."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ExaminerGateway(Protocol):
    async def request(
        self, principal: ExaminerPrincipal, command: ExaminerCommand
    ) -> ExaminerReply: ...


class ServiceBusExaminerGateway:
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
            or ca_source not in _CA_SOURCES
        ):
            raise ValueError("Invalid Examiner Assistant Service Bus configuration.")
        self.namespace, self.requests, self.replies, self.client_id = (
            namespace,
            requests,
            replies,
            client_id,
        )
        self.transport, self.ca_source = transport, ca_source

    @classmethod
    def from_env(cls) -> "ServiceBusExaminerGateway | None":
        """None when unconfigured (evidence tools are then unavailable); partial config errors."""
        names = (
            "FILEWIZE_SERVICEBUS_NAMESPACE",
            "FILEWIZE_EXAMINER_REQUEST_QUEUE",
            "FILEWIZE_EXAMINER_REPLY_QUEUE",
        )
        values = [os.environ.get(name, "").strip() for name in names]
        if not any(values):
            return None
        if not all(values):
            raise ValueError("Set all of " + ", ".join(names) + " or none of them.")
        client = os.environ.get("FILEWIZE_AUTHORITY_CLIENT_ID", "").strip()
        # Omission selects the current hosted instance identity, never the project identity.
        return cls(
            namespace=values[0],
            requests=values[1],
            replies=values[2],
            client_id=UUID(client) if client else None,
            transport=_transport_from_env(),
            ca_source=_ca_source_from_env(),
        )

    async def request(
        self, principal: ExaminerPrincipal, command: ExaminerCommand
    ) -> ExaminerReply:
        # Deterministic per activity and command so a redelivered turn collapses to one effect.
        message_id = uuid5(
            NAMESPACE_URL,
            f"filewize-examiner:{principal.tenant_id}:{principal.actor_id}:"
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
            raise ExaminerGatewayError("examiner_request_too_large")
        try:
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
                    **_tls_options(self.ca_source),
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
                        raise ExaminerGatewayError("examiner_reply_pending")
                    message = messages[0]
                    try:
                        reply = self._reply(message, request)
                    except (ExaminerGatewayError, ValidationError):
                        await receiver.dead_letter_message(message, reason="invalid_examiner_reply")
                        raise ExaminerGatewayError("examiner_reply_invalid") from None
                    await receiver.complete_message(message)
        except (AzureError, TimeoutError) as error:
            # Class name only: enough to tell TLS, DNS, auth and timeout apart without content.
            logger.warning("examiner_exchange_cause=%s", type(error).__name__)
            raise ExaminerGatewayError("examiner_exchange_unavailable") from None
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
            raise ExaminerGatewayError("examiner_reply_transport_mismatch")
        body = bytearray()
        for chunk in message.body:
            if not isinstance(chunk, bytes) or len(body) + len(chunk) > MAX_BYTES:
                raise ExaminerGatewayError("examiner_reply_too_large")
            body.extend(chunk)
        reply = ExaminerReply.model_validate_json(body)
        if (
            reply.request_id != request.message_id
            or reply.invocation_id != request.invocation_id
            or not datetime.now(UTC) < reply.expires_at <= request.expires_at
        ):
            raise ExaminerGatewayError("examiner_reply_scope_mismatch")
        return reply
