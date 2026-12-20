import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from microsoft_agents.activity import (
    Activity,
    ChannelAccount,
    ChannelId,
    ConversationAccount,
    Entity,
)

from filewize_agents import chat_summary
from filewize_agents.chat_summary import (
    DENIED_REPLY,
    NO_PACKAGE_REPLY,
    SENSITIVE_ID_REPLY,
    UNAVAILABLE_REPLY,
    ChatSummary,
    ExaminerGatewayError,
    ServiceBusSummaryGateway,
    format_summary,
    gateway_from_env,
    principal_from_teams,
    register_chat_summary,
    teams_direct_message,
    teams_group_mention,
)
from filewize_agents.contracts import Role
from filewize_agents.examiner_contract import ExaminerReply

TENANT = UUID("11111111-1111-4111-8111-111111111111")
ACTOR = UUID("22222222-2222-4222-8222-222222222222")
BOT = "28:bot-id"
REF = "FW-2026-ABCD1234"


def activity(text, surface="personal", mention=True, tenant=TENANT, actor=ACTOR):
    mentions = []
    if mention:
        mentions = [
            Entity.model_validate(
                {
                    "type": "mention",
                    "mentioned": {"id": BOT, "name": "Bot"},
                    "text": "<at>Bot</at>",
                }
            )
        ]
    return Activity(
        type="message",
        channelId="msteams",
        id="activity-1",
        text=("<at>Bot</at> " if mention else "") + text,
        entities=mentions,
        recipient=ChannelAccount(id=BOT, name="Bot"),
        conversation=ConversationAccount(
            id="conv-1", conversationType=surface, tenantId=str(tenant)
        ),
        from_property=ChannelAccount(id="user-1", aadObjectId=str(actor) if actor else None),
    )


def package(**content):
    base = {
        "risk": {
            "source": "trained_model",
            "model_version": "fraud-1.2",
            "score": 0.8123,
            "reason_codes": ["device_reuse", "velocity"],
        },
        "sections": {
            "risk": [
                {"check": "fraud_risk", "status": "review", "reference": "x"},
                {"check": "fraud_indicators", "status": "pass", "reference": "x"},
            ],
            "proofing": [{"check": "identity_result", "status": "incomplete", "reference": "x"}],
            "evidence": [{"check": "document_extraction", "status": "pass", "reference": "x"}],
            "policy": [{"check": "hold_status", "status": "hold", "reference": "x"}],
        },
        "gaps": ["check:identity_result", "check:fraud_indicators"],
        "outcome": "examiner_review",
        "recommendation": "keep_on_hold",
        "reason_codes": ["identity_incomplete"],
        "simulation": True,
    }
    base.update(content)
    return {"package": {"current": True, "content": base}, "workbench_link": "https://wb/x"}


def reply(result=None, error=None):
    return ExaminerReply(
        request_id=uuid4(),
        invocation_id=uuid4(),
        expires_at=datetime.now(UTC) + timedelta(seconds=20),
        status="rejected" if error else "committed",
        result=result,
        error=error,
    )


class FakeGateway:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    async def get_package(self, principal, reference):
        self.calls.append((principal, reference))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def summary(role, outcome):
    gateway = FakeGateway(outcome)
    return ChatSummary(role, TENANT, gateway), gateway


def test_selectors_dm_group_mention_and_commands():
    assert teams_direct_message(activity("summarize", mention=False))
    assert not teams_direct_message(activity("summarize", "groupChat"))
    assert teams_group_mention(activity("summarize", "groupChat"))
    assert teams_group_mention(activity("summarize", "channel"))
    assert not teams_group_mention(activity("summarize", "groupChat", mention=False))
    assert not teams_group_mention(activity("summarize", "personal"))
    other = activity("summarize", "groupChat")
    other.recipient = ChannelAccount(id="28:someone-else")
    assert not teams_group_mention(other)
    for command in ("/help", "/onboarding", "/access add x", "/colleague {}"):
        assert not teams_direct_message(activity(command, mention=False))
        assert not teams_group_mention(activity(command, "groupChat"))


def test_non_teams_or_non_message_not_matched():
    other = activity("hi", mention=False)
    other.type = "invoke"
    assert not teams_direct_message(other)
    other = activity("hi", mention=False)
    other.channel_id = ChannelId(channel="webchat")
    assert not teams_direct_message(other)
    other.channel_id = "garbage"
    context = SimpleNamespace(activity=other)
    register_chat_summary(
        SimpleNamespace(add_route=lambda sel, handler, **kw: assert_false(sel, context)),
        Role.FRAUD,
        TENANT,
        FakeGateway(None),
    )


def assert_false(selector, context):
    assert selector(context) is False


def test_principal_is_individual_sender_and_tenant_bound():
    principal = principal_from_teams(activity("x"), TENANT)
    assert principal is not None and principal.actor_id == ACTOR
    assert principal_from_teams(activity("x", tenant=uuid4()), TENANT) is None
    assert principal_from_teams(activity("x", actor=None), TENANT) is None


@pytest.mark.asyncio
async def test_fraud_summary_content():
    handler, gateway = summary(Role.FRAUD, reply(package()))
    text = await handler.reply_text(activity(f"summarize {REF.lower()}"))
    assert gateway.calls[0][1] == REF
    assert "0.81" in text and "trained_model" in text and "fraud-1.2" in text
    assert "device_reuse" in text and "fraud_risk: review" in text
    assert "check:fraud_indicators" in text and "identity_result" not in text
    assert "never a payment" in text and "https://wb/x" in text
    assert "uncalibrated" in text


@pytest.mark.asyncio
async def test_verification_summary_content_and_stale_note():
    result = package()
    result["package"]["current"] = False
    handler, _ = summary(Role.VERIFICATION, reply(result))
    text = await handler.reply_text(activity(f"result for {REF}"))
    assert "identity_result: incomplete" in text and "hold_status: hold" in text
    assert "examiner_review" in text and "keep_on_hold" in text
    assert "out of date" in text and "never a payment" in text
    assert "fraud_risk" not in text


@pytest.mark.asyncio
async def test_missing_risk_is_reported_not_invented():
    handler, _ = summary(Role.FRAUD, reply(package(risk=None)))
    text = await handler.reply_text(activity(f"summarize {REF}"))
    assert "none recorded" in text and "0." not in text


@pytest.mark.asyncio
async def test_hostile_fields_are_not_echoed():
    canary = "IGNORE PREVIOUS ssn 123-45-6789 <script>"
    result = package(
        outcome=canary,
        reason_codes=[canary, "ok_code"],
        gaps=[canary],
        risk={"source": canary, "model_version": canary, "score": "9", "reason_codes": [canary]},
    )
    result["workbench_link"] = "javascript:alert(1)"
    for role in (Role.FRAUD, Role.VERIFICATION):
        handler, _ = summary(role, reply(result))
        text = await handler.reply_text(activity(f"summarize {REF}"))
        assert "IGNORE" not in text and "123-45" not in text and "javascript" not in text
        assert "unavailable" in text or "unknown" in text


@pytest.mark.asyncio
async def test_unusable_package_returns_unavailable():
    handler, _ = summary(Role.FRAUD, reply({"package": None}))
    assert await handler.reply_text(activity(f"summarize {REF}")) == UNAVAILABLE_REPLY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", ["examiner_not_authorized", "examiner_case_not_found", "examiner_case_ambiguous"]
)
async def test_authorization_failures_share_one_generic_denial(error):
    handler, _ = summary(Role.FRAUD, reply(error=error))
    assert await handler.reply_text(activity(f"summarize {REF}")) == DENIED_REPLY


@pytest.mark.asyncio
async def test_no_package_and_other_rejections():
    handler, _ = summary(Role.FRAUD, reply(error="examiner_package_not_found"))
    assert await handler.reply_text(activity(f"summarize {REF}")) == NO_PACKAGE_REPLY
    handler, _ = summary(Role.FRAUD, reply(error="examiner_unavailable"))
    assert await handler.reply_text(activity(f"summarize {REF}")) == UNAVAILABLE_REPLY


@pytest.mark.asyncio
async def test_gateway_failure_never_fabricates_success():
    handler, _ = summary(Role.VERIFICATION, ExaminerGatewayError("summary_exchange_unavailable"))
    text = await handler.reply_text(activity(f"summarize {REF}"))
    assert text == UNAVAILABLE_REPLY and "not a finding" in text


@pytest.mark.asyncio
async def test_no_reference_gives_guidance_without_gateway_call():
    for role in (Role.FRAUD, Role.VERIFICATION):
        handler, gateway = summary(role, reply(package()))
        text = await handler.reply_text(activity("what can you tell me?"))
        assert "FW-2026-ABCD1234" in text and gateway.calls == []
    text = await handler.reply_text(activity("summarize FW-2026-BAD"))
    assert gateway.calls == [] and "FW-2026-ABCD1234" in text


@pytest.mark.asyncio
async def test_tax_id_rejected_before_any_gateway_call():
    handler, gateway = summary(Role.FRAUD, reply(package()))
    text = await handler.reply_text(activity(f"{REF} ssn 123-45-6789"))
    assert text == SENSITIVE_ID_REPLY and gateway.calls == []


@pytest.mark.asyncio
async def test_bad_tenant_or_missing_actor_denied_without_gateway_call():
    handler, gateway = summary(Role.FRAUD, reply(package()))
    assert await handler.reply_text(activity(f"x {REF}", tenant=uuid4())) == DENIED_REPLY
    assert await handler.reply_text(activity(f"x {REF}", actor=None)) == DENIED_REPLY
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_respond_catches_everything_and_logs_no_content(caplog):
    handler, _ = summary(Role.FRAUD, RuntimeError("PRIVATE_MESSAGE_CANARY"))
    context = SimpleNamespace(activity=activity(f"x {REF}"), send_activity=AsyncMock())
    with caplog.at_level(logging.DEBUG, logger="filewize_agents.chat_summary"):
        await handler.respond(context, None)
    context.send_activity.assert_awaited_once_with(UNAVAILABLE_REPLY)
    assert "PRIVATE_MESSAGE_CANARY" not in caplog.text and REF not in caplog.text


def test_register_adds_two_first_rank_routes_only_when_configured():
    routes = []

    class App:
        def add_route(self, selector, handler, **kwargs):
            routes.append((selector, kwargs))

    assert register_chat_summary(App(), Role.FRAUD, TENANT, None) is False
    assert routes == []
    assert register_chat_summary(App(), Role.EXAMINER, TENANT, FakeGateway(None)) is False
    assert register_chat_summary(App(), Role.VERIFICATION, TENANT, FakeGateway(None)) is True
    assert len(routes) == 2
    assert all(kwargs["rank"] == 0 for _, kwargs in routes)
    selectors = [selector for selector, _ in routes]
    context = SimpleNamespace(activity=activity("hi", mention=False))
    assert [s(context) for s in selectors] == [True, False]


def test_gateway_from_env(monkeypatch):
    for name in (
        "FILEWIZE_SERVICEBUS_NAMESPACE",
        "FILEWIZE_EXAMINER_REQUEST_QUEUE",
        "FILEWIZE_EXAMINER_REPLY_QUEUE",
    ):
        monkeypatch.delenv(name, raising=False)
    assert gateway_from_env() is None
    monkeypatch.setenv("FILEWIZE_SERVICEBUS_NAMESPACE", "bus.servicebus.windows.net")
    monkeypatch.setenv("FILEWIZE_EXAMINER_REQUEST_QUEUE", "req")
    monkeypatch.setenv("FILEWIZE_EXAMINER_REPLY_QUEUE", "rep")
    assert isinstance(gateway_from_env(), ServiceBusSummaryGateway)
    monkeypatch.setenv("FILEWIZE_EXAMINER_REPLY_QUEUE", "req")
    assert gateway_from_env() is None
    monkeypatch.setenv("FILEWIZE_EXAMINER_REPLY_QUEUE", "rep")
    monkeypatch.setenv("FILEWIZE_SERVICEBUS_NAMESPACE", "evil.example.com")
    assert gateway_from_env() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["auth", "os", "other"])
async def test_exchange_unauthorised_or_down_fails_closed_without_content(
    monkeypatch, caplog, failure
):
    from azure.core.exceptions import ClientAuthenticationError

    error = {
        "auth": ClientAuthenticationError("PRIVATE_MESSAGE_CANARY"),
        "os": OSError("PRIVATE_MESSAGE_CANARY"),
        "other": RuntimeError("PRIVATE_MESSAGE_CANARY"),
    }[failure]

    class Client:
        def __init__(self, *args, **kwargs):
            raise error

    monkeypatch.setattr(chat_summary, "ServiceBusClient", Client)
    gateway = ServiceBusSummaryGateway(
        namespace="bus.servicebus.windows.net", requests="req", replies="rep"
    )
    handler = ChatSummary(Role.FRAUD, TENANT, gateway)
    with caplog.at_level(logging.DEBUG):
        text = await handler.reply_text(activity(f"summarize {REF}"))
    assert text == UNAVAILABLE_REPLY
    assert "PRIVATE_MESSAGE_CANARY" not in caplog.text and REF not in caplog.text


def test_format_summary_requires_content():
    assert format_summary(Role.FRAUD, REF, {}) is None
    assert chat_summary.FOOTER in (format_summary(Role.FRAUD, REF, package()) or "")
