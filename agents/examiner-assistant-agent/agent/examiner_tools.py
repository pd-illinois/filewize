"""Per-turn examiner tools bound to the authenticated Teams principal.

The model chooses only a claim reference. The principal is fixed by the turn, so a prompt cannot
make the agent act for another person. There is deliberately no tool that records a decision,
releases a hold or changes a claim: the examiner decides in the workbench under their own
sign-in, and the backend independently authorizes every request.
"""

import json
import logging

from agent_framework import FunctionTool, tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .examiner_contract import ExaminerCommand, ExaminerPrincipal
from .gateway import ExaminerGateway, ExaminerGatewayError

logger = logging.getLogger(__name__)

UNAVAILABLE = {
    "status": "unavailable",
    "note": "The examiner service did not answer. Do not guess; ask them to retry or use the "
    "workbench.",
}
NOT_FOUND = {
    "status": "not_found",
    "note": "No claim with that reference is assigned to this examiner. Do not guess or "
    "describe any other claim.",
}
NOT_AUTHORIZED = {
    "status": "not_authorized",
    "note": "This person is not an authorized examiner for this request. Say so and stop.",
}
AMBIGUOUS = {
    "status": "ambiguous",
    "note": "More than one claim matches that reference. Ask the examiner to use the workbench.",
}
PACKAGE_NOT_FOUND = {
    "status": "package_not_found",
    "note": "No evidence package has been built for this claim yet. Offer to build one.",
}
PACKAGE_UNAVAILABLE = {
    "status": "package_unavailable",
    "note": "The package could not be assembled now. This is not a finding about the taxpayer. "
    "Do not guess a recommendation; suggest the workbench.",
}
INVALID_REFERENCE = {
    "status": "invalid_reference",
    "note": "That is not a valid claim reference. Ask for the reference from the workbench.",
}
SUMMARY_UNAVAILABLE = {
    "status": "summary_unavailable",
    "note": "The case summary document could not be generated now. This is not a finding about "
    "the taxpayer. Do not describe a document; suggest the workbench.",
}
_REJECTIONS = {
    "examiner_not_authorized": NOT_AUTHORIZED,
    "examiner_case_not_found": NOT_FOUND,
    "examiner_case_ambiguous": AMBIGUOUS,
    "examiner_package_not_found": PACKAGE_NOT_FOUND,
    "examiner_package_unavailable": PACKAGE_UNAVAILABLE,
    "examiner_summary_unavailable": SUMMARY_UNAVAILABLE,
}


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(
        max_length=100, description="Claim reference exactly as shown in the examiner workbench."
    )


def build_tools(gateway: ExaminerGateway, principal: ExaminerPrincipal) -> list[FunctionTool]:
    async def call(name: str, reference: str) -> str:
        try:
            command = ExaminerCommand(name=name, reference=reference)
        except ValidationError:
            return json.dumps(INVALID_REFERENCE)
        try:
            reply = await gateway.request(principal, command)
        except ExaminerGatewayError as error:
            logger.warning("Examiner exchange failed: %s", error.code)
            return json.dumps(UNAVAILABLE)
        if reply.status == "committed" and reply.result is not None:
            return json.dumps({"status": "ok", **reply.result})
        logger.warning("Examiner exchange rejected: %s", reply.error)
        return json.dumps(_REJECTIONS.get(reply.error or "", UNAVAILABLE))

    async def get_evidence_package(reference: str) -> str:
        return await call("get_package", reference)

    async def build_evidence_package(reference: str) -> str:
        return await call("build_package", reference)

    async def get_decision_status(reference: str) -> str:
        return await call("decision_status", reference)

    async def build_case_summary(reference: str) -> str:
        return await call("build_summary", reference)

    def make(function, name, description):
        return tool(
            function,
            name=name,
            description=description,
            schema=_Args,
            approval_mode="never_require",
            max_invocations=2,
        )

    return [
        make(
            get_evidence_package,
            "get_evidence_package",
            "Read the latest stored evidence package and advisory recommendation for a claim "
            "assigned to the signed-in examiner.",
        ),
        make(
            build_evidence_package,
            "build_evidence_package",
            "Assemble and store a fresh evidence package from the current fraud, verification "
            "and policy results. Advisory only; it changes no claim or hold.",
        ),
        make(
            get_decision_status,
            "get_decision_status",
            "Report the latest examiner decision request and the current claim state.",
        ),
        make(
            build_case_summary,
            "build_case_summary",
            "Generate a Word (.docx) case summary for a claim assigned to the signed-in examiner: "
            "who filed, what was filed, documents, and four separately attributed sections "
            "(Fraud agent, Verification agent, Examiner Assistant, human examiner). Statuses, "
            "codes and links only. Read-only for the claim; the examiner downloads the file from "
            "the workbench link in the result.",
        ),
    ]
