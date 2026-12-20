"""Managed-identity role-queue transport; requires approved exclusive Azure RBAC."""

import asyncio
import errno
import logging
import os
import re
import socket
import ssl
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from azure.servicebus import ServiceBusMessage, TransportType
from azure.servicebus.aio import ServiceBusClient
from azure.servicebus.amqp import AmqpMessageBodyType
from pydantic import ValidationError

from .authority_binding import ProtectedAgentBinding
from .authority_exchange import AuthorityReply, AuthorityRequest
from .bindings import AgentFailure
from .colleague import ColleagueReply, ColleagueRequest
from .colleague_actions import ActionRequest
from .contracts import Observation, Role, Usage
from .fraud_collaboration_config import collaboration_setting
from .invocations import (
    DispatchAdmission,
    InvocationAdmission,
    InvocationRequest,
    failure_code,
    validate_admission,
)
from .tls_trust import CA_SOURCES, DEFAULT_CA_SOURCE, ca_source_from_env, system_trust_context

logger = logging.getLogger("filewize_agents")

# Hosted-agent egress may block raw AMQP (5671); websocket uses 443. Set to "amqp" to revert.
_TRANSPORTS = {"websocket": TransportType.AmqpOverWebsocket, "amqp": TransportType.Amqp}
_DEFAULT_TRANSPORT = "websocket"


def _tls_options(ca_source: str) -> dict:
    context = system_trust_context(ca_source)
    return {} if context is None else {"ssl_context": context}


# Message fragments mapped to fixed tokens. The message text itself is never logged.
_CAUSE_HINTS = (
    ("name or service not known", "dns"),
    ("getaddrinfo", "dns"),
    ("name resolution", "dns"),
    ("nodename nor servname", "dns"),
    ("timed out", "timeout"),
    ("timeout", "timeout"),
    ("refused", "conn_refused"),
    ("unreachable", "net_unreachable"),
    ("reset by peer", "conn_reset"),
    ("certificate", "tls"),
    ("ssl", "tls"),
    ("proxy", "proxy"),
    ("unauthorized", "unauthorized"),
    ("forbidden", "forbidden"),
    ("aadsts", "entra_token"),
    ("managed identity", "msi"),
    ("imds", "msi"),
    ("identity endpoint", "msi"),
    ("websocket", "websocket"),
    ("self signed", "self_signed"),
    ("self-signed", "self_signed"),
    ("local issuer", "unknown_ca"),
    ("handshake", "handshake"),
    ("hostname", "hostname"),
    ("expired", "expired"),
    ("wrong version", "tls_version"),
    ("eof", "eof"),
    ("connection closed", "closed"),
    ("errno", "errno"),
)
_LINK_ATTRIBUTES = ("error", "inner_exception", "exception")
_NAME = re.compile(r"[A-Za-z0-9_]{1,60}")


def _linked_exceptions(failure: BaseException):
    """Wrapped errors: SDK wrappers keep the socket or TLS error in attributes, not __cause__."""
    for attribute in _LINK_ATTRIBUTES:
        try:
            value = getattr(failure, attribute, None)
        except Exception:
            value = None
        if isinstance(value, BaseException):
            yield value
    cause = failure.__cause__ or (None if failure.__suppress_context__ else failure.__context__)
    if cause is not None:
        yield cause


def _error_tokens(failure: BaseException) -> list[str]:
    """Socket errno name and TLS reason or verify code only; never message text."""
    tokens: list[str] = []
    if isinstance(failure, OSError) and failure.errno in errno.errorcode:
        tokens.append(f"errno={errno.errorcode[failure.errno]}")
    if isinstance(failure, ssl.SSLError):
        reason = re.sub(r"[^A-Z0-9_]", "", str(getattr(failure, "reason", "") or "").upper())
        if reason:
            tokens.append(f"ssl_reason={reason[:40]}")
        verify_code = getattr(failure, "verify_code", None)
        if isinstance(verify_code, int):
            tokens.append(f"verify_code={verify_code}")
    return tokens


def _cause_chain(failure: BaseException) -> tuple[str, str, str]:
    """Return exception class names, fixed hint tokens and errno/TLS tokens, no messages."""
    names: list[str] = []
    details: list[str] = []
    hints: set[str] = set()
    seen: set[int] = set()
    pending: list[BaseException] = [failure]
    while pending and len(names) < 8:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        name = type(current).__name__
        names.append(name if _NAME.fullmatch(name) else "Unnamed")
        details.extend(f"{len(names) - 1}.{token}" for token in _error_tokens(current))
        text = str(current).lower()
        hints.update(token for fragment, token in _CAUSE_HINTS if fragment in text)
        pending.extend(_linked_exceptions(current))
    return ">".join(names), ",".join(sorted(hints)) or "none", ",".join(details) or "none"


_PROBE_TIMEOUT_SECONDS = 3.0
_ISSUER_UNSAFE = re.compile(r"[^A-Za-z0-9 _.-]")


def _issuer_name(certificate: dict) -> str:
    fields = {key: value for rdn in certificate.get("issuer", ()) for key, value in rdn}
    name = fields.get("commonName") or fields.get("organizationName") or ""
    return _ISSUER_UNSAFE.sub("_", name)[:60] or "none"


def _unverified_issuer(host: str) -> str:
    """Issuer of the certificate presented, read without trusting it, to spot a TLS proxy."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID

        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with (
            socket.create_connection((host, 443), timeout=_PROBE_TIMEOUT_SECONDS) as raw,
            context.wrap_socket(raw, server_hostname=host) as tls,
        ):
            der = tls.getpeercert(binary_form=True)
        issuer = x509.load_der_x509_certificate(der).issuer
        for oid in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME):
            values = issuer.get_attributes_for_oid(oid)
            if values:
                return _ISSUER_UNSAFE.sub("_", str(values[0].value))[:60] or "none"
    except Exception:
        pass
    return "none"


def _tls_probe(host: str) -> tuple[str, str, str, str, str]:
    """One verified TLS handshake: stage reached, outcome, exception class, tokens, issuer."""
    stage = "dns"
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        stage = "tcp"
        with socket.create_connection((host, 443), timeout=_PROBE_TIMEOUT_SECONDS) as raw:
            stage = "tls"
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
                return "ok", "ok", "none", "none", _issuer_name(tls.getpeercert())
    except Exception as failure:
        name = type(failure).__name__
        tokens = ",".join(_error_tokens(failure)) or "none"
        issuer = _unverified_issuer(host) if stage == "tls" else "none"
        return stage, "fail", name if _NAME.fullmatch(name) else "Unnamed", tokens, issuer


def _probe_hosts(namespace: str) -> list[str]:
    hosts = [namespace, "login.microsoftonline.com", "management.azure.com"]
    foundry = (os.environ.get("FILEWIZE_TOOLBOX_ENDPOINT") or "").split("/")[2:3]
    if foundry and re.fullmatch(r"[a-z0-9.-]{1,120}", foundry[0]):
        hosts.append(foundry[0])
    return hosts


async def _log_tls_probes(role: str, namespace: str) -> None:
    """Failure-only diagnosis: does TLS to Service Bus fail, or all egress? Never raises."""
    try:
        hosts = _probe_hosts(namespace)
        results = await asyncio.wait_for(
            asyncio.gather(*(asyncio.to_thread(_tls_probe, host) for host in hosts)),
            timeout=_PROBE_TIMEOUT_SECONDS * 2,
        )
    except Exception:
        return
    for host, (stage, outcome, exception, tokens, issuer) in zip(hosts, results, strict=True):
        logger.warning(
            "authority_tls_probe role=%s host=%s stage=%s outcome=%s exception=%s "
            "detail=%s issuer=%s",
            role,
            host,
            stage,
            outcome,
            exception,
            tokens,
            issuer,
        )


@dataclass(frozen=True)
class _DispatchContext:
    invocation: InvocationRequest
    expires_at: datetime | None = None


class ServiceBusAuthority:
    def __init__(
        self,
        *,
        role: Role,
        namespace: str,
        requests: str,
        replies: str,
        client_id: UUID | None = None,
        transport: str = _DEFAULT_TRANSPORT,
        ca_source: str = DEFAULT_CA_SOURCE,
    ):
        if transport not in _TRANSPORTS or ca_source not in CA_SOURCES:
            raise AgentFailure("invalid_servicebus_transport_configuration")
        if (
            not re.fullmatch(r"[a-z0-9-]+\.servicebus\.windows\.net", namespace)
            or not all(re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", name) for name in (requests, replies))
            or requests == replies
        ):
            raise AgentFailure("invalid_authority_queue_configuration")
        self.role = role
        self.namespace = namespace
        self.requests = requests
        self.replies = replies
        self.client_id = client_id
        self.transport = transport
        self.ca_source = ca_source
        self.context: ContextVar[_DispatchContext | None] = ContextVar(
            "filewize_servicebus_dispatch", default=None
        )

    async def resolve(self, principal, role):
        # Teams sender context needs independently verified original-actor attestation.
        self.context.set(None)
        raise AgentFailure("activity_authority_attestation_not_bound")

    async def _exchange(self, operation, *, message_id=None, task=None, **fields):
        context = self.context.get()
        if context is None:
            raise AgentFailure("authority_dispatch_not_bound")
        now = datetime.now(UTC)
        # Service Bus needs a finite TTL; 1 day matches the workflow command TTL. Later operations
        # are capped by the task and dispatch expiry, which are the real bounds.
        expires = now + timedelta(days=1)
        if task is not None:
            expires = min(expires, task.expires_at)
        if operation != "resolve_dispatch":
            if context.expires_at is None:
                raise AgentFailure("authority_dispatch_expiry_unconfirmed")
            expires = min(expires, context.expires_at)
        if expires <= now:
            raise AgentFailure("authority_dispatch_expired")
        invocation = context.invocation
        request = AuthorityRequest(
            message_id=message_id or uuid4(),
            invocation_id=invocation.invocation_id,
            dispatch_id=invocation.dispatch_id,
            expires_at=expires,
            operation=operation,
            task=task,
            **fields,
        )
        return await self._roundtrip(request)

    async def colleague_command(self, principal, command, *, cursor=None, limit=10, notice=None):
        self.context.set(None)
        if (
            self.role != Role.FRAUD
            or self.client_id is None
            or collaboration_setting("ENABLED") != "true"
        ):
            raise AgentFailure("colleague_hired_transport_not_configured")
        request_id = (
            uuid5(
                NAMESPACE_URL,
                f"filewize-colleague:{principal.tenant_id}:{principal.actor_id}:"
                f"{principal.activity_id}:{command.model_dump_json()}:{cursor}",
            )
            if principal
            else uuid4()
        )
        return await self._roundtrip(
            ColleagueRequest(
                message_id=request_id,
                invocation_id=request_id,
                principal=principal,
                command=command,
                cursor=cursor,
                limit=limit,
                notice=notice,
                expires_at=datetime.now(UTC) + timedelta(seconds=15),
            )
        )

    async def _roundtrip(self, request):
        encoded = request.model_dump_json()
        if len(encoded.encode()) > 65536:
            raise AgentFailure("authority_request_too_large")
        if request.expires_at <= datetime.now(UTC):
            raise AgentFailure("authority_request_expired")
        try:
            async with (
                asyncio.timeout_at(
                    asyncio.get_running_loop().time()
                    + (request.expires_at - datetime.now(UTC)).total_seconds()
                ),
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
                ttl = request.expires_at - datetime.now(UTC)
                if ttl <= timedelta(0):
                    raise AgentFailure("authority_request_expired")
                await sender.send_messages(
                    ServiceBusMessage(
                        encoded,
                        message_id=str(request.message_id),
                        correlation_id=str(request.invocation_id),
                        content_type="application/json",
                        time_to_live=ttl,
                    )
                )
                async with client.get_queue_receiver(
                    self.replies,
                    session_id=str(request.message_id),
                    max_wait_time=ttl.total_seconds(),
                    prefetch_count=0,
                ) as receiver:
                    messages = await receiver.receive_messages(max_message_count=1)
                    if not messages:
                        raise AgentFailure("authority_reply_pending")
                    message = messages[0]
                    try:
                        reply = self._reply(message, request)
                    except (AgentFailure, ValidationError):
                        await receiver.dead_letter_message(
                            message, reason="invalid_authority_reply"
                        )
                        raise AgentFailure("authority_reply_invalid") from None
                    await receiver.complete_message(message)
        except (AzureError, TimeoutError) as failure:
            # Credential, queue-open, send and receive failures all land here; the class name
            # (for example ClientAuthenticationError) is the only non-secret discriminator.
            operation = getattr(request, "operation", "colleague")
            logger.warning(
                "authority_exchange_failed role=%s operation=%s exception=%s",
                self.role.value,
                operation,
                type(failure).__name__,
            )
            chain, hint, detail = _cause_chain(failure)
            logger.warning(
                "authority_exchange_cause role=%s operation=%s transport=%s chain=%s hint=%s "
                "detail=%s",
                self.role.value,
                operation,
                self.transport,
                chain,
                hint,
                detail,
            )
            await _log_tls_probes(self.role.value, self.namespace)
            raise AgentFailure("authority_exchange_unavailable") from None
        if reply.status != "committed":
            if reply.error == "provider_not_admitted":
                raise AgentFailure("provider_not_admitted")
            raise AgentFailure("authority_rejected")
        if reply.result is None:
            raise AgentFailure("authority_acknowledgment_missing")
        return reply.result

    async def colleague_action(self, request: ActionRequest):
        self.context.set(None)
        if (
            self.role != Role.FRAUD
            or self.client_id is None
            or collaboration_setting("ENABLED") != "true"
        ):
            raise AgentFailure("colleague_hired_transport_not_configured")
        return await self._roundtrip(request)

    @staticmethod
    def _reply(message, request):
        if (
            message.body_type != AmqpMessageBodyType.DATA
            or message.content_type != "application/json"
            or str(message.message_id) != str(request.message_id)
            or str(message.correlation_id) != str(request.invocation_id)
            or str(message.session_id) != str(request.message_id)
        ):
            raise AgentFailure("authority_reply_transport_mismatch")
        body = bytearray()
        for chunk in message.body:
            if not isinstance(chunk, bytes) or len(body) + len(chunk) > 65536:
                raise AgentFailure("authority_reply_too_large")
            body.extend(chunk)
        reply = (
            ColleagueReply.model_validate_json(body)
            if isinstance(request, (ColleagueRequest, ActionRequest))
            else AuthorityReply.model_validate_json(body)
        )
        if (
            reply.request_id != request.message_id
            or reply.invocation_id != request.invocation_id
            or (isinstance(request, AuthorityRequest) and reply.dispatch_id != request.dispatch_id)
            or not datetime.now(UTC) < reply.expires_at <= request.expires_at
        ):
            raise AgentFailure("authority_reply_scope_mismatch")
        return reply

    async def resolve_dispatch(self, request, role):
        self.context.set(None)
        if role != self.role:
            raise AgentFailure("authority_role_mismatch")
        self.context.set(_DispatchContext(request))
        try:
            result = await self._exchange("resolve_dispatch")
            bound = DispatchAdmission.model_validate(result)
            admission = validate_admission(
                InvocationAdmission(
                    principal=bound.principal,
                    task=bound.task,
                    claim_reference=bound.claim_reference,
                )
            )
            if (
                bound.dispatch_expires_at <= datetime.now(UTC)
                or bound.dispatch_expires_at > admission.task.expires_at
                or admission.task.role != role
                or admission.principal.tenant_id != admission.task.tenant_id
                or admission.principal.actor_id != admission.task.actor_id
                or admission.principal.activity_id != str(request.invocation_id)
            ):
                raise AgentFailure("authority_dispatch_scope_mismatch")
            self.context.set(_DispatchContext(request, bound.dispatch_expires_at))
            return admission
        except (AgentFailure, ValidationError) as failure:
            logger.warning(
                "authority_dispatch_failed role=%s exception=%s code=%s",
                self.role.value,
                type(failure).__name__,
                failure_code(failure),
            )
            self.context.set(None)
            raise AgentFailure("authority_dispatch_unconfirmed") from None

    async def begin(self, task, invocation_id):
        context = self.context.get()
        if context is None or str(context.invocation.invocation_id) != invocation_id:
            raise AgentFailure("authority_invocation_mismatch")
        result = await self._exchange("begin", task=task)
        if set(result) != {"lease"}:
            raise AgentFailure("authority_lease_unconfirmed")
        try:
            return UUID(result["lease"])
        except (ValueError, TypeError):
            raise AgentFailure("authority_lease_unconfirmed") from None

    async def assert_current(self, task, lease):
        if await self._exchange("assert_current", task=task, lease=lease) != {}:
            raise AgentFailure("authority_current_unconfirmed")

    async def reserve(self, task, lease, reservation_id, charge):
        result = await self._exchange(
            "reserve", task=task, lease=lease, operation_id=reservation_id, charge=charge
        )
        try:
            return Usage.model_validate(result)
        except ValidationError:
            raise AgentFailure("authority_budget_unconfirmed") from None

    async def invoke(self, task, lease, action, operation_id):
        result = await self._exchange(
            "invoke", task=task, lease=lease, operation_id=operation_id, action=action
        )
        try:
            return Observation.model_validate(result)
        except ValidationError:
            raise AgentFailure("authority_tool_unconfirmed") from None

    async def commit(self, task, lease, completion):
        result = await self._exchange("commit", task=task, lease=lease, completion=completion)
        if result != {"result_id": str(completion.result_id)}:
            raise AgentFailure("authority_commit_unconfirmed")
        return completion.result_id


def create_binding(*, role):
    def required(name):
        value = os.environ.get(name, "").strip()
        if not value:
            raise AgentFailure(f"missing_configuration:{name}")
        return value

    # Omission selects the current hosted instance, never the project identity.
    configured_client = os.environ.get("FILEWIZE_AUTHORITY_CLIENT_ID", "").strip()
    try:
        client_id = UUID(configured_client) if configured_client else None
    except ValueError:
        raise AgentFailure("invalid_authority_identity_configuration") from None
    authority = ServiceBusAuthority(
        role=role,
        namespace=required("FILEWIZE_SERVICEBUS_NAMESPACE"),
        requests=required("FILEWIZE_AUTHORITY_REQUEST_QUEUE"),
        replies=required("FILEWIZE_AUTHORITY_REPLY_QUEUE"),
        client_id=client_id,
        transport=os.environ.get("FILEWIZE_SERVICEBUS_TRANSPORT", "").strip().lower()
        or _DEFAULT_TRANSPORT,
        ca_source=ca_source_from_env(),
    )
    dispatcher = None
    toolbox = os.environ.get("FILEWIZE_TOOLBOX_ENDPOINT", "").strip()
    if role == Role.FRAUD and collaboration_setting("ENABLED") == "true":
        from .colleague_dispatcher import create_dispatcher

        dispatcher = create_dispatcher(authority)
    if role in (Role.FRAUD, Role.VERIFICATION) and toolbox:
        from .mcp_authority import TOOLBOX_TOOLS, VERIFICATION_TOOLBOX_TOOLS, ToolboxAuthority

        authority = ToolboxAuthority(
            authority,
            endpoint=toolbox,
            prefix=os.environ.get("FILEWIZE_TOOLBOX_TOOL_PREFIX", "").strip(),
            client_id=client_id,
            tools=TOOLBOX_TOOLS if role == Role.FRAUD else VERIFICATION_TOOLBOX_TOOLS,
        )
    return ProtectedAgentBinding(role=role, authority=authority, colleague_dispatcher=dispatcher)
