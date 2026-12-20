from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import filewize.cases as cases
import filewize.exchange as exchange
from azure.core.exceptions import AzureError
from azure.servicebus.amqp import AmqpMessageBodyType
from filewize.cases import Cases
from filewize.exchange import consume_once, relay_once
from test_cases import progress, submitted


class TestTransport:
    __test__ = False

    def __init__(self, *, fail=False, messages=()):
        self.fail = fail
        self.sent = []
        self.messages = messages
        self.completed = []
        self.rejected = []
        self.abandoned = []

    def send(self, payload, _ttl):
        self.sent.append(payload)
        if self.fail:
            raise AzureError("injected outage after possible broker acceptance")

    def receive(self):
        return self.messages

    def complete(self, message):
        self.completed.append(message)

    def reject(self, message, code):
        self.rejected.append(code)

    def abandon(self, message):
        self.abandoned.append(message)


def message(result):
    return SimpleNamespace(
        body=[result.model_dump_json().encode()],
        message_id=str(result.message_id),
        correlation_id=str(result.correlation_id),
        body_type=AmqpMessageBodyType.DATA,
    )


def test_transport_outage_and_uncertain_send_retry_keep_same_message_id(database, principal):
    case, _ = submitted(database, principal)
    transport = TestTransport(fail=True)
    assert relay_once(database, transport) == "pending"
    assert Cases(database).get(principal, case.case_id).delivery == "pending"
    transport.fail = False
    assert relay_once(database, transport) == "published"
    assert transport.sent[0]["message_id"] == transport.sent[1]["message_id"]
    assert Cases(database).get(principal, case.case_id).state == "Submitted"
    assert Cases(database).get(principal, case.case_id).delivery == "published"
    assert relay_once(database, transport) == "idle"


def test_expired_dispatch_is_visible_and_never_sent(database, principal):
    case, command = submitted(database, principal)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE outbox SET expires_at = %s WHERE message_id = %s",
            (datetime.now(UTC) - timedelta(seconds=1), command.message_id),
        )
    transport = TestTransport()
    assert relay_once(database, transport) == "expired"
    assert transport.sent == []
    current = Cases(database).get(principal, case.case_id)
    assert current.delivery == "expired"
    assert "recovery" in current.next_step


def test_published_work_without_timely_results_has_visible_recovery_state(database, principal):
    case, command = submitted(database, principal)
    transport = TestTransport()
    assert relay_once(database, transport) == "published"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE outbox SET expires_at = %s WHERE message_id = %s",
            (datetime.now(UTC) - timedelta(seconds=1), command.message_id),
        )
    current = Cases(database).get(principal, case.case_id)
    assert current.state == "Submitted" and current.delivery == "expired"
    assert "recovery" in current.next_step


def test_inbound_duplicate_after_lost_broker_completion_is_safe(database, principal):
    case, command = submitted(database, principal)
    result = progress(command)
    transport = TestTransport(messages=[message(result), message(result)])
    assert consume_once(database, transport) == 2
    assert len(transport.completed) == 2
    assert Cases(database).get(principal, case.case_id).record_version == 2


def test_future_message_waits_for_local_clock_without_deadletter_or_duplicate_effect(
    database, principal, monkeypatch
):
    case, command = submitted(database, principal)
    result = progress(command, created_at=command.created_at + timedelta(seconds=3))

    class Clock:
        current = result.created_at - timedelta(seconds=1)

        @classmethod
        def now(cls, _tz):
            return cls.current

    monkeypatch.setattr(cases, "datetime", Clock)
    monkeypatch.setattr(exchange, "datetime", Clock)
    transport = TestTransport(messages=[message(result)])
    assert consume_once(database, transport) == 0
    assert len(transport.abandoned) == 1
    assert not transport.rejected and not transport.completed
    assert Cases(database).get(principal, case.case_id).record_version == 1

    Clock.current = result.created_at + timedelta(seconds=1)
    assert consume_once(database, transport) == 1
    assert consume_once(database, transport) == 1
    assert Cases(database).get(principal, case.case_id).record_version == 2
    assert len(transport.completed) == 2


def test_bad_contract_and_changed_transport_identity_deadletter(database, principal):
    _, command = submitted(database, principal)
    invalid = SimpleNamespace(
        body=[b'{"kind":"refund.pay.v1"}'],
        message_id="invalid",
        body_type=AmqpMessageBodyType.DATA,
    )
    forged = message(progress(command))
    forged.message_id = "different"
    oversized = SimpleNamespace(
        body=[b"x" * 65537],
        message_id="large",
        body_type=AmqpMessageBodyType.DATA,
    )
    transport = TestTransport(messages=[invalid, forged, oversized])
    assert consume_once(database, transport) == 0
    assert transport.rejected == [
        "invalid_contract",
        "transport_message_id_mismatch",
        "message_too_large",
    ]


def test_non_data_body_and_mismatched_correlation_are_rejected(database, principal):
    _, command = submitted(database, principal)
    body = message(progress(command))
    body.body_type = AmqpMessageBodyType.VALUE
    correlation = message(progress(command))
    correlation.correlation_id = "unrelated"
    transport = TestTransport(messages=[body, correlation])
    assert consume_once(database, transport) == 0
    assert transport.rejected == ["invalid_message_body_type", "transport_correlation_mismatch"]


def test_database_outage_abandons_for_redelivery(database, principal, monkeypatch):
    from psycopg import OperationalError

    _, command = submitted(database, principal)

    def outage(*_args, **_kwargs):
        raise OperationalError("injected unavailable database")

    monkeypatch.setattr(Cases, "accept_result", outage)
    transport = TestTransport(messages=[message(progress(command))])
    assert consume_once(database, transport) == 0
    assert len(transport.abandoned) == 1
    assert not transport.completed and not transport.rejected
