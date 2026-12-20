"""Verification tools served over MCP for the Foundry Toolbox.

Same trust model as fraud_mcp: the Toolbox forwards no case context, so the caller token proves
only the workload, and case authority comes from the persisted dispatch plus the single-use lease
obtained through the Service Bus authority. Every call runs the same AgentAuthority.invoke path
(allow-list, operation binding, idempotent ledger, evidence admission, audit). The LLM supplies a
tool name only: scores, approvals, status, proofing paths and the task payload are never accepted
from the caller.

release_hold is deliberately not served. It stays unbound on the backend and fails closed on the
Service Bus path, so advertising it in the Tools pane would only imply a capability that does
not exist.
"""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from filewize_agents.contracts import Action, Principal, Role, Task, Tool

from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation, reference
from filewize.config import Settings
from filewize.errors import CaseError
from filewize.fraud_mcp import (
    CALLER_KEY,
    BearerAuthentication,
    EntraCallerVerifier,
    ToolError,
    ToolRequest,
)

logger = logging.getLogger("filewize.verification_mcp")

VERIFICATION_TOOLS = (
    Tool.DOCUMENTS,
    Tool.ID_EXTRACTION,
    Tool.TAMPERING,
    Tool.RISK,
    Tool.PROOFING,
    Tool.PROOFING_RESULT,
    Tool.RELEASE_EVALUATION,
    Tool.EVALUATE_HOLD_RELEASE,
    Tool.REQUEST_EXAMINER_REVIEW,
)

DESCRIPTIONS = {
    Tool.DOCUMENTS: (
        "Read the document completeness status for the dispatched case. Completeness is a "
        "metadata check; it does not establish that a document is genuine."
    ),
    Tool.ID_EXTRACTION: (
        "Read the backend-held ID extraction status and reason codes for the dispatched case. "
        "No document values are returned, and reading text is not proof of identity."
    ),
    Tool.TAMPERING: (
        "Ask the backend to assess the uploaded ID image with the advisory document-tampering "
        "model. Returns only a classification and model version; it is not an authenticity or "
        "identity finding."
    ),
    Tool.RISK: (
        "Read the explicit fraud risk handoff for the dispatched case. A missing handoff means "
        "wait; it never means low risk."
    ),
    Tool.PROOFING: (
        "Request simulated identity proofing through a path the case policy allows. The "
        "request does not confirm identity."
    ),
    Tool.PROOFING_RESULT: (
        "Read the result of the simulated identity proofing and return-specific challenge for "
        "the dispatched case."
    ),
    Tool.RELEASE_EVALUATION: (
        "Request backend policy evaluation of the completed verification checks. The request "
        "never authorizes or confirms a hold release."
    ),
    Tool.EVALUATE_HOLD_RELEASE: (
        "Run the deterministic backend hold-release evaluation. eligible_for_release_review "
        "means an examiner may review; it never means the hold is released."
    ),
    Tool.REQUEST_EXAMINER_REVIEW: (
        "Route the dispatched case to an authorized human examiner for review."
    ),
}


class VerificationToolService:
    def __init__(self, authority: AgentAuthority, callers):
        self.authority = authority
        self.callers = frozenset(callers)

    def invoke(self, caller: UUID | None, tool: Tool, request: ToolRequest, *, now=None):
        now = now or datetime.now(UTC)
        if tool not in VERIFICATION_TOOLS:
            raise CaseError("agent_tool_not_permitted", 403)
        if caller is None or caller not in self.callers:
            raise CaseError("mcp_caller_not_admitted", 403)
        settings = self.authority.database.settings
        workload = self.authority.workloads.get(Role.VERIFICATION)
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
            or dispatch["role"] != Role.VERIFICATION.value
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
            role=Role.VERIFICATION,
            conversation_id=principal.conversation_id,
            activity_id=str(dispatch["invocation_id"]),
            expires_at=dispatch["expires_at"],
        )
        task = Task.model_validate(dispatch["payload"])
        action = Action(
            kind="tool",
            tool=tool,
            proofing_path=self._proofing_path(task, tool, request.operation_id),
            findings=(),
            gaps=(),
            recheck_role=None,
        )
        return self.authority.invoke(
            identity, task, request.lease, action, request.operation_id, now=now
        )

    @staticmethod
    def _proofing_path(task: Task, tool: Tool, operation_id: UUID):
        """The path is recovered from the operation binding among the task's allowed paths.

        The caller cannot name a path: only one the case policy allows, whose operation id the
        runtime derived for this task, can match. Anything else is rejected by the authority.
        """
        if tool != Tool.PROOFING:
            return None
        for path in task.allowed_proofing_paths:
            if operation_id == reference(task.task_id, f"tool:{tool}:{path}"):
                return path
        return None

    def call(self, caller: UUID | None, tool: Tool, arguments: dict) -> str:
        """Return the observation JSON, or raise ToolError with a fixed code."""
        try:
            request = ToolRequest.model_validate(arguments)
        except ValueError:
            raise ToolError("invalid_tool_request") from None
        try:
            return self.invoke(caller, tool, request).model_dump_json()
        except CaseError as error:
            logger.warning("verification_mcp_rejected tool=%s code=%s", tool.value, error.code)
            raise ToolError(
                "authority_unavailable" if error.status >= 500 else "authority_rejected"
            ) from None
        except Exception as error:
            # Log only the exception class so a stored-data fault stays diagnosable without
            # exposing case data.
            logger.warning(
                "verification_mcp_unavailable tool=%s error=%s", tool.value, type(error).__name__
            )
            raise ToolError("authority_unavailable") from None


def verification_verifier(settings: Settings) -> EntraCallerVerifier:
    """Reuse the Fraud verifier logic with the Verification app audience."""
    return EntraCallerVerifier(
        SimpleNamespace(
            tenant_id=settings.tenant_id, fraud_mcp_audience=settings.verification_mcp_audience
        )
    )


def create_app(service: VerificationToolService, verify):
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    # Bearer validation replaces browser-origin protection; the Host is the public app FQDN.
    server = FastMCP(
        "filewize-verification-tools",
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

    for tool in VERIFICATION_TOOLS:
        register(tool)
    return BearerAuthentication(server.streamable_http_app(), verify)
