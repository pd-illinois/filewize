import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError, URLError
from uuid import uuid4

import pytest
from azure.core.exceptions import AzureError
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.auth import Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.cases import Cases
from filewize.cloud.claims import ExaminerClaims, GraphMail
from filewize.config import Settings
from filewize.contracts import Filing
from filewize.errors import CaseError
from filewize.examiner_directory import eligible_examiners, sync_roster
from filewize.examiner_notifications import (
    publish_once,
)
from test_cases import filing
from test_documents import filing as document_filing
from test_workforce import Entity, Table

pytest_plugins = ["test_workforce"]


class MailTable(Table):
    def query_entities(self, query, *, parameters=None, **kwargs):
        state_field = query.split(" ", 1)[0]
        if state_field in ("email_state", "fraud_email_state", "verification_email_state"):
            for value in self.content.values():
                if value.get(state_field) in ("pending", "retrying", "sending"):
                    yield Entity(copy.deepcopy(value))
        else:
            for value in self.content.values():
                if value["PartitionKey"] == parameters["owner"]:
                    yield Entity(copy.deepcopy(value))


class Store:
    def __init__(self):
        self.content = {}
        self.reads = 0

    def put(self, kind, reference, value):
        self.content[kind, reference] = copy.deepcopy(value)

    def get(self, kind, reference):
        self.reads += 1
        return copy.deepcopy(self.content[kind, reference])


def mail():
    settings = Settings(
        _env_file=None,
        notification_sender="sender@example.invalid",
        examiner_notification_dl="examiners@example.invalid",
        workbench_origin="https://workbench.example.invalid",
    )
    return GraphMail(MagicMock(), settings)


def agent_mail():
    settings = Settings(
        _env_file=None,
        notification_sender="sender@example.invalid",
        examiner_notification_dl="examiners@example.invalid",
        workbench_origin="https://workbench.example.invalid",
        agent_claim_notifications_enabled=True,
        fraud_agent_notification_email="fraud@example.invalid",
        verification_agent_notification_email="verification@example.invalid",
    )
    return GraphMail(MagicMock(), settings)


def submitted(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    store, sent = Store(), []
    assert publish_once(database, store, sent.append) == "published"
    return case, store, sent[0]


def test_round_robin_and_retries_preserve_assignment(database, principal):
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO examiner_roster VALUES (%s,now(),true,'entra_role_assignment')",
            (OTHER_EXAMINER,),
        )
    service = Cases(database)
    key = uuid4()
    first, _ = service.submit(principal, filing(), key)
    assert service.submit(principal, filing(), key)[0] == first
    second, _ = service.submit(principal, filing(), uuid4())
    with database.transaction() as connection:
        assigned = connection.execute(
            "SELECT case_id,examiner_id FROM cases ORDER BY created_at"
        ).fetchall()
        assert [row["examiner_id"] for row in assigned] == [EXAMINER, OTHER_EXAMINER]
        assert {row["case_id"] for row in assigned} == {first.case_id, second.case_id}
        assert (
            connection.execute("SELECT count(*) n FROM examiner_submission_outbox").fetchone()["n"]
            == 2
        )
        assert (
            connection.execute("SELECT position FROM examiner_assignment_cursor").fetchone()[
                "position"
            ]
            == 2
        )


def test_concurrent_round_robin_is_balanced(database, principal):
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO examiner_roster VALUES (%s,now(),true,'entra_role_assignment')",
            (OTHER_EXAMINER,),
        )
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: Cases(database).submit(principal, filing(), uuid4()), range(8)))
    with database.transaction() as connection:
        counts = connection.execute("SELECT count(*) n FROM cases GROUP BY examiner_id").fetchall()
        assert sorted(row["n"] for row in counts) == [4, 4]
        assert connection.execute("SELECT count(*) n FROM outbox").fetchone()["n"] == 8
        assert (
            connection.execute("SELECT count(*) n FROM examiner_submission_outbox").fetchone()["n"]
            == 8
        )


@pytest.mark.parametrize(
    "change",
    [
        "eligible=false",
        "verified_at=now()-interval '2 days'",
        "verified_at=now()+interval '1 hour'",
    ],
)
def test_invalid_eligibility_rolls_back_submission(database, principal, change):
    with database.transaction() as connection:
        connection.execute(f"UPDATE examiner_roster SET {change}")
    with pytest.raises(CaseError, match="examiner_assignment_not_configured"):
        Cases(database).submit(principal, filing(), uuid4())
    with database.transaction() as connection:
        for table in ("cases", "outbox", "agent_delivery_work", "examiner_submission_outbox"):
            assert connection.execute(f"SELECT count(*) n FROM {table}").fetchone()["n"] == 0


def test_notification_staging_failure_rolls_back_all_intents(database, principal, monkeypatch):
    import filewize.examiner_notifications as notifications

    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ENABLED", "true")
    monkeypatch.setenv("FILEWIZE_FRAUD_SUBMISSION_NOTICES_ENABLED", "true")
    monkeypatch.setattr(
        notifications, "stage_submission", MagicMock(side_effect=CaseError("staging_unavailable"))
    )
    with pytest.raises(CaseError, match="staging_unavailable"):
        Cases(database).submit(principal, filing(), uuid4())
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) n FROM cases").fetchone()["n"] == 0
        assert (
            connection.execute("SELECT count(*) n FROM colleague_status_outbox").fetchone()["n"]
            == 0
        )
        assert (
            connection.execute("SELECT position FROM examiner_assignment_cursor").fetchone()[
                "position"
            ]
            == 0
        )


def test_transport_failure_does_not_change_filing_or_assessment(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    store = Store()
    assert publish_once(database, store, MagicMock(side_effect=AzureError("offline"))) == "pending"
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) n FROM outbox").fetchone()["n"] == 1
        row = connection.execute("SELECT * FROM examiner_submission_outbox").fetchone()
        assert row["published_at"] is None and row["attempts"] == 1
    assert Cases(database).get(principal, case.case_id).state == "Submitted"
    assert publish_once(database, store, MagicMock()) == "published"
    assert publish_once(database, store, MagicMock()) == "idle"


def test_inbox_is_idempotent_owned_and_integrity_checked(database, principal):
    case, store, event = submitted(database, principal)
    claims = ExaminerClaims(Table(), MailTable(), store, mail())
    claims.accept(event)
    claims.mark_read(EXAMINER, event.event_id)
    claims.accept(event)
    assert len(claims.notifications(EXAMINER)) == 1
    assert claims.notifications(EXAMINER)[0]["read"] is True
    assert claims.notifications(OTHER_EXAMINER) == []
    assert claims.list_for(EXAMINER)[0]["claim_reference"] == case.claim_reference
    reads = store.reads
    with pytest.raises(CaseError, match="case_not_found"):
        claims.get_for(OTHER_EXAMINER, case.case_id)
    assert store.reads == reads
    with pytest.raises(CaseError, match="notification_not_found"):
        claims.mark_read(OTHER_EXAMINER, event.event_id)
    with pytest.raises(CaseError, match="submission_binding_mismatch"):
        claims.accept(event.model_copy(update={"examiner_id": OTHER_EXAMINER}))
    store.content["examiner_submission", event.event_id]["requested_refund_cents"] += 1
    with pytest.raises(CaseError, match="submission_digest_mismatch"):
        claims.get_for(EXAMINER, case.case_id)


def test_late_submission_projection_does_not_regress_assessment(database, principal, workforce):
    _, _, runtime, command = workforce
    case, store, event = submitted(database, principal)
    runtime.claims = ExaminerClaims(Table(), MailTable(), store, mail())
    runtime.claims.accept(event)
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT payload FROM outbox WHERE case_id=%s", (case.case_id,)
        ).fetchone()
    from filewize.contracts import CaseCommand

    command = CaseCommand.model_validate(row["payload"])
    runtime.projection.update(command, "Assessing", 2, "assessment_pending")
    projected = next(
        row for row in runtime.queue(EXAMINER)["cases"] if row["case_id"] == str(case.case_id)
    )
    assert projected["state"] == "Assessing" and projected["record_version"] == 2
    assert projected["claim_reference"] == case.claim_reference


def test_owned_details_documents_and_role_gates(
    database, client, required_documents, principal, workforce, monkeypatch
):
    case, _ = Cases(database).submit(
        principal, Filing.model_validate(document_filing(required_documents)), uuid4()
    )
    store, events = Store(), []
    publish_once(database, store, events.append)
    http, app, runtime, _ = workforce
    runtime.claims = ExaminerClaims(Table(), MailTable(), store, mail())
    runtime.claims.accept(events[0])
    details = http.get(f"/api/cases/{case.case_id}")
    assert details.status_code == 200 and details.json()["claim_reference"] == case.claim_reference
    assert not {"examiner_id", "taxpayer_id", "content_sha256"} & details.json().keys()
    assert not {"taxpayer_id", "content_sha256"} & details.json()["documents"][0].keys()
    read = MagicMock(return_value=b"%PDF-1.7\nsample")
    monkeypatch.setattr(BlobQuarantine, "__init__", MagicMock(return_value=None))
    monkeypatch.setattr(BlobQuarantine, "read_document", read)
    path = f"/api/cases/{case.case_id}/documents/{required_documents[0]}"
    download = http.get(path)
    assert download.status_code == 200 and "sandbox" in download.headers["content-security-policy"]
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["cache-control"] == "no-store"
    app.dependency_overrides[app.state.authentication] = lambda: Principal(
        OTHER_EXAMINER, frozenset({"Examiner"})
    )
    assert http.get(path).status_code == 404
    assert http.get(f"/api/cases/{case.case_id}").status_code == 404
    assert http.get("/api/notifications").json() == []
    for role in ("Supervisor", "Taxpayer"):
        app.dependency_overrides[app.state.authentication] = lambda role=role: Principal(
            EXAMINER, frozenset({role})
        )
        assert http.get(path).status_code == 403
        assert http.get("/api/notifications").status_code == 403
    assert read.call_count == 1


@pytest.mark.parametrize(
    "outcome",
    [
        ("accepted", "", 0),
        ("uncertain", "mail_send_outcome_unknown", 0),
        ("uncertain", "mail_http_503", 0),
        ("retrying", "mail_http_429", 60),
        ("failed", "mail_http_403", 0),
    ],
)
def test_mail_outcomes_and_replay(database, principal, outcome):
    _, store, event = submitted(database, principal)
    transport = mail()
    transport.send = MagicMock(return_value=outcome)
    claims = ExaminerClaims(Table(), MailTable(), store, transport)
    claims.accept(event)
    now = datetime.now(UTC)
    claims.deliver_mail(now)
    assert claims.notifications(EXAMINER)[0]["email_state"] == outcome[0]
    claims.accept(event)
    claims.deliver_mail(now)
    transport.send.assert_called_once()
    claims.deliver_mail(now + timedelta(minutes=2))
    assert transport.send.call_count == (2 if outcome[0] == "retrying" else 1)


def test_interrupted_mail_attempt_is_not_resent(database, principal):
    _, store, event = submitted(database, principal)
    transport = mail()
    transport.send = MagicMock()
    claims = ExaminerClaims(Table(), MailTable(), store, transport)
    claims.accept(event)
    row = claims.inbox.content[str(EXAMINER), str(event.event_id)]
    row.update(email_state="sending", next_attempt_at=datetime.now(UTC).isoformat())
    claims.deliver_mail()
    assert claims.notifications(EXAMINER)[0]["email_state"] == "uncertain"
    transport.send.assert_not_called()


def test_historical_projection_does_not_notify_or_regress_newer_state(
    database, principal, workforce
):
    case, store, event = submitted(database, principal)
    artifact = store.content["examiner_submission", event.event_id]
    artifact["notify"] = False
    artifact["case"].update(state="Held", record_version=4)
    from filewize.protected_store import digest

    event = event.model_copy(update={"sha256": digest(artifact)})
    _, _, runtime, _ = workforce
    runtime.claims = ExaminerClaims(Table(), MailTable(), store, mail())
    runtime.claims.accept(event)
    assert runtime.claims.notifications(EXAMINER) == []
    with database.transaction() as connection:
        payload = connection.execute(
            "SELECT payload FROM outbox WHERE case_id=%s", (case.case_id,)
        ).fetchone()["payload"]
    from filewize.contracts import CaseCommand

    runtime.projection.update(CaseCommand.model_validate(payload), "Assessing", 2, "pending")
    current = next(
        item for item in runtime.queue(EXAMINER)["cases"] if item["case_id"] == str(case.case_id)
    )
    assert current["state"] == "Held" and current["record_version"] == 4


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (202, "accepted"),
        (429, "retrying"),
        (408, "uncertain"),
        (500, "uncertain"),
        (502, "uncertain"),
        (503, "uncertain"),
        (504, "uncertain"),
        (403, "failed"),
        (None, "uncertain"),
    ],
)
def test_mail_template_destination_and_transport_outcome(monkeypatch, status, expected):
    transport = mail()
    item = {
        "claim_reference": "FW-2026-12345678",
        "case_id": str(uuid4()),
        "email_sender": transport.settings.notification_sender,
        "email_recipient": transport.settings.examiner_notification_dl,
        "workbench_origin": transport.settings.workbench_origin,
    }
    send = MagicMock()
    if status == 202:
        send.return_value.__enter__.return_value = SimpleNamespace(status=202)
    elif status:
        send.side_effect = HTTPError("https://graph.microsoft.com", status, "", {}, None)
    else:
        send.side_effect = URLError(TimeoutError())
    monkeypatch.setattr("filewize.cloud.claims.urlopen", send)
    assert transport.send(item)[0] == expected
    payload = json.loads(send.call_args.args[0].data)
    content = payload["message"]["body"]["content"]
    assert f"/#/claims/{item['case_id']}" in content
    assert payload["message"]["toRecipients"] == [
        {"emailAddress": {"address": "examiners@example.invalid"}}
    ]
    assert "attachments" not in payload["message"]
    transport.settings.examiner_notification_dl = "changed@example.invalid"
    assert transport.send(item)[0] == "blocked" and send.call_count == 1


@pytest.mark.parametrize(
    ("role", "recipient"),
    [("fraud", "fraud@example.invalid"), ("verification", "verification@example.invalid")],
)
def test_agent_mail_is_separate_minimal_and_bound_to_staged_recipients(
    monkeypatch, role, recipient
):
    transport = agent_mail()
    item = {
        "claim_reference": "FW-2026-12345678",
        f"{role}_email_sender": transport.settings.notification_sender,
        f"{role}_email_recipient": recipient,
    }
    send = MagicMock()
    send.return_value.__enter__.return_value = SimpleNamespace(status=202)
    monkeypatch.setattr("filewize.cloud.claims.urlopen", send)

    assert transport.send_agent_notification(item, role) == ("accepted", "", 0)
    message = json.loads(send.call_args.args[0].data)["message"]
    content = message["body"]["content"]
    assert message["toRecipients"] == [{"emailAddress": {"address": recipient}}]
    assert item["claim_reference"] in content
    assert "notification only" in content
    assert "start scoring" in content
    assert "workbench" not in content.lower()
    assert "taxpayer" not in content.lower()
    assert "attachments" not in message

    item[f"{role}_email_recipient"] = "attacker@example.invalid"
    assert transport.send_agent_notification(item, role) == (
        "blocked",
        "agent_mail_destination_configuration_changed",
        0,
    )
    assert send.call_count == 1


def test_agent_mail_configuration_is_explicit_and_requires_both_recipients():
    disabled = Settings(
        _env_file=None,
        fraud_agent_notification_email="fraud@example.invalid",
        verification_agent_notification_email="verification@example.invalid",
    )
    assert disabled.agent_notification_recipients == ()
    assert not GraphMail(MagicMock(), disabled).agent_notifications_configured
    with pytest.raises(ValueError, match="Both Fraud and Verification"):
        Settings(_env_file=None, fraud_agent_notification_email="fraud@example.invalid")
    with pytest.raises(ValueError, match="require both agent mailboxes"):
        Settings(_env_file=None, agent_claim_notifications_enabled=True)
    with pytest.raises(ValueError, match="must be distinct"):
        Settings(
            _env_file=None,
            fraud_agent_notification_email="same@example.invalid",
            verification_agent_notification_email="SAME@example.invalid",
        )


def test_submission_stages_independent_agent_email_delivery(database, principal):
    _, store, event = submitted(database, principal)
    transport = agent_mail()
    inbox = MailTable()
    claims = ExaminerClaims(Table(), inbox, store, transport)

    claims.accept(event)

    notification = next(iter(inbox.content.values()))
    assert notification["email_state"] == "pending"
    for role, recipient in (
        ("fraud", "fraud@example.invalid"),
        ("verification", "verification@example.invalid"),
    ):
        assert notification[f"{role}_email_state"] == "pending"
        assert notification[f"{role}_email_attempts"] == 0
        assert notification[f"{role}_email_recipient"] == recipient

    transport.send = MagicMock(return_value=("accepted", "", 0))
    transport.send_agent_notification = MagicMock(
        side_effect=[
            ("failed", "mail_http_403", 0),
            ("accepted", "", 0),
        ]
    )
    claims.deliver_mail(now=datetime.now(UTC) + timedelta(seconds=1))
    delivered = next(iter(inbox.content.values()))
    assert delivered["email_state"] == "accepted"
    assert delivered["fraud_email_state"] == "failed"
    assert delivered["verification_email_state"] == "accepted"
    transport.send.assert_called_once()
    assert [call.args[1] for call in transport.send_agent_notification.call_args_list] == [
        "fraud",
        "verification",
    ]
    claims.accept(event)
    claims.deliver_mail(now=datetime.now(UTC) + timedelta(minutes=10))
    assert transport.send_agent_notification.call_count == 2


def test_directory_uses_enabled_user_role_intersection_and_revokes_removed_users(database):
    local, workforce_api, role = uuid4(), uuid4(), uuid4()
    database.settings.api_client_id = local
    database.settings.workforce_client_id = workforce_api

    def read(path):
        if path.startswith("servicePrincipals?"):
            return {
                "value": [
                    {
                        "id": str(local if str(local) in path else workforce_api),
                        "appRoles": [{"id": str(role), "value": "Examiner", "isEnabled": True}],
                    }
                ]
            }
        if "appRoleAssignedTo" in path:
            members = [EXAMINER, OTHER_EXAMINER] if str(local) in path else [OTHER_EXAMINER]
            return {
                "value": [
                    {"principalId": str(member), "principalType": "User", "appRoleId": str(role)}
                    for member in members
                ]
            }
        if path.startswith("users/"):
            return {"id": path.split("/")[1].split("?")[0], "accountEnabled": True}
        raise AssertionError(path)

    assert eligible_examiners(database.settings, read) == {OTHER_EXAMINER}
    assert sync_roster(database, read) == 1
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT examiner_id FROM examiner_roster WHERE eligible"
        ).fetchall()
        assert [row["examiner_id"] for row in rows] == [OTHER_EXAMINER]


@pytest.mark.parametrize(
    "scenario",
    [
        "removed_assignment",
        "disabled_account",
        "disabled_role",
        "missing_application",
    ],
)
def test_directory_revoking_last_examiner_disables_cached_assignment(database, principal, scenario):
    database.settings.api_client_id = uuid4()
    database.settings.workforce_client_id = uuid4()
    role = uuid4()

    def read(path):
        if path.startswith("servicePrincipals?"):
            if scenario == "missing_application":
                return {"value": []}
            return {
                "value": [
                    {
                        "id": str(uuid4()),
                        "appRoles": [
                            {
                                "id": str(role),
                                "value": "Examiner",
                                "isEnabled": scenario != "disabled_role",
                            },
                        ],
                    }
                ]
            }
        if "appRoleAssignedTo" in path:
            return {
                "value": [
                    {
                        "principalId": str(EXAMINER),
                        "principalType": "User",
                        "appRoleId": str(role),
                    }
                ]
                if scenario != "removed_assignment"
                else []
            }
        return {"id": str(EXAMINER), "accountEnabled": False}

    with pytest.raises(CaseError, match="examiner_assignment_not_configured"):
        sync_roster(database, read)
    with database.transaction() as connection:
        assert not connection.execute(
            "SELECT eligible FROM examiner_roster WHERE examiner_id=%s", (EXAMINER,)
        ).fetchone()["eligible"]
    with pytest.raises(CaseError, match="examiner_assignment_not_configured"):
        Cases(database).submit(principal, filing(), uuid4())
