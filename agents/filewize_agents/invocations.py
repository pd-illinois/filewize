import logging
import re
import time
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import AwareDatetime, Field, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse

from .bindings import AgentFailure
from .contracts import Contract, Principal, ReportStatus, Role, Task
from .dispatch_notify import platform_context
from .runtime import AgentRuntime

logger = logging.getLogger("filewize_agents")
MAX_REQUEST_BYTES = 4096


class InvocationRequest(Contract):
    schema_version: Literal["1"]
    invocation_id: UUID
    dispatch_id: UUID


class InvocationAdmission(Contract):
    """Trusted authority response, never fields supplied by the invocation caller."""

    principal: Principal
    task: Task
    claim_reference: str | None = Field(default=None, pattern=r"^FW-[0-9]{4}-[A-F0-9]{8}$")


class DispatchAdmission(InvocationAdmission):
    """Authority-provided dispatch deadline for the protected queue transport."""

    dispatch_expires_at: AwareDatetime


def validate_admission(admission: InvocationAdmission) -> InvocationAdmission:
    if not isinstance(admission, InvocationAdmission):
        raise AgentFailure("background_admission_not_acknowledged")
    try:
        # Existing model instances can contain unchecked model_copy updates.
        return InvocationAdmission.model_validate(admission.model_dump(mode="json"))
    except ValidationError:
        raise AgentFailure("background_admission_invalid") from None


class InvocationResult(Contract):
    schema_version: Literal["1"] = "1"
    invocation_id: UUID
    result_id: UUID
    status: Literal["report_committed"] = "report_committed"
    report_status: ReportStatus
    business_acknowledgment: Literal["not_inferred"] = "not_inferred"


async def invocation_schema(_request: Request):
    return JSONResponse(
        {
            "openapi": "3.1.0",
            "info": {"title": "Filewize structured invocation", "version": "1"},
            "paths": {
                "/invocations": {
                    "post": {
                        "description": (
                            "Foundry authenticates endpoint access. A configured protected "
                            "authority must independently verify workload identity and the "
                            "server-issued dispatch/original actor before acquiring a lease. "
                            "This reference-only body is not authorization."
                        ),
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": InvocationRequest.model_json_schema()
                                }
                            },
                        },
                        "responses": {
                            "200": {
                                "description": "Report committed; business outcome not inferred.",
                                "content": {
                                    "application/json": {
                                        "schema": InvocationResult.model_json_schema()
                                    }
                                },
                            },
                            **{
                                str(status): {"description": description}
                                for status, description in (
                                    (413, "Request exceeds 4096 bytes."),
                                    (415, "JSON content type required."),
                                    (422, "Invalid reference-only versioned request."),
                                    (503, "Authority/runtime/commit unavailable or unconfirmed."),
                                )
                            },
                        },
                    }
                }
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@runtime_checkable
class DispatchAuthority(Protocol):
    """Resolve a server-issued dispatch using authenticated workload identity.

    Verify original actor, role, tenant, instance, versions, expiry and revocation.
    A dispatch ID is a reference, not a bearer credential or case authorization.
    Subsequent begin must acquire the authoritative replay-fenced lease.
    """

    async def resolve_dispatch(
        self, request: InvocationRequest, role: Role
    ) -> InvocationAdmission: ...


@runtime_checkable
class InvocationBinding(Protocol):
    async def admit_invocation(self, request: InvocationRequest) -> InvocationAdmission: ...


_SAFE_CODE = re.compile(r"[a-z0-9_.-]{1,80}(:[A-Z0-9_]{1,80})?")


def failure_code(exc: BaseException) -> str:
    """Fixed AgentFailure code or a generic marker; never free text, which could hold data."""
    if isinstance(exc, AgentFailure) and exc.args:
        code = str(exc.args[0])
        if _SAFE_CODE.fullmatch(code):
            return code
    return "none" if isinstance(exc, AgentFailure) else "not_applicable"


def failure_cause(exc: BaseException) -> str:
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return type(cause).__name__ if cause is not None else "none"


def invocation_handler(runtime: AgentRuntime, tenant_id: UUID, role: Role, notifier=None):
    async def invoke(request: Request):
        started = time.monotonic()
        invocation_id = "unknown"

        def elapsed_ms() -> int:
            return round((time.monotonic() - started) * 1000)

        def error(code: str, status: int):
            logger.warning(
                "background_invocation_rejected role=%s code=%s status=%d elapsed_ms=%d",
                role.value,
                code,
                status,
                elapsed_ms(),
                extra={"agent_role": role.value},
            )
            return JSONResponse(
                {"error": {"code": code}}, status_code=status, headers={"Cache-Control": "no-store"}
            )

        try:
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return error("invalid_invocation_content_type", 415)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                    return error("invocation_too_large", 413)
                body.extend(chunk)
            try:
                invocation = InvocationRequest.model_validate_json(bytes(body))
            except ValidationError:
                return error("invalid_invocation", 422)
            invocation_id = str(invocation.invocation_id)
            if not isinstance(runtime.binding, InvocationBinding):
                return error("background_authority_not_bound", 503)
            admission = validate_admission(await runtime.binding.admit_invocation(invocation))
            principal, task = admission.principal, admission.task
            if (
                principal.tenant_id != tenant_id
                or task.tenant_id != tenant_id
                or principal.activity_id != str(invocation.invocation_id)
                or principal.actor_id != task.actor_id
                or task.role != role
                or not task.issued_at <= task.snapshot_at <= datetime.now(UTC) < task.expires_at
            ):
                raise AgentFailure("background_admission_mismatch")
            notice = "disabled" if notifier is None else "no_reference"
            if notifier is not None and admission.claim_reference:
                notice = await notifier.notify(
                    admission.claim_reference, invocation.invocation_id, request.headers
                )
                logger.info(
                    "dispatch_teams_notice",
                    extra={"agent_role": role.value, "notice_outcome": notice},
                )
            # The custom route does not bind the platform call id; Toolbox calls need it.
            with platform_context(request.headers):
                completion = await runtime.run(task, principal.activity_id, "")
            # Report persistence is not a workflow/business acknowledgment.
            await runtime.binding.assert_current(task)
            # Hosted app logs are redacted by the platform; the fixed notice code is returned so
            # the dispatcher can log it. It never carries Graph bodies or identifiers.
            return JSONResponse(
                {
                    **InvocationResult(
                        invocation_id=invocation.invocation_id,
                        result_id=completion.result_id,
                        report_status=completion.report.status,
                    ).model_dump(mode="json"),
                    "notice": notice,
                },
                headers={"Cache-Control": "no-store"},
            )
        except (ValidationError, AgentFailure, TimeoutError, ClientDisconnect) as failure:
            # Class, fixed code and timing only: the platform shows no response body, so this
            # line is the only place the 503 reason is visible.
            logger.warning(
                "background_invocation_failed role=%s invocation_id=%s exception=%s code=%s "
                "cause=%s elapsed_ms=%d",
                role.value,
                invocation_id,
                type(failure).__name__,
                failure_code(failure),
                failure_cause(failure),
                elapsed_ms(),
                extra={"agent_role": role.value},
            )
            return error("background_invocation_unconfirmed", 503)

    return invoke
