from unittest.mock import MagicMock

import pytest
from azure.core.exceptions import ClientAuthenticationError
from azure.servicebus.exceptions import OperationTimeoutError, ServiceBusError
from filewize import cli
from psycopg import OperationalError


def test_examiner_publish_is_a_registered_command(monkeypatch):
    from filewize.errors import CaseError

    monkeypatch.setattr("sys.argv", ["filewize", "examiner-publish", "--watch"])
    monkeypatch.setattr(
        cli,
        "Settings",
        MagicMock(
            return_value=MagicMock(examiner_notification_queue=None, servicebus_namespace=None)
        ),
    )
    monkeypatch.setattr(cli, "Database", MagicMock())
    with pytest.raises(CaseError) as raised:
        cli.main()
    assert raised.value.code == "claim_notifications_not_configured"


@pytest.mark.parametrize(
    "failure",
    [
        OperationTimeoutError(message="synthetic timeout"),
        OperationalError(),
        ClientAuthenticationError(message="PRIVATE_CREDENTIAL_ERROR_CANARY"),
        ServiceBusError(message="PRIVATE_CREDENTIAL_ERROR_CANARY"),
    ],
)
@pytest.mark.parametrize("watch", [False, True])
def test_exchange_transient_failure_is_explicit_and_watch_reopens(
    monkeypatch, caplog, failure, watch
):
    monkeypatch.setattr("sys.argv", ["filewize", "exchange"] + (["--watch"] if watch else []))
    monkeypatch.setattr(cli, "Database", MagicMock())
    transport = MagicMock(side_effect=[failure, RuntimeError("stop test after reopen")])
    monkeypatch.setattr(cli, "AzureExchange", transport)
    sleep = MagicMock()
    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(RuntimeError if watch else type(failure)):
        cli.main()
    assert "exchange_pending code=dependency_unavailable" in caplog.text
    assert "PRIVATE_CREDENTIAL_ERROR_CANARY" not in caplog.text
    assert transport.call_count == (2 if watch else 1)
    if watch:
        sleep.assert_called_once_with(5)
    else:
        sleep.assert_not_called()


@pytest.mark.parametrize("stage", ["open", "receive"])
def test_exchange_watch_retries_wrapped_credential_failure_during_io(monkeypatch, caplog, stage):
    monkeypatch.setattr("sys.argv", ["filewize", "exchange", "--watch"])
    monkeypatch.setattr(cli, "Settings", MagicMock(return_value=MagicMock(examiner_queue="")))
    monkeypatch.setattr(cli, "Database", MagicMock())
    monkeypatch.setattr(cli, "HybridLedger", MagicMock())
    monkeypatch.setattr(cli, "relay_once", MagicMock())
    failure = ServiceBusError(message="PRIVATE_CREDENTIAL_ERROR_CANARY")
    context = MagicMock()
    transport = MagicMock(return_value=context)
    consume = MagicMock()
    if stage == "open":
        context.__enter__.side_effect = [failure, RuntimeError("stop test after reopen")]
    else:
        consume.side_effect = [failure, RuntimeError("stop test after reopen")]
    monkeypatch.setattr(cli, "AzureExchange", transport)
    monkeypatch.setattr(cli, "consume_once", consume)
    sleep = MagicMock()
    monkeypatch.setattr(cli.time, "sleep", sleep)

    with pytest.raises(RuntimeError, match="stop test after reopen"):
        cli.main()

    assert transport.call_count == 2
    sleep.assert_called_once_with(5)
    assert "exchange_pending code=dependency_unavailable" in caplog.text
    assert "PRIVATE_CREDENTIAL_ERROR_CANARY" not in caplog.text
    if stage == "receive":
        assert context.__exit__.call_count == 2
