"""Examiner Assistant exchange: evidence package access and decision status for the assigned
examiner.

Trust model (same as the Taxpayer Help exchange): queue_role comes from operator-configured
exclusive queues, never from the message. The hired agent asserts the Teams principal; the backend
accepts it only if it is a fresh, eligible roster examiner AND the examiner assigned to the claim.
Nothing here records a decision, releases a hold or changes a claim: the examiner decides in the
workbench under their own sign-in, and this exchange can only assemble the deterministic evidence
package, read it back and report the decision status.
"""

import logging
import os
from datetime import UTC, datetime, timedelta

from filewize_agents.contracts import Role
from filewize_agents.examiner_contract import ExaminerReply, ExaminerRequest
from psycopg.types.json import Jsonb

from filewize.cases import audit
from filewize.errors import CaseError
from filewize.examiner_packages import build_package_service, read_package
from filewize.examiner_summary import build_summary
from filewize.protected_store import digest

logger = logging.getLogger("filewize.examiner_exchange")

MAX_REQUEST_WINDOW = timedelta(seconds=30)
_PACKAGE_EVENTS = {
    "get_package": "examiner_assistant.package_viewed",
    "build_package": "examiner_assistant.package_built",
    "decision_status": "examiner_assistant.decision_status_viewed",
    "build_summary": "examiner_assistant.summary_built",
}


def enabled() -> bool:
    return os.environ.get("FILEWIZE_EXAMINER_ASSISTANT_ENABLED") == "true"


class ExaminerAssistantService:
    def __init__(self, database, packages=None):
        self.database = database
        self._packages = packages

    @property
    def packages(self):
        if self._packages is None:
            self._packages = build_package_service(self.database)
        return self._packages

    def _authorize(self, request, queue_role, workload, now):
        if not enabled() or not self.database.settings.tenant_id:
            raise CaseError("examiner_not_configured", 503)
        if (
            queue_role != Role.EXAMINER
            or workload is None
            or request.principal.tenant_id != self.database.settings.tenant_id
            or not now < request.expires_at <= now + MAX_REQUEST_WINDOW
        ):
            raise CaseError("examiner_not_authorized", 403)

    def handle(self, request, *, queue_role, workload, now=None) -> ExaminerReply:
        now = now or datetime.now(UTC)
        request = ExaminerRequest.model_validate(request.model_dump(mode="json"))
        self._authorize(request, queue_role, workload, now)
        examiner_id = request.principal.actor_id
        intent = digest(request.model_dump(mode="json", exclude={"expires_at"}))
        with self.database.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM examiner_assistant_requests WHERE request_id=%s",
                (request.message_id,),
            ).fetchone():
                return self._replay(connection, request, intent)
        assembly_error = self._assemble(request, examiner_id, now)
        with self.database.transaction() as connection:
            created = connection.execute(
                "INSERT INTO examiner_assistant_requests "
                "(request_id,intent_hash,examiner_id,workload_id,command,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id",
                (request.message_id, intent, examiner_id, workload, request.command.name, now),
            ).fetchone()
            if created is None:
                return self._replay(connection, request, intent)
            reply = self._execute(connection, request, examiner_id, now, assembly_error)
            connection.execute(
                "INSERT INTO examiner_assistant_replies(request_id,payload,expires_at) "
                "VALUES (%s,%s,%s)",
                (request.message_id, Jsonb(reply.model_dump(mode="json")), reply.expires_at),
            )
            return reply

    @staticmethod
    def _replay(connection, request, intent):
        previous = connection.execute(
            "SELECT r.intent_hash,p.payload FROM examiner_assistant_requests r "
            "JOIN examiner_assistant_replies p ON p.request_id=r.request_id "
            "WHERE r.request_id=%s",
            (request.message_id,),
        ).fetchone()
        if previous is None or previous["intent_hash"] != intent:
            raise CaseError("examiner_request_reused", 409)
        # Re-arm publication so a retry after a lost reply still gets an answer; no second effect.
        connection.execute(
            "UPDATE examiner_assistant_replies SET published_at=NULL, expires_at=%s "
            "WHERE request_id=%s",
            (request.expires_at, request.message_id),
        )
        return ExaminerReply.model_validate(
            {**previous["payload"], "expires_at": request.expires_at}
        )

    def _assemble(self, request, examiner_id, now) -> str | None:
        """Assembly is idempotent (identical content reuses the package), so it runs before the
        request row is written and a duplicate delivery costs nothing. Fail closed: any problem
        reads as an unavailable package, never a partial one."""
        if request.command.name not in {"build_package", "build_summary"}:
            return None
        with self.database.transaction() as connection:
            target = self._target(connection, examiner_id, request.command.reference, now)
        if not isinstance(target, dict):
            return None
        try:
            self.packages.assemble(target["case_id"], actor=f"examiner_assistant:{examiner_id}")
        except CaseError as error:
            logger.warning("examiner_package_assembly_failed code=%s", error.code)
            return error.code
        except Exception as exc:
            logger.warning("examiner_package_assembly_failed error=%s", type(exc).__name__)
            return "package_facts_unavailable"
        return None

    def _is_examiner(self, connection, actor_id, now):
        row = connection.execute(
            "SELECT eligible,verified_at FROM examiner_roster WHERE examiner_id=%s", (actor_id,)
        ).fetchone()
        age = timedelta(seconds=self.database.settings.examiner_roster_max_age_seconds)
        return bool(row and row["eligible"] and now - age <= row["verified_at"] <= now)

    def _target(self, connection, examiner_id, reference, now):
        """The assigned case as a dict, or the rejection code that applies."""
        if not self._is_examiner(connection, examiner_id, now):
            return "examiner_not_authorized"
        rows = connection.execute(
            "SELECT case_id,claim_reference,state,record_version FROM cases "
            "WHERE examiner_id=%s AND (claim_reference=%s OR filing->>'synthetic_reference'=%s) "
            "ORDER BY created_at DESC LIMIT 2",
            (examiner_id, reference, reference),
        ).fetchall()
        if not rows:
            return "examiner_case_not_found"
        if len(rows) > 1:
            return "examiner_case_ambiguous"
        return rows[0]

    @staticmethod
    def _reply(request, *, result=None, error=None):
        return ExaminerReply(
            request_id=request.message_id,
            invocation_id=request.invocation_id,
            expires_at=request.expires_at,
            status="committed" if error is None else "rejected",
            result=result,
            error=error,
        )

    def _execute(self, connection, request, examiner_id, now, assembly_error) -> ExaminerReply:
        command = request.command
        target = self._target(connection, examiner_id, command.reference, now)
        if not isinstance(target, dict):
            return self._reply(request, error=target)
        if assembly_error is not None:
            return self._reply(request, error="examiner_package_unavailable")
        if command.name == "decision_status":
            result = self._decision_status(connection, target)
        elif command.name == "build_summary":
            try:
                result = build_summary(
                    self.database,
                    connection,
                    target,
                    examiner_id=examiner_id,
                    request_id=request.message_id,
                    decision=self._decision_status(connection, target)["decision"],
                    now=now,
                    origin=self.database.settings.workbench_origin,
                )
            except CaseError as error:
                logger.warning("examiner_summary_not_built")
                return self._reply(request, error=error.code)
        else:
            package = read_package(self.database, target["case_id"], owner=examiner_id)
            if package is None:
                return self._reply(request, error="examiner_package_not_found")
            result = {
                "claim_reference": target["claim_reference"],
                "package": package.model_dump(mode="json", exclude={"assembled_by"}),
                "decision_surface": "examiner_workbench",
            }
            origin = self.database.settings.workbench_origin
            if origin:
                result["workbench_link"] = f"{origin}/#/claims/{target['case_id']}"
        audit(
            connection,
            target["case_id"],
            target["record_version"],
            _PACKAGE_EVENTS[command.name],
            examiner_id,
            now,
            source_message_id=request.message_id,
            actor_kind="examiner",
        )
        return self._reply(request, result=result)

    @staticmethod
    def _decision_status(connection, target) -> dict:
        row = connection.execute(
            "SELECT d.request_id,d.action,d.requested_at,d.package_id FROM "
            "examiner_package_decisions d WHERE d.case_id=%s "
            "ORDER BY d.requested_at DESC LIMIT 1",
            (target["case_id"],),
        ).fetchone()
        decision = None
        if row:
            latest = connection.execute(
                "SELECT action,outcome_code FROM examiner_decision_audit WHERE request_id=%s "
                "ORDER BY occurred_at DESC LIMIT 1",
                (row["request_id"],),
            ).fetchone()
            decision = {
                "action": row["action"],
                "requested_at": row["requested_at"].isoformat(),
                "package_id": str(row["package_id"]),
                # staged only means handed to the decision workflow; claim_state is authoritative.
                "status": latest["action"].removeprefix("decision_") if latest else "requested",
                "outcome_code": latest["outcome_code"] if latest else None,
            }
        return {
            "claim_reference": target["claim_reference"],
            "claim_state": target["state"],
            "decision": decision,
        }


def consume_examiner_once(service, transport, *, workload) -> bool:
    """Examiner-only consume loop; like Help it never touches agent_* tables."""
    from azure.core.exceptions import AzureError
    from psycopg import OperationalError
    from pydantic import ValidationError

    from filewize.agent_exchange import decode_request

    for message in transport.receive():
        try:
            request = decode_request(message)
            if not isinstance(request, ExaminerRequest):
                raise CaseError("invalid_authority_contract")
            service.handle(request, queue_role=Role.EXAMINER, workload=workload)
        except (ValidationError, CaseError) as error:
            logger.warning("examiner_request_not_accepted")
            if isinstance(error, CaseError) and error.status == 503:
                transport.abandon(message)
            else:
                transport.reject(message, "examiner_request_rejected")
        except (OperationalError, AzureError):
            logger.warning("examiner_request_dependency_unavailable")
            transport.abandon(message)
        else:
            transport.complete(message)
    try:
        return publish_examiner_reply(service.database, transport, queue_role=Role.EXAMINER)
    except (OperationalError, AzureError):
        logger.warning("examiner_reply_pending")
        return False


def publish_examiner_reply(database, sender, *, queue_role, now=None) -> bool:
    if queue_role != Role.EXAMINER or not enabled():
        return False
    now = now or datetime.now(UTC)
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM examiner_assistant_replies WHERE published_at IS NULL "
            "AND expires_at>%s ORDER BY expires_at LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now,),
        ).fetchone()
        if not row:
            return False
        sender.send(row["payload"], row["expires_at"] - now)
        connection.execute(
            "UPDATE examiner_assistant_replies SET published_at=%s WHERE request_id=%s",
            (now, row["request_id"]),
        )
        return True
