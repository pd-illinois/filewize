from typing import Protocol, runtime_checkable
from uuid import UUID

from .contracts import Action, Completion, ModelTurn, Observation, Principal, Role, Task, Usage


class AgentFailure(RuntimeError):
    """A fixed error code only; never interpolate user text or provider bodies."""


class CommitUnconfirmed(AgentFailure):
    """Reconcile the stable result ID; never retry a different outcome in this turn."""


@runtime_checkable
class WorkflowBinding(Protocol):
    """Integration port, NOT a new HTTP protocol or an authorization implementation.

    Implement on approved cloud tools/current-state exchange. Authenticate workload AND
    original caller; resolve by tenant/actor/conversation, never by a chat-supplied case ID.
    Reject absent, ambiguous, stale, expired or unauthorized context and local-backend outage.
    Return only field/audience-filtered synthetic inputs. No localhost/DB connection.

    begin must atomically deduplicate invocation_id, reject already completed tasks and
    acquire a task/chain lease.
    assert_current must verify that lease, fresh authoritative versions, caller, assignment
    and revocation. reserve must atomically record usage against the persisted aggregate chain
    (including other agents/rechecks/redelivery) and return post-charge aggregate Usage.
    Usage is observational; no allowance is enforced.

    invoke must enforce role/task/policy allowlists again and idempotently persist requests
    under operation_id before dispatch. Provider errors/pending are not business success.
    commit must atomically recheck current versions/ownership/lease/expiry and persist
    completion, all examiner reports, handoffs, human tasks and their outbox records.
    Return the durable result ID only after acknowledgment; duplicate commits are idempotent.
    Owned exception/recovery tasks for admission/auth/commit failures belong to the workflow.
    No chat notification is a substitute for this contract.
    """

    async def resolve(self, principal: Principal, role: Role) -> Task: ...

    async def begin(self, task: Task, invocation_id: str) -> None: ...

    async def assert_current(self, task: Task) -> None: ...

    async def reserve(self, task: Task, charge: Usage) -> Usage: ...

    async def invoke(self, task: Task, action: Action, operation_id: UUID) -> Observation: ...

    async def commit(self, task: Task, completion: Completion) -> UUID: ...


class Planner(Protocol):
    async def choose(self, instructions: str, payload: str) -> ModelTurn: ...
