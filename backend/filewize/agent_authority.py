"""Local authoritative primitives, NOT a gateway or a local agent runtime.

The optional filewize_agents contract distribution must be present in the integration
deployment. AuthenticatedInvocation is an in-process admission result, never a request
DTO. A deployed gateway must authenticate workload AND original activity context before
creating it. No such gateway/transport is installed by this module.
"""

import hashlib
import logging
import math
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from azure.core.exceptions import AzureError, ResourceNotFoundError
from filewize_agents.contracts import (
    Action,
    Completion,
    Evidence,
    Observation,
    Principal,
    Risk,
    Role,
    Task,
    Tool,
    Usage,
    Verification,
)
from filewize_agents.roles import CONFIGS
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from filewize.agent_delivery import (
    bound_version_current,
    bound_work,
    claim_input,
    fraud_work_pending,
    input_digest,
    record_task_state,
    safe_tool_input,
    synthetic_document_input,
)
from filewize.auth import Principal as UserPrincipal
from filewize.cases import CASE_SELECT, audit, fingerprint, safe_projection
from filewize.cloud.policy import LOW_RISK_MAX_SCORE
from filewize.cloud.simulators import simulated_verification
from filewize.contracts import (
    AgentExecution,
    AgentReport,
    CaseCommand,
    CaseSnapshot,
    RiskAssessment,
)
from filewize.errors import CaseError
from filewize.expiry import NO_EXPIRY
from filewize.fraud_scoring import (
    FEATURE_SCHEMA_VERSION,
    AzureMLFraudScorer,
    FraudScoringUnavailable,
    build_synthetic_features,
)
from filewize.hold_release_tool import (
    ReleaseRoute,
    evaluation_evidence_text,
    evaluation_unavailable,
    route_evidence_text,
)
from filewize.id_extraction import (
    DocumentIntelligenceIdAnalyzer,
    IdExtractionResult,
    expected_identity_from_filing,
    extract_id_document,
    result_evidence_text,
    result_id_for,
)
from filewize.protected_store import protected_store
from filewize.release_eligibility import ReleaseOutcome, log_release_failure
from filewize.synthetic_signals import (
    SignalsUnavailable,
    feature_vector,
    read_snapshot,
    signal_evidence_text,
)
from filewize.tampering_scoring import (
    AzureMLTamperingScorer,
    TamperingScoringUnavailable,
    tampering_evidence_text,
)

logger = logging.getLogger("filewize.agent_authority")

TAMPERING_REUSE_WINDOW = timedelta(minutes=15)
# Labels the Verification built by release_hold as a demo-level result, never IAL2.
DEMO_RELEASE_METHOD = "demo-face-liveness-release-v1"

SIGNAL_TOOLS = {
    Tool.FILING_SIGNALS: "filing",
    Tool.DEVICE_SIGNALS: "device",
    Tool.HISTORY_SIGNALS: "history",
}


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def reference(task_id: UUID, label: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"filewize-agent:{task_id}:{label}")


def zero():
    return Usage(
        tool_calls=0, model_calls=0, total_tokens=0, active_seconds=0, revisions=0, rechecks=0
    )


def validated(model, value, code):
    try:
        return model.model_validate(value.model_dump(mode="json"))
    except ValidationError:
        raise CaseError(code, 422) from None


@dataclass(frozen=True)
class AuthenticatedInvocation:
    tenant_id: UUID
    actor_id: UUID
    workload_id: UUID
    role: Role
    conversation_id: str
    activity_id: str
    expires_at: datetime


class AgentAuthority:
    def __init__(
        self,
        database,
        *,
        workloads=None,
        operations_owner=None,
        fraud_scorer=None,
        release_service=None,
        release_service_factory=None,
        hold_release_executor=None,
        tampering_scorer=None,
        id_analyzer=None,
    ):
        self.database = database
        self.workloads = dict(workloads or {})
        if len(set(self.workloads.values())) != len(self.workloads):
            raise ValueError("Role-scoped admission requires distinct workload identities")
        self.operations_owner = operations_owner
        # Both seams default to unbound: evaluation and release then fail closed. The factory
        # builds the service for this authority's own database, so a transaction-bound copy
        # (see AuthorityProcessor._bound) reads facts from the same transaction.
        self.release_service_factory = release_service_factory
        self.release_service = release_service or (
            release_service_factory(database) if release_service_factory else None
        )
        self.hold_release_executor = hold_release_executor
        self.tampering_scorer = tampering_scorer or (
            AzureMLTamperingScorer(
                database.settings.document_tampering_endpoint_url,
                timeout_seconds=database.settings.document_tampering_timeout_seconds,
            )
            if database.settings.document_tampering_endpoint_url
            else None
        )
        self.id_analyzer = id_analyzer or (
            DocumentIntelligenceIdAnalyzer(database.settings.document_intelligence_endpoint)
            if database.settings.document_intelligence_endpoint
            else None
        )
        self.fraud_scorer = fraud_scorer or (
            AzureMLFraudScorer(
                database.settings.fraud_scoring_endpoint_url,
                timeout_seconds=database.settings.fraud_scoring_timeout_seconds,
            )
            if database.settings.fraud_scoring_endpoint_url
            else None
        )

    @contextmanager
    def _transaction(self, identity, now):
        try:
            with self.database.transaction() as connection:
                yield connection
        except CaseError as exc:
            self._failure(identity, exc.code, now)
            raise

    def _identity(self, identity, principal, role, now):
        if not self.operations_owner or not self.database.settings.tenant_id or not self.workloads:
            raise CaseError("agent_admission_not_configured", 503)
        if (
            identity.tenant_id != self.database.settings.tenant_id
            or identity.workload_id != self.workloads.get(role)
            or identity.role != role
            or identity.expires_at <= now
            or identity.tenant_id != principal.tenant_id
            or identity.actor_id != principal.actor_id
            or identity.conversation_id != principal.conversation_id
            or identity.activity_id != principal.activity_id
        ):
            raise CaseError("agent_identity_mismatch", 403)

    def _failure(self, identity, code, now):
        logger.warning("agent_admission_rejected code=%s", code)
        if not self.operations_owner:
            return
        failure_id = uuid5(identity.workload_id, f"{hashed(identity.activity_id)}:{code}")
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO agent_admission_failures VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING",
                (
                    failure_id,
                    self.operations_owner,
                    identity.tenant_id,
                    identity.workload_id,
                    hashed(identity.activity_id),
                    code,
                    now,
                ),
            )

    def grant(
        self,
        examiner: UserPrincipal | None,
        case_id,
        role: Role,
        conversation_id: str,
        *,
        now=None,
        work_id=None,
    ):
        """Internal workflow admission only; no endpoint accepts these assignment arguments."""
        now = now or datetime.now(UTC)
        if not self.operations_owner or not self.workloads.get(role):
            raise CaseError("agent_admission_not_configured", 503)
        if not self.database.settings.tenant_id:
            raise CaseError("identity_not_configured", 503)
        if not 1 <= len(conversation_id) <= 512:
            raise CaseError("invalid_conversation")
        with self.database.transaction() as connection:
            row = connection.execute(
                CASE_SELECT + "WHERE c.case_id=%s FOR UPDATE OF c",
                (case_id,),
            ).fetchone()
            work = None
            if work_id is not None and row is not None:
                work = connection.execute(
                    "SELECT * FROM agent_delivery_work WHERE work_id=%s FOR UPDATE",
                    (work_id,),
                ).fetchone()
                if (
                    examiner is not None
                    or work is None
                    or work["case_id"] != case_id
                    or work["role"] != role.value
                    or work["inputs"] != row["inputs"]
                    or work["input_digest"] != input_digest(connection, row)
                    or work["status"] not in {"queued", "retrying"}
                ):
                    raise CaseError("agent_work_not_admissible")
            elif row is None or (
                examiner is None
                or examiner.subject != row["examiner_id"]
                or "Examiner" not in examiner.roles
            ):
                raise CaseError("case_not_found", 404)
            if work is None and now >= row["expires_at"]:
                raise CaseError("agent_task_expired")
            allowed_states = {
                "Assessing",
                "AwaitingTaxpayer",
                "NeedsExaminerReview",
            }
            if work is not None:
                allowed_states.add("Submitted")
            if role != Role.HELP and row["state"] not in allowed_states:
                raise CaseError("agent_task_state_invalid")
            chain_id = uuid5(case_id, f"agent-chain-v1:{fingerprint(row['inputs'])}")
            command = connection.execute(
                "SELECT payload FROM outbox WHERE case_id=%s AND kind='case.submitted.v1'",
                (case_id,),
            ).fetchone()["payload"]
            command = CaseCommand.model_validate(command)
            connection.execute(
                "INSERT INTO agent_chains VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false) "
                "ON CONFLICT (chain_id) DO NOTHING",
                (
                    chain_id,
                    case_id,
                    self.database.settings.tenant_id,
                    row["examiner_id"],
                    command.message_id,
                    Jsonb(row["inputs"]),
                    Jsonb({}),
                    Jsonb(zero().model_dump()),
                    NO_EXPIRY if work is not None else command.expires_at,
                ),
            )
            chain = connection.execute(
                "SELECT * FROM agent_chains WHERE chain_id=%s FOR UPDATE",
                (chain_id,),
            ).fetchone()
            if (
                chain["revoked"]
                or chain["inputs"] != row["inputs"]
                or chain["examiner_id"] != row["examiner_id"]
                or chain["tenant_id"] != self.database.settings.tenant_id
            ):
                raise CaseError("agent_chain_stale")
            actor = (
                row["taxpayer_id"] if role == Role.HELP or work is not None else row["examiner_id"]
            )
            task_id = uuid5(chain_id, role.value)
            task = Task(
                task_id=task_id,
                chain_id=chain_id,
                command_id=command.message_id,
                case_id=case_id,
                correlation_id=command.correlation_id,
                examiner_id=row["examiner_id"],
                tenant_id=chain["tenant_id"],
                actor_id=actor,
                role=role,
                record_version=row["record_version"],
                inputs=row["inputs"],
                audience="taxpayer" if role == Role.HELP else "assigned-examiner",
                taxpayer_id=actor if role == Role.HELP else None,
                issued_at=now,
                snapshot_at=now,
                expires_at=NO_EXPIRY if work is not None else chain["expires_at"],
                used=Usage.model_validate(chain["used"]),
                allowed_proofing_paths=(
                    ("assisted_simulation",)
                    if role == Role.VERIFICATION
                    and work is not None
                    and self.database.settings.simulation_enabled
                    and self.database.settings.verification_mock_proofing_enabled
                    and row["controls"].get("simulation_enabled") is True
                    and row["inputs"]["policy"] == "synthetic-v1"
                    else ()
                ),
                synthetic=True,
                trigger="submission" if work is not None else "examiner",
                initiating_actor_id=row["taxpayer_id"] if work is not None else actor,
                work_id=work_id,
                input_digest=work["input_digest"] if work is not None else None,
            )
            connection.execute(
                "INSERT INTO agent_tasks(task_id,chain_id,case_id,role,actor_id,payload,status) "
                "VALUES (%s,%s,%s,%s,%s,%s,'ready') ON CONFLICT (chain_id,role) DO NOTHING",
                (
                    task_id,
                    chain_id,
                    case_id,
                    role.value,
                    actor,
                    Jsonb(task.model_dump(mode="json")),
                ),
            )
            stored_task = Task.model_validate(
                connection.execute(
                    "SELECT payload FROM agent_tasks WHERE task_id=%s", (task_id,)
                ).fetchone()["payload"]
            )
            if (
                stored_task.trigger != task.trigger
                or stored_task.actor_id != task.actor_id
                or stored_task.work_id != task.work_id
            ):
                raise CaseError("agent_task_context_conflict")
            existing = connection.execute(
                "SELECT task_id FROM agent_contexts WHERE tenant_id=%s AND actor_id=%s "
                "AND role=%s AND conversation_hash=%s",
                (chain["tenant_id"], actor, role.value, hashed(conversation_id)),
            ).fetchone()
            if existing and existing["task_id"] != task_id:
                raise CaseError("conversation_already_bound")
            connection.execute(
                "INSERT INTO agent_contexts VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (chain["tenant_id"], actor, role.value, hashed(conversation_id), task_id),
            )
            mapped = connection.execute(
                "SELECT task_id FROM agent_contexts WHERE tenant_id=%s AND actor_id=%s "
                "AND role=%s AND conversation_hash=%s",
                (chain["tenant_id"], actor, role.value, hashed(conversation_id)),
            ).fetchone()
            if mapped["task_id"] != task_id:
                raise CaseError("conversation_already_bound")
            if work is not None:
                connection.execute(
                    "UPDATE agent_delivery_work SET task_id=%s,record_version=%s WHERE work_id=%s",
                    (task_id, row["record_version"], work_id),
                )
        return task_id

    def _current(
        self,
        connection,
        identity,
        task_id,
        now,
        *,
        lease=None,
        require_lease=False,
        allow_completed=False,
    ):
        metadata = connection.execute(
            "SELECT case_id,chain_id FROM agent_tasks WHERE task_id=%s",
            (task_id,),
        ).fetchone()
        if metadata is None:
            raise CaseError("agent_task_not_found", 404)
        row = connection.execute(
            CASE_SELECT + "WHERE c.case_id=%s FOR UPDATE OF c",
            (metadata["case_id"],),
        ).fetchone()
        chain = connection.execute(
            "SELECT * FROM agent_chains WHERE chain_id=%s FOR UPDATE",
            (metadata["chain_id"],),
        ).fetchone()
        stored = connection.execute(
            "SELECT * FROM agent_tasks WHERE task_id=%s FOR UPDATE",
            (task_id,),
        ).fetchone()
        task = Task.model_validate(stored["payload"])
        self._identity(
            identity,
            Principal(
                tenant_id=task.tenant_id,
                actor_id=task.actor_id,
                conversation_id=identity.conversation_id,
                activity_id=identity.activity_id,
            ),
            task.role,
            now,
        )
        context = connection.execute(
            "SELECT task_id FROM agent_contexts WHERE tenant_id=%s AND actor_id=%s "
            "AND role=%s AND conversation_hash=%s",
            (
                identity.tenant_id,
                identity.actor_id,
                task.role.value,
                hashed(identity.conversation_id),
            ),
        ).fetchone()
        if context is None or context["task_id"] != task_id:
            raise CaseError("agent_context_not_bound", 403)
        if (
            chain["revoked"]
            or stored["status"] == "revoked"
            or task.inputs.model_dump() != row["inputs"]
            or chain["inputs"] != row["inputs"]
            or not bound_version_current(task.record_version, row)
            or (task.work_id is None and now >= task.expires_at)
            or row["examiner_id"] != task.examiner_id
            or chain["examiner_id"] != row["examiner_id"]
            or task.actor_id
            != (
                row["taxpayer_id"]
                if task.role == Role.HELP or task.trigger == "submission"
                else row["examiner_id"]
            )
        ):
            raise CaseError("agent_task_stale_or_revoked")
        work = bound_work(connection, row, task)
        if task.trigger == "submission" and (
            work is None
            or task.work_id != work["work_id"]
            or task.input_digest != work["input_digest"]
        ):
            raise CaseError("agent_work_input_changed")
        if stored["status"] == "completed" and not allow_completed:
            raise CaseError("agent_task_completed")
        if require_lease:
            invocation = connection.execute(
                "SELECT lease_id,task_id FROM agent_invocations WHERE tenant_id=%s "
                "AND workload_id=%s AND invocation_hash=%s",
                (identity.tenant_id, identity.workload_id, hashed(identity.activity_id)),
            ).fetchone()
            if (
                lease is None
                or stored["lease_id"] != lease
                or invocation is None
                or invocation["task_id"] != task_id
                or invocation["lease_id"] != lease
            ):
                raise CaseError("agent_lease_stale")
        return row, chain, stored, task

    def resolve(self, identity, principal: Principal, role: Role, now=None):
        now = now or datetime.now(UTC)
        try:
            self._identity(identity, principal, role, now)
            with self.database.transaction() as connection:
                entry = connection.execute(
                    "SELECT task_id FROM agent_contexts WHERE tenant_id=%s AND actor_id=%s "
                    "AND role=%s AND conversation_hash=%s",
                    (
                        identity.tenant_id,
                        identity.actor_id,
                        role.value,
                        hashed(identity.conversation_id),
                    ),
                ).fetchone()
                if entry is None:
                    raise CaseError("agent_context_not_bound", 403)
                _, chain, _, task = self._current(connection, identity, entry["task_id"], now)
                return task.model_copy(
                    update={"snapshot_at": now, "used": Usage.model_validate(chain["used"])}
                )
        except CaseError as exc:
            self._failure(identity, exc.code, now)
            raise

    def begin(self, identity, task: Task, invocation_id: str, now=None):
        now = now or datetime.now(UTC)
        try:
            if invocation_id != identity.activity_id:
                raise CaseError("invocation_identity_mismatch", 403)
            with self.database.transaction() as connection:
                case, _, stored, issued = self._current(connection, identity, task.task_id, now)
                self._task_matches(task, issued)
                # One run per task: a started task stays claimed until it completes or is revoked.
                # Work-bound tasks carry no clock; there is no renewable time-based lease.
                if stored["status"] == "active":
                    raise CaseError("agent_task_busy")
                prior = connection.execute(
                    "SELECT task_id FROM agent_invocations WHERE tenant_id=%s AND workload_id=%s "
                    "AND invocation_hash=%s",
                    (identity.tenant_id, identity.workload_id, hashed(invocation_id)),
                ).fetchone()
                if prior:
                    raise CaseError("agent_invocation_replayed")
                lease = uuid4()
                deadline = min(task.expires_at, identity.expires_at)
                admitted = connection.execute(
                    "INSERT INTO agent_invocations VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT DO NOTHING RETURNING lease_id",
                    (
                        identity.tenant_id,
                        identity.workload_id,
                        hashed(invocation_id),
                        task.task_id,
                        lease,
                    ),
                ).fetchone()
                if admitted is None:
                    raise CaseError("agent_invocation_replayed")
                connection.execute(
                    "UPDATE agent_tasks SET status='active',lease_id=%s,lease_until=%s,"
                    "tool_credits=0,recheck_credits=0 WHERE task_id=%s",
                    (lease, deadline, task.task_id),
                )
                record_task_state(
                    connection, case, issued, "accepted", "agent_acknowledged", now, identity
                )
                record_task_state(
                    connection, case, issued, "started", "lease_acquired", now, identity
                )
            return lease
        except CaseError as exc:
            self._failure(identity, exc.code, now)
            raise

    @staticmethod
    def _task_matches(supplied, issued):
        if supplied.model_dump(exclude={"used", "snapshot_at"}) != issued.model_dump(
            exclude={"used", "snapshot_at"},
        ):
            raise CaseError("agent_task_payload_changed")

    def assert_current(self, identity, task, lease, now=None):
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            *_, issued = self._current(
                connection,
                identity,
                task.task_id,
                now,
                lease=lease,
                require_lease=True,
                allow_completed=True,
            )
            self._task_matches(task, issued)

    def reserve(self, identity, task, lease, reservation_id, charge: Usage, now=None):
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            _, chain, _, issued = self._current(
                connection,
                identity,
                task.task_id,
                now,
                lease=lease,
                require_lease=True,
            )
            self._task_matches(task, issued)
            charge = validated(Usage, charge, "invalid_budget_charge")
            prior = connection.execute(
                "SELECT * FROM agent_reservations WHERE reservation_id=%s",
                (reservation_id,),
            ).fetchone()
            charge_hash = fingerprint(charge.model_dump())
            if prior:
                if (
                    prior["task_id"] != task.task_id
                    or prior["lease_id"] != lease
                    or prior["charge_hash"] != charge_hash
                ):
                    raise CaseError("budget_reservation_reused")
                return Usage.model_validate(chain["used"])
            used = Usage(
                **{
                    key: (
                        float(Decimal(str(chain["used"][key])) + Decimal(str(getattr(charge, key))))
                        if key == "active_seconds"
                        else chain["used"][key] + getattr(charge, key)
                    )
                    for key in Usage.model_fields
                }
            )
            reserved = connection.execute(
                "INSERT INTO agent_reservations VALUES (%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING reservation_id",
                (reservation_id, task.task_id, lease, charge_hash),
            ).fetchone()
            if reserved is None:
                raise CaseError("budget_reservation_reused")
            connection.execute(
                "UPDATE agent_chains SET used=%s WHERE chain_id=%s",
                (Jsonb(used.model_dump()), task.chain_id),
            )
            connection.execute(
                "UPDATE agent_tasks SET tool_credits=tool_credits+%s,"
                "recheck_credits=recheck_credits+%s WHERE task_id=%s",
                (charge.tool_calls, charge.rechecks, task.task_id),
            )
            return used

    def _outbox(self, connection, task, kind, target_reference):
        connection.execute(
            "INSERT INTO agent_binding_outbox VALUES (%s,%s,%s,%s,%s,%s,%s,NULL) "
            "ON CONFLICT DO NOTHING",
            (
                reference(task.task_id, f"{kind}:{target_reference}"),
                task.case_id,
                task.task_id,
                task.examiner_id,
                kind,
                target_reference,
                task.expires_at,
            ),
        )

    def _recovery(self, connection, task, code, now, source):
        recovery_id = reference(task.task_id, f"recovery:{source}:{code}")
        connection.execute(
            "INSERT INTO agent_recovery_tasks VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (recovery_id, task.task_id, task.examiner_id, code, now),
        )
        self._outbox(connection, task, "agent.recovery.required", recovery_id)

    def _audit_execution(
        self, connection, identity, task, lease, code, reference_id, action, outcome, now, tool=None
    ):
        audit(
            connection,
            task.case_id,
            task.record_version,
            code,
            identity.workload_id,
            now,
            source_message_id=reference_id,
            actor_kind="agent_workload",
            execution=AgentExecution(
                task_id=task.task_id,
                lease_id=lease,
                tenant_id=identity.tenant_id,
                workload_id=identity.workload_id,
                invocation_hash=hashed(identity.activity_id),
                authorization_subject_id=task.actor_id,
                examiner_id=task.examiner_id,
                agent_role=task.role.value,
                inputs=task.inputs.model_dump(),
                action=action,
                tool=tool,
                outcome=outcome,
            ),
        )

    @staticmethod
    def _agent_actor(task):
        return f"agent:{task.role.value}:{task.task_id}"

    def _release_evidence(self, task, operation_id, kind, text, expires_at):
        return Evidence(
            reference=operation_id,
            case_id=task.case_id,
            inputs=task.inputs,
            record_version=task.record_version,
            audience="internal",
            kind=kind,
            text=text,
            quotable=False,
            expires_at=min(task.expires_at, expires_at),
        )

    def _evaluate_hold_release(self, connection, task, operation_id, now):
        """Run the deterministic backend evaluation; an agent never supplies or alters facts."""
        decision = None
        if self.release_service is not None:
            try:
                with connection.transaction():
                    decision = self.release_service.evaluate_hold_release(
                        task.case_id, actor=self._agent_actor(task)
                    )
            except Exception as error:
                log_release_failure("hold_release_evaluation_failed", error)
        if (
            decision is None
            or evaluation_unavailable(decision)
            or decision.case_id != task.case_id
            or decision.evidence_version != task.inputs.evidence
            or decision.expires_at <= now
        ):
            self._recovery(
                connection, task, "hold_release_evaluation_unavailable", now, operation_id
            )
            return Observation(
                tool=Tool.EVALUATE_HOLD_RELEASE,
                evidence=(),
                state="unavailable",
                request_reference=operation_id,
            )
        return Observation(
            tool=Tool.EVALUATE_HOLD_RELEASE,
            evidence=(
                self._release_evidence(
                    task,
                    operation_id,
                    "release_evaluation",
                    evaluation_evidence_text(decision),
                    decision.expires_at,
                ),
            ),
            state="completed",
        )

    def _auto_release_blockers(self, decision, risk):
        """Reasons the demo low-risk route cannot be taken; empty means it may be requested."""
        settings = self.database.settings
        blockers = []
        if not settings.simulation_enabled:
            blockers.append("simulation_not_enabled")
        if not settings.demo_assurance_enabled:
            blockers.append("demo_assurance_not_enabled")
        if not settings.auto_release_low_risk_enabled:
            blockers.append("auto_release_not_enabled")
        if decision.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW:
            blockers.append("release_not_eligible")
        if risk.source != "ml_model":
            blockers.append("risk_source_not_ml_model")
        if risk.score > min(settings.auto_release_max_score, LOW_RISK_MAX_SCORE):
            blockers.append("risk_above_auto_release_cap")
        return blockers

    def _release_hold(self, connection, row, task, observations, operation_id, now):
        """Choose the release route from backend-held facts; never release anything itself.

        The agent supplies nothing. Eligible low-risk demo cases get a backend-built
        Verification so the case workflow can run its own policy, authorization and simulator
        receipt. Everything else, including every missing or failed input, is handed to the
        examiner through the existing recovery path.
        """
        actor = self._agent_actor(task)
        codes, decision, risk, document = [], None, None, None
        try:
            document, risk = self._document_and_risk_inputs(
                connection, row, task, observations, now
            )
        except CaseError as error:
            codes.append(error.code)
        if risk is not None:
            if self.release_service is None:
                codes.append("release_evaluator_not_bound")
            else:
                try:
                    with connection.transaction():
                        decision = self.release_service.evaluate_with_pending_risk(
                            task.case_id,
                            RiskAssessment.model_validate(risk.model_dump(mode="json")),
                            actor=actor,
                        )
                except Exception as error:
                    log_release_failure("hold_release_evaluation_failed", error)
                    codes.append("release_evaluation_unavailable")
        if decision is not None:
            if (
                evaluation_unavailable(decision)
                or decision.case_id != task.case_id
                or decision.evidence_version != task.inputs.evidence
                or decision.expires_at <= now
            ):
                decision = None
                codes.append("release_evaluation_unavailable")
            else:
                codes += self._auto_release_blockers(decision, risk)
        auto = decision is not None and not codes
        # Reason codes on a passing decision are the labeled demo exceptions: informational only.
        reported = sorted({*codes, *(decision.reason_codes if decision else [])})
        expires_at = decision.expires_at if auto else task.expires_at
        route = ReleaseRoute.AUTO_RELEASE if auto else ReleaseRoute.EXAMINER
        evidence = self._release_evidence(
            task,
            operation_id,
            "release_outcome",
            route_evidence_text(route, reported, decision.decision_id if decision else None),
            expires_at,
        )
        if not auto:
            self._recovery(connection, task, "examiner_review_requested", now, operation_id)
            return Observation(tool=Tool.RELEASE_HOLD, evidence=(evidence,), state="completed")
        return Observation(
            tool=Tool.RELEASE_HOLD,
            evidence=(evidence,),
            state="completed",
            verification=Verification(
                assessment_id=reference(task.task_id, f"demo-release:{operation_id}"),
                case_id=task.case_id,
                inputs=task.inputs,
                risk_assessment_id=risk.assessment_id,
                evidence_references=(*(item.reference for item in document.evidence), operation_id),
                document_completeness="complete",
                proofing_outcome="passed",
                proofing_source="provider_simulation",
                return_challenge_outcome="passed",
                method_version=DEMO_RELEASE_METHOD,
                synthetic=True,
            ),
        )

    def _read_id_extraction(self, connection, task, now):
        """Return the current extraction result for the case's licence, or None.

        A result cached in the protected store is reused. Otherwise the backend reads the
        quarantined image and asks Document Intelligence (managed identity) to extract it.
        The agent never sees the image or any value; any storage, analyzer, parsing or
        expiry problem reads as unavailable so it can never be mistaken for a clean result.
        """
        from filewize.azure_adapters import BlobQuarantine

        documents = connection.execute(
            "SELECT * FROM uploaded_documents "
            "WHERE case_id=%s AND document_type='driver_license' ORDER BY uploaded_at, document_id",
            (task.case_id,),
        ).fetchall()
        version = f"record-version:{task.record_version}"
        waiver_digests = self.database.settings.specimen_waiver_digests
        try:
            with protected_store(self.database.settings) as store:
                for document in documents:
                    result_id = result_id_for(
                        task.case_id,
                        document["document_id"],
                        document["content_sha256"],
                        version,
                        document["content_sha256"] in waiver_digests,
                    )
                    try:
                        result = IdExtractionResult.model_validate(
                            store.get("id_extraction", result_id)
                        )
                    except ResourceNotFoundError:
                        continue
                    if (
                        result.case_id == task.case_id
                        and result.result_id == result_id
                        and result.expires_at > now
                    ):
                        self._record_extraction(connection, task, document, result)
                        return result
                if self.id_analyzer is None or not documents:
                    return None
                document = documents[-1]
                filing = connection.execute(
                    "SELECT filing FROM cases WHERE case_id=%s", (task.case_id,)
                ).fetchone()
                result, _ = extract_id_document(
                    content=BlobQuarantine(self.database.settings).read_document(document),
                    content_type=document["content_type"],
                    document_id=document["document_id"],
                    case_id=task.case_id,
                    analyzer=self.id_analyzer,
                    expected=expected_identity_from_filing(filing["filing"] if filing else None),
                    case_input_version=version,
                    specimen_waiver_sha256=waiver_digests,
                )
                if result.status == "unavailable":
                    return None
                store.put("id_extraction", result.result_id, result.model_dump(mode="json"))
                self._record_extraction(connection, task, document, result)
                return result
        except (AzureError, CaseError, ValidationError, ValueError):
            logger.warning("id_extraction_read_failed")
        return None

    def _record_extraction(self, connection, task, document, result):
        """Bind the protected result to the evidence version for release evaluation."""
        from filewize.release_store import ReleaseStore

        ReleaseStore(self.database).record_extraction(
            task.case_id,
            task.inputs.evidence,
            document["document_id"],
            result.result_id,
            connection=connection,
        )

    def _assess_tampering(self, connection, task, now):
        """Return the advisory tampering finding for the case's license, or None.

        Scoring happens here, server-side: the agent never sees the image, and a finding
        that is already current is reused rather than scored again. Anything that goes
        wrong reads as unavailable, never as a clean result.
        """
        from filewize.azure_adapters import BlobQuarantine
        from filewize.release_store import TAMPERING, ReleaseStore

        document = connection.execute(
            "SELECT * FROM uploaded_documents "
            "WHERE case_id=%s AND document_type='driver_license' "
            "ORDER BY uploaded_at DESC, document_id LIMIT 1",
            (task.case_id,),
        ).fetchone()
        if document is None:
            return None
        try:
            current = ReleaseStore.latest(connection, task.case_id, TAMPERING)
            if (
                current is not None
                and current.document_id == document["document_id"]
                and timedelta(0) <= now - current.assessed_at < TAMPERING_REUSE_WINDOW
            ):
                return current
            if self.tampering_scorer is None:
                return None
            content = BlobQuarantine(self.database.settings).read_document(document)
            finding = self.tampering_scorer.assess(document["document_id"], content)
            ReleaseStore(self.database).record_tampering(
                task.case_id, task.inputs.evidence, finding, connection=connection
            )
            return finding
        except (CaseError, TamperingScoringUnavailable, ValidationError, KeyError, ValueError):
            logger.warning("document_tampering_unavailable")
            return None

    @staticmethod
    def _is_runtime_failure(completion) -> bool:
        """The runtime's own failure report, which can only route the case to an examiner.

        Only the runtime emits this shape; the model cannot choose it. Requiring a
        tampering attempt first would leave a task claimed and unrecoverable after the model
        call itself failed. It grants nothing: _validate_completion still demands the
        human-review handoff, and an exception report records no release or assessment.
        """
        return (
            completion.report.status == "exception"
            and completion.report.reason == "provider_unavailable"
            and tuple(completion.gaps) == ("runtime_guard_failed",)
        )

    def _require_tampering_attempt(self, connection, task):
        """Keep the advisory model from being skipped.

        The LLM may not hand a case to an examiner or evaluate release before the tampering
        tool was attempted. An unavailable result counts as an attempt: it records a gap, it
        does not block the case. Nothing is required when no scorer is bound or the case has
        no license upload.
        """
        if self.tampering_scorer is None:
            return
        uploaded = connection.execute(
            "SELECT 1 FROM uploaded_documents WHERE case_id=%s AND document_type='driver_license' "
            "LIMIT 1",
            (task.case_id,),
        ).fetchone()
        attempted = connection.execute(
            "SELECT 1 FROM agent_operations WHERE operation_id=%s",
            (reference(task.task_id, f"tool:{Tool.TAMPERING}:None"),),
        ).fetchone()
        if uploaded is not None and attempted is None:
            raise CaseError("document_tampering_assessment_required", 424)

    def _assert_mock_proofing_admitted(self, case, task):
        if (
            task.role != Role.VERIFICATION
            or task.trigger != "submission"
            or "assisted_simulation" not in task.allowed_proofing_paths
            or not self.database.settings.simulation_enabled
            or not self.database.settings.verification_mock_proofing_enabled
            or case["controls"].get("simulation_enabled") is not True
            or task.inputs.policy != "synthetic-v1"
        ):
            raise CaseError("agent_provider_not_admitted", 424)

    def _mock_proofing_inputs(self, connection, case, task, observations, now):
        self._assert_mock_proofing_admitted(case, task)
        return self._document_and_risk_inputs(connection, case, task, observations, now)

    def _document_and_risk_inputs(self, connection, case, task, observations, now):
        """Return the completed documents observation and risk, re-checked against the case."""
        document = next(
            (
                item
                for item in observations
                if item.tool == Tool.DOCUMENTS and item.state == "completed"
            ),
            None,
        )
        risk = next(
            (item for item in observations if item.tool == Tool.RISK and item.state == "completed"),
            None,
        )
        if document is None or risk is None or risk.risk is None or len(document.evidence) != 1:
            raise CaseError("proofing_prerequisites_missing", 424)
        snapshot = claim_input(connection, case, task, now)
        expected, status = synthetic_document_input(snapshot, case, enabled=True)
        evidence = document.evidence[0]
        if (
            status != "complete"
            or evidence.reference != reference(task.task_id, f"tool:{Tool.DOCUMENTS}:None")
            or evidence.case_id != task.case_id
            or evidence.inputs != task.inputs
            or evidence.record_version != task.record_version
            or evidence.kind != "documents"
            or evidence.audience != "internal"
            or evidence.quotable
            or evidence.text != expected
            or not now < evidence.expires_at <= task.expires_at
        ):
            raise CaseError("proofing_prerequisites_missing", 424)
        from filewize.agent_consumers import AgentConsumers

        if AgentConsumers(self.database).read_risk_handoff(connection, case, task, now) != risk:
            raise CaseError("proofing_prerequisites_missing", 424)
        return document, risk.risk

    def invoke(self, identity, task, lease, action: Action, operation_id, now=None):
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            row, _, stored, issued = self._current(
                connection,
                identity,
                task.task_id,
                now,
                lease=lease,
                require_lease=True,
            )
            self._task_matches(task, issued)
            action = validated(Action, action, "invalid_agent_action")
            if action.kind != "tool" or action.tool not in CONFIGS[task.role].tools:
                raise CaseError("agent_tool_not_permitted", 403)
            mock_inputs_required = action.tool in {Tool.PROOFING, Tool.PROOFING_RESULT} or (
                action.tool == Tool.RELEASE_EVALUATION
                and "assisted_simulation" in task.allowed_proofing_paths
            )
            if mock_inputs_required:
                self._assert_mock_proofing_admitted(row, task)
            expected_id = reference(task.task_id, f"tool:{action.tool}:{action.proofing_path}")
            if operation_id != expected_id:
                raise CaseError("agent_operation_binding_invalid")
            if task.role == Role.VERIFICATION and action.tool in {
                Tool.REQUEST_EXAMINER_REVIEW,
                Tool.EVALUATE_HOLD_RELEASE,
                Tool.RELEASE_HOLD,
            }:
                self._require_tampering_attempt(connection, task)
            content_hash = fingerprint(action.model_dump(mode="json"))
            previous = connection.execute(
                "SELECT * FROM agent_operations WHERE operation_id=%s",
                (operation_id,),
            ).fetchone()
            if (
                previous
                and action.tool == Tool.RISK
                and task.role == Role.VERIFICATION
                and previous["task_id"] == task.task_id
                and previous["action_hash"] == content_hash
                and previous["observation"].get("state") == "pending"
            ):
                # A pending risk read is retryable and never final. It replays only while Fraud is
                # still open; afterwards it is discarded so the retry re-reads the handoff.
                from filewize.agent_consumers import AgentConsumers

                if AgentConsumers(self.database).read_risk_handoff(
                    connection, row, task, now
                ) is None and fraud_work_pending(connection, task.case_id, task.inputs):
                    return Observation.model_validate(previous["observation"])
                connection.execute(
                    "DELETE FROM agent_operations WHERE operation_id=%s", (operation_id,)
                )
                previous = None
            if previous:
                if previous["task_id"] != task.task_id or previous["action_hash"] != content_hash:
                    raise CaseError("agent_operation_reused")
                observation = Observation.model_validate(previous["observation"])
                if mock_inputs_required:
                    prior = [
                        Observation.model_validate(entry["observation"])
                        for entry in connection.execute(
                            "SELECT observation FROM agent_operations WHERE task_id=%s",
                            (task.task_id,),
                        ).fetchall()
                    ]
                    self._mock_proofing_inputs(connection, row, task, prior, now)
                if action.tool in {Tool.FEATURES, Tool.DOCUMENTS} and task.role in {
                    Role.FRAUD,
                    Role.VERIFICATION,
                }:
                    snapshot = claim_input(connection, row, task, now)
                    expected = safe_tool_input(snapshot)
                    if action.tool == Tool.DOCUMENTS:
                        expected, _ = synthetic_document_input(
                            snapshot, row, enabled=self.database.settings.simulation_enabled
                        )
                    if any(
                        item.expires_at <= now or item.text != expected
                        for item in observation.evidence
                    ):
                        raise CaseError("agent_evidence_admission_changed", 424)
                if (
                    (
                        action.tool in SIGNAL_TOOLS
                        or action.tool
                        in {
                            Tool.ID_EXTRACTION,
                            Tool.TAMPERING,
                            Tool.EVALUATE_HOLD_RELEASE,
                            Tool.RELEASE_HOLD,
                        }
                    )
                    and observation.state == "completed"
                    and any(item.expires_at <= now for item in observation.evidence)
                ):
                    raise CaseError("agent_evidence_admission_changed", 424)
                if (
                    action.tool == Tool.SCORE
                    and task.role == Role.FRAUD
                    and observation.state == "completed"
                ):
                    if (
                        not row["controls"].get("simulation_enabled")
                        or row["filing"]["simulation_scenario"] == "provider_outage"
                    ):
                        raise CaseError("agent_provider_not_admitted", 424)
                    source = connection.execute(
                        "SELECT observation FROM agent_operations "
                        "WHERE task_id=%s AND operation_id=%s",
                        (task.task_id, reference(task.task_id, f"tool:{Tool.FEATURES}:None")),
                    ).fetchone()
                    features = Observation.model_validate(source["observation"]) if source else None
                    if (
                        features is None
                        or features.tool != Tool.FEATURES
                        or features.state != "completed"
                        or not features.evidence
                        or observation.risk is None
                        or not observation.risk.source_references
                        or not set(observation.risk.source_references)
                        <= {item.reference for item in features.evidence}
                    ):
                        raise CaseError("agent_evidence_admission_changed", 424)
                    expected = safe_tool_input(claim_input(connection, row, task, now))
                    if any(
                        item.expires_at <= now or item.text != expected
                        for item in features.evidence
                    ):
                        raise CaseError("agent_evidence_admission_changed", 424)
                if action.tool == Tool.RISK and task.role == Role.VERIFICATION:
                    from filewize.agent_consumers import AgentConsumers

                    current = AgentConsumers(self.database).read_risk_handoff(
                        connection, row, task, now
                    )
                    if current is None:
                        current = Observation(
                            tool=Tool.RISK,
                            evidence=(),
                            state="unavailable",
                            request_reference=operation_id,
                        )
                    if current != observation:
                        raise CaseError("risk_handoff_binding_invalid")
                if action.tool == Tool.SAFE_STATUS and observation.state == "completed":
                    safe = safe_projection(row, now)
                    if not observation.evidence or any(
                        item.expires_at <= now or item.text != safe.next_step
                        for item in observation.evidence
                    ):
                        raise CaseError("agent_status_changed", 424)
                return observation
            if stored["tool_credits"] < 1:
                raise CaseError("tool_budget_reservation_required")
            observations = [
                Observation.model_validate(row["observation"])
                for row in connection.execute(
                    "SELECT observation FROM agent_operations WHERE task_id=%s",
                    (task.task_id,),
                ).fetchall()
            ]
            if mock_inputs_required:
                self._mock_proofing_inputs(connection, row, task, observations, now)
            completed = {item.tool for item in observations if item.state == "completed"}
            if action.tool == Tool.SCORE and Tool.FEATURES not in completed:
                raise CaseError("scoring_prerequisites_missing")
            if action.tool == Tool.PROOFING and (
                action.proofing_path not in task.allowed_proofing_paths
                or not {Tool.DOCUMENTS, Tool.RISK} <= completed
            ):
                raise CaseError("proofing_path_not_authorized")
            if action.tool == Tool.RELEASE_EVALUATION:
                risk_ids = {
                    item.risk.assessment_id
                    for item in observations
                    if item.tool == Tool.RISK
                    and item.state == "completed"
                    and item.risk
                    and item.risk.case_id == task.case_id
                    and item.risk.inputs == task.inputs
                }
                if not any(
                    item.tool == Tool.PROOFING_RESULT
                    and item.state == "completed"
                    and item.verification
                    and item.verification.case_id == task.case_id
                    and item.verification.inputs == task.inputs
                    and item.verification.risk_assessment_id in risk_ids
                    and item.verification.document_completeness == "complete"
                    and item.verification.proofing_outcome == "passed"
                    and item.verification.return_challenge_outcome == "passed"
                    for item in observations
                ):
                    raise CaseError("policy_evaluation_prerequisites_missing")
            if action.tool in {Tool.FEATURES, Tool.DOCUMENTS} and task.role in {
                Role.FRAUD,
                Role.VERIFICATION,
            }:
                snapshot = claim_input(connection, row, task, now)
                available = action.tool == Tool.FEATURES and snapshot.confirmed_information
                text = safe_tool_input(snapshot)
                if action.tool == Tool.DOCUMENTS:
                    text, status = synthetic_document_input(
                        snapshot, row, enabled=self.database.settings.simulation_enabled
                    )
                    available = status == "complete"
                observation = Observation(
                    tool=action.tool,
                    evidence=(
                        Evidence(
                            reference=operation_id,
                            case_id=task.case_id,
                            inputs=task.inputs,
                            record_version=task.record_version,
                            audience="internal",
                            kind="features" if action.tool == Tool.FEATURES else "documents",
                            text=text,
                            quotable=False,
                            expires_at=min(
                                [
                                    task.expires_at,
                                    *(
                                        d.admission_expires_at
                                        for d in snapshot.documents
                                        if d.admitted and d.admission_expires_at is not None
                                    ),
                                ]
                            ),
                        ),
                    ),
                    state="completed" if available else "unavailable",
                    request_reference=None if available else operation_id,
                )
                if not available:
                    record_task_state(
                        connection,
                        row,
                        task,
                        "blocked",
                        "evidence_not_admitted"
                        if "evidence_not_admitted" in snapshot.gaps
                        else "document_observations_unavailable",
                        now,
                        identity,
                    )
            elif action.tool == Tool.SCORE and task.role == Role.FRAUD:
                snapshot = claim_input(connection, row, task, now)
                feature_observation = next(
                    (
                        item
                        for item in observations
                        if item.tool == Tool.FEATURES and item.state == "completed"
                    ),
                    None,
                )
                try:
                    if (
                        not row["controls"].get("simulation_enabled")
                        or row["filing"]["simulation_scenario"] == "provider_outage"
                        or self.fraud_scorer is None
                        or snapshot.confirmed_information is None
                        or feature_observation is None
                        or not feature_observation.evidence
                    ):
                        raise FraudScoringUnavailable("fraud_scoring_input_unavailable")
                    expected_features = safe_tool_input(snapshot)
                    if any(
                        item.expires_at <= now or item.text != expected_features
                        for item in feature_observation.evidence
                    ):
                        raise CaseError("agent_evidence_admission_changed", 424)
                    scenario = row["filing"]["simulation_scenario"]
                    signal_based = scenario == "unavailable"
                    if signal_based:
                        # Claims without a canned scenario are scored from the taxpayer's stored
                        # synthetic signals; an unprofiled taxpayer fails closed to an examiner.
                        try:
                            features = feature_vector(
                                read_snapshot(connection, row["taxpayer_id"], now),
                                tax_year=row["filing"]["tax_year"],
                                income_cents=snapshot.confirmed_information.total_income_cents,
                                refund_cents=row["filing"]["requested_refund_cents"],
                            )
                        except SignalsUnavailable as error:
                            raise FraudScoringUnavailable(
                                f"fraud_scoring_signals_{error.reason}"
                            ) from error
                    else:
                        features = build_synthetic_features(
                            case_id=task.case_id,
                            scenario=scenario,
                            tax_year=row["filing"]["tax_year"],
                            income_cents=snapshot.confirmed_information.total_income_cents,
                            refund_cents=row["filing"]["requested_refund_cents"],
                        )
                    scoring_started = time.monotonic()
                    score = self.fraud_scorer.score(features)
                    score_finished = now + timedelta(seconds=time.monotonic() - scoring_started)
                    _, _, _, issued = self._current(
                        connection,
                        identity,
                        task.task_id,
                        score_finished,
                        lease=lease,
                        require_lease=True,
                    )
                    self._task_matches(task, issued)
                    if (
                        isinstance(score, bool)
                        or not isinstance(score, (int, float))
                        or not math.isfinite(score)
                        or not 0 <= score <= 1
                    ):
                        raise FraudScoringUnavailable("fraud_scoring_response_invalid")
                    source_references = tuple(
                        item.reference for item in feature_observation.evidence
                    )
                    if not source_references:
                        raise FraudScoringUnavailable("fraud_scoring_source_unavailable")
                    risk = Risk(
                        assessment_id=reference(task.task_id, f"risk:{operation_id}"),
                        case_id=task.case_id,
                        inputs=task.inputs,
                        source="ml_model",
                        model_version=self.database.settings.fraud_scoring_model_version,
                        feature_schema_version=FEATURE_SCHEMA_VERSION,
                        score=float(score),
                        reason_codes=(
                            "synthetic_signal_inputs"
                            if signal_based
                            else "synthetic_scenario_inputs",
                            "review_threshold_exceeded"
                            if score >= self.database.settings.fraud_scoring_threshold
                            else "below_review_threshold",
                            *(
                                ("near_review_threshold",)
                                if abs(score - self.database.settings.fraud_scoring_threshold)
                                <= self.database.settings.fraud_scoring_confidence_band
                                else ()
                            ),
                        ),
                        source_references=source_references,
                        synthetic=True,
                    )
                    observation = Observation(
                        tool=action.tool,
                        evidence=(),
                        risk=risk,
                        state="completed",
                    )
                except FraudScoringUnavailable:
                    observation = Observation(
                        tool=action.tool,
                        evidence=(),
                        state="unavailable",
                        request_reference=operation_id,
                    )
                    self._recovery(
                        connection,
                        task,
                        "agent_scoring_provider_unavailable",
                        now,
                        operation_id,
                    )
                    record_task_state(
                        connection, row, task, "blocked", "provider_unavailable", now, identity
                    )
            elif action.tool in SIGNAL_TOOLS and task.role == Role.FRAUD:
                try:
                    if not row["controls"].get("simulation_enabled"):
                        raise SignalsUnavailable("simulation_disabled")
                    text = signal_evidence_text(
                        read_snapshot(connection, row["taxpayer_id"], now),
                        SIGNAL_TOOLS[action.tool],
                    )
                    observation = Observation(
                        tool=action.tool,
                        evidence=(
                            Evidence(
                                reference=operation_id,
                                case_id=task.case_id,
                                inputs=task.inputs,
                                record_version=task.record_version,
                                audience="internal",
                                kind="features",
                                text=text,
                                quotable=False,
                                expires_at=task.expires_at,
                            ),
                        ),
                        state="completed",
                    )
                except SignalsUnavailable:
                    # Fail closed: an unreadable signal blocks the task, never reads as benign.
                    observation = Observation(
                        tool=action.tool,
                        evidence=(),
                        state="unavailable",
                        request_reference=operation_id,
                    )
                    self._recovery(connection, task, "agent_signals_unavailable", now, operation_id)
                    record_task_state(
                        connection, row, task, "blocked", "provider_unavailable", now, identity
                    )
            elif action.tool == Tool.RISK and task.role == Role.VERIFICATION:
                from filewize.agent_consumers import AgentConsumers

                observation = AgentConsumers(self.database).read_risk_handoff(
                    connection, row, task, now
                )
                if observation is None:
                    if fraud_work_pending(connection, task.case_id, task.inputs):
                        observation = Observation(
                            tool=action.tool,
                            evidence=(),
                            state="pending",
                            request_reference=operation_id,
                        )
                        self._recovery(connection, task, "risk_handoff_pending", now, operation_id)
                    else:
                        observation = Observation(
                            tool=action.tool,
                            evidence=(),
                            state="unavailable",
                            request_reference=operation_id,
                        )
                        self._recovery(
                            connection, task, "risk_handoff_unavailable", now, operation_id
                        )
                        record_task_state(
                            connection, row, task, "blocked", "provider_unavailable", now, identity
                        )
            elif action.tool == Tool.ID_EXTRACTION and task.role == Role.VERIFICATION:
                result = self._read_id_extraction(connection, task, now)
                if result is None:
                    observation = Observation(
                        tool=action.tool,
                        evidence=(),
                        state="unavailable",
                        request_reference=operation_id,
                    )
                    self._recovery(connection, task, "id_extraction_unavailable", now, operation_id)
                else:
                    observation = Observation(
                        tool=action.tool,
                        evidence=(
                            Evidence(
                                reference=operation_id,
                                case_id=task.case_id,
                                inputs=task.inputs,
                                record_version=task.record_version,
                                audience="internal",
                                kind="id_extraction",
                                text=result_evidence_text(result),
                                quotable=False,
                                expires_at=min(task.expires_at, result.expires_at),
                            ),
                        ),
                        state="completed",
                    )
            elif action.tool == Tool.TAMPERING and task.role == Role.VERIFICATION:
                finding = self._assess_tampering(connection, task, now)
                if finding is None:
                    observation = Observation(
                        tool=action.tool,
                        evidence=(),
                        state="unavailable",
                        request_reference=operation_id,
                    )
                    self._recovery(
                        connection, task, "document_tampering_unavailable", now, operation_id
                    )
                else:
                    observation = Observation(
                        tool=action.tool,
                        evidence=(
                            Evidence(
                                reference=operation_id,
                                case_id=task.case_id,
                                inputs=task.inputs,
                                record_version=task.record_version,
                                audience="internal",
                                kind="document_tampering",
                                text=tampering_evidence_text(finding),
                                quotable=False,
                                expires_at=min(
                                    task.expires_at, finding.assessed_at + TAMPERING_REUSE_WINDOW
                                ),
                            ),
                        ),
                        state="completed",
                    )
            elif action.tool == Tool.EVALUATE_HOLD_RELEASE and task.role == Role.VERIFICATION:
                observation = self._evaluate_hold_release(connection, task, operation_id, now)
            elif action.tool == Tool.REQUEST_EXAMINER_REVIEW and task.role == Role.VERIFICATION:
                self._recovery(connection, task, "examiner_review_requested", now, operation_id)
                observation = Observation(
                    tool=action.tool,
                    evidence=(),
                    state="completed",
                    request_reference=operation_id,
                )
            elif action.tool == Tool.RELEASE_HOLD and task.role == Role.VERIFICATION:
                observation = self._release_hold(
                    connection, row, task, observations, operation_id, now
                )
            elif action.tool == Tool.PROOFING and task.role == Role.VERIFICATION:
                observation = Observation(
                    tool=action.tool,
                    evidence=(),
                    state="completed",
                    request_reference=operation_id,
                )
            elif action.tool == Tool.PROOFING_RESULT and task.role == Role.VERIFICATION:
                request_id = reference(task.task_id, f"tool:{Tool.PROOFING}:assisted_simulation")
                if not any(
                    item.tool == Tool.PROOFING
                    and item.state == "completed"
                    and item.request_reference == request_id
                    for item in observations
                ):
                    raise CaseError("proofing_request_missing", 424)
                document, risk = self._mock_proofing_inputs(
                    connection, row, task, observations, now
                )
                snapshot = CaseSnapshot(
                    snapshot_id=reference(task.task_id, "mock-proofing-snapshot"),
                    case_id=task.case_id,
                    command_id=task.command_id,
                    record_version=task.record_version,
                    inputs=task.inputs.model_dump(),
                    examiner_id=task.examiner_id,
                    state=row["state"],
                    filing=row["filing"],
                    holds=row["controls"]["holds"],
                    duplicate_check=row["controls"]["duplicate_check"],
                    simulation_enabled=True,
                    state_updated_at=row["updated_at"],
                )
                simulated = simulated_verification(snapshot)
                observation = Observation(
                    tool=action.tool,
                    evidence=(),
                    state="completed",
                    verification=Verification(
                        assessment_id=reference(task.task_id, f"mock-proofing:{operation_id}"),
                        case_id=task.case_id,
                        inputs=task.inputs,
                        risk_assessment_id=risk.assessment_id,
                        evidence_references=tuple(item.reference for item in document.evidence),
                        document_completeness=simulated.document_completeness,
                        proofing_outcome=simulated.proofing_outcome,
                        proofing_source="provider_simulation",
                        return_challenge_outcome=simulated.return_challenge_outcome,
                        method_version=simulated.method_version,
                        synthetic=True,
                    ),
                )
            elif action.tool == Tool.SAFE_STATUS:
                safe = safe_projection(row, now)
                observation = Observation(
                    tool=action.tool,
                    evidence=(
                        Evidence(
                            reference=operation_id,
                            case_id=task.case_id,
                            inputs=task.inputs,
                            record_version=task.record_version,
                            audience="taxpayer-safe",
                            kind="safe_status",
                            text=safe.next_step,
                            quotable=True,
                            expires_at=task.expires_at,
                        ),
                    ),
                    state="completed",
                )
            else:
                # Persist honest dependency failure; there is no remote/model/provider substitute.
                observation = Observation(
                    tool=action.tool,
                    evidence=(),
                    state="unavailable",
                    request_reference=operation_id,
                )
                self._recovery(
                    connection,
                    task,
                    "agent_tool_endpoint_not_bound",
                    now,
                    operation_id,
                )
                record_task_state(
                    connection, row, task, "blocked", "provider_unavailable", now, identity
                )
            connection.execute(
                "INSERT INTO agent_operations VALUES (%s,%s,%s,%s)",
                (
                    operation_id,
                    task.task_id,
                    content_hash,
                    Jsonb(observation.model_dump(mode="json")),
                ),
            )
            if observation.state != "pending":
                connection.execute(
                    "UPDATE agent_tasks SET tool_credits=tool_credits-1 WHERE task_id=%s",
                    (task.task_id,),
                )
            self._audit_execution(
                connection,
                identity,
                task,
                lease,
                "agent.tool_recorded",
                operation_id,
                "tool",
                observation.state,
                now,
                action.tool.value,
            )
            return observation

    def _validate_completion(self, task, completion, observations, stored, chain, now):
        permitted_gaps = {
            "missing_evidence",
            "missing_risk",
            "missing_proofing",
            "contradiction",
            "unsupported_request",
            "human_required",
            "dependency_unavailable",
            "budget_exhausted",
            "step_timeout",
            "runtime_guard_failed",
            "dependency_pending",
            "expired_evidence",
            "unsupported_citation",
            "missing_risk_sources",
            "verification_requires_human",
            "missing_proofing_sources",
            "package_incomplete",
            "missing_safe_grounding",
            "missing_scoring_result",
        }
        if len(completion.model_dump_json().encode()) > 65536:
            raise CaseError("agent_completion_too_large")
        if not set(completion.gaps) <= permitted_gaps:
            raise CaseError("agent_gap_code_not_permitted")
        report = AgentReport.model_validate(completion.report.model_dump(mode="json"))
        if (
            completion.task_id != task.task_id
            or completion.chain_id != task.chain_id
            or completion.case_id != task.case_id
            or completion.record_version != task.record_version
            or completion.inputs != task.inputs
            or completion.result_id != reference(task.task_id, "result")
            or report.message_id != reference(task.task_id, "report")
            or report.case_id != task.case_id
            or report.examiner_id != task.examiner_id
            or report.command_id != task.command_id
            or report.correlation_id != task.correlation_id
            or report.inputs.model_dump() != task.inputs.model_dump()
            or report.agent_role != task.role
            or report.result_reference != completion.result_id
            or report.created_at > now
            or report.created_at < task.issued_at
            or report.expires_at != task.expires_at
        ):
            raise CaseError("agent_completion_binding_invalid")
        evidence = {
            entry.reference: entry
            for observation in observations
            if observation.state == "completed"
            for entry in observation.evidence
        }
        risks = [item.risk for item in observations if item.risk]
        verifications = [item.verification for item in observations if item.verification]
        if (
            completion.risk != (risks[-1] if risks else None)
            or completion.verification != (verifications[-1] if verifications else None)
            or (task.role == Role.HELP and (completion.risk or completion.verification))
        ):
            raise CaseError("agent_assessment_not_observed")
        for finding in completion.findings:
            source = evidence.get(finding.reference)
            sections = {
                "evidence": {"original", "features", "documents"},
                "risk": {"risk"},
                "proofing": {"proofing"},
                "policy": {"guidance"},
                "counterevidence": {"counterevidence"},
                "next_step": {"safe_status", "guidance", "request"},
            }
            if (
                source is None
                or not source.quotable
                or source.case_id != task.case_id
                or source.inputs != task.inputs
                or source.record_version != task.record_version
                or source.expires_at <= now
                or source.text != finding.quotation
                or source.kind not in sections[finding.section]
                or (
                    task.role == Role.HELP
                    and (
                        source.audience != "taxpayer-safe"
                        or source.kind not in {"safe_status", "guidance", "request"}
                    )
                )
            ):
                raise CaseError("agent_citation_not_authorized")
        if set(report.evidence_references) != {item.reference for item in completion.findings}:
            raise CaseError("agent_report_evidence_mismatch")
        completed_tools = {item.tool for item in observations if item.state == "completed"}
        released = next((item for item in reversed(observations) if item.verification), None)
        via_release = released is not None and released.tool == Tool.RELEASE_HOLD
        if report.status == "completed":
            required = {
                Role.FRAUD: {Tool.FEATURES, Tool.SCORE},
                Role.VERIFICATION: {
                    Tool.DOCUMENTS,
                    Tool.RISK,
                    Tool.RELEASE_HOLD if via_release else Tool.PROOFING_RESULT,
                },
                Role.EXAMINER: {
                    Tool.ORIGINALS,
                    Tool.ASSESSMENTS,
                    Tool.GUIDANCE,
                    Tool.COUNTEREVIDENCE,
                },
                Role.HELP: {Tool.SAFE_STATUS, Tool.GUIDANCE},
            }[task.role]
            if (
                not required <= completed_tools
                or completion.gaps
                or any(item.state != "completed" for item in observations)
                or (task.role == Role.HELP and not completion.findings)
                or (task.role != Role.HELP and completion.risk is None)
                or (
                    task.role in {Role.VERIFICATION, Role.EXAMINER}
                    and completion.verification is None
                )
            ):
                raise CaseError("agent_completion_prerequisites_missing")
            if task.role == Role.VERIFICATION:
                risk, verification = completion.risk, completion.verification
                settings = self.database.settings
                if via_release and (
                    not settings.simulation_enabled
                    or not settings.demo_assurance_enabled
                    or not settings.auto_release_low_risk_enabled
                    or risk is None
                    or risk.source != "ml_model"
                    or risk.score > min(settings.auto_release_max_score, LOW_RISK_MAX_SCORE)
                    or released.verification.method_version != DEMO_RELEASE_METHOD
                    or not any(
                        item.reference in released.verification.evidence_references
                        and f"route={ReleaseRoute.AUTO_RELEASE.value};" in item.text
                        for item in released.evidence
                    )
                ):
                    raise CaseError("agent_completion_prerequisites_missing")
                if (
                    risk is None
                    or verification is None
                    or risk.case_id != task.case_id
                    or risk.inputs != task.inputs
                    or verification.case_id != task.case_id
                    or verification.inputs != task.inputs
                    or verification.risk_assessment_id != risk.assessment_id
                    or verification.document_completeness != "complete"
                    or verification.proofing_outcome != "passed"
                    or verification.return_challenge_outcome != "passed"
                    or not verification.evidence_references
                ):
                    raise CaseError("agent_completion_prerequisites_missing")
                source_ids = set(risk.source_references) | set(verification.evidence_references)
                if any(
                    source_id not in evidence
                    or evidence[source_id].case_id != task.case_id
                    or evidence[source_id].inputs != task.inputs
                    or evidence[source_id].record_version != task.record_version
                    or not now < evidence[source_id].expires_at <= task.expires_at
                    for source_id in source_ids
                ):
                    raise CaseError("agent_completion_prerequisites_missing")
        ready = task.role == Role.EXAMINER and report.status == "completed"
        if completion.package_ready != ready or completion.event_kind != (
            "review.package-ready.v1" if ready else None
        ):
            raise CaseError("agent_package_claim_invalid")
        if ready and not {"evidence", "risk", "proofing", "policy", "counterevidence"} <= {
            finding.section for finding in completion.findings
        }:
            raise CaseError("agent_package_incomplete")
        required_handoffs = set()
        if report.status != "completed":
            required_handoffs.add(("assigned-examiner", "human_review"))
        elif task.role == Role.FRAUD:
            required_handoffs |= {
                ("Verification", "risk_ready"),
                ("case-workflow", "assessment_ready"),
            }
        elif task.role == Role.VERIFICATION:
            required_handoffs.add(("case-workflow", "assessment_ready"))
        targets = set()
        normalized = []
        for handoff in completion.handoffs:
            pair = (handoff.target, handoff.action)
            recheck = (
                task.role == Role.EXAMINER
                and report.status != "completed"
                and handoff.target in {"FraudScoring", "Verification"}
                and handoff.action == "targeted_recheck"
                and completion.gaps
                and stored["recheck_credits"] > 0
            )
            if (
                pair in targets
                or (pair not in required_handoffs and not recheck)
                or handoff.handoff_id
                != reference(task.task_id, f"handoff:{handoff.target}:{handoff.action}")
                or handoff.task_id != task.task_id
                or handoff.chain_id != task.chain_id
                or handoff.case_id != task.case_id
                or handoff.source_role != task.role
                or handoff.inputs != task.inputs
                or handoff.examiner_id != task.examiner_id
                or handoff.result_reference != completion.result_id
                or handoff.deadline != task.expires_at
            ):
                raise CaseError("agent_handoff_not_authorized")
            targets.add(pair)
            normalized.append(handoff)
        if not required_handoffs <= targets:
            raise CaseError("examiner_accountability_handoff_required")
        if sum(action == "targeted_recheck" for _, action in targets) > stored["recheck_credits"]:
            raise CaseError("recheck_budget_reservation_required")
        return report, completion.model_copy(update={"handoffs": tuple(normalized)})

    def commit(self, identity, task, lease, completion: Completion, now=None):
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            case, chain, stored, issued = self._current(
                connection,
                identity,
                task.task_id,
                now,
                lease=lease,
                require_lease=True,
                allow_completed=True,
            )
            self._task_matches(task, issued)
            completion = validated(Completion, completion, "invalid_agent_completion")
            content_hash = fingerprint(completion.model_dump(mode="json"))
            previous = connection.execute(
                "SELECT * FROM agent_completions WHERE task_id=%s",
                (task.task_id,),
            ).fetchone()
            if previous:
                if previous["payload_hash"] != content_hash:
                    raise CaseError("agent_completion_replay_changed")
                return previous["result_id"]
            observations = [
                Observation.model_validate(row["observation"])
                for row in connection.execute(
                    "SELECT observation FROM agent_operations "
                    "WHERE task_id=%s ORDER BY operation_id",
                    (task.task_id,),
                ).fetchall()
            ]
            if task.role == Role.VERIFICATION and not self._is_runtime_failure(completion):
                self._require_tampering_attempt(connection, task)
            report, normalized = self._validate_completion(
                task,
                completion,
                observations,
                stored,
                chain,
                now,
            )
            if (
                task.role == Role.VERIFICATION
                and report.status == "completed"
                and "assisted_simulation" in task.allowed_proofing_paths
            ):
                self._mock_proofing_inputs(connection, case, task, observations, now)
            connection.execute(
                "INSERT INTO agent_completions "
                "(result_id,task_id,payload_hash,payload,canonical_hash) VALUES (%s,%s,%s,%s,%s)",
                (
                    completion.result_id,
                    task.task_id,
                    content_hash,
                    Jsonb(normalized.model_dump(mode="json")),
                    fingerprint(normalized.model_dump(mode="json")),
                ),
            )
            connection.execute(
                "INSERT INTO inbox VALUES (%s,%s,%s,%s)",
                (report.message_id, task.case_id, fingerprint(report.model_dump(mode="json")), now),
            )
            connection.execute(
                "INSERT INTO agent_reports VALUES (%s,%s,%s,%s,%s)",
                (
                    report.message_id,
                    task.case_id,
                    task.examiner_id,
                    task.role.value,
                    Jsonb(report.model_dump(mode="json")),
                ),
            )
            self._audit_execution(
                connection,
                identity,
                task,
                lease,
                "agent.completion_recorded",
                report.message_id,
                "report",
                report.status,
                now,
            )
            self._outbox(connection, task, "agent.report.ready", report.message_id)
            for handoff in normalized.handoffs:
                connection.execute(
                    "INSERT INTO agent_handoffs VALUES (%s,%s,%s)",
                    (handoff.handoff_id, task.task_id, Jsonb(handoff.model_dump(mode="json"))),
                )
                self._outbox(connection, task, "agent.handoff.ready", handoff.handoff_id)
            if report.status != "completed":
                self._recovery(
                    connection,
                    task,
                    "agent_result_requires_human_review",
                    now,
                    completion.result_id,
                )
            connection.execute(
                "UPDATE agent_tasks SET status='completed',recheck_credits=0 WHERE task_id=%s",
                (task.task_id,),
            )
            record_task_state(
                connection,
                case,
                task,
                "completed" if report.status == "completed" else "blocked",
                "report_recorded" if report.status == "completed" else "incomplete_report_recorded",
                now,
                identity,
            )
        return completion.result_id

    def acknowledge(self, identity, task, now=None):
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            case, _, _, issued = self._current(connection, identity, task.task_id, now)
            self._task_matches(task, issued)
            record_task_state(
                connection, case, task, "accepted", "agent_acknowledged", now, identity
            )

    def read_claim_input(self, identity, task, lease, expected_digest, now=None):
        """Protected in-process tool port; never serialize this private object into queues."""
        now = now or datetime.now(UTC)
        with self._transaction(identity, now) as connection:
            case, _, _, issued = self._current(
                connection, identity, task.task_id, now, lease=lease, require_lease=True
            )
            self._task_matches(task, issued)
            snapshot = claim_input(connection, case, task, now)
            if snapshot.input_digest != expected_digest:
                raise CaseError("agent_work_input_changed")
            return snapshot

    def read_document(self, identity, task, lease, document_id, expected_hash, now=None):
        """For an approved private tool channel only, not the Service Bus authority reply."""
        from filewize.azure_adapters import BlobQuarantine
        from filewize.documents import validate_content

        now = now or datetime.now(UTC)
        started = time.monotonic()
        with self._transaction(identity, now) as connection:
            case, _, _, issued = self._current(
                connection, identity, task.task_id, now, lease=lease, require_lease=True
            )
            self._task_matches(task, issued)
            snapshot = claim_input(connection, case, task, now)
            document = next((d for d in snapshot.documents if d.document_id == document_id), None)
            if document is None:
                raise CaseError("document_not_found", 404)
            if not document.admitted:
                raise CaseError("agent_evidence_not_admitted", 424)
            if document.content_sha256 != expected_hash:
                raise CaseError("agent_evidence_hash_mismatch", 409)
            row = connection.execute(
                "SELECT * FROM uploaded_documents WHERE document_id=%s", (document_id,)
            ).fetchone()
            content = BlobQuarantine(self.database.settings).read_document(row)
            if (
                len(content) != document.size_bytes
                or hashlib.sha256(content).hexdigest() != expected_hash
            ):
                raise CaseError("agent_evidence_hash_mismatch", 409)
            validate_content(content, document.content_type)
            # Network I/O must not extend an expired lease or scanner admission.
            finished_at = now + timedelta(seconds=time.monotonic() - started)
            case, _, _, issued = self._current(
                connection, identity, task.task_id, finished_at, lease=lease, require_lease=True
            )
            self._task_matches(task, issued)
            current = claim_input(connection, case, task, finished_at)
            if not any(d.document_id == document_id and d.admitted for d in current.documents):
                raise CaseError("agent_evidence_not_admitted", 424)
            return content

    def revoke(self, examiner: UserPrincipal, case_id):
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT examiner_id FROM cases WHERE case_id=%s FOR UPDATE",
                (case_id,),
            ).fetchone()
            if (
                not row
                or row["examiner_id"] != examiner.subject
                or "Examiner" not in examiner.roles
            ):
                raise CaseError("case_not_found", 404)
            connection.execute("UPDATE agent_chains SET revoked=true WHERE case_id=%s", (case_id,))
