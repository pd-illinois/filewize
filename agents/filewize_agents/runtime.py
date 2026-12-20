import json
import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from .bindings import AgentFailure, CommitUnconfirmed, Planner, WorkflowBinding
from .contracts import (
    Action,
    Completion,
    Evidence,
    Finding,
    Handoff,
    HandoffAction,
    HandoffTarget,
    Observation,
    Report,
    ReportReason,
    ReportStatus,
    Risk,
    Role,
    Task,
    Tool,
    Usage,
    Verification,
)
from .roles import CONFIGS

logger = logging.getLogger("filewize_agents")
KINDS = {
    Tool.FEATURES: {"features"},
    Tool.SCORE: {"risk", "features"},
    Tool.REFRESH: {"request"},
    Tool.FILING_SIGNALS: {"features"},
    Tool.DEVICE_SIGNALS: {"features"},
    Tool.HISTORY_SIGNALS: {"features"},
    Tool.DOCUMENTS: {"documents"},
    Tool.ID_EXTRACTION: {"id_extraction"},
    Tool.TAMPERING: {"document_tampering"},
    Tool.RISK: {"risk", "features"},
    Tool.PROOFING: {"request"},
    Tool.PROOFING_RESULT: {"proofing", "documents"},
    Tool.RELEASE_EVALUATION: {"request"},
    Tool.EVALUATE_HOLD_RELEASE: {"release_evaluation"},
    Tool.REQUEST_EXAMINER_REVIEW: {"request"},
    Tool.RELEASE_HOLD: {"release_outcome"},
    Tool.ORIGINALS: {"original"},
    Tool.ASSESSMENTS: {"risk", "proofing", "documents", "features"},
    Tool.GUIDANCE: {"guidance"},
    Tool.COUNTEREVIDENCE: {"counterevidence"},
    Tool.SAFE_STATUS: {"safe_status"},
    Tool.INQUIRY: {"request"},
}
ADVISORY_TOOLS = frozenset({Tool.ID_EXTRACTION, Tool.TAMPERING})
SECTIONS = {
    "evidence": {"original", "features", "documents"},
    "risk": {"risk"},
    "proofing": {"proofing"},
    "policy": {"guidance"},
    "counterevidence": {"counterevidence"},
    "next_step": {"safe_status", "guidance", "request"},
}
REQUEST_TOOLS = {
    Tool.REFRESH,
    Tool.PROOFING,
    Tool.RELEASE_EVALUATION,
    Tool.INQUIRY,
    Tool.REQUEST_EXAMINER_REVIEW,
}


def stable_id(task: Task, label: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"filewize-agent:{task.task_id}:{label}")


def zero_usage(
    *,
    tool_calls: int = 0,
    model_calls: int = 0,
    total_tokens: int = 0,
    active_seconds: float = 0,
    revisions: int = 0,
    rechecks: int = 0,
) -> Usage:
    return Usage(
        tool_calls=tool_calls,
        model_calls=model_calls,
        total_tokens=total_tokens,
        active_seconds=active_seconds,
        revisions=revisions,
        rechecks=rechecks,
    )


class AgentRuntime:
    def __init__(self, binding: WorkflowBinding, planner: Planner):
        self.binding = binding
        self.planner = planner

    async def run(self, task: Task, invocation_id: str, question: str) -> Completion:
        """Internal callable only; public background protocol is deliberately not asserted."""
        self._time(task)
        await self.binding.begin(task, invocation_id)
        run = _Run(task, self.binding, self.planner)
        try:
            return await run.execute(question)
        except CommitUnconfirmed:
            raise
        except TimeoutError:
            if run.commit_attempted:
                raise CommitUnconfirmed("result_persistence_unconfirmed") from None
            return await run.finish("exception", "provider_unavailable", ("step_timeout",))
        except AgentFailure as failure:
            # Fixed codes only (see AgentFailure); the completion keeps the generic gap.
            logger.warning("agent_run_failed code=%s", str(failure))
            return await run.finish("exception", "provider_unavailable", ("runtime_guard_failed",))

    @staticmethod
    def _time(task: Task) -> None:
        now = datetime.now(UTC)
        if not task.issued_at <= task.snapshot_at <= now < task.expires_at:
            raise AgentFailure("task_expired_or_future")


class _Run:
    def __init__(self, task: Task, binding: WorkflowBinding, planner: Planner):
        self.task = task
        self.binding = binding
        self.planner = planner
        self.used = task.used
        self.observations: list[Observation] = []
        self.evidence: dict[UUID, Evidence] = {}
        self.risk: Risk | None = None
        self.verification: Verification | None = None
        self.feedback: tuple[str, ...] = ()
        self.commit_attempted = False

    async def current(self) -> None:
        AgentRuntime._time(self.task)
        await self.binding.assert_current(self.task)

    async def charge(
        self,
        *,
        tool_calls: int = 0,
        model_calls: int = 0,
        revisions: int = 0,
        rechecks: int = 0,
    ) -> None:
        """Record usage for observability; nothing is enforced against it."""
        self.used = await self.binding.reserve(
            self.task,
            zero_usage(
                tool_calls=tool_calls,
                model_calls=model_calls,
                revisions=revisions,
                rechecks=rechecks,
            ),
        )

    async def execute(self, question: str) -> Completion:
        config = CONFIGS[self.task.role]
        while True:
            await self.current()
            if any(item.expires_at <= datetime.now(UTC) for item in self.evidence.values()):
                raise AgentFailure("retrieved_evidence_expired")
            payload = json.dumps(
                {
                    "untrusted_question": question,
                    "role": self.task.role,
                    "tools": sorted(config.tools),
                    "allowed_proofing_paths": self.task.allowed_proofing_paths,
                    "observations": [item.model_dump(mode="json") for item in self.observations],
                    "checkpoint_gaps": self.feedback,
                }
            )
            await self.charge(model_calls=1)
            turn = await self.planner.choose(config.instructions, payload)
            action = turn.action
            await self.current()
            if action.kind == "tool":
                await self.tool(action)
                if self.observations[-1].state == "pending":
                    reason = (
                        "inquiry_escalated" if self.task.role == Role.HELP else "missing_evidence"
                    )
                    return await self.finish("pending", reason, ("dependency_pending",))
                continue
            if action.kind == "recheck":
                if self.task.role != Role.EXAMINER or not action.gaps:
                    raise AgentFailure("recheck_not_permitted")
                await self.charge(rechecks=1)
                return await self.finish(
                    "incomplete",
                    "package_incomplete",
                    action.gaps,
                    recheck=action.recheck_role,
                )
            gaps = self.checkpoint(action)
            if gaps and self.task.role == Role.EXAMINER:
                if gaps == self.feedback:
                    # The reviser made no progress; stop instead of looping until expiry.
                    return await self.finish("incomplete", "package_incomplete", gaps)
                await self.charge(revisions=1)
                self.feedback = gaps
                continue
            if gaps:
                return await self.finish("incomplete", "missing_evidence", gaps)
            if any(item.state != "completed" for item in self.observations):
                reason = "inquiry_escalated" if self.task.role == Role.HELP else "missing_evidence"
                return await self.finish("pending", reason, ("dependency_pending",))
            return await self.finish("completed", "assessment_recorded", (), action.findings)

    async def tool(self, action: Action) -> None:
        name = action.tool
        if name is None or name not in CONFIGS[self.task.role].tools:
            raise AgentFailure("tool_not_permitted")
        completed = {item.tool for item in self.observations if item.state == "completed"}
        if name == Tool.SCORE and Tool.FEATURES not in completed:
            raise AgentFailure("features_required")
        if name == Tool.PROOFING and (
            Tool.DOCUMENTS not in completed
            or Tool.RISK not in completed
            or self.risk is None
            or action.proofing_path not in self.task.allowed_proofing_paths
        ):
            raise AgentFailure("proofing_path_not_authorized")
        if name == Tool.PROOFING_RESULT and not any(
            item.tool == Tool.PROOFING
            and item.state == "completed"
            and item.request_reference
            in {
                stable_id(self.task, f"tool:{Tool.PROOFING}:{path}")
                for path in self.task.allowed_proofing_paths
            }
            for item in self.observations
        ):
            raise AgentFailure("proofing_request_required")
        if name == Tool.RELEASE_EVALUATION and (
            self.risk is None
            or self.verification is None
            or self.verification.risk_assessment_id != self.risk.assessment_id
            or self.verification.document_completeness != "complete"
            or self.verification.proofing_outcome != "passed"
            or self.verification.return_challenge_outcome != "passed"
        ):
            raise AgentFailure("release_evaluation_prerequisites_missing")
        if name == Tool.RELEASE_HOLD and (
            Tool.DOCUMENTS not in completed or Tool.RISK not in completed or self.risk is None
        ):
            raise AgentFailure("release_hold_prerequisites_missing")
        await self.charge(tool_calls=1)
        await self.current()
        # A retry uses the same operation ID; the workflow binding owns durable idempotency.
        operation = stable_id(self.task, f"tool:{name}:{action.proofing_path}")
        observation = await self.binding.invoke(self.task, action, operation)
        await self.current()
        self.validate_observation(name, observation)
        if name == Tool.PROOFING and observation.request_reference != operation:
            raise AgentFailure("proofing_request_binding_invalid")
        self.observations.append(observation)
        self.evidence.update({item.reference: item for item in observation.evidence})
        if observation.risk is not None:
            self.risk = observation.risk
        if observation.verification is not None:
            self.verification = observation.verification
        # Advisory reads never decide identity or risk, so their absence is a reported gap
        # (see checkpoint) rather than a runtime failure. Every other tool stays fail-closed.
        if observation.state == "unavailable" and name not in ADVISORY_TOOLS:
            raise AgentFailure("tool_dependency_unavailable")

    def validate_observation(self, name: Tool, observation: Observation) -> None:
        task = self.task
        if observation.tool != name:
            raise AgentFailure("tool_result_mismatch")
        if name in REQUEST_TOOLS and observation.request_reference is None:
            raise AgentFailure("request_not_persisted")
        for item in observation.evidence:
            if (
                item.case_id != task.case_id
                or item.inputs != task.inputs
                or item.record_version != task.record_version
                or item.expires_at <= datetime.now(UTC)
                or item.expires_at > task.expires_at
                or item.kind not in KINDS[name]
                or (item.reference in self.evidence and self.evidence[item.reference] != item)
            ):
                raise AgentFailure("evidence_binding_invalid")
            if task.role == Role.HELP and (
                item.audience != "taxpayer-safe"
                or item.kind not in {"safe_status", "guidance", "request"}
            ):
                raise AgentFailure("taxpayer_projection_violation")
        if observation.risk is not None:
            risk = observation.risk
            if (
                name not in {Tool.SCORE, Tool.RISK, Tool.ASSESSMENTS}
                or task.role == Role.HELP
                or risk.case_id != task.case_id
                or risk.inputs != task.inputs
                or (self.risk is not None and self.risk != risk)
            ):
                raise AgentFailure("risk_binding_invalid")
        if observation.verification is not None:
            verification = observation.verification
            if (
                name not in {Tool.PROOFING_RESULT, Tool.ASSESSMENTS, Tool.RELEASE_HOLD}
                or task.role == Role.HELP
                or verification.case_id != task.case_id
                or verification.inputs != task.inputs
                or self.risk is None
                and observation.risk is None
            ):
                raise AgentFailure("verification_binding_invalid")
            risk = observation.risk or self.risk
            if risk is None or verification.risk_assessment_id != risk.assessment_id:
                raise AgentFailure("incompatible_risk_dependency")

    def checkpoint(self, action: Action) -> tuple[str, ...]:
        gaps: list[str] = list(action.gaps)
        if any(item.expires_at <= datetime.now(UTC) for item in self.evidence.values()):
            gaps.append("expired_evidence")
        for finding in action.findings:
            source = self.evidence.get(finding.reference)
            if (
                source is None
                or not source.quotable
                or finding.quotation != source.text
                or source.kind not in SECTIONS[finding.section]
            ):
                gaps.append("unsupported_citation")
        completed = {item.tool for item in self.observations if item.state == "completed"}
        role = self.task.role
        if any(
            item.tool in ADVISORY_TOOLS and item.state == "unavailable"
            for item in self.observations
        ):
            gaps.append("dependency_unavailable")
        if role in {Role.FRAUD, Role.VERIFICATION, Role.EXAMINER} and self.risk is None:
            gaps.append("missing_risk")
        if self.risk is not None and not set(self.risk.source_references) <= self.evidence.keys():
            gaps.append("missing_risk_sources")
        if role in {Role.VERIFICATION, Role.EXAMINER}:
            if self.verification is None:
                gaps.append("missing_proofing")
            elif (
                self.verification.document_completeness != "complete"
                or self.verification.proofing_outcome in {"not_started", "unavailable"}
                or role == Role.VERIFICATION
                and self.verification.proofing_outcome != "passed"
                or role == Role.VERIFICATION
                and self.verification.return_challenge_outcome != "passed"
            ):
                gaps.append("verification_requires_human")
            elif not set(self.verification.evidence_references) <= self.evidence.keys():
                gaps.append("missing_proofing_sources")
        if role == Role.EXAMINER:
            required = {Tool.ORIGINALS, Tool.ASSESSMENTS, Tool.GUIDANCE, Tool.COUNTEREVIDENCE}
            sections = {"evidence", "risk", "proofing", "policy", "counterevidence"}
            if not required <= completed or not sections <= {
                finding.section for finding in action.findings
            }:
                gaps.append("package_incomplete")
        if role == Role.HELP and (
            not {Tool.SAFE_STATUS, Tool.GUIDANCE} <= completed or not action.findings
        ):
            gaps.append("missing_safe_grounding")
        if role == Role.FRAUD and Tool.SCORE not in completed:
            gaps.append("missing_scoring_result")
        return tuple(dict.fromkeys(gaps))

    async def finish(
        self,
        status: ReportStatus,
        reason: ReportReason,
        gaps: tuple[str, ...],
        findings: tuple[Finding, ...] = (),
        recheck: Literal["FraudScoring", "Verification"] | None = None,
    ) -> Completion:
        await self.current()
        task = self.task
        result_id = stable_id(task, "result")
        handoffs = []
        targets: list[tuple[HandoffTarget, HandoffAction]] = []
        if status == "completed" and task.role == Role.FRAUD:
            targets.append(("Verification", "risk_ready"))
        if status == "completed" and task.role in {Role.FRAUD, Role.VERIFICATION}:
            targets.append(("case-workflow", "assessment_ready"))
        if recheck is not None:
            targets.append((recheck, "targeted_recheck"))
        if status != "completed":
            targets.append(("assigned-examiner", "human_review"))
        for target, action in targets:
            handoffs.append(
                Handoff(
                    handoff_id=stable_id(task, f"handoff:{target}:{action}"),
                    case_id=task.case_id,
                    task_id=task.task_id,
                    chain_id=task.chain_id,
                    source_role=task.role,
                    target=target,
                    action=action,
                    inputs=task.inputs,
                    examiner_id=task.examiner_id,
                    result_reference=result_id,
                    deadline=task.expires_at,
                )
            )
        report = Report(
            message_id=stable_id(task, "report"),
            case_id=task.case_id,
            correlation_id=task.correlation_id,
            created_at=datetime.now(UTC),
            expires_at=task.expires_at,
            command_id=task.command_id,
            inputs=task.inputs,
            agent_role=task.role,
            examiner_id=task.examiner_id,
            status=status,
            reason=reason,
            result_reference=result_id,
            evidence_references=tuple(dict.fromkeys(f.reference for f in findings)),
        )
        completion = Completion(
            result_id=result_id,
            task_id=task.task_id,
            chain_id=task.chain_id,
            case_id=task.case_id,
            record_version=task.record_version,
            inputs=task.inputs,
            report=report,
            findings=findings,
            gaps=gaps,
            risk=self.risk,
            verification=self.verification,
            handoffs=tuple(handoffs),
            package_ready=status == "completed" and task.role == Role.EXAMINER,
            event_kind=(
                "review.package-ready.v1"
                if status == "completed" and task.role == Role.EXAMINER
                else None
            ),
        )
        try:
            self.commit_attempted = True
            acknowledgment = await self.binding.commit(task, completion)
        except (AgentFailure, TimeoutError):
            raise CommitUnconfirmed("result_persistence_unconfirmed") from None
        if acknowledgment != result_id:
            raise CommitUnconfirmed("result_not_acknowledged")
        return completion
