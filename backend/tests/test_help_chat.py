import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from conftest import OTHER_TAXPAYER
from filewize import help_chat
from filewize.auth import Principal
from filewize.cases import Cases
from test_cases import submitted

ENDPOINT = "https://synthetic.services.ai.azure.com/api/projects/synthetic-project"


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Transport:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.requests = reply, error, []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return Response(
            json.dumps(self.reply or {"reply": "Your claim is being assessed."}).encode()
        )


@pytest.fixture
def transport(monkeypatch):
    fake = Transport()
    monkeypatch.setattr(help_chat, "urlopen", fake)
    monkeypatch.setattr(
        help_chat,
        "DefaultAzureCredential",
        lambda **_: SimpleNamespace(get_token=lambda _scope: SimpleNamespace(token="synthetic")),
    )
    return fake


@pytest.fixture
def configured(database):
    database.settings.foundry_project_endpoint = ENDPOINT
    database.settings.help_agent_name = "synthetic-help-agent"
    return database


def chat(client, message="Where is my refund?"):
    return client.post("/api/v1/help/chat", json={"message": message})


def test_chat_sends_only_the_callers_own_taxpayer_safe_claims(
    configured, principal, client, transport
):
    case, _ = submitted(configured, principal)
    other = Principal(OTHER_TAXPAYER, frozenset({"Taxpayer"}))
    other_case, _ = Cases(configured).submit(other, _filing("SYN-OTHER-001"), _key())
    response = chat(client)
    assert response.status_code == 200
    assert response.json() == {"reply": "Your claim is being assessed."}
    assert response.headers["cache-control"] == "no-store"
    ((request, timeout),) = transport.requests
    assert request.full_url.startswith(f"{ENDPOINT}/agents/synthetic-help-agent/endpoint/")
    assert request.get_header("Authorization") == "Bearer synthetic" and timeout > 0
    sent = json.loads(request.data)
    assert [claim["claim_reference"] for claim in sent["claims"]] == [case.claim_reference]
    assert other_case.claim_reference not in request.data.decode()
    assert not {"case_id", "record_version", "risk", "score", "indicators"} & set(sent["claims"][0])


def test_chat_requires_taxpayer_role(configured, client, transport):
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Examiner"})
    )
    assert chat(client).status_code == 403
    assert transport.requests == []


@pytest.mark.parametrize(
    "payload",
    [{}, {"message": ""}, {"message": "x" * 1001}, {"message": "hi", "claims": []}],
)
def test_chat_rejects_invalid_or_caller_supplied_claims(configured, client, transport, payload):
    assert client.post("/api/v1/help/chat", json=payload).status_code == 422
    assert transport.requests == []


def test_chat_not_configured_fails_closed(database, client, transport):
    response = chat(client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "help_chat_not_configured"
    assert transport.requests == []


@pytest.mark.parametrize(
    "failure",
    [
        HTTPError(ENDPOINT, 500, "secret-detail", {}, io.BytesIO(b"secret-body")),
        TimeoutError("secret-detail"),
        OSError("secret-detail"),
    ],
)
def test_chat_failure_is_safe_and_not_logged_with_details(
    configured, client, transport, failure, caplog
):
    transport.error = failure
    response = chat(client)
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "help_chat_unavailable"}}
    assert "secret" not in response.text + caplog.text


def test_chat_malformed_agent_reply_is_unavailable(configured, client, transport):
    transport.reply = {"unexpected": "shape"}
    assert chat(client).json()["error"]["code"] == "help_chat_unavailable"


def _filing(reference):
    from test_cases import filing

    return filing().model_copy(update={"synthetic_reference": reference})


def _key():
    from uuid import uuid4

    return uuid4()
