from contextlib import contextmanager
from datetime import UTC, datetime

from azure.data.tables import TableServiceClient
from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from azure.storage.blob import BlobServiceClient

from filewize.cloud.tables import QueueProjection
from filewize.config import Settings
from filewize.errors import CaseError
from filewize.expiry import bounded_ttl
from filewize.protected_store import ProtectedStore


class CloudRuntime:
    def __init__(self, settings, store, projection, sender):
        self.settings = settings
        self.store = store
        self.projection = projection
        self.sender = sender

    def send(self, message):
        now = datetime.now(UTC)
        if message.expires_at <= now:
            raise CaseError("outbound_message_expired")
        self.sender.send_messages(
            ServiceBusMessage(
                message.model_dump_json(),
                message_id=str(message.message_id),
                correlation_id=str(message.correlation_id),
                subject=message.kind,
                content_type="application/json",
                time_to_live=bounded_ttl(message.expires_at - now),
            ),
            timeout=10,
        )

    def publish(self, command, message, target_state=None):
        self.store.put(
            "command",
            message.message_id,
            {
                "command": command.model_dump(mode="json"),
                "message": message.model_dump(mode="json"),
                "target_state": target_state,
            },
        )
        self.send(message)


@contextmanager
def cloud_runtime(settings: Settings | None = None):
    settings = settings or Settings()
    if not (
        settings.messaging_configured
        and settings.exchange_account_url
        and settings.table_account_url
    ):
        raise CaseError("cloud_runtime_not_configured", 503)
    with (
        DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
        BlobServiceClient(
            settings.exchange_account_url,
            credential=credential,
            logging_enable=False,
        ) as blobs,
        TableServiceClient(
            settings.table_account_url,
            credential=credential,
            logging_enable=False,
        ) as tables,
        ServiceBusClient(
            settings.servicebus_namespace,
            credential=credential,
            logging_enable=False,
        ) as bus,
        bus.get_queue_sender(settings.result_queue) as sender,
    ):
        yield CloudRuntime(
            settings,
            ProtectedStore(blobs, settings.protected_container_prefix),
            QueueProjection(tables.get_table_client(settings.table_name("CaseQueue"))),
            sender,
        )
