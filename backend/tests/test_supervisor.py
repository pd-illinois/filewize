import copy
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode
from conftest import EXAMINER, OTHER_EXAMINER
from fastapi.testclient import TestClient
from filewize.auth import Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.cases import Cases
from filewize.cloud.supervisor import SupervisorProjection, synchronize
from filewize.cloud.tables import ExaminerOutbox, QueueProjection
from filewize.cloud.workforce import WorkforceRuntime, create_workforce_app
from filewize.contracts import CaseCommand, Filing, ProgressResult, SnapshotRequest
from filewize.errors import CaseError
from filewize.examiner_notifications import SubmissionDocument
from filewize.hybrid import HybridLedger
from filewize.supervisor import SupervisorAction, SupervisorCommand, SupervisorLedger


class Entity(dict):
    def __init__(self, value, version):
        super().__init__(copy.deepcopy(value))
        self.metadata = {"etag": str(version)}


class Table:
    def __init__(self):
        self.content, self.version = {}, 0

    def get_entity(self, partition, key):
        if (partition, key) not in self.content:
            raise ResourceNotFoundError("missing")
        return copy.deepcopy(self.content[partition, key])

    def create_entity(self, entity):
        key = entity["PartitionKey"], entity["RowKey"]
        if key in self.content:
            raise ResourceExistsError("duplicate")
        self.version += 1
        self.content[key] = Entity(entity, self.version)

    def upsert_entity(self, entity):
        self.version += 1
        self.content[entity["PartitionKey"], entity["RowKey"]] = Entity(entity, self.version)

    def submit_transaction(self, operations):
        for operation, entity, *options in operations:
            key = entity["PartitionKey"], entity["RowKey"]
            if operation == "create":
                if key in self.content:
                    raise ResourceExistsError("duplicate")
            elif self.content[key].metadata["etag"] != options[0]["etag"]:
                raise ResourceModifiedError("stale")
        for operation, entity, *options in operations:
            if operation == "update" and options[0]["mode"] == UpdateMode.MERGE:
                entity = {**self.get_entity(entity["PartitionKey"], entity["RowKey"]), **entity}
            self.upsert_entity(entity)

    def query_entities(self, _query, *, parameters=None, **_kwargs):
        p = parameters or {}
        for (partition, key), value in sorted(self.content.items()):
            if "project" in p and partition != p["project"]:
                continue
            if "kind" in p and value.get("kind") != p["kind"]:
                continue
            if any(name in p and value.get(name) != p[name] for name in ("status", "state")):
                continue
            if "owner" in p and (value.get("owner") if "project" in p else partition) != p["owner"]:
                continue
            if "after" in p and key <= p["after"]:
                continue
            if "reference" in p and value.get("claim_reference") != p["reference"]:
                continue
            if "zero" in p and value.get("open_escalations", 0) <= p["zero"]:
                continue
            yield copy.deepcopy(value)


class Store:
    def __init__(self):
        self.content = {}

    def put(self, kind, reference, value):
        self.content[kind, reference] = copy.deepcopy(value)

    def get(self, kind, reference):
        return copy.deepcopy(self.content[kind, reference])


@pytest.fixture
def supervision(database, principal):
    database.settings.supervisor_project_id = uuid4()
    database.settings.supervisor_reassignment_enabled = True
    with database.transaction() as connection:
        connection.execute("TRUNCATE supervisor_project CASCADE")
        connection.execute(
            "INSERT INTO supervisor_project(project_id) VALUES (%s)",
            (database.settings.supervisor_project_id,),
        )
        connection.execute(
            "INSERT INTO examiner_roster VALUES (%s,%s,true,'entra_role_assignment')",
            (OTHER_EXAMINER, datetime.now(UTC)),
        )
    case, _ = Cases(database).submit(
        principal,
        Filing(
            synthetic_reference="SYN-SUPERVISOR-TEST", tax_year=2025, requested_refund_cents=50000
        ),
        uuid4(),
    )
    with database.transaction() as connection:
        owner = connection.execute(
            "SELECT examiner_id FROM cases WHERE case_id=%s", (case.case_id,)
        ).fetchone()["examiner_id"]
        # Round-robin is independent of test persona IDs.
        target = OTHER_EXAMINER if owner == EXAMINER else EXAMINER
    ledger = SupervisorLedger(database)
    projection = SupervisorProjection(
        Table(), Store(), database.settings.supervisor_project_id, reassignment_enabled=True
    )
    synchronize(ledger, projection)
    projection.table.upsert_entity(
        {
            "PartitionKey": projection.partition,
            "RowKey": "roster",
            "kind": "roster",
            "members": json.dumps([{"examiner_id": str(target), "name": "Eligible examiner"}]),
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }
    )
    return ledger, projection, case, owner, target


@pytest.mark.parametrize("hosted", [False, True])
def test_sync_cli_uses_sdk_credentials_without_mutating_roster(supervision, monkeypatch, hosted):
    from azure.data.tables import TableServiceClient
    from filewize import cli, examiner_directory, protected_store

    ledger, projection, _, owner, _ = supervision
    database = ledger.database
    database.settings.supervisor_reassignment_enabled = False
    database.settings.table_account_url = "https://synthetic.table.core.windows.net"
    if hosted:
        database.settings.database_identity_client_id = uuid4()
        database.settings.directory_identity_client_id = uuid4()
        credential = MagicMock()
        credential_context = MagicMock()
        credential_context.__enter__.return_value = credential

        def managed_identity(*, client_id):
            assert client_id == str(database.settings.database_identity_client_id)
            return credential_context

        monkeypatch.setattr(cli, "ManagedIdentityCredential", managed_identity)
    with database.transaction() as connection:
        before = connection.execute("SELECT * FROM examiner_roster ORDER BY examiner_id").fetchall()

    class Tables(TableServiceClient):
        def __init__(self, *args, **kwargs):
            if hosted:
                assert kwargs["credential"] is credential
            super().__init__(*args, **kwargs)

        def get_table_client(self, table_name):
            assert table_name == "SupervisorWorkbench"
            return projection.table

    @contextmanager
    def store(_settings):
        yield projection.store

    @contextmanager
    def directory(_settings):
        yield lambda _path: {"id": str(owner), "displayName": "Examiner"}

    monkeypatch.setattr("sys.argv", ["filewize", "supervisor-sync"])
    monkeypatch.setattr(cli, "Settings", lambda: database.settings)
    monkeypatch.setattr(cli, "Database", lambda _settings: database)
    monkeypatch.setattr("azure.data.tables.TableServiceClient", Tables)
    monkeypatch.setattr(protected_store, "protected_store", store)
    monkeypatch.setattr(examiner_directory, "eligible_examiners", lambda _settings, _read: {owner})
    monkeypatch.setattr(examiner_directory, "directory_reader", directory)
    cli.main()

    with database.transaction() as connection:
        after = connection.execute("SELECT * FROM examiner_roster ORDER BY examiner_id").fetchall()
    assert after == before
    assert json.loads(projection.table.get_entity(projection.partition, "roster")["members"]) == [
        {"examiner_id": str(owner), "name": "Examiner"}
    ]
    assert projection.table.get_entity(projection.partition, "sync")["synced_at"]


def action(case, kind="escalate", **values):
    return SupervisorAction(
        request_id=uuid4(),
        expected_record_version=case.record_version,
        action=kind,
        reason_code="follow_up",
        reason="Please review this synthetic evidence question.",
        **values,
    )


def command(ledger, case, intent, actor=None):
    now = datetime.now(UTC)
    return SupervisorCommand(
        project_id=ledger.database.settings.supervisor_project_id,
        case_id=case.case_id,
        actor_id=actor or uuid4(),
        actor_role="Examiner" if intent.action == "escalate" else "Supervisor",
        created_at=now,
        expires_at=now + timedelta(minutes=5),
        intent=intent,
    )


def test_escalation_is_explicit_versioned_and_idempotent(supervision):
    ledger, projection, case, owner, _ = supervision
    intent = action(case)
    request = command(ledger, case, intent, owner)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(ledger.apply, [request, request]))
    assert results == [{"status": "recorded", "code": "supervisor_action_recorded"}] * 2
    snapshots = ledger.snapshots()
    escalation = snapshots[0].escalations[0]
    assert escalation["status"] == "requested"
    assert snapshots[0].submission.case.record_version == case.record_version
    assert len([item for item in snapshots[0].history if item["action"] == "escalate"]) == 1
    changed = request.model_copy(update={"actor_id": uuid4()})
    with pytest.raises(CaseError, match="idempotency_key_reused"):
        ledger.apply(changed)
    review = action(
        case,
        "return",
        escalation_id=UUID(escalation["escalation_id"]),
        expected_escalation_version=1,
    )
    assert ledger.apply(command(ledger, case, review))["status"] == "recorded"
    stale = action(
        case,
        "resolve",
        escalation_id=UUID(escalation["escalation_id"]),
        expected_escalation_version=1,
    )
    assert ledger.apply(command(ledger, case, stale))["code"] == "stale_escalation_version"
    synchronize(ledger, projection)
    assert projection.overview()["open_escalations"] == 0


@pytest.mark.parametrize("failure", ["wrong_owner", "expired", "stale", "terminal", "wrong_scope"])
def test_invalid_actions_do_not_change_cases(supervision, failure):
    ledger, _, case, owner, _ = supervision
    request = command(ledger, case, action(case), owner)
    if failure == "wrong_owner":
        request.actor_id = uuid4()
    elif failure == "expired":
        request.created_at -= timedelta(minutes=6)
        request.expires_at -= timedelta(minutes=6)
    elif failure == "stale":
        request.intent.expected_record_version += 1
    elif failure == "terminal":
        with ledger.database.transaction() as connection:
            connection.execute("UPDATE cases SET state='Held' WHERE case_id=%s", (case.case_id,))
    else:
        request.project_id = uuid4()
        with pytest.raises(CaseError, match="supervisor_scope_mismatch"):
            ledger.apply(request)
        return
    assert ledger.apply(request)["status"] == "rejected"
    assert not ledger.snapshots()[0].escalations
    assert not [
        item
        for item in ledger.snapshots()[0].history
        if item["actor_role"] in {"Supervisor", "Examiner"}
    ]


def test_reassignment_fences_access_and_old_work_without_replaying_work(supervision):
    ledger, projection, case, owner, target = supervision
    with ledger.database.transaction() as connection:
        original = connection.execute(
            "SELECT payload FROM outbox WHERE case_id=%s", (case.case_id,)
        ).fetchone()["payload"]
        counts = connection.execute(
            "SELECT (SELECT count(*) FROM outbox) AS outbox,"
            "(SELECT count(*) FROM agent_work_items) AS work,"
            "(SELECT count(*) FROM examiner_submission_outbox) AS notifications"
        ).fetchone()
    intent = action(case, "reassign", target_examiner_id=target)
    supervisor = uuid4()
    assert (
        projection.stage(supervisor, "Supervisor", case.case_id, intent)["status"]
        == "pending_local_ack"
    )
    with pytest.raises(CaseError, match="assignment_handoff_pending"):
        projection.require_owner(owner, case.case_id)
    synchronize(ledger, projection)
    projection.require_owner(target, case.case_id)
    with pytest.raises(CaseError, match="case_not_found"):
        projection.require_owner(owner, case.case_id)
    assert projection.request_status(supervisor, intent.request_id)["status"] == "recorded"
    assert projection.snapshot(case.case_id).assignment_follow_up is True
    assert (
        "before assessment resumes" in projection.snapshot(case.case_id).submission.case.next_step
    )
    with ledger.database.transaction() as connection:
        after = connection.execute(
            "SELECT (SELECT count(*) FROM outbox) AS outbox,"
            "(SELECT count(*) FROM agent_work_items) AS work,"
            "(SELECT count(*) FROM examiner_submission_outbox) AS notifications"
        ).fetchone()
        row = connection.execute("SELECT * FROM cases WHERE case_id=%s", (case.case_id,)).fetchone()
    assert after == counts
    assert row["record_version"] == case.record_version + 1
    assert row["state"] == case.state
    old = CaseCommand.model_validate(original)
    now = datetime.now(UTC)
    common = dict(
        message_id=uuid4(),
        case_id=case.case_id,
        correlation_id=old.correlation_id,
        command_id=old.message_id,
        created_at=now,
        expires_at=old.expires_at,
        expected_record_version=row["record_version"],
        inputs=old.inputs,
    )
    progress = ProgressResult(**common, state="Assessing", reason="assessment_started")
    with pytest.raises(CaseError, match="assignment_changed"):
        Cases(ledger.database).accept_result(progress)
    with pytest.raises(CaseError, match="assignment_changed"):
        HybridLedger(ledger.database, Store()).accept(SnapshotRequest(**common))
    with pytest.raises(CaseError, match="supervisor_request_not_found"):
        projection.request_status(uuid4(), intent.request_id)


def test_failed_transfer_restores_owner_and_does_not_grant_target(supervision):
    ledger, projection, case, owner, target = supervision
    intent = action(case, "reassign", target_examiner_id=target)
    actor = uuid4()
    projection.stage(actor, "Supervisor", case.case_id, intent)
    with ledger.database.transaction() as connection:
        connection.execute(
            "UPDATE examiner_roster SET eligible=false WHERE examiner_id=%s", (target,)
        )
    synchronize(ledger, projection)
    assert (
        projection.request_status(actor, intent.request_id)["code"] == "target_examiner_ineligible"
    )
    projection.require_owner(owner, case.case_id)
    with pytest.raises(CaseError, match="case_not_found"):
        projection.require_owner(target, case.case_id)


def test_transfer_requires_activation_in_both_gateway_and_ledger(supervision):
    ledger, projection, case, owner, target = supervision
    intent = action(case, "reassign", target_examiner_id=target)
    projection.reassignment_enabled = False
    with pytest.raises(CaseError, match="supervisor_reassignment_not_activated"):
        projection.stage(uuid4(), "Supervisor", case.case_id, intent)
    assert not projection.rows("command")
    projection.require_owner(owner, case.case_id)
    ledger.database.settings.supervisor_reassignment_enabled = False
    assert (
        ledger.apply(command(ledger, case, intent))["code"]
        == "supervisor_reassignment_not_activated"
    )


def test_transfer_recovers_after_commit_before_cloud_ack(supervision, monkeypatch):
    ledger, projection, case, owner, target = supervision
    actor = uuid4()
    intent = action(case, "reassign", target_examiner_id=target)
    projection.stage(actor, "Supervisor", case.case_id, intent)
    original = projection.publish

    def interrupted(*_args, **_kwargs):
        raise CaseError("test_transport_interrupted", 503)

    monkeypatch.setattr(projection, "publish", interrupted)
    with pytest.raises(CaseError, match="test_transport_interrupted"):
        synchronize(ledger, projection)
    with pytest.raises(CaseError, match="assignment_handoff_pending"):
        projection.require_owner(owner, case.case_id)
    with pytest.raises(CaseError, match="case_not_found"):
        projection.require_owner(target, case.case_id)
    monkeypatch.setattr(projection, "publish", original)
    synchronize(ledger, projection)
    assert (
        projection.snapshot(case.case_id).submission.case.record_version == case.record_version + 1
    )
    projection.require_owner(target, case.case_id)


def test_round_trip_assignment_cannot_revive_original_command(supervision):
    ledger, projection, case, owner, target = supervision
    with ledger.database.transaction() as connection:
        original = CaseCommand.model_validate(
            connection.execute(
                "SELECT payload FROM outbox WHERE case_id=%s", (case.case_id,)
            ).fetchone()["payload"]
        )
    actor = uuid4()
    first = action(case, "reassign", target_examiner_id=target)
    projection.stage(actor, "Supervisor", case.case_id, first)
    synchronize(ledger, projection)
    projection.table.upsert_entity(
        {
            "PartitionKey": projection.partition,
            "RowKey": "roster",
            "kind": "roster",
            "members": json.dumps([{"examiner_id": str(owner), "name": "Original examiner"}]),
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }
    )
    current = projection.snapshot(case.case_id).submission.case
    projection.stage(
        actor, "Supervisor", case.case_id, action(current, "reassign", target_examiner_id=owner)
    )
    synchronize(ledger, projection)
    request = SnapshotRequest(
        message_id=uuid4(),
        case_id=case.case_id,
        correlation_id=original.correlation_id,
        command_id=original.message_id,
        created_at=datetime.now(UTC),
        expires_at=original.expires_at,
        expected_record_version=current.record_version + 1,
        inputs=original.inputs,
    )
    with pytest.raises(CaseError, match="assignment_changed"):
        HybridLedger(ledger.database, Store()).accept(request)


def test_case_pages_and_intervention_single_flight(supervision):
    _, projection, case, owner, _ = supervision
    row = projection.get(f"case|{case.case_id}")
    for _ in range(51):
        identity = str(uuid4())
        projection.table.upsert_entity(
            {
                **row,
                "RowKey": f"case|{identity}",
                "case_id": identity,
                "summary": json.dumps({**json.loads(row["summary"]), "case_id": identity}),
            }
        )
    page = projection.cases()
    assert len(page["cases"]) == 50 and page["next"]
    following = projection.cases(after=page["next"])
    assert len(following["cases"]) == 2 and following["next"] is None
    assert not {item["case_id"] for item in page["cases"]} & {
        item["case_id"] for item in following["cases"]
    }
    projection.stage(owner, "Examiner", case.case_id, action(case))
    with pytest.raises(CaseError, match="supervisor_request_pending"):
        projection.stage(owner, "Examiner", case.case_id, action(case))
    projection.require_owner(owner, case.case_id)


def test_project_scope_and_snapshot_integrity(supervision):
    _, projection, case, _, _ = supervision
    foreign = SupervisorProjection(projection.table, projection.store, uuid4())
    assert foreign.rows("case") == []
    with pytest.raises(CaseError, match="case_not_found"):
        foreign.snapshot(case.case_id)
    row = projection.get(f"case|{case.case_id}")
    projection.store.content["supervisor_snapshot", UUID(row["reference"])]["project_id"] = str(
        uuid4()
    )
    with pytest.raises(CaseError, match="supervisor_snapshot_digest_mismatch"):
        projection.snapshot(case.case_id)


def test_supervisor_does_not_inherit_examiner_authority(supervision, monkeypatch):
    ledger, projection, case, owner, target = supervision
    settings = ledger.database.settings.model_copy(
        update={
            "tenant_id": uuid4(),
            "workforce_client_id": uuid4(),
            "workforce_spa_client_id": uuid4(),
            "table_account_url": "https://synthetic.table.core.windows.net",
            "servicebus_namespace": "synthetic.servicebus.windows.net",
            "examiner_queue": "decisions",
            "blob_account_url": "https://synthetic.blob.core.windows.net",
            "quarantine_container": "quarantine",
        }
    )
    runtime = WorkforceRuntime(
        QueueProjection(Table()), ExaminerOutbox(Table()), None, supervision=projection
    )

    @contextmanager
    def factory(_settings):
        yield runtime

    app = create_workforce_app(settings, runtime_factory=factory)
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        uuid4(), frozenset({"Supervisor"})
    )
    with TestClient(app) as client:
        assert client.get("/api/supervisor/workspace").status_code == 200
        detail = client.get(f"/api/supervisor/cases/{case.case_id}")
        assert detail.status_code == 200
        assert "taxpayer_id" not in detail.text and "content_sha256" not in detail.text
        document_id = uuid4()
        snapshot = projection.snapshot(case.case_id)
        snapshot.submission.documents.append(
            SubmissionDocument(
                document_id=document_id,
                taxpayer_id=uuid4(),
                document_type="w2",
                content_type="application/pdf",
                size_bytes=21,
                content_sha256="a" * 64,
            )
        )
        projection.publish(snapshot)
        monkeypatch.setattr(BlobQuarantine, "read_document", lambda *_args: b"%PDF-synthetic")
        downloaded = client.get(f"/api/supervisor/cases/{case.case_id}/documents/{document_id}")
        assert downloaded.status_code == 200 and downloaded.content == b"%PDF-synthetic"
        assert downloaded.headers["cache-control"] == "no-store"
        assert downloaded.headers["content-disposition"].startswith("attachment;")
        assert downloaded.headers["x-content-type-options"] == "nosniff"
        assert (
            client.get(f"/api/supervisor/cases/{case.case_id}/documents/{uuid4()}").status_code
            == 404
        )
        assert [row["action"] for row in projection.rows("audit")].count("document_download") == 1
        assert client.get("/api/queue").status_code == 403
        assert client.post(f"/api/cases/{case.case_id}/decisions", json={}).status_code == 403
        app.dependency_overrides[app.state.authentication] = lambda: Principal(
            owner, frozenset({"Examiner"})
        )
        assert client.get("/api/supervisor/cases").status_code == 403
        assert (
            client.post(
                f"/api/cases/{case.case_id}/escalations", json=action(case).model_dump(mode="json")
            ).status_code
            == 202
        )
        assert (
            client.post(
                f"/api/cases/{case.case_id}/escalations",
                json={**action(case).model_dump(mode="json"), "actor_role": "Supervisor"},
            ).status_code
            == 422
        )
        synchronize(ledger, projection)
        # A transfer during private document I/O must prevent the old response.
        snapshot = projection.snapshot(case.case_id)
        snapshot.submission.documents.append(
            SubmissionDocument(
                document_id=document_id,
                taxpayer_id=uuid4(),
                document_type="w2",
                content_type="application/pdf",
                size_bytes=21,
                content_sha256="a" * 64,
            )
        )
        projection.publish(snapshot)
        runtime.claims = SimpleNamespace(mail=SimpleNamespace(configured=False))

        def transfer_during_read(*_args):
            projection.stage(
                uuid4(),
                "Supervisor",
                case.case_id,
                action(case, "reassign", target_examiner_id=target),
            )
            synchronize(ledger, projection)
            return b"%PDF-synthetic"

        monkeypatch.setattr(BlobQuarantine, "read_document", transfer_during_read)
        denied = client.get(f"/api/cases/{case.case_id}/documents/{document_id}")
        assert denied.status_code == 404 and b"%PDF" not in denied.content
