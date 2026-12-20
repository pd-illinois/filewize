import asyncio
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

from microsoft_agents.activity import Activity
from microsoft_agents_a365.notifications import AgentNotificationActivity
from test_diagnostics import safe_diagnostics  # noqa: F401

from filewize_agents import email_notifications
from filewize_agents.contracts import Role
from filewize_agents.email_notifications import (
    is_authorized_email_notification,
    register_email_notifications,
)

TENANT = uuid4()


class NotificationApp:
    def __init__(self):
        self.routes = []

    def add_route(self, selector, handler, **kwargs):
        self.routes.append((selector, handler, kwargs))


def notification_context(
    *,
    channel="agents",
    product="email",
    name="emailNotification",
    conversation_type="personal",
    sender="sender@example.invalid",
    email_id="synthetic-email-id",
    email_conversation_id="synthetic-conversation",
    tenant_id=TENANT,
    authenticated=True,
):
    activity = Activity.model_validate(
        {
            "type": "message",
            "name": name,
            "channelId": channel,
            "conversation": {
                "id": "synthetic-conversation",
                "conversationType": conversation_type,
                "tenantId": str(tenant_id),
            },
            "from": {"id": sender},
            "entities": [
                {"type": "productInfo", "id": product},
                {
                    "type": "emailNotification",
                    "id": email_id,
                    "conversationId": email_conversation_id,
                    "htmlBody": "private email body",
                },
            ],
        }
    )
    identity = SimpleNamespace(allow_anonymous=not authenticated, claims={"authenticated": True})
    context = SimpleNamespace(activity=activity, identity=identity)
    return context, AgentNotificationActivity(activity)


def test_only_configured_authenticated_agent_email_notifications_are_acknowledged():
    context, notification = notification_context()
    assert is_authorized_email_notification(context, notification, "SENDER@example.invalid", TENANT)


def test_agent_365_sdk_routes_and_parses_documented_email_payload(caplog):
    app = NotificationApp()
    register_email_notifications(app, Role.FRAUD, "sender@example.invalid", TENANT)
    context, _ = notification_context()
    selector, handler, _ = app.routes[0]

    with caplog.at_level(logging.INFO):
        assert selector(context)
        asyncio.run(handler(context, None))

    assert "agent_email_notification_received role=FraudScoring" in caplog.text
    assert "private email body" not in caplog.text


def test_untrusted_or_malformed_email_notifications_are_rejected():
    for options in (
        {"channel": "msteams"},
        {"product": "word"},
        {"conversation_type": "groupChat"},
        {"sender": "attacker@example.invalid"},
        {"email_id": ""},
        {"tenant_id": uuid4()},
        {"authenticated": False},
    ):
        context, notification = notification_context(**options)
        assert not is_authorized_email_notification(
            context, notification, "sender@example.invalid", TENANT
        )
    context, notification = notification_context()
    assert not is_authorized_email_notification(context, notification, "", TENANT)


def hosted_context(**options):
    context, notification = notification_context(**options)
    context.identity = SimpleNamespace(
        allow_anonymous=True, claims={}, authentication_type="Anonymous"
    )
    return context, notification


def test_hosted_platform_ingress_is_accepted_only_with_platform_request_context(monkeypatch):
    context, notification = hosted_context()
    args = (context, notification, "sender@example.invalid", TENANT)
    platform = SimpleNamespace(call_id="call", session_id="session")
    monkeypatch.setattr(email_notifications, "get_request_context", lambda: platform)
    assert is_authorized_email_notification(*args, hosted_ingress=True)
    assert not is_authorized_email_notification(*args)

    platform.session_id = ""
    assert not is_authorized_email_notification(*args, hosted_ingress=True)

    platform.session_id = "session"
    context.identity.claims = {"unexpected": True}
    assert not is_authorized_email_notification(*args, hosted_ingress=True)

    wrong_sender, notification = hosted_context(sender="attacker@example.invalid")
    assert not is_authorized_email_notification(
        wrong_sender, notification, "sender@example.invalid", TENANT, hosted_ingress=True
    )


def test_named_human_senders_are_accepted_but_other_senders_are_not():
    allowed = ("filewize-alerts@example.invalid", "Examiner@Example.invalid")
    for sender in ("filewize-alerts@example.invalid", "examiner@example.invalid"):
        context, notification = notification_context(sender=sender)
        assert is_authorized_email_notification(context, notification, allowed, TENANT)
    context, notification = notification_context(sender="attacker@example.invalid")
    assert not is_authorized_email_notification(context, notification, allowed, TENANT)
    context, notification = notification_context(sender="examiner@example.invalid")
    assert not is_authorized_email_notification(context, notification, (), TENANT)


def test_outlook_conversation_id_and_missing_conversation_type_are_accepted():
    context, notification = notification_context(email_conversation_id="outlook-thread-id")
    context.activity.conversation.conversation_type = None
    assert is_authorized_email_notification(context, notification, "sender@example.invalid", TENANT)


def test_email_entity_without_activity_name_is_accepted_like_the_sdk_route():
    context, notification = notification_context(name="message")
    assert is_authorized_email_notification(context, notification, "sender@example.invalid", TENANT)


def test_rejection_reason_is_visible_in_sanitized_diagnostics(safe_diagnostics):  # noqa: F811
    app = NotificationApp()
    register_email_notifications(app, Role.FRAUD, "sender@example.invalid", TENANT)
    _, handler, _ = app.routes[0]
    rejected, _ = notification_context(sender="attacker@example.invalid")
    accepted, _ = notification_context()

    asyncio.run(handler(rejected, None))
    asyncio.run(handler(accepted, None))

    output = safe_diagnostics.getvalue()
    assert "attacker@example.invalid" not in output and "private email body" not in output
    events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    rejection = next(e for e in events if e["event"] == "agent_email_notification_rejected")
    assert rejection["reason"] == "sender_mismatch"
    assert rejection["agent_role"] == "FraudScoring" and rejection["sender_shape"] == "upn"
    assert rejection["failed_checks"] == "sender_mismatch"
    assert (
        rejection["activity_shape"]
        == "message|emailNotification|agents:email|ProductInfo,emailNotification"
    )
    assert any(e["event"] == "agent_email_notification_received" for e in events)


def test_rejection_logs_only_a_reason_code(caplog):
    app = NotificationApp()
    register_email_notifications(app, Role.VERIFICATION, "sender@example.invalid", TENANT)
    context, _ = notification_context(sender="attacker@example.invalid")
    _, handler, _ = app.routes[0]

    with caplog.at_level(logging.INFO):
        asyncio.run(handler(context, None))

    assert "agent_email_notification_rejected role=" in caplog.text
    assert "reason=sender_mismatch" in caplog.text
    assert "attacker@example.invalid" not in caplog.text
    assert "private email body" not in caplog.text
