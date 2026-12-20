import io
import json
import logging
import os
import sys
from types import SimpleNamespace

import httpx2
import pytest
from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.projects.aio import AIProjectClient
from hypercorn.config import Config
from hypercorn.logging import Logger as HypercornLogger
from microsoft_agents.hosting.core import AgentApplication, ApplicationError
from test_host_sdk import PROJECT, OfflineCredential

from filewize_agents.bindings import AgentFailure
from filewize_agents.diagnostics import configure_diagnostics
from filewize_agents.model import FoundryPlanner


@pytest.fixture
def safe_diagnostics(monkeypatch):
    loggers = [
        logging.getLogger(),
        *(
            item
            for item in logging.root.manager.loggerDict.values()
            if isinstance(item, logging.Logger)
        ),
    ]
    saved = {
        logger: (logger.level, logger.handlers[:], logger.propagate, logger.disabled)
        for logger in loggers
    }
    factory = logging.getLogRecordFactory()
    stream = io.StringIO()
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(sys, "stderr", stream)
    monkeypatch.setenv("OPENAI_LOG", "debug")
    monkeypatch.setenv("AZURE_AI_PROJECTS_CONSOLE_LOGGING", "true")
    configure_diagnostics()
    try:
        yield stream
    finally:
        logging.setLogRecordFactory(factory)
        for logger, (level, handlers, propagate, disabled) in saved.items():
            logger.setLevel(level)
            logger.handlers = handlers
            logger.propagate = propagate
            logger.disabled = disabled


def diagnostics(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.startswith("{")]


async def test_real_activity_middleware_keeps_status_not_payload_headers_or_exception(
    safe_diagnostics,
):
    async def fail(request):
        assert request.state.activity["text"] == "PRIVATE_ACTIVITY_CANARY"
        raise RuntimeError("PRIVATE_EXCEPTION_CANARY " + request.headers["authorization"])

    host = ActivityAgentServerHost(
        request_handler=fail, configure_observability=None, access_log=None
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=host), base_url="https://fabricated.invalid"
    ) as client:
        response = await client.post(
            "/activity/messages",
            headers={
                "authorization": "Bearer PRIVATE_AUTH_CANARY",
                "x-request-id": "PRIVATE_REQUEST_ID_CANARY",
                "x-ms-client-request-id": "PRIVATE_CLIENT_REQUEST_ID_CANARY",
            },
            json={
                "type": "message",
                "id": "PRIVATE_ACTIVITY_ID_CANARY",
                "conversation": {"id": "PRIVATE_CONVERSATION_CANARY"},
                "from": {"id": "PRIVATE_FROM_CANARY"},
                "recipient": {"id": "PRIVATE_RECIPIENT_CANARY"},
                "serviceUrl": "https://fabricated.invalid/PRIVATE_URL_CANARY",
                "text": "PRIVATE_ACTIVITY_CANARY",
                "value": {"evidence": "PRIVATE_EVIDENCE_CANARY"},
            },
        )
    assert response.status_code == 500
    assert "PRIVATE_EXCEPTION_CANARY" not in response.text
    assert "PRIVATE_" not in safe_diagnostics.getvalue()
    events = diagnostics(safe_diagnostics)
    assert any(event.get("error_type") == "RuntimeError" for event in events)
    completed = next(event for event in events if event["event"] == "http_request_completed")
    assert completed["http_status"] == 500 and completed["duration_ms"] >= 0


@pytest.mark.parametrize("custom_handler", [False, True])
async def test_real_m365_error_dispatch_never_emits_exception_text(
    safe_diagnostics, custom_handler
):
    observed = []

    async def on_error(_context, error):
        observed.append(error)

    app = SimpleNamespace(_error=on_error if custom_handler else None)
    error = ApplicationError("PRIVATE_M365_EXCEPTION_CANARY")
    if custom_handler:
        await AgentApplication._on_error(app, None, error)
        assert observed == [error]
    else:
        with pytest.raises(ApplicationError) as raised:
            await AgentApplication._on_error(app, None, error)
        assert raised.value is error
    assert "PRIVATE_" not in safe_diagnostics.getvalue()
    assert any(
        event["component"] == "microsoft_agents.hosting.core.app.agent_application"
        for event in diagnostics(safe_diagnostics)
    )


async def test_real_model_sdk_debug_and_error_paths_do_not_emit_content(
    safe_diagnostics, monkeypatch, capsys
):
    seen = []

    async def handle(request):
        seen.append(request)
        assert b"PRIVATE_EVIDENCE_CANARY" in request.content
        assert request.headers["authorization"] == "Bearer fabricated-offline-token"
        return httpx2.Response(
            401,
            headers={"x-request-id": "PRIVATE_RESPONSE_HEADER_CANARY"},
            json={"error": {"message": "PRIVATE_MODEL_RESPONSE_CANARY"}},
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
    # Exercise SDK DEBUG logging too, even if an operator raises its level after startup.
    logging.getLogger("openai").setLevel(logging.DEBUG)
    logging.getLogger("httpx2").setLevel(logging.DEBUG)
    for handler in logging.getLogger().handlers:
        handler.setLevel(logging.DEBUG)
    with pytest.raises(AgentFailure, match="model_dependency_failed"):
        await FoundryPlanner(PROJECT, "fabricated-model").choose(
            "PRIVATE_PROMPT_CANARY",
            '{"evidence":"PRIVATE_EVIDENCE_CANARY","tool_args":"PRIVATE_TOOL_ARGS_CANARY"}',
        )
    assert len(seen) == 1
    output = safe_diagnostics.getvalue() + capsys.readouterr().out
    assert "PRIVATE_" not in output and "fabricated-offline-token" not in output
    events = diagnostics(safe_diagnostics)
    assert any(event["severity"] == "DEBUG" for event in events)
    assert any(event.get("error_type") == "HTTPStatusError" for event in events)


async def test_late_hypercorn_error_handler_cannot_bypass_safe_records(safe_diagnostics):
    server_logger = HypercornLogger(Config())
    error = RuntimeError("PRIVATE_SERVER_EXCEPTION_CANARY")
    await server_logger.exception(
        "PRIVATE_SERVER_MESSAGE_CANARY",
        exc_info=(RuntimeError, error, None),
        extra={"payload": "PRIVATE_EXTRA_CANARY"},
        stack_info=True,
    )
    assert "PRIVATE_" not in safe_diagnostics.getvalue()
    assert any(
        event["component"] == "hypercorn.error" and event["error_type"] == "RuntimeError"
        for event in diagnostics(safe_diagnostics)
    )


def test_failure_logs_keep_class_code_and_timing_but_drop_free_text(safe_diagnostics):
    logger = logging.getLogger("filewize_agents")
    logger.warning(
        "background_invocation_failed role=%s invocation_id=%s exception=%s code=%s "
        "cause=%s elapsed_ms=%d",
        "Verification",
        "0b1c2d3e-0000-4000-8000-000000000001",
        "AgentFailure",
        "missing_configuration:FILEWIZE_X",
        "ClientAuthenticationError",
        1234,
    )
    logger.warning(
        "background_invocation_failed role=%s invocation_id=%s exception=%s code=%s "
        "cause=%s elapsed_ms=%d",
        "Verification",
        "PRIVATE_ID_CANARY with spaces",
        "AgentFailure",
        "none",
        "none",
        5,
    )
    logger.warning(
        "authority_exchange_failed role=%s operation=%s exception=%s", "Fraud", "begin", "Boom"
    )
    event = diagnostics(safe_diagnostics)
    assert event[0]["event"] == "background_invocation_failed"
    assert event[0]["code"] == "missing_configuration:FILEWIZE_X"
    assert event[0]["cause"] == "ClientAuthenticationError" and event[0]["elapsed_ms"] == "1234"
    assert "code" not in event[1] and event[1]["event"] == "sdk_diagnostic"
    assert event[2]["event"] == "authority_exchange_failed" and event[2]["exception"] == "Boom"
    assert "PRIVATE_" not in safe_diagnostics.getvalue()


def test_authority_exchange_cause_survives_safe_formatter_only_when_well_formed(safe_diagnostics):
    logger = logging.getLogger("filewize_agents")
    template = (
        "authority_exchange_cause role=%s operation=%s transport=%s chain=%s hint=%s detail=%s"
    )
    logger.warning(
        template, "Fraud", "begin", "websocket", "A>B", "dns,timeout", "1.errno=ECONNRESET"
    )
    logger.warning(template, "Fraud", "begin", "websocket", "PRIVATE free text", "dns", "none")
    event = diagnostics(safe_diagnostics)
    assert event[0]["event"] == "authority_exchange_cause"
    assert event[0]["chain"] == "A>B" and event[0]["hint"] == "dns,timeout"
    assert event[0]["detail"] == "1.errno=ECONNRESET"
    assert event[1]["event"] == "sdk_diagnostic"
    assert "PRIVATE_" not in safe_diagnostics.getvalue()


def test_authority_tls_probe_survives_safe_formatter_only_when_well_formed(safe_diagnostics):
    logger = logging.getLogger("filewize_agents")
    template = (
        "authority_tls_probe role=%s host=%s stage=%s outcome=%s exception=%s detail=%s issuer=%s"
    )
    host = "synthetic.servicebus.windows.net"
    logger.warning(template, "Fraud", host, "tls", "fail", "SSLError", "0.ssl_reason=X", "Corp CA")
    logger.warning(template, "Fraud", "PRIVATE host", "tls", "fail", "SSLError", "none", "none")
    event = diagnostics(safe_diagnostics)
    assert event[0]["event"] == "authority_tls_probe" and event[0]["issuer"] == "Corp CA"
    assert event[0]["stage"] == "tls" and event[0]["host"] == host
    assert event[1]["event"] == "sdk_diagnostic"
    assert "PRIVATE_" not in safe_diagnostics.getvalue()
