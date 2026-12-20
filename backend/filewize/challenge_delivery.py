"""Out-of-band delivery of return-challenge codes.

Showing the code on the same page that asks for it proves nothing, so when a delivery
mailbox is configured the code is mailed and never returned to the browser. The prototype
sends to one configured demo mailbox. The recipient comes from server settings and is never
taken from the request, so a caller cannot choose where its own code goes.
"""

import json
import logging
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from azure.core.exceptions import AzureError

from filewize.config import Settings

logger = logging.getLogger("filewize.challenge_delivery")

GRAPH_SCOPE = "https://graph.microsoft.com/.default"


def mask_address(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"


class MailboxDelivery:
    channel = "email"

    def __init__(self, sender: str, recipient: str, credential=None, opener: Callable = urlopen):
        self._sender = sender
        self._recipient = recipient
        self._credential = credential
        self._opener = opener

    @property
    def destination(self) -> str:
        return mask_address(self._recipient)

    def send(self, token: str, ttl_minutes: int) -> bool:
        """True only when Graph accepted the message. The code is never logged."""
        try:
            credential = self._credential
            if credential is None:
                from azure.identity import DefaultAzureCredential

                credential = self._credential = DefaultAzureCredential(
                    exclude_interactive_browser_credential=True
                )
            bearer = credential.get_token(GRAPH_SCOPE).token
        except AzureError:
            logger.warning("challenge_delivery_identity_unavailable")
            return False
        payload = {
            "message": {
                "subject": "Your Filewize verification code",
                "body": {
                    "contentType": "Text",
                    "content": (
                        f"Your Filewize return verification code is {token}\n\n"
                        f"It expires in {ttl_minutes} minutes and can be used once. "
                        "Enter it in the portal to confirm you are responding about "
                        "your own return. If you did not ask for it, ignore this message.\n\n"
                        "This is a demonstration with sample documents, not a real tax filing "
                        "service."
                    ),
                },
                "toRecipients": [{"emailAddress": {"address": self._recipient}}],
            },
            "saveToSentItems": False,
        }
        request = Request(
            f"https://graph.microsoft.com/v1.0/users/{quote(self._sender, safe='')}/sendMail",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=15) as response:
                return response.status == 202
        except HTTPError as error:
            logger.warning("challenge_delivery_http_%s", error.code)
        except (URLError, TimeoutError):
            logger.warning("challenge_delivery_outcome_unknown")
        return False


def build_challenge_delivery(settings: Settings) -> MailboxDelivery | None:
    if settings.challenge_delivery_recipient and settings.notification_sender:
        return MailboxDelivery(settings.notification_sender, settings.challenge_delivery_recipient)
    return None
