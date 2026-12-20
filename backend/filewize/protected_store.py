import hashlib
import json
from contextlib import contextmanager
from uuid import UUID

from azure.core.exceptions import ResourceExistsError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, ContentSettings

from filewize.config import Settings
from filewize.errors import CaseError

CONTAINERS = {
    "snapshot": "snapshots",
    "assessment": "assessments",
    "policy": "policies",
    "receipt": "receipts",
    "authorization": "authorizations",
    "command": "commands",
    "examiner_submission": "examiner-submissions",
    "supervisor_snapshot": "examiner-submissions",
    "id_extraction": "id-extractions",
}


def canonical_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value: dict) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


class ProtectedStore:
    def __init__(self, client: BlobServiceClient, container_prefix: str = ""):
        self.client = client
        self.container_prefix = container_prefix

    def blob(self, kind: str, reference: UUID):
        return self.client.get_blob_client(
            f"{self.container_prefix}{CONTAINERS[kind]}", f"{reference}.json"
        )

    def put(self, kind: str, reference: UUID, value: dict) -> str:
        if self.create_once(kind, reference, value) != value:
            raise CaseError("immutable_artifact_conflict")
        return digest(value)

    def create_once(self, kind: str, reference: UUID, value: dict) -> dict:
        body = canonical_bytes(value)
        if len(body) > 65536:
            raise CaseError("protected_artifact_too_large")
        blob = self.blob(kind, reference)
        try:
            blob.upload_blob(
                body,
                overwrite=False,
                metadata={"classification": "synthetic"},
                content_settings=ContentSettings(content_type="application/json"),
                connection_timeout=5,
                read_timeout=10,
            )
        except ResourceExistsError:
            return self.get(kind, reference)
        return value

    def get(self, kind: str, reference: UUID) -> dict:
        content = (
            self.blob(kind, reference)
            .download_blob(connection_timeout=5, read_timeout=10)
            .readall()
        )
        if len(content) > 65536:
            raise CaseError("protected_artifact_too_large")
        return json.loads(content)


@contextmanager
def protected_store(settings: Settings):
    if not settings.exchange_account_url:
        raise CaseError("protected_exchange_not_configured", 503)
    with (
        DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
        BlobServiceClient(
            settings.exchange_account_url,
            credential=credential,
            logging_enable=False,
        ) as client,
    ):
        yield ProtectedStore(client, settings.protected_container_prefix)
