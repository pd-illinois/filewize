import json
import logging
from types import SimpleNamespace
from urllib.error import URLError

from filewize.challenge_delivery import MailboxDelivery, build_challenge_delivery, mask_address
from filewize.config import Settings

TOKEN = "ABCD-EFGH-JKLM-NPQR"


class Credential:
    def get_token(self, scope):
        return SimpleNamespace(token="graph-token")


class Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def delivery(opener):
    return MailboxDelivery(
        "alerts@example.test", "admin@example.test", credential=Credential(), opener=opener
    )


def test_code_is_mailed_to_the_configured_recipient_only():
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return Response(202)

    assert delivery(opener).send(TOKEN, 30) is True
    request = seen[0]
    assert request.full_url.endswith("/users/alerts%40example.test/sendMail")
    message = json.loads(request.data)["message"]
    assert [r["emailAddress"]["address"] for r in message["toRecipients"]] == ["admin@example.test"]
    assert TOKEN in message["body"]["content"]


def test_unconfirmed_or_failed_send_is_reported_without_logging_the_code(caplog):
    caplog.set_level(logging.DEBUG)

    def refused(request, timeout):
        raise URLError("unreachable")

    assert delivery(refused).send(TOKEN, 30) is False
    assert delivery(lambda request, timeout: Response(200)).send(TOKEN, 30) is False
    assert TOKEN not in caplog.text


def test_destination_is_masked_and_delivery_needs_both_settings():
    assert mask_address("admin@contoso.example") == "a***@contoso.example"
    assert delivery(None).destination == "a***@example.test"
    assert build_challenge_delivery(Settings(_env_file=None)) is None
    only_recipient = Settings(_env_file=None, challenge_delivery_recipient="admin@example.test")
    assert build_challenge_delivery(only_recipient) is None
    both = Settings(
        _env_file=None,
        notification_sender="alerts@example.test",
        challenge_delivery_recipient="admin@example.test",
    )
    assert build_challenge_delivery(both).destination == "a***@example.test"
