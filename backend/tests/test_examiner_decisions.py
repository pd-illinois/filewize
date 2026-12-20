"""Package-bound examiner decisions against a disposable PostgreSQL database."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from azure.core.exceptions import AzureError
from conftest import EXAMINER, OTHER_EXAMINER
from fastapi.testclient import TestClient
from filewize.auth import Principal
from filewize.cloud.bootstrap import grant_examiner_journey
from filewize.cloud.tables import ExaminerOutbox, QueueProjection
from filewize.cloud.workforce import WorkforceRuntime, create_workforce_app
from filewize.config import Settings
from filewize.contracts import CaseCommand
from filewize.examiner_decisions import ExaminerDecisions
from filewize.examiner_packages import ExaminerPackageService
from psycopg import errors, sql
from test_cloud_bootstrap import RoleDatabase
from test_examiner_packages import ACTOR, case, facts_for  # noqa: F401
from test_release_eligibility import Clock, Source
from test_workforce import Table


class Harness:
    def __init__(self, database, case_record, clock=None):
        self.database = database
        self.case = case_record
        now = datetime.now(UTC)
        with database.transaction() as connection:
            self.version = connection.execute(
                "SELECT record_version FROM cases WHERE case_id=%s", (case_record.case_id,)
            ).fetchone()["record_version"]
        self.command = CaseCommand(
            message_id=uuid4(),
            case_id=case_record.case_id,
            correlation_id=uuid4(),
            created_at=now,
            expires_at=now + timedelta(hours=1),
            examiner_id=EXAMINER,
            record_version=self.version,
            inputs=case_record.inputs,
        )
        self.runtime = WorkforceRuntime(QueueProjection(Table()), ExaminerOutbox(Table()), None)
        self.runtime.projection.update(
            self.command, "NeedsExaminerReview", self.version, "human_approval_required"
        )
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
            yield self.runtime

        self.app = create_workforce_app(settings, runtime_factory=factory)
        self.app.state.examiner_decisions = ExaminerDecisions(database, clock=clock or Clock())
        self.as_principal(Principal(EXAMINER, frozenset({"Examiner"})))

    def as_principal(self, principal):
        self.app.dependency_overrides[self.app.state.authentication] = lambda: principal

    def package(self, **overrides):
        return ExaminerPackageService(
            self.database, Source(facts_for(self.case, **overrides)), clock=Clock()
        ).assemble(self.case.case_id, actor=ACTOR)

    def body(self, package, **overrides):
        return {
            "request_id": str(uuid4()),
            "package_id": str(package.package_id),
            "expected_record_version": self.version,
            "action": "release_hold_simulated",
            "rationale": "reviewed_synthetic_evidence",
        } | overrides

    @property
    def url(self):
        return f"/api/cases/{self.case.case_id}/package-decisions"

    def audit(self, request_id=None):
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT action,outcome_code,actor_id FROM examiner_decision_audit "
                "WHERE (%s::uuid IS NULL OR request_id=%s) ORDER BY occurred_at",
                (request_id, request_id),
            ).fetchall()
        return [(row["action"], row["outcome_code"]) for row in rows], rows

    def bindings(self):
        with self.database.transaction() as connection:
            return connection.execute("SELECT * FROM examiner_package_decisions").fetchall()


OPEN_CLIENTS: list[TestClient] = []


@pytest.fixture(autouse=True)
def close_clients():
    yield
    while OPEN_CLIENTS:
        OPEN_CLIENTS.pop().__exit__(None, None, None)


def make(database, case, clock=None):  # noqa: F811
    harness = Harness(database, case, clock)
    client = TestClient(harness.app)
    client.__enter__()
    OPEN_CLIENTS.append(client)
    return client, harness


def test_release_decision_is_bound_to_the_reviewed_package_and_audited(database, case):  # noqa: F811
    client, h = make(database, case)
    package = h.package()
    body = h.body(package)
    response = client.post(h.url, json=body)
    assert response.status_code == 202
    assert response.json()["status"] == "pending_local_ack"
    assert len(h.runtime.outbox.table.content) == 1
    (binding,) = h.bindings()
    assert binding["package_id"] == package.package_id and binding["actor_id"] == EXAMINER
    events, rows = h.audit(body["request_id"])
    assert events == [("decision_requested", "requested"), ("decision_staged", "pending_local_ack")]
    assert {row["actor_id"] for row in rows} == {EXAMINER}
    assert client.get(f"/api/cases/{case.case_id}/evidence-package").json()["status"] == "ready"


def test_replay_returns_the_same_result_and_a_changed_payload_is_refused(database, case):  # noqa: F811
    client, h = make(database, case)
    body = h.body(h.package())
    assert client.post(h.url, json=body).status_code == 202
    assert client.post(h.url, json=body).status_code == 202
    assert len(h.runtime.outbox.table.content) == 1
    events, _ = h.audit(body["request_id"])
    assert events.count(("decision_staged", "pending_local_ack")) == 1
    changed = client.post(h.url, json=body | {"action": "retain_hold"})
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "idempotency_key_reused"
    assert len(h.runtime.outbox.table.content) == 1
    assert ("decision_rejected", "idempotency_key_reused") in h.audit(body["request_id"])[0]


@pytest.mark.parametrize(
    "overrides",
    [{"identity": None}, {"unresolved_fraud_indicators": ["synthetic_indicator"]}],
)
def test_release_needs_a_complete_package_that_recommends_release_review(
    database,
    case,  # noqa: F811
    overrides,
):
    client, h = make(database, case)
    package = h.package(**overrides)
    refused = client.post(h.url, json=h.body(package))
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "release_not_recommended"
    assert not h.runtime.outbox.table.content
    assert h.audit()[0][-1] == ("decision_rejected", "release_not_recommended")
    retained = client.post(
        h.url, json=h.body(package, action="retain_hold", rationale="additional_review_required")
    )
    assert retained.status_code == 202


def test_stale_or_superseded_packages_cannot_support_a_decision(database, case):  # noqa: F811
    client, h = make(database, case)
    first = h.package()
    newer = h.package(unresolved_fraud_indicators=["synthetic_indicator"])
    superseded = client.post(h.url, json=h.body(first))
    assert superseded.json()["error"]["code"] == "package_stale"
    with database.transaction() as connection:
        connection.execute("UPDATE cases SET record_version=record_version+1")
    changed = client.post(
        h.url, json=h.body(newer, action="retain_hold", rationale="additional_review_required")
    )
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "package_stale"
    assert not h.runtime.outbox.table.content


def test_decision_must_name_the_record_version_of_the_package(database, case):  # noqa: F811
    client, h = make(database, case)
    body = h.body(h.package(), expected_record_version=h.version + 1)
    refused = client.post(h.url, json=body)
    assert refused.json()["error"]["code"] == "stale_record_version"
    assert not h.runtime.outbox.table.content


def test_an_old_package_cannot_authorize_release(database, case):  # noqa: F811
    late = Clock()
    late.advance(hours=1)
    client, h = make(database, case, clock=late)
    refused = client.post(h.url, json=h.body(h.package()))
    assert refused.json()["error"]["code"] == "package_expired"
    retained = client.post(
        h.url,
        json=h.body(h.package(), action="retain_hold", rationale="additional_review_required"),
    )
    assert retained.status_code == 202


@pytest.mark.parametrize("roles", [frozenset(), frozenset({"Supervisor"}), frozenset({"Agent"})])
def test_only_the_examiner_role_can_read_or_decide(database, case, roles):  # noqa: F811
    client, h = make(database, case)
    package = h.package()
    h.as_principal(Principal(EXAMINER, roles))
    assert client.get(f"/api/cases/{case.case_id}/evidence-package").status_code == 403
    assert client.post(h.url, json=h.body(package)).status_code == 403
    assert not h.bindings() and not h.runtime.outbox.table.content


def test_an_examiner_cannot_read_or_decide_on_another_examiners_case(database, case):  # noqa: F811
    client, h = make(database, case)
    package = h.package()
    h.as_principal(Principal(OTHER_EXAMINER, frozenset({"Examiner"})))
    assert client.get(f"/api/cases/{case.case_id}/evidence-package").status_code == 404
    refused = client.post(h.url, json=h.body(package))
    assert refused.status_code == 404
    assert not h.bindings() and not h.runtime.outbox.table.content


def test_missing_package_is_not_found(database, case):  # noqa: F811
    client, h = make(database, case)
    assert client.get(f"/api/cases/{case.case_id}/evidence-package").status_code == 404
    refused = client.post(h.url, json=h.body(h.package()) | {"package_id": str(uuid4())})
    assert refused.json()["error"]["code"] == "package_not_found"


def test_client_cannot_assert_identity_or_extra_fields(database, case):  # noqa: F811
    client, h = make(database, case)
    body = h.body(h.package()) | {"actor_id": str(OTHER_EXAMINER)}
    assert client.post(h.url, json=body).status_code == 422


def store_summary(database, case):  # noqa: F811
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO examiner_case_summaries (summary_id,case_id,record_version,package_id,"
            "requested_by,generated_by,generated_at,filename,document_sha256,document) "
            "SELECT %s,%s,1,package_id,%s,%s,now(),'FW-2026-AAAAAAAA-case-summary.docx',%s,%s "
            "FROM examiner_packages WHERE case_id=%s LIMIT 1",
            (
                uuid4(),
                case.case_id,
                EXAMINER,
                "examiner_assistant:test",
                "0" * 64,
                b"PK-synthetic",
                case.case_id,
            ),
        )


def test_summary_download_is_an_attachment_for_the_owning_examiner_only(database, case):  # noqa: F811
    client, h = make(database, case)
    assert client.get(f"/api/cases/{case.case_id}/summary").status_code == 404
    h.package()
    store_summary(database, case)
    found = client.get(f"/api/cases/{case.case_id}/summary")
    assert found.status_code == 200 and found.content == b"PK-synthetic"
    assert found.headers["content-disposition"] == (
        'attachment; filename="FW-2026-AAAAAAAA-case-summary.docx"'
    )
    assert found.headers["cache-control"] == "no-store"
    assert found.headers["x-content-type-options"] == "nosniff"
    h.as_principal(Principal(OTHER_EXAMINER, frozenset({"Examiner"})))
    assert client.get(f"/api/cases/{case.case_id}/summary").status_code == 404
    h.as_principal(Principal(EXAMINER, frozenset({"Supervisor"})))
    assert client.get(f"/api/cases/{case.case_id}/summary").status_code == 403


def test_journey_role_reads_only_the_summary_document_columns(database, case):  # noqa: F811
    role = f"test_examiner_journey_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_journey(connection, name, role)
    restricted = RoleDatabase(database, role)
    with restricted.transaction() as connection:
        connection.execute("SELECT filename,document FROM examiner_case_summaries")
    for statement in (
        "SELECT requested_by FROM examiner_case_summaries",
        "INSERT INTO examiner_case_summaries SELECT * FROM examiner_case_summaries",
        "DELETE FROM examiner_case_summaries",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)


def test_decision_outage_is_reported_and_audited_without_fabricated_success(database, case):  # noqa: F811
    client, h = make(database, case)
    body = h.body(h.package())

    def unavailable(_request):
        raise AzureError("synthetic outage")

    h.runtime.outbox.stage = unavailable
    refused = client.post(h.url, json=body)
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "azure_dependency_unavailable"
    events, _ = h.audit(body["request_id"])
    assert events == [
        ("decision_requested", "requested"),
        ("decision_rejected", "decision_unavailable"),
    ]
    assert not h.runtime.outbox.table.content


def test_packages_and_audit_are_append_only(database, case):  # noqa: F811
    client, h = make(database, case)
    assert client.post(h.url, json=h.body(h.package())).status_code == 202
    for statement in (
        "UPDATE examiner_decision_audit SET outcome_code='x'",
        "DELETE FROM examiner_decision_audit",
        "UPDATE examiner_package_decisions SET action='retain_hold'",
        "DELETE FROM examiner_package_decisions",
    ):
        with pytest.raises(Exception, match="immutable|append"), database.transaction() as c:
            c.execute(statement)


def test_examiner_database_role_reads_packages_and_records_decisions_only(database, case):  # noqa: F811
    role = f"test_examiner_pkg_{uuid4().hex[:12]}"
    with database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_journey(connection, name, role)
    client, h = make(database, case)
    package = h.package()
    h.app.state.examiner_decisions = ExaminerDecisions(RoleDatabase(database, role), clock=Clock())
    body = h.body(package)
    assert client.get(f"/api/cases/{case.case_id}/evidence-package").status_code == 200
    assert client.post(h.url, json=body).status_code == 202
    restricted = RoleDatabase(database, role)
    for statement in (
        "UPDATE examiner_packages SET status='ready'",
        "DELETE FROM examiner_packages",
        "INSERT INTO examiner_package_audit SELECT * FROM examiner_package_audit",
        "UPDATE examiner_package_decisions SET action='retain_hold'",
        "DELETE FROM examiner_decision_audit",
        "SELECT * FROM cases",
    ):
        with pytest.raises(errors.InsufficientPrivilege), restricted.transaction() as connection:
            connection.execute(statement)
