"""Portal chat: answer a signed-in taxpayer by calling the hosted Help agent.

This module is the authorization boundary. The caller's Entra token is validated and the
Taxpayer role required by the API layer; only that taxpayer's own taxpayer-safe claim projection
(the same one the Teams status path returns) is sent to the agent as data. The agent has no
case access on this route, so a forged payload can change only what it says.
"""

import json
import logging
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from filewize.auth import Principal
from filewize.cases import CASE_SELECT, Cases, require_role
from filewize.config import Settings
from filewize.errors import CaseError
from filewize.help_service import MAX_CASES, received_documents, safe_view

logger = logging.getLogger("filewize.help_chat")

FOUNDRY_SCOPE = "https://ai.azure.com/.default"
MAX_MESSAGE_CHARS = 1000
MAX_REPLY_BYTES = 65536
TIMEOUT_SECONDS = 60


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ChatReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply: str = Field(min_length=1, max_length=8000)


class HelpChat:
    def __init__(self, settings: Settings, cases: Cases, credential=None, opener=None):
        self.settings = settings
        self.cases = cases
        self.credential = credential
        self.opener = opener or urlopen

    def _configured(self) -> tuple[str, str]:
        endpoint, name = self.settings.foundry_project_endpoint, self.settings.help_agent_name
        if not endpoint or not name:
            raise CaseError("help_chat_not_configured", 503)
        return endpoint, name

    def _claims(self, principal: Principal) -> list[dict]:
        require_role(principal, "Taxpayer")
        with self.cases.database.transaction() as connection:
            now = datetime.now(UTC)
            rows = connection.execute(
                CASE_SELECT + "WHERE c.taxpayer_id = %s ORDER BY c.created_at DESC LIMIT %s",
                (principal.subject, MAX_CASES),
            ).fetchall()
            return [
                safe_view(
                    self.cases.project(connection, row, now),
                    reason=row["action_reason"],
                    documents=received_documents(connection, row["case_id"]),
                )
                for row in rows
            ]

    def ask(self, principal: Principal, message: str) -> ChatReply:
        endpoint, name = self._configured()
        # Only the signed-in taxpayer's own cases are read; needs the Taxpayer role.
        claims = self._claims(principal)
        body = json.dumps(
            {"schema_version": "1", "message": message, "claims": claims},
            separators=(",", ":"),
        ).encode()
        try:
            credential = self.credential or DefaultAzureCredential(
                exclude_interactive_browser_credential=True
            )
            token = credential.get_token(FOUNDRY_SCOPE).token
            request = Request(
                f"{endpoint}/agents/{name}/endpoint/protocols/invocations?api-version=v1",
                data=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with self.opener(request, timeout=TIMEOUT_SECONDS) as response:
                payload = response.read(MAX_REPLY_BYTES)
            return ChatReply.model_validate(json.loads(payload))
        except HTTPError as error:
            # Response bodies are never copied into errors or logs.
            logger.warning("help_chat_http_error status=%s", error.code)
        except (AzureError, URLError, TimeoutError, OSError, ValueError, ValidationError) as error:
            logger.warning("help_chat_unavailable type=%s", type(error).__name__)
        raise CaseError("help_chat_unavailable", 503)
