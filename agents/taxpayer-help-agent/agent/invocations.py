"""Portal chat entry point: the taxpayer portal posts a message with the caller's own claims.

The portal API is the authorization boundary. It validates the taxpayer's Entra token and reads
only that taxpayer's taxpayer-safe claim projection. This route trusts no caller-asserted
identity and has no status tools, so a forged payload can change only what this agent says. It
never grants access to case data.
"""

import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Literal

from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    reset_request_context,
    set_request_context,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse

from .guard import SENSITIVE_ID_REPLY, contains_tax_identifier
from .help_contract import CLAIM_REFERENCE, ActionRequired
from .progress import with_progress
from .toolbox import Settings, answer

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 16 * 1024
MAX_MESSAGE_CHARS = 1000
MAX_CLAIMS = 10
CALL_ID_HEADER = "x-agent-foundry-call-id"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RequestedAction(_Strict):
    code: Literal["documents_required", "proofing_required", "unspecified"]
    summary: str = Field(min_length=1, max_length=200)
    how: str = Field(min_length=1, max_length=300)


class ReceivedDocument(_Strict):
    type: str = Field(min_length=1, max_length=40)
    received_at: AwareDatetime


class PortalClaim(_Strict):
    claim_reference: str = Field(pattern=f"^{CLAIM_REFERENCE}$")
    tax_year: int = Field(ge=2000, le=2100)
    submitted_at: AwareDatetime
    state: str = Field(min_length=1, max_length=40)
    next_step: str = Field(min_length=1, max_length=400)
    updated_at: AwareDatetime
    action_required: ActionRequired
    requested_action: RequestedAction | None = None
    documents_received: list[ReceivedDocument] | None = Field(default=None, max_length=20)


class PortalChatRequest(_Strict):
    schema_version: Literal["1"] = "1"
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    claims: list[PortalClaim] = Field(max_length=MAX_CLAIMS)


@contextmanager
def platform_context(headers: Mapping[str, str]) -> Iterator[None]:
    """Bind the platform call id; Toolbox calls from a custom route need it."""
    token = set_request_context(FoundryAgentRequestContext(call_id=headers.get(CALL_ID_HEADER)))
    try:
        yield
    finally:
        reset_request_context(token)


def claim_context(claims: list[PortalClaim]) -> str:
    return json.dumps(
        [with_progress(claim.model_dump(mode="json")) for claim in claims], separators=(",", ":")
    )


def invocation_handler(settings: Settings):
    def error(code: str, status: int):
        logger.warning("portal_chat_rejected code=%s status=%d", code, status)
        return JSONResponse(
            {"error": {"code": code}}, status_code=status, headers={"Cache-Control": "no-store"}
        )

    async def invoke(request: Request):
        try:
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return error("invalid_invocation_content_type", 415)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                    return error("invocation_too_large", 413)
                body.extend(chunk)
            try:
                chat = PortalChatRequest.model_validate_json(bytes(body))
            except ValidationError:
                return error("invalid_invocation", 422)
            message = chat.message.strip()
            if not message:
                return error("invalid_invocation", 422)
            if contains_tax_identifier(message):
                return JSONResponse(
                    {"reply": SENSITIVE_ID_REPLY}, headers={"Cache-Control": "no-store"}
                )
            try:
                with platform_context(request.headers):
                    reply = await answer(
                        settings, message, claim_context=claim_context(chat.claims)
                    )
            except Exception:
                # Never log message content; it may contain taxpayer information.
                logger.exception("Portal chat answer failed")
                return error("answer_unavailable", 503)
            return JSONResponse({"reply": reply}, headers={"Cache-Control": "no-store"})
        except ClientDisconnect:
            return error("client_disconnected", 499)

    return invoke
