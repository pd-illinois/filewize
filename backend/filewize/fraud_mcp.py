"""Read-only Fraud tools served over MCP for the Foundry Toolbox.

The Toolbox reaches this server as the agent (or project) identity and forwards no case,
taxpayer or lease context, so the caller token proves only the workload. Case authority comes
from the persisted dispatch and the single-use lease the hosted runtime obtained through the
Service Bus authority; every call then runs the same AgentAuthority.invoke path (allow-list,
operation binding, idempotent ledger, evidence admission, audit). The LLM supplies a tool name
only: scores, approvals, status and the task payload are never accepted from the caller.
"""

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

import jwt
from filewize_agents.contracts import Action, Principal, Role, Task, Tool
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError
from pydantic import BaseModel, ConfigDict, ValidationError

from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation
from filewize.config import Settings
from filewize.errors import CaseError

logger = logging.getLogger("filewize.fraud_mcp")

FRAUD_TOOLS = (Tool.FILING_SIGNALS, Tool.DEVICE_SIGNALS, Tool.HISTORY_SIGNALS, Tool.SCORE)

DESCRIPTIONS = {
    Tool.FILING_SIGNALS: "Read the synthetic filing signals for the dispatched case.",
    Tool.DEVICE_SIGNALS: "Read the synthetic device signals for the dispatched case.",
    Tool.HISTORY_SIGNALS: "Read the synthetic filing-history signals for the dispatched case.",
    Tool.SCORE: (
        "Score the dispatched case from previously read signals. The result is an advisory "
        "risk signal from a synthetic model, not a finding of fraud."
    ),
}


class ToolError(Exception):
    """Carries only a fixed code; never the cause, provider text or case data."""


class ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dispatch_id: UUID
    lease: UUID
    operation_id: UUID


class FraudToolService:
    def __init__(self, authority: AgentAuthority, callers):
        self.authority = authority
        self.callers = frozenset(callers)

    def invoke(self, caller: UUID | None, tool: Tool, request: ToolRequest, *, now=None):
        now = now or datetime.now(UTC)
        if tool not in FRAUD_TOOLS:
            raise CaseError("agent_tool_not_permitted", 403)
        if caller is None or caller not in self.callers:
            raise CaseError("mcp_caller_not_admitted", 403)
        settings = self.authority.database.settings
        workload = self.authority.workloads.get(Role.FRAUD)
        if not workload or not settings.tenant_id or not self.authority.operations_owner:
            raise CaseError("agent_admission_not_configured", 503)
        with self.authority.database.transaction() as connection:
            dispatch = connection.execute(
                "SELECT d.*,t.payload FROM agent_dispatches d "
                "JOIN agent_tasks t ON t.task_id=d.task_id WHERE d.dispatch_id=%s",
                (request.dispatch_id,),
            ).fetchone()
        if (
            dispatch is None
            or dispatch["role"] != Role.FRAUD.value
            or dispatch["workload_id"] != workload
            or dispatch["tenant_id"] != settings.tenant_id
            or dispatch["expires_at"] <= now
        ):
            raise CaseError("authority_dispatch_mismatch", 403)
        principal = Principal.model_validate(dispatch["principal"])
        identity = AuthenticatedInvocation(
            tenant_id=dispatch["tenant_id"],
            actor_id=principal.actor_id,
            workload_id=dispatch["workload_id"],
            role=Role.FRAUD,
            conversation_id=principal.conversation_id,
            activity_id=str(dispatch["invocation_id"]),
            expires_at=dispatch["expires_at"],
        )
        action = Action(
            kind="tool",
            tool=tool,
            proofing_path=None,
            findings=(),
            gaps=(),
            recheck_role=None,
        )
        task = Task.model_validate(dispatch["payload"])
        return self.authority.invoke(
            identity, task, request.lease, action, request.operation_id, now=now
        )

    def call(self, caller: UUID | None, tool: Tool, arguments: dict) -> str:
        """Return the observation JSON, or raise ToolError with a fixed code."""
        try:
            request = ToolRequest.model_validate(arguments)
        except ValidationError:
            raise ToolError("invalid_tool_request") from None
        try:
            return self.invoke(caller, tool, request).model_dump_json()
        except CaseError as error:
            logger.warning("fraud_mcp_rejected tool=%s code=%s", tool.value, error.code)
            raise ToolError(
                "authority_unavailable" if error.status >= 500 else "authority_rejected"
            ) from None
        except Exception as error:
            # A schema mismatch on stored case data is a server fault, not a bad request; log
            # only the exception class so it stays diagnosable without exposing case data.
            logger.warning(
                "fraud_mcp_unavailable tool=%s error=%s", tool.value, type(error).__name__
            )
            raise ToolError("authority_unavailable") from None


class EntraCallerVerifier:
    """Validates the Entra access token the Toolbox presents and returns its object id."""

    def __init__(self, settings: Settings):
        if not (settings.tenant_id and settings.fraud_mcp_audience):
            raise ValueError("MCP token validation requires a tenant and an audience")
        self.tenant = str(settings.tenant_id)
        self.audience = settings.fraud_mcp_audience
        self.keys = PyJWKClient(
            f"https://login.microsoftonline.com/{self.tenant}/discovery/v2.0/keys", timeout=5
        )

    def __call__(self, token: str) -> UUID:
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.audience,
                options={"require": ["exp", "iat", "nbf", "oid", "tid", "aud", "iss"]},
            )
            issuers = {
                f"https://login.microsoftonline.com/{self.tenant}/v2.0",
                f"https://sts.windows.net/{self.tenant}/",
            }
            if claims["tid"] != self.tenant or claims["iss"] not in issuers:
                raise CaseError("invalid_tenant", 401)
            return UUID(claims["oid"])
        except PyJWKClientConnectionError as exc:
            raise CaseError("identity_provider_unavailable", 503) from exc
        except (InvalidTokenError, PyJWKClientError, ValueError, TypeError) as exc:
            raise CaseError("invalid_access_token", 401) from exc


CALLER_KEY = "filewize.fraud_mcp.caller"


class BearerAuthentication:
    """ASGI gate: no tool, list or initialize request is served without a valid caller."""

    def __init__(self, app, verify):
        self.app, self.verify = app, verify

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] == "/healthz":
            return await self._respond(send, 200, b"ok")
        header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return await self._respond(send, 401, b"authentication_required")
        try:
            scope[CALLER_KEY] = await asyncio.to_thread(self.verify, token.strip())
        except CaseError as error:
            return await self._respond(
                send, 503 if error.status >= 500 else 401, b"authentication_failed"
            )
        return await self.app(scope, receive, send)

    @staticmethod
    async def _respond(send, status, body):
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"text/plain"), (b"cache-control", b"no-store")],
            }
        )
        await send({"type": "http.response.body", "body": body})


def create_app(service: FraudToolService, verify):
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    # Bearer validation replaces browser-origin protection; the Host is the public app FQDN.
    server = FastMCP(
        "filewize-fraud-tools",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    def register(tool: Tool):
        async def run(dispatch_id: str, lease: str, operation_id: str, ctx: Context) -> str:
            caller = ctx.request_context.request.scope.get(CALLER_KEY)
            return await asyncio.to_thread(
                service.call,
                caller,
                tool,
                {"dispatch_id": dispatch_id, "lease": lease, "operation_id": operation_id},
            )

        run.__name__ = tool.value
        server.tool(name=tool.value, description=DESCRIPTIONS[tool])(run)

    for tool in FRAUD_TOOLS:
        register(tool)
    return BearerAuthentication(server.streamable_http_app(), verify)
