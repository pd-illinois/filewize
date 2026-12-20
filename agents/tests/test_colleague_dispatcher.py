import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import uid
from test_host_sdk import FakeApp

from filewize_agents.bindings import AgentFailure
from filewize_agents.colleague_dispatcher import (
    ACTIVITY_NAME,
    ColleagueDispatcher,
    HiredContext,
    bind_status,
)
from filewize_agents.colleague_notifications import PrivateStatus
from filewize_agents.contracts import Role
from filewize_agents.host import register_handlers
from filewize_agents.servicebus_authority import create_binding


def bound(monkeypatch, *, operation="reconcile_pending", status_factory=None):
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", "true")
    scope = HiredContext(
        uid("tenant"),
        uid("hired-instance"),
        uid("hired-user"),
        uid("workload"),
        uid("examiner"),
        datetime.now(UTC) + timedelta(hours=1),
    )
    authority = SimpleNamespace(
        role=Role.FRAUD,
        client_id=scope.workload_id,
        colleague_command=AsyncMock(
            return_value={
                "work": [{"status": "queued", "processing_request": "persisted_dispatch_intent"}],
                "skipped_stale": 0,
                "has_more": False,
                "next_cursor": None,
            }
        ),
    )
    dispatcher = ColleagueDispatcher(authority, scope, status_factory=status_factory)
    runtime = SimpleNamespace(
        binding=SimpleNamespace(
            colleague_dispatcher=dispatcher,
            resolve=AsyncMock(),
        ),
        run=AsyncMock(),
    )
    app = FakeApp()
    register_handlers(app, runtime, scope.tenant_id, Role.FRAUD)
    context = SimpleNamespace(
        identity=SimpleNamespace(allow_anonymous=False, claims={"aud": "offline"}),
        activity=SimpleNamespace(
            type="invoke",
            name=ACTIVITY_NAME,
            value={"schema_version": "1", "operation": operation},
            is_agentic_request=lambda: True,
            get_agentic_tenant_id=lambda: scope.tenant_id,
            get_agentic_instance_id=lambda: scope.instance_id,
            get_agentic_user=lambda: scope.agent_user_id,
        ),
        send_activity=AsyncMock(),
    )
    return app, context, runtime, authority, dispatcher


async def test_host_dispatches_hired_reconciliation_without_model_or_human_proxy(monkeypatch):
    app, context, runtime, authority, _ = bound(monkeypatch)
    assert app.routes[1][0](context)
    await app.routes[1][1](context, None)
    principal, command = authority.colleague_command.call_args.args
    assert principal is None and command.name == "reconcile"
    response = context.send_activity.call_args.args[0]
    assert response.type == "invokeResponse"
    assert response.value.body["processing_intents"] == 1
    assert response.value.body["execution"] == "not_inferred"
    runtime.run.assert_not_called()
    runtime.binding.resolve.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "anonymous",
        "tenant",
        "instance",
        "user",
        "default_workload",
        "expired",
        "disabled",
        "forged_manager",
        "word_action",
        "oversize",
    ],
)
async def test_host_rejects_untrusted_context_or_operation_before_authority(monkeypatch, failure):
    app, context, runtime, authority, dispatcher = bound(monkeypatch)
    if failure == "anonymous":
        context.identity.allow_anonymous = True
    elif failure in {"tenant", "instance", "user"}:
        name = {"tenant": "tenant_id", "instance": "instance_id", "user": "user"}[failure]
        setattr(context.activity, f"get_agentic_{name}", lambda: uid("other"))
    elif failure == "default_workload":
        authority.client_id = uid("definition-default")
    elif failure == "expired":
        from dataclasses import replace

        dispatcher.scope = replace(dispatcher.scope, verified_until=datetime.now(UTC))
    elif failure == "disabled":
        monkeypatch.delenv("FILEWIZE_COLLEAGUE_ENABLED")
    elif failure == "forged_manager":
        context.activity.value["manager_id"] = str(uid("examiner"))
    elif failure == "word_action":
        context.activity.value["operation"] = "edit_word"
    else:
        context.activity.value["private_content"] = "x" * 4097
    with pytest.raises(AgentFailure):
        await app.routes[1][1](context, None)
    authority.colleague_command.assert_not_called()
    runtime.run.assert_not_called()
    context.send_activity.assert_not_called()


@pytest.mark.parametrize("submitted", [False, True])
async def test_host_status_traverses_actual_sender_and_protected_receipt(monkeypatch, submitted):
    app, context, runtime, authority, dispatcher = bound(monkeypatch, operation="deliver_status")
    requests = []

    async def request(method, path, **fields):
        requests.append((method, path, fields))
        if method == "GET":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"userId": str(dispatcher.scope.manager_id)},
                        {"userId": str(dispatcher.scope.agent_user_id)},
                    ]
                },
            )
        return httpx.Response(201, json={"id": "offline-provider-message"})

    dispatcher.status_factory = lambda ctx: PrivateStatus(
        SimpleNamespace(request=request),
        chat_id="approved-chat",
        manager_id=dispatcher.scope.manager_id,
        agent_user_id=dispatcher.scope.agent_user_id,
    )
    authority.colleague_command.side_effect = [
        {
            "notice": {
                "event_id": str(uid("event")),
                "token": str(uid("send-token")),
                "reference": "FW-2025-0123ABCD",
                "status": "queued" if submitted else "started",
                "reason": "claim_submitted" if submitted else "lease_acquired",
                "mode": "send",
            }
        },
        {},
        {},
        {},
    ]
    await app.routes[1][1](context, None)
    calls = authority.colleague_command.call_args_list
    assert [call.args[1].name for call in calls] == [
        "notice_next",
        "notice_check",
        "notice_check",
        "notice_ack",
    ]
    assert all(call.args[0] is None for call in calls)
    assert calls[-1].kwargs["notice"].provider_id == "offline-provider-message"
    payload = requests[-1][2]["json"]
    if submitted:
        (attachment,) = payload["attachments"]
        assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
        assert f'<attachment id="{attachment["id"]}">' in payload["body"]["content"]
        assert f"filewize-event:{uid('event')}" in payload["body"]["content"]
        card = json.loads(attachment["content"])
        assert card["body"][0]["text"] == "New taxpayer claim submitted"
        assert card["body"][1]["facts"][0]["value"] == "FW-2025-0123ABCD"
        assert "actions" not in card
    else:
        assert "have started" in payload["body"]["content"]
    assert context.send_activity.call_args.args[0].value.body["delivery"] == "sent"
    runtime.run.assert_not_called()


async def test_unbound_status_fails_before_claiming_notice(monkeypatch):
    app, context, _, authority, _ = bound(monkeypatch, operation="deliver_status")
    with pytest.raises(AgentFailure, match="hired_token_binding_missing"):
        await app.routes[1][1](context, None)
    authority.colleague_command.assert_not_called()


@pytest.mark.parametrize("prefix", ["FILEWIZE_COLLEAGUE_", "FILEWIZE_FRAUD_COLLABORATION_"])
def test_real_binding_factory_is_opt_in_and_requires_verified_hired_scope(monkeypatch, prefix):
    settings = {
        "FILEWIZE_SERVICEBUS_NAMESPACE": "synthetic.servicebus.windows.net",
        "FILEWIZE_AUTHORITY_REQUEST_QUEUE": "fraud-requests",
        "FILEWIZE_AUTHORITY_REPLY_QUEUE": "fraud-replies",
        "FILEWIZE_AUTHORITY_CLIENT_ID": str(uid("workload")),
        "FILEWIZE_TENANT_ID": str(uid("tenant")),
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FILEWIZE_COLLEAGUE_ENABLED", raising=False)
    monkeypatch.delenv("FILEWIZE_FRAUD_COLLABORATION_ENABLED", raising=False)
    assert create_binding(role=Role.FRAUD).colleague_dispatcher is None
    monkeypatch.setenv(f"{prefix}ENABLED", "true")
    monkeypatch.delenv(f"{prefix}HIRED_INSTANCE_ID", raising=False)
    with pytest.raises(AgentFailure, match="dispatcher_binding_invalid"):
        create_binding(role=Role.FRAUD)
    for field, value in {
        "TENANT_ID": uid("tenant"),
        "HIRED_INSTANCE_ID": uid("hired-instance"),
        "AGENT_USER_ID": uid("hired-user"),
        "WORKLOAD_ID": uid("workload"),
        "MANAGER_ID": uid("examiner"),
        "BINDING_VALID_UNTIL": datetime.now(UTC) + timedelta(hours=1),
    }.items():
        monkeypatch.setenv(f"{prefix}{field}", str(value))
    binding = create_binding(role=Role.FRAUD)
    assert isinstance(binding.colleague_dispatcher, ColleagueDispatcher)
    assert binding.colleague_dispatcher.authority is binding.authority
    assert binding.colleague_dispatcher.status_factory is None
    assert create_binding(role=Role.VERIFICATION).colleague_dispatcher is None


async def test_production_status_binding_uses_public_sdk_hired_provider_then_graph(
    monkeypatch,
):
    from unittest.mock import Mock

    from filewize_agents.colleague_graph import HiredGraph

    app, context, _, authority, dispatcher = bound(monkeypatch, operation="deliver_status")
    provider = SimpleNamespace(get_agentic_user_token=AsyncMock(return_value="offline-token"))
    connections = SimpleNamespace(get_token_provider_from_activity=Mock(return_value=provider))
    sdk_app = SimpleNamespace(auth=SimpleNamespace(connection_manager=connections))
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_PRIVATE_CHAT_ID", "approved-chat")
    bind_status(sdk_app, dispatcher)
    sender = dispatcher.status_factory(context)
    calls = []

    def response(request):
        calls.append(request)
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"id": str(dispatcher.scope.agent_user_id)})
        if request.url.path.endswith("/members"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"userId": str(dispatcher.scope.manager_id)},
                        {"userId": str(dispatcher.scope.agent_user_id)},
                    ]
                },
            )
        return httpx.Response(201, json={"id": "offline-created-message"})

    assert isinstance(sender.graph, HiredGraph)
    sender.graph.transport = httpx.MockTransport(response)
    # Keep the production factory and per-turn SDK binding; substitute only HTTP.
    original = dispatcher.status_factory

    def local_transport(turn):
        result = original(turn)
        result.graph.transport = httpx.MockTransport(response)
        return result

    dispatcher.status_factory = local_transport
    authority.colleague_command.side_effect = [
        {
            "notice": {
                "event_id": str(uid("event")),
                "token": str(uid("send-token")),
                "reference": "FW-2025-0123ABCD",
                "status": "started",
                "mode": "send",
            }
        },
        {},
        {},
        {},
    ]
    await app.routes[1][1](context, None)
    assert len([r for r in calls if r.method == "POST"]) == 1
    provider.get_agentic_user_token.assert_awaited_with(
        str(dispatcher.scope.tenant_id),
        str(dispatcher.scope.instance_id),
        str(dispatcher.scope.agent_user_id),
        ["https://graph.microsoft.com/.default"],
    )
    connections.get_token_provider_from_activity.assert_called_with(
        context.identity,
        context.activity,
    )
    assert authority.colleague_command.call_args.kwargs["notice"].outcome == "sent"
