import copy
import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from conftest import EXAMINER, OTHER_EXAMINER
from fastapi.testclient import TestClient
from filewize.auth import Principal
from filewize.cloud.tables import ExaminerOutbox, QueueProjection
from filewize.cloud.workforce import WorkforceRuntime, create_workforce_app
from filewize.config import Settings
from filewize.contracts import CaseCommand, InputVersions


class Entity(dict):
    metadata = {"etag": "test-version"}


class Table:
    def __init__(self):
        self.content = {}

    def get_entity(self, partition, key):
        try:
            return Entity(copy.deepcopy(self.content[partition, key]))
        except KeyError:
            raise ResourceNotFoundError("test row absent") from None

    def create_entity(self, entity):
        key = entity["PartitionKey"], entity["RowKey"]
        if key in self.content:
            raise ResourceExistsError("test row exists")
        self.content[key] = copy.deepcopy(dict(entity))

    def update_entity(self, entity, **_kwargs):
        key = entity["PartitionKey"], entity["RowKey"]
        self.content[key].update(copy.deepcopy(dict(entity)))

    def query_entities(self, query, *, parameters=None, select=None, **_kwargs):
        parameters = parameters or {}
        for (partition, _), value in list(self.content.items()):
            if (
                query == "synthetic eq true"
                and value.get("synthetic") is True
                or parameters.get("owner") == partition
                or parameters.get("pending") == value.get("state")
            ):
                yield Entity(
                    copy.deepcopy(
                        {key: value[key] for key in select if key in value} if select else value
                    )
                )


@pytest.fixture
def workforce():
    now = datetime.now(UTC)
    command = CaseCommand(
        message_id=uuid4(),
        case_id=uuid4(),
        correlation_id=uuid4(),
        created_at=now,
        expires_at=now + timedelta(hours=1),
        examiner_id=EXAMINER,
        record_version=1,
        inputs=InputVersions(
            filing=1,
            evidence=1,
            proofing_requirement=1,
            policy="synthetic-v1",
        ),
    )
    runtime = WorkforceRuntime(QueueProjection(Table()), ExaminerOutbox(Table()), None)
    runtime.projection.update(command, "NeedsExaminerReview", 3, "high_risk")
    settings = Settings(
        _env_file=None,
        tenant_id=uuid4(),
        workforce_client_id=uuid4(),
        workforce_spa_client_id=uuid4(),
        table_account_url="https://synthetic.table.core.windows.net",
        servicebus_namespace="synthetic.servicebus.windows.net",
        examiner_queue="examiner-decisions",
    )

    @contextmanager
    def factory(_settings):
        yield runtime

    app = create_workforce_app(settings, runtime_factory=factory)
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        EXAMINER,
        frozenset({"Examiner"}),
    )
    with TestClient(app) as client:
        yield client, app, runtime, command


def decision():
    return {
        "request_id": str(uuid4()),
        "expected_record_version": 3,
        "action": "release_hold_simulated",
        "rationale": "reviewed_synthetic_evidence",
    }


def test_callback_is_served_uncached_without_opener_isolation(tmp_path):
    (tmp_path / "auth").mkdir()
    (tmp_path / "index.html").write_text("<p>synthetic UI</p>", encoding="utf-8")
    (tmp_path / "auth" / "callback.html").write_text("<p>synthetic callback</p>", encoding="utf-8")
    with TestClient(
        create_workforce_app(Settings(_env_file=None), static_directory=str(tmp_path))
    ) as client:
        response = client.get("/auth/callback.html")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "cross-origin-opener-policy" not in response.headers
    assert "x-frame-options" not in response.headers
    assert response.headers["content-security-policy"] == (
        "frame-ancestors 'self' https://teams.microsoft.com "
        "https://*.teams.microsoft.com https://*.cloud.microsoft"
    )


def test_workbench_and_teams_pages_restrict_framing_without_cached_identity(tmp_path):
    (tmp_path / "teams").mkdir()
    (tmp_path / "index.html").write_text("<p>synthetic UI</p>", encoding="utf-8")
    (tmp_path / "teams" / "config.html").write_text("<p>synthetic tab config</p>", encoding="utf-8")
    with TestClient(
        create_workforce_app(Settings(_env_file=None), static_directory=str(tmp_path))
    ) as client:
        for path in ("/", "/teams/config.html", "/configuration", "/api/queue"):
            response = client.get(path)
            assert response.headers["cache-control"] == "no-store"
            assert "https://*.cloud.microsoft" in response.headers["content-security-policy"]
            assert "x-frame-options" not in response.headers


def test_workforce_scope_and_subject_bound_queue(workforce):
    client, app, _, command = workforce
    assert len(client.get("/api/queue").json()["cases"]) == 1
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        OTHER_EXAMINER,
        frozenset({"Examiner"}),
    )
    assert client.get("/api/queue").json()["cases"] == []
    assert (
        client.post(f"/api/cases/{command.case_id}/decisions", json=decision()).status_code == 404
    )
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        EXAMINER,
        frozenset({"ExaminerAssistant"}),
    )
    assert client.get("/api/queue").status_code == 403


def test_journey_routes_require_examiner_and_fail_closed_without_a_database(workforce):
    client, app, _, _ = workforce
    assert app.state.journey is None
    assert client.get("/api/journey").status_code == 404
    assert client.get("/api/journey/FW-2026-ABCDEF01").json()["error"]["code"] == "case_not_found"


def test_journey_routes_pass_the_authenticated_principal_to_the_projection(workforce):
    client, app, _, _ = workforce
    seen = []

    class Stub:
        def list_for(self, principal):
            seen.append(("list", principal.subject))
            return []

        def get(self, principal, claim_reference):
            seen.append((claim_reference, principal.subject))
            return {"claim_reference": claim_reference}

    app.state.journey = Stub()
    assert client.get("/api/journey").json() == []
    assert client.get("/api/journey/FW-2026-ABCDEF01").status_code == 200
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        EXAMINER,
        frozenset({"ExaminerAssistant"}),
    )
    assert client.get("/api/journey").status_code == 403
    assert seen == [("list", EXAMINER), ("FW-2026-ABCDEF01", EXAMINER)]


def test_help_inquiries_route_requires_examiner_and_passes_the_principal(workforce):
    client, app, _, _ = workforce
    assert app.state.help_inquiries is None
    assert client.get("/api/help-inquiries").json() == {
        "error": {"code": "help_inquiries_not_configured"}
    }
    seen = []

    class Stub:
        def list_for(self, principal):
            seen.append(principal.subject)
            return []

    app.state.help_inquiries = Stub()
    assert client.get("/api/help-inquiries").json() == []
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Supervisor", "Taxpayer"})
    )
    assert client.get("/api/help-inquiries").status_code == 403
    assert seen == [EXAMINER]


def test_supervisor_aggregates_are_role_scoped_without_individual_evidence(workforce):
    client, app, runtime, command = workforce
    assert client.get("/api/supervisor/overview").status_code == 403
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        OTHER_EXAMINER, frozenset({"Supervisor"})
    )
    assert client.get("/api/access").json() == {"roles": ["Supervisor"]}
    assert client.get("/api/queue").status_code == 403
    assert (
        client.post(f"/api/cases/{command.case_id}/decisions", json=decision()).status_code == 403
    )
    row = runtime.projection.table.content[str(EXAMINER), str(command.case_id)]
    row["private_canary"] = "DO_NOT_DISCLOSE_TAXPAYER"
    row["expires_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    response = client.get("/api/supervisor/overview")
    assert response.status_code == 200
    summary = response.json()
    assert summary["case_count"] == 1
    assert summary["exceptions"]["awaiting_examiner"] == 1
    assert summary["exceptions"]["overdue_nonterminal"] == 1
    assert set(summary["metrics"].values()) == {"unavailable"}
    assert summary["business_acknowledgment"] == "not_inferred"
    for secret in (str(command.case_id), str(EXAMINER), "DO_NOT_DISCLOSE_TAXPAYER", "high_risk"):
        assert secret not in response.text


def test_supervisor_does_not_admit_real_rows_or_mislabel_terminal_deadlines(workforce):
    client, app, runtime, command = workforce
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        OTHER_EXAMINER, frozenset({"Supervisor"})
    )
    row = runtime.projection.table.content[str(EXAMINER), str(command.case_id)]
    row.update(state="Held", expires_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat())
    assert client.get("/api/supervisor/overview").json()["exceptions"]["overdue_nonterminal"] == 0
    row["synthetic"] = False
    assert client.get("/api/supervisor/overview").json()["case_count"] == 0
    row.update(synthetic=True, expires_at="invalid")
    assert client.get("/api/supervisor/overview").status_code == 503


def test_supervisor_large_projection_refuses_partial_aggregate(workforce, monkeypatch):
    client, app, runtime, command = workforce
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        OTHER_EXAMINER, frozenset({"Supervisor"})
    )
    row = runtime.projection.table.content[str(EXAMINER), str(command.case_id)]

    def query(filter, *, select, results_per_page):
        assert filter == "synthetic eq true"
        assert select == ["state", "expires_at", "updated_at"]
        for _ in range(10_001):
            yield {key: row[key] for key in select}

    monkeypatch.setattr(runtime.projection.table, "query_entities", query)
    response = client.get("/api/supervisor/overview")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "supervisor_projection_limit_exceeded"
    assert "case_count" not in response.json()


def test_decision_is_durable_pending_not_a_confirmed_execution(workforce):
    client, _, runtime, command = workforce
    body = decision()
    url = f"/api/cases/{command.case_id}/decisions"
    response = client.post(url, json=body)
    assert response.status_code == 202
    assert response.json()["status"] == "pending_local_ack"
    assert client.get("/api/queue").json()["cases"][0]["state"] == "NeedsExaminerReview"
    assert len(runtime.outbox.table.content) == 1
    request = runtime.outbox.get(EXAMINER, body["request_id"])
    assert request.actor_id == EXAMINER
    runtime.projection.update(command, "Held", 4, "examiner_retained_hold")
    assert client.post(url, json=body).status_code == 202
    assert client.post(url, json=body | {"action": "retain_hold"}).status_code == 409
    assert len(runtime.outbox.table.content) == 1


def test_low_risk_case_can_request_release_only_after_policy_routes_to_review(workforce):
    client, _, runtime, command = workforce
    runtime.projection.update(command, "NeedsExaminerReview", 3, "human_approval_required")
    response = client.post(
        f"/api/cases/{command.case_id}/decisions",
        json=decision(),
    )
    assert response.status_code == 202
    assert response.json()["status"] == "pending_local_ack"


def test_client_cannot_assert_examiner_identity_or_override_proofing(workforce):
    client, _, runtime, command = workforce
    url = f"/api/cases/{command.case_id}/decisions"
    assert client.post(url, json=decision() | {"actor_id": str(OTHER_EXAMINER)}).status_code == 422
    runtime.projection.update(command, "NeedsExaminerReview", 3, "proofing_not_passed")
    assert client.post(url, json=decision()).json()["error"]["code"] == "release_not_eligible"
    assert client.post(url, json=decision() | {"action": "retain_hold"}).status_code == 202


def test_examiner_projection_exposes_only_allowlisted_challenge_status():
    projected = QueueProjection.public(
        {
            "RowKey": "synthetic-case",
            "record_version": 4,
            "state": "NeedsExaminerReview",
            "reason": "human_approval_required",
            "return_challenge_status": "passed",
            "challenge_token": "must-not-escape",
        }
    )
    assert projected["return_challenge_status"] == "passed"
    assert "challenge_token" not in projected


def test_outage_and_expiry_do_not_erase_decisions(workforce):
    client, _, runtime, command = workforce
    body = decision()
    client.post(f"/api/cases/{command.case_id}/decisions", json=body)

    def unavailable(_request):
        raise AzureError("synthetic transport outage")

    with pytest.raises(AzureError):
        runtime.outbox.flush(unavailable)
    assert runtime.outbox.list_for(EXAMINER)[0]["delivery"] == "pending"
    runtime.outbox.flush(unavailable, now=command.expires_at + timedelta(hours=1))
    assert runtime.outbox.list_for(EXAMINER)[0]["delivery"] == "expired"


def test_stale_projection_cannot_roll_back_confirmed_terminal_state(workforce):
    _, _, runtime, command = workforce
    runtime.projection.update(command, "HoldReleased", 5, "receipt_confirmed")
    runtime.projection.update(command, "Assessing", 2, "stale")
    runtime.projection.update(command, "recovery_required", 5, "rejected_later_request")
    assert runtime.projection.list_for(EXAMINER)[0]["state"] == "HoldReleased"


def test_workforce_unconfigured_has_no_anonymous_fallback():
    app = create_workforce_app(Settings(_env_file=None))
    with TestClient(app) as client:
        assert client.get("/configuration").json()["configured"] is False
        assert client.get("/api/queue").status_code == 503
        assert "payload" not in json.dumps(client.get("/configuration").json())


def test_publisher_can_drain_owned_outbox_while_http_identity_remains_disabled():
    settings = Settings(
        _env_file=None,
        table_account_url="https://synthetic.table.core.windows.net",
        servicebus_namespace="synthetic.servicebus.windows.net",
        examiner_queue="examiner-decisions",
    )
    value = WorkforceRuntime(QueueProjection(Table()), ExaminerOutbox(Table()), None)

    @contextmanager
    def factory(_settings):
        yield value

    app = create_workforce_app(settings, runtime_factory=factory)
    with TestClient(app) as client:
        assert app.state.runtime is value and value.publisher_task is not None
        assert client.get("/configuration").json()["configured"] is False
        assert client.get("/api/queue").status_code == 503
        deadline = time.monotonic() + 2
        while value.last_dispatch_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json()["identity"] == "not_configured"
        value.last_dispatch_at = datetime.now(UTC) - timedelta(minutes=1)
        assert client.get("/health/ready").status_code == 503


def test_dispatch_never_sends_a_message_ttl_beyond_the_transport_limit():
    from types import SimpleNamespace

    from filewize.expiry import MAX_TRANSPORT_TTL, NO_EXPIRY

    sent = []
    sender = SimpleNamespace(send_messages=lambda message, timeout: sent.append(message))
    runtime = WorkforceRuntime(QueueProjection(Table()), ExaminerOutbox(Table()), sender)
    request = SimpleNamespace(
        actor_id="synthetic",
        case_id=uuid4(),
        expires_at=NO_EXPIRY,
        message_id=uuid4(),
        correlation_id=uuid4(),
        kind="human_decision_request",
        model_dump_json=lambda: "{}",
    )
    runtime.send(request)
    assert sent[0].time_to_live == MAX_TRANSPORT_TTL


def test_arm_storage_endpoint_urls_are_accepted_without_weakening_https_requirement():
    settings = Settings(
        _env_file=None,
        exchange_account_url="https://synthetic.blob.core.windows.net/",
        table_account_url="https://synthetic.table.core.windows.net/",
    )
    assert settings.exchange_account_url == "https://synthetic.blob.core.windows.net"
    assert settings.table_account_url == "https://synthetic.table.core.windows.net"
    with pytest.raises(ValueError):
        Settings(_env_file=None, exchange_account_url="http://synthetic.blob.core.windows.net/")
