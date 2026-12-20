import json
from contextlib import ExitStack
from datetime import timedelta
from uuid import UUID

from azure.core.exceptions import AzureError, ResourceExistsError
from azure.identity import DefaultAzureCredential
from azure.servicebus import AutoLockRenewer, ServiceBusClient, ServiceBusMessage
from azure.storage.blob import BlobServiceClient, ContentSettings

from filewize.config import Settings
from filewize.contracts import DocumentType
from filewize.errors import CaseError
from filewize.expiry import bounded_ttl


class AzureExchange:
    """Only the local backend opens network connections; no inbound localhost callback."""

    def __init__(self, settings: Settings, *, examiner: bool = False):
        if not settings.messaging_configured:
            raise CaseError("messaging_not_configured", 503)
        self.settings = settings
        self.examiner = examiner
        if examiner and not settings.examiner_queue:
            raise CaseError("examiner_exchange_not_configured", 503)

    def __enter__(self):
        with ExitStack() as stack:
            self.credential = stack.enter_context(
                DefaultAzureCredential(exclude_interactive_browser_credential=True)
            )
            self.client = stack.enter_context(
                ServiceBusClient(
                    self.settings.servicebus_namespace,
                    self.credential,
                    retry_total=2,
                    logging_enable=False,
                )
            )
            self.renewer = AutoLockRenewer(max_lock_renewal_duration=60)
            stack.callback(self.renewer.close)
            self.sender = self.client.get_queue_sender(self.settings.command_queue)
            stack.callback(self.sender.close)
            # Authenticate/open outside the five-second empty-queue poll deadline.
            self.receiver = stack.enter_context(
                self.client.get_queue_receiver(
                    self.settings.examiner_queue if self.examiner else self.settings.result_queue,
                    max_wait_time=5,
                    prefetch_count=0,
                    auto_lock_renewer=self.renewer,
                )
            )
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *_args):
        self.stack.close()

    def send(self, payload: dict, ttl: timedelta):
        self.sender.send_messages(
            ServiceBusMessage(
                json.dumps(payload, separators=(",", ":")),
                message_id=payload["message_id"],
                correlation_id=payload["correlation_id"],
                content_type="application/json",
                subject=payload["kind"],
                time_to_live=bounded_ttl(ttl),
            ),
            timeout=10,
        )

    def receive(self):
        return self.receiver.receive_messages(max_message_count=10, max_wait_time=5)

    def complete(self, message):
        self.receiver.complete_message(message)

    def abandon(self, message):
        self.receiver.abandon_message(message)

    def reject(self, message, code: str):
        self.receiver.dead_letter_message(message, reason=code)


class BlobQuarantine:
    """Store synthetic specimens only; upload is never a clean-evidence assertion."""

    def __init__(self, settings: Settings):
        if not settings.blob_account_url or not settings.quarantine_container:
            raise CaseError("evidence_storage_not_configured", 503)
        self.settings = settings

    def upload_specimen(self, case_id: UUID, evidence_id: UUID, content: bytes) -> UUID:
        if not content.startswith(b"%PDF-") or len(content) > 10 * 1024 * 1024:
            raise CaseError("invalid_pdf_specimen", 422)
        with (
            DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
            BlobServiceClient(
                self.settings.blob_account_url,
                credential=credential,
                logging_enable=False,
            ) as client,
        ):
            blob = client.get_blob_client(
                self.settings.quarantine_container, f"{case_id}/{evidence_id}.pdf"
            )
            blob.upload_blob(
                content,
                overwrite=False,
                metadata={"classification": "synthetic", "scan_status": "pending"},
                content_settings=ContentSettings(content_type="application/pdf"),
                connection_timeout=5,
                read_timeout=10,
            )
        return evidence_id

    def upload_document(
        self,
        taxpayer_id: UUID,
        document_id: UUID,
        kind: DocumentType,
        content: bytes,
        content_type: str,
        digest: str,
    ):
        from filewize.documents import validate_content

        validate_content(content, content_type)
        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            content_type
        ]
        metadata = {
            "classification": "synthetic",
            "scan_status": "not_scanned",
            "document_type": kind.value,
            "sha256": digest,
        }
        try:
            with (
                DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
                BlobServiceClient(
                    self.settings.blob_account_url,
                    credential=credential,
                    logging_enable=False,
                    retry_total=1,
                ) as client,
            ):
                container = client.get_container_client(self.settings.quarantine_container)
                if container.get_container_properties(
                    connection_timeout=5, read_timeout=10
                ).public_access:
                    raise CaseError("evidence_quarantine_not_private", 503)
                blob = container.get_blob_client(f"uploads/{taxpayer_id}/{document_id}.{extension}")
                try:
                    blob.upload_blob(
                        content,
                        overwrite=False,
                        metadata=metadata,
                        content_settings=ContentSettings(
                            content_type=content_type, content_disposition="attachment"
                        ),
                        connection_timeout=5,
                        read_timeout=10,
                    )
                except ResourceExistsError:
                    properties = blob.get_blob_properties(connection_timeout=5, read_timeout=10)
                    if properties.metadata != metadata or properties.size != len(content):
                        raise CaseError("document_key_reused") from None
        except AzureError:
            raise CaseError("evidence_storage_unavailable", 503) from None

    def read_document(self, row) -> bytes:
        import hashlib

        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[
            row["content_type"]
        ]
        try:
            with (
                DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
                BlobServiceClient(
                    self.settings.blob_account_url,
                    credential=credential,
                    logging_enable=False,
                    retry_total=1,
                ) as client,
            ):
                container = client.get_container_client(self.settings.quarantine_container)
                if container.get_container_properties(
                    connection_timeout=5, read_timeout=10
                ).public_access:
                    raise CaseError("evidence_quarantine_not_private", 503)
                blob = container.get_blob_client(
                    f"uploads/{row['taxpayer_id']}/{row['document_id']}.{extension}"
                )
                content = blob.download_blob(
                    offset=0,
                    length=row["size_bytes"] + 1,
                    connection_timeout=5,
                    read_timeout=15,
                ).readall()
                if (
                    len(content) != row["size_bytes"]
                    or hashlib.sha256(content).hexdigest() != row["content_sha256"]
                ):
                    raise CaseError("document_integrity_failed", 422)
                return content
        except AzureError:
            raise CaseError("evidence_storage_unavailable", 503) from None
