import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from filewize.agent_authority import reference
from filewize.contracts import DocumentReview
from filewize.errors import CaseError
from filewize.fraud_mcp import (
    EntraCallerVerifier,
    FraudToolService,
    ToolError,
    create_app,
)
from filewize.synthetic_signals import seed_profiles
from filewize_agents.contracts import Observation, Tool
from starlette.testclient import TestClient
from test_agent_binding import charge
from test_agent_delivery import create_delivery, started

CALLER = uuid4()
SIGNALS = (Tool.FILING_SIGNALS, Tool.DEVICE_SIGNALS, Tool.HISTORY_SIGNALS)


@pytest.fixture
def mcp(database, principal, sample_quarantine, monkeypatch):
    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=True,
    )
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        taxpayer_id = connection.execute(
            "SELECT taxpayer_id FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["taxpayer_id"]
        seed_profiles(connection, [taxpayer_id], now - timedelta(days=1), "suspicious_takeover")
    _, invocation, identity, task, lease = started(d)
    service = FraudToolService(d.authority, {CALLER})

    def reserve():
        d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))

    def call(tool, *, caller=CALLER, reserve_credit=True, **overrides):
        if reserve_credit:
            reserve()
        arguments = {
            "dispatch_id": invocation.dispatch_id,
            "lease": lease,
            "operation_id": reference(task.task_id, f"tool:{tool}:None"),
        } | overrides
        return service.call(caller, tool, {k: str(v) for k, v in arguments.items()})

    return SimpleNamespace(
        d=d,
        call=call,
        reserve=reserve,
        lease=lease,
        invocation=invocation,
        task=task,
        service=service,
    )


@pytest.mark.parametrize("tool", SIGNALS)
def test_signal_tools_return_label_free_observations_and_replay(mcp, tool):
    first = Observation.model_validate_json(mcp.call(tool))
    assert first.state == "completed" and first.tool == tool
    assert "suspicious_takeover" not in first.model_dump_json()
    assert Observation.model_validate_json(mcp.call(tool, reserve_credit=False)) == first


def test_score_requires_prior_features_and_never_accepts_caller_scores(mcp):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.SCORE)
    with pytest.raises(ToolError, match="invalid_tool_request"):
        mcp.call(Tool.SCORE, score="0.01")
    with pytest.raises(ToolError, match="invalid_tool_request"):
        mcp.call(Tool.FILING_SIGNALS, approval="yes")


@pytest.mark.parametrize(
    "tool",
    [Tool.RELEASE_EVALUATION, Tool.PROOFING, Tool.FEATURES, Tool.REFRESH, Tool.ORIGINALS],
)
def test_only_the_four_fraud_read_tools_are_served(mcp, tool):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(tool)


@pytest.mark.parametrize("caller", [None, uuid4()])
def test_unadmitted_callers_are_rejected_before_touching_the_case(mcp, caller):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.FILING_SIGNALS, caller=caller)
    with mcp.d.database.transaction() as connection:
        assert not connection.execute("SELECT 1 FROM agent_operations").fetchall()


@pytest.mark.parametrize("field", ["dispatch_id", "lease", "operation_id"])
def test_wrong_dispatch_lease_or_operation_is_rejected(mcp, field):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.FILING_SIGNALS, **{field: uuid4()})


def test_expired_dispatch_is_rejected(mcp):
    with mcp.d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
            (datetime.now(UTC) - timedelta(seconds=1), mcp.invocation.dispatch_id),
        )
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.FILING_SIGNALS)


def test_stale_lease_is_rejected(mcp):
    mcp.reserve()
    with mcp.d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_tasks SET lease_id=%s WHERE task_id=%s",
            (uuid4(), mcp.task.task_id),
        )
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.FILING_SIGNALS, reserve_credit=False)


def test_unconfigured_authority_is_unavailable_not_rejected(mcp):
    mcp.reserve()
    mcp.d.authority.workloads = {}
    with pytest.raises(ToolError, match="authority_unavailable"):
        mcp.call(Tool.FILING_SIGNALS, reserve_credit=False)


def test_stored_data_schema_mismatch_is_unavailable_and_logs_only_the_class(caplog):
    # A pydantic error on stored case data (stale image vs newer contracts) is a server fault.
    class Stale(FraudToolService):
        def invoke(self, caller, tool, request, *, now=None):
            DocumentReview.model_validate({"review_id": str(uuid4()), "ssn_last4": "1234"})

    arguments = {k: str(uuid4()) for k in ("dispatch_id", "lease", "operation_id")}
    with pytest.raises(ToolError) as caught:
        Stale(None, set()).call(CALLER, Tool.SCORE, arguments)
    assert str(caught.value) == "authority_unavailable"
    assert "error=ValidationError" in caplog.text
    assert "1234" not in caplog.text


def test_errors_and_logs_carry_no_case_data(mcp, caplog):
    with pytest.raises(ToolError) as caught:
        mcp.call(Tool.FILING_SIGNALS, lease=uuid4())
    assert str(caught.value) == "authority_rejected"
    assert str(mcp.task.case_id) not in caplog.text
    assert str(mcp.invocation.dispatch_id) not in caplog.text


def test_calls_leave_ledger_and_audit_records(mcp):
    mcp.call(Tool.FILING_SIGNALS)
    with mcp.d.database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT count(*) n FROM agent_operations WHERE task_id=%s", (mcp.task.task_id,)
            ).fetchone()["n"]
            == 1
        )


KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
TENANT = uuid4()
AUDIENCE = "api://filewize-fraud-mcp"


def token(**changes):
    now = datetime.now(UTC)
    claims = {
        "aud": AUDIENCE,
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": str(TENANT),
        "oid": str(CALLER),
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=5),
    } | changes
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, KEY, "RS256")


@pytest.fixture
def verifier():
    verifier = EntraCallerVerifier(SimpleNamespace(tenant_id=TENANT, fraud_mcp_audience=AUDIENCE))
    verifier.keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=KEY.public_key())
    )
    return verifier


def test_verifier_accepts_both_entra_issuer_formats(verifier):
    assert verifier(token()) == CALLER
    assert verifier(token(iss=f"https://sts.windows.net/{TENANT}/")) == CALLER


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "api://other"},
        {"tid": str(uuid4())},
        {"iss": "https://login.microsoftonline.com/other/v2.0"},
        {"exp": datetime.now(UTC) - timedelta(minutes=1)},
        {"oid": None},
        {"oid": "not-a-guid"},
    ],
)
def test_verifier_rejects_wrong_audience_tenant_issuer_expiry_or_missing_caller(verifier, changes):
    with pytest.raises(CaseError) as caught:
        verifier(token(**changes))
    assert caught.value.status == 401


def test_verifier_rejects_tokens_signed_by_another_key(verifier):
    forged = jwt.encode(
        {"aud": AUDIENCE, "oid": str(CALLER)},
        rsa.generate_private_key(public_exponent=65537, key_size=2048),
        "RS256",
    )
    with pytest.raises(CaseError):
        verifier(forged)


def test_verifier_requires_tenant_and_audience():
    with pytest.raises(ValueError):
        EntraCallerVerifier(SimpleNamespace(tenant_id=None, fraud_mcp_audience=AUDIENCE))
    with pytest.raises(ValueError):
        EntraCallerVerifier(SimpleNamespace(tenant_id=TENANT, fraud_mcp_audience=None))


def rpc(client, method, params=None, **headers):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"accept": "application/json, text/event-stream"} | headers,
    )


def test_http_requires_a_valid_bearer_and_serves_exactly_the_fraud_tools(mcp):
    def verify(value):
        if value != "good":
            raise CaseError("invalid_access_token", 401)
        return CALLER

    with TestClient(create_app(mcp.service, verify)) as client:
        assert client.get("/healthz").status_code == 200
        assert rpc(client, "tools/list").status_code == 401
        assert rpc(client, "tools/list", authorization="Bearer bad").status_code == 401
        assert rpc(client, "tools/list", authorization="Basic good").status_code == 401
        listed = rpc(client, "tools/list", authorization="Bearer good")
        assert listed.status_code == 200
        names = {tool["name"] for tool in listed.json()["result"]["tools"]}
        assert names == {
            "read_filing_signals",
            "read_device_signals",
            "read_history_signals",
            "score_simulated",
        }

        mcp.reserve()
        called = rpc(
            client,
            "tools/call",
            {
                "name": "read_filing_signals",
                "arguments": {
                    "dispatch_id": str(mcp.invocation.dispatch_id),
                    "lease": str(mcp.lease),
                    "operation_id": str(
                        reference(mcp.task.task_id, f"tool:{Tool.FILING_SIGNALS}:None")
                    ),
                },
            },
            authorization="Bearer good",
        )
        result = called.json()["result"]
        assert not result.get("isError")
        text = result["content"][0]["text"]
        assert Observation.model_validate(json.loads(text)).state == "completed"
