import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from azure.ai.agentserver.activity import ActivityAgentServerHost
from conftest import MemoryBinding, ScriptedPlanner, action, make_task, uid
from starlette.applications import Starlette
from starlette.routing import Route

from filewize_agents.authority_binding import ProtectedAgentBinding
from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import Principal, Role
from filewize_agents.invocations import (
    InvocationAdmission,
    InvocationRequest,
    failure_code,
    invocation_handler,
    invocation_schema,
)
from filewize_agents.runtime import AgentRuntime


class OfflineDispatchBinding(MemoryBinding):
    def __init__(self, task):
        super().__init__(task)
        self.admissions = []

    async def admit_invocation(self, request):
        self.admissions.append(request)
        return InvocationAdmission(
            principal=Principal(
                tenant_id=self.task.tenant_id,
                actor_id=self.task.actor_id,
                conversation_id="fabricated-background",
                activity_id=str(request.invocation_id),
            ),
            task=self.task,
        )


@pytest.fixture
def setup():
    task = make_task()
    binding = OfflineDispatchBinding(task)
    runtime = AgentRuntime(binding, ScriptedPlanner([action(gaps=("human_required",))]))
    app = Starlette(
        routes=[
            Route(
                "/invocations",
                invocation_handler(runtime, task.tenant_id, task.role),
                methods=["POST"],
            )
        ]
    )
    return (
        runtime,
        app,
        {
            "schema_version": "1",
            "invocation_id": str(uid("invocation")),
            "dispatch_id": str(uid("dispatch")),
        },
    )


async def post(app, **kwargs):
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="https://offline.example"
    ) as client:
        return await client.post("/invocations", **kwargs)


async def test_committed_report_does_not_claim_business_success_and_replay_stops(setup):
    runtime, app, body = setup
    response = await post(app, json=body)
    assert response.status_code == 200
    assert response.json()["status"] == "report_committed"
    assert response.json()["report_status"] != "completed"
    assert response.json()["business_acknowledgment"] == "not_inferred"
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {
        "schema_version",
        "invocation_id",
        "result_id",
        "status",
        "report_status",
        "business_acknowledgment",
        "notice",
    }
    assert response.json()["notice"] == "disabled"
    repeat = await post(app, json=body)
    assert repeat.status_code == 503
    assert len(runtime.binding.completions) == 1


async def test_platform_call_id_is_bound_while_the_runtime_runs(setup):
    from azure.ai.agentserver.core import get_request_context

    runtime, app, body = setup
    seen = []
    original = runtime.run

    async def run(*args):
        seen.append(get_request_context().platform_headers())
        return await original(*args)

    runtime.run = run
    response = await post(app, json=body, headers={"x-agent-foundry-call-id": "opaque-call-id"})
    assert response.status_code == 200
    assert seen == [{"x-agent-foundry-call-id": "opaque-call-id"}]
    assert not get_request_context().platform_headers()


@pytest.mark.parametrize(
    "extra",
    [
        {"actor_id": str(uid("spoofed"))},
        {"case_id": str(uid("case"))},
        {"role": Role.EXAMINER.value},
        {"schema_version": "2"},
        {"dispatch_id": "not-a-uuid"},
    ],
)
async def test_scope_spoofing_and_invalid_contract_never_reach_authority(setup, extra):
    runtime, app, body = setup
    response = await post(app, json=body | extra)
    assert response.status_code == 422
    assert not runtime.binding.admissions
    assert not runtime.planner.payloads


async def test_request_size_and_content_type_are_bounded(setup):
    runtime, app, _body = setup
    assert (await post(app, content=b"x")).status_code == 415
    assert (
        await post(app, content=b"x" * 4097, headers={"content-type": "application/json"})
    ).status_code == 413
    assert not runtime.binding.admissions


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": uid("wrong-tenant")},
        {"role": Role.VERIFICATION},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    ],
)
async def test_authority_mismatch_or_expiry_never_runs_model(setup, change):
    runtime, app, body = setup
    runtime.binding.task = runtime.binding.task.model_copy(update=change)
    response = await post(app, json=body)
    assert response.status_code == 503
    assert not runtime.planner.payloads


async def test_unbound_dispatch_reference_is_not_a_credential(setup):
    runtime, app, body = setup
    runtime.binding = ProtectedAgentBinding(role=Role.FRAUD)
    assert (await post(app, json=body)).status_code == 503
    assert not runtime.planner.payloads
    with pytest.raises(AgentFailure, match="agent_turn_not_bound"):
        await runtime.binding.begin(make_task(), body["invocation_id"])


async def test_admission_and_commit_failures_do_not_log_or_return_payloads(setup, caplog):
    runtime, app, body = setup
    runtime.binding.admit_invocation = AsyncMock(
        side_effect=AgentFailure("PRIVATE_AUTHORITY_CANARY")
    )
    response = await post(app, json=body)
    assert response.status_code == 503
    assert "PRIVATE_AUTHORITY_CANARY" not in response.text + caplog.text
    runtime.binding.admit_invocation = OfflineDispatchBinding(runtime.binding.task).admit_invocation
    runtime.binding.acknowledge = False
    response = await post(app, json=body)
    assert response.status_code == 503
    assert "result_id" not in response.json()


async def test_503_logs_failure_class_code_and_timing_without_payloads(setup, caplog):
    runtime, app, body = setup
    runtime.binding.admit_invocation = AsyncMock(
        side_effect=AgentFailure("authority_exchange_unavailable")
    )
    with caplog.at_level("WARNING", logger="filewize_agents"):
        response = await post(app, json=body)
    assert response.status_code == 503
    line = next(r.getMessage() for r in caplog.records if "invocation_failed" in r.getMessage())
    assert "exception=AgentFailure" in line
    assert "code=authority_exchange_unavailable" in line
    assert f"invocation_id={body['invocation_id']}" in line
    assert "elapsed_ms=" in line
    assert body["dispatch_id"] not in caplog.text


async def test_unbound_authority_logs_its_rejection_code(setup, caplog):
    runtime, app, body = setup
    runtime.binding = object()
    with caplog.at_level("WARNING", logger="filewize_agents"):
        assert (await post(app, json=body)).status_code == 503
    assert any(
        "code=background_authority_not_bound" in r.getMessage() and "status=503" in r.getMessage()
        for r in caplog.records
    )


def test_failure_code_never_echoes_free_text():
    assert failure_code(AgentFailure("missing_configuration:FILEWIZE_X")) == (
        "missing_configuration:FILEWIZE_X"
    )
    assert failure_code(AgentFailure("authority_rejected")) == "authority_rejected"
    assert failure_code(AgentFailure("Taxpayer Jane Doe 123-45-6789")) == "none"
    assert failure_code(TimeoutError("anything")) == "not_applicable"


async def test_authority_exchange_failure_logs_only_the_exception_class(monkeypatch, caplog):
    from azure.core.exceptions import ClientAuthenticationError

    from filewize_agents import servicebus_authority as sba

    class Request:
        operation = "begin"
        expires_at = datetime.now(UTC) + timedelta(seconds=30)

        def model_dump_json(self):
            return "{}"

    def failing_client(*_args, **_kwargs):
        raise ClientAuthenticationError("PRIVATE_TOKEN_CANARY")

    monkeypatch.setattr(sba, "ServiceBusClient", failing_client)
    monkeypatch.setattr(sba, "_tls_probe", lambda host: ("ok", "ok", "none", "none", "none"))
    authority = sba.ServiceBusAuthority(
        role=Role.FRAUD,
        namespace="synthetic.servicebus.windows.net",
        requests="requests",
        replies="replies",
    )
    with caplog.at_level("WARNING", logger="filewize_agents"):
        with pytest.raises(AgentFailure, match="authority_exchange_unavailable"):
            await authority._roundtrip(Request())
    assert "exception=ClientAuthenticationError" in caplog.text
    assert "operation=begin" in caplog.text
    assert "PRIVATE_TOKEN_CANARY" not in caplog.text


async def test_authority_exchange_cause_chain_logs_types_and_hints_never_messages(
    monkeypatch, caplog
):
    from azure.servicebus.exceptions import ServiceBusConnectionError

    from filewize_agents import servicebus_authority as sba

    class Request:
        operation = "resolve_dispatch"
        expires_at = datetime.now(UTC) + timedelta(seconds=30)

        def model_dump_json(self):
            return "{}"

    captured = {}

    def failing_client(*_args, **kwargs):
        captured.update(kwargs)
        try:
            raise OSError("getaddrinfo failed for PRIVATE_HOST_CANARY")
        except OSError as cause:
            raise ServiceBusConnectionError(
                message="PRIVATE_TOKEN_CANARY connection refused"
            ) from cause

    monkeypatch.setattr(sba, "ServiceBusClient", failing_client)
    monkeypatch.setattr(sba, "_tls_probe", lambda host: ("ok", "ok", "none", "none", "none"))
    authority = sba.ServiceBusAuthority(
        role=Role.FRAUD,
        namespace="synthetic.servicebus.windows.net",
        requests="requests",
        replies="replies",
    )
    with caplog.at_level("WARNING", logger="filewize_agents"):
        with pytest.raises(AgentFailure, match="authority_exchange_unavailable"):
            await authority._roundtrip(Request())
    assert captured["transport_type"] == sba.TransportType.AmqpOverWebsocket
    context = captured["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert "connection_verify" not in captured
    assert "chain=ServiceBusConnectionError>OSError" in caplog.text
    assert "hint=conn_refused,dns" in caplog.text
    assert "transport=websocket" in caplog.text
    assert "authority_tls_probe role=FraudScoring host=synthetic.servicebus" in caplog.text
    assert "CANARY" not in caplog.text


def test_cause_chain_walks_wrapped_errors_and_reports_errno_and_tls_tokens():
    import errno
    import ssl

    from filewize_agents import servicebus_authority as sba

    class Wrapper(Exception):
        pass

    tls = ssl.SSLCertVerificationError("self signed PRIVATE_CANARY")
    tls.verify_code = 19
    tls.reason = "CERTIFICATE_VERIFY_FAILED"
    wrapper = Wrapper("handshake failed")
    wrapper.error = OSError(errno.ECONNRESET, "PRIVATE_CANARY reset")
    wrapper.inner_exception = tls
    chain, hint, detail = sba._cause_chain(wrapper)
    assert chain == "Wrapper>ConnectionResetError>SSLCertVerificationError"
    assert {"handshake", "self_signed"} <= set(hint.split(","))
    assert f"1.errno={errno.errorcode[errno.ECONNRESET]}" in detail
    assert "2.ssl_reason=CERTIFICATE_VERIFY_FAILED" in detail and "2.verify_code=19" in detail
    assert "CANARY" not in f"{chain}{hint}{detail}"


def test_tls_probe_reports_the_stage_reached_without_raising(monkeypatch):
    from filewize_agents import servicebus_authority as sba

    def no_dns(*_args, **_kwargs):
        raise OSError(-2, "PRIVATE_CANARY")

    monkeypatch.setattr(sba.socket, "getaddrinfo", no_dns)
    stage, outcome, exception, _detail, issuer = sba._tls_probe("synthetic.example")
    assert (stage, outcome, exception, issuer) == ("dns", "fail", "OSError", "none")


def test_tls_trust_uses_verifying_system_store_and_fails_closed(monkeypatch):
    from filewize_agents import tls_trust

    context = tls_trust.system_trust_context("system")
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert tls_trust.system_trust_context("certifi") is None

    monkeypatch.delenv("FILEWIZE_TLS_CA_SOURCE", raising=False)
    assert tls_trust.ca_source_from_env() == "system"
    monkeypatch.setenv("FILEWIZE_TLS_CA_SOURCE", "CERTIFI")
    assert tls_trust.ca_source_from_env() == "certifi"
    monkeypatch.setenv("FILEWIZE_TLS_CA_SOURCE", "insecure")
    with pytest.raises(AgentFailure, match="invalid_tls_ca_source_configuration"):
        tls_trust.ca_source_from_env()

    class Empty:
        def cert_store_stats(self):
            return {"x509_ca": 0}

    monkeypatch.setattr(tls_trust.ssl, "create_default_context", lambda: Empty())
    monkeypatch.setattr(
        tls_trust.ssl,
        "get_default_verify_paths",
        lambda: type("P", (), {"capath": None})(),
    )
    with pytest.raises(AgentFailure, match="system_ca_bundle_unavailable"):
        tls_trust.system_trust_context("system")


def test_servicebus_transport_is_switchable_and_fails_closed(monkeypatch):
    from filewize_agents import servicebus_authority as sba

    for name, value in {
        "FILEWIZE_SERVICEBUS_NAMESPACE": "synthetic.servicebus.windows.net",
        "FILEWIZE_AUTHORITY_REQUEST_QUEUE": "requests",
        "FILEWIZE_AUTHORITY_REPLY_QUEUE": "replies",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("FILEWIZE_SERVICEBUS_TRANSPORT", raising=False)
    assert sba.create_binding(role=Role.FRAUD).authority.transport == "websocket"
    monkeypatch.setenv("FILEWIZE_SERVICEBUS_TRANSPORT", "AMQP")
    assert sba.create_binding(role=Role.FRAUD).authority.transport == "amqp"
    monkeypatch.setenv("FILEWIZE_SERVICEBUS_TRANSPORT", "carrier-pigeon")
    with pytest.raises(AgentFailure, match="invalid_servicebus_transport_configuration"):
        sba.create_binding(role=Role.FRAUD)


async def test_shared_binding_dispatch_admission_binds_same_authoritative_lease():
    task = make_task()
    request = InvocationRequest(
        schema_version="1", invocation_id=uid("invocation"), dispatch_id=uid("dispatch")
    )
    admission = await OfflineDispatchBinding(task).admit_invocation(request)
    authority = SimpleNamespace(
        resolve_dispatch=AsyncMock(return_value=admission),
        begin=AsyncMock(return_value=uid("lease")),
    )
    binding = ProtectedAgentBinding(role=task.role, authority=authority)
    assert await binding.admit_invocation(request) == admission
    await binding.begin(task, str(request.invocation_id))
    authority.begin.assert_awaited_once_with(task, str(request.invocation_id))


@pytest.mark.parametrize(
    "change",
    [
        {"synthetic": False},
        {"schema_version": "2"},
        {"audience": "taxpayer", "taxpayer_id": uid("other-taxpayer")},
    ],
)
async def test_unchecked_authority_task_never_reaches_model_or_lease(setup, change, caplog):
    runtime, app, body = setup
    request = InvocationRequest.model_validate(body)
    admission = await runtime.binding.admit_invocation(request)
    invalid = admission.model_copy(update={"task": admission.task.model_copy(update=change)})
    runtime.binding.admit_invocation = AsyncMock(return_value=invalid)
    assert (await post(app, json=body)).status_code == 503
    assert not runtime.planner.payloads
    assert not runtime.binding.completions

    authority = SimpleNamespace(
        resolve_dispatch=AsyncMock(return_value=admission),
        resolve=AsyncMock(return_value=admission.task),
        begin=AsyncMock(return_value=uid("lease")),
    )
    binding = ProtectedAgentBinding(role=admission.task.role, authority=authority)
    await binding.admit_invocation(request)
    authority.resolve_dispatch.return_value = invalid
    with pytest.raises(AgentFailure, match="background_admission_invalid"):
        await binding.admit_invocation(request)
    with pytest.raises(AgentFailure, match="agent_turn_not_bound"):
        await binding.begin(admission.task, str(request.invocation_id))
    authority.begin.assert_not_awaited()

    await binding.resolve(admission.principal, admission.task.role)
    authority.resolve.return_value = invalid.task
    with pytest.raises(AgentFailure, match="agent_resolution_invalid"):
        await binding.resolve(admission.principal, admission.task.role)
    with pytest.raises(AgentFailure, match="agent_turn_not_bound"):
        await binding.begin(admission.task, str(request.invocation_id))
    assert str(uid("other-taxpayer")) not in caplog.text


async def test_actual_activity_host_supports_additive_invocations_without_replacing_teams(setup):
    runtime, _app, body = setup
    host = ActivityAgentServerHost(
        digital_worker=True, configure_observability=None, access_log=None
    )
    assert host.agent_app is not None
    original_paths = {route.path for route in host.routes}
    host.add_route(
        "/invocations",
        invocation_handler(runtime, runtime.binding.task.tenant_id, runtime.binding.task.role),
        methods=["POST"],
    )
    host.add_route("/invocations/docs/openapi.json", invocation_schema, methods=["GET"])
    assert original_paths <= {route.path for route in host.routes}
    assert (await post(host, json=body)).status_code == 200
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=host), base_url="https://offline.example"
    ) as client:
        response = await client.get("/invocations/docs/openapi.json")
    assert response.status_code == 200
    schema = response.json()["paths"]["/invocations"]["post"]
    assert set(schema["requestBody"]["content"]["application/json"]["schema"]["properties"]) == {
        "schema_version",
        "invocation_id",
        "dispatch_id",
    }
