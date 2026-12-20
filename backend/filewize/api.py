import logging
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from azure.core.exceptions import AzureError, ResourceNotFoundError
from fastapi import Depends, FastAPI, Header, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from psycopg import OperationalError
from psycopg.errors import UndefinedTable
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from filewize.auth import EntraAuthentication, Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.cases import Cases, audit
from filewize.config import Settings
from filewize.contracts import (
    AgentDispatchReference,
    AgentDispatchRequest,
    CaseState,
    DocumentReview,
    DocumentReviewRequest,
    DocumentType,
    ErrorResponse,
    ExaminerCase,
    FilingSubmission,
    Pa40Signature,
    Pa40SignatureRequest,
    SubmittedClaim,
    TaxpayerCase,
    UploadedDocument,
)
from filewize.db import Database
from filewize.document_reviews import DocumentReviews
from filewize.documents import CONTENT_SIGNATURES, MAX_DOCUMENT_BYTES, Documents
from filewize.errors import CaseError
from filewize.id_extraction import (
    DocumentIntelligenceIdAnalyzer,
    IdExtractionResult,
    expected_identity_from_filing,
    extract_id_document,
    result_id_for,
)
from filewize.pa40_signatures import Pa40Signatures
from filewize.protected_store import protected_store

logger = logging.getLogger("filewize")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(
        title="Filewize synthetic case API",
        version="1.0.0",
        responses={
            status: {"model": ErrorResponse} for status in [401, 403, 404, 409, 413, 422, 503]
        },
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.portal_origin],
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )
    database = Database(settings)
    from filewize.face_drafts import FaceDraft, TaxpayerFaceDrafts, build_face_drafts

    face_drafts_service = build_face_drafts(database)
    cases = Cases(database, face_drafts_service)
    documents = Documents(database)
    authentication = EntraAuthentication(settings)
    app.state.authentication = authentication
    app.state.database = database
    authorized = Annotated[Principal, Depends(authentication)]

    @app.exception_handler(CaseError)
    async def case_error(_request, exc: CaseError):
        logger.warning("case_request_rejected code=%s", exc.code)
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return JSONResponse({"error": {"code": exc.code}}, status_code=exc.status, headers=headers)

    @app.exception_handler(OperationalError)
    async def database_error(_request, _exc):
        logger.error("database_unavailable")
        return JSONResponse({"error": {"code": "database_unavailable"}}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        # FastAPI's default detail can echo submitted values, including unexpected sensitive fields.
        return JSONResponse({"error": {"code": "invalid_request"}}, status_code=422)

    @app.get("/health/live")
    def live():
        return {"status": "alive", "synthetic_only": True}

    @app.get("/health/ready")
    def ready(response: Response):
        db_status = "not_configured"
        if settings.database_configured:
            try:
                with database.transaction() as connection:
                    db_status = database.migration_status(connection)
            except (OperationalError, CaseError):
                logger.error("database_unavailable")
                db_status = "unavailable"
            except UndefinedTable:
                logger.error("database_schema_not_initialized")
                db_status = "migration_pending"
        response.status_code = 200 if db_status == "ready" and settings.identity_configured else 503
        return {
            "database": db_status,
            "identity": "configured_unverified"
            if settings.identity_configured
            else "not_configured",
            "messaging": "configured_unverified"
            if settings.messaging_configured
            else "not_configured",
            "evidence": (
                "configured_unverified"
                if settings.blob_account_url and settings.quarantine_container
                else "not_configured"
            ),
            "document_analysis": (
                "configured_unverified"
                if settings.document_intelligence_endpoint
                else "not_configured"
            ),
            "agents": "deployment_pending",
            "revenue_execution": "not_implemented",
        }

    @app.post("/api/v1/cases", response_model=TaxpayerCase, status_code=201)
    def submit(
        filing: FilingSubmission,
        response: Response,
        principal: authorized,
        idempotency_key: Annotated[UUID, Header()],
    ):
        result, created = cases.submit(principal, filing, idempotency_key)
        if not created:
            response.status_code = 200
        return result

    @app.post(
        "/api/v1/documents/{kind}",
        response_model=UploadedDocument,
        status_code=201,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    media: {"schema": {"type": "string", "format": "binary"}}
                    for media in CONTENT_SIGNATURES
                },
            }
        },
    )
    async def upload_document(
        kind: DocumentType,
        request: Request,
        response: Response,
        principal: authorized,
        idempotency_key: Annotated[UUID, Header()],
    ):
        if "Taxpayer" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type not in CONTENT_SIGNATURES:
            raise CaseError("document_format_invalid", 422)
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_DOCUMENT_BYTES:
                raise CaseError("document_size_invalid", 413)
            content.extend(chunk)
        result, created = await run_in_threadpool(
            documents.upload, principal, kind, idempotency_key, bytes(content), content_type
        )
        if not created:
            response.status_code = 200
        response.headers["Cache-Control"] = "no-store"
        return result

    @app.get("/api/v1/cases", response_model=list[TaxpayerCase])
    def list_cases(principal: authorized):
        return cases.list_taxpayer(principal)

    @app.post("/api/v1/document-reviews", response_model=DocumentReview)
    def review_documents(
        request: DocumentReviewRequest,
        response: Response,
        principal: authorized,
        idempotency_key: Annotated[UUID, Header()],
    ):
        response.headers["Cache-Control"] = "no-store"
        return DocumentReviews(database).analyze(
            principal,
            request.documents,
            idempotency_key,
            tax_year=request.tax_year,
            correction=request.correction,
        )

    @app.post("/api/v1/document-reviews/{review_id}/signature", response_model=Pa40Signature)
    def sign_pa40(
        review_id: UUID, request: Pa40SignatureRequest, response: Response, principal: authorized
    ):
        response.headers["Cache-Control"] = "no-store"
        return Pa40Signatures(database).sign(principal, review_id, request)

    @app.get("/api/v1/cases/{case_id}", response_model=TaxpayerCase)
    def get_case(case_id: UUID, principal: authorized):
        return cases.get(principal, case_id)

    @app.get("/api/v1/cases/{case_id}/submission", response_model=SubmittedClaim)
    def submitted_claim(case_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return cases.submission(principal, case_id)

    @app.get(
        "/api/v1/cases/{case_id}/documents/{document_id}",
        response_class=Response,
        responses={
            200: {
                "content": {
                    media: {"schema": {"type": "string", "format": "binary"}}
                    for media in CONTENT_SIGNATURES
                },
                "description": "Owned submitted document; attachment only, not malware-scanned.",
            }
        },
    )
    def download_document(case_id: UUID, document_id: UUID, principal: authorized):
        document, content = documents.download(principal, case_id, document_id)
        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            document.content_type
        ]
        return Response(
            content,
            media_type=document.content_type,
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{document.document_type.value}-'
                    f'{document_id}.{extension}"'
                ),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )

    @app.post(
        "/api/v1/cases/{case_id}/documents/{document_id}/extraction",
        response_model=IdExtractionResult,
    )
    def extract_case_document(case_id: UUID, document_id: UUID, principal: authorized):
        if "Examiner" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        if not settings.document_intelligence_endpoint:
            raise CaseError("document_analysis_not_configured", 503)
        if not settings.exchange_account_url:
            raise CaseError("protected_exchange_not_configured", 503)

        examiner_case = cases.get(principal, case_id, examiner=True)
        allowed_states = {
            CaseState.SUBMITTED,
            CaseState.ASSESSING,
            CaseState.AWAITING_TAXPAYER,
            CaseState.NEEDS_EXAMINER,
        }
        if examiner_case.state not in allowed_states:
            raise CaseError("extraction_state_not_permitted")

        with database.transaction() as connection:
            row = connection.execute(
                "SELECT c.case_id,c.record_version,c.inputs,c.filing,d.* "
                "FROM cases c JOIN uploaded_documents d ON c.case_id = d.case_id "
                "WHERE c.case_id = %s AND c.examiner_id = %s AND d.document_id = %s",
                (case_id, principal.subject, document_id),
            ).fetchone()
            if row is None:
                raise CaseError("document_not_found", 404)
            if row["document_type"] != DocumentType.DRIVER_LICENSE:
                raise CaseError("document_type_not_supported", 422)
            expected = expected_identity_from_filing(row["filing"])
            case_input_version = f"record-version:{row['record_version']}"
            expected_result_id = result_id_for(
                case_id,
                document_id,
                row["content_sha256"],
                case_input_version,
                row["content_sha256"] in settings.specimen_waiver_digests,
            )
            with protected_store(settings) as store:
                try:
                    stored = store.get("id_extraction", expected_result_id)
                    result = IdExtractionResult.model_validate(stored)
                except ResourceNotFoundError:
                    content = BlobQuarantine(settings).read_document(row)
                    result, _ = extract_id_document(
                        content=content,
                        content_type=row["content_type"],
                        document_id=document_id,
                        case_id=case_id,
                        analyzer=DocumentIntelligenceIdAnalyzer(
                            settings.document_intelligence_endpoint
                        ),
                        expected=expected,
                        case_input_version=case_input_version,
                        specimen_waiver_sha256=settings.specimen_waiver_digests,
                    )
                    store.put("id_extraction", result.result_id, result.model_dump(mode="json"))
                except ValidationError:
                    raise CaseError("protected_artifact_invalid", 503) from None
                except AzureError:
                    raise CaseError("protected_exchange_unavailable", 503) from None
            from filewize.release_store import ReleaseStore

            # Pointer bound to the evidence version, so later record-version bumps keep it
            # reachable for release evaluation while new evidence makes it stale.
            ReleaseStore(database).record_extraction(
                case_id, row["inputs"]["evidence"], document_id, result.result_id
            )
            audit(
                connection,
                case_id,
                row["record_version"],
                "document.extraction_completed",
                principal.subject,
                datetime.now(UTC),
                actor_kind="examiner",
            )
            return result

    @app.get("/api/v1/examiner/cases/{case_id}", response_model=ExaminerCase)
    def examiner_case(case_id: UUID, principal: authorized):
        return cases.get(principal, case_id, examiner=True)

    from filewize.agent_delivery import AgentDelivery
    from filewize.delivery_contracts import AgentWorkList

    @app.get(
        "/api/v1/examiner/cases/{case_id}/agent-work",
        response_model=AgentWorkList,
    )
    def agent_work(case_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return AgentDelivery(database).list_for(principal, case_id)

    @app.post(
        "/api/v1/examiner/cases/{case_id}/agent-dispatches",
        response_model=AgentDispatchReference,
        status_code=201,
    )
    def issue_agent_dispatch(
        case_id: UUID,
        request: AgentDispatchRequest,
        principal: authorized,
        idempotency_key: Annotated[UUID, Header()],
    ):
        cases.get(principal, case_id, examiner=True)
        if (
            not settings.agent_operations_owner
            or not settings.tenant_id
            or request.agent_role not in settings.agent_workloads
        ):
            raise CaseError("agent_admission_not_configured", 503)
        try:
            from filewize_agents.contracts import Role

            from filewize.agent_authority import AgentAuthority
            from filewize.agent_exchange import AuthorityProcessor
            from filewize.release_facts import build_release_service
        except ModuleNotFoundError as error:
            if error.name != "filewize_agents":
                raise
            raise CaseError("agent_contracts_unavailable", 503) from None
        processor = AuthorityProcessor(
            AgentAuthority(
                database,
                workloads={
                    Role(role.value): identity
                    for role, identity in settings.agent_workloads.items()
                },
                operations_owner=settings.agent_operations_owner,
                release_service_factory=build_release_service,
            )
        )
        dispatch = processor.issue_for_examiner(
            principal,
            case_id,
            Role(request.agent_role.value),
            request.expected_record_version,
            idempotency_key,
        )
        return AgentDispatchReference(
            invocation_id=dispatch.invocation_id, dispatch_id=dispatch.dispatch_id
        )

    from filewize.help_chat import ChatReply, ChatRequest, HelpChat

    @app.post("/api/v1/help/chat", response_model=ChatReply)
    def help_chat(request: ChatRequest, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return HelpChat(settings, cases).ask(principal, request.message.strip())

    from filewize.return_challenge import ReturnChallengeResult
    from filewize.taxpayer_challenges import (
        ChallengeToken,
        IssuedReturnChallenge,
        build_taxpayer_challenges,
    )

    challenges = build_taxpayer_challenges(database)
    app.state.challenges = challenges
    challenge_path = "/api/v1/cases/{case_id}/return-challenges"

    @app.post(challenge_path, response_model=IssuedReturnChallenge, status_code=201)
    def issue_return_challenge(
        case_id: UUID,
        principal: authorized,
        response: Response,
        idempotency_key: Annotated[UUID, Header()],
    ):
        response.headers["Cache-Control"] = "no-store"
        return challenges.issue(principal, case_id, idempotency_key)

    @app.post(challenge_path + "/{challenge_id}/verification", response_model=ReturnChallengeResult)
    def verify_return_challenge(
        case_id: UUID,
        challenge_id: UUID,
        request: ChallengeToken,
        principal: authorized,
        response: Response,
    ):
        response.headers["Cache-Control"] = "no-store"
        return challenges.verify(principal, case_id, challenge_id, request.token)

    @app.get(challenge_path + "/latest", response_model=ReturnChallengeResult)
    def latest_return_challenge(case_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return challenges.latest(principal, case_id)

    @app.get(challenge_path + "/{challenge_id}", response_model=ReturnChallengeResult)
    def return_challenge_status(
        case_id: UUID, challenge_id: UUID, principal: authorized, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return challenges.status(principal, case_id, challenge_id)

    @app.post(challenge_path + "/{challenge_id}/assisted", response_model=ReturnChallengeResult)
    def request_assisted_verification(
        case_id: UUID, challenge_id: UUID, principal: authorized, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return challenges.request_assisted(principal, case_id, challenge_id)

    from filewize.taxpayer_face import (
        TRANSACTION_REF_PATTERN,
        BiometricConsent,
        FaceLivenessAvailability,
        FaceLivenessSession,
        FaceLivenessStatus,
        build_taxpayer_face,
    )

    face = build_taxpayer_face(database)
    app.state.face = face
    face_path = "/api/v1/cases/{case_id}/face-liveness"

    @app.get("/api/v1/face-liveness/availability", response_model=FaceLivenessAvailability)
    def face_liveness_availability(principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return face.availability(principal)

    @app.post(face_path + "/consent", status_code=204)
    def record_face_consent(
        case_id: UUID, request: BiometricConsent, principal: authorized, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        face.consent(principal, case_id, request)

    @app.post(face_path, response_model=FaceLivenessSession, status_code=201)
    def start_face_liveness(case_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return face.start(principal, case_id)

    @app.get(face_path + "/{transaction_ref}", response_model=FaceLivenessStatus)
    def face_liveness_status(
        case_id: UUID,
        transaction_ref: Annotated[str, Path(pattern=TRANSACTION_REF_PATTERN)],
        principal: authorized,
        response: Response,
    ):
        response.headers["Cache-Control"] = "no-store"
        return face.status(principal, case_id, transaction_ref)

    face_drafts = TaxpayerFaceDrafts(face_drafts_service)
    draft_path = "/api/v1/face-drafts"

    @app.post(draft_path, response_model=FaceDraft, status_code=201)
    def create_face_draft(request: BiometricConsent, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return face_drafts.create(principal, request)

    @app.post(
        draft_path + "/{draft_id}/sessions", response_model=FaceLivenessSession, status_code=201
    )
    def start_face_draft(draft_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return face_drafts.start(principal, draft_id)

    @app.get(
        draft_path + "/{draft_id}/sessions/{transaction_ref}", response_model=FaceLivenessStatus
    )
    def face_draft_status(
        draft_id: UUID,
        transaction_ref: Annotated[str, Path(pattern=TRANSACTION_REF_PATTERN)],
        principal: authorized,
        response: Response,
    ):
        response.headers["Cache-Control"] = "no-store"
        return face_drafts.status(principal, draft_id, transaction_ref)

    from filewize.representatives import (
        IssuedAuthorization,
        RepresentativeRequest,
        RepresentativeStatus,
        build_taxpayer_representatives,
    )

    representatives = build_taxpayer_representatives(database)
    app.state.representatives = representatives

    @app.post(
        "/api/v1/representative-authorizations",
        response_model=IssuedAuthorization,
        status_code=201,
    )
    def issue_representative_authorization(principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return representatives.issue(principal)

    @app.post("/api/v1/cases/{case_id}/representative", response_model=RepresentativeStatus)
    def record_representative(
        case_id: UUID, request: RepresentativeRequest, principal: authorized, response: Response
    ):
        response.headers["Cache-Control"] = "no-store"
        return representatives.record(principal, case_id, request)

    @app.get("/api/v1/cases/{case_id}/representative", response_model=RepresentativeStatus)
    def representative_status(case_id: UUID, principal: authorized, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return representatives.status(principal, case_id)

    return app


app = create_app()
