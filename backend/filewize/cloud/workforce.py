import asyncio
import json
import logging
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from azure.core.exceptions import AzureError
from azure.data.tables import TableServiceClient
from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from filewize.auth import EntraAuthentication, Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.claim_journey import ClaimJourney
from filewize.cloud.claims import ExaminerClaims, GraphMail
from filewize.cloud.supervisor import SupervisorProjection
from filewize.cloud.tables import ExaminerOutbox, QueueProjection
from filewize.config import Settings
from filewize.contracts import Contract, HumanDecisionRequest
from filewize.db import Database
from filewize.documents import receipt
from filewize.errors import CaseError
from filewize.examiner_decisions import ExaminerDecisions, PackageDecisionInput
from filewize.examiner_notifications import ClaimNotificationEvent
from filewize.examiner_summary import read_latest_summary
from filewize.expiry import bounded_ttl
from filewize.help_inquiries import HelpInquiries
from filewize.protected_store import protected_store
from filewize.supervisor import SupervisorAction

logger = logging.getLogger("filewize.workforce")


class DecisionInput(Contract):
    request_id: UUID
    expected_record_version: int = Field(ge=1)
    action: Literal["release_hold_simulated", "retain_hold"]
    rationale: Literal["reviewed_synthetic_evidence", "additional_review_required"]


class WorkforceRuntime:
    def __init__(
        self, projection, outbox, sender, claims=None, notification_receiver=None, supervision=None
    ):
        self.projection = projection
        self.outbox = outbox
        self.sender = sender
        self.dispatch_error = None
        self.publisher_task = None
        self.last_dispatch_at = None
        self.claims = claims
        self.notification_receiver = notification_receiver
        self.notification_error = None
        self.mail_error = None
        self.notification_task = None
        self.mail_task = None
        self.supervision = supervision

    def claim(self, subject, case_id):
        if not self.supervision:
            return self.claims.get_for(subject, case_id)
        self.supervision.require_owner(subject, case_id)
        snapshot = self.supervision.snapshot(case_id).submission
        self.supervision.require_owner(subject, case_id)
        return snapshot

    def notices(self, subject):
        rows = self.claims.notifications(subject)
        if self.supervision:
            rows = [row for row in rows if self.supervision.owned(subject, UUID(row["case_id"]))]
        return rows

    def send(self, request):
        if self.supervision:
            self.supervision.require_owner(request.actor_id, request.case_id)
        ttl = request.expires_at - datetime.now(UTC)
        if ttl <= timedelta(0):
            raise CaseError("decision_dispatch_expired")
        self.sender.send_messages(
            ServiceBusMessage(
                request.model_dump_json(),
                message_id=str(request.message_id),
                correlation_id=str(request.correlation_id),
                subject=request.kind,
                content_type="application/json",
                time_to_live=bounded_ttl(ttl),
            ),
            timeout=10,
        )

    def queue(self, subject):
        unavailable = self.dispatch_error or (
            self.publisher_task is not None and self.publisher_task.done()
        )
        projected = {row["case_id"]: row for row in self.projection.list_for(subject)}
        if self.claims:
            for submitted in self.claims.list_for(subject):
                current = projected.get(submitted["case_id"], {})
                projected[submitted["case_id"]] = (
                    {**submitted, **current}
                    if current.get("record_version", 0) >= submitted["record_version"]
                    else {**current, **submitted}
                )
        if self.supervision:
            projected = {
                key: value
                for key, value in projected.items()
                if self.supervision.owned(subject, UUID(key))
            }
            for row in self.supervision.rows(
                "case", extra=" and owner eq @owner", parameters={"owner": str(subject)}
            ):
                if row["fence"]:
                    continue
                submitted = self.supervision.summary(row)
                case_id = submitted["case_id"]
                if submitted["assignment_follow_up"]:
                    submitted.update(
                        state="recovery_required", reason="assignment_changed_follow_up_required"
                    )
                projected[case_id] = {**projected.get(case_id, {}), **submitted}
        return {
            "supervisor_workspace": self.supervision is not None,
            "cases": sorted(
                projected.values(),
                key=lambda row: row.get("submitted_at", row["updated_at"]),
                reverse=True,
            ),
            "decisions": self.outbox.list_for(subject),
            "publisher": "unavailable" if unavailable else "running",
            "notifications": "unavailable"
            if self.notification_error
            or (self.notification_task is not None and self.notification_task.done())
            else "configured"
            if self.claims
            else "not_configured",
        }

    def decide(self, subject, case_id, body: DecisionInput, now=None):
        now = now or datetime.now(UTC)
        if self.supervision:
            self.supervision.require_owner(subject, case_id)
            if self.supervision.snapshot(case_id).assignment_follow_up:
                raise CaseError("assignment_follow_up_required")
        existing = self.outbox.get(subject, body.request_id)
        if existing:
            if (
                existing.case_id != case_id
                or existing.expected_record_version != body.expected_record_version
                or existing.action != body.action
                or existing.rationale != body.rationale
            ):
                raise CaseError("idempotency_key_reused")
            return {"request_id": str(existing.message_id), "status": "pending_local_ack"}
        item = self.projection.get_for(subject, case_id)
        deadline = datetime.fromisoformat(item["expires_at"])
        if deadline <= now:
            raise CaseError("case_command_expired")
        if item["state"] != "NeedsExaminerReview":
            raise CaseError("case_not_awaiting_examiner")
        if item["record_version"] != body.expected_record_version:
            raise CaseError("stale_record_version")
        if body.action == "release_hold_simulated" and item["reason"] not in {
            "high_risk",
            "human_approval_required",
        }:
            raise CaseError("release_not_eligible")
        message = HumanDecisionRequest(
            message_id=body.request_id,
            case_id=case_id,
            correlation_id=item["correlation_id"],
            command_id=item["command_id"],
            actor_id=subject,
            created_at=now,
            expires_at=min(deadline, now + timedelta(minutes=15)),
            expected_record_version=body.expected_record_version,
            action=body.action,
            rationale=body.rationale,
        )
        recorded = self.outbox.stage(message)
        return {"request_id": str(recorded.message_id), "status": "pending_local_ack"}


@contextmanager
def workforce_runtime(settings):
    with (
        ExitStack() as stack,
        DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
        TableServiceClient(
            settings.table_account_url,
            credential=credential,
            logging_enable=False,
            connection_timeout=5,
            read_timeout=10,
        ) as tables,
        ServiceBusClient(
            settings.servicebus_namespace,
            credential=credential,
            logging_enable=False,
        ) as bus,
        bus.get_queue_sender(settings.examiner_queue) as sender,
    ):
        claims = None
        receiver = None
        if settings.examiner_notification_queue and settings.exchange_account_url:
            store = stack.enter_context(protected_store(settings))
            receiver = stack.enter_context(
                bus.get_queue_receiver(
                    settings.examiner_notification_queue, max_wait_time=1, prefetch_count=0
                )
            )
            claims = ExaminerClaims(
                tables.get_table_client(settings.table_name("ExaminerClaims")),
                tables.get_table_client(settings.table_name("ExaminerNotifications")),
                store,
                GraphMail(credential, settings),
            )
        supervision = None
        if settings.supervisor_project_id:
            supervisor_store = stack.enter_context(protected_store(settings))
            supervision = SupervisorProjection(
                tables.get_table_client(settings.table_name("SupervisorWorkbench")),
                supervisor_store,
                settings.supervisor_project_id,
                reassignment_enabled=settings.supervisor_reassignment_enabled,
            )
        yield WorkforceRuntime(
            QueueProjection(tables.get_table_client(settings.table_name("CaseQueue"))),
            ExaminerOutbox(tables.get_table_client(settings.table_name("ExaminerOutbox"))),
            sender,
            claims,
            receiver,
            supervision,
        )


def receive_notifications(runtime):
    from azure.servicebus.amqp import AmqpMessageBodyType
    from pydantic import ValidationError

    receiver = runtime.notification_receiver
    for message in receiver.receive_messages(max_message_count=1, max_wait_time=1):
        try:
            if message.body_type != AmqpMessageBodyType.DATA:
                raise CaseError("invalid_notification_body")
            chunks = []
            size = 0
            for chunk in message.body:
                size += len(chunk)
                if size > 65536:
                    raise CaseError("notification_too_large")
                chunks.append(chunk)
            event = ClaimNotificationEvent.model_validate_json(b"".join(chunks))
            if str(event.event_id) != str(message.message_id):
                raise CaseError("notification_message_binding_mismatch")
            runtime.claims.accept(event)
            receiver.complete_message(message)
        except (CaseError, ValidationError, json.JSONDecodeError, UnicodeDecodeError) as error:
            code = error.code if isinstance(error, CaseError) else "invalid_notification"
            logger.warning("examiner_notification_rejected code=%s", code)
            receiver.dead_letter_message(message, reason=code)
        except AzureError:
            receiver.abandon_message(message)
            raise


async def mail_dispatch(runtime):
    while True:
        try:
            await asyncio.to_thread(runtime.claims.deliver_mail)
            runtime.mail_error = None
        except AzureError:
            runtime.mail_error = "mail_dependency_unavailable"
            logger.warning("mail_dependency_unavailable")
        await asyncio.sleep(2)


async def notification_dispatch(runtime):
    while True:
        try:
            await asyncio.to_thread(receive_notifications, runtime)
            runtime.notification_error = None
        except AzureError:
            runtime.notification_error = "notification_dependency_unavailable"
            logger.warning("notification_dependency_unavailable")
        await asyncio.sleep(2)


async def dispatch(runtime):
    while True:
        try:
            await asyncio.to_thread(runtime.outbox.flush, runtime.send)
            runtime.dispatch_error = None
            runtime.last_dispatch_at = datetime.now(UTC)
        except (AzureError, CaseError) as exc:
            runtime.dispatch_error = type(exc).__name__
            logger.warning("examiner_dispatch_unavailable category=%s", type(exc).__name__)
        await asyncio.sleep(5)


def create_workforce_app(
    settings=None, *, runtime_factory=workforce_runtime, static_directory=None
):
    settings = settings or Settings()
    transport_configured = bool(
        settings.table_account_url and settings.servicebus_namespace and settings.examiner_queue
    )
    configured = bool(transport_configured and settings.tenant_id and settings.workforce_client_id)
    authentication = EntraAuthentication(
        settings.model_copy(update={"api_client_id": settings.workforce_client_id})
    )

    @asynccontextmanager
    async def lifespan(app):
        app.state.runtime = None
        if not transport_configured:
            yield
            return
        with runtime_factory(settings) as runtime:
            app.state.runtime = runtime
            publisher = asyncio.create_task(dispatch(runtime))
            runtime.publisher_task = publisher
            notifications = (
                asyncio.create_task(notification_dispatch(runtime))
                if runtime.claims and runtime.notification_receiver
                else None
            )
            mail = asyncio.create_task(mail_dispatch(runtime)) if runtime.claims else None
            runtime.notification_task = notifications
            runtime.mail_task = mail
            try:
                yield
            finally:
                publisher.cancel()
                with suppress(asyncio.CancelledError):
                    await publisher
                if notifications:
                    notifications.cancel()
                    with suppress(asyncio.CancelledError):
                        await notifications
                if mail:
                    mail.cancel()
                    with suppress(asyncio.CancelledError):
                        await mail

    app = FastAPI(title="Filewize synthetic examiner queue", lifespan=lifespan)
    app.state.authentication = authentication
    app.state.journey = ClaimJourney(Database(settings)) if settings.database_configured else None
    app.state.help_inquiries = (
        HelpInquiries(Database(settings)) if settings.database_configured else None
    )
    app.state.examiner_decisions = (
        ExaminerDecisions(Database(settings)) if settings.database_configured else None
    )

    @app.middleware("http")
    async def callback_headers(request, call_next):
        response = await call_next(request)
        framing = (
            "frame-ancestors 'self' https://teams.microsoft.com "
            "https://*.teams.microsoft.com https://*.cloud.microsoft"
        )
        previous_policy = response.headers.get("Content-Security-Policy")
        response.headers["Content-Security-Policy"] = (
            f"{previous_policy}; {framing}" if previous_policy else framing
        )
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path == "/auth/callback.html":
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/") or request.url.path == "/configuration":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(CaseError)
    async def domain_error(_request, exc):
        return JSONResponse({"error": {"code": exc.code}}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        return JSONResponse({"error": {"code": "invalid_request"}}, status_code=422)

    @app.exception_handler(AzureError)
    async def dependency_error(_request, _exc):
        return JSONResponse({"error": {"code": "azure_dependency_unavailable"}}, status_code=503)

    def examiner(principal: Annotated[Principal, Depends(authentication)]):
        if "Examiner" not in principal.roles:
            raise CaseError("examiner_role_required", 403)
        return principal

    def supervisor(principal: Annotated[Principal, Depends(authentication)]):
        if "Supervisor" not in principal.roles:
            raise CaseError("supervisor_role_required", 403)
        return principal

    def runtime(request: Request):
        value = request.app.state.runtime
        if value is None:
            raise CaseError("workforce_not_configured", 503)
        return value

    def journey_service(request: Request):
        value = request.app.state.journey
        if value is None:
            raise CaseError("case_not_found", 404)
        return value

    def help_inquiries_service(request: Request):
        value = request.app.state.help_inquiries
        if value is None:
            raise CaseError("help_inquiries_not_configured", 503)
        return value

    def examiner_decisions_service(request: Request):
        value = request.app.state.examiner_decisions
        if value is None:
            raise CaseError("examiner_decisions_not_configured", 503)
        return value

    def claims_runtime(request: Request):
        current = runtime(request)
        if current.claims is None:
            raise CaseError("claim_notifications_not_configured", 503)
        return current

    @app.get("/health/live")
    def live():
        return {"status": "live"}

    @app.get("/health/ready")
    def ready(request: Request):
        current = request.app.state.runtime
        healthy = bool(
            current
            and current.last_dispatch_at
            and timedelta(0)
            <= datetime.now(UTC) - current.last_dispatch_at
            <= timedelta(seconds=30)
            and not current.dispatch_error
            and current.publisher_task
            and not current.publisher_task.done()
        )
        return JSONResponse(
            {
                "publisher": "running" if healthy else "unavailable",
                "identity": "configured_unverified" if configured else "not_configured",
                "notifications": (
                    "unavailable"
                    if current
                    and (
                        current.notification_error
                        or (current.notification_task and current.notification_task.done())
                    )
                    else "configured_unverified"
                    if current and current.claims
                    else "not_configured"
                ),
                "email": (
                    "unavailable"
                    if current
                    and (current.mail_error or (current.mail_task and current.mail_task.done()))
                    else "configured_unverified"
                    if current and current.claims and current.claims.mail.configured
                    else "not_configured"
                ),
            },
            status_code=200 if healthy else 503,
        )

    @app.get("/configuration")
    def configuration():
        return {
            "tenantId": settings.tenant_id,
            "clientId": settings.workforce_spa_client_id,
            "scope": (
                f"api://{settings.workforce_client_id}/Cases.Access"
                if settings.workforce_client_id
                else None
            ),
            "configured": configured and settings.workforce_spa_client_id is not None,
            "synthetic": True,
        }

    @app.get("/api/queue")
    def queue(
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return current.queue(principal.subject)

    @app.get("/api/journey")
    def journey_list(
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[ClaimJourney, Depends(journey_service)],
    ):
        return current.list_for(principal)

    @app.get("/api/journey/{claim_reference}")
    def journey_detail(
        claim_reference: str,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[ClaimJourney, Depends(journey_service)],
    ):
        return current.get(principal, claim_reference)

    @app.get("/api/help-inquiries")
    def help_inquiries(
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[HelpInquiries, Depends(help_inquiries_service)],
    ):
        return current.list_for(principal)

    @app.get("/api/access")
    def access(principal: Annotated[Principal, Depends(authentication)]):
        roles = sorted(principal.roles & {"Examiner", "Supervisor"})
        if not roles:
            raise CaseError("workforce_role_required", 403)
        return {
            "roles": roles,
            **({"supervisor_workspace": True} if settings.supervisor_project_id else {}),
        }

    @app.get("/api/cases/{case_id}")
    def claim_detail(
        case_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(claims_runtime)],
    ):
        snapshot = current.claim(principal.subject, case_id)
        return {
            **snapshot.case.model_dump(mode="json"),
            "confirmed_information": snapshot.confirmed_information,
            "requested_refund_cents": snapshot.requested_refund_cents,
            "documents": [receipt(document.model_dump()) for document in snapshot.documents],
        }

    @app.get("/api/cases/{case_id}/documents/{document_id}")
    def claim_document(
        case_id: UUID,
        document_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(claims_runtime)],
    ):
        snapshot = current.claim(principal.subject, case_id)
        document = next(
            (item for item in snapshot.documents if item.document_id == document_id), None
        )
        if document is None:
            raise CaseError("document_not_found", 404)
        content = BlobQuarantine(settings).read_document(document.model_dump())
        if current.supervision:
            current.supervision.require_owner(principal.subject, case_id)
        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            document.content_type
        ]
        return Response(
            content,
            media_type=document.content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{document_id}.{extension}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )

    @app.get("/api/notifications")
    def notifications(
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(claims_runtime)],
    ):
        return current.notices(principal.subject)

    @app.post("/api/notifications/{notification_id}/read")
    def read_notification(
        notification_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(claims_runtime)],
    ):
        if current.supervision and not any(
            item["notification_id"] == str(notification_id)
            for item in current.notices(principal.subject)
        ):
            raise CaseError("notification_not_found", 404)
        current.claims.mark_read(principal.subject, notification_id)
        return {"status": "read"}

    @app.get("/api/notifications/stream")
    def stream_notifications(
        request: Request,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(claims_runtime)],
    ):
        async def events():
            previous = ""
            started = time.monotonic()
            while time.monotonic() - started < 60:
                if await request.is_disconnected():
                    break
                if principal.expires_at and principal.expires_at <= datetime.now(UTC):
                    break
                rows = await asyncio.to_thread(current.notices, principal.subject)
                body = json.dumps(rows, separators=(",", ":"))
                if body != previous:
                    yield f"event: snapshot\ndata: {body}\n\n"
                    previous = body
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(2)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/supervisor/overview")
    def overview(
        _principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return current.projection.supervisor_overview()

    def supervision(current):
        if current.supervision is None:
            raise CaseError("supervisor_scope_not_configured", 503)
        return current.supervision

    @app.get("/api/supervisor/workspace")
    def supervisor_workspace(
        _principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return supervision(current).overview()

    @app.get("/api/supervisor/cases")
    def supervisor_cases(
        _principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
        after: UUID | None = None,
        state: str | None = Query(default=None, max_length=40),
        examiner_id: UUID | None = None,
        reference: str | None = Query(default=None, max_length=50),
        escalated: bool = False,
    ):
        return supervision(current).cases(
            after=after,
            state=state,
            examiner_id=examiner_id,
            reference=reference,
            escalated=escalated,
        )

    @app.get("/api/supervisor/examiners")
    def supervisor_examiners(
        _principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return {"examiners": supervision(current).roster()}

    def detail(snapshot):
        submission = snapshot.submission
        return {
            **submission.case.model_dump(mode="json"),
            "confirmed_information": submission.confirmed_information,
            "requested_refund_cents": submission.requested_refund_cents,
            "documents": [receipt(item.model_dump()) for item in submission.documents],
            "examiner_id": submission.examiner_id,
            "examiner_name": snapshot.examiner_name,
            "assignment_follow_up": snapshot.assignment_follow_up,
            "operational_deadline": snapshot.operational_deadline,
            "escalations": snapshot.escalations,
            "assessments": snapshot.assessments,
            "history": snapshot.history,
        }

    @app.get("/api/supervisor/cases/{case_id}")
    def supervisor_detail(
        case_id: UUID,
        principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        projection = supervision(current)
        snapshot = projection.snapshot(case_id)
        projection.audit_read(principal.subject, case_id, "case_detail")
        return {
            **detail(snapshot),
            "intervention_pending": bool(projection.get(f"case|{case_id}")["pending_request"]),
            "reassignment_enabled": projection.reassignment_enabled,
        }

    @app.get("/api/supervisor/cases/{case_id}/documents/{document_id}")
    def supervisor_document(
        case_id: UUID,
        document_id: UUID,
        principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        projection = supervision(current)
        snapshot = projection.snapshot(case_id)
        document = next(
            (item for item in snapshot.submission.documents if item.document_id == document_id),
            None,
        )
        if document is None:
            raise CaseError("document_not_found", 404)
        projection.audit_read(principal.subject, case_id, "document_download_attempt", document_id)
        content = BlobQuarantine(settings).read_document(document.model_dump())
        projection.audit_read(principal.subject, case_id, "document_download", document_id)
        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            document.content_type
        ]
        return Response(
            content,
            media_type=document.content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{document_id}.{extension}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )

    @app.post("/api/supervisor/cases/{case_id}/actions", status_code=202)
    def supervisor_action(
        case_id: UUID,
        body: SupervisorAction,
        principal: Annotated[Principal, Depends(supervisor)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return supervision(current).stage(principal.subject, "Supervisor", case_id, body)

    @app.post("/api/cases/{case_id}/escalations", status_code=202)
    def examiner_escalation(
        case_id: UUID,
        body: SupervisorAction,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return supervision(current).stage(principal.subject, "Examiner", case_id, body)

    @app.get("/api/cases/{case_id}/escalations")
    def examiner_escalations(
        case_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        projection = supervision(current)
        projection.require_owner(principal.subject, case_id)
        snapshot = projection.snapshot(case_id)
        projection.require_owner(principal.subject, case_id)
        return {"escalations": snapshot.escalations}

    @app.get("/api/workspace/requests/{request_id}")
    def supervisor_request(
        request_id: UUID,
        principal: Annotated[Principal, Depends(authentication)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        if not principal.roles & {"Examiner", "Supervisor"}:
            raise CaseError("workforce_role_required", 403)
        return supervision(current).request_status(principal.subject, request_id)

    @app.post("/api/cases/{case_id}/decisions", status_code=202)
    def decide(
        case_id: UUID,
        body: DecisionInput,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
    ):
        return current.decide(principal.subject, case_id, body)

    @app.get("/api/cases/{case_id}/evidence-package")
    def evidence_package(
        case_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[ExaminerDecisions, Depends(examiner_decisions_service)],
    ):
        return current.package(principal, case_id)

    @app.get("/api/cases/{case_id}/summary")
    def case_summary(
        case_id: UUID,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[ExaminerDecisions, Depends(examiner_decisions_service)],
    ):
        found = read_latest_summary(current.database, case_id, owner=principal.subject)
        if found is None:
            raise CaseError("summary_not_found", 404)
        return Response(
            bytes(found["document"]),
            media_type=("application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            headers={
                "Content-Disposition": f'attachment; filename="{found["filename"]}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )

    @app.post("/api/cases/{case_id}/package-decisions", status_code=202)
    def decide_on_package(
        case_id: UUID,
        body: PackageDecisionInput,
        principal: Annotated[Principal, Depends(examiner)],
        current: Annotated[WorkforceRuntime, Depends(runtime)],
        decisions: Annotated[ExaminerDecisions, Depends(examiner_decisions_service)],
    ):
        replay = decisions.authorize(principal, case_id, body)
        try:
            result = current.decide(
                principal.subject,
                case_id,
                DecisionInput(
                    request_id=body.request_id,
                    expected_record_version=body.expected_record_version,
                    action=body.action,
                    rationale=body.rationale,
                ),
            )
        except CaseError as error:
            decisions.rejected(principal, case_id, body, error.code)
            raise
        except Exception:
            decisions.rejected(principal, case_id, body, "decision_unavailable")
            raise
        if not replay:
            decisions.staged(principal, case_id, body)
        return result

    if static_directory:
        directory = Path(static_directory)
        if not (directory / "index.html").is_file():
            raise RuntimeError("The examiner UI build is missing")
        app.mount("/", StaticFiles(directory=directory, html=True), name="examiner-ui")
    return app
