from types import SimpleNamespace

import pytest

from agent import app
from agent.activity_routing import teams_direct_message, teams_group_mention
from agent.guard import SENSITIVE_ID_REPLY


def _activity(conversation_type, mentions=(), channel="msteams", kind="message"):
    return SimpleNamespace(
        type=kind,
        channel_id=SimpleNamespace(channel=channel),
        conversation=SimpleNamespace(conversation_type=conversation_type),
        recipient=SimpleNamespace(id="bot"),
        get_mentions=lambda: [SimpleNamespace(mentioned=SimpleNamespace(id=m)) for m in mentions],
    )


def test_teams_selectors():
    assert teams_direct_message(_activity("personal"))
    assert not teams_direct_message(_activity("personal", channel="webchat"))
    assert not teams_direct_message(_activity("personal", kind="event"))
    assert teams_group_mention(_activity("groupChat", mentions=["bot"]))
    assert teams_group_mention(_activity("channel", mentions=["bot"]))
    assert not teams_group_mention(_activity("groupChat"))
    assert not teams_group_mention(_activity("groupChat", mentions=["someone"]))
    assert not teams_group_mention(_activity("channel", mentions=["someone"]))
    assert not teams_group_mention(_activity("personal", mentions=["bot"]))


class _FakeAgentApp:
    def __init__(self):
        self.routes = []
        self.error_handler = None

    def error(self, fn):
        self.error_handler = fn
        return fn

    def add_route(self, matcher, handler, rank=None):
        self.routes.append(handler)


class _Context:
    def __init__(self, text):
        self.activity = SimpleNamespace(text=text, type="message")
        self.sent = []

    async def send_activity(self, text):
        self.sent.append(text)


def _setup(monkeypatch, text, answer_fn):
    fake = _FakeAgentApp()
    monkeypatch.setattr(app, "answer", answer_fn)
    monkeypatch.setattr(
        app.TurnContext, "remove_recipient_mention", staticmethod(lambda activity: activity.text)
    )
    app.register_handlers(fake, settings=object())
    return fake, fake.routes[0], _Context(text)


async def test_tax_identifier_never_reaches_model(monkeypatch):
    async def must_not_run(*_):
        raise AssertionError("model/toolbox must not be called")

    _, respond, ctx = _setup(monkeypatch, "ssn 123-45-6789", must_not_run)
    await respond(ctx, None)
    assert ctx.sent == [SENSITIVE_ID_REPLY]


async def test_answer_is_relayed(monkeypatch):
    async def fake_answer(_settings, message, status_tools=()):
        return f"echo: {message}"

    _, respond, ctx = _setup(monkeypatch, "PA income tax rate?", fake_answer)
    await respond(ctx, None)
    assert ctx.sent == ["echo: PA income tax rate?"]


async def test_failure_reply_does_not_fabricate_an_answer(monkeypatch):
    async def failing(*_):
        raise RuntimeError("toolbox down")

    fake, _, ctx = _setup(monkeypatch, "PA income tax rate?", failing)
    await fake.error_handler(ctx, RuntimeError("toolbox down"))
    assert ctx.sent == [app.FAILURE_REPLY]
    assert "rate" not in ctx.sent[0].lower()


async def test_empty_message_gets_prompt(monkeypatch):
    async def must_not_run(*_):
        raise AssertionError

    for text in ("   ", "What can you do?", "help"):
        _, respond, ctx = _setup(monkeypatch, text, must_not_run)
        await respond(ctx, None)
        assert ctx.sent == [app.EMPTY_REPLY]
    assert "pa.gov" in app.EMPTY_REPLY and "not tax or legal advice" in app.EMPTY_REPLY
    assert not app.asks_capabilities("What is the PA tax rate?")


def test_host_construction_requires_toolbox_settings(monkeypatch):
    for name in ("FOUNDRY_PROJECT_ENDPOINT", "AZURE_AI_MODEL_DEPLOYMENT_NAME", "TOOLBOX_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError):
        app.build_app()
