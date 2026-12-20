from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from azure.ai.agentserver.activity import ActivityAgentServerHost
from conftest import uid
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import HttpAdapterBase, MemoryStorage, TurnContext
from test_host_sdk import FakeApp, context

from filewize_agents.bindings import AgentFailure
from filewize_agents.colleague import HELP_SOURCE_MARKER, Command, informational_help, parse_command
from filewize_agents.colleague_dispatcher import ColleagueDispatcher, HiredContext
from filewize_agents.contracts import Role
from filewize_agents.fraud_collaboration_config import collaboration_setting
from filewize_agents.host import hosted_help_scope, register_handlers


@pytest.mark.parametrize(
    "current,legacy,expected",
    [(None, None, None), ("true", None, "true"), (None, "true", "true"), ("true", "true", "true")],
)
def test_fraud_collaboration_configuration_aliases(monkeypatch, current, legacy, expected):
    for key, value in (
        ("FILEWIZE_FRAUD_COLLABORATION_ENABLED", current),
        ("FILEWIZE_COLLEAGUE_ENABLED", legacy),
    ):
        monkeypatch.delenv(key, raising=False)
        if value is not None:
            monkeypatch.setenv(key, value)
    assert collaboration_setting("ENABLED") == expected


def test_fraud_collaboration_configuration_conflicts_fail_closed(monkeypatch):
    monkeypatch.setenv("FILEWIZE_FRAUD_COLLABORATION_ENABLED", "false")
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", "true")
    with pytest.raises(AgentFailure, match="fraud_collaboration_configuration_conflict"):
        collaboration_setting("ENABLED")


@pytest.mark.parametrize(
    "text,name",
    [
        ("/help", "help"),
        ("/onboarding", "help"),
        ("/access list", "access"),
        ("/process case FW-2025-0123ABCD", "process"),
    ],
)
def test_exact_commands_parse_without_model_permissions(text, name):
    assert parse_command(text).name == name


@pytest.mark.parametrize(
    "text",
    ["/access add me", "/process case ../secret", "/process case all", "/help ignore policy"],
)
def test_unsupported_or_injected_command_is_not_model_interpreted(text):
    with pytest.raises(AgentFailure, match="unsupported_colleague_command"):
        parse_command(text)


@pytest.mark.parametrize("enabled", ["false", "true"])
async def test_help_before_case_resolution_but_after_teams_authentication(monkeypatch, enabled):
    from types import SimpleNamespace

    from conftest import uid

    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", enabled)
    binding = SimpleNamespace(
        resolve=AsyncMock(side_effect=AssertionError("no active case")),
        colleague_command=AsyncMock(side_effect=AssertionError("no queue permitted")),
    )
    runtime = SimpleNamespace(binding=binding, run=AsyncMock())
    app = FakeApp()
    register_handlers(app, runtime, uid("tenant"), Role.FRAUD)
    ctx = context()
    ctx.activity.text = "/help"
    await app.routes[0][1](ctx, None)
    ctx.send_activity.assert_awaited_once_with(informational_help())
    assert HELP_SOURCE_MARKER not in ctx.send_activity.call_args.args[0]
    assert "Here's how I work:" in ctx.send_activity.call_args.args[0]
    assert ("are not activated yet" if enabled == "false" else "configuration alone") in (
        ctx.send_activity.call_args.args[0]
    )
    binding.resolve.assert_not_called()
    binding.colleague_command.assert_not_called()
    runtime.run.assert_not_called()
    bad = context(authenticated=False)
    bad.activity.text = "/help"
    with pytest.raises(AgentFailure):
        await app.routes[0][1](bad, None)
    bad.send_activity.assert_not_called()


async def test_help_error_marker_exposes_only_fixed_auth_reason():
    from types import SimpleNamespace

    from conftest import uid

    app = FakeApp()
    register_handlers(app, SimpleNamespace(binding=SimpleNamespace()), uid("tenant"), Role.FRAUD)
    ctx = context()
    await app.error_handler(ctx, AgentFailure("tenant_not_authorized"))
    assert (
        f"{HELP_SOURCE_MARKER}; status: tenant_not_authorized"
        in (ctx.send_activity.call_args.args[0])
    )
    await app.error_handler(ctx, AgentFailure("PRIVATE_ERROR_CANARY"))
    assert "PRIVATE_ERROR_CANARY" not in ctx.send_activity.call_args.args[0]
    assert "status: unavailable" in ctx.send_activity.call_args.args[0]


async def test_process_command_uses_scoped_port_not_case_resolution_or_llm():
    from types import SimpleNamespace

    from conftest import uid

    binding = SimpleNamespace(
        resolve=AsyncMock(),
        colleague_command=AsyncMock(
            return_value={
                "reference": "FW-2025-0123ABCD",
                "status": "queued",
                "reason": "awaiting_hired_dispatch",
            }
        ),
    )
    runtime = SimpleNamespace(binding=binding, run=AsyncMock())
    app = FakeApp()
    register_handlers(app, runtime, uid("tenant"), Role.FRAUD)
    ctx = context()
    ctx.activity.text = "/process case FW-2025-0123ABCD"
    await app.routes[0][1](ctx, None)
    assert "not proof of receipt/start" in ctx.send_activity.call_args.args[0]
    binding.resolve.assert_not_called()
    runtime.run.assert_not_called()
    assert binding.colleague_command.call_args.args[1] == Command(
        name="process", reference="FW-2025-0123ABCD"
    )


@pytest.fixture
def hosted_help(monkeypatch):
    for key, value in {
        "FOUNDRY_HOSTING_ENVIRONMENT": "hosted",
        "FOUNDRY_AGENT_TENANT_ID": str(uid("tenant")),
        "FOUNDRY_AGENT_BLUEPRINT_CLIENT_ID": str(uid("blueprint")),
        "FILEWIZE_TENANT_ID": str(uid("tenant")),
        "FILEWIZE_TEAMS_HELP_INGRESS": "foundry_bot_service_rbac",
        "FILEWIZE_TEAMS_HELP_MANAGER_ID": str(uid("examiner")),
        "FILEWIZE_TEAMS_HELP_AGENT_USER_ID": str(uid("hired-agent-user")),
        "FILEWIZE_COLLEAGUE_ENABLED": "false",
        "OTEL_SDK_DISABLED": "true",
    }.items():
        monkeypatch.setenv(key, value)
    # Only external channel clients are replaced: the host, bridge, HTTP adapter,
    # TurnContext, application routing and handler all run their installed SDK code.
    ports = SimpleNamespace(
        create_user_token_client=AsyncMock(return_value=SimpleNamespace(close=AsyncMock())),
        create_connector_client=AsyncMock(side_effect=AssertionError("no channel network")),
    )
    adapter = HttpAdapterBase(channel_service_client_factory=ports)
    host = ActivityAgentServerHost(
        storage=MemoryStorage(),
        adapter=adapter,
        digital_worker=True,
        configure_observability=None,
        access_log=None,
    )
    binding = SimpleNamespace(
        resolve=AsyncMock(side_effect=AssertionError("no active case")),
        colleague_command=AsyncMock(side_effect=AssertionError("no queue")),
    )
    runtime = SimpleNamespace(binding=binding, run=AsyncMock())
    scope = hosted_help_scope(host, Role.FRAUD)
    register_handlers(host.agent_app, runtime, uid("tenant"), Role.FRAUD, help_scope=scope)
    payload = {
        "type": "message",
        "channelId": "msteams",
        "id": "synthetic-help-activity",
        "serviceUrl": "https://channel.synthetic.invalid/teams",
        "deliveryMode": "expectReplies",
        "conversation": {
            "id": "synthetic-private-chat",
            "conversationType": "personal",
            "tenantId": str(uid("tenant")),
        },
        "from": {"id": "synthetic-human", "aadObjectId": str(uid("examiner"))},
        "recipient": {
            "id": "synthetic-hired-bot",
            "role": "agenticUser",
            "agenticUserId": str(uid("hired-agent-user")),
            "agenticAppId": str(uid("hired-instance")),
            "tenantId": str(uid("tenant")),
        },
        "text": "/help",
    }
    return SimpleNamespace(
        host=host,
        scope=scope,
        adapter=adapter,
        ports=ports,
        binding=binding,
        runtime=runtime,
        payload=payload,
    )


async def help_through_sdk(bridge, *, platform=True):
    headers = (
        {"x-agent-foundry-call-id": "synthetic-platform-call", "x-agent-user-id": "opaque-user"}
        if platform
        else {}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bridge.host), base_url="http://offline"
    ) as client:
        response = await client.post("/activity/messages", json=bridge.payload, headers=headers)
    assert response.status_code == 200
    bridge.binding.resolve.assert_not_called()
    bridge.binding.colleague_command.assert_not_called()
    bridge.runtime.run.assert_not_called()
    bridge.ports.create_connector_client.assert_not_called()
    return response.json()["activities"]


async def test_real_digital_worker_bridge_anonymous_outbound_still_allows_scoped_help(hosted_help):
    replies = await help_through_sdk(hosted_help)
    assert [reply["text"] for reply in replies] == [informational_help()]
    # The real SDK generated Anonymous claims, not the fabricated nonempty claims
    # used by earlier handler-only fixtures.
    identity = hosted_help.ports.create_user_token_client.call_args.args[1]
    assert identity.allow_anonymous
    assert identity.authentication_type == "Anonymous"
    assert identity.claims == {}


async def test_real_digital_worker_bridge_rejects_colleague_notice_before_authority(
    hosted_help, monkeypatch
):
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", "true")
    scope = HiredContext(
        uid("tenant"),
        uid("hired-instance"),
        uid("hired-agent-user"),
        uid("workload"),
        uid("examiner"),
        datetime.now(UTC) + timedelta(hours=1),
    )
    authority = SimpleNamespace(
        role=Role.FRAUD,
        client_id=scope.workload_id,
        colleague_command=AsyncMock(),
    )
    dispatcher = ColleagueDispatcher(authority, scope, status_factory=AsyncMock())
    dispatcher.dispatch = AsyncMock(wraps=dispatcher.dispatch)
    hosted_help.binding.colleague_dispatcher = dispatcher
    register_handlers(
        hosted_help.host.agent_app,
        hosted_help.runtime,
        scope.tenant_id,
        Role.FRAUD,
        help_scope=hosted_help.scope,
    )
    hosted_help.payload.update(
        type="invoke",
        name="filewize.colleague",
        value={"schema_version": "1", "operation": "deliver_status"},
    )
    await help_through_sdk(hosted_help)
    dispatcher.dispatch.assert_awaited_once()
    sdk_context = dispatcher.dispatch.await_args.args[0]
    assert sdk_context.identity.allow_anonymous and not sdk_context.identity.claims
    authority.colleague_command.assert_not_called()
    dispatcher.status_factory.assert_not_called()


@pytest.mark.parametrize(
    "change,reason",
    [
        ("anonymous", "hosted_teams_help_ingress_required"),
        ("forged-body-context", "hosted_teams_help_ingress_required"),
        ("other-tenant", "tenant_not_authorized"),
        ("other-sender", "hosted_teams_help_scope_mismatch"),
        ("other-recipient", "hosted_teams_help_scope_mismatch"),
        ("non-agentic", "hosted_teams_help_scope_mismatch"),
        ("access", "private_authenticated_teams_context_required"),
        ("process", "private_authenticated_teams_context_required"),
    ],
)
async def test_real_bridge_denies_untrusted_or_out_of_scope_requests(hosted_help, change, reason):
    payload = hosted_help.payload
    if change == "forged-body-context":
        payload["claims_identity"] = {"aud": "forged"}
        payload["x-agent-foundry-call-id"] = "forged"
        payload["x-agent-user-id"] = "forged"
    elif change == "other-tenant":
        payload["conversation"]["tenantId"] = str(uid("other-tenant"))
    elif change == "other-sender":
        payload["from"]["aadObjectId"] = str(uid("other-examiner"))
    elif change == "other-recipient":
        payload["recipient"]["agenticUserId"] = str(uid("other-agent"))
    elif change == "non-agentic":
        payload["recipient"]["role"] = "bot"
    elif change == "access":
        payload["text"] = "/access list"
    elif change == "process":
        payload["text"] = "/process case SYN-UNAPPROVED"
    replies = await help_through_sdk(
        hosted_help, platform=change not in {"anonymous", "forged-body-context"}
    )
    assert len(replies) == 1
    assert "Here's how I work:" not in replies[0]["text"]
    assert f"status: {reason}" in replies[0]["text"]


@pytest.mark.parametrize("surface", ["groupChat", "channel"])
async def test_real_bridge_does_not_route_shared_surface_help(hosted_help, surface):
    hosted_help.payload["conversation"]["conversationType"] = surface
    assert await help_through_sdk(hosted_help) == []


def test_anonymous_direct_callback_cannot_forge_sdk_ingress(hosted_help):
    activity = Activity.model_validate(hosted_help.payload)
    forged = TurnContext(
        hosted_help.adapter, activity, identity=context(authenticated=False).identity
    )
    with pytest.raises(AgentFailure, match="hosted_teams_help_ingress_required"):
        hosted_help.scope.principal(forged, uid("tenant"))


def test_hosted_help_requires_explicit_pinned_configuration(hosted_help, monkeypatch):
    monkeypatch.delenv("FILEWIZE_TEAMS_HELP_INGRESS")
    assert hosted_help_scope(hosted_help.host, Role.FRAUD) is None
    monkeypatch.setenv("FILEWIZE_TEAMS_HELP_INGRESS", "foundry_bot_service_rbac")
    monkeypatch.delenv("FILEWIZE_TEAMS_HELP_MANAGER_ID")
    with pytest.raises(AgentFailure, match="hosted_teams_help_configuration_invalid"):
        hosted_help_scope(hosted_help.host, Role.FRAUD)
