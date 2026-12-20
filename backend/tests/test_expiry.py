from datetime import timedelta
from types import SimpleNamespace

import pytest
from azure.servicebus import ServiceBusMessage
from azure.servicebus._pyamqp._encode import encode_payload
from azure.servicebus._transport._pyamqp_transport import PyamqpTransport
from filewize.azure_adapters import AzureExchange
from filewize.expiry import MAX_TRANSPORT_TTL, NO_EXPIRY, bounded_ttl

FAR = NO_EXPIRY - NO_EXPIRY.replace(year=2026)


def encode(message):
    wire = PyamqpTransport.to_outgoing_amqp_message(message.raw_amqp_message)
    encode_payload(bytearray(), wire)
    return message.raw_amqp_message.header.time_to_live


def test_the_no_expiry_sentinel_cannot_be_sent_as_a_raw_service_bus_ttl():
    with pytest.raises(ValueError):
        encode(ServiceBusMessage("{}", time_to_live=FAR))
    capped = encode(ServiceBusMessage("{}", time_to_live=bounded_ttl(FAR)))
    assert capped == int(MAX_TRANSPORT_TTL.total_seconds() * 1000)


@pytest.mark.parametrize("ttl", [timedelta(seconds=1), timedelta(hours=1), MAX_TRANSPORT_TTL])
def test_real_ttls_are_unchanged(ttl):
    assert bounded_ttl(ttl) == ttl


def test_exchange_send_caps_the_ttl_of_a_no_expiry_message():
    sent = []
    exchange = SimpleNamespace(
        sender=SimpleNamespace(send_messages=lambda message, timeout: sent.append(message))
    )
    payload = {"message_id": "m", "correlation_id": "c", "kind": "case.progressed.v1"}
    AzureExchange.send(exchange, payload, FAR)
    assert encode(sent[0]) == int(MAX_TRANSPORT_TTL.total_seconds() * 1000)
