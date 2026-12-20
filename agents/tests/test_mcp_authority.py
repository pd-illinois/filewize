from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    reset_request_context,
    set_request_context,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import Action, Observation, Tool
from filewize_agents.mcp_authority import ToolboxAuthority

ENDPOINT = "https://toolbox.example.test/toolboxes/fraud/mcp?api-version=v1"


def action(tool):
    return Action(
        kind="tool", tool=tool, proofing_path=None, findings=(), gaps=(), recheck_role=None
    )


def observation(tool):
    return Observation(tool=tool, evidence=(), state="unavailable")


@pytest.fixture(autouse=True)
def platform_call_id():
    token = set_request_context(FoundryAgentRequestContext(call_id="opaque-call-id"))
    yield
    reset_request_context(token)


@pytest.fixture
def rig(monkeypatch):
    import filewize_agents.mcp_authority as module

    @asynccontextmanager
    async def noop(*_):
        yield

    monkeypatch.setattr(ToolboxAuthority, "_token", AsyncMock(return_value="token"))
    dispatch = uuid4()
    inner = SimpleNamespace(
        context=SimpleNamespace(
            get=lambda: SimpleNamespace(
                invocation=SimpleNamespace(dispatch_id=dispatch),
                expires_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        ),
        invoke=AsyncMock(return_value="service-bus"),
        begin=AsyncMock(return_value="begun"),
    )

    def build(app, *, prefix=""):
        app.router.lifespan_context = None
        return ToolboxAuthority(
            inner, endpoint=ENDPOINT, prefix=prefix, transport=httpx.ASGITransport(app=app)
        )

    return SimpleNamespace(inner=inner, dispatch=dispatch, build=build, module=module)


def make_app(handler, name="read_filing_signals"):
    mcp = FastMCP(
        "toolbox",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/toolboxes/fraud/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    mcp.tool(name=name)(handler)
    return mcp


async def invoke(rig, handler, tool=Tool.FILING_SIGNALS, name=None, prefix=""):
    mcp = make_app(handler, name or f"{prefix}{tool.value}")
    app = mcp.streamable_http_app()
    authority = ToolboxAuthority(
        rig.inner, endpoint=ENDPOINT, prefix=prefix, transport=httpx.ASGITransport(app=app)
    )
    lease, operation = uuid4(), uuid4()
    failure = None
    async with app.router.lifespan_context(app):
        try:
            result = await authority.invoke(None, lease, action(tool), operation)
        except AgentFailure as error:
            failure = error
    if failure:
        raise failure
    return result, lease, operation


async def test_runtime_supplied_identifiers_reach_the_tool_and_a_matching_observation_returns(rig):
    seen = {}

    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        seen.update(dispatch_id=dispatch_id, lease=lease, operation_id=operation_id)
        return observation(Tool.FILING_SIGNALS).model_dump_json()

    result, lease, operation = await invoke(rig, handler)
    assert result == observation(Tool.FILING_SIGNALS)
    assert seen == {
        "dispatch_id": str(rig.dispatch),
        "lease": str(lease),
        "operation_id": str(operation),
    }


async def test_toolbox_prefix_is_applied_to_the_tool_name(rig):
    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        return observation(Tool.SCORE).model_dump_json()

    result, *_ = await invoke(rig, handler, Tool.SCORE, prefix="fraud___")
    assert result.tool == Tool.SCORE


async def test_other_tools_and_methods_stay_on_service_bus(rig):
    authority = ToolboxAuthority(rig.inner, endpoint=ENDPOINT)
    assert await authority.invoke("task", "lease", action(Tool.FEATURES), "op") == "service-bus"
    rig.inner.invoke.assert_awaited_once()
    assert await authority.begin("task", "id") == "begun"


async def test_wrapper_still_satisfies_the_background_dispatch_protocol(rig):
    from filewize_agents.invocations import DispatchAuthority

    rig.inner.resolve_dispatch = AsyncMock(return_value="admitted")
    authority = ToolboxAuthority(rig.inner, endpoint=ENDPOINT)
    assert isinstance(authority, DispatchAuthority)
    assert await authority.resolve_dispatch("request", "role") == "admitted"
    rig.inner.resolve_dispatch.assert_awaited_once_with("request", "role")


async def test_tool_error_is_a_fixed_failure_never_a_success(rig):
    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        raise ValueError("PRIVATE_CANARY")

    with pytest.raises(AgentFailure, match="toolbox_tool_rejected") as caught:
        await invoke(rig, handler)
    assert "PRIVATE_CANARY" not in str(caught.value)


@pytest.mark.parametrize(
    "reply",
    ["not json", "{}", observation(Tool.DEVICE_SIGNALS).model_dump_json()],
    ids=["not-json", "not-an-observation", "wrong-tool"],
)
async def test_invalid_or_mismatched_reply_is_rejected(rig, reply):
    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        return reply

    with pytest.raises(AgentFailure, match="toolbox_response_invalid"):
        await invoke(rig, handler)


async def test_unknown_tool_name_is_a_failure(rig):
    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        return observation(Tool.FILING_SIGNALS).model_dump_json()

    with pytest.raises(AgentFailure, match="toolbox_tool_rejected"):
        await invoke(rig, handler, name="something_else")


async def test_unreachable_toolbox_is_unavailable(rig):
    def refuse(request):
        raise httpx.ConnectError("down")

    authority = ToolboxAuthority(
        rig.inner, endpoint=ENDPOINT, transport=httpx.MockTransport(refuse)
    )
    with pytest.raises(AgentFailure, match="toolbox_unavailable"):
        await authority.invoke(None, uuid4(), action(Tool.FILING_SIGNALS), uuid4())


async def test_toolbox_http_status_is_reported_without_content(rig):
    transport = httpx.MockTransport(lambda request: httpx.Response(400, text="secret-body"))
    authority = ToolboxAuthority(rig.inner, endpoint=ENDPOINT, transport=transport)
    with pytest.raises(AgentFailure) as failure:
        await authority.invoke(None, uuid4(), action(Tool.FILING_SIGNALS), uuid4())
    assert str(failure.value) == "toolbox_unavailable_http_400"


async def test_unbound_or_expired_dispatch_never_calls_the_toolbox(rig):
    authority = ToolboxAuthority(rig.inner, endpoint=ENDPOINT)
    rig.inner.context.get = lambda: None
    with pytest.raises(AgentFailure, match="authority_dispatch_not_bound"):
        await authority.invoke(None, uuid4(), action(Tool.FILING_SIGNALS), uuid4())
    rig.inner.context.get = lambda: SimpleNamespace(
        invocation=SimpleNamespace(dispatch_id=uuid4()), expires_at=None
    )
    with pytest.raises(AgentFailure, match="authority_dispatch_expiry_unconfirmed"):
        await authority.invoke(None, uuid4(), action(Tool.FILING_SIGNALS), uuid4())
    rig.inner.context.get = lambda: SimpleNamespace(
        invocation=SimpleNamespace(dispatch_id=uuid4()),
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(AgentFailure, match="authority_dispatch_expired"):
        await authority.invoke(None, uuid4(), action(Tool.FILING_SIGNALS), uuid4())


async def test_platform_call_id_is_forwarded_to_the_toolbox(rig):
    seen = []

    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        return observation(Tool.SCORE).model_dump_json()

    mcp = make_app(handler, Tool.SCORE.value)
    app = mcp.streamable_http_app()

    async def recording(scope, receive, send):
        if scope["type"] == "http":
            seen.append(dict(scope["headers"]).get(b"x-agent-foundry-call-id"))
        await app(scope, receive, send)

    recording.router = app.router
    authority = ToolboxAuthority(
        rig.inner, endpoint=ENDPOINT, transport=httpx.ASGITransport(app=recording)
    )
    async with app.router.lifespan_context(app):
        await authority.invoke(None, uuid4(), action(Tool.SCORE), uuid4())
    assert seen and set(seen) == {b"opaque-call-id"}


async def test_missing_platform_call_id_never_calls_the_toolbox(rig):
    token = set_request_context(FoundryAgentRequestContext())
    try:
        authority = ToolboxAuthority(rig.inner, endpoint=ENDPOINT)
        with pytest.raises(AgentFailure, match="toolbox_call_context_missing"):
            await authority.invoke(None, uuid4(), action(Tool.SCORE), uuid4())
    finally:
        reset_request_context(token)


@pytest.mark.parametrize(
    "endpoint", ["http://toolbox.example.test/mcp", "https://user:pw@toolbox.example.test/mcp", ""]
)
def test_endpoint_must_be_plain_https(rig, endpoint):
    with pytest.raises(AgentFailure, match="invalid_toolbox_configuration"):
        ToolboxAuthority(rig.inner, endpoint=endpoint)


async def test_verification_tools_route_through_the_toolbox_but_release_hold_does_not(rig):
    from filewize_agents.mcp_authority import TOOLBOX_TOOLS, VERIFICATION_TOOLBOX_TOOLS

    assert Tool.RELEASE_HOLD not in VERIFICATION_TOOLBOX_TOOLS
    assert not VERIFICATION_TOOLBOX_TOOLS & TOOLBOX_TOOLS

    def handler(dispatch_id: str, lease: str, operation_id: str) -> str:
        return observation(Tool.TAMPERING).model_dump_json()

    mcp = make_app(handler, f"verification-tools___{Tool.TAMPERING.value}")
    app = mcp.streamable_http_app()
    authority = ToolboxAuthority(
        rig.inner,
        endpoint=ENDPOINT,
        prefix="verification-tools___",
        transport=httpx.ASGITransport(app=app),
        tools=VERIFICATION_TOOLBOX_TOOLS,
    )
    async with app.router.lifespan_context(app):
        result = await authority.invoke(None, uuid4(), action(Tool.TAMPERING), uuid4())
    assert result.tool == Tool.TAMPERING
    rig.inner.invoke.assert_not_awaited()
    for tool in (Tool.RELEASE_HOLD, Tool.SCORE, Tool.FEATURES):
        assert await authority.invoke("task", "lease", action(tool), "op") == "service-bus"


def test_create_binding_wraps_only_fraud_and_verification_with_their_own_tool_sets(monkeypatch):
    from filewize_agents.contracts import Role
    from filewize_agents.mcp_authority import TOOLBOX_TOOLS, VERIFICATION_TOOLBOX_TOOLS
    from filewize_agents.servicebus_authority import ServiceBusAuthority, create_binding

    for key, value in {
        "FILEWIZE_SERVICEBUS_NAMESPACE": "synthetic.servicebus.windows.net",
        "FILEWIZE_AUTHORITY_REQUEST_QUEUE": "requests",
        "FILEWIZE_AUTHORITY_REPLY_QUEUE": "replies",
        "FILEWIZE_TOOLBOX_ENDPOINT": ENDPOINT,
        "FILEWIZE_TOOLBOX_TOOL_PREFIX": "tools___",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FILEWIZE_AUTHORITY_CLIENT_ID", raising=False)
    monkeypatch.delenv("FILEWIZE_COLLEAGUE_ENABLED", raising=False)
    monkeypatch.delenv("FILEWIZE_FRAUD_COLLABORATION_ENABLED", raising=False)
    fraud = create_binding(role=Role.FRAUD).authority
    verification = create_binding(role=Role.VERIFICATION).authority
    assert isinstance(fraud, ToolboxAuthority) and fraud.tools == TOOLBOX_TOOLS
    assert isinstance(verification, ToolboxAuthority)
    assert verification.tools == VERIFICATION_TOOLBOX_TOOLS
    monkeypatch.delenv("FILEWIZE_TOOLBOX_ENDPOINT")
    assert isinstance(create_binding(role=Role.VERIFICATION).authority, ServiceBusAuthority)
