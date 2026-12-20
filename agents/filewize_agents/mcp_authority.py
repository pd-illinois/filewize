"""Routes a role's read/score tool calls through a Foundry Toolbox MCP endpoint.

Fraud uses its four read/score tools by default; Verification passes VERIFICATION_TOOLBOX_TOOLS.
Every tool outside the configured set, including release_hold, stays on the inner transport.

The model never reaches this transport: the deterministic runtime chooses the task, lease and
operation id. The MCP server re-verifies the caller, dispatch, lease and ledger on its own, so
nothing returned here is trusted until it validates as an Observation for the requested tool.
"""

import asyncio
import json
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from azure.ai.agentserver.core import get_request_context
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError

from .bindings import AgentFailure
from .contracts import Observation, Tool
from .tls_trust import ca_source_from_env, system_trust_context

TOOLBOX_SCOPE = "https://ai.azure.com/.default"
TOOLBOX_TOOLS = frozenset(
    {Tool.FILING_SIGNALS, Tool.DEVICE_SIGNALS, Tool.HISTORY_SIGNALS, Tool.SCORE}
)
VERIFICATION_TOOLBOX_TOOLS = frozenset(
    {
        Tool.DOCUMENTS,
        Tool.ID_EXTRACTION,
        Tool.TAMPERING,
        Tool.RISK,
        Tool.PROOFING,
        Tool.PROOFING_RESULT,
        Tool.RELEASE_EVALUATION,
        Tool.EVALUATE_HOLD_RELEASE,
        Tool.REQUEST_EXAMINER_REVIEW,
    }
)
MAX_RESPONSE_BYTES = 256_000


def validated_endpoint(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
    ):
        raise AgentFailure("invalid_toolbox_configuration")
    return value


def _leaves(error: BaseException):
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            yield from _leaves(inner)
    else:
        yield error


def _unavailable_code(error: BaseException) -> str:
    """Content-safe failure code: an HTTP status or exception class name, never a message."""
    for leaf in _leaves(error):
        if isinstance(leaf, httpx.HTTPStatusError):
            return f"toolbox_unavailable_http_{leaf.response.status_code}"
    leaf = next(_leaves(error), error)
    names = [type(leaf).__name__]
    # httpx wraps the transport failure (DNS, refused, TLS); its class is the useful discriminator.
    if leaf.__cause__ is not None:
        names.append(type(leaf.__cause__).__name__)
    kind = "_".join(re.sub(r"[^a-z0-9]", "", name.lower())[:28] for name in names)
    return f"toolbox_unavailable_{kind}" if kind.strip("_") else "toolbox_unavailable"


class ToolboxAuthority:
    """Wraps an AuthorityPort; every method but invoke() for the configured tools passes through."""

    def __init__(
        self,
        inner,
        *,
        endpoint,
        prefix="",
        client_id: UUID | None = None,
        transport=None,
        tools=TOOLBOX_TOOLS,
    ):
        if prefix and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", prefix):
            raise AgentFailure("invalid_toolbox_configuration")
        self.inner = inner
        self.endpoint = validated_endpoint(endpoint)
        self.prefix = prefix
        self.client_id = client_id
        self.transport = transport
        self.tools = frozenset(tools)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    # Runtime Protocol checks (Python 3.12+) ignore __getattr__, so the dispatch resolver that the
    # background invocation path requires must be a real attribute or admission fails closed.
    async def resolve_dispatch(self, request, role):
        return await self.inner.resolve_dispatch(request, role)

    async def _token(self):
        try:
            async with ManagedIdentityCredential(
                client_id=str(self.client_id) if self.client_id else None
            ) as credential:
                return (await credential.get_token(TOOLBOX_SCOPE)).token
        except (AzureError, ValueError):
            raise AgentFailure("toolbox_token_unavailable") from None

    async def invoke(self, task, lease, action, operation_id):
        if action.tool not in self.tools:
            return await self.inner.invoke(task, lease, action, operation_id)
        context = self.inner.context.get()
        if context is None or lease is None:
            raise AgentFailure("authority_dispatch_not_bound")
        if context.expires_at is None:
            raise AgentFailure("authority_dispatch_expiry_unconfirmed")
        remaining = (context.expires_at - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise AgentFailure("authority_dispatch_expired")
        # An agentic-identity connection resolves the agent only from the platform call id.
        platform_headers = get_request_context().platform_headers()
        if not platform_headers:
            raise AgentFailure("toolbox_call_context_missing")
        arguments = {
            "dispatch_id": str(context.invocation.dispatch_id),
            "lease": str(lease),
            "operation_id": str(operation_id),
        }
        name = f"{self.prefix}{action.tool.value}"
        try:
            # The single-use dispatch expiry is the only deadline; no separate timeout is invented.
            async with asyncio.timeout(remaining):
                token = await self._token()
                async with (
                    httpx.AsyncClient(
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept-Encoding": "identity",
                            **platform_headers,
                        },
                        timeout=None,
                        follow_redirects=False,
                        # Hosted-agent egress is platform-managed; honour its proxy settings.
                        trust_env=True,
                        verify=system_trust_context(ca_source_from_env()) or True,
                        transport=self.transport,
                    ) as client,
                    streamable_http_client(self.endpoint, http_client=client) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
        except (McpError, httpx.HTTPError, TimeoutError, OSError, ExceptionGroup) as error:
            raise AgentFailure(_unavailable_code(error)) from None
        if result.isError:
            raise AgentFailure("toolbox_tool_rejected")
        texts = [part.text for part in result.content if part.type == "text"]
        if len(texts) != 1 or len(texts[0].encode()) > MAX_RESPONSE_BYTES:
            raise AgentFailure("toolbox_response_invalid")
        try:
            observation = Observation.model_validate(json.loads(texts[0]))
        except (ValueError, ValidationError):
            raise AgentFailure("toolbox_response_invalid") from None
        if observation.tool != action.tool:
            raise AgentFailure("toolbox_response_invalid")
        return observation
