"""Outbound-only authority worker; queue RBAC supplies workload identity, not message fields."""

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID, uuid4, uuid5

from azure.core.exceptions import AzureError
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from filewize_agents.authority_exchange import AuthorityReply, AuthorityRequest
from filewize_agents.colleague import ColleagueReply, ColleagueRequest
from filewize_agents.colleague_actions import ActionRequest
from filewize_agents.contracts import Action, Contract, Principal, Role, Task, Tool, Usage
from filewize_agents.examiner_contract import ExaminerReply, ExaminerRequest
from filewize_agents.help_contract import HelpReply, HelpRequest
from filewize_agents.invocations import DispatchAdmission, InvocationRequest
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from pydantic import Field, TypeAdapter, ValidationError, model_validator

from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation
from filewize.cases import Cases, fingerprint
from filewize.errors import CaseError
from filewize.expiry import NO_EXPIRY, bounded_ttl

logger = logging.getLogger("filewize.agent_exchange")
MAX_MESSAGE_BYTES = 65536


class ReplayContext(Contract):
    schema_version: Literal["1"] = "1"
    operation: Literal[
        "rejected", "resolve_dispatch", "begin", "assert_current", "reserve", "invoke", "commit"
    ]
    task_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    lease: UUID | None = None
    operation_id: UUID | None = None
    action: Action | None = None
    charge_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    completion_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def operation_fields(self) -> Self:
        required = {
            "rejected": set(),
            "resolve_dispatch": set(),
            "begin": {"task_hash"},
            "assert_current": {"task_hash", "lease"},
            "reserve": {"task_hash", "lease", "operation_id", "charge_hash"},
            "invoke": {"task_hash", "lease", "operation_id", "action"},
            "commit": {"task_hash", "lease", "completion_hash"},
        }[self.operation]
        fields = ("task_hash", "lease", "operation_id", "action", "charge_hash", "completion_hash")
        if {name for name in fields if getattr(self, name) is not None} != required:
            raise ValueError("invalid_authority_replay_context")
        if self.action is not None and self.action.kind != "tool":
            raise ValueError("invalid_authority_replay_action")
        return self

    @classmethod
    def from_request(cls, request: AuthorityRequest, reply: AuthorityReply) -> Self:
        if reply.status == "rejected":
            return cls(operation="rejected")
        return cls(
            operation=request.operation,
            task_hash=task_hash(request.task) if request.task is not None else None,
            lease=request.lease,
            operation_id=request.operation_id,
            action=request.action,
            charge_hash=fingerprint(request.charge.model_dump()) if request.charge else None,
            completion_hash=(
                fingerprint(request.completion.model_dump(mode="json"))
                if request.completion
                else None
            ),
        )


def task_hash(task: Task) -> str:
    return fingerprint(task.model_dump(mode="json", exclude={"used", "snapshot_at"}))


class TransactionDatabase:
    def __init__(self, database, connection):
        self.settings = database.settings
        self.connection = connection

    @contextmanager
    def transaction(self):
        yield self.connection


class AuthorityProcessor:
    def __init__(self, authority: AgentAuthority):
        self.authority = authority

    def issue_for_work(self, work_id, *, now=None):
        """Internal durable submission trigger, never an examiner impersonation."""
        now = now or datetime.now(UTC)
        with self.authority.database.transaction() as connection:
            authority = self._bound(connection)
            metadata = connection.execute(
                "SELECT case_id FROM agent_delivery_work WHERE work_id=%s", (work_id,)
            ).fetchone()
            if metadata is None:
                raise CaseError("agent_work_not_found", 404)
            case = connection.execute(
                "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (metadata["case_id"],)
            ).fetchone()
            work = connection.execute(
                "SELECT * FROM agent_delivery_work WHERE work_id=%s FOR UPDATE", (work_id,)
            ).fetchone()
            if work is None:
                raise CaseError("agent_work_not_found", 404)
            if work["dispatch_id"]:
                dispatch = connection.execute(
                    "SELECT * FROM agent_dispatches WHERE dispatch_id=%s", (work["dispatch_id"],)
                ).fetchone()
                from filewize.agent_delivery import input_digest

                if (
                    case["inputs"] != work["inputs"]
                    or input_digest(connection, case) != work["input_digest"]
                ):
                    raise CaseError("agent_work_input_changed")
                principal = Principal.model_validate(dispatch["principal"])
                authority.resolve(
                    AuthenticatedInvocation(
                        tenant_id=dispatch["tenant_id"],
                        actor_id=principal.actor_id,
                        workload_id=dispatch["workload_id"],
                        role=Role(dispatch["role"]),
                        conversation_id=principal.conversation_id,
                        activity_id=principal.activity_id,
                        expires_at=dispatch["expires_at"],
                    ),
                    principal,
                    Role(work["role"]),
                    now=now,
                )
                return InvocationRequest(
                    schema_version="1",
                    invocation_id=dispatch["invocation_id"],
                    dispatch_id=dispatch["dispatch_id"],
                )
            dispatch_id = uuid5(work_id, "dispatch")
            conversation = str(dispatch_id)
            role = Role(work["role"])
            authority.grant(
                None,
                work["case_id"],
                role,
                conversation,
                now=now,
                work_id=work_id,
            )
            identity = AuthenticatedInvocation(
                tenant_id=authority.database.settings.tenant_id,
                actor_id=work["initiating_actor_id"],
                workload_id=authority.workloads[role],
                role=role,
                conversation_id=conversation,
                activity_id=str(uuid5(work_id, "invocation")),
                expires_at=NO_EXPIRY,
            )
            invocation = AuthorityProcessor(authority).issue_dispatch(
                identity, dispatch_id=dispatch_id, now=now
            )
            connection.execute(
                "UPDATE agent_delivery_work SET dispatch_id=%s WHERE work_id=%s",
                (invocation.dispatch_id, work_id),
            )
            return invocation

    def issue_for_examiner(
        self, examiner, case_id, role: Role, expected_version, idempotency_key, *, now=None
    ) -> InvocationRequest:
        """The API supplies its verified principal; actor, budget and workload are server-owned."""
        now = now or datetime.now(UTC)
        if role == Role.HELP:
            raise CaseError("role_not_permitted", 403)
        with self.authority.database.transaction() as connection:
            authority = self._bound(connection)
            connection.execute("SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE", (case_id,))
            case = Cases(authority.database).get(examiner, case_id, examiner=True)
            if case.record_version != expected_version:
                raise CaseError("stale_record_version")
            dispatch_id = uuid5(case_id, f"dispatch:{examiner.subject}:{idempotency_key}")
            conversation = str(dispatch_id)
            task_id = authority.grant(
                examiner,
                case_id,
                role,
                conversation,
                now=now,
            )
            task_expiry = connection.execute(
                "SELECT (payload->>'expires_at')::timestamptz AS expires_at "
                "FROM agent_tasks WHERE task_id=%s",
                (task_id,),
            ).fetchone()["expires_at"]
            identity = AuthenticatedInvocation(
                tenant_id=authority.database.settings.tenant_id,
                actor_id=examiner.subject,
                workload_id=authority.workloads[role],
                role=role,
                conversation_id=conversation,
                activity_id=str(uuid5(dispatch_id, "invocation")),
                expires_at=task_expiry,
            )
            return AuthorityProcessor(authority).issue_dispatch(
                identity, dispatch_id=dispatch_id, now=now
            )

    def issue_dispatch(
        self, identity: AuthenticatedInvocation, *, dispatch_id=None, now=None
    ) -> InvocationRequest:
        """Internal authenticated workflow admission only; never a caller-controlled endpoint."""
        now = now or datetime.now(UTC)
        principal = Principal(
            tenant_id=identity.tenant_id,
            actor_id=identity.actor_id,
            conversation_id=identity.conversation_id,
            activity_id=identity.activity_id,
        )
        self.authority._identity(identity, principal, identity.role, now)
        try:
            invocation_id = UUID(identity.activity_id)
        except ValueError:
            raise CaseError("background_invocation_uuid_required") from None
        with self.authority.database.transaction() as connection:
            authority = self._bound(connection)
            task = authority.resolve(identity, principal, identity.role, now=now)
            request = InvocationRequest(
                schema_version="1",
                invocation_id=invocation_id,
                dispatch_id=dispatch_id or uuid4(),
            )
            existing = connection.execute(
                "SELECT * FROM agent_dispatches WHERE dispatch_id=%s FOR UPDATE",
                (request.dispatch_id,),
            ).fetchone()
            if existing:
                if (
                    existing["task_id"] != task.task_id
                    or existing["tenant_id"] != identity.tenant_id
                    or existing["workload_id"] != identity.workload_id
                    or existing["role"] != identity.role.value
                    or existing["invocation_id"] != invocation_id
                    or existing["principal"] != principal.model_dump(mode="json")
                ):
                    raise CaseError("agent_dispatch_reused")
                if existing["expires_at"] <= now:
                    raise CaseError("agent_dispatch_expired")
                return request
            connection.execute(
                "INSERT INTO agent_dispatches VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    request.dispatch_id,
                    task.task_id,
                    identity.tenant_id,
                    identity.workload_id,
                    identity.role.value,
                    invocation_id,
                    Jsonb(principal.model_dump(mode="json")),
                    min(identity.expires_at, task.expires_at),
                ),
            )
        return request

    @staticmethod
    def _notice_reference(authority, task, role):
        """Only the Fraud agent is deployed to accept the dispatch-notice field."""
        if role != Role.FRAUD:
            return None
        with authority.database.transaction() as connection:
            row = connection.execute(
                "SELECT claim_reference FROM cases WHERE case_id=%s", (task.case_id,)
            ).fetchone()
        return row["claim_reference"] if row else None

    def _bound(self, connection):
        return AgentAuthority(
            TransactionDatabase(self.authority.database, connection),
            workloads=self.authority.workloads,
            operations_owner=self.authority.operations_owner,
            fraud_scorer=self.authority.fraud_scorer,
            tampering_scorer=self.authority.tampering_scorer,
            id_analyzer=self.authority.id_analyzer,
            release_service=None
            if self.authority.release_service_factory
            else self.authority.release_service,
            release_service_factory=self.authority.release_service_factory,
            hold_release_executor=self.authority.hold_release_executor,
        )

    @staticmethod
    def _lock_evidence(connection, case_id):
        connection.execute(
            "SELECT message_id FROM outbox WHERE case_id=%s AND kind='case.submitted.v1' FOR SHARE",
            (case_id,),
        ).fetchall()
        connection.execute(
            "SELECT document_id FROM uploaded_documents WHERE case_id=%s "
            "ORDER BY document_id FOR UPDATE",
            (case_id,),
        ).fetchall()
        connection.execute(
            "SELECT a.document_id FROM document_admissions a "
            "JOIN uploaded_documents d ON d.document_id=a.document_id "
            "WHERE d.case_id=%s ORDER BY a.document_id FOR SHARE OF a",
            (case_id,),
        ).fetchall()
        connection.execute(
            "SELECT r.review_id FROM document_reviews r JOIN cases c "
            "ON r.review_id::text=c.filing->>'review_id' "
            "WHERE c.case_id=%s FOR SHARE OF r",
            (case_id,),
        ).fetchall()

    def _validate_cached_reply(
        self, connection, dispatch, principal, identity, context, reply, now
    ):
        authority = self._bound(connection)
        if (
            reply.dispatch_id != dispatch["dispatch_id"]
            or reply.invocation_id != dispatch["invocation_id"]
            or reply.expires_at <= now
        ):
            raise CaseError("authority_context_changed", 403)
        if reply.expires_at > dispatch["expires_at"]:
            raise CaseError("authority_dispatch_mismatch", 403)
        authority._identity(identity, principal, identity.role, now)
        if reply.status == "rejected":
            if context.operation != "rejected":
                raise CaseError("authority_context_changed", 403)
            return
        if context.operation == "rejected":
            raise CaseError("authority_context_changed", 403)
        if context.operation == "resolve_dispatch":
            admission = DispatchAdmission.model_validate(reply.result)
            if admission.dispatch_expires_at != dispatch["expires_at"]:
                raise CaseError("authority_dispatch_mismatch", 403)
            if admission.principal != principal or admission.task.task_id != dispatch["task_id"]:
                raise CaseError("authority_context_changed", 403)
            current_task = authority.resolve(identity, principal, identity.role, now=now)
            authority._task_matches(admission.task, current_task)
            if admission.task.used != current_task.used:
                raise CaseError("authority_context_changed", 403)
            return

        lease = context.lease
        if context.operation == "begin":
            if set(reply.result) != {"lease"}:
                raise CaseError("authority_context_changed", 403)
            try:
                lease = UUID(reply.result["lease"])
            except (TypeError, ValueError):
                raise CaseError("authority_context_changed", 403) from None
        _, chain, stored, task = authority._current(
            connection,
            identity,
            dispatch["task_id"],
            now,
            lease=lease,
            require_lease=True,
            allow_completed=context.operation in {"assert_current", "commit"},
        )
        if task_hash(task) != context.task_hash:
            raise CaseError("authority_task_mismatch", 403)
        if context.operation in {"begin", "assert_current"}:
            if context.operation == "assert_current" and reply.result != {}:
                raise CaseError("authority_context_changed", 403)
            return
        if context.operation == "reserve":
            reservation = connection.execute(
                "SELECT * FROM agent_reservations WHERE reservation_id=%s FOR UPDATE",
                (context.operation_id,),
            ).fetchone()
            if (
                reservation is None
                or reservation["task_id"] != task.task_id
                or reservation["lease_id"] != lease
                or reservation["charge_hash"] != context.charge_hash
                or Usage.model_validate(chain["used"]).model_dump(mode="json") != reply.result
            ):
                raise CaseError("authority_context_changed", 403)
            return
        if context.operation == "invoke":
            operation = connection.execute(
                "SELECT task_id FROM agent_operations WHERE operation_id=%s FOR UPDATE",
                (context.operation_id,),
            ).fetchone()
            if operation is None or operation["task_id"] != task.task_id:
                raise CaseError("authority_operation_missing", 403)
            if (
                context.action.tool in {Tool.PROOFING, Tool.PROOFING_RESULT}
                and not authority.database.settings.verification_mock_proofing_enabled
            ):
                raise CaseError("agent_provider_not_admitted", 424)
            observation = authority.invoke(
                identity, task, lease, context.action, context.operation_id, now=now
            )
            if observation.model_dump(mode="json") != reply.result:
                raise CaseError("authority_context_changed", 403)
            return
        completion = connection.execute(
            "SELECT * FROM agent_completions WHERE task_id=%s FOR UPDATE", (task.task_id,)
        ).fetchone()
        if (
            stored["status"] != "completed"
            or completion is None
            or completion["payload_hash"] != context.completion_hash
            or completion["canonical_hash"] is None
            or fingerprint(completion["payload"]) != completion["canonical_hash"]
            or reply.result != {"result_id": str(completion["result_id"])}
        ):
            raise CaseError("authority_context_changed", 403)

    def process(
        self,
        request: AuthorityRequest
        | ColleagueRequest
        | ActionRequest
        | HelpRequest
        | ExaminerRequest,
        *,
        queue_role: Role,
        now=None,
    ) -> AuthorityReply | ColleagueReply | HelpReply | ExaminerReply:
        """queue_role comes from operator-configured exclusive queues, never the AMQP body."""
        if isinstance(request, ExaminerRequest):
            from filewize.examiner_exchange import ExaminerAssistantService

            return ExaminerAssistantService(self.authority.database).handle(
                request,
                queue_role=queue_role,
                workload=self.authority.workloads.get(queue_role),
                now=now,
            )
        if isinstance(request, HelpRequest):
            from filewize.help_service import HelpService

            return HelpService(self.authority.database).handle(
                request,
                queue_role=queue_role,
                workload=self.authority.workloads.get(queue_role),
                now=now,
            )
        if isinstance(request, ActionRequest):
            from filewize.colleague import HiredBinding
            from filewize.colleague_actions import Actions

            return Actions(self.authority.database, HiredBinding.from_env()).handle(
                request,
                queue_role=queue_role,
                workload=self.authority.workloads.get(queue_role),
                now=now,
            )
        if isinstance(request, ColleagueRequest):
            from filewize.colleague import ColleagueService, HiredBinding

            return ColleagueService(self.authority.database, HiredBinding.from_env()).handle(
                request,
                queue_role=queue_role,
                workload=self.authority.workloads.get(queue_role),
                now=now,
            )
        fixed_now = now
        now = now or datetime.now(UTC)
        request = AuthorityRequest.model_validate(request.model_dump(mode="json"))
        if request.expires_at <= now:
            raise CaseError("authority_request_expired")
        digest = fingerprint(request.model_dump(mode="json"))
        with self.authority.database.transaction() as connection:
            metadata = connection.execute(
                "SELECT t.case_id,t.task_id FROM agent_dispatches d JOIN agent_tasks t "
                "ON t.task_id=d.task_id WHERE d.dispatch_id=%s",
                (request.dispatch_id,),
            ).fetchone()
            if metadata:
                connection.execute(
                    "SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE",
                    (metadata["case_id"],),
                )
            dispatch = connection.execute(
                "SELECT * FROM agent_dispatches WHERE dispatch_id=%s FOR UPDATE",
                (request.dispatch_id,),
            ).fetchone()
            if fixed_now is None:
                now = datetime.now(UTC)
            if request.expires_at <= now:
                raise CaseError("authority_request_expired")
            if (
                dispatch is None
                or metadata is None
                or dispatch["task_id"] != metadata["task_id"]
                or dispatch["role"] != queue_role.value
                or dispatch["workload_id"] != self.authority.workloads.get(queue_role)
                or dispatch["tenant_id"] != self.authority.database.settings.tenant_id
                or dispatch["invocation_id"] != request.invocation_id
                or dispatch["expires_at"] <= now
                or (
                    request.operation != "resolve_dispatch"
                    and request.expires_at > dispatch["expires_at"]
                )
            ):
                raise CaseError("authority_dispatch_mismatch", 403)
            principal = Principal.model_validate(dispatch["principal"])
            identity = AuthenticatedInvocation(
                tenant_id=dispatch["tenant_id"],
                actor_id=principal.actor_id,
                workload_id=dispatch["workload_id"],
                role=queue_role,
                conversation_id=principal.conversation_id,
                activity_id=str(dispatch["invocation_id"]),
                expires_at=dispatch["expires_at"],
            )
            authority = self._bound(connection)
            prior = connection.execute(
                "SELECT * FROM agent_authority_replies WHERE message_id=%s",
                (request.message_id,),
            ).fetchone()
            if prior:
                if prior["dispatch_id"] != request.dispatch_id or prior["request_hash"] != digest:
                    raise CaseError("authority_request_reused", 403)
                reply = AuthorityReply.model_validate(prior["payload"])
                context = ReplayContext.from_request(request, reply)
                if context.operation == "invoke":
                    self._lock_evidence(connection, metadata["case_id"])
                    if fixed_now is None:
                        now = datetime.now(UTC)
                self._validate_cached_reply(
                    connection, dispatch, principal, identity, context, reply, now
                )
                connection.execute(
                    "UPDATE agent_authority_replies SET published_at=NULL,replay_context=%s,"
                    "suppressed_at=NULL,suppression_code=NULL WHERE message_id=%s",
                    (Jsonb(context.model_dump(mode="json")), request.message_id),
                )
                return reply
            try:
                # Roll back any rejected operation while committing its fixed-code reply.
                with connection.transaction():
                    result = self._execute(authority, identity, principal, request, dispatch, now)
                reply = AuthorityReply(
                    request_id=request.message_id,
                    invocation_id=request.invocation_id,
                    dispatch_id=request.dispatch_id,
                    expires_at=min(request.expires_at, dispatch["expires_at"]),
                    status="committed",
                    result=result,
                )
            except CaseError as error:
                if error.status == 503:
                    raise
                logger.warning("authority_operation_rejected")
                reply = AuthorityReply(
                    request_id=request.message_id,
                    invocation_id=request.invocation_id,
                    dispatch_id=request.dispatch_id,
                    expires_at=min(request.expires_at, dispatch["expires_at"]),
                    status="rejected",
                    error=(
                        "provider_not_admitted"
                        if error.code == "agent_provider_not_admitted"
                        else "authority_rejected"
                    ),
                )
            context = ReplayContext.from_request(request, reply)
            connection.execute(
                "INSERT INTO agent_authority_replies "
                "(message_id,dispatch_id,request_hash,payload,expires_at,replay_context) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    request.message_id,
                    request.dispatch_id,
                    digest,
                    Jsonb(reply.model_dump(mode="json")),
                    reply.expires_at,
                    Jsonb(context.model_dump(mode="json")),
                ),
            )
        return reply

    @staticmethod
    def _execute(authority, identity, principal, request, dispatch, now):
        if request.operation == "resolve_dispatch":
            task = authority.resolve(identity, principal, identity.role, now=now)
            if task.task_id != dispatch["task_id"]:
                raise CaseError("authority_context_changed", 403)
            authority.acknowledge(identity, task, now=now)
            admission = DispatchAdmission(
                principal=principal,
                task=task,
                dispatch_expires_at=dispatch["expires_at"],
                claim_reference=AuthorityProcessor._notice_reference(
                    authority, task, identity.role
                ),
            ).model_dump(mode="json")
            # Agents that predate this field reject unknown keys, so omit it when unused.
            if admission["claim_reference"] is None:
                del admission["claim_reference"]
            return admission
        if request.task is None or request.task.task_id != dispatch["task_id"]:
            raise CaseError("authority_task_mismatch", 403)
        if request.operation == "begin":
            return {
                "lease": str(authority.begin(identity, request.task, identity.activity_id, now=now))
            }
        if request.operation == "assert_current":
            authority.assert_current(identity, request.task, request.lease, now=now)
            return {}
        if request.operation == "reserve":
            return authority.reserve(
                identity, request.task, request.lease, request.operation_id, request.charge, now=now
            ).model_dump(mode="json")
        if request.operation == "invoke":
            if (
                request.action.tool in {Tool.PROOFING, Tool.PROOFING_RESULT}
                and not authority.database.settings.verification_mock_proofing_enabled
            ):
                raise CaseError("agent_provider_not_admitted", 424)
            return authority.invoke(
                identity, request.task, request.lease, request.action, request.operation_id, now=now
            ).model_dump(mode="json")
        return {
            "result_id": str(
                authority.commit(identity, request.task, request.lease, request.completion, now=now)
            )
        }

    def publish_once(self, transport, *, queue_role: Role, now=None) -> bool:
        fixed_now = now
        now = now or datetime.now(UTC)
        with self.authority.database.transaction() as connection:
            candidate = connection.execute(
                "SELECT r.message_id,r.dispatch_id,t.case_id,t.task_id "
                "FROM agent_authority_replies r "
                "JOIN agent_dispatches d ON d.dispatch_id=r.dispatch_id "
                "JOIN agent_tasks t ON t.task_id=d.task_id "
                "WHERE r.published_at IS NULL AND r.suppressed_at IS NULL "
                "AND d.role=%s ORDER BY (r.expires_at<=%s),r.expires_at,r.message_id LIMIT 1",
                (queue_role.value, now),
            ).fetchone()
            if candidate is None:
                from filewize.colleague import publish_reply
                from filewize.examiner_exchange import publish_examiner_reply
                from filewize.help_service import publish_help_reply

                return (
                    publish_reply(
                        self.authority.database, transport, queue_role=queue_role, now=now
                    )
                    or publish_help_reply(
                        self.authority.database, transport, queue_role=queue_role, now=now
                    )
                    or publish_examiner_reply(
                        self.authority.database, transport, queue_role=queue_role, now=now
                    )
                )
            connection.execute(
                "SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE", (candidate["case_id"],)
            )
            dispatch = connection.execute(
                "SELECT * FROM agent_dispatches WHERE dispatch_id=%s FOR UPDATE",
                (candidate["dispatch_id"],),
            ).fetchone()
            row = connection.execute(
                "SELECT * FROM agent_authority_replies WHERE message_id=%s FOR UPDATE",
                (candidate["message_id"],),
            ).fetchone()
            if fixed_now is None:
                now = datetime.now(UTC)
            if row is None or row["published_at"] is not None or row["suppressed_at"] is not None:
                return False
            context = None
            try:
                with connection.transaction():
                    if (
                        not self.authority.operations_owner
                        or not self.authority.database.settings.tenant_id
                        or not self.authority.workloads.get(queue_role)
                    ):
                        raise CaseError("agent_admission_not_configured", 503)
                    if (
                        dispatch is None
                        or row["dispatch_id"] != dispatch["dispatch_id"]
                        or dispatch["task_id"] != candidate["task_id"]
                        or dispatch["role"] != queue_role.value
                        or dispatch["workload_id"] != self.authority.workloads.get(queue_role)
                        or dispatch["tenant_id"] != self.authority.database.settings.tenant_id
                        or row["replay_context"] is None
                    ):
                        raise CaseError("authority_context_changed", 403)
                    reply = AuthorityReply.model_validate(row["payload"])
                    context = ReplayContext.model_validate(row["replay_context"])
                    if (
                        reply.request_id != row["message_id"]
                        or reply.expires_at != row["expires_at"]
                        or dispatch["expires_at"] <= now
                        or row["expires_at"] <= now
                    ):
                        raise CaseError("authority_context_changed", 403)
                    principal = Principal.model_validate(dispatch["principal"])
                    identity = AuthenticatedInvocation(
                        tenant_id=dispatch["tenant_id"],
                        actor_id=principal.actor_id,
                        workload_id=dispatch["workload_id"],
                        role=queue_role,
                        conversation_id=principal.conversation_id,
                        activity_id=str(dispatch["invocation_id"]),
                        expires_at=dispatch["expires_at"],
                    )
                    if context.operation == "invoke":
                        self._lock_evidence(connection, candidate["case_id"])
                        if fixed_now is None:
                            now = datetime.now(UTC)
                    self._validate_cached_reply(
                        connection, dispatch, principal, identity, context, reply, now
                    )
                    if fixed_now is None:
                        now = datetime.now(UTC)
                        self._validate_cached_reply(
                            connection, dispatch, principal, identity, context, reply, now
                        )
            except (CaseError, ValidationError) as error:
                if isinstance(error, CaseError) and error.status == 503:
                    raise
                reason = (
                    "reconciliation_required"
                    if context is None or context.operation == "commit"
                    else "revalidation_failed"
                )
                logger.warning("authority_reply_withheld reason=%s", reason)
                connection.execute(
                    "UPDATE agent_authority_replies SET suppressed_at=%s,suppression_code=%s "
                    "WHERE message_id=%s",
                    (now, reason, row["message_id"]),
                )
                return False
            transport.send(row["payload"], row["expires_at"] - now)
            connection.execute(
                "UPDATE agent_authority_replies SET published_at=%s WHERE message_id=%s",
                (now, row["message_id"]),
            )
        return True


def decode_request(
    message,
) -> AuthorityRequest | ColleagueRequest | ActionRequest | HelpRequest | ExaminerRequest:
    from azure.servicebus.amqp import AmqpMessageBodyType

    if message.body_type != AmqpMessageBodyType.DATA or message.content_type != "application/json":
        raise CaseError("invalid_authority_message")
    body = bytearray()
    for chunk in message.body:
        if not isinstance(chunk, bytes) or len(body) + len(chunk) > MAX_MESSAGE_BYTES:
            raise CaseError("invalid_authority_message")
        body.extend(chunk)
    try:
        request = TypeAdapter(
            AuthorityRequest | ColleagueRequest | ActionRequest | HelpRequest | ExaminerRequest
        ).validate_json(body)
    except ValidationError:
        raise CaseError("invalid_authority_contract") from None
    if str(message.message_id) != str(request.message_id) or str(message.correlation_id) != str(
        request.invocation_id
    ):
        raise CaseError("authority_transport_mismatch")
    return request


class RoleQueueTransport:
    """Caller supplies an approved local credential; queue names are operator configuration."""

    def __init__(self, *, namespace, requests, replies, credential):
        self.client = ServiceBusClient(namespace, credential, retry_total=0, logging_enable=False)
        self.requests = requests
        self.replies = replies

    def __enter__(self):
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(self.client)
            self.sender = stack.enter_context(self.client.get_queue_sender(self.replies))
            self.receiver = stack.enter_context(
                self.client.get_queue_receiver(self.requests, max_wait_time=5, prefetch_count=0)
            )
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *args):
        self.stack.close()

    def send(self, payload, ttl):
        self.sender.send_messages(
            ServiceBusMessage(
                TypeAdapter(AuthorityReply | ColleagueReply | HelpReply | ExaminerReply)
                .validate_python(payload)
                .model_dump_json(),
                message_id=str(payload["request_id"]),
                correlation_id=str(payload["invocation_id"]),
                session_id=str(payload["request_id"]),
                content_type="application/json",
                time_to_live=bounded_ttl(ttl),
            ),
            timeout=10,
        )

    def receive(self):
        return self.receiver.receive_messages(max_message_count=1, max_wait_time=5)

    def complete(self, message):
        self.receiver.complete_message(message)

    def abandon(self, message):
        self.receiver.abandon_message(message)

    def reject(self, message, code):
        self.receiver.dead_letter_message(message, reason=code)


def consume_once(processor: AuthorityProcessor, transport, *, queue_role: Role):
    """Persist operation and reply before completing requests; independently relay replies."""
    for message in transport.receive():
        try:
            processor.process(decode_request(message), queue_role=queue_role)
        except (ValidationError, CaseError) as error:
            # Fixed internal code only; never request content, which may reference evidence.
            logger.warning(
                "authority_request_not_accepted code=%s",
                error.code if isinstance(error, CaseError) else "invalid_authority_contract",
            )
            if isinstance(error, CaseError) and error.status == 503:
                transport.abandon(message)
            else:
                transport.reject(message, "authority_request_rejected")
        except (OperationalError, AzureError):
            logger.warning("authority_request_dependency_unavailable")
            transport.abandon(message)
        else:
            transport.complete(message)
    try:
        return processor.publish_once(transport, queue_role=queue_role)
    except CaseError as error:
        if error.status != 503:
            raise
        logger.warning("authority_reply_dependency_unavailable")
        return False
    except (OperationalError, AzureError):
        logger.warning("authority_reply_pending")
        return False
