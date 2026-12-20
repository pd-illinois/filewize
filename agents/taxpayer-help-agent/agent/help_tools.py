"""Per-turn taxpayer tools bound to the authenticated Teams principal.

The model chooses only a claim reference or an inquiry category. The principal is fixed by the
turn, so a prompt cannot make the agent read or act for another person, and the model never
sees case IDs or fraud data because the backend never returns them.
"""

import json
import logging
from typing import Literal

from agent_framework import FunctionTool, tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .gateway import HelpGateway, HelpGatewayError
from .help_contract import HelpCommand, HelpPrincipal
from .progress import with_progress

logger = logging.getLogger(__name__)

UNAVAILABLE = {
    "status": "unavailable",
    "note": "The case service did not answer. Do not guess a status; suggest the secure portal.",
}
NOT_FOUND = {
    "status": "not_found",
    "note": "No matching claim was found for this person. Do not guess.",
}
AMBIGUOUS = {
    "status": "ambiguous",
    "note": "More than one claim matches. Ask for the claim reference shown in their notice.",
}
_REJECTIONS = {"help_case_not_found": NOT_FOUND, "help_case_ambiguous": AMBIGUOUS}
INVALID_REFERENCE = {
    "status": "invalid_reference",
    "note": "That is not a valid claim reference. Ask them to copy it from their notice.",
}


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str | None = Field(
        default=None,
        max_length=100,
        description="Claim reference exactly as shown to the taxpayer; omit if not provided.",
    )


class _InquiryArgs(_Args):
    category: Literal["claim_status", "verification_help", "other"]


def build_tools(gateway: HelpGateway, principal: HelpPrincipal) -> list[FunctionTool]:
    async def call(name: str, reference: str | None, category: str | None = None) -> str:
        try:
            command = HelpCommand(name=name, reference=reference, category=category)
        except ValidationError:
            return json.dumps(INVALID_REFERENCE)
        try:
            reply = await gateway.request(principal, command)
        except HelpGatewayError as error:
            logger.warning("Help exchange failed: %s", error.code)
            return json.dumps(UNAVAILABLE)
        if reply.status == "committed" and reply.result is not None:
            result = {
                key: [with_progress(item) for item in value]
                if key in {"claims", "requests"} and isinstance(value, list)
                else value
                for key, value in reply.result.items()
            }
            return json.dumps({"status": "ok", **result})
        logger.warning("Help exchange rejected: %s", reply.error)
        return json.dumps(_REJECTIONS.get(reply.error or "", UNAVAILABLE))

    async def get_claim_status(reference: str | None = None) -> str:
        return await call("claim_status", reference)

    async def get_verification_request(reference: str | None = None) -> str:
        return await call("verification_request", reference)

    async def ask_examiner(
        category: Literal["claim_status", "verification_help", "other"],
        reference: str | None = None,
    ) -> str:
        return await call("inquiry", reference, category)

    def make(function, name, description, schema):
        return tool(
            function,
            name=name,
            description=description,
            schema=schema,
            approval_mode="never_require",
            max_invocations=2,
        )

    return [
        make(
            get_claim_status,
            "get_claim_status",
            "Look up the status of the signed-in taxpayer's own claim(s).",
            _Args,
        ),
        make(
            get_verification_request,
            "get_verification_request",
            "Check whether the signed-in taxpayer has a pending verification request.",
            _Args,
        ),
        make(
            ask_examiner,
            "ask_examiner",
            "Open a tracked inquiry to the taxpayer's assigned examiner. Use only after the "
            "taxpayer explicitly asks for it. Carries no free text.",
            _InquiryArgs,
        ),
    ]
