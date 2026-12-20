import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from agent import app
from agent.assistant import INSTRUCTIONS
from agent.examiner_contract import (
    ExaminerCommand,
    ExaminerPrincipal,
    ExaminerReply,
    ExaminerRequest,
)
from agent.examiner_tools import build_tools
from agent.gateway import ExaminerGatewayError, ServiceBusExaminerGateway
from agent.guard import SENSITIVE_ID_REPLY

TENANT, ACTOR = uuid4(), uuid4()
ROOT = Path(__file__).resolve().parents[1]
REFERENCE = "FW-2026-E467DCC8"


def _principal():
    return ExaminerPrincipal(
        tenant_id=TENANT, actor_id=ACTOR, conversation_id="c1", activity_id="a1"
    )


def _reply(request_id, **overrides):
    values = {
        "request_id": request_id,
        "invocation_id": request_id,
        "expires_at": datetime.now(UTC) + timedelta(seconds=10),
        "status": "committed",
        "result": {"claim_reference": REFERENCE, "decision_surface": "examiner_workbench"},
    }
    return ExaminerReply(**{**values, **overrides})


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


def _payload(result):
    return json.loads(result[0].text)


def test_contract_copy_is_identical_to_backend():
    backend = ROOT.parent / "filewize_agents" / "examiner_contract.py"
    assert backend.read_bytes() == (ROOT / "agent" / "examiner_contract.py").read_bytes()


def test_there_is_no_tool_that_decides_or_releases():
    names = set(_tools(_Gateway()))
    assert names == {
        "get_evidence_package",
        "build_evidence_package",
        "get_decision_status",
        "build_case_summary",
    }
    assert set(ExaminerCommand.model_fields["name"].annotation.__args__) == {
        "get_package",
        "build_package",
        "decision_status",
        "build_summary",
    }


@pytest.mark.parametrize(
    ("tool", "command"),
    [
        ("get_evidence_package", "get_package"),
        ("build_evidence_package", "build_package"),
        ("get_decision_status", "decision_status"),
        ("build_case_summary", "build_summary"),
    ],
)
async def test_tools_send_a_fixed_command_with_the_turn_principal(tool, command):
    gateway = _Gateway(reply=_reply(uuid4()))
    result = _payload(await _tools(gateway)[tool].invoke(arguments={"reference": REFERENCE}))
    assert result["status"] == "ok" and result["claim_reference"] == REFERENCE
    assert gateway.calls == [(_principal(), ExaminerCommand(name=command, reference=REFERENCE))]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("examiner_not_authorized", "not_authorized"),
        ("examiner_case_not_found", "not_found"),
        ("examiner_case_ambiguous", "ambiguous"),
        ("examiner_package_not_found", "package_not_found"),
        ("examiner_package_unavailable", "package_unavailable"),
        ("examiner_unavailable", "unavailable"),
        ("examiner_summary_unavailable", "summary_unavailable"),
    ],
)
async def test_rejections_never_become_success(error, expected):
    gateway = _Gateway(reply=_reply(uuid4(), status="rejected", result=None, error=error))
    result = _payload(
        await _tools(gateway)["get_evidence_package"].invoke(arguments={"reference": REFERENCE})
    )
    assert result["status"] == expected and "package" not in result


async def test_gateway_failure_is_unavailable_not_fabricated():
    gateway = _Gateway(error=ExaminerGatewayError("examiner_exchange_unavailable"))
    result = _payload(
        await _tools(gateway)["build_evidence_package"].invoke(arguments={"reference": REFERENCE})
    )
    assert result["status"] == "unavailable" and "package" not in result


async def test_bad_reference_is_not_sent_to_backend():
    gateway = _Gateway(reply=_reply(uuid4()))
    result = _payload(
        await _tools(gateway)["get_evidence_package"].invoke(arguments={"reference": "nope"})
    )
    assert result["status"] == "invalid_reference" and gateway.calls == []


def test_gateway_from_env(monkeypatch):
    names = (
        "FILEWIZE_SERVICEBUS_NAMESPACE",
        "FILEWIZE_EXAMINER_REQUEST_QUEUE",
        "FILEWIZE_EXAMINER_REPLY_QUEUE",
        "FILEWIZE_AUTHORITY_CLIENT_ID",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
    assert ServiceBusExaminerGateway.from_env() is None
    monkeypatch.setenv(names[0], "ns.servicebus.windows.net")
    with pytest.raises(ValueError):
        ServiceBusExaminerGateway.from_env()
    monkeypatch.setenv(names[1], "ex-req")
    monkeypatch.setenv(names[2], "ex-req")
    with pytest.raises(ValueError):
        ServiceBusExaminerGateway.from_env()
    monkeypatch.setenv(names[2], "ex-rep")
    assert ServiceBusExaminerGateway.from_env().replies == "ex-rep"
    monkeypatch.setenv(names[0], "evil.example.com")
    with pytest.raises(ValueError):
        ServiceBusExaminerGateway.from_env()


def _request():
    message_id = uuid4()
    return ExaminerRequest(
        message_id=message_id,
        invocation_id=message_id,
        principal=_principal(),
        command=ExaminerCommand(name="get_package", reference=REFERENCE),
        expires_at=datetime.now(UTC) + timedelta(seconds=25),
    )


def _message(request, reply, **overrides):
    from azure.servicebus.amqp import AmqpMessageBodyType

    values = {
        "body_type": AmqpMessageBodyType.DATA,
        "content_type": "application/json",
        "message_id": str(request.message_id),
        "correlation_id": str(request.invocation_id),
        "session_id": str(request.message_id),
        "body": [reply.model_dump_json().encode()],
    }
    return SimpleNamespace(**{**values, **overrides})


def test_reply_validation_accepts_matching_reply():
    request = _request()
    reply = _reply(request.message_id, expires_at=request.expires_at - timedelta(seconds=1))
    assert ServiceBusExaminerGateway._reply(_message(request, reply), request) == reply


@pytest.mark.parametrize(
    "overrides",
    [
        {"session_id": "other"},
        {"content_type": "text/plain"},
        {"correlation_id": str(uuid4())},
        {"body": [b"x" * 70000]},
        {"body": ["not bytes"]},
    ],
)
def test_reply_validation_rejects_transport_and_size_tampering(overrides):
    request = _request()
    reply = _reply(request.message_id, expires_at=request.expires_at - timedelta(seconds=1))
    with pytest.raises(ExaminerGatewayError):
        ServiceBusExaminerGateway._reply(_message(request, reply, **overrides), request)


def test_reply_validation_rejects_wrong_scope_and_late_expiry():
    request = _request()
    for reply in (
        _reply(uuid4(), expires_at=request.expires_at - timedelta(seconds=1)),
        _reply(request.message_id, expires_at=request.expires_at + timedelta(seconds=5)),
        _reply(request.message_id, expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    ):
        with pytest.raises(ExaminerGatewayError):
            ServiceBusExaminerGateway._reply(_message(request, reply), request)


def _activity(
    conversation_type="personal", actor=None, text="package for FW-2026-E467DCC8", mentions=()
):
    return SimpleNamespace(
        id="act-1",
        type="message",
        text=text,
        channel_id=SimpleNamespace(channel="msteams"),
        conversation=SimpleNamespace(
            conversation_type=conversation_type, tenant_id=str(TENANT), id="conv-1"
        ),
        from_property=SimpleNamespace(aad_object_id=str(actor or ACTOR)),
        recipient=SimpleNamespace(id="bot"),
        get_mentions=lambda: [SimpleNamespace(mentioned=SimpleNamespace(id=m)) for m in mentions],
    )


def test_principal_is_the_sender_in_a_chat_or_a_mentioned_group():
    expected = _principal().model_copy(update={"conversation_id": "conv-1", "activity_id": "act-1"})
    assert app.teams_principal(_activity()) == expected
    assert app.teams_principal(_activity("groupChat", mentions=["bot"])) == expected
    assert app.teams_principal(_activity("channel", mentions=["bot"])) == expected
    assert app.teams_principal(_activity("groupChat")) is None
    assert app.teams_principal(_activity("groupChat", mentions=["someone"])) is None
    assert app.teams_principal(_activity(actor="not-a-uuid")) is None


class _FakeAgentApp:
    def __init__(self):
        self.routes = []

    def error(self, fn):
        return fn

    def add_route(self, matcher, handler, rank=None):
        self.routes.append((matcher, handler))


class _Context:
    def __init__(self, activity):
        self.activity = activity
        self.sent = []

    async def send_activity(self, text):
        self.sent.append(text)


def _wire(monkeypatch, gateway):
    class Captured(list):
        groups: list

    captured = Captured()
    captured.groups = []

    async def fake_answer(_settings, message, tools=(), group=False):
        captured.append(list(tools))
        captured.groups.append(group)
        return "ok"

    monkeypatch.setattr(app, "answer", fake_answer)
    monkeypatch.setattr(
        app.TurnContext, "remove_recipient_mention", staticmethod(lambda activity: activity.text)
    )
    fake = _FakeAgentApp()
    app.register_handlers(fake, object(), gateway)
    return fake.routes, captured


async def test_group_replies_only_when_mentioned_and_in_group_mode(monkeypatch, caplog):
    routes, captured = _wire(monkeypatch, _Gateway(reply=_reply(uuid4())))
    (dm, respond), (group_route, group_respond), _fallback = routes
    unmentioned, mentioned = _activity("groupChat"), _activity("groupChat", mentions=["bot"])
    assert dm(_Context(_activity())) and not dm(_Context(mentioned))
    assert group_route(_Context(mentioned)) and not group_route(_Context(unmentioned))
    with caplog.at_level(logging.DEBUG):
        await respond(_Context(_activity()), None)
        ctx = _Context(mentioned)
        await group_respond(ctx, None)
    assert [len(tools) for tools in captured] == [4, 4]
    assert captured.groups == [False, True] and ctx.sent == ["ok"]
    assert "FW-2026" not in caplog.text


async def test_no_gateway_means_no_model_call_and_no_claim_data(monkeypatch):
    routes, captured = _wire(monkeypatch, None)
    ctx = _Context(_activity())
    await routes[0][1](ctx, None)
    assert captured == [] and ctx.sent == [app.PRIVATE_ONLY_REPLY]


def test_gateway_defaults_to_websocket_with_system_trust_and_fails_closed(monkeypatch):
    from azure.servicebus import TransportType

    from agent import gateway as gw

    monkeypatch.delenv("FILEWIZE_SERVICEBUS_TRANSPORT", raising=False)
    monkeypatch.delenv("FILEWIZE_TLS_CA_SOURCE", raising=False)
    assert gw._transport_from_env() == "websocket"
    assert gw._TRANSPORTS["websocket"] is TransportType.AmqpOverWebsocket
    assert gw._ca_source_from_env() == "system"
    assert gw._tls_options("certifi") == {}
    monkeypatch.setenv("FILEWIZE_SERVICEBUS_TRANSPORT", "tcp")
    with pytest.raises(ValueError):
        gw._transport_from_env()
    monkeypatch.setenv("FILEWIZE_TLS_CA_SOURCE", "none")
    with pytest.raises(ValueError):
        gw._ca_source_from_env()
    with pytest.raises(ValueError):
        ServiceBusExaminerGateway(
            namespace="ns.servicebus.windows.net", requests="a", replies="b", transport="tcp"
        )


async def test_capability_question_is_answered_without_model_or_claim_data(monkeypatch):
    routes, captured = _wire(monkeypatch, _Gateway(reply=_reply(uuid4())))
    for text in ("", "What can you do?", "help"):
        ctx = _Context(_activity(text=text))
        await routes[0][1](ctx, None)
        assert ctx.sent == [app.EMPTY_REPLY]
    assert captured == []
    assert not app.asks_capabilities("what can you do for FW-2026-ABC12345")


def test_recommendation_rules_use_only_the_stable_policy_values():
    from agent.assistant import RECOMMENDATION_RULES

    text = " ".join(RECOMMENDATION_RULES.split())
    for value in ("recommend_release_review", "recommend_retain_hold", "needs_more_evidence"):
        assert value in text
    for phrase in ("never invent a reason", "makes no denial", "not a payment", "advisory"):
        assert phrase in text


async def test_tax_identifier_never_reaches_model(monkeypatch):
    routes, captured = _wire(monkeypatch, _Gateway(reply=_reply(uuid4())))
    ctx = _Context(_activity(text="ssn 123-45-6789"))
    await routes[0][1](ctx, None)
    assert captured == [] and ctx.sent == [SENSITIVE_ID_REPLY]


def test_instructions_keep_the_examiner_as_decider():
    text = " ".join(INSTRUCTIONS.lower().split())
    for phrase in (
        "you never decide",
        "workbench",
        "advisory",
        "not a release",
        "not confirmed fraud",
        "do not guess",
    ):
        assert phrase in text


def test_azure_service_is_separate_and_consistent():
    project = yaml.safe_load((ROOT.parent / "azure.yaml").read_text(encoding="utf-8"))
    service = project["services"]["filewize-examiner-assistant"]
    assert service["project"] == "./examiner-assistant-agent"
    assert (ROOT / service["codeConfiguration"]["entryPoint"]).is_file()
    assert [p["protocol"] for p in service["protocols"]] == ["activity"]
    assert "TOOLBOX_ENDPOINT" not in service["env"]
    assert "FILEWIZE_BINDING_FACTORY" not in service["env"]
    assert service["env"]["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "false"
    custom = {k for k in service["env"] if k.startswith("FOUNDRY_")}
    assert custom <= {"FOUNDRY_AGENT365_TRACING_ENABLED"}
    assert project["services"]["filewize-fraud-scoring"]["project"] == "."
    assert project["services"]["filewize-taxpayer-help-agent"]["project"] == "./taxpayer-help-agent"


def test_host_construction_requires_settings(monkeypatch):
    for name in ("FOUNDRY_PROJECT_ENDPOINT", "AZURE_AI_MODEL_DEPLOYMENT_NAME"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError):
        app.build_app()
