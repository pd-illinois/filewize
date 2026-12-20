"""Private Teams chat approval; never case or tool authorization."""

import asyncio
import hashlib
import html
import logging
import os
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from azure.ai.agentserver.core.storage import (
    FoundryStateStore,
    FoundryStorageConflictError,
    FoundryStorageError,
    FoundryStoragePreconditionError,
    JSONObject,
    StateStore,
    StateStoreItem,
    StateStoreItemRef,
)
from azure.core.exceptions import AzureError
from microsoft_agents.hosting.core import TurnContext
from microsoft_agents.hosting.core.connector import ConnectorClientBase
from pydantic import AwareDatetime, Field, ValidationError

from .bindings import AgentFailure
from .colleague import informational_help
from .contracts import Contract, Principal
from .fraud_collaboration_config import collaboration_setting

logger = logging.getLogger("filewize_agents")
STATE_KEY = "chat-approvals-v1"
COMMAND = re.compile(
    r"(?:^|\s)/(help|onboarding|access\s+list|access\s+add|access\s+remove)"
    r"(?:\s+(.*))?$",
    re.IGNORECASE,
)
MANAGER_ONLY = "Only your verified manager can add, remove or list chat approvals."
NOT_APPROVED = "Please ask my manager to approve you before chatting with me."
TOOLS_DISABLED = (
    "Chat approval does not grant case or tool access. "
    "Case processing and Microsoft 365 actions are not activated here yet."
)
STORAGE_UNAVAILABLE = (
    "I couldn't confirm the chat access state. Please retry `/access list` "
    "in our private chat before retrying a change. No successful access change is implied."
)
DIRECTORY_UNAVAILABLE = (
    "I couldn't verify that person through Teams. Choose them with the **@mention people picker** "
    "and retry. No successful access change is implied."
)
GROUP_PRIVATE_GUIDANCE = (
    "Use our private Teams chat for help and `/access list`. "
    "In an @mentioned group, only my verified manager can add or remove chat access "
    "with `/access add @Person` or `/access remove @Person`. "
    "Ordinary group chat, case work and tools are not enabled."
)


@dataclass(frozen=True)
class ChatScope:
    tenant_id: UUID
    instance_id: UUID

    @property
    def store_name(self) -> str:
        return f"filewize-chat-v1-{self.tenant_id.hex}-{self.instance_id.hex}"


class Approval(Contract):
    approved: bool
    label: str = Field(min_length=1, max_length=256)
    activity_at: AwareDatetime
    activity_digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def order(self) -> tuple[datetime, bool, str]:
        # A revocation wins a timestamp tie; replayed older grants cannot revive it.
        return self.activity_at, not self.approved, self.activity_digest


class AccessState(Contract):
    schema_version: Literal["1"] = "1"
    tenant_id: UUID
    instance_id: UUID
    manager_id: UUID
    people: dict[UUID, Approval] = Field(default_factory=dict)


class StatePort(Protocol):
    async def get(self) -> StateStore: ...
    async def get_item(self, key: str) -> StateStoreItem | None: ...
    async def create_item(self, key: str, value: JSONObject) -> StateStoreItemRef: ...
    async def set_item(
        self, key: str, value: JSONObject, *, if_match: str | None = None
    ) -> StateStoreItemRef: ...


StoreFactory = Callable[[ChatScope], AbstractAsyncContextManager[StatePort]]


def native_store_factory(endpoint: str) -> StoreFactory:
    @asynccontextmanager
    async def open_store(scope: ChatScope):
        # The SDK otherwise silently selects sandbox-local files outside Foundry.
        if not os.environ.get("FOUNDRY_HOSTING_ENVIRONMENT"):
            raise AgentFailure("chat_access_hosted_storage_required")
        store = await FoundryStateStore.get_or_create(
            scope.store_name, endpoint=endpoint, user_isolation=False, item_ttl_seconds=-1
        )
        async with store:
            properties = await store.get()
            if properties.user_isolation or properties.item_ttl_seconds != -1:
                raise AgentFailure("chat_access_storage_scope_invalid")
            yield store

    return open_store


class AccessStore:
    def __init__(self, factory: StoreFactory, manager_id: UUID):
        self.factory, self.manager_id = factory, manager_id

    async def _read(self, port: StatePort, scope: ChatScope) -> tuple[AccessState, str | None]:
        item = await port.get_item(STATE_KEY)
        if item is None:
            return AccessState(
                tenant_id=scope.tenant_id,
                instance_id=scope.instance_id,
                manager_id=self.manager_id,
            ), None
        try:
            state = AccessState.model_validate(item.value)
            if (
                state.tenant_id != scope.tenant_id
                or state.instance_id != scope.instance_id
                or state.manager_id != self.manager_id
                or self.manager_id in state.people
                or not item.etag
            ):
                raise ValueError
        except (ValidationError, ValueError):
            raise AgentFailure("chat_access_state_invalid") from None
        return state, item.etag

    async def read(self, scope: ChatScope) -> AccessState:
        async with asyncio.timeout(15), self.factory(scope) as port:
            state, _etag = await self._read(port, scope)
            return state

    async def change(
        self, scope: ChatScope, person: UUID, change: Approval
    ) -> Literal["changed", "unchanged", "stale"]:
        if person == self.manager_id:
            raise AgentFailure("chat_access_manager_immutable")
        async with asyncio.timeout(15), self.factory(scope) as port:
            for _attempt in range(4):
                state, etag = await self._read(port, scope)
                previous = state.people.get(person)
                if previous is not None and change.order <= previous.order:
                    return "unchanged" if change.order == previous.order else "stale"
                unchanged = previous is not None and previous.approved == change.approved
                state.people[person] = change
                try:
                    if etag is None:
                        await port.create_item(STATE_KEY, state.model_dump(mode="json"))
                    else:
                        await port.set_item(STATE_KEY, state.model_dump(mode="json"), if_match=etag)
                except (FoundryStorageConflictError, FoundryStoragePreconditionError):
                    continue
                return (
                    "unchanged"
                    if unchanged or previous is None and not change.approved
                    else ("changed")
                )
        raise AgentFailure("chat_access_concurrent_update")


def display_label(value: str) -> str:
    value = "".join(char for char in value if char.isprintable())[:256]
    return re.sub(r"([\\`*_[\]()|])", r"\\\1", html.escape(value, quote=False))


async def mention_target(context: TurnContext, remainder: str, tenant_id: UUID) -> tuple[UUID, str]:
    activity = context.activity
    mentions = [
        mention
        for mention in activity.get_mentions()
        if mention.mentioned is not None
        and activity.recipient is not None
        and mention.mentioned.id != activity.recipient.id
    ]
    if len(mentions) != 1:
        raise AgentFailure("chat_access_people_picker_required")
    mention = mentions[0]
    person = mention.mentioned
    if (
        person is None
        or not person.id
        or person.role not in (None, "user")
        or not mention.text
        or not re.fullmatch(r"<at>[^<>]+</at>", mention.text)
        or remainder != mention.text
    ):
        raise AgentFailure("chat_access_people_picker_required")
    connector = context.services.get(ConnectorClientBase)
    conversation = activity.conversation
    if connector is None or conversation is None:
        raise AgentFailure("chat_access_directory_lookup_unavailable")
    try:
        async with asyncio.timeout(15):
            member = await connector.conversations.get_conversation_member(
                conversation.id, person.id
            )
    except (AzureError, TimeoutError):
        raise AgentFailure("chat_access_directory_lookup_unavailable") from None
    try:
        directory_id = UUID(member.aad_object_id)
        if (
            member.id != person.id
            or getattr(member, "tenant_id", None) not in (None, str(tenant_id))
            or person.aad_object_id is not None
            and UUID(person.aad_object_id) != directory_id
        ):
            raise ValueError
        label = member.name
        if not isinstance(label, str) or not label.strip() or len(label) > 256:
            raise ValueError
    except (ValueError, TypeError):
        raise AgentFailure("chat_access_directory_identity_mismatch") from None
    return directory_id, label


class ChatAccess:
    def __init__(self, store: AccessStore, tenant_id: UUID):
        self.store, self.tenant_id = store, tenant_id

    async def respond(
        self, context: TurnContext, principal: Principal, *, group_admin: bool = False
    ) -> bool:
        if principal.tenant_id != self.tenant_id:
            raise AgentFailure("tenant_not_authorized")
        text = (TurnContext.remove_recipient_mention(context.activity) or "").strip()
        match = COMMAND.search(text)
        name = " ".join(match[1].lower().split()) if match else None
        remainder = (match[2] or "").strip() if match else ""
        manager = principal.actor_id == self.store.manager_id
        if group_admin and name not in {"access add", "access remove"}:
            await context.send_activity(GROUP_PRIVATE_GUIDANCE)
            return True
        if name is not None and name.startswith("access") and not manager:
            await context.send_activity(MANAGER_ONLY)
            return True
        if manager and name in {"help", "onboarding"} and not remainder:
            await context.send_activity(informational_help())
            return True
        try:
            try:
                instance_id = UUID(context.activity.get_agentic_instance_id())
            except (ValueError, TypeError):
                raise AgentFailure("chat_access_instance_required") from None
            scope = ChatScope(principal.tenant_id, instance_id)
            if not manager:
                approved = (await self.store.read(scope)).people.get(principal.actor_id)
                if approved is None or not approved.approved:
                    await context.send_activity(NOT_APPROVED)
                    return True
            if name in {"help", "onboarding"} and not remainder:
                await context.send_activity(informational_help())
                return True
            if name == "access list" and not remainder:
                state = await self.store.read(scope)
                people = sorted(
                    (entry for entry in state.people.values() if entry.approved),
                    key=lambda entry: entry.label.casefold(),
                )
                lines = "\n".join(f"- {display_label(entry.label)}" for entry in people)
                await context.send_activity(
                    "**Approved to chat**\n"
                    "- You (manager): always have access.\n"
                    + (lines if people else "- No one else has been approved yet.")
                    + "\n\nChat approval does not grant case or tool access."
                )
                return True
            if name in {"access add", "access remove"}:
                try:
                    person, label = await mention_target(context, remainder, principal.tenant_id)
                except AgentFailure as error:
                    if error.args == ("chat_access_people_picker_required",):
                        await context.send_activity(
                            "Choose a person with Teams' **@mention people picker**: "
                            f"`/{name} @Jane Doe`. Typed names, emails and IDs don't grant access."
                        )
                    elif error.args in {
                        ("chat_access_directory_identity_mismatch",),
                        ("chat_access_directory_lookup_unavailable",),
                    }:
                        logger.warning("chat_access_directory_unconfirmed")
                        await context.send_activity(DIRECTORY_UNAVAILABLE)
                    else:
                        raise
                    return True
                if person == self.store.manager_id:
                    await context.send_activity(
                        "You always have access as the manager and cannot be removed."
                    )
                    return True
                timestamp = context.activity.timestamp
                if timestamp is None or timestamp.tzinfo is None:
                    raise AgentFailure("chat_access_command_timestamp_required")
                digest = hashlib.sha256(
                    f"{principal.conversation_id}\0{principal.activity_id}".encode()
                ).hexdigest()
                approved = name == "access add"
                outcome = await self.store.change(
                    scope,
                    person,
                    Approval(
                        approved=approved,
                        label=label,
                        activity_at=timestamp,
                        activity_digest=digest,
                    ),
                )
                person_name = "the mentioned person" if group_admin else display_label(label)
                subject = "The mentioned person" if group_admin else person_name
                if outcome == "stale":
                    reply = "That older request was ignored; a newer access decision is retained."
                elif approved:
                    reply = (
                        f"Approved {person_name} to chat."
                        if outcome == "changed"
                        else f"{subject} is already approved to chat."
                    )
                else:
                    reply = (
                        f"Removed chat access for {person_name}."
                        if outcome == "changed"
                        else f"{subject} is not approved to chat."
                    )
                await context.send_activity(reply + " Case and tool permissions are unchanged.")
                return True
            if not manager or collaboration_setting("ENABLED") != "true":
                await context.send_activity(TOOLS_DISABLED + " Run `/help` to see how I work.")
                return True
            # Manager chat approval does not bypass the existing protected host,
            # case/current-owner/version and explicit resource/effect checks.
            return False
        except (FoundryStorageError, AzureError, TimeoutError, AgentFailure):
            logger.warning("chat_access_unconfirmed")
            await context.send_activity(STORAGE_UNAVAILABLE)
            return True
