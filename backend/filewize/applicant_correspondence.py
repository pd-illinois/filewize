"""Applicant correspondence for the Verification capability (invitation through completion).

Ordinary email must never carry sensitive taxpayer information, so every message here is
built from fixed templates: it contains no name, claim or return reference, tax year,
amount, identity data, risk signal, or case state beyond a generic step description. The
only variable content is an expiry time and, for action messages, a secure link.

Rules enforced here:
* Secure links are random (256 bit), single-use, short-lived, and bound to the case, the
  purpose, and the intended recipient. Only a keyed hash is stored. The token sits in the
  URL fragment, so it is not sent to the web server or written to access logs or Referer
  headers by the browser.
* A link is only an entry point. Redeeming it requires the signed-in applicant to be the
  recipient the link was issued for; the portal still authenticates the applicant.
* This module holds no email address or phone number. It addresses an opaque recipient
  reference, and the sender adapter resolves contact details from protected storage.
* Agent-facing receipts and audit events never contain the message body, link, or token.
* A delivery failure is recorded as ``delivery_failed``; it is never reported as sent and
  never treated as a finding about the applicant.
* Every message that asks the applicant to act includes the alternate (assisted) route, and
  every message has a first-class plain-text version plus a simple, semantic HTML version.
* Only a simulated outbox is provided. No real email or SMS service is called.
"""

import hashlib
import hmac
import html
import logging
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field

from filewize.contracts import Contract
from filewize.errors import CaseError

logger = logging.getLogger("filewize.applicant_correspondence")

DEFAULT_LINK_TTL = timedelta(hours=24)
DEFAULT_MAX_PER_KIND = 5
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
LINK_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
DEFAULT_ASSISTANCE_CONTACT = (
    "contact the agency using the details printed on your official notice and ask for "
    "assisted verification"
)

LinkPurpose = Literal["verification", "document_upload"]
Channel = Literal["email", "portal"]
LINK_PATHS: dict[LinkPurpose, str] = {
    "verification": "/verify",
    "document_upload": "/documents/upload",
}


class CorrespondenceKind(StrEnum):
    VERIFICATION_INVITATION = "verification_invitation"
    DOCUMENT_UPLOAD_LINK = "document_upload_link"
    UPLOAD_CONFIRMATION = "upload_confirmation"
    VERIFICATION_IN_PROGRESS = "verification_in_progress"
    ADDITIONAL_INFORMATION_REQUEST = "additional_information_request"
    VERIFICATION_COMPLETE = "verification_complete"
    MANUAL_REVIEW_NOTICE = "manual_review_notice"
    ALTERNATE_VERIFICATION_INSTRUCTIONS = "alternate_verification_instructions"


@dataclass(frozen=True)
class _Template:
    subject: str
    paragraphs: tuple[str, ...]
    link_purpose: LinkPurpose | None = None
    link_label: str | None = None
    alternate_route: bool = False


# Wording is deliberately generic. Do not add case-specific facts to these templates.
TEMPLATES: dict[CorrespondenceKind, _Template] = {
    CorrespondenceKind.VERIFICATION_INVITATION: _Template(
        "Action needed: confirm your identity for a recent filing",
        (
            "A recent filing needs a quick identity check before it can move forward.",
            "This is a routine step. It is not a finding of wrongdoing and it does not "
            "mean a refund has been denied.",
        ),
        link_purpose="verification",
        link_label="Start the identity check",
        alternate_route=True,
    ),
    CorrespondenceKind.DOCUMENT_UPLOAD_LINK: _Template(
        "Action needed: upload a document securely",
        (
            "We need a document for a recent filing. Please upload it only through the "
            "secure page opened by the link below.",
            "Do not send documents by email or text message.",
        ),
        link_purpose="document_upload",
        link_label="Open the secure upload page",
        alternate_route=True,
    ),
    CorrespondenceKind.UPLOAD_CONFIRMATION: _Template(
        "We received your document",
        (
            "Your document was received through the secure upload page.",
            "Receiving a document does not mean it has been accepted. Sign in to the "
            "portal to see the current status.",
        ),
    ),
    CorrespondenceKind.VERIFICATION_IN_PROGRESS: _Template(
        "Your verification is in progress",
        (
            "Your verification is being processed. You do not need to do anything right now.",
            "Sign in to the portal at any time to see the current status.",
        ),
    ),
    CorrespondenceKind.ADDITIONAL_INFORMATION_REQUEST: _Template(
        "Action needed: more information is required",
        (
            "We need a little more information to continue your verification.",
            "Sign in through the secure link below to see exactly what is needed.",
        ),
        link_purpose="verification",
        link_label="See what is needed",
        alternate_route=True,
    ),
    CorrespondenceKind.VERIFICATION_COMPLETE: _Template(
        "A verification step is complete",
        (
            "A verification step on your case is complete.",
            "This message does not mean a refund has been approved or paid. Sign in to "
            "the portal to see the current status.",
        ),
    ),
    CorrespondenceKind.MANUAL_REVIEW_NOTICE: _Template(
        "Your case is being reviewed by a staff member",
        (
            "A staff member will review your case. This is a standard step and it is not "
            "a finding of wrongdoing.",
            "You do not need to do anything unless you are contacted. Sign in to the "
            "portal to see the current status.",
        ),
        alternate_route=True,
    ),
    CorrespondenceKind.ALTERNATE_VERIFICATION_INSTRUCTIONS: _Template(
        "How to verify without using the online process",
        (
            "If you cannot complete verification online, you do not have to. Staff can "
            "verify you another way.",
        ),
        alternate_route=True,
    ),
}


class MessageStatus(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    DELIVERY_FAILED = "delivery_failed"


class CorrespondenceReceipt(Contract):
    """Agent-safe record of a message: no body, no link, no token, no contact details."""

    message_id: UUID
    case_id: UUID
    kind: CorrespondenceKind
    channel: Channel
    status: MessageStatus
    reason_codes: list[str] = Field(default_factory=list)
    link_purpose: LinkPurpose | None = None
    link_expires_at: AwareDatetime | None = None
    alternate_route_included: bool
    # The only sender provided is a simulated outbox: nothing reaches a real inbox.
    simulation: Literal[True] = True
    created_at: AwareDatetime
    sent_at: AwareDatetime | None = None


class LinkRedemption(Contract):
    case_id: UUID
    purpose: LinkPurpose
    redeemed_at: AwareDatetime


CorrespondenceAction = Literal[
    "correspondence_sent",
    "correspondence_delivery_failed",
    "correspondence_limit_reached",
    "link_redeemed",
    "link_replay_rejected",
    "link_expired",
    "link_recipient_mismatch",
    "links_revoked",
]


class CorrespondenceAuditEvent(Contract):
    event_id: UUID
    occurred_at: AwareDatetime
    action: CorrespondenceAction
    actor: str = Field(min_length=1, max_length=128)
    case_id: UUID
    message_id: UUID | None = None
    kind: CorrespondenceKind | None = None
    link_purpose: LinkPurpose | None = None
    reason_codes: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class OutboundMessage:
    """Handed to the sender adapter only. Bodies hold the secure link: never log or forward."""

    message_id: UUID
    case_id: UUID
    recipient_ref: UUID
    kind: CorrespondenceKind
    channel: Channel
    subject: str
    text_body: str = field(repr=False)
    html_body: str = field(repr=False)


class DeliveryFailed(Exception):
    def __init__(self, reason_code: str = "delivery_unavailable"):
        super().__init__(reason_code)
        self.reason_code = reason_code


class MessageSender(Protocol):
    def send(self, message: OutboundMessage) -> None:
        """Deliver or raise DeliveryFailed. Resolves contact details from protected storage."""


class SimulatedOutbox:
    """Records messages in memory so the demo and tests can inspect them. Sends nothing."""

    def __init__(self):
        self.messages: list[OutboundMessage] = []
        self.fail_with: str | None = None

    def send(self, message: OutboundMessage) -> None:
        if self.fail_with:
            raise DeliveryFailed(self.fail_with)
        self.messages.append(message)


@dataclass
class _Link:
    case_id: UUID
    recipient_ref: UUID
    purpose: LinkPurpose
    expires_at: datetime
    token_hash: str = field(repr=False)
    used_at: datetime | None = None
    revoked: bool = False


@dataclass
class _Message:
    receipt: CorrespondenceReceipt
    recipient_ref: UUID
    idempotency_key: str
    link_hash: str | None = field(default=None, repr=False)


def _format_expiry(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _valid_portal_url(base: str) -> bool:
    parts = urlsplit(base)
    local = parts.hostname in {"localhost", "127.0.0.1"}
    return bool(parts.hostname) and (parts.scheme == "https" or (parts.scheme == "http" and local))


class ApplicantCorrespondenceService:
    """Builds, records, and delivers fixed-template applicant messages and secure links.

    State is held in memory for this prototype phase; durable storage and audit
    persistence are wired in when the workflow is integrated.
    """

    def __init__(
        self,
        *,
        portal_base_url: str,
        sender: MessageSender | None = None,
        assistance_contact: str = DEFAULT_ASSISTANCE_CONTACT,
        hash_key: bytes | None = None,
        clock: Callable[[], datetime] | None = None,
        audit: Callable[[CorrespondenceAuditEvent], None] | None = None,
        link_ttl: timedelta = DEFAULT_LINK_TTL,
        max_per_kind: int = DEFAULT_MAX_PER_KIND,
    ):
        if hash_key is not None and len(hash_key) < 32:
            raise ValueError("hash_key must be at least 32 bytes")
        if not _valid_portal_url(portal_base_url):
            raise ValueError("portal_base_url must be an https URL (http only for localhost)")
        self._base = portal_base_url.rstrip("/")
        self._sender = sender or SimulatedOutbox()
        self._contact = assistance_contact
        self._key = hash_key or secrets.token_bytes(32)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._audit = audit or (lambda _event: None)
        self._link_ttl = link_ttl
        self._max_per_kind = max_per_kind
        self._lock = threading.RLock()
        self._messages: dict[UUID, _Message] = {}
        self._by_key: dict[tuple[UUID, CorrespondenceKind, str], _Message] = {}
        self._links: dict[str, _Link] = {}

    def send_correspondence(
        self,
        case_id: UUID,
        *,
        recipient_ref: UUID,
        kind: CorrespondenceKind,
        idempotency_key: str,
        actor: str,
        channel: Channel = "email",
    ) -> CorrespondenceReceipt:
        if not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise CaseError("invalid_idempotency_key", 422)
        template = TEMPLATES[kind]
        now = self._clock()
        with self._lock:
            existing = self._by_key.get((case_id, kind, idempotency_key))
            if existing is not None:
                if existing.recipient_ref != recipient_ref or existing.receipt.channel != channel:
                    raise CaseError("idempotency_conflict", 409)
                if existing.receipt.status is not MessageStatus.DELIVERY_FAILED:
                    return existing.receipt
                # A failed delivery may be retried with the same key. The old link's
                # plaintext was never stored, so it is revoked and a fresh one is issued.
                self._revoke_hash(existing.link_hash)
                record = existing
            else:
                sent_of_kind = sum(
                    1
                    for message in self._messages.values()
                    if message.receipt.case_id == case_id and message.receipt.kind is kind
                )
                if sent_of_kind >= self._max_per_kind:
                    self._emit(
                        "correspondence_limit_reached",
                        actor,
                        case_id,
                        kind=kind,
                        reasons=["correspondence_limit_reached"],
                    )
                    raise CaseError("correspondence_limit_reached", 409)
                record = None
            token = None
            link = None
            if template.link_purpose is not None and channel == "email":
                token, link = self._issue_link(case_id, recipient_ref, template.link_purpose, now)
            message_id = record.receipt.message_id if record else uuid4()
            receipt = CorrespondenceReceipt(
                message_id=message_id,
                case_id=case_id,
                kind=kind,
                channel=channel,
                status=MessageStatus.QUEUED,
                link_purpose=link.purpose if link else None,
                link_expires_at=link.expires_at if link else None,
                alternate_route_included=template.alternate_route,
                created_at=record.receipt.created_at if record else now,
            )
            if record is None:
                record = _Message(receipt, recipient_ref, idempotency_key)
                self._messages[message_id] = record
                self._by_key[(case_id, kind, idempotency_key)] = record
            record.receipt = receipt
            record.link_hash = link.token_hash if link else None
        outbound = self._build(message_id, case_id, recipient_ref, kind, channel, token, link)
        reasons: list[str] = []
        try:
            self._sender.send(outbound)
            status = MessageStatus.SENT
        except DeliveryFailed as error:
            status, reasons = MessageStatus.DELIVERY_FAILED, [error.reason_code]
        except Exception:
            # Never log the message or the exception text: either may hold the link.
            logger.warning("correspondence sender failed for kind=%s", kind.value)
            status, reasons = MessageStatus.DELIVERY_FAILED, ["delivery_unavailable"]
        finished = self._clock()
        with self._lock:
            record.receipt = record.receipt.model_copy(
                update={
                    "status": status,
                    "reason_codes": reasons,
                    "sent_at": finished if status is MessageStatus.SENT else None,
                }
            )
            if status is MessageStatus.DELIVERY_FAILED:
                self._revoke_hash(record.link_hash)
            self._emit(
                "correspondence_sent"
                if status is MessageStatus.SENT
                else "correspondence_delivery_failed",
                actor,
                case_id,
                message_id=message_id,
                kind=kind,
                purpose=record.receipt.link_purpose,
                reasons=reasons,
            )
            return record.receipt

    def redeem_link(
        self,
        token: object,
        *,
        purpose: LinkPurpose,
        signed_in_recipient_ref: UUID,
        actor: str,
    ) -> LinkRedemption:
        """Consume a secure link for the authenticated applicant it was issued to."""
        if not isinstance(token, str) or not LINK_TOKEN.fullmatch(token):
            raise CaseError("invalid_link_token", 422)
        now = self._clock()
        with self._lock:
            link = self._links.get(self._hash(token))
            if link is None or link.revoked or link.purpose != purpose:
                raise CaseError("link_not_found", 404)
            if link.recipient_ref != signed_in_recipient_ref:
                # Not consumed: a forwarded link must not let someone else burn it, and the
                # response is the same as an unknown link.
                self._emit(
                    "link_recipient_mismatch",
                    actor,
                    link.case_id,
                    purpose=purpose,
                    reasons=["link_recipient_mismatch"],
                )
                raise CaseError("link_not_found", 404)
            if link.used_at is not None:
                self._emit(
                    "link_replay_rejected",
                    actor,
                    link.case_id,
                    purpose=purpose,
                    reasons=["link_already_used"],
                )
                raise CaseError("link_already_used", 409)
            if link.expires_at <= now:
                self._emit(
                    "link_expired",
                    actor,
                    link.case_id,
                    purpose=purpose,
                    reasons=["link_expired"],
                )
                raise CaseError("link_expired", 410)
            link.used_at = now
            self._emit("link_redeemed", actor, link.case_id, purpose=purpose)
            return LinkRedemption(case_id=link.case_id, purpose=purpose, redeemed_at=now)

    def revoke_links(self, case_id: UUID, *, actor: str) -> int:
        """Invalidate every unused link for a case, for example once verification ends."""
        with self._lock:
            active = [
                link
                for link in self._links.values()
                if link.case_id == case_id and not link.revoked and link.used_at is None
            ]
            for link in active:
                link.revoked = True
            if active:
                self._emit("links_revoked", actor, case_id, reasons=["links_revoked"])
            return len(active)

    def list_correspondence(self, case_id: UUID) -> list[CorrespondenceReceipt]:
        with self._lock:
            return sorted(
                (m.receipt for m in self._messages.values() if m.receipt.case_id == case_id),
                key=lambda receipt: (receipt.created_at, str(receipt.message_id)),
            )

    def _issue_link(
        self, case_id: UUID, recipient_ref: UUID, purpose: LinkPurpose, now: datetime
    ) -> tuple[str, _Link]:
        # Only one usable link per case, recipient, and purpose: a newer one replaces it.
        for link in self._links.values():
            if (
                link.case_id == case_id
                and link.recipient_ref == recipient_ref
                and link.purpose == purpose
            ):
                link.revoked = True
        token = secrets.token_urlsafe(32)
        link = _Link(case_id, recipient_ref, purpose, now + self._link_ttl, self._hash(token))
        self._links[link.token_hash] = link
        return token, link

    def _revoke_hash(self, token_hash: str | None) -> None:
        link = self._links.get(token_hash) if token_hash else None
        if link is not None:
            link.revoked = True

    def _hash(self, token: str) -> str:
        return hmac.new(self._key, f"link:{token}".encode(), hashlib.sha256).hexdigest()

    def _build(
        self,
        message_id: UUID,
        case_id: UUID,
        recipient_ref: UUID,
        kind: CorrespondenceKind,
        channel: Channel,
        token: str | None,
        link: _Link | None,
    ) -> OutboundMessage:
        template = TEMPLATES[kind]
        paragraphs = list(template.paragraphs)
        action: tuple[str, str] | None = None
        if token is not None and link is not None and template.link_label:
            url = f"{self._base}{LINK_PATHS[link.purpose]}#t={token}"
            action = (template.link_label, url)
            paragraphs.append(
                f"This link works once and expires {_format_expiry(link.expires_at)}. "
                "Sign in to the portal when it opens."
            )
        elif template.link_purpose is not None:
            paragraphs.append("Sign in to the portal to take this step.")
        paragraphs.append(
            "We will never ask for your Social Security number, bank details, or ID "
            "numbers by email or text message."
        )
        alternate = (
            "Cannot complete this online, or need help or another format? You can ask "
            f'for assisted verification: choose "I cannot verify online" in the portal, '
            f"or {self._contact}. Choosing this is not treated as a finding of wrongdoing."
            if template.alternate_route
            else None
        )
        footer = "Demonstration message with synthetic data. No real filing is affected."
        text = [template.subject, "", *[p + "\n" for p in paragraphs]]
        if action:
            text.append(f"{action[0]}: {action[1]}\n")
        if alternate:
            text.append(alternate + "\n")
        text.append(footer)
        body = [f"<h1>{html.escape(template.subject)}</h1>"]
        body += [f"<p>{html.escape(p)}</p>" for p in paragraphs]
        if action:
            href = html.escape(action[1], quote=True)
            body.append(f'<p><a href="{href}">{html.escape(action[0])}</a></p>')
        if alternate:
            body.append(f"<h2>If you cannot verify online</h2><p>{html.escape(alternate)}</p>")
        body.append(f"<p>{html.escape(footer)}</p>")
        page = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f"<title>{html.escape(template.subject)}</title></head><body>{''.join(body)}</body></html>"
        )
        return OutboundMessage(
            message_id=message_id,
            case_id=case_id,
            recipient_ref=recipient_ref,
            kind=kind,
            channel=channel,
            subject=template.subject,
            text_body="\n".join(text),
            html_body=page,
        )

    def _emit(
        self,
        action: CorrespondenceAction,
        actor: str,
        case_id: UUID,
        *,
        message_id: UUID | None = None,
        kind: CorrespondenceKind | None = None,
        purpose: LinkPurpose | None = None,
        reasons: list[str] | None = None,
    ) -> None:
        self._audit(
            CorrespondenceAuditEvent(
                event_id=uuid4(),
                occurred_at=self._clock(),
                action=action,
                actor=actor,
                case_id=case_id,
                message_id=message_id,
                kind=kind,
                link_purpose=purpose,
                reason_codes=reasons or [],
            )
        )
