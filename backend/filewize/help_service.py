"""Taxpayer Help exchange: taxpayer-safe status, verification flag and examiner inquiry.

Trust model: queue_role comes from operator-configured exclusive queues (workload-identity RBAC),
never from the message. The hired agent asserts the Teams principal; the backend reads only cases
whose taxpayer_id equals that principal's actor_id, so the agent cannot name another case.
Exception: a principal on the fresh, eligible examiner roster may look up a claim by explicit
reference; each such view writes an examiner audit event. Inquiries stay taxpayer-scoped.
Replies carry the safe projection only: no fraud, verification-assessment or examiner data.
"""

import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from filewize_agents.contracts import Role
from filewize_agents.help_contract import HelpReply, HelpRequest
from psycopg.types.json import Jsonb

from filewize.cases import Cases, audit
from filewize.errors import CaseError
from filewize.protected_store import digest

logger = logging.getLogger("filewize.help_service")

MAX_CASES = 10
MAX_REQUEST_WINDOW = timedelta(seconds=30)
# Explicit columns keep this role's database grants (cloud/bootstrap.py) narrow: no `c.*`, so no
# access to inputs, controls or idempotency keys.
HELP_CASE_SELECT = (
    "SELECT c.case_id,c.examiner_id,c.claim_reference,c.state,c.action_reason,c.record_version,"
    "c.created_at,c.updated_at,c.filing,o.published_at,o.expires_at "
    "FROM cases c JOIN outbox o ON o.case_id=c.case_id AND o.kind='case.submitted.v1' "
)

# Fixed taxpayer-safe wording keyed by the recorded reason code. It never says why the filing was
# selected, and it points to the secure portal instead of asking for anything in chat.
REQUESTED_ACTIONS = {
    "documents_required": {
        "code": "documents_required",
        "summary": "Supporting documents are needed for this filing.",
        "how": "Upload them in the secure taxpayer portal. Do not send documents by chat, "
        "email or text message.",
    },
    "proofing_required": {
        "code": "proofing_required",
        "summary": "Identity verification is needed for this filing.",
        "how": "Complete the verification steps in the secure taxpayer portal.",
    },
    None: {
        "code": "unspecified",
        "summary": "A step is needed from you for this filing.",
        "how": "Sign in to the secure taxpayer portal to see what is needed.",
    },
}
DOCUMENT_LABELS = {"w2": "W-2", "pa40": "PA-40", "driver_license": "Driver's license"}


def enabled() -> bool:
    return os.environ.get("FILEWIZE_TAXPAYER_HELP_ENABLED") == "true"


def action_required(case) -> str:
    if case.state == "AwaitingTaxpayer" and case.delivery != "expired":
        return "taxpayer_verification"
    if case.state in {"NeedsExaminerReview", "Held"} or case.delivery == "expired":
        return "examiner_follow_up"
    return "none"


def received_documents(connection, case_id) -> list[dict]:
    rows = connection.execute(
        "SELECT document_type,uploaded_at FROM uploaded_documents "
        "WHERE case_id=%s ORDER BY uploaded_at",
        (case_id,),
    ).fetchall()
    return [
        {
            "type": DOCUMENT_LABELS.get(row["document_type"], "Document"),
            "received_at": row["uploaded_at"].isoformat(),
        }
        for row in rows
    ]


def safe_view(case, *, reason=None, documents=None) -> dict:
    view = {
        "claim_reference": case.claim_reference,
        "tax_year": case.tax_year,
        "submitted_at": case.submitted_at.isoformat(),
        "state": case.state,
        "next_step": case.next_step,
        "updated_at": case.updated_at.isoformat(),
        "action_required": action_required(case),
    }
    if view["action_required"] == "taxpayer_verification":
        view["requested_action"] = REQUESTED_ACTIONS.get(reason, REQUESTED_ACTIONS[None])
    if documents is not None:
        view["documents_received"] = documents
    return view


class HelpService:
    def __init__(self, database):
        self.database = database

    def _authorize(self, request, queue_role, workload, now):
        if not enabled() or not self.database.settings.tenant_id:
            raise CaseError("help_not_configured", 503)
        if (
            queue_role != Role.HELP
            or workload is None
            or request.principal.tenant_id != self.database.settings.tenant_id
            or not now < request.expires_at <= now + MAX_REQUEST_WINDOW
        ):
            raise CaseError("help_not_authorized", 403)

    def handle(self, request, *, queue_role, workload, now=None) -> HelpReply:
        now = now or datetime.now(UTC)
        request = HelpRequest.model_validate(request.model_dump(mode="json"))
        self._authorize(request, queue_role, workload, now)
        taxpayer_id = request.principal.actor_id
        intent = digest(request.model_dump(mode="json", exclude={"expires_at"}))
        with self.database.transaction() as connection:
            created = connection.execute(
                "INSERT INTO help_requests "
                "(request_id,intent_hash,taxpayer_id,workload_id,command,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id",
                (request.message_id, intent, taxpayer_id, workload, request.command.name, now),
            ).fetchone()
            if created is None:
                return self._replay(connection, request, intent)
            reply = self._execute(connection, request, taxpayer_id, now)
            connection.execute(
                "INSERT INTO help_replies(request_id,payload,expires_at) VALUES (%s,%s,%s)",
                (request.message_id, Jsonb(reply.model_dump(mode="json")), reply.expires_at),
            )
            return reply

    @staticmethod
    def _replay(connection, request, intent):
        previous = connection.execute(
            "SELECT r.intent_hash,p.payload FROM help_requests r "
            "JOIN help_replies p ON p.request_id=r.request_id WHERE r.request_id=%s",
            (request.message_id,),
        ).fetchone()
        if previous is None or previous["intent_hash"] != intent:
            raise CaseError("help_request_reused", 409)
        # Re-arm publication so a retry after a lost reply still gets an answer; no second effect.
        connection.execute(
            "UPDATE help_replies SET published_at=NULL, expires_at=%s WHERE request_id=%s",
            (request.expires_at, request.message_id),
        )
        return HelpReply.model_validate({**previous["payload"], "expires_at": request.expires_at})

    def _is_examiner(self, connection, actor_id, now):
        row = connection.execute(
            "SELECT eligible,verified_at FROM examiner_roster WHERE examiner_id=%s", (actor_id,)
        ).fetchone()
        age = timedelta(seconds=self.database.settings.examiner_roster_max_age_seconds)
        return bool(row and row["eligible"] and now - age <= row["verified_at"] <= now)

    def _cases(self, connection, taxpayer_id, reference, now, *, examiner=False):
        # Examiner scope applies only to an explicit reference; a bare question stays the
        # caller's own claims, so the Help channel never becomes a case browser.
        owner = "" if examiner else "c.taxpayer_id=%s AND "
        params = (reference, reference, reference, MAX_CASES)
        rows = connection.execute(
            HELP_CASE_SELECT + "WHERE " + owner + "(%s::text IS NULL OR "
            "c.claim_reference=%s OR c.filing->>'synthetic_reference'=%s) "
            "ORDER BY c.created_at DESC LIMIT %s",
            params if examiner else (taxpayer_id, *params),
        ).fetchall()
        service = Cases(self.database)
        return [(row, service.project(connection, row, now)) for row in rows]

    def _reply(self, request, *, result=None, error=None):
        return HelpReply(
            request_id=request.message_id,
            invocation_id=request.invocation_id,
            expires_at=request.expires_at,
            status="committed" if error is None else "rejected",
            result=result,
            error=error,
        )

    def _execute(self, connection, request, taxpayer_id, now) -> HelpReply:
        command = request.command
        examiner = (
            command.name in {"claim_status", "verification_request"}
            and command.reference is not None
            and self._is_examiner(connection, taxpayer_id, now)
        )
        cases = self._cases(connection, taxpayer_id, command.reference, now, examiner=examiner)
        if examiner:
            for row, _ in cases:
                audit(
                    connection,
                    row["case_id"],
                    row["record_version"],
                    "help.examiner_status_viewed",
                    taxpayer_id,
                    now,
                    source_message_id=request.message_id,
                    actor_kind="examiner",
                )
        extra = {"viewer": "examiner"} if examiner else {}

        # Document lists stay out of the examiner view; that detail belongs to the examiner tools.
        def view(row, case):
            documents = None if examiner else received_documents(connection, row["case_id"])
            return safe_view(case, reason=row["action_reason"], documents=documents)

        if command.name == "claim_status":
            return self._reply(
                request, result={"claims": [view(row, case) for row, case in cases], **extra}
            )
        if command.name == "verification_request":
            pending = [
                view(row, case)
                for row, case in cases
                if action_required(case) == "taxpayer_verification"
            ]
            return self._reply(request, result={"requests": pending, **extra})
        if not cases:
            return self._reply(request, error="help_case_not_found")
        if len(cases) > 1:
            return self._reply(request, error="help_case_ambiguous")
        row, case = cases[0]
        inquiry = connection.execute(
            "INSERT INTO taxpayer_inquiries "
            "(inquiry_id,request_id,case_id,taxpayer_id,examiner_id,category,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING inquiry_id",
            (
                uuid4(),
                request.message_id,
                row["case_id"],
                taxpayer_id,
                row["examiner_id"],
                command.category,
                now,
            ),
        ).fetchone()
        if inquiry is not None:
            audit(
                connection,
                row["case_id"],
                row["record_version"],
                "help.inquiry_opened",
                taxpayer_id,
                now,
                source_message_id=request.message_id,
            )
        return self._reply(
            request,
            result={
                "claim_reference": case.claim_reference,
                "status": "open",
                "already_open": inquiry is None,
                "routed_to": "assigned_examiner",
            },
        )


def consume_help_once(service, transport, *, workload) -> bool:
    """Help-only consume loop; unlike the authority loop it never touches agent_* tables."""
    from azure.core.exceptions import AzureError
    from psycopg import OperationalError
    from pydantic import ValidationError

    from filewize.agent_exchange import decode_request

    for message in transport.receive():
        try:
            request = decode_request(message)
            if not isinstance(request, HelpRequest):
                raise CaseError("invalid_authority_contract")
            service.handle(request, queue_role=Role.HELP, workload=workload)
        except (ValidationError, CaseError) as error:
            logger.warning("help_request_not_accepted")
            if isinstance(error, CaseError) and error.status == 503:
                transport.abandon(message)
            else:
                transport.reject(message, "help_request_rejected")
        except (OperationalError, AzureError):
            logger.warning("help_request_dependency_unavailable")
            transport.abandon(message)
        else:
            transport.complete(message)
    try:
        return publish_help_reply(service.database, transport, queue_role=Role.HELP)
    except (OperationalError, AzureError):
        logger.warning("help_reply_pending")
        return False


def publish_help_reply(database, sender, *, queue_role, now=None) -> bool:
    if queue_role != Role.HELP or not enabled():
        return False
    now = now or datetime.now(UTC)
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM help_replies WHERE published_at IS NULL AND expires_at>%s "
            "ORDER BY expires_at LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now,),
        ).fetchone()
        if not row:
            return False
        sender.send(row["payload"], row["expires_at"] - now)
        connection.execute(
            "UPDATE help_replies SET published_at=%s WHERE request_id=%s",
            (now, row["request_id"]),
        )
        return True
