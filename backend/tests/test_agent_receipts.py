# ruff: noqa: F811
import logging
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from uuid import UUID

import pytest
from filewize.agent_delivery import transition
from filewize.agent_receipts import (
    ENABLED_ENV,
    WebhookSender,
    card,
    completion_rows,
    completion_text,
    publish_next,
    receipt_text,
    valid_webhook_url,
)
from filewize_agents.contracts import Role
from test_agent_binding import incomplete
from test_agent_delivery import (  # noqa: F401
    complete_synthetic_fraud,
    delivery,
    fraud_scoring_delivery,
    started,
)

SECRET_URL = "https://prod-00.northcentralus.logic.azure.com/workflows/synthetic-secret/sig=abc"


class Sender:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.sent = []
        self.rows = []

    def send(self, text, rows=None, note=None):
        self.sent.append(text)
        self.rows.append(rows)
        self.notes = getattr(self, "notes", []) + [note]
        return self.outcomes.pop(0)


def rows(d):
    with d.database.transaction() as connection:
        return connection.execute(
            "SELECT o.*,c.claim_reference FROM agent_receipt_outbox o "
            "JOIN agent_delivery_work w ON w.work_id=o.work_id "
            "JOIN cases c ON c.case_id=w.case_id"
        ).fetchall()


def test_first_acceptance_stages_one_receipt_only_when_enabled(delivery, monkeypatch):
    monkeypatch.delenv(ENABLED_ENV, raising=False)
    started(delivery)
    assert rows(delivery) == []
    monkeypatch.setenv(ENABLED_ENV, "true")
    started(delivery, role=Role.VERIFICATION)
    staged = rows(delivery)
    assert [(r["role"], r["send_state"]) for r in staged] == [("Verification", "pending")]


def test_fraud_completion_stages_one_results_receipt_only_when_enabled(
    fraud_scoring_delivery, monkeypatch
):
    monkeypatch.setenv(ENABLED_ENV, "true")
    complete_synthetic_fraud(fraud_scoring_delivery)
    staged = rows(fraud_scoring_delivery)
    assert sorted((r["role"], r["kind"], r["send_state"]) for r in staged) == [
        ("FraudScoring", "accepted", "pending"),
        ("FraudScoring", "completed", "pending"),
    ]


def test_completed_receipt_posts_the_persisted_result_with_examiner_meanings(
    fraud_scoring_delivery, monkeypatch
):
    monkeypatch.setenv(ENABLED_ENV, "true")
    complete_synthetic_fraud(fraud_scoring_delivery)
    sender = Sender("sent", "sent")
    now = datetime.now(UTC)
    assert publish_next(fraud_scoring_delivery.database, sender, now=now) is True
    assert publish_next(fraud_scoring_delivery.database, sender, now=now) is True
    assert publish_next(fraud_scoring_delivery.database, sender, now=now) is False
    reference = rows(fraud_scoring_delivery)[0]["claim_reference"]
    assert sender.sent == [
        receipt_text("FraudScoring", reference),
        completion_text("FraudScoring", reference),
    ]
    assert sender.rows[0] is None
    table = {(item, value): meaning for item, value, meaning in sender.rows[1]}
    assert table[("Risk score", "0.420")].startswith("Scale 0 to 1")
    assert "review cutoff" in table[("Reason code", "review_threshold_exceeded")]
    assert table[("Gaps", "None")] == "Every scoring check completed."
    assert ("Handoff", "risk_ready to Verification") in table


def test_completed_receipt_is_blocked_when_the_ledger_has_no_result(
    fraud_scoring_delivery, monkeypatch
):
    monkeypatch.setenv(ENABLED_ENV, "true")
    complete_synthetic_fraud(fraud_scoring_delivery)
    with fraud_scoring_delivery.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_receipt_outbox SET send_state='sent' WHERE kind='accepted'"
        )
        connection.execute("DELETE FROM agent_completions")
    sender = Sender()
    assert publish_next(fraud_scoring_delivery.database, sender, now=datetime.now(UTC)) is True
    (row,) = [r for r in rows(fraud_scoring_delivery) if r["kind"] == "completed"]
    assert (row["send_state"], row["delivery_reason"]) == ("blocked", "completion_unavailable")
    assert sender.sent == []


def verification_payload(**overrides):
    payload = {
        "report": {"status": "completed", "reason": "assessment_recorded"},
        "verification": {
            "document_completeness": "complete",
            "proofing_outcome": "passed",
            "proofing_source": "provider_simulation",
            "return_challenge_outcome": "passed",
            "method_version": "v1",
        },
        "gaps": [],
        "findings": [],
        "handoffs": [],
    }
    payload.update(overrides)
    return payload


def test_verification_rows_carry_codes_and_meanings_only():
    table = completion_rows(verification_payload(), "Verification")
    by_item = {item: (value, meaning) for item, value, meaning in table}
    assert by_item["Report status"][0] == "completed"
    assert by_item["Documents"][0] == "complete"
    assert "authenticity" in by_item["Documents"][1]
    assert by_item["Identity proofing"][0] == "passed (provider_simulation)"
    assert by_item["Return challenge"][0] == "passed"
    assert by_item["Gaps"] == ("None", "Every verification check completed.")


def test_verification_rows_without_a_verification_result_say_so_and_unknown_codes_stay_plain():
    incomplete_payload = verification_payload(
        report={"status": "incomplete", "reason": "provider_unavailable"},
        verification=None,
        gaps=["dependency_unavailable"],
        handoffs=[{"action": "human_review", "target": "assigned-examiner"}],
    )
    table = completion_rows(incomplete_payload, "Verification")
    assert ("Verification", "Not recorded") == table[2][:2]
    assert ("Gaps", "dependency_unavailable") == table[3][:2]
    assert ("Handoff", "human_review to assigned-examiner") == table[-1][:2]
    odd = completion_rows(
        verification_payload(report={"status": "completed", "reason": "zzz"}), "Verification"
    )
    assert ("Reason", "zzz", "No description available.") in odd
    assert completion_rows({"report": None, "verification": None}, "Verification") is None


def test_verification_card_and_text_do_not_claim_identity_or_fraud_outcomes():
    assert "not complete (incomplete)" in completion_text("Verification", "FW-1", "incomplete")
    assert completion_text("Verification", "FW-1") == (
        "Verification Agent completed processing FW-1. Here are the results."
    )
    from filewize.agent_receipts import NOTES

    body = card("t", [("a", "b", "c")], NOTES["Verification"])["attachments"][0]["content"]["body"]
    assert "not an identity decision" in body[-1]["text"]
    assert "risk signal" not in body[-1]["text"]


def commit_verification_report(d):
    work, _, identity, task, lease = started(d, Role.VERIFICATION)
    d.authority.commit(identity, task, UUID(lease), incomplete(task))
    return work


def test_incomplete_verification_report_is_staged_and_posted_with_its_own_footer(
    fraud_scoring_delivery, monkeypatch
):
    monkeypatch.setenv(ENABLED_ENV, "true")
    d = fraud_scoring_delivery
    commit_verification_report(d)
    assert sorted((r["role"], r["kind"]) for r in rows(d)) == [
        ("Verification", "accepted"),
        ("Verification", "completed"),
    ]
    sender = Sender("sent", "sent")
    now = datetime.now(UTC)
    while publish_next(d.database, sender, now=now):
        pass
    table = {item: value for item, value, _ in sender.rows[1]}
    assert table["Report status"] == "incomplete"
    assert table["Reason"] == "provider_unavailable"
    assert "not complete" in sender.sent[1]
    assert "not an identity decision" in sender.notes[1]


def test_blocked_verification_without_a_report_posts_no_results(
    fraud_scoring_delivery, monkeypatch
):
    monkeypatch.setenv(ENABLED_ENV, "true")
    d = fraud_scoring_delivery
    work, _, identity, task, _ = started(d, Role.VERIFICATION)
    with d.database.transaction() as connection:
        transition(
            connection, {"work_id": work.work_id}, "blocked", "lease_expired", datetime.now(UTC)
        )
    assert [(r["kind"]) for r in rows(d)] == ["accepted"]


def test_completion_rows_need_a_risk_and_unknown_codes_never_invent_meaning():
    assert completion_rows({"risk": None, "gaps": [], "findings": [], "handoffs": []}) is None
    payload = {
        "risk": {"score": 0.9, "source": "ml_model", "model_version": "m1", "reason_codes": ["x"]},
        "gaps": ["unsupported_citation"],
        "findings": [],
        "handoffs": [],
    }
    table = completion_rows(payload)
    assert ("Reason code", "x", "No description available.") in table
    assert any(item == "Gaps" and value == "unsupported_citation" for item, value, _ in table)
    body = card("t", table)["attachments"][0]["content"]["body"]
    assert body[1]["columns"][2]["items"][0]["text"] == "What it means"
    assert "not a fraud finding" in body[-1]["text"]


def test_receipt_text_names_agent_and_claim_reference_only():
    assert (
        receipt_text("FraudScoring", "FW-2026-AAAAAAAA")
        == "Fraud Agent Accepted FW-2026-AAAAAAAA for processing"
    )


def test_receipt_is_sent_once_and_never_resent(delivery, monkeypatch):
    monkeypatch.setenv(ENABLED_ENV, "true")
    started(delivery)
    sender = Sender("sent")
    now = datetime.now(UTC)
    assert publish_next(delivery.database, sender, now=now) is True
    assert publish_next(delivery.database, sender, now=now) is False
    (row,) = rows(delivery)
    assert row["send_state"] == "sent"
    assert sender.sent == [f"Fraud Agent Accepted {row['claim_reference']} for processing"]


def test_transient_failure_retries_then_blocks_without_touching_the_claim(delivery, monkeypatch):
    monkeypatch.setenv(ENABLED_ENV, "true")
    started(delivery)
    sender = Sender("retry", "retry", "retry")
    now = datetime.now(UTC)
    assert publish_next(delivery.database, sender, now=now) is True
    assert publish_next(delivery.database, sender, now=now) is False
    for step in (1, 2):
        assert publish_next(delivery.database, sender, now=now + timedelta(minutes=step)) is True
    assert publish_next(delivery.database, sender, now=now + timedelta(minutes=3)) is True
    (row,) = rows(delivery)
    assert (row["send_state"], row["delivery_reason"], row["attempts"]) == (
        "blocked",
        "attempts_exhausted",
        3,
    )
    assert len(sender.sent) == 3


def test_uncertain_send_is_not_repeated(delivery, monkeypatch):
    monkeypatch.setenv(ENABLED_ENV, "true")
    started(delivery)
    sender = Sender("uncertain")
    now = datetime.now(UTC)
    assert publish_next(delivery.database, sender, now=now) is True
    assert publish_next(delivery.database, sender, now=now + timedelta(hours=1)) is False
    assert rows(delivery)[0]["send_state"] == "uncertain" and len(sender.sent) == 1


def test_stale_sending_lease_is_retried_up_to_the_attempt_cap(delivery, monkeypatch):
    monkeypatch.setenv(ENABLED_ENV, "true")
    started(delivery)
    now = datetime.now(UTC)
    with delivery.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_receipt_outbox SET send_state='sending',sending_at=%s,attempts=1",
            (now - timedelta(minutes=5),),
        )
    sender = Sender("sent")
    assert publish_next(delivery.database, sender, now=now) is True
    assert rows(delivery)[0]["send_state"] == "sent"


class Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def sender_for(opener):
    return WebhookSender(SECRET_URL, opener=opener)


@pytest.mark.parametrize(
    "raised, expected",
    [
        (HTTPError(SECRET_URL, 429, "x", {}, None), "retry"),
        (HTTPError(SECRET_URL, 503, "x", {}, None), "retry"),
        (HTTPError(SECRET_URL, 400, "x", {}, None), "blocked"),
        (HTTPError(SECRET_URL, 401, "x", {}, None), "blocked"),
        (URLError("unreachable"), "uncertain"),
        (TimeoutError(), "uncertain"),
    ],
)
def test_sender_maps_failures_to_fixed_outcomes(raised, expected, caplog):
    def opener(request, timeout):
        raise raised

    with caplog.at_level(logging.DEBUG):
        assert sender_for(opener).send("synthetic") == expected
    assert "synthetic-secret" not in caplog.text


def test_sender_posts_a_card_with_only_the_text():
    seen = []

    def opener(request, timeout):
        seen.append((request, timeout))
        return Response(202)

    assert sender_for(opener).send("Fraud Agent Accepted FW-2026-AAAAAAAA for processing") == "sent"
    request, timeout = seen[0]
    assert request.full_url == SECRET_URL and timeout == 10
    assert b"FW-2026-AAAAAAAA" in request.data and b"AdaptiveCard" in request.data
    assert not request.headers.get("Authorization")


@pytest.mark.parametrize(
    "url, ok",
    [
        (SECRET_URL, True),
        ("https://abc.environment.api.powerplatform.com/powerautomate/x?sig=1", True),
        ("http://prod-00.logic.azure.com/x", False),
        ("https://evil.example.com/prod.logic.azure.com", False),
        ("https://user:pw@prod-00.logic.azure.com/x", False),
        ("", False),
    ],
)
def test_webhook_host_must_be_an_approved_workflow_host(url, ok):
    assert valid_webhook_url(url) is ok
