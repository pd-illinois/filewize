import inspect
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.projects.aio import AIProjectClient
from azure.core.credentials import AccessToken
from conftest import MemoryBinding, ScriptedPlanner, action, make_task, uid
from microsoft_agents.activity import Activity, ChannelAccount, ConversationAccount
from microsoft_agents.hosting.core import ClaimsIdentity

from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import Role
from filewize_agents.host import (
    Settings,
    build_app,
    load_binding,
    principal_from_activity,
    register_handlers,
)
from filewize_agents.model import FoundryPlanner
from filewize_agents.runtime import AgentRuntime

PROJECT = "https://fabricated.services.ai.azure.com/api/projects/synthetic"


class FakeApp:
    def __init__(self):
        self.routes = []
        self.error_handler = None

    def add_route(self, selector, handler, **kwargs):
        self.routes.append((selector, handler))

    def error(self, callback):
        self.error_handler = callback
        return callback


def context(*, surface="personal", actor=None, tenant=None, authenticated=True):
    activity = Activity(
        type="message",
        channelId="msteams",
        id="fabricated-activity",
        conversation=ConversationAccount(
            id="fabricated-conversation",
            conversationType=surface,
            tenantId=str(tenant or uid("tenant")),
        ),
        from_property=ChannelAccount(
            id="fabricated-user", aadObjectId=str(actor or uid("examiner"))
        ),
        text="PRIVATE_MESSAGE_CANARY",
    )
    return SimpleNamespace(
        activity=activity,
        identity=ClaimsIdentity({"aud": "fabricated-agent"}) if authenticated else ClaimsIdentity(),
        send_activity=AsyncMock(),
    )


@pytest.fixture
def configured(monkeypatch):
    values = {
        "FOUNDRY_PROJECT_ENDPOINT": PROJECT,
        "AZURE_AI_MODEL_DEPLOYMENT_NAME": "fabricated-responses-model",
        "FILEWIZE_TENANT_ID": str(uid("tenant")),
        "FILEWIZE_BINDING_FACTORY": "synthetic_binding:create",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.mark.parametrize(
    "key",
    [
        "FOUNDRY_PROJECT_ENDPOINT",
        "AZURE_AI_MODEL_DEPLOYMENT_NAME",
        "FILEWIZE_TENANT_ID",
        "FILEWIZE_BINDING_FACTORY",
    ],
)
def test_missing_configuration_fails_clearly(configured, monkeypatch, key):
    monkeypatch.delenv(key)
    with pytest.raises(AgentFailure, match=f"missing_configuration:{key}"):
        Settings.from_env()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:8000",
        "https://localhost/api/projects/case",
        "https://fabricated.services.ai.azure.com.evil.example/api/projects/case",
        "https://user:password@fabricated.services.ai.azure.com/api/projects/case",
        PROJECT + "?redirect=elsewhere",
    ],
)
def test_model_credentials_cannot_be_sent_to_localhost_or_unrelated_hosts(
    configured,
    monkeypatch,
    endpoint,
):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", endpoint)
    with pytest.raises(AgentFailure, match="invalid_commercial_foundry_endpoint"):
        Settings.from_env()


def test_missing_binding_never_defaults_to_simulated_success(configured):
    with pytest.raises(ModuleNotFoundError):
        load_binding(Settings.from_env(), Role.FRAUD)


def test_notification_sender_is_optional_but_validated(configured, monkeypatch):
    assert Settings.from_env().notification_sender is None
    monkeypatch.setenv("FILEWIZE_NOTIFICATION_SENDER", "sender@example.invalid")
    assert Settings.from_env().notification_sender == "sender@example.invalid"
    monkeypatch.setenv("FILEWIZE_NOTIFICATION_SENDER", "not-an-email")
    with pytest.raises(AgentFailure, match="invalid_notification_sender"):
        Settings.from_env()


def test_notification_human_senders_are_optional_deduplicated_and_validated(
    configured, monkeypatch
):
    assert Settings.from_env().notification_human_senders == ()
    monkeypatch.setenv(
        "FILEWIZE_NOTIFICATION_HUMAN_SENDERS",
        "a@example.invalid, b@example.invalid,a@example.invalid",
    )
    assert Settings.from_env().notification_human_senders == (
        "a@example.invalid",
        "b@example.invalid",
    )
    monkeypatch.setenv("FILEWIZE_NOTIFICATION_HUMAN_SENDERS", "a@example.invalid,not-an-email")
    with pytest.raises(AgentFailure, match="invalid_notification_human_senders"):
        Settings.from_env()


def test_production_entrypoint_cannot_start_local_agent_runtime(monkeypatch):
    monkeypatch.delenv("FOUNDRY_HOSTING_ENVIRONMENT", raising=False)
    with pytest.raises(AgentFailure, match="foundry_hosted_runtime_required"):
        build_app(Role.FRAUD)


@pytest.mark.parametrize("surface", ["groupChat", "channel"])
def test_shared_teams_surfaces_are_not_authorized_case_context(surface):
    with pytest.raises(AgentFailure, match="private_authenticated_teams_context_required"):
        principal_from_activity(context(surface=surface), uid("tenant"))


def test_anonymous_or_cross_tenant_activity_rejected():
    with pytest.raises(AgentFailure, match="private_authenticated_teams_context_required"):
        principal_from_activity(context(authenticated=False), uid("tenant"))
    with pytest.raises(AgentFailure, match="tenant_not_authorized"):
        principal_from_activity(context(tenant=uid("other-tenant")), uid("tenant"))
    principal = principal_from_activity(context(), uid("tenant"))
    assert principal.actor_id == uid("examiner")
    assert "PRIVATE_MESSAGE_CANARY" not in principal.model_dump_json()


async def test_resolved_actor_mismatch_stops_before_model_and_report():
    task = make_task()
    runtime = AgentRuntime(MemoryBinding(task), ScriptedPlanner([]))
    app = FakeApp()
    register_handlers(app, runtime, task.tenant_id, task.role)
    with pytest.raises(AgentFailure, match="resolved_task_identity_mismatch"):
        await app.routes[0][1](context(actor=uid("other-examiner")), None)
    assert not runtime.binding.completions


async def test_raw_user_text_and_exception_bodies_are_not_logged(caplog):
    task = make_task()
    app = FakeApp()
    register_handlers(
        app,
        AgentRuntime(MemoryBinding(task), ScriptedPlanner([])),
        task.tenant_id,
        task.role,
    )
    ctx = context()
    with caplog.at_level(logging.ERROR):
        await app.error_handler(ctx, RuntimeError("PRIVATE_EXCEPTION_CANARY"))
    assert "PRIVATE_EXCEPTION_CANARY" not in caplog.text
    assert "PRIVATE_MESSAGE_CANARY" not in caplog.text
    assert "could not be completed" in ctx.send_activity.call_args.args[0]


def test_pinned_host_signature_accepts_sample_hook_without_starting_server():
    inspect.signature(ActivityAgentServerHost).bind(
        digital_worker=True,
        configure_observability=None,
    )
    inspect.signature(ActivityAgentServerHost.__mro__[1]).bind(configure_observability=None)


class OfflineCredential:
    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get_token(self, *_scopes, **_kwargs):
        return AccessToken("fabricated-offline-token", 9999999999)

    async def close(self):
        return None


@pytest.mark.parametrize("failure", [None, "malformed", "incomplete", "unauthorized"])
async def test_actual_sdk_responses_wire_request_uses_schema_no_storage_and_no_retry(
    monkeypatch,
    failure,
):
    requests = []

    async def handle(request):
        requests.append(request)
        if failure == "unauthorized":
            return httpx2.Response(401, json={"error": {"message": "PRIVATE_PROVIDER_CANARY"}})
        output = "not-json" if failure == "malformed" else action().model_dump_json()
        return httpx2.Response(
            200,
            json={
                "id": "resp_fabricated",
                "object": "response",
                "created_at": 1,
                "model": "fabricated-model",
                "status": "incomplete" if failure == "incomplete" else "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_fabricated",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": output,
                                "annotations": [],
                            }
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "total_tokens": 120,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    original = AIProjectClient.get_openai_client

    def get_client(project, **kwargs):
        assert kwargs["max_retries"] == 0
        return original(
            project,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            **kwargs,
        )

    monkeypatch.setattr("filewize_agents.model.ManagedIdentityCredential", OfflineCredential)
    monkeypatch.setattr(AIProjectClient, "get_openai_client", get_client)
    planner = FoundryPlanner(PROJECT, "fabricated-model")
    if failure:
        with pytest.raises(AgentFailure) as error:
            await planner.choose("role instructions", '{"untrusted_question":"fabricated"}')
        assert "PRIVATE_PROVIDER_CANARY" not in str(error.value)
    else:
        result = await planner.choose(
            "role instructions",
            '{"untrusted_question":"fabricated"}',
        )
        assert result.action.kind == "finish" and result.total_tokens == 120
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/api/projects/synthetic/openai/v1/responses"
    payload = json.loads(request.content)
    assert payload["store"] is False
    assert payload["text"]["format"]["strict"] is True
    assert "max_output_tokens" not in payload
    assert "tools" not in payload and "previous_response_id" not in payload


def _message(text):
    return {
        "type": "message",
        "id": "msg_fabricated",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _reasoning():
    return {"type": "reasoning", "id": "rs_fabricated", "summary": []}


@pytest.mark.parametrize(
    ("output_items", "expected"),
    [
        ("duplicate_identical", "finish"),
        ("duplicate_differing", "model_action_invalid"),
        ("no_message", "model_response_incomplete"),
        ("empty_message", "model_response_incomplete"),
        ("refusal", "model_response_incomplete"),
    ],
)
async def test_repeated_identical_structured_messages_parse_and_anything_else_fails_closed(
    monkeypatch,
    output_items,
    expected,
):
    valid = action().model_dump_json()
    other = action(kind="finish", gaps=("missing_risk",)).model_dump_json()
    items = {
        "duplicate_identical": [_reasoning(), _message(valid), _reasoning(), _message(valid)],
        "duplicate_differing": [_message(valid), _message(other)],
        "no_message": [_reasoning()],
        "empty_message": [_message("")],
        "refusal": [
            {
                **_message(valid),
                "content": [{"type": "refusal", "refusal": "PRIVATE_REFUSAL_CANARY"}],
            }
        ],
    }[output_items]

    async def handle(_request):
        return httpx2.Response(
            200,
            json={
                "id": "resp_fabricated",
                "object": "response",
                "created_at": 1,
                "model": "fabricated-model",
                "status": "completed",
                "output": items,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "total_tokens": 120,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    original = AIProjectClient.get_openai_client

    def get_client(project, **kwargs):
        return original(
            project,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            **kwargs,
        )

    monkeypatch.setattr("filewize_agents.model.ManagedIdentityCredential", OfflineCredential)
    monkeypatch.setattr(AIProjectClient, "get_openai_client", get_client)
    planner = FoundryPlanner(PROJECT, "fabricated-model")
    if expected == "finish":
        result = await planner.choose("role instructions", "{}")
        assert result.action.kind == "finish" and result.total_tokens == 120
        return
    with pytest.raises(AgentFailure) as error:
        await planner.choose("role instructions", "{}")
    assert str(error.value) == expected
    assert "PRIVATE_REFUSAL_CANARY" not in str(error.value)
