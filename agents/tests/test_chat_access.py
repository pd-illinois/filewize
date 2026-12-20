import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core.storage import (
    FoundryStorageApiError,
    FoundryStorageConflictError,
    FoundryStoragePreconditionError,
)
from azure.core.exceptions import AzureError
from conftest import uid
from microsoft_agents.hosting.core import ConnectorClientBase, MemoryStorage
from test_colleague_commands import help_through_sdk
from test_colleague_commands import hosted_help as hosted_help

from filewize_agents.bindings import AgentFailure
from filewize_agents.chat_access import (
    DIRECTORY_UNAVAILABLE,
    GROUP_PRIVATE_GUIDANCE,
    MANAGER_ONLY,
    NOT_APPROVED,
    STATE_KEY,
    STORAGE_UNAVAILABLE,
    AccessStore,
    Approval,
    ChatAccess,
    ChatScope,
    native_store_factory,
)
from filewize_agents.colleague import informational_help
from filewize_agents.contracts import Role
from filewize_agents.host import register_handlers


class SharedStateBackend:
    """Fake external durable port shared by independent replica clients."""

    def __init__(self):
        self.items = {}
        self.version = 0
        self.failure = None

    @asynccontextmanager
    async def open(self, scope):
        if self.failure:
            raise self.failure
        yield ReplicaStateClient(self, scope.store_name)


class ReplicaStateClient:
    def __init__(self, backend, name):
        self.backend, self.name = backend, name

    async def get_item(self, key):
        snapshot = deepcopy(self.backend.items.get((self.name, key)))
        await asyncio.sleep(0)
        return snapshot

    async def create_item(self, key, value):
        if (self.name, key) in self.backend.items:
            raise FoundryStorageConflictError("synthetic-conflict")
        return await self.set_item(key, value)

    async def set_item(self, key, value, *, if_match=None):
        item = self.backend.items.get((self.name, key))
        if if_match is not None and (item is None or item.etag != if_match):
            raise FoundryStoragePreconditionError("synthetic-etag-conflict")
        self.backend.version += 1
        self.backend.items[(self.name, key)] = SimpleNamespace(
            value=deepcopy(value), etag=str(self.backend.version)
        )
        return SimpleNamespace(etag=str(self.backend.version))


@pytest.fixture
def hosted_chat(hosted_help):
    bridge = hosted_help
    bridge.host = ActivityAgentServerHost(
        storage=MemoryStorage(),
        adapter=bridge.adapter,
        digital_worker=True,
        configure_observability=None,
        access_log=None,
    )
    bridge.backend = SharedStateBackend()
    bridge.store = AccessStore(bridge.backend.open, uid("examiner"))
    bridge.access = ChatAccess(bridge.store, uid("tenant"))
    bridge.directory = AsyncMock(
        return_value=SimpleNamespace(
            id="29:synthetic-jane",
            aad_object_id=str(uid("jane")),
            name="Jane Doe",
            tenant_id=str(uid("tenant")),
        )
    )
    connector = Mock(
        spec=ConnectorClientBase,
        conversations=SimpleNamespace(get_conversation_member=bridge.directory),
    )

    class DirectoryPort:
        async def on_turn(self, context, next_turn):
            context.services.set(ConnectorClientBase, connector)
            await next_turn(context)

    bridge.adapter.use(DirectoryPort())
    register_handlers(
        bridge.host.agent_app,
        bridge.runtime,
        uid("tenant"),
        Role.FRAUD,
        help_scope=bridge.scope,
        chat_access=bridge.access,
    )

    production_error_handler = bridge.adapter.on_turn_error
    bridge.errors = []

    @bridge.host.agent_app.error
    async def record_handler_error(context, error):
        bridge.errors.append(error)
        await production_error_handler(context, error)

    bridge.payload["timestamp"] = "2026-11-18T19:00:00Z"
    return bridge


def command(bridge, text, *, actor="examiner", mentioned=False, seconds=0):
    bridge.payload["text"] = text
    bridge.payload["from"]["aadObjectId"] = str(uid(actor))
    bridge.payload["id"] = f"synthetic-{actor}-{seconds}-{text[:20]}"
    bridge.payload["timestamp"] = (
        datetime(2026, 11, 18, 19, tzinfo=UTC) + timedelta(seconds=seconds)
    ).isoformat()
    bridge.payload["entities"] = (
        [
            {
                "type": "mention",
                "text": "<at>Jane Doe</at>",
                "mentioned": {"id": "29:synthetic-jane", "name": "Jane Doe"},
            }
        ]
        if mentioned
        else []
    )


async def reply(bridge):
    replies = await help_through_sdk(bridge)
    assert not bridge.errors
    assert len(replies) == 1
    return replies[0]["text"]


@pytest.mark.parametrize("text", ["/help", "/onboarding", "Hi Fraud /HELP"])
async def test_manager_friendly_help_and_alias_without_state_or_protected_calls(hosted_chat, text):
    hosted_chat.backend.failure = FoundryStorageApiError("PRIVATE_STORAGE_CANARY", status_code=403)
    command(hosted_chat, text)
    assert await reply(hosted_chat) == informational_help()
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()
    assert "**Access**" in informational_help()
    assert "**Tools**" in informational_help()
    assert "mailbox processing and unrestricted SharePoint access are not enabled" in (
        informational_help()
    )
    assert "Source marker:" not in informational_help()


async def test_real_host_manager_grants_lists_revokes_and_enforces_every_turn(hosted_chat):
    command(hosted_chat, "/help", actor="jane")
    assert await reply(hosted_chat) == NOT_APPROVED
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True, seconds=1)
    assert "Approved Jane Doe to chat" in await reply(hosted_chat)
    hosted_chat.directory.assert_awaited_once_with("synthetic-private-chat", "29:synthetic-jane")
    command(hosted_chat, "/access list", seconds=2)
    assert "- Jane Doe" in await reply(hosted_chat)
    command(hosted_chat, "/onboarding", actor="jane", seconds=3)
    assert await reply(hosted_chat) == informational_help()
    command(hosted_chat, "/access remove <at>Jane Doe</at>", mentioned=True, seconds=4)
    assert "Removed chat access" in await reply(hosted_chat)
    command(hosted_chat, "/help", actor="jane", seconds=5)
    assert await reply(hosted_chat) == NOT_APPROVED


@pytest.mark.parametrize(
    "text",
    ["/access list", "/access add <at>Jane Doe</at>", "/access remove <at>Jane Doe</at>"],
)
async def test_nonmanager_cannot_read_or_change_membership(hosted_chat, text):
    command(hosted_chat, text, actor="jane", mentioned=True)
    assert await reply(hosted_chat) == MANAGER_ONLY
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [
        "/access add Jane Doe",
        "/access add jane@example.invalid",
        f"/access add {uid('jane')}",
        "/access add <at>Jane Doe</at>",
    ],
)
async def test_plain_names_ids_and_forged_markup_do_not_grant_access(hosted_chat, text):
    command(hosted_chat, text)
    assert "people picker" in await reply(hosted_chat)
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


@pytest.mark.parametrize("kind", ["mismatched-id", "other-tenant", "body-aad-spoof", "wrong-text"])
async def test_people_picker_is_bound_to_directory_result_and_command(hosted_chat, kind):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    member = hosted_chat.directory.return_value
    if kind == "mismatched-id":
        member.id = "29:other-person"
    elif kind == "other-tenant":
        member.tenant_id = str(uid("other-tenant"))
    elif kind == "body-aad-spoof":
        hosted_chat.payload["entities"][0]["mentioned"]["aadObjectId"] = str(uid("attacker"))
    else:
        hosted_chat.payload["entities"][0]["text"] = "<at>Different Person</at>"
    response = await reply(hosted_chat)
    assert "Approved Jane Doe" not in response
    assert hosted_chat.backend.items == {}


async def test_manager_cannot_be_revoked(hosted_chat):
    hosted_chat.directory.return_value.aad_object_id = str(uid("examiner"))
    command(hosted_chat, "/access remove <at>Jane Doe</at>", mentioned=True)
    assert "cannot be removed" in await reply(hosted_chat)
    assert hosted_chat.backend.items == {}
    command(hosted_chat, "/help", seconds=1)
    assert await reply(hosted_chat) == informational_help()


async def test_repeated_commands_and_late_grant_replay_cannot_undo_revocation(hosted_chat):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True, seconds=1)
    grant = deepcopy(hosted_chat.payload)
    assert "Approved Jane Doe" in await reply(hosted_chat)
    assert "already approved" in await reply(hosted_chat)
    command(hosted_chat, "/access remove <at>Jane Doe</at>", mentioned=True, seconds=2)
    assert "Removed chat access" in await reply(hosted_chat)
    assert "not approved to chat" in await reply(hosted_chat)
    hosted_chat.payload = grant
    assert "older request was ignored" in await reply(hosted_chat)
    command(hosted_chat, "/help", actor="jane", seconds=3)
    assert await reply(hosted_chat) == NOT_APPROVED


@pytest.mark.parametrize(
    "text", ["/process case SYN-UNAPPROVED", "/colleague {}", "Assess my claim"]
)
async def test_approved_chat_never_escalates_to_case_or_model_tools(hosted_chat, text):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    await reply(hosted_chat)
    command(hosted_chat, text, actor="jane", seconds=1)
    assert "does not grant case or tool access" in await reply(hosted_chat)
    hosted_chat.binding.resolve.assert_not_called()
    hosted_chat.binding.colleague_command.assert_not_called()
    hosted_chat.runtime.run.assert_not_called()


async def test_storage_outage_is_not_empty_success_and_fails_closed(hosted_chat):
    hosted_chat.backend.failure = FoundryStorageApiError("PRIVATE_STORAGE_CANARY", status_code=403)
    command(hosted_chat, "/access list")
    assert await reply(hosted_chat) == STORAGE_UNAVAILABLE
    command(hosted_chat, "/help", actor="jane", seconds=1)
    assert await reply(hosted_chat) == STORAGE_UNAVAILABLE
    command(hosted_chat, "/help", seconds=2)
    assert await reply(hosted_chat) == informational_help()


async def test_replica_clients_share_state_but_tenant_and_instance_do_not(hosted_chat):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    await reply(hosted_chat)
    replica = AccessStore(hosted_chat.backend.open, uid("examiner"))
    scope = ChatScope(uid("tenant"), uid("hired-instance"))
    assert (await replica.read(scope)).people[uid("jane")].approved
    assert not (await replica.read(ChatScope(uid("other-tenant"), scope.instance_id))).people
    assert not (await replica.read(ChatScope(scope.tenant_id, uid("other-instance")))).people


async def test_concurrent_replicas_do_not_lose_unrelated_grants(hosted_chat):
    scope = ChatScope(uid("tenant"), uid("hired-instance"))
    first = AccessStore(hosted_chat.backend.open, uid("examiner"))
    second = AccessStore(hosted_chat.backend.open, uid("examiner"))
    grant = Approval(
        approved=True,
        label="Synthetic Person",
        activity_at=datetime(2026, 11, 18, tzinfo=UTC),
        activity_digest="a" * 64,
    )
    await asyncio.gather(
        first.change(scope, uid("jane"), grant),
        second.change(scope, uid("another-person"), grant),
    )
    assert set((await first.read(scope)).people) == {uid("jane"), uid("another-person")}


async def test_corrupt_cross_scope_state_is_not_treated_as_approved(hosted_chat):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    await reply(hosted_chat)
    key = ChatScope(uid("tenant"), uid("hired-instance")).store_name, STATE_KEY
    hosted_chat.backend.items[key].value["tenant_id"] = str(uid("other-tenant"))
    command(hosted_chat, "/help", actor="jane", seconds=1)
    assert await reply(hosted_chat) == STORAGE_UNAVAILABLE


async def test_native_store_never_falls_back_to_local_files(monkeypatch):
    monkeypatch.delenv("FOUNDRY_HOSTING_ENVIRONMENT", raising=False)
    factory = native_store_factory("https://fabricated.services.ai.azure.com/api/projects/test")
    with pytest.raises(AgentFailure, match="chat_access_hosted_storage_required"):
        async with factory(ChatScope(uid("tenant"), uid("hired-instance"))):
            pytest.fail("A local file is not a durable hosted allowlist")


async def test_manager_help_does_not_depend_on_storage_instance_binding(hosted_chat):
    command(hosted_chat, "/help")
    hosted_chat.payload["recipient"].pop("agenticAppId")
    assert await reply(hosted_chat) == informational_help()


async def test_directory_failure_is_explicit_redacted_and_does_not_write(hosted_chat):
    hosted_chat.directory.side_effect = AzureError("PRIVATE_DIRECTORY_CANARY")
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    assert await reply(hosted_chat) == DIRECTORY_UNAVAILABLE
    assert hosted_chat.backend.items == {}


@pytest.mark.parametrize(
    "isolated,ttl,valid", [(False, -1, True), (True, -1, False), (False, 2592000, False)]
)
async def test_native_adapter_requires_shared_indefinite_hosted_state(
    monkeypatch, isolated, ttl, valid
):
    monkeypatch.setenv("FOUNDRY_HOSTING_ENVIRONMENT", "synthetic-hosted")
    endpoint = "https://fabricated.services.ai.azure.com/api/projects/test"
    scope = ChatScope(uid("tenant"), uid("hired-instance"))
    store = Mock()
    store.get = AsyncMock(
        return_value=SimpleNamespace(user_isolation=isolated, item_ttl_seconds=ttl)
    )
    store.__aenter__ = AsyncMock(return_value=store)
    store.__aexit__ = AsyncMock(return_value=False)
    create = AsyncMock(return_value=store)
    monkeypatch.setattr("filewize_agents.chat_access.FoundryStateStore.get_or_create", create)
    factory = native_store_factory(endpoint)
    if valid:
        async with factory(scope) as bound:
            assert bound is store
    else:
        with pytest.raises(AgentFailure, match="chat_access_storage_scope_invalid"):
            async with factory(scope):
                pytest.fail("Incompatible state must not be used")
    create.assert_awaited_once_with(
        scope.store_name, endpoint=endpoint, user_isolation=False, item_ttl_seconds=-1
    )
    store.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("change", ["anonymous", "forged-body", "cross-tenant", "wrong-recipient"])
async def test_chat_binding_preserves_real_host_trust_and_tenant_guards(hosted_chat, change):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    if change == "forged-body":
        hosted_chat.payload["claims_identity"] = {"authenticated": True}
        hosted_chat.payload["x-agent-foundry-call-id"] = "forged"
        hosted_chat.payload["x-agent-user-id"] = "forged"
    elif change == "cross-tenant":
        hosted_chat.payload["conversation"]["tenantId"] = str(uid("other-tenant"))
    elif change == "wrong-recipient":
        hosted_chat.payload["recipient"]["agenticUserId"] = str(uid("other-agent"))
    replies = await help_through_sdk(
        hosted_chat, platform=change not in {"anonymous", "forged-body"}
    )
    assert len(hosted_chat.errors) == 1
    assert "No successful outcome is implied" in replies[0]["text"]
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


@pytest.mark.parametrize("surface", ["groupChat", "channel"])
async def test_chat_binding_does_not_enable_shared_surfaces(hosted_chat, surface):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    hosted_chat.payload["conversation"]["conversationType"] = surface
    assert await help_through_sdk(hosted_chat) == []
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


async def test_multiple_picker_targets_do_not_grant_anyone(hosted_chat):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    hosted_chat.payload["entities"].append(
        {"type": "mention", "text": "<at>Another</at>", "mentioned": {"id": "29:another"}}
    )
    assert "people picker" in await reply(hosted_chat)
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


def addressed_group(bridge, text, *, actor="examiner", mentioned=False, seconds=0):
    command(
        bridge, f"<at>Filewize Fraud</at> {text}", actor=actor, mentioned=mentioned, seconds=seconds
    )
    bridge.payload["conversation"]["conversationType"] = "groupChat"
    bridge.payload["conversation"]["id"] = "synthetic-group-chat"
    bridge.payload["entities"].insert(
        0,
        {
            "type": "mention",
            "text": "<at>Filewize Fraud</at>",
            "mentioned": {
                "id": bridge.payload["recipient"]["id"],
                "name": "Filewize Fraud",
            },
        },
    )


async def test_screenshot_group_bot_and_person_mentions_administer_before_group_gate(hosted_chat):
    addressed_group(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    result = await reply(hosted_chat)
    assert result == (
        "Approved the mentioned person to chat. Case and tool permissions are unchanged."
    )
    assert "Jane" not in result and str(uid("jane")) not in result
    hosted_chat.directory.assert_awaited_once_with("synthetic-group-chat", "29:synthetic-jane")
    hosted_chat.payload["conversation"]["conversationType"] = "personal"
    command(hosted_chat, "/help", actor="jane", seconds=1)
    assert await reply(hosted_chat) == informational_help()
    addressed_group(hosted_chat, "/access remove <at>Jane Doe</at>", mentioned=True, seconds=2)
    assert await reply(hosted_chat) == (
        "Removed chat access for the mentioned person. Case and tool permissions are unchanged."
    )
    hosted_chat.payload["conversation"]["conversationType"] = "personal"
    command(hosted_chat, "/help", actor="jane", seconds=3)
    assert await reply(hosted_chat) == NOT_APPROVED


@pytest.mark.parametrize(
    "text",
    [
        "/help",
        "/onboarding",
        "/access list",
        "/process case SYN-GROUP",
        "/colleague {}",
        "Assess it",
    ],
)
async def test_addressed_group_never_returns_help_roster_or_executes_protected_actions(
    hosted_chat, monkeypatch, text
):
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", "true")
    addressed_group(hosted_chat, text)
    assert await reply(hosted_chat) == GROUP_PRIVATE_GUIDANCE
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


async def test_group_list_does_not_disclose_a_preexisting_approved_roster(hosted_chat):
    command(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    await reply(hosted_chat)
    addressed_group(hosted_chat, "/access list", seconds=1)
    result = await reply(hosted_chat)
    assert result == GROUP_PRIVATE_GUIDANCE
    assert "Jane Doe" not in result and str(uid("jane")) not in result


@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_unapproved_group_participant_cannot_administer_chat_approval(hosted_chat, operation):
    addressed_group(
        hosted_chat, f"/access {operation} <at>Jane Doe</at>", actor="jane", mentioned=True
    )
    assert await reply(hosted_chat) == MANAGER_ONLY
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()


@pytest.mark.parametrize("kind", ["extra-person", "cross-tenant", "spoof-aad", "fake-agent"])
async def test_addressed_group_rejects_spoofed_or_extra_human_targets(hosted_chat, kind):
    addressed_group(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    if kind == "extra-person":
        hosted_chat.payload["entities"].append(
            {"type": "mention", "text": "<at>Another</at>", "mentioned": {"id": "29:another"}}
        )
    elif kind == "cross-tenant":
        hosted_chat.directory.return_value.tenant_id = str(uid("other-tenant"))
    elif kind == "spoof-aad":
        hosted_chat.payload["entities"][1]["mentioned"]["aadObjectId"] = str(uid("attacker"))
    else:
        hosted_chat.payload["entities"].append(
            {
                "type": "mention",
                "text": "<at>Filewize Fraud</at>",
                "mentioned": {"id": "29:fake-agent"},
            }
        )
    result = await reply(hosted_chat)
    assert "Approved the mentioned person" not in result
    assert hosted_chat.backend.items == {}


@pytest.mark.parametrize("change", ["anonymous", "cross-tenant", "wrong-recipient"])
async def test_group_administration_retains_real_host_authentication_and_hire_scope(
    hosted_chat, change
):
    addressed_group(hosted_chat, "/access add <at>Jane Doe</at>", mentioned=True)
    if change == "cross-tenant":
        hosted_chat.payload["conversation"]["tenantId"] = str(uid("other-tenant"))
    elif change == "wrong-recipient":
        hosted_chat.payload["recipient"]["agenticUserId"] = str(uid("other-agent"))
    responses = await help_through_sdk(hosted_chat, platform=change != "anonymous")
    assert len(hosted_chat.errors) == 1
    assert "No successful outcome is implied" in responses[0]["text"]
    assert hosted_chat.backend.items == {}
    hosted_chat.directory.assert_not_called()
