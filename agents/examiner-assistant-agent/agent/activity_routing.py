"""Teams message selectors: private 1:1 chats, and group chats or channels only when mentioned.

A group message reaches the agent only when it @mentions this agent by name; anything else in a
group is ignored without a reply.
"""

from collections.abc import Callable

from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import TurnContext

ActivityMatcher = Callable[[Activity], bool]


def selector(matcher: ActivityMatcher) -> Callable[[TurnContext], bool]:
    return lambda context: matcher(context.activity)


def teams_direct_message(activity: Activity) -> bool:
    return (
        _is_teams_message(activity)
        and activity.conversation is not None
        and activity.conversation.conversation_type == "personal"
    )


def teams_group_mention(activity: Activity) -> bool:
    return (
        _is_teams_message(activity)
        and activity.conversation is not None
        and activity.conversation.conversation_type in ("groupChat", "channel")
        and activity.recipient is not None
        and any(
            mention.mentioned is not None and mention.mentioned.id == activity.recipient.id
            for mention in activity.get_mentions()
        )
    )


def _is_teams_message(activity: Activity) -> bool:
    return (
        activity.type == "message"
        and activity.channel_id is not None
        and activity.channel_id.channel == "msteams"
    )
