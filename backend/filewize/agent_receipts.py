"""Backend-sent Teams receipt that an agent accepted a claim.

The receipt is a backend fact recorded after the agent's authenticated acknowledgement. It is not
sent as the agent's identity and carries only the claim reference and agent label. Delivery never
affects claim state: failures are recorded here and nothing is retried after an uncertain send.
"""

import json
import logging
import os
from datetime import timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger("filewize.receipts")

ENABLED_ENV = "FILEWIZE_AGENT_RECEIPTS_ENABLED"
WEBHOOK_URL_ENV = "FILEWIZE_AGENT_RECEIPT_WEBHOOK_URL"
ALLOWED_HOST_SUFFIXES = (".logic.azure.com", ".powerplatform.com")
LABELS = {"FraudScoring": "Fraud Agent", "Verification": "Verification Agent"}
MAX_ATTEMPTS = 3
LEASE_SECONDS = 60
RETRY_SECONDS = 30


def receipts_enabled() -> bool:
    return os.environ.get(ENABLED_ENV) == "true"


def valid_webhook_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and (parsed.hostname or "").endswith(ALLOWED_HOST_SUFFIXES)
    )


def stage_receipt(connection, work, event_id, now, kind="accepted"):
    """Runs inside the transition that first records 'accepted' or the final 'completed'."""
    if not receipts_enabled():
        return
    connection.execute(
        "INSERT INTO agent_receipt_outbox (event_id,work_id,role,created_at,kind) "
        "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (event_id, work["work_id"], work["role"], now, kind),
    )


def receipt_text(role, reference) -> str:
    return f"{LABELS[role]} Accepted {reference} for processing"


def completion_text(role, reference, status="completed") -> str:
    if status == "completed":
        return f"{LABELS[role]} completed processing {reference}. Here are the results."
    return (
        f"{LABELS[role]} recorded a report for {reference} that is not complete ({status}). "
        "The case needs examiner review. Here is what was recorded."
    )


RISK_NOTE = (
    "A risk signal is not a fraud finding. Identity verification and "
    "examiner policy still decide any hold."
)
VERIFICATION_NOTE = (
    "This is not an identity decision and not a fraud finding. Document, proofing and "
    "challenge results are inputs to examiner policy, which alone decides any hold release."
)
NOTES = {"FraudScoring": RISK_NOTE, "Verification": VERIFICATION_NOTE}


# Fixed backend wording for examiners, keyed by the reason codes the scoring authority emits.
REASON_MEANINGS = {
    "synthetic_signal_inputs": "Computed from synthetic filing, device and history signals.",
    "synthetic_scenario_inputs": "Computed from synthetic scenario inputs.",
    "below_review_threshold": "Under the review cutoff; the score alone does not call for review.",
    "review_threshold_exceeded": "Over the review cutoff, so examiner attention is suggested.",
    "near_review_threshold": "Close to the review cutoff; treat the score with extra caution.",
}
HANDOFF_MEANINGS = {
    "risk_ready": "Risk result passed on so identity verification can proceed.",
    "assessment_ready": "Assessment recorded on the case workflow.",
    "targeted_recheck": "A specific check is requested again.",
    "human_review": "The case is routed to an examiner.",
}


REPORT_STATUS_MEANINGS = {
    "completed": "The agent finished its checks and recorded a report.",
    "incomplete": "Some checks could not be completed; the case goes to an examiner.",
    "exception": "The agent hit an exception; the case goes to an examiner.",
    "pending": "The report is still waiting on something.",
}
REPORT_REASON_MEANINGS = {
    "assessment_recorded": "The assessment was recorded.",
    "missing_evidence": "Required evidence was missing.",
    "provider_unavailable": "A required service was unavailable.",
    "budget_exhausted": "The agent ran out of its allowed work budget.",
    "inquiry_escalated": "A question was escalated to a person.",
    "package_incomplete": "The review package is incomplete.",
}
DOCUMENT_MEANINGS = {
    "complete": "All required documents were present. This says nothing about authenticity.",
    "missing": "A required document is missing.",
    "conflicting": "The documents conflict with each other.",
    "unavailable": "Document completeness could not be read.",
}
PROOFING_MEANINGS = {
    "passed": "The identity-proofing provider (simulated in this prototype) reported a pass.",
    "failed": "The identity-proofing provider did not confirm identity; not a fraud finding.",
    "nonresponse": "The applicant did not complete proofing. This is not a fraud finding.",
    "not_started": "Identity proofing has not started.",
    "unavailable": "The proofing service was unavailable. This is not a fraud finding.",
}
CHALLENGE_MEANINGS = {
    "passed": "The applicant answered the return-specific challenge.",
    "failed": "The return-specific challenge was not passed.",
    "expired": "The return-specific challenge expired.",
    "not_started": "The return-specific challenge has not been completed.",
    "unavailable": "The challenge service was unavailable.",
}


def verification_rows(payload):
    """Rows for a Verification completion; only fixed codes and enumerations, never values."""
    report = payload.get("report") or {}
    status = report.get("status")
    if status is None:
        return None
    rows = [
        ("Report status", status, REPORT_STATUS_MEANINGS.get(status, "No description available.")),
        (
            "Reason",
            report.get("reason", "unknown"),
            REPORT_REASON_MEANINGS.get(report.get("reason"), "No description available."),
        ),
    ]
    verification = payload.get("verification")
    if verification:
        rows += [
            (
                "Documents",
                verification["document_completeness"],
                DOCUMENT_MEANINGS.get(
                    verification["document_completeness"], "No description available."
                ),
            ),
            (
                "Identity proofing",
                f"{verification['proofing_outcome']} ({verification['proofing_source']})",
                PROOFING_MEANINGS.get(
                    verification["proofing_outcome"], "No description available."
                ),
            ),
            (
                "Return challenge",
                verification["return_challenge_outcome"],
                CHALLENGE_MEANINGS.get(
                    verification["return_challenge_outcome"], "No description available."
                ),
            ),
            ("Method", verification["method_version"], "The verification method version."),
        ]
    else:
        rows.append(
            (
                "Verification",
                "Not recorded",
                "No document, proofing or challenge result was recorded on this report.",
            )
        )
    gaps = payload.get("gaps") or []
    rows.append(
        (
            "Gaps",
            ", ".join(gaps) if gaps else "None",
            "Checks the agent could not complete; review the case file."
            if gaps
            else "Every verification check completed.",
        )
    )
    findings = payload.get("findings") or []
    rows.append(
        (
            "Findings",
            str(len(findings)),
            "Cited findings for the examiner." if findings else "No narrative findings.",
        )
    )
    for handoff in payload.get("handoffs") or []:
        rows.append(
            (
                "Handoff",
                f"{handoff['action']} to {handoff['target']}",
                HANDOFF_MEANINGS.get(handoff["action"], "Work passed on."),
            )
        )
    return rows


def completion_rows(payload, role="FraudScoring"):
    """Examiner-facing (item, value, meaning) rows from a persisted, validated completion.

    Returns None when the completion carries nothing the role can report.
    """
    if role == "Verification":
        return verification_rows(payload)
    risk = payload.get("risk")
    if not risk:
        return None
    rows = [
        (
            "Risk score",
            f"{risk['score']:.3f}",
            "Scale 0 to 1; higher looks more like past suspicious filings. A synthetic, "
            "uncalibrated risk signal, not a probability of fraud or a finding about the taxpayer.",
        ),
        (
            "Model",
            f"{risk['source']} / {risk['model_version']}",
            "The scoring model that produced the score.",
        ),
    ]
    for code in risk["reason_codes"]:
        rows.append(("Reason code", code, REASON_MEANINGS.get(code, "No description available.")))
    gaps = payload.get("gaps") or []
    rows.append(
        (
            "Gaps",
            ", ".join(gaps) if gaps else "None",
            "Checks the agent could not complete; review the case file."
            if gaps
            else "Every scoring check completed.",
        )
    )
    findings = payload.get("findings") or []
    rows.append(
        (
            "Findings",
            str(len(findings)),
            "Cited findings for the examiner."
            if findings
            else "No narrative findings; the score is the result.",
        )
    )
    for handoff in payload.get("handoffs") or []:
        rows.append(
            (
                "Handoff",
                f"{handoff['action']} to {handoff['target']}",
                HANDOFF_MEANINGS.get(handoff["action"], "Work passed on."),
            )
        )
    return rows


def _cell(text, *, weight, width):
    return {
        "type": "Column",
        "width": width,
        "items": [{"type": "TextBlock", "text": text, "wrap": True, "weight": weight}],
    }


def card(text, rows=None, note=RISK_NOTE):
    body = [{"type": "TextBlock", "text": text, "wrap": True}]
    if rows:
        header = ("Item", "Value", "What it means")
        widths = ("stretch", "stretch", "stretch")
        body.append(
            {
                "type": "ColumnSet",
                "columns": [
                    _cell(label, weight="Bolder", width=width)
                    for label, width in zip(header, widths, strict=True)
                ],
            }
        )
        for row in rows:
            body.append(
                {
                    "type": "ColumnSet",
                    "separator": True,
                    "columns": [
                        _cell(cell, weight="Default", width=width)
                        for cell, width in zip(row, widths, strict=True)
                    ],
                }
            )
        body.append(
            {
                "type": "TextBlock",
                "text": note,
                "wrap": True,
                "isSubtle": True,
            }
        )
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": body,
                },
            }
        ],
    }


class WebhookSender:
    """Posts one card. Returns 'sent', 'retry', 'uncertain' or 'blocked'; never raises."""

    def __init__(self, url, *, timeout_seconds=10, opener=urlopen):
        self.url = url
        self.timeout_seconds = timeout_seconds
        self.opener = opener

    def send(self, text, rows=None, note=RISK_NOTE) -> str:
        request = Request(
            self.url,
            data=json.dumps(card(text, rows, note), separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout_seconds) as response:
                return "sent" if 200 <= response.status < 300 else "blocked"
        except HTTPError as exc:
            return "retry" if exc.code in {429, 500, 502, 503, 504} else "blocked"
        except (URLError, TimeoutError, OSError):
            # The request may have been processed; a second POST could duplicate the message.
            return "uncertain"


def publish_next(database, sender, *, now) -> bool:
    """Claim and send at most one due receipt. Returns True when a row was handled."""
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT o.event_id,o.role,o.kind,o.attempts,c.claim_reference,w.task_id "
            "FROM agent_receipt_outbox o "
            "JOIN agent_delivery_work w ON w.work_id=o.work_id "
            "JOIN cases c ON c.case_id=w.case_id "
            "WHERE (o.send_state='pending' "
            "AND (o.next_attempt_at IS NULL OR o.next_attempt_at<=%s)) "
            "OR (o.send_state='sending' AND o.sending_at<=%s) "
            "ORDER BY o.created_at,o.event_id LIMIT 1 FOR UPDATE OF o SKIP LOCKED",
            (now, now - timedelta(seconds=LEASE_SECONDS)),
        ).fetchone()
        if row is None:
            return False
        if row["attempts"] >= MAX_ATTEMPTS:
            connection.execute(
                "UPDATE agent_receipt_outbox SET send_state='blocked',"
                "delivery_reason='attempts_exhausted',sending_at=NULL WHERE event_id=%s",
                (row["event_id"],),
            )
            logger.warning("agent_receipt role=%s outcome=attempts_exhausted", row["role"])
            return True
        rows = None
        if row["kind"] == "completed":
            stored = connection.execute(
                "SELECT payload FROM agent_completions WHERE task_id=%s", (row["task_id"],)
            ).fetchone()
            rows = completion_rows(stored["payload"], row["role"]) if stored else None
            if rows is None:
                # Never post a result the backend cannot read back from the ledger.
                connection.execute(
                    "UPDATE agent_receipt_outbox SET send_state='blocked',"
                    "delivery_reason='completion_unavailable',sending_at=NULL WHERE event_id=%s",
                    (row["event_id"],),
                )
                logger.warning("agent_receipt role=%s outcome=completion_unavailable", row["role"])
                return True
            status = stored["payload"]["report"]["status"]
        connection.execute(
            "UPDATE agent_receipt_outbox SET send_state='sending',sending_at=%s,"
            "attempts=attempts+1 WHERE event_id=%s",
            (now, row["event_id"]),
        )
    if rows is None:
        outcome = sender.send(receipt_text(row["role"], row["claim_reference"]))
    else:
        outcome = sender.send(
            completion_text(row["role"], row["claim_reference"], status),
            rows,
            note=NOTES[row["role"]],
        )
    state = "pending" if outcome == "retry" else outcome
    with database.transaction() as connection:
        connection.execute(
            "UPDATE agent_receipt_outbox SET send_state=%s,delivery_reason=%s,sending_at=NULL,"
            "next_attempt_at=%s WHERE event_id=%s AND send_state='sending'",
            (state, outcome, now + timedelta(seconds=RETRY_SECONDS), row["event_id"]),
        )
    logger.info("agent_receipt role=%s outcome=%s", row["role"], outcome)
    return True
