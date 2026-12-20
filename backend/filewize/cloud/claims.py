import json
import logging
from datetime import UTC, datetime, timedelta
from itertools import islice
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import UUID

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceModifiedError
from azure.data.tables import UpdateMode

from filewize.errors import CaseError
from filewize.examiner_notifications import ClaimNotificationEvent, ExaminerSubmission
from filewize.protected_store import digest

logger = logging.getLogger("filewize.claims")


class GraphMail:
    def __init__(self, credential, settings):
        self.credential = credential
        self.settings = settings

    @property
    def configured(self):
        return bool(
            self.settings.notification_sender
            and self.settings.examiner_notification_dl
            and self.settings.workbench_origin
        )

    @property
    def agent_notifications_configured(self):
        return bool(
            self.settings.notification_sender
            and len(self.settings.agent_notification_recipients) == 2
        )

    def send(self, item):
        if not self.configured:
            return "blocked", "mail_not_configured", 0
        if (
            item["email_sender"] != self.settings.notification_sender
            or item["email_recipient"] != self.settings.examiner_notification_dl
            or item["workbench_origin"] != self.settings.workbench_origin
        ):
            return "blocked", "mail_destination_configuration_changed", 0
        link = f"{self.settings.workbench_origin}/#/claims/{item['case_id']}"
        return self._send_message(
            [self.settings.examiner_notification_dl],
            f"Filewize: new claim {item['claim_reference']}",
            (
                f"New claim {item['claim_reference']} is assigned to an examiner.\n\n"
                f"Open claim: {link}\n\n"
                "Sign in with an authorized Examiner account. Case access is restricted "
                "to the assigned examiner. Distribution-list membership does not grant "
                "access. This is a sample-document project, not a real tax filing service."
            ),
        )

    def send_notice(self, subject, content):
        """Mails the examiner distribution list; returns the same (state, code, delay) as send()."""
        if not (self.settings.notification_sender and self.settings.examiner_notification_dl):
            return "blocked", "mail_not_configured", 0
        return self._send_message([self.settings.examiner_notification_dl], subject, content)

    def send_agent_notification(self, item, role):
        if role not in ("fraud", "verification"):
            raise CaseError("agent_mail_role_invalid", 503)
        if not self.agent_notifications_configured:
            return "blocked", "agent_mail_not_configured", 0
        recipient = {
            "fraud": self.settings.fraud_agent_notification_email,
            "verification": self.settings.verification_agent_notification_email,
        }[role]
        if (
            item.get(f"{role}_email_sender") != self.settings.notification_sender
            or item.get(f"{role}_email_recipient") != recipient
        ):
            return "blocked", "agent_mail_destination_configuration_changed", 0
        return self._send_message(
            [recipient],
            f"Filewize: new claim awaiting review {item['claim_reference']}",
            (
                f"New claim {item['claim_reference']} was submitted and is awaiting "
                "review. This is a notification only; it does not authorize case access "
                "or start scoring. Use authorized Filewize workflows."
            ),
        )

    def _send_message(self, recipients, subject, content):
        try:
            token = self.credential.get_token("https://graph.microsoft.com/.default")
        except AzureError:
            return "retrying", "mail_identity_unavailable", 60
        payload = {
            "message": {
                "subject": subject,
                "body": {
                    "contentType": "Text",
                    "content": content,
                },
                "toRecipients": [{"emailAddress": {"address": address}} for address in recipients],
            },
            "saveToSentItems": True,
        }
        request = Request(
            "https://graph.microsoft.com/v1.0/users/"
            + quote(self.settings.notification_sender, safe="")
            + "/sendMail",
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {token.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=15) as response:
                if response.status != 202:
                    return "uncertain", "mail_acceptance_unconfirmed", 0
            return "accepted", "", 0
        except HTTPError as error:
            if error.code == 429:
                return "retrying", f"mail_http_{error.code}", 60
            if error.code == 408 or error.code >= 500:
                return "uncertain", f"mail_http_{error.code}", 0
            return "failed", f"mail_http_{error.code}", 0
        except (URLError, TimeoutError):
            return "uncertain", "mail_send_outcome_unknown", 0


class ExaminerClaims:
    def __init__(self, claims, inbox, store, mail):
        self.claims = claims
        self.inbox = inbox
        self.store = store
        self.mail = mail

    def accept(self, event: ClaimNotificationEvent):
        artifact = self.store.get("examiner_submission", event.event_id)
        if digest(artifact) != event.sha256:
            raise CaseError("submission_digest_mismatch")
        snapshot = ExaminerSubmission.model_validate(artifact)
        if (
            snapshot.case.case_id != event.case_id
            or snapshot.examiner_id != event.examiner_id
            or snapshot.case.submitted_at != event.created_at
        ):
            raise CaseError("submission_binding_mismatch")
        owner, case_id = str(event.examiner_id), str(event.case_id)
        entity = {
            "PartitionKey": owner,
            "RowKey": case_id,
            "event_id": str(event.event_id),
            "sha256": event.sha256,
            "summary": json.dumps(snapshot.case.model_dump(mode="json")),
            "taxpayer_name": (
                snapshot.confirmed_information.full_name if snapshot.confirmed_information else ""
            ),
            "requested_refund_cents": snapshot.requested_refund_cents,
        }
        try:
            self.claims.create_entity(entity)
        except ResourceExistsError:
            existing = self.claims.get_entity(owner, case_id)
            if existing["event_id"] != entity["event_id"] or existing["sha256"] != event.sha256:
                raise CaseError("submission_projection_conflict") from None
        if not snapshot.notify:
            return
        now = datetime.now(UTC)
        notification = {
            "PartitionKey": owner,
            "RowKey": str(event.event_id),
            "case_id": case_id,
            "claim_reference": snapshot.case.claim_reference,
            "created_at": now.isoformat(),
            "submitted_at": event.created_at.isoformat(),
            "read": False,
            "email_state": "pending" if self.mail.configured else "blocked",
            "email_error": "" if self.mail.configured else "mail_not_configured",
            "email_attempts": 0,
            "next_attempt_at": now.isoformat(),
            "email_sender": self.mail.settings.notification_sender or "",
            "email_recipient": self.mail.settings.examiner_notification_dl or "",
            "workbench_origin": self.mail.settings.workbench_origin or "",
        }
        for role, recipient in (
            ("fraud", self.mail.settings.fraud_agent_notification_email),
            ("verification", self.mail.settings.verification_agent_notification_email),
        ):
            configured = self.mail.agent_notifications_configured
            notification.update(
                {
                    f"{role}_email_state": "pending" if configured else "blocked",
                    f"{role}_email_error": "" if configured else "agent_mail_not_configured",
                    f"{role}_email_attempts": 0,
                    f"{role}_next_attempt_at": now.isoformat(),
                    f"{role}_email_sender": self.mail.settings.notification_sender or "",
                    f"{role}_email_recipient": recipient or "",
                }
            )
        try:
            self.inbox.create_entity(notification)
        except ResourceExistsError:
            existing = self.inbox.get_entity(owner, str(event.event_id))
            if existing["case_id"] != case_id:
                raise CaseError("notification_projection_conflict") from None

    def list_for(self, subject):
        rows = list(
            islice(
                self.claims.query_entities(
                    "PartitionKey eq @owner",
                    parameters={"owner": str(subject)},
                    results_per_page=100,
                ),
                1001,
            )
        )
        if len(rows) > 1000:
            raise CaseError("claim_list_limit_exceeded", 503)
        return [
            {
                **json.loads(row["summary"]),
                "taxpayer_name": row["taxpayer_name"],
                "requested_refund_cents": row["requested_refund_cents"],
            }
            for row in rows
        ]

    def get_for(self, subject, case_id):
        from azure.core.exceptions import ResourceNotFoundError

        try:
            row = self.claims.get_entity(str(subject), str(case_id))
        except ResourceNotFoundError:
            raise CaseError("case_not_found", 404) from None
        value = self.store.get("examiner_submission", UUID(row["event_id"]))
        if digest(value) != row["sha256"]:
            raise CaseError("submission_digest_mismatch")
        snapshot = ExaminerSubmission.model_validate(value)
        if snapshot.case.case_id != case_id or snapshot.examiner_id != subject:
            raise CaseError("submission_binding_mismatch")
        return snapshot

    def notifications(self, subject):
        rows = list(
            islice(
                self.inbox.query_entities(
                    "PartitionKey eq @owner",
                    parameters={"owner": str(subject)},
                    results_per_page=100,
                ),
                1001,
            )
        )
        if len(rows) > 1000:
            raise CaseError("notification_list_limit_exceeded", 503)
        return sorted(
            [
                {
                    "notification_id": row["RowKey"],
                    **{
                        name: row[name]
                        for name in (
                            "case_id",
                            "claim_reference",
                            "created_at",
                            "read",
                            "email_state",
                        )
                    },
                }
                for row in rows
            ],
            key=lambda row: (row["created_at"], row["notification_id"]),
            reverse=True,
        )

    def mark_read(self, subject, notification_id):
        from azure.core.exceptions import ResourceNotFoundError

        try:
            row = self.inbox.get_entity(str(subject), str(notification_id))
        except ResourceNotFoundError:
            raise CaseError("notification_not_found", 404) from None
        self.inbox.update_entity(
            {"PartitionKey": row["PartitionKey"], "RowKey": row["RowKey"], "read": True},
            mode=UpdateMode.MERGE,
        )

    def deliver_mail(self, now=None):
        now = now or datetime.now(UTC)
        self._deliver_mail_channel(now, "examiner")
        self._deliver_mail_channel(now, "fraud")
        self._deliver_mail_channel(now, "verification")

    def _deliver_mail_channel(self, now, channel):
        prefix = "" if channel == "examiner" else f"{channel}_"
        state_field = f"{prefix}email_state"
        attempts_field = f"{prefix}email_attempts"
        next_attempt_field = f"{prefix}next_attempt_at"
        rows = self.inbox.query_entities(
            f"{state_field} eq @pending or {state_field} eq @retry or {state_field} eq @sending",
            parameters={"pending": "pending", "retry": "retrying", "sending": "sending"},
            results_per_page=100,
        )
        for row in islice(rows, 100):
            if row[state_field] == "sending":
                if datetime.fromisoformat(row[next_attempt_field]) <= now:
                    self._mail_update(row, "uncertain", "mail_worker_interrupted", now, channel)
                continue
            if datetime.fromisoformat(row[next_attempt_field]) > now:
                continue
            attempts = row.get(attempts_field, 0)
            if attempts >= 5:
                self._mail_update(row, "failed", "mail_retry_limit_reached", now, channel)
                continue
            try:
                self.inbox.update_entity(
                    {
                        "PartitionKey": row["PartitionKey"],
                        "RowKey": row["RowKey"],
                        state_field: "sending",
                        attempts_field: attempts + 1,
                        next_attempt_field: (now + timedelta(minutes=5)).isoformat(),
                    },
                    mode=UpdateMode.MERGE,
                    etag=row.metadata["etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
            except ResourceModifiedError:
                continue
            state, code, delay = (
                self.mail.send(row)
                if channel == "examiner"
                else self.mail.send_agent_notification(row, channel)
            )
            self._mail_update(
                row,
                state,
                code,
                now + timedelta(seconds=max(delay, 30) * 2**attempts),
                channel,
            )
            if code:
                logger.warning("claim_mail_state channel=%s state=%s code=%s", channel, state, code)
            return

    def _mail_update(self, row, state, code, next_attempt, channel):
        prefix = "" if channel == "examiner" else f"{channel}_"
        next_attempt_field = f"{prefix}next_attempt_at"
        self.inbox.update_entity(
            {
                "PartitionKey": row["PartitionKey"],
                "RowKey": row["RowKey"],
                f"{prefix}email_state": state,
                f"{prefix}email_error": code,
                next_attempt_field: next_attempt.isoformat(),
            },
            mode=UpdateMode.MERGE,
        )
