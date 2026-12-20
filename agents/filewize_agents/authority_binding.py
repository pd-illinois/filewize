"""Source-only WorkflowBinding adapter. No endpoint, credentials or runtime fallback."""

from asyncio import Lock
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID, uuid5

from pydantic import ValidationError

from .bindings import AgentFailure, CommitUnconfirmed
from .contracts import Action, Completion, Observation, Principal, Role, Task, Usage
from .invocations import (
    DispatchAuthority,
    InvocationAdmission,
    InvocationRequest,
    validate_admission,
)


class AuthorityPort(Protocol):
    """Protected, authenticated round trips; implementations must never connect to local DB.

    The deployed identity attestation and transport are deliberately unbound. The port
    owns workload/original-actor verification and must return only committed acknowledgments.
    """

    async def resolve(self, principal: Principal, role: Role) -> Task: ...
    async def begin(self, task: Task, invocation_id: str) -> UUID: ...
    async def assert_current(self, task: Task, lease: UUID) -> None: ...
    async def reserve(
        self, task: Task, lease: UUID, reservation_id: UUID, charge: Usage
    ) -> Usage: ...
    async def invoke(
        self, task: Task, lease: UUID, action: Action, operation_id: UUID
    ) -> Observation: ...
    async def commit(self, task: Task, lease: UUID, completion: Completion) -> UUID: ...


@dataclass
class Turn:
    principal: Principal
    task: Task
    lease: UUID | None = None
    reservation_sequence: int = 0
    reservation_lock: Lock = field(default_factory=Lock)


class ProtectedAgentBinding:
    def __init__(
        self, *, role: Role, authority: AuthorityPort | None = None, colleague_dispatcher=None
    ):
        self.role = role
        self.authority = authority
        self.colleague_dispatcher = colleague_dispatcher
        self.turn: ContextVar[Turn | None] = ContextVar("filewize_agent_turn", default=None)

    async def _call(self, name, *args):
        if self.authority is None:
            raise AgentFailure("agent_identity_and_transport_not_bound")
        return await getattr(self.authority, name)(*args)

    def _turn(self, task, *, require_lease=True):
        turn = self.turn.get()
        if turn is None or turn.task != task or task.role != self.role:
            raise AgentFailure("agent_turn_not_bound")
        if require_lease and turn.lease is None:
            raise AgentFailure("agent_lease_required")
        return turn

    async def resolve(self, principal, role):
        self.turn.set(None)
        if role != self.role:
            raise AgentFailure("agent_role_mismatch")
        task = await self._call("resolve", principal, role)
        if not isinstance(task, Task) or (
            task.tenant_id != principal.tenant_id
            or task.actor_id != principal.actor_id
            or task.role != role
        ):
            raise AgentFailure("agent_resolution_not_acknowledged")
        try:
            task = Task.model_validate(task.model_dump(mode="json"))
        except ValidationError:
            raise AgentFailure("agent_resolution_invalid") from None
        self.turn.set(Turn(principal, task))
        return task

    async def colleague_command(self, principal, command):
        self.turn.set(None)
        if self.role != Role.FRAUD:
            raise AgentFailure("colleague_role_not_permitted")
        return await self._call("colleague_command", principal, command)

    async def colleague_action(self, context, intent):
        self.turn.set(None)
        if (
            self.role != Role.FRAUD
            or self.colleague_dispatcher is None
            or self.colleague_dispatcher.tools is None
        ):
            raise AgentFailure("colleague_actions_not_bound")
        return await self.colleague_dispatcher.tools.explicit(context, intent)

    async def colleague_meeting_event(self, context):
        self.turn.set(None)
        if (
            self.role != Role.FRAUD
            or self.colleague_dispatcher is None
            or self.colleague_dispatcher.tools is None
        ):
            raise AgentFailure("colleague_actions_not_bound")
        return await self.colleague_dispatcher.tools.event(context)

    async def admit_invocation(self, request: InvocationRequest) -> InvocationAdmission:
        self.turn.set(None)
        if not isinstance(self.authority, DispatchAuthority):
            raise AgentFailure("background_authority_not_bound")
        admission = validate_admission(await self._call("resolve_dispatch", request, self.role))
        principal, task = admission.principal, admission.task
        if (
            task.role != self.role
            or task.tenant_id != principal.tenant_id
            or task.actor_id != principal.actor_id
            or principal.activity_id != str(request.invocation_id)
        ):
            raise AgentFailure("background_admission_mismatch")
        self.turn.set(Turn(principal, task))
        return admission

    async def begin(self, task, invocation_id):
        turn = self._turn(task, require_lease=False)
        if invocation_id != turn.principal.activity_id or turn.lease is not None:
            raise AgentFailure("agent_invocation_replayed")
        lease = await self._call("begin", task, invocation_id)
        if not isinstance(lease, UUID):
            raise AgentFailure("agent_admission_not_acknowledged")
        turn.lease = lease

    async def assert_current(self, task):
        turn = self._turn(task)
        await self._call("assert_current", task, turn.lease)

    async def reserve(self, task, charge):
        turn = self._turn(task)
        lease = turn.lease
        if lease is None:
            raise AgentFailure("agent_lease_required")
        async with turn.reservation_lock:
            reservation_id = uuid5(lease, f"reservation:{turn.reservation_sequence}")
            used = await self._call("reserve", task, turn.lease, reservation_id, charge)
            if not isinstance(used, Usage):
                raise AgentFailure("budget_reservation_not_acknowledged")
            turn.reservation_sequence += 1
            return used

    async def invoke(self, task, action, operation_id):
        turn = self._turn(task)
        result = await self._call("invoke", task, turn.lease, action, operation_id)
        if not isinstance(result, Observation):
            raise AgentFailure("agent_tool_result_not_acknowledged")
        return result

    async def commit(self, task, completion):
        turn = self._turn(task)
        try:
            result = await self._call("commit", task, turn.lease, completion)
        except (AgentFailure, OSError):
            raise CommitUnconfirmed("agent_completion_unconfirmed") from None
        if result != completion.result_id:
            raise CommitUnconfirmed("agent_completion_unconfirmed")
        return result


def create_binding(*, role):
    # A configured factory must not silently substitute a local authority or a successful stub.
    raise AgentFailure("agent_identity_and_transport_not_bound")
