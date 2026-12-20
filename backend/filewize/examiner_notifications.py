import logging
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from azure.core.exceptions import AzureError
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field

from filewize.contracts import (
    ClaimInformation,
    Contract,
    TaxpayerCase,
    UploadedDocument,
)
from filewize.errors import CaseError
from filewize.protected_store import digest

logger = logging.getLogger("filewize.examiner_notifications")


class SubmissionDocument(UploadedDocument):
    taxpayer_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ExaminerSubmission(Contract):
    case: TaxpayerCase
    examiner_id: UUID
    confirmed_information: ClaimInformation | None
    requested_refund_cents: int
    documents: list[SubmissionDocument]
    notify: bool = True


class ClaimNotificationEvent(Contract):
    kind: Literal["examiner.claim-submitted.v1"] = "examiner.claim-submitted.v1"
    event_id: UUID
    case_id: UUID
    examiner_id: UUID
    created_at: AwareDatetime
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def stage_submission(connection, row, command, now: datetime, *, notify=True):
    from filewize.cases import safe_projection

    documents = connection.execute(
        "SELECT * FROM uploaded_documents WHERE case_id=%s ORDER BY uploaded_at,document_id",
        (row["case_id"],),
    ).fetchall()
    artifact = ExaminerSubmission(
        case=safe_projection({**row, "published_at": None, "expires_at": command.expires_at}, now),
        examiner_id=row["examiner_id"],
        confirmed_information=row["filing"].get("confirmed_information"),
        requested_refund_cents=row["filing"]["requested_refund_cents"],
        documents=[
            SubmissionDocument(
                **{
                    name: document[name]
                    for name in (
                        "document_id",
                        "document_type",
                        "content_type",
                        "size_bytes",
                        "taxpayer_id",
                        "content_sha256",
                    )
                }
            )
            for document in documents
        ],
        notify=notify,
    )
    connection.execute(
        "INSERT INTO examiner_submission_outbox "
        "(event_id,case_id,examiner_id,artifact,created_at) VALUES (%s,%s,%s,%s,%s)",
        (
            uuid5(row["case_id"], "examiner-submission"),
            row["case_id"],
            row["examiner_id"],
            Jsonb(artifact.model_dump(mode="json")),
            row["created_at"],
        ),
    )


def publish_once(database, store, sender):
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM examiner_submission_outbox WHERE published_at IS NULL "
            "ORDER BY created_at,event_id LIMIT 1 FOR UPDATE SKIP LOCKED"
        ).fetchone()
        if row is None:
            return "idle"
        connection.execute(
            "UPDATE examiner_submission_outbox SET attempts=attempts+1 WHERE event_id=%s",
            (row["event_id"],),
        )
        try:
            store.put("examiner_submission", row["event_id"], row["artifact"])
            event = ClaimNotificationEvent(
                event_id=row["event_id"],
                case_id=row["case_id"],
                examiner_id=row["examiner_id"],
                created_at=row["created_at"],
                sha256=digest(row["artifact"]),
            )
            sender(event)
        except (AzureError, CaseError) as error:
            code = (
                error.code if isinstance(error, CaseError) else "notification_transport_unavailable"
            )
            connection.execute(
                "UPDATE examiner_submission_outbox SET last_error=%s WHERE event_id=%s",
                (code, row["event_id"]),
            )
            logger.warning("examiner_notification_pending code=%s", code)
            return "pending"
        connection.execute(
            "UPDATE examiner_submission_outbox SET published_at=now(),last_error=NULL "
            "WHERE event_id=%s",
            (row["event_id"],),
        )
        return "published"
