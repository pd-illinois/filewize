import logging
from uuid import UUID

from azure.ai.agentserver.core import get_request_context
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import TurnContext

from .contracts import Role

logger = logging.getLogger("filewize_agents.email_notifications")


def _ingress_authenticated(context, hosted_ingress: bool) -> bool:
    identity = context.identity
    if identity is None:
        return False
    if not identity.allow_anonymous and identity.claims:
        return True
    # Hosted Foundry delivers activities anonymously to the SDK; the platform
    # (BotServiceRbac) authenticates ingress, as for the Teams help scope.
    if not hosted_ingress or identity.claims:
        return False
    if getattr(identity, "authentication_type", None) != "Anonymous":
        return False
    platform = get_request_context()
    return bool(platform.call_id and platform.session_id)


def _allowed_senders(expected_sender: str | tuple[str, ...]) -> frozenset[str]:
    senders = (expected_sender,) if isinstance(expected_sender, str) else expected_sender
    return frozenset(item.strip().casefold() for item in senders if item and item.strip())


def _sender_shape(sender) -> str:
    """Coarse, non-identifying class of the sender id, to diagnose platform identity format."""
    value = ((sender.id if sender else None) or "").strip()
    if not value:
        return "empty"
    if "@" in value:
        return "upn"
    try:
        UUID(value)
    except ValueError:
        return "other"
    return "guid"


def failed_email_notification_checks(
    context,
    notification,
    expected_sender: str | tuple[str, ...],
    expected_tenant_id: UUID,
    *,
    hosted_ingress: bool = False,
) -> list[str]:
    """Reason codes of every failed trust check, in evaluation order."""
    activity: Activity = context.activity
    sender = activity.from_property
    email = notification.email
    conversation = activity.conversation
    allowed_senders = _allowed_senders(expected_sender)
    checks = (
        ("ingress_unauthenticated", _ingress_authenticated(context, hosted_ingress)),
        (
            # Same two forms the Agent 365 route selector accepts: activity name or entity.
            "not_email_notification",
            activity.type == "message"
            and (activity.name == "emailNotification" or email is not None),
        ),
        (
            "channel_mismatch",
            activity.channel_id is not None
            and activity.channel_id.channel == "agents"
            and activity.channel_id.sub_channel == "email",
        ),
        (
            "conversation_mismatch",
            conversation is not None and conversation.conversation_type in (None, "personal"),
        ),
        (
            "tenant_mismatch",
            conversation is not None and conversation.tenant_id == str(expected_tenant_id),
        ),
        (
            "sender_mismatch",
            bool(allowed_senders)
            and sender is not None
            and (sender.id or "").strip().casefold() in allowed_senders,
        ),
        (
            "email_payload_invalid",
            email is not None
            and bool(email.id)
            and conversation is not None
            # email.conversation_id is the Outlook thread id, not the bot conversation id.
            and bool(conversation.id),
        ),
    )
    return [reason for reason, ok in checks if not ok]


def email_notification_rejection(context, notification, *args, **kwargs) -> str | None:
    """Return a non-sensitive reason code, or None when the notification is trusted."""
    failed = failed_email_notification_checks(context, notification, *args, **kwargs)
    return failed[0] if failed else None


def _activity_shape(activity) -> str:
    """Platform-defined discriminators only; the diagnostics sanitizer re-validates the charset."""
    channel = activity.channel_id
    entities = ",".join(str(getattr(e, "type", "")) for e in (activity.entities or []))
    return "|".join(
        (
            str(activity.type or "none"),
            str(activity.name or "none"),
            f"{channel.channel}:{channel.sub_channel}" if channel else "none",
            entities or "none",
        )
    )


def is_authorized_email_notification(
    context,
    notification,
    expected_sender: str | tuple[str, ...],
    expected_tenant_id: UUID,
    *,
    hosted_ingress: bool = False,
) -> bool:
    return (
        email_notification_rejection(
            context,
            notification,
            expected_sender,
            expected_tenant_id,
            hosted_ingress=hosted_ingress,
        )
        is None
    )


def register_email_notifications(
    app,
    role: Role,
    expected_sender: str | tuple[str, ...],
    expected_tenant_id: UUID,
    *,
    hosted_ingress: bool = False,
) -> None:
    from microsoft_agents_a365.notifications import AgentNotification

    notifications = AgentNotification(app)

    @notifications.on_email()
    async def receive_email(context: TurnContext, _state, notification) -> None:
        failed = failed_email_notification_checks(
            context,
            notification,
            expected_sender,
            expected_tenant_id,
            hosted_ingress=hosted_ingress,
        )
        if failed:
            # Fixed templates: diagnostics.ContentSafeFormatter exposes only these fields.
            logger.warning(
                "agent_email_notification_rejected role=%s reason=%s sender_shape=%s "
                "failed=%s activity=%s",
                role.value,
                failed[0],
                _sender_shape(context.activity.from_property),
                ",".join(failed),
                _activity_shape(context.activity),
            )
            return
        logger.info("agent_email_notification_received role=%s", role.value)
