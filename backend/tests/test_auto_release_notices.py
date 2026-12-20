from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

from filewize.auto_release_notices import (
    MAX_ATTEMPTS,
    WEBHOOK_URL_ENV,
    email_sender,
    send_next,
    stage_auto_release_notices,
    teams_sender,
)
from filewize.cases import Cases
from filewize.cloud.simulators import execute_simulated_hold
from filewize.contracts import ExecutionAuthorized
from test_auto_release_authorization import ready, request_for
from test_vertical_slice import outgoing, receipt_message

NOW = datetime.now(UTC)


def release(database, principal):
    case, command, store, ledger, snapshot, policy = ready(database, principal)
    assert ledger.accept(request_for(command, policy)) == "recorded"
    authorization = ExecutionAuthorized.model_validate(
        outgoing(database, "execution.authorized.v1")
    )
    execute_simulated_hold(store, authorization.message_id, enabled=True)
    assert ledger.accept(receipt_message(command, authorization)) == "recorded"
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"
    return case, store


def notices(database):
    with database.transaction() as connection:
        return {
            row["channel"]: row
            for row in connection.execute("SELECT * FROM auto_release_notice_outbox").fetchall()
        }


def undelivered(database):
    with database.transaction() as connection:
        return [
            row["code"]
            for row in connection.execute(
                "SELECT code FROM case_events WHERE code LIKE 'notice.auto_release_%' ORDER BY code"
            ).fetchall()
        ]


def drain(database, store, senders, *, now=NOW, limit=20):
    for _ in range(limit):
        if not send_next(database, store, senders, now=now, workbench_origin="https://bench.test"):
            return


def test_auto_release_stages_one_notice_per_channel_and_a_replayed_receipt_adds_none(
    database, principal
):
    case, store = release(database, principal)
    assert set(notices(database)) == {"teams", "email"}
    assert {row["send_state"] for row in notices(database).values()} == {"pending"}
    with database.transaction() as connection:
        assert not stage_auto_release_notices(connection, uuid4(), NOW)
        assert stage_auto_release_notices(connection, case.case_id, NOW)
    assert len(notices(database)) == 2


def test_both_channels_receive_the_reasoning_and_results_exactly_once(database, principal):
    case, store = release(database, principal)
    teams, email = MagicMock(return_value="sent"), MagicMock(return_value="sent")
    drain(database, store, {"teams": teams, "email": email})
    drain(database, store, {"teams": teams, "email": email})

    assert teams.call_count == email.call_count == 1
    reference, text, rows = email.call_args.args
    assert case.claim_reference in text
    assert f"https://bench.test/#/claims/{case.case_id}" in text
    values = {item: value for item, value, _ in rows}
    assert values["Outcome"] == "Synthetic hold released automatically"
    assert values["Risk score"] == "0.100"
    assert values["Model"].startswith("ml_model /")
    assert values["Identity proofing"].endswith("(provider_simulation)")
    assert {row["send_state"] for row in notices(database).values()} == {"sent"}
    assert undelivered(database) == []


def test_a_failing_channel_is_retried_without_touching_the_other_or_the_release(
    database, principal
):
    case, store = release(database, principal)
    teams, email = MagicMock(side_effect=["retry", "sent"]), MagicMock(return_value="sent")
    senders = {"teams": teams, "email": email}
    drain(database, store, senders)
    assert (notices(database)["teams"]["send_state"], notices(database)["email"]["send_state"]) == (
        "pending",
        "sent",
    )
    drain(database, store, senders, now=NOW + timedelta(hours=1))
    assert {row["send_state"] for row in notices(database).values()} == {"sent"}
    assert (teams.call_count, email.call_count) == (2, 1)
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"


def test_exhausted_retries_leave_a_timeline_alert_and_keep_the_release(database, principal):
    case, store = release(database, principal)
    teams, email = MagicMock(return_value="retry"), MagicMock(return_value="sent")
    for hour in range(MAX_ATTEMPTS + 2):
        drain(
            database, store, {"teams": teams, "email": email}, now=NOW + timedelta(hours=hour * 24)
        )
    row = notices(database)["teams"]
    assert (row["send_state"], row["delivery_reason"]) == ("blocked", "attempts_exhausted")
    assert teams.call_count == MAX_ATTEMPTS
    assert undelivered(database) == ["notice.auto_release_teams_undelivered"]
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"


def test_an_uncertain_send_is_not_repeated_and_is_flagged(database, principal):
    _, store = release(database, principal)
    teams, email = MagicMock(return_value="uncertain"), MagicMock(return_value="sent")
    drain(database, store, {"teams": teams, "email": email})
    drain(database, store, {"teams": teams, "email": email}, now=NOW + timedelta(days=2))
    assert teams.call_count == 1
    assert notices(database)["teams"]["send_state"] == "uncertain"
    assert undelivered(database) == ["notice.auto_release_teams_undelivered"]


def test_an_unconfigured_channel_is_flagged_instead_of_silently_skipped(database, principal):
    _, store = release(database, principal)
    email = MagicMock(return_value="sent")
    drain(database, store, {"teams": None, "email": email})
    row = notices(database)["teams"]
    assert (row["send_state"], row["delivery_reason"]) == ("blocked", "teams_not_configured")
    assert undelivered(database) == ["notice.auto_release_teams_undelivered"]
    assert notices(database)["email"]["send_state"] == "sent"


def test_notice_content_that_cannot_be_read_back_is_never_sent(database, principal):
    case, _ = release(database, principal)
    teams, email = MagicMock(return_value="sent"), MagicMock(return_value="sent")
    empty_store = MagicMock()
    empty_store.get.side_effect = KeyError("missing")
    drain(database, empty_store, {"teams": teams, "email": email})
    teams.assert_not_called()
    email.assert_not_called()
    assert {row["delivery_reason"] for row in notices(database).values()} == {
        "notice_content_unavailable"
    }
    assert {row["send_state"] for row in notices(database).values()} == {"pending"}


def test_only_the_backend_confirmed_policy_decision_can_be_described(database, principal):
    case, store = release(database, principal)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE operations SET status='authorized' WHERE case_id=%s", (case.case_id,)
        )
    teams = MagicMock(return_value="sent")
    drain(database, store, {"teams": teams, "email": teams})
    teams.assert_not_called()


def test_senders_normalize_outcomes_and_require_configuration(monkeypatch):
    monkeypatch.delenv(WEBHOOK_URL_ENV, raising=False)
    assert teams_sender() is None
    assert teams_sender("http://example.logic.azure.com/hook") is None
    assert teams_sender("https://example.com/hook") is None
    assert teams_sender("https://prod.eastus.logic.azure.com/hook") is not None

    mail = MagicMock(configured=False)
    assert email_sender(mail) is None
    mail = MagicMock(configured=True)
    send = email_sender(mail)
    for state, expected in {
        "accepted": "sent",
        "retrying": "retry",
        "uncertain": "uncertain",
        "failed": "blocked",
        "blocked": "blocked",
    }.items():
        mail.send_notice.return_value = (state, "", 0)
        assert send("ref", "text", [("a", "b", "c")]) == expected
    subject, body = mail.send_notice.call_args.args
    assert "ref" in subject and "text" in body


def test_a_failed_email_is_flagged_while_teams_still_delivers(database, principal):
    _, store = release(database, principal)
    teams, email = MagicMock(return_value="sent"), MagicMock(return_value="blocked")
    drain(database, store, {"teams": teams, "email": email})
    assert notices(database)["teams"]["send_state"] == "sent"
    assert undelivered(database) == ["notice.auto_release_email_undelivered"]
