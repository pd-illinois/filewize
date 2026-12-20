"""Post-release notice to examiners when backend policy released a low-risk hold on its own.

Releasing without an examiner is only acceptable if examiners are told at once and can see why, so
a release stages one durable notice per channel (Teams, email) in the transaction that confirms it.
Content is built at send time from the persisted policy decision and assessments, never from agent
text. A delivery problem never affects the release: it is retried, and a notice that cannot be
delivered is recorded on the case timeline so it is not silent.
"""

import logging
import os
from datetime import datetime, timedelta
from uuid import UUID

from azure.core.exceptions import AzureError
from pydantic import ValidationError

from filewize.agent_receipts import REASON_MEANINGS, WebhookSender, valid_webhook_url
from filewize.cases import audit
from filewize.contracts import PolicyDecision, RiskAssessment, VerificationAssessment
from filewize.errors import CaseError

logger = logging.getLogger("filewize.auto_release_notices")

WEBHOOK_URL_ENV = "FILEWIZE_AUTO_RELEASE_WEBHOOK_URL"
CHANNELS = ("teams", "email")
MAX_ATTEMPTS = 5
LEASE_SECONDS = 120
RETRY_SECONDS = 30
RELEASED_EVENT = "policy.auto_release_authorized"


def stage_auto_release_notices(connection, case_id, now: datetime) -> bool:
    """Runs in the receipt transaction; no-op unless backend policy approved the release."""
    if not connection.execute(
        "SELECT 1 FROM case_events WHERE case_id=%s AND code=%s", (case_id, RELEASED_EVENT)
    ).fetchone():
        return False
    for channel in CHANNELS:
        connection.execute(
            "INSERT INTO auto_release_notice_outbox (case_id,channel,created_at) "
            "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            (case_id, channel, now),
        )
    return True


def build_notice(connection, store, case_id, workbench_origin=None):
    """Returns (claim_reference, text, rows) from persisted, cross-checked backend facts."""
    case = connection.execute(
        "SELECT claim_reference FROM cases WHERE case_id=%s", (case_id,)
    ).fetchone()
    operation = connection.execute(
        "SELECT authorization_payload,confirmed_at FROM operations "
        "WHERE case_id=%s AND status='confirmed'",
        (case_id,),
    ).fetchone()
    if case is None or operation is None:
        raise CaseError("notice_release_not_confirmed")
    decision = PolicyDecision.model_validate(
        store.get("policy", UUID(str(operation["authorization_payload"]["policy_decision_id"])))
    )
    risk = RiskAssessment.model_validate(store.get("assessment", decision.risk_id))
    verification = VerificationAssessment.model_validate(
        store.get("assessment", decision.verification_id)
    )
    if (
        decision.case_id != case_id
        or decision.reason != "auto_release_low_risk"
        or risk.case_id != case_id
        or verification.case_id != case_id
        or verification.risk_assessment_id != risk.assessment_id
    ):
        raise CaseError("notice_binding_mismatch")
    reference = case["claim_reference"]
    rows = [
        (
            "Outcome",
            "Synthetic hold released automatically",
            "Approved by the backend low-risk test policy, not by an examiner.",
        ),
        (
            "Released at",
            operation["confirmed_at"].isoformat(),
            "When the backend confirmed the release.",
        ),
        (
            "Risk score",
            f"{risk.score:.3f}",
            "Scale 0 to 1. A synthetic, uncalibrated risk signal that was within the policy's "
            "low-risk cutoff; it is not a probability of fraud.",
        ),
        ("Model", f"{risk.source} / {risk.model_version}", "The model that produced the score."),
        (
            "Reason codes",
            ", ".join(risk.reason_codes),
            " ".join(
                REASON_MEANINGS.get(code, "No description available.") for code in risk.reason_codes
            ),
        ),
        (
            "Identity proofing",
            f"{verification.proofing_outcome} ({verification.proofing_source})",
            "Result from the proofing step; a provider simulation is not a real identity provider.",
        ),
        (
            "Return challenge",
            verification.return_challenge_outcome,
            "Whether the applicant answered about this specific return.",
        ),
        (
            "Documents",
            verification.document_completeness,
            "Completeness of the submitted documents.",
        ),
        (
            "Policy",
            f"{decision.policy_version} / {decision.reason}",
            "The deterministic backend rule that allowed the release.",
        ),
    ]
    text = (
        f"A low-risk hold on claim {reference} was released automatically. No examiner approved "
        "it; please review the reasoning and results below."
    )
    if workbench_origin:
        text += f" Open claim: {workbench_origin}/#/claims/{case_id}"
    return reference, text, rows


def email_body(text, rows) -> str:
    lines = [text, ""]
    lines += [f"{item}: {value}\n    {meaning}" for item, value, meaning in rows]
    lines += [
        "",
        "Case access is restricted to the assigned examiner. This is a sample-document "
        "project with synthetic data, not a real tax filing service.",
    ]
    return "\n".join(lines)


def teams_sender(url=None):
    """Teams Workflows webhook for the notification chat; None when not configured."""
    url = os.environ.get(WEBHOOK_URL_ENV, "") if url is None else url
    if not valid_webhook_url(url):
        return None
    webhook = WebhookSender(url)
    return lambda _reference, text, rows: webhook.send(text, rows)


def email_sender(mail):
    """Adapts GraphMail to the normalized outcomes; None when mail is not configured."""
    if not mail.configured:
        return None
    outcomes = {"accepted": "sent", "retrying": "retry", "uncertain": "uncertain"}

    def send(reference, text, rows):
        state, _code, _delay = mail.send_notice(
            f"Filewize: low-risk hold auto-released for claim {reference}", email_body(text, rows)
        )
        return outcomes.get(state, "blocked")

    return send


def _finish(connection, case_id, channel, state, reason, now, *, retry_after=0):
    connection.execute(
        "UPDATE auto_release_notice_outbox SET send_state=%s,delivery_reason=%s,sending_at=NULL,"
        "next_attempt_at=%s WHERE case_id=%s AND channel=%s "
        "AND send_state IN ('pending','sending')",
        (state, reason, now + timedelta(seconds=retry_after), case_id, channel),
    )
    if state in ("blocked", "uncertain"):
        version = connection.execute(
            "SELECT record_version FROM cases WHERE case_id=%s", (case_id,)
        ).fetchone()["record_version"]
        audit(connection, case_id, version, f"notice.auto_release_{channel}_undelivered", None, now)
        logger.warning("auto_release_notice channel=%s state=%s reason=%s", channel, state, reason)


def send_next(database, store, senders, *, now, workbench_origin=None) -> bool:
    """Claim and deliver at most one due notice. Returns True when a row was handled."""
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT case_id,channel,attempts FROM auto_release_notice_outbox "
            "WHERE (send_state='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=%s)) "
            "OR (send_state='sending' AND sending_at<=%s) "
            "ORDER BY created_at,case_id,channel LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now, now - timedelta(seconds=LEASE_SECONDS)),
        ).fetchone()
        if row is None:
            return False
        case_id, channel = row["case_id"], row["channel"]
        sender = senders.get(channel)
        if row["attempts"] >= MAX_ATTEMPTS:
            _finish(connection, case_id, channel, "blocked", "attempts_exhausted", now)
            return True
        if sender is None:
            _finish(connection, case_id, channel, "blocked", f"{channel}_not_configured", now)
            return True
        connection.execute(
            "UPDATE auto_release_notice_outbox SET send_state='sending',sending_at=%s,"
            "attempts=attempts+1 WHERE case_id=%s AND channel=%s",
            (now, case_id, channel),
        )
    try:
        with database.transaction() as connection:
            notice = build_notice(connection, store, case_id, workbench_origin)
        outcome = sender(*notice)
        reason = outcome
    except (AzureError, CaseError, ValidationError, KeyError) as error:
        outcome, reason = "retry", "notice_content_unavailable"
        logger.warning("auto_release_notice_content type=%s", type(error).__name__)
    with database.transaction() as connection:
        if outcome == "retry":
            _finish(
                connection,
                case_id,
                channel,
                "pending",
                reason,
                now,
                retry_after=RETRY_SECONDS * (row["attempts"] + 1),
            )
        else:
            _finish(connection, case_id, channel, outcome, reason, now)
    logger.info("auto_release_notice channel=%s outcome=%s", channel, outcome)
    return True
