import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from filewize.agent_authority import reference
from filewize.errors import CaseError
from filewize.fraud_mcp import ToolError
from filewize.verification_mcp import (
    DESCRIPTIONS,
    VERIFICATION_TOOLS,
    VerificationToolService,
    create_app,
    verification_verifier,
)
from filewize_agents.contracts import Observation, Role, Tool
from starlette.testclient import TestClient
from test_agent_binding import charge
from test_agent_delivery import FakeTamperingScorer, create_delivery, started

CALLER = uuid4()
EXPECTED_NAMES = {
    "read_document_completeness",
    "read_id_extraction",
    "assess_document_tampering",
    "read_risk_handoff",
    "request_simulated_proofing",
    "read_simulated_proofing",
    "request_policy_evaluation",
    "evaluate_hold_release",
    "request_examiner_review",
}


@pytest.fixture
def mcp(database, principal, sample_quarantine, monkeypatch):
    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=True,
        clear_admissions=False,
    )
    _, invocation, identity, task, lease = started(d, Role.VERIFICATION)
    service = VerificationToolService(d.authority, {CALLER})
    monkeypatch.setattr(
        "filewize.azure_adapters.BlobQuarantine.read_document",
        lambda _s, _row: b"synthetic image bytes",
    )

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


def test_every_description_is_present_and_release_hold_is_not_served():
    assert set(DESCRIPTIONS) == set(VERIFICATION_TOOLS)
    assert Tool.RELEASE_HOLD not in VERIFICATION_TOOLS
    assert {tool.value for tool in VERIFICATION_TOOLS} == EXPECTED_NAMES


def test_read_tool_returns_an_observation_and_replays_without_new_credit(mcp):
    first = Observation.model_validate_json(mcp.call(Tool.DOCUMENTS))
    assert first.tool == Tool.DOCUMENTS
    assert Observation.model_validate_json(mcp.call(Tool.DOCUMENTS, reserve_credit=False)) == first


def test_tampering_runs_the_backend_scorer_and_returns_only_the_classification(mcp):
    scorer = FakeTamperingScorer("MANIPULATED")
    mcp.d.authority.tampering_scorer = scorer
    observation = Observation.model_validate_json(mcp.call(Tool.TAMPERING))
    assert observation.state == "completed" and observation.tool == Tool.TAMPERING
    assert "MANIPULATED" in observation.evidence[0].text
    assert "synthetic image bytes" not in observation.model_dump_json()
    mcp.call(Tool.TAMPERING, reserve_credit=False)
    assert len(scorer.calls) == 1


def test_tampering_outage_is_unavailable_never_fabricated_success(mcp):
    mcp.d.authority.tampering_scorer = FakeTamperingScorer(error=True)
    observation = Observation.model_validate_json(mcp.call(Tool.TAMPERING))
    assert observation.state == "unavailable" and not observation.evidence


def test_release_hold_is_refused_and_leaves_no_ledger_entry(mcp):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.RELEASE_HOLD)
    with mcp.d.database.transaction() as connection:
        assert not connection.execute("SELECT 1 FROM agent_operations").fetchall()


@pytest.mark.parametrize("tool", [Tool.SCORE, Tool.FEATURES, Tool.FILING_SIGNALS, Tool.ORIGINALS])
def test_tools_outside_the_verification_set_are_refused(mcp, tool):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(tool)


@pytest.mark.parametrize(
    "extra", [{"proofing_path": "portal_simulation"}, {"approval": "yes"}, {"score": "0.01"}]
)
def test_caller_cannot_supply_paths_scores_or_approvals(mcp, extra):
    with pytest.raises(ToolError, match="invalid_tool_request"):
        mcp.call(Tool.PROOFING, **extra)


def test_proofing_without_prerequisites_is_rejected_by_the_authority(mcp):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.PROOFING)
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.RELEASE_EVALUATION)


def test_proofing_path_is_recovered_only_from_an_allowed_operation_binding():
    task = SimpleNamespace(
        task_id=uuid4(), allowed_proofing_paths=("assisted_simulation", "portal_simulation")
    )
    pick = VerificationToolService._proofing_path
    for path in task.allowed_proofing_paths:
        assert (
            pick(task, Tool.PROOFING, reference(task.task_id, f"tool:{Tool.PROOFING}:{path}"))
            == path
        )
    assert pick(task, Tool.PROOFING, uuid4()) is None
    assert pick(task, Tool.PROOFING, reference(task.task_id, f"tool:{Tool.PROOFING}:None")) is None
    narrowed = SimpleNamespace(
        task_id=task.task_id, allowed_proofing_paths=("assisted_simulation",)
    )
    portal = reference(task.task_id, f"tool:{Tool.PROOFING}:portal_simulation")
    assert pick(narrowed, Tool.PROOFING, portal) is None
    assert pick(task, Tool.DOCUMENTS, portal) is None


@pytest.mark.parametrize("caller", [None, uuid4()])
def test_unadmitted_callers_are_rejected_before_touching_the_case(mcp, caller):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.DOCUMENTS, caller=caller)
    with mcp.d.database.transaction() as connection:
        assert not connection.execute("SELECT 1 FROM agent_operations").fetchall()


@pytest.mark.parametrize("field", ["dispatch_id", "lease", "operation_id"])
def test_wrong_dispatch_lease_or_operation_is_rejected(mcp, field):
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.DOCUMENTS, **{field: uuid4()})


def test_a_fraud_dispatch_cannot_drive_verification_tools(mcp):
    _, fraud_invocation, _, fraud_task, fraud_lease = started(mcp.d, Role.FRAUD)
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.service.call(
            CALLER,
            Tool.DOCUMENTS,
            {
                "dispatch_id": str(fraud_invocation.dispatch_id),
                "lease": fraud_lease,
                "operation_id": str(reference(fraud_task.task_id, f"tool:{Tool.DOCUMENTS}:None")),
            },
        )


def test_expired_dispatch_is_rejected(mcp):
    with mcp.d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
            (datetime.now(UTC) - timedelta(seconds=1), mcp.invocation.dispatch_id),
        )
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.DOCUMENTS)


def test_stale_lease_is_rejected(mcp):
    mcp.reserve()
    with mcp.d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_tasks SET lease_id=%s WHERE task_id=%s",
            (uuid4(), mcp.task.task_id),
        )
    with pytest.raises(ToolError, match="authority_rejected"):
        mcp.call(Tool.DOCUMENTS, reserve_credit=False)


def test_unconfigured_authority_is_unavailable_not_rejected(mcp):
    mcp.reserve()
    mcp.d.authority.workloads = {}
    with pytest.raises(ToolError, match="authority_unavailable"):
        mcp.call(Tool.DOCUMENTS, reserve_credit=False)


def test_unexpected_faults_are_unavailable_and_log_only_the_class(caplog):
    class Faulty(VerificationToolService):
        def invoke(self, caller, tool, request, *, now=None):
            raise ValueError("ssn_last4=1234")

    arguments = {k: str(uuid4()) for k in ("dispatch_id", "lease", "operation_id")}
    with pytest.raises(ToolError) as caught:
        Faulty(None, set()).call(CALLER, Tool.DOCUMENTS, arguments)
    assert str(caught.value) == "authority_unavailable"
    assert "error=ValueError" in caplog.text and "1234" not in caplog.text


def test_errors_and_logs_carry_no_case_data(mcp, caplog):
    with pytest.raises(ToolError) as caught:
        mcp.call(Tool.DOCUMENTS, lease=uuid4())
    assert str(caught.value) == "authority_rejected"
    assert str(mcp.task.case_id) not in caplog.text
    assert str(mcp.invocation.dispatch_id) not in caplog.text


def test_verifier_uses_the_verification_audience_not_the_fraud_one():
    settings = SimpleNamespace(
        tenant_id=uuid4(),
        verification_mcp_audience="api://filewize-verification-mcp",
        fraud_mcp_audience="api://filewize-fraud-mcp",
    )
    assert verification_verifier(settings).audience == "api://filewize-verification-mcp"
    with pytest.raises(ValueError):
        verification_verifier(SimpleNamespace(tenant_id=uuid4(), verification_mcp_audience=None))


def rpc(client, method, params=None, **headers):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"accept": "application/json, text/event-stream"} | headers,
    )


def test_http_requires_a_valid_bearer_and_serves_exactly_the_verification_tools(mcp):
    def verify(value):
        if value != "good":
            raise CaseError("invalid_access_token", 401)
        return CALLER

    with TestClient(create_app(mcp.service, verify)) as client:
        assert client.get("/healthz").status_code == 200
        assert rpc(client, "tools/list").status_code == 401
        assert rpc(client, "tools/list", authorization="Bearer bad").status_code == 401
        listed = rpc(client, "tools/list", authorization="Bearer good")
        assert listed.status_code == 200
        tools = listed.json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == EXPECTED_NAMES
        assert all(
            set(tool["inputSchema"]["properties"]) == {"dispatch_id", "lease", "operation_id"}
            for tool in tools
        )

        mcp.reserve()
        called = rpc(
            client,
            "tools/call",
            {
                "name": "read_document_completeness",
                "arguments": {
                    "dispatch_id": str(mcp.invocation.dispatch_id),
                    "lease": str(mcp.lease),
                    "operation_id": str(reference(mcp.task.task_id, f"tool:{Tool.DOCUMENTS}:None")),
                },
            },
            authorization="Bearer good",
        )
        result = called.json()["result"]
        assert not result.get("isError")
        assert Observation.model_validate(json.loads(result["content"][0]["text"])).tool == (
            Tool.DOCUMENTS
        )
        refused = rpc(
            client,
            "tools/call",
            {"name": "release_hold", "arguments": {}},
            authorization="Bearer good",
        )
        assert refused.json()["result"]["isError"] is True
