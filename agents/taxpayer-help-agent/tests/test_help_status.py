import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from agent import app
from agent.gateway import HelpGatewayError, ServiceBusHelpGateway
from agent.help_contract import HelpCommand, HelpPrincipal, HelpReply, HelpRequest
from agent.help_tools import build_tools

TENANT, ACTOR = uuid4(), uuid4()
ROOT = Path(__file__).resolve().parents[2]


def _principal():
    return HelpPrincipal(tenant_id=TENANT, actor_id=ACTOR, conversation_id="c1", activity_id="a1")


def _reply(request_id, **overrides):
    values = {
        "request_id": request_id,
        "invocation_id": request_id,
        "expires_at": datetime.now(UTC) + timedelta(seconds=10),
        "status": "committed",
        "result": {"claims": [{"reference": "SYN-A1", "state": "Held"}]},
    }
    return HelpReply(**{**values, **overrides})


class _Gateway:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    async def request(self, principal, command):
        self.calls.append((principal, command))
        if self.error:
            raise self.error
        return self.reply


def _tools(gateway):
    return {t.name: t for t in build_tools(gateway, _principal())}


def test_contract_copy_is_identical_to_backend():
    backend = ROOT / "filewize_agents" / "help_contract.py"
    assert (
        backend.read_bytes() == (ROOT / "taxpayer-help-agent/agent/help_contract.py").read_bytes()
    )


def _payload(result):
    return json.loads(result[0].text)


async def test_status_tool_returns_committed_result_with_fixed_principal():
    gateway = _Gateway(reply=_reply(uuid4()))
    result = _payload(await _tools(gateway)["get_claim_status"].invoke(arguments={}))
    assert result["status"] == "ok" and result["claims"][0]["state"] == "Held"
    assert gateway.calls[0][0] == _principal()
    assert gateway.calls[0][1] == HelpCommand(name="claim_status")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("help_case_not_found", "not_found"),
        ("help_case_ambiguous", "ambiguous"),
        ("help_unavailable", "unavailable"),
        ("help_not_authorized", "unavailable"),
    ],
)
async def test_rejections_never_become_success(error, expected):
    gateway = _Gateway(reply=_reply(uuid4(), status="rejected", result=None, error=error))
    result = _payload(await _tools(gateway)["get_verification_request"].invoke(arguments={}))
    assert result["status"] == expected


async def test_gateway_failure_is_unavailable_not_fabricated():
    gateway = _Gateway(error=HelpGatewayError("help_exchange_unavailable"))
    result = _payload(await _tools(gateway)["get_claim_status"].invoke(arguments={}))
    assert result["status"] == "unavailable" and "claims" not in result


async def test_bad_reference_is_not_sent_to_backend():
    gateway = _Gateway(reply=_reply(uuid4()))
    tool = _tools(gateway)["get_claim_status"]
    result = _payload(await tool.invoke(arguments={"reference": "not-a-reference"}))
    assert result["status"] == "invalid_reference"
    assert gateway.calls == []


async def test_inquiry_carries_only_category_and_reference():
    gateway = _Gateway(reply=_reply(uuid4(), result={"inquiry": "opened"}))
    await _tools(gateway)["ask_examiner"].invoke(
        arguments={"category": "verification_help", "reference": "SYN-A1"}
    )
    assert gateway.calls[0][1] == HelpCommand(
        name="inquiry", category="verification_help", reference="SYN-A1"
    )


def test_gateway_from_env(monkeypatch):
    names = (
        "FILEWIZE_SERVICEBUS_NAMESPACE",
        "FILEWIZE_HELP_REQUEST_QUEUE",
        "FILEWIZE_HELP_REPLY_QUEUE",
        "FILEWIZE_AUTHORITY_CLIENT_ID",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    assert ServiceBusHelpGateway.from_env() is None
    monkeypatch.setenv(names[0], "ns.servicebus.windows.net")
    with pytest.raises(ValueError):
        ServiceBusHelpGateway.from_env()
    monkeypatch.setenv(names[1], "help-req")
    monkeypatch.setenv(names[2], "help-req")
    with pytest.raises(ValueError):
        ServiceBusHelpGateway.from_env()
    monkeypatch.setenv(names[2], "help-rep")
    assert ServiceBusHelpGateway.from_env().replies == "help-rep"
    monkeypatch.setenv(names[0], "evil.example.com")
    with pytest.raises(ValueError):
        ServiceBusHelpGateway.from_env()


def _message(request, reply_body, **overrides):
    from azure.servicebus.amqp import AmqpMessageBodyType

    values = {
        "body_type": AmqpMessageBodyType.DATA,
        "content_type": "application/json",
        "message_id": str(request.message_id),
        "correlation_id": str(request.invocation_id),
        "session_id": str(request.message_id),
        "body": [reply_body.model_dump_json().encode()],
    }
    return SimpleNamespace(**{**values, **overrides})


def _request():
    return HelpRequest(
        message_id=uuid4(),
        invocation_id=UUID(int=0),
        principal=_principal(),
        command=HelpCommand(name="claim_status"),
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
    )


def test_reply_validation_accepts_matching_reply():
    request = _request()
    request = request.model_copy(update={"invocation_id": request.message_id})
    reply = _reply(request.message_id, expires_at=request.expires_at - timedelta(seconds=1))
    assert ServiceBusHelpGateway._reply(_message(request, reply), request) == reply


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r, reply: {"session_id": "other"},
        lambda r, reply: {"content_type": "text/plain"},
        lambda r, reply: {"correlation_id": str(uuid4())},
        lambda r, reply: {"body": [b"x" * 70000]},
        lambda r, reply: {"body": ["not bytes"]},
    ],
)
def test_reply_validation_rejects_transport_and_size_tampering(mutate):
    request = _request()
    request = request.model_copy(update={"invocation_id": request.message_id})
    reply = _reply(request.message_id, expires_at=request.expires_at - timedelta(seconds=1))
    with pytest.raises(HelpGatewayError):
        ServiceBusHelpGateway._reply(_message(request, reply, **mutate(request, reply)), request)


def test_reply_validation_rejects_wrong_scope_and_late_expiry():
    request = _request()
    request = request.model_copy(update={"invocation_id": request.message_id})
    for reply in (
        _reply(uuid4(), expires_at=request.expires_at - timedelta(seconds=1)),
        _reply(request.message_id, expires_at=request.expires_at + timedelta(seconds=5)),
        _reply(request.message_id, expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    ):
        with pytest.raises(HelpGatewayError):
            ServiceBusHelpGateway._reply(_message(request, reply), request)


def _activity(conversation_type="personal", tenant=None, actor=None):
    return SimpleNamespace(
        id="act-1",
        type="message",
        text="where is my refund?",
        channel_id=SimpleNamespace(channel="msteams"),
        conversation=SimpleNamespace(
            conversation_type=conversation_type,
            tenant_id=str(tenant or TENANT),
            id="conv-1",
        ),
        from_property=SimpleNamespace(aad_object_id=str(actor or ACTOR)),
    )


def test_principal_only_in_personal_chats():
    assert app.teams_principal(_activity()) == _principal().model_copy(
        update={"conversation_id": "conv-1", "activity_id": "act-1"}
    )
    assert app.teams_principal(_activity("groupChat")) is None
    assert app.teams_principal(_activity("channel")) is None
    assert app.teams_principal(_activity(actor="not-a-uuid")) is None


class _FakeAgentApp:
    def __init__(self):
        self.routes = []

    def error(self, fn):
        return fn

    def add_route(self, matcher, handler, rank=None):
        self.routes.append(handler)


class _Context:
    def __init__(self, activity):
        self.activity = activity
        self.sent = []

    async def send_activity(self, text):
        self.sent.append(text)


def _wire(monkeypatch, gateway):
    captured = []

    async def fake_answer(_settings, message, status_tools=()):
        captured.append(list(status_tools))
        return "ok"

    monkeypatch.setattr(app, "answer", fake_answer)
    monkeypatch.setattr(
        app.TurnContext, "remove_recipient_mention", staticmethod(lambda activity: activity.text)
    )
    fake = _FakeAgentApp()
    app.register_handlers(fake, object(), gateway)
    return fake.routes[0], captured


async def test_status_tools_only_for_personal_chat(monkeypatch, caplog):
    respond, captured = _wire(monkeypatch, _Gateway(reply=_reply(uuid4())))
    with caplog.at_level(logging.DEBUG):
        await respond(_Context(_activity("personal")), None)
        await respond(_Context(_activity("groupChat")), None)
    assert [len(tools) for tools in captured] == [3, 0]
    assert "refund" not in caplog.text


async def test_no_gateway_means_no_status_tools(monkeypatch):
    respond, captured = _wire(monkeypatch, None)
    await respond(_Context(_activity("personal")), None)
    assert captured == [[]]
