"""Transactional role delivery and protected data reads, never a local agent runtime."""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

from azure.core.exceptions import AzureError
from filewize_agents.fraud_collaboration_config import collaboration_setting
from psycopg.types.json import Jsonb

from filewize.agent_receipts import stage_receipt
from filewize.auth import Principal
from filewize.cloud.simulators import simulated_document_completeness
from filewize.contracts import DocumentReview, DocumentType, InputVersions
from filewize.delivery_contracts import (
    AgentClaimInput,
    AgentWorkList,
    InputDocument,
    RetainedReviewSummary,
)
from filewize.errors import CaseError
from filewize.face_proofing import MAX_ATTEMPTS as FACE_MAX_ATTEMPTS
from filewize.protected_store import digest

ROLES = ("FraudScoring", "Verification")
logger = logging.getLogger("filewize.agent_delivery")

# The workflow's Submitted->Assessing progress result is the only version bump that does not
# change what the agent was asked to assess. Every other drift stays stale (fail closed).


def bound_version_current(bound_version, case):
    """Input and digest equality are still checked separately by every caller."""
    return bound_version == case["record_version"] or (
        bound_version == 1 and case["record_version"] == 2 and case["state"] == "Assessing"
    )


def _without_date_of_birth(information):
    if not information:
        return information
    return {k: v for k, v in information.items() if k != "date_of_birth"}


def input_digest(connection, case):
    documents = connection.execute(
        "SELECT document_id,document_type,content_type,content_sha256,size_bytes "
        "FROM uploaded_documents WHERE case_id=%s ORDER BY document_id",
        (case["case_id"],),
    ).fetchall()
    review_id = case["filing"].get("review_id")
    review = (
        connection.execute(
            "SELECT taxpayer_id,document_ids,result FROM document_reviews WHERE review_id=%s",
            (UUID(review_id),),
        ).fetchone()
        if review_id
        else None
    )
    return digest(
        {
            "case_id": str(case["case_id"]),
            "filing_hash": case["filing_hash"],
            "actual_filing_digest": digest(case["filing"]),
            "inputs": case["inputs"],
            "initiating_actor_id": str(case["taxpayer_id"]),
            "examiner_id": str(case["examiner_id"]),
            "documents": [
                {k: str(v) if isinstance(v, UUID) else v for k, v in d.items()} for d in documents
            ],
            "retained_review_digest": digest(
                {
                    "taxpayer_id": str(review["taxpayer_id"]),
                    "document_ids": sorted(str(v) for v in review["document_ids"]),
                    "result": review["result"],
                }
            )
            if review
            else None,
        }
    )


def transition(connection, work, status, reason, now, identity=None):
    """Same-state retries produce no new examiner notice."""
    current = connection.execute(
        "SELECT * FROM agent_delivery_work WHERE work_id=%s FOR UPDATE", (work["work_id"],)
    ).fetchone()
    if status == "accepted" and current["accepted_at"] is not None:
        return
    if status in {"queued", "retrying"} and current["accepted_at"] is not None:
        raise CaseError("agent_work_already_accepted")
    if current["status"] == "completed":
        raise CaseError("agent_work_already_completed")
    sequence = connection.execute(
        "SELECT count(*) n FROM agent_delivery_events WHERE work_id=%s", (work["work_id"],)
    ).fetchone()["n"]
    executor = identity.workload_id if identity else current["executor_id"]
    invocation = (
        hashlib.sha256(identity.activity_id.encode()).hexdigest()
        if identity
        else current["invocation_hash"]
    )
    if (
        current["status"] == status
        and current["reason"] == reason
        and current["invocation_hash"] == invocation
    ):
        return
    event_id = uuid5(work["work_id"], f"event:{sequence}")
    column = {"accepted": "accepted_at", "started": "started_at", "completed": "completed_at"}.get(
        status
    )
    connection.execute(
        "UPDATE agent_delivery_work SET status=%s,reason=%s,executor_id=%s,invocation_hash=%s "
        + (f",{column}=COALESCE({column},%s) " if column else "")
        + "WHERE work_id=%s",
        (status, reason, executor, invocation, *([now] if column else []), work["work_id"]),
    )
    connection.execute(
        "INSERT INTO agent_delivery_events "
        "(event_id,work_id,status,reason,occurred_at,executor_id,invocation_hash) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (
            event_id,
            work["work_id"],
            status,
            reason,
            now,
            executor,
            invocation,
        ),
    )
    logger.info(
        "agent_delivery_transition role=%s status=%s reason=%s", current["role"], status, reason
    )
    if status == "accepted":
        stage_receipt(connection, current, event_id, now)
    elif status == "completed" and current["role"] == "FraudScoring":
        stage_receipt(connection, current, event_id, now, kind="completed")
    elif current["role"] == "Verification" and (
        status == "completed" or (status == "blocked" and reason == "incomplete_report_recorded")
    ):
        # An incomplete report is still a recorded result the group should hear about; other
        # blocked reasons (such as a failed run) have no stored result to post.
        stage_receipt(connection, current, event_id, now, kind="completed")
    if collaboration_setting("ENABLED") == "true":
        from filewize.colleague import stage_status

        stage_status(connection, current, event_id, status, reason, now, executor)


def enqueue_work(connection, case, expires_at):
    """Runs inside the filing transaction, alongside its existing workflow outbox."""
    fingerprint = input_digest(connection, case)
    versions = digest(case["inputs"])
    for role in ROLES:
        work_id = uuid5(case["case_id"], f"agent-work-v1:{role}:{versions}")
        created = connection.execute(
            "INSERT INTO agent_delivery_work "
            "(work_id,case_id,role,inputs,input_digest,record_version,initiating_actor_id,"
            "examiner_id,status,reason,queued_at,expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued','awaiting_hired_dispatch',%s,%s) "
            "ON CONFLICT (case_id,role,inputs) DO NOTHING RETURNING *",
            (
                work_id,
                case["case_id"],
                role,
                Jsonb(case["inputs"]),
                fingerprint,
                case["record_version"],
                case["taxpayer_id"],
                case["examiner_id"],
                case["created_at"],
                expires_at,
            ),
        ).fetchone()
        if created:
            event_id = uuid5(work_id, "queued")
            connection.execute(
                "INSERT INTO agent_delivery_events "
                "(event_id,work_id,status,reason,occurred_at) "
                "VALUES (%s,%s,'queued','awaiting_hired_dispatch',%s)",
                (event_id, work_id, case["created_at"]),
            )
            if collaboration_setting("ENABLED") == "true":
                from filewize.colleague import stage_work

                stage_work(connection, created, event_id, case["created_at"])
        else:
            existing = connection.execute(
                "SELECT input_digest FROM agent_delivery_work WHERE work_id=%s", (work_id,)
            ).fetchone()
            if existing["input_digest"] != fingerprint:
                raise CaseError("agent_work_input_changed")


def bound_work(connection, case, task):
    work = connection.execute(
        "SELECT * FROM agent_delivery_work WHERE case_id=%s AND role=%s AND inputs=%s FOR UPDATE",
        (case["case_id"], task.role.value, Jsonb(case["inputs"])),
    ).fetchone()
    if work and (
        work["task_id"] not in (None, task.task_id)
        or work["initiating_actor_id"] != case["taxpayer_id"]
        or work["examiner_id"] != case["examiner_id"]
        or work["input_digest"] != input_digest(connection, case)
    ):
        raise CaseError("agent_work_input_changed")
    return work


def record_task_state(connection, case, task, status, reason, now, identity):
    if task.trigger != "submission":
        return
    work = bound_work(connection, case, task)
    if work:
        connection.execute(
            "UPDATE agent_delivery_work SET task_id=%s,record_version=%s WHERE work_id=%s",
            (task.task_id, task.record_version, work["work_id"]),
        )
        transition(connection, work, status, reason, now, identity)


def claim_input(connection, case, task, now):
    work = bound_work(connection, case, task)
    if work is None:
        raise CaseError("agent_work_not_found", 404)
    documents = connection.execute(
        "SELECT d.*,a.content_sha256 admitted_hash,a.scan_result,a.admitted,a.expires_at,"
        "a.recorded_at FROM uploaded_documents d LEFT JOIN document_admissions a "
        "ON a.document_id=d.document_id WHERE d.case_id=%s AND d.taxpayer_id=%s "
        "ORDER BY d.document_id",
        (case["case_id"], case["taxpayer_id"]),
    ).fetchall()
    metadata = [
        InputDocument(
            **{
                k: row[k]
                for k in (
                    "document_id",
                    "document_type",
                    "content_type",
                    "content_sha256",
                    "size_bytes",
                    "uploaded_at",
                )
            },
            scan_status=row["scan_result"] or "not_scanned",
            admission_expires_at=row["expires_at"],
            admitted=bool(
                row["admitted"]
                and row["scan_result"] == "clean"
                and row["admitted_hash"] == row["content_sha256"]
                and row["recorded_at"] <= now < row["expires_at"]
            ),
        )
        for row in documents
    ]
    summary = None
    review_id = case["filing"].get("review_id")
    if review_id:
        review = connection.execute(
            "SELECT * FROM document_reviews WHERE review_id=%s", (UUID(review_id),)
        ).fetchone()
        if (
            review is None
            or review["taxpayer_id"] != case["taxpayer_id"]
            or set(review["document_ids"]) != {d.document_id for d in metadata}
        ):
            raise CaseError("agent_review_binding_invalid")
        if metadata and all(d.admitted for d in metadata):
            result = DocumentReview.model_validate(review["result"])
            summary = RetainedReviewSummary(
                review_id=review["review_id"],
                document_ids=review["document_ids"],
                information=result.information,
                sources=result.sources,
                warning_count=len(result.warnings),
            )
    return AgentClaimInput(
        work_id=work["work_id"],
        case_id=case["case_id"],
        tenant_id=task.tenant_id,
        role=task.role.value,
        record_version=task.record_version,
        inputs=case["inputs"],
        input_digest=work["input_digest"],
        initiating_actor_id=case["taxpayer_id"],
        examiner_id=case["examiner_id"],
        submission_reference=case["filing"]["synthetic_reference"],
        submitted_at=case["created_at"],
        confirmed_information=_without_date_of_birth(case["filing"].get("confirmed_information")),
        documents=metadata,
        retained_review_summary=summary,
        gaps=[
            "document_observations_unavailable",
            "device_signals_unavailable",
            "history_signals_unavailable",
            *(
                ["retained_review_not_admitted"]
                if review_id and summary is None
                else ["retained_review_provenance_incomplete"]
                if summary
                else []
            ),
            *([] if metadata and all(d.admitted for d in metadata) else ["evidence_not_admitted"]),
        ],
    )


def reconcile_work(connection, case, work, now):
    """Caller holds current case/work locks; never renews authority or reclaims a run."""
    if work["status"] not in {"queued", "retrying", "accepted", "started"}:
        return "idle"
    reason = None
    if (
        work["inputs"] != case["inputs"]
        or (work["task_id"] and not bound_version_current(work["record_version"], case))
        or work["input_digest"] != input_digest(connection, case)
    ):
        reason = "stale_inputs"
    if reason is None:
        return "idle"
    transition(connection, work, "blocked", reason, now)
    return "blocked"


def safe_tool_input(snapshot):
    """Queue-safe observations: no names, addresses, SSNs, raw bytes or review prose."""
    info = snapshot.confirmed_information
    summary = snapshot.retained_review_summary
    payload = json.dumps(
        {
            "schema_version": "1",
            "work_id": str(snapshot.work_id),
            "input_digest": snapshot.input_digest,
            "declared": (
                {
                    "tax_year": info.tax_year,
                    "total_income_cents": info.total_income_cents,
                    "state_refund_cents": info.state_refund_cents,
                    "provenance": snapshot.information_provenance,
                }
                if info
                else None
            ),
            "documents": [
                d.model_dump(mode="json", exclude={"uploaded_at"}, exclude_none=True)
                for d in snapshot.documents
            ],
            "retained_extraction": (
                {
                    "review_id": str(summary.review_id),
                    "tax_year": summary.information.tax_year,
                    "total_income_cents": summary.information.total_income_cents,
                    "state_refund_cents": summary.information.state_refund_cents,
                    "provenance": summary.provenance,
                    "field_confidences": None,
                    "page_citations": None,
                    "provider_version": None,
                    "observed_at": None,
                    "warning_count": summary.warning_count,
                }
                if summary
                else None
            ),
            "gaps": snapshot.gaps,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(payload) > 8000:
        raise CaseError("agent_input_metadata_too_large", 413)
    return payload


def synthetic_document_input(snapshot, case, *, enabled):
    scenario = case["filing"]["simulation_scenario"]
    admitted_simulation = (
        enabled
        and case["controls"].get("simulation_enabled") is True
        and snapshot.inputs.policy == "synthetic-v1"
    )
    status = simulated_document_completeness(scenario, enabled=admitted_simulation)
    # A portal-filed claim carries no canned scenario, so the simulator can only say
    # "unavailable" and would end the run before any real check. Completeness is then only
    # what was actually uploaded and admitted; the checks below still decide the result.
    metadata_only = admitted_simulation and scenario == "unavailable"
    if metadata_only:
        status = "complete"
    if status != "unavailable" and any(not item.admitted for item in snapshot.documents):
        status = "unavailable"
    elif status == "complete":
        required = set(DocumentType)
        if metadata_only and case["filing"].get("review_id"):
            # The portal builds the PA-40 from the retained review instead of an upload, so
            # only the documents the taxpayer actually supplies are required here.
            required.discard(DocumentType.PA40)
        if not required <= {item.document_type for item in snapshot.documents}:
            status = "missing"
    payload = json.loads(safe_tool_input(snapshot))
    payload["synthetic_document_completeness"] = status
    payload["document_completeness_basis"] = (
        "admitted_metadata_only" if metadata_only else "mock_scenario_and_admitted_metadata_only"
    )
    result = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(result) > 8000:
        raise CaseError("agent_input_metadata_too_large", 413)
    return result, status


_FRAUD_OPEN = "('queued','retrying','accepted','started')"


def _fraud_settled(alias):
    """Verification reads the Fraud handoff, so it waits until Fraud work for the same case and
    inputs is terminal (completed or blocked). A blocked Fraud run releases it, never deadlocks."""
    return (
        f"({alias}.role<>'Verification' OR NOT EXISTS (SELECT 1 FROM agent_delivery_work f "
        f"WHERE f.case_id={alias}.case_id AND f.role='FraudScoring' "
        f"AND f.inputs={alias}.inputs AND f.status IN {_FRAUD_OPEN}))"
    )


def _camera_settled(alias, required):
    """When enabled, Verification also waits for the taxpayer's camera step to reach a final
    state, because the release evaluator needs that result. Settled means no attempt is live and
    the taxpayer either passed, was routed to review, was flagged as a presentation attack, or
    used every attempt. A failed result with attempts left is not final: the taxpayer may retry.
    There is no clock on this wait: an abandoned step stays queued until the taxpayer finishes or
    an examiner acts."""
    if not required:
        return "TRUE"
    return (
        f"({alias}.role<>'Verification' OR (NOT EXISTS (SELECT 1 FROM face_proofing_transactions p "
        f"WHERE p.case_id={alias}.case_id AND p.status='pending') AND ("
        f"EXISTS (SELECT 1 FROM face_proofing_transactions p WHERE p.case_id={alias}.case_id "
        f"AND (p.status IN ('verified','review_required') "
        f"OR (p.status='failed' AND p.reasons ? 'liveness_spoof_suspected'))) "
        f"OR (SELECT count(*) FROM face_proofing_transactions p "
        f"WHERE p.case_id={alias}.case_id) >= {FACE_MAX_ATTEMPTS})))"
    )


def fraud_work_pending(connection, case_id, inputs):
    """True while Fraud work for this case and inputs is queued, accepted or running."""
    return (
        connection.execute(
            "SELECT 1 FROM agent_delivery_work WHERE case_id=%s AND role='FraudScoring' "
            f"AND inputs=%s AND status IN {_FRAUD_OPEN} LIMIT 1",
            (case_id, Jsonb(inputs.model_dump(mode="json"))),
        ).fetchone()
        is not None
    )


class AgentDelivery:
    def __init__(self, database):
        self.database = database

    def list_for(self, principal: Principal, case_id):
        if "Examiner" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        with self.database.transaction() as connection:
            case = connection.execute(
                "SELECT * FROM cases WHERE case_id=%s AND examiner_id=%s",
                (case_id, principal.subject),
            ).fetchone()
            if case is None:
                raise CaseError("case_not_found", 404)
            rows = connection.execute(
                "SELECT w.*,t.lease_until AS lease_expires_at FROM agent_delivery_work w "
                "LEFT JOIN agent_tasks t ON t.task_id=w.task_id "
                "WHERE w.case_id=%s ORDER BY w.queued_at,w.role",
                (case_id,),
            ).fetchall()
            items = []
            for row in rows:
                events = connection.execute(
                    "SELECT sequence,event_id,status,reason,occurred_at,executor_id,"
                    "invocation_hash "
                    "FROM agent_delivery_events WHERE work_id=%s ORDER BY sequence",
                    (row["work_id"],),
                ).fetchall()
                items.append(
                    {
                        **{
                            k: row[k]
                            for k in (
                                "work_id",
                                "role",
                                "record_version",
                                "inputs",
                                "input_digest",
                                "initiating_actor_id",
                                "examiner_id",
                                "executor_id",
                                "status",
                                "reason",
                                "queued_at",
                                "accepted_at",
                                "started_at",
                                "lease_expires_at",
                                "completed_at",
                                "expires_at",
                                "published_at",
                                "next_attempt_at",
                                "attempts",
                                "task_id",
                            )
                        },
                        "current": row["inputs"] == case["inputs"]
                        and row["input_digest"] == input_digest(connection, case)
                        and (
                            row["task_id"] is None
                            or bound_version_current(row["record_version"], case)
                        ),
                        "events": events,
                    }
                )
            return AgentWorkList(
                case_id=case_id,
                record_version=case["record_version"],
                inputs=InputVersions.model_validate(case["inputs"]),
                work=items,
            )

    def reconcile_once(self, *, now=None, examiner_id=None, role=None):
        """Bounded expiry reconciliation for a future admitted delivery worker."""
        now = now or datetime.now(UTC)
        with self.database.transaction() as connection:
            candidate = connection.execute(
                "SELECT w.work_id,w.case_id FROM agent_delivery_work w "
                "JOIN cases c ON c.case_id=w.case_id "
                "LEFT JOIN agent_tasks t ON t.task_id=w.task_id "
                "LEFT JOIN agent_dispatches d ON d.dispatch_id=w.dispatch_id "
                "WHERE w.status IN ('queued','retrying','accepted','started') "
                "AND (%s::uuid IS NULL OR (w.examiner_id=%s AND c.examiner_id=%s)) "
                "AND (%s::text IS NULL OR w.role=%s) AND ("
                "w.inputs<>c.inputs OR (w.task_id IS NOT NULL "
                "AND w.record_version<>c.record_version "
                "AND NOT (w.record_version=1 AND c.record_version=2 "
                "AND c.state='Assessing'))) "
                "ORDER BY w.queued_at,w.role LIMIT 1",
                (examiner_id, examiner_id, examiner_id, role, role),
            ).fetchone()
            if candidate is None:
                return "idle"
            case = connection.execute(
                "SELECT * FROM cases WHERE case_id=%s FOR UPDATE SKIP LOCKED",
                (candidate["case_id"],),
            ).fetchone()
            if case is None:
                return "idle"
            work = connection.execute(
                "SELECT w.*,t.lease_until,d.expires_at AS dispatch_expires_at "
                "FROM agent_delivery_work w LEFT JOIN agent_tasks t ON t.task_id=w.task_id "
                "LEFT JOIN agent_dispatches d ON d.dispatch_id=w.dispatch_id "
                "WHERE w.work_id=%s FOR UPDATE OF w",
                (candidate["work_id"],),
            ).fetchone()
            return reconcile_work(connection, case, work, now)

    def dispatch_once(self, processor, route=None, *, now=None, work_id=None, role=None):
        """Only an independently admitted hired-instance route may send an opaque reference.

        No production route is configured: the platform hiring selector is a stop gate.
        The route seam permits isolated transport/retry validation without invoking an agent.
        """
        now = now or datetime.now(UTC)
        camera_required = self.database.settings.verification_requires_camera
        with self.database.transaction() as connection:
            case = connection.execute(
                "SELECT c.* FROM cases c WHERE EXISTS (SELECT 1 FROM agent_delivery_work w "
                "WHERE w.case_id=c.case_id AND w.status IN ('queued','retrying') "
                "AND (%s::uuid IS NULL OR w.work_id=%s) "
                "AND (%s::text IS NULL OR w.role=%s) "
                f"AND {_fraud_settled('w')} AND {_camera_settled('w', camera_required)} "
                "AND (w.next_attempt_at IS NULL OR w.next_attempt_at<=%s)) "
                "ORDER BY c.created_at,c.case_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED",
                (work_id, work_id, role, role, now),
            ).fetchone()
            if case is None:
                return "idle"
            row = connection.execute(
                "SELECT * FROM agent_delivery_work WHERE case_id=%s "
                "AND status IN ('queued','retrying') "
                "AND (%s::uuid IS NULL OR work_id=%s) AND (%s::text IS NULL OR role=%s) "
                f"AND {_fraud_settled('agent_delivery_work')} "
                f"AND {_camera_settled('agent_delivery_work', camera_required)} "
                "AND (next_attempt_at IS NULL OR next_attempt_at<=%s) "
                "ORDER BY queued_at,role LIMIT 1 FOR UPDATE",
                (case["case_id"], work_id, work_id, role, role, now),
            ).fetchone()
            if row is None:
                return "idle"
            if (
                case["inputs"] != row["inputs"]
                or input_digest(connection, case) != row["input_digest"]
            ):
                transition(connection, row, "blocked", "stale_inputs", now)
                return "blocked"
            if route is None:
                transition(connection, row, "blocked", "hired_route_unverified", now)
                return "blocked"
            if row["attempts"] >= 3:
                transition(connection, row, "blocked", "dispatch_attempts_exhausted", now)
                return "blocked"
            # Explicit, default-off override: a hosted-instance route has no hiring selector,
            # but must still prove the role's workload binding.
            hired_ok = getattr(route, "mode", None) == "hosted_instance" or getattr(
                route, "hired_instance_ids", {}
            ).get(row["role"])
            if (
                not hired_ok
                or getattr(route, "workloads", {}).get(row["role"])
                != processor.authority.workloads.get(row["role"])
                or processor.authority.workloads.get(row["role"]) is None
            ):
                transition(connection, row, "blocked", "hired_route_unverified", now)
                return "blocked"
            bound_processor = processor._bound(connection)
            try:
                with connection.transaction():
                    invocation = processor.__class__(bound_processor).issue_for_work(
                        row["work_id"], now=now
                    )
            except CaseError as exc:
                reasons = {
                    "agent_task_stale_or_revoked": "stale_inputs",
                    "agent_work_not_admissible": "stale_inputs",
                    "agent_work_input_changed": "stale_inputs",
                    "agent_task_context_conflict": "task_context_conflict",
                    # Only rows issued before the no-expiry change can still carry a real expiry.
                    "agent_dispatch_expired": "dispatch_expired",
                    "agent_task_expired": "dispatch_expired",
                }
                if exc.code not in reasons:
                    raise
                transition(connection, row, "blocked", reasons[exc.code], now)
                return "blocked"
            # Commit dispatch authority before sending so the agent can acknowledge immediately.
            connection.execute(
                "UPDATE agent_delivery_work SET attempts=attempts+1,next_attempt_at=%s "
                "WHERE work_id=%s",
                (now + timedelta(seconds=30), row["work_id"]),
            )
        failed = False
        try:
            route.send(row["role"], invocation)
        except AzureError:
            failed = True
        with self.database.transaction() as connection:
            connection.execute(
                "SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE", (row["case_id"],)
            )
            current = connection.execute(
                "SELECT * FROM agent_delivery_work WHERE work_id=%s FOR UPDATE",
                (row["work_id"],),
            ).fetchone()
            if not failed:
                connection.execute(
                    "UPDATE agent_delivery_work SET published_at=GREATEST(published_at,%s) "
                    "WHERE work_id=%s",
                    (now, row["work_id"]),
                )
            if failed and current["status"] == "started":
                # The run was already claimed and its invocation then errored. End it as a real
                # failure and clear the single-owner marker; no timer would ever reap it now.
                transition(connection, current, "blocked", "provider_unavailable", now)
                connection.execute(
                    "UPDATE agent_tasks SET status='revoked' WHERE task_id=%s AND status='active'",
                    (current["task_id"],),
                )
                return "blocked"
            # A late send result must not overwrite an authenticated acknowledgment or assessment.
            if (
                current["accepted_at"] is not None
                or current["status"] == "blocked"
                or current["attempts"] != row["attempts"] + 1
            ):
                return current["status"]
            if failed:
                transition(connection, current, "retrying", "transport_unavailable", now)
                connection.execute(
                    "UPDATE agent_delivery_work SET next_attempt_at=%s WHERE work_id=%s",
                    (now + timedelta(seconds=5 * (2 ** row["attempts"])), row["work_id"]),
                )
                return "retrying"
            transition(connection, current, "queued", "awaiting_hired_dispatch", now)
        return "published"
