from collections import deque
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest

from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import (
    Action,
    Evidence,
    ModelTurn,
    Observation,
    Risk,
    Role,
    Task,
    Tool,
    Usage,
    Verification,
    Versions,
)


def uid(label):
    return uuid5(NAMESPACE_URL, f"fabricated-filewize-fixture:{label}")


def action(kind="finish", *, tool=None, findings=(), gaps=(), recheck_role=None, path=None):
    return Action(
        kind=kind,
        tool=tool,
        proofing_path=path,
        findings=findings,
        gaps=gaps,
        recheck_role=recheck_role,
    )


def make_task(role=Role.FRAUD, *, used=None):
    now = datetime.now(UTC)
    return Task(
        task_id=uid(f"task:{role}"),
        chain_id=uid("chain"),
        command_id=uid("command"),
        case_id=uid("case"),
        correlation_id=uid("correlation"),
        examiner_id=uid("examiner"),
        tenant_id=uid("tenant"),
        actor_id=uid("examiner"),
        role=role,
        record_version=4,
        inputs=Versions(
            filing=1,
            evidence=2,
            proofing_requirement=1,
            policy="synthetic-v1",
        ),
        audience="assigned-examiner",
        taxpayer_id=None,
        issued_at=now - timedelta(seconds=2),
        snapshot_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(minutes=5),
        synthetic=True,
        used=used
        or Usage(
            tool_calls=0,
            model_calls=0,
            total_tokens=0,
            active_seconds=0,
            revisions=0,
            rechecks=0,
        ),
        allowed_proofing_paths=("portal_simulation",),
    )


def evidence(task, kind, *, audience="internal", text=None, quotable=True):
    return Evidence(
        reference=uid(kind),
        case_id=task.case_id,
        inputs=task.inputs,
        record_version=task.record_version,
        audience=audience,
        kind=kind,
        text=text or f"Fabricated synthetic {kind}; no real taxpayer data.",
        quotable=quotable,
        expires_at=task.expires_at,
    )


def assessments(task, *, outcome="passed"):
    risk = Risk(
        assessment_id=uid("risk-assessment"),
        case_id=task.case_id,
        inputs=task.inputs,
        source="simulation",
        model_version="synthetic-rules-v1",
        score=0.15,
        reason_codes=("fabricated_scenario",),
        source_references=(uid("features"),),
        synthetic=True,
    )
    verification = Verification(
        assessment_id=uid("verification-assessment"),
        case_id=task.case_id,
        inputs=task.inputs,
        risk_assessment_id=risk.assessment_id,
        evidence_references=(uid("documents"),),
        document_completeness="complete",
        proofing_outcome=outcome,
        proofing_source="provider_simulation",
        return_challenge_outcome="passed" if outcome == "passed" else "not_started",
        method_version="synthetic-proofing-v1",
        synthetic=True,
    )
    return risk, verification


class ScriptedPlanner:
    def __init__(self, actions):
        self.actions = deque(actions)
        self.payloads = []

    async def choose(self, instructions, payload):
        self.payloads.append(payload)
        if not self.actions:
            raise AssertionError("Unexpected extra model call")
        return ModelTurn(action=self.actions.popleft(), total_tokens=200)


class MemoryBinding:
    """Offline fake only; deliberately not an installable production binding."""

    def __init__(self, task, observations=()):
        self.task = task
        self.observations = {item.tool: item for item in observations}
        self.calls = []
        self.reservations = []
        self.completions = []
        self.invocations = set()
        self.current = True
        self.acknowledge = True
        self.persisted_usage = None

    async def resolve(self, principal, role):
        return self.task

    async def begin(self, task, invocation_id):
        if invocation_id in self.invocations:
            raise AgentFailure("duplicate_invocation")
        self.invocations.add(invocation_id)
        if self.persisted_usage is None:
            self.persisted_usage = task.used

    async def assert_current(self, task):
        if not self.current:
            raise AgentFailure("authoritative_context_changed")

    async def reserve(self, task, charge):
        self.reservations.append(charge)
        self.persisted_usage = Usage.model_validate(
            {
                key: getattr(self.persisted_usage, key) + getattr(charge, key)
                for key in Usage.model_fields
            }
        )
        return self.persisted_usage

    async def invoke(self, task, request, operation_id):
        self.calls.append((request, operation_id))
        return self.observations[request.tool]

    async def commit(self, task, completion):
        await self.assert_current(task)
        self.completions.append(completion)
        return completion.result_id if self.acknowledge else uid("wrong-ack")


@pytest.fixture
def fraud():
    task = make_task()
    risk, _ = assessments(task)
    feature = evidence(task, "features", quotable=False)
    score = evidence(task, "risk")
    observations = (
        Observation(tool=Tool.FEATURES, evidence=(feature,), state="completed"),
        Observation(tool=Tool.SCORE, evidence=(score,), risk=risk, state="completed"),
    )
    binding = MemoryBinding(task, observations)
    planner = ScriptedPlanner(
        (
            action("tool", tool=Tool.FEATURES),
            action("tool", tool=Tool.SCORE),
            action(),
        )
    )
    return task, binding, planner
