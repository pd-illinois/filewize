import logging
from datetime import UTC, datetime

from azure.core.exceptions import AzureError
from azure.servicebus.amqp import AmqpMessageBodyType
from psycopg import OperationalError
from pydantic import TypeAdapter, ValidationError

from filewize.cases import Cases
from filewize.contracts import (
    AgentReport,
    HumanDecisionRequest,
    Inbound,
    ProgressResult,
)
from filewize.db import Database
from filewize.errors import CaseError
from filewize.hybrid import HybridLedger
from filewize.protected_store import protected_store

logger = logging.getLogger("filewize")
inbound_contract = TypeAdapter(Inbound)


def relay_once(database: Database, transport) -> str:
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM outbox WHERE published_at IS NULL AND expired_at IS NULL "
            "ORDER BY expires_at, message_id LIMIT 1 FOR UPDATE SKIP LOCKED"
        ).fetchone()
        if row is None:
            return "idle"
        now = datetime.now(UTC)
        if row["expires_at"] <= now:
            connection.execute(
                "UPDATE outbox SET expired_at = %s, last_error = 'dispatch_expired' "
                "WHERE message_id = %s",
                (now, row["message_id"]),
            )
            logger.warning("outbox_expired message_id=%s", row["message_id"])
            return "expired"
        connection.execute(
            "UPDATE outbox SET attempts = attempts + 1 WHERE message_id = %s",
            (row["message_id"],),
        )
        try:
            transport.send(row["payload"], row["expires_at"] - now)
        except AzureError:
            connection.execute(
                "UPDATE outbox SET last_error = 'transport_unavailable' WHERE message_id = %s",
                (row["message_id"],),
            )
            logger.warning(
                "outbox_pending message_id=%s code=transport_unavailable", row["message_id"]
            )
            return "pending"
        connection.execute(
            "UPDATE outbox SET published_at = %s, last_error = NULL WHERE message_id = %s",
            (now, row["message_id"]),
        )
    return "published"


def consume_once(database: Database, transport, *, store=None, channel="workflow") -> int:
    completed = 0
    for message in transport.receive():
        try:
            if message.body_type != AmqpMessageBodyType.DATA:
                raise CaseError("invalid_message_body_type")
            chunks = []
            size = 0
            for chunk in message.body:
                if not isinstance(chunk, bytes):
                    raise CaseError("invalid_message_body")
                size += len(chunk)
                if size > 65536:
                    raise CaseError("message_too_large")
                chunks.append(chunk)
            body = b"".join(chunks)
            result = (
                HumanDecisionRequest.model_validate_json(body)
                if channel == "examiner"
                else inbound_contract.validate_json(body)
            )
            if str(message.message_id) != str(result.message_id):
                raise CaseError("transport_message_id_mismatch")
            if str(message.correlation_id) != str(result.correlation_id):
                raise CaseError("transport_correlation_mismatch")
            if result.created_at > datetime.now(UTC):
                raise CaseError("result_not_yet_valid", 503)
            if channel == "examiner":
                HybridLedger(database, None).examiner_decision(result)
            elif isinstance(result, ProgressResult | AgentReport):
                Cases(database).accept_result(result)
            elif store is not None:
                HybridLedger(database, store).accept(result)
            else:
                with protected_store(database.settings) as artifacts:
                    HybridLedger(database, artifacts).accept(result)
        except (ValidationError, CaseError) as exc:
            code = exc.code if isinstance(exc, CaseError) else "invalid_contract"
            if isinstance(exc, CaseError) and exc.status == 503:
                logger.warning("result_pending code=%s", code)
                transport.abandon(message)
            else:
                logger.warning("result_rejected code=%s", code)
                transport.reject(message, code)
        except (OperationalError, AzureError):
            logger.error("result_pending code=dependency_unavailable")
            transport.abandon(message)
        else:
            # A crash here is safe: the committed inbox will deduplicate redelivery.
            transport.complete(message)
            completed += 1
    return completed
