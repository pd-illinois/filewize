import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.applicant_correspondence import (
    TEMPLATES,
    ApplicantCorrespondenceService,
    CorrespondenceKind,
    DeliveryFailed,
    MessageStatus,
    SimulatedOutbox,
)
from filewize.errors import CaseError

ACTOR = "verification-backend"
CASE = uuid4()
RECIPIENT = uuid4()
BASE = "https://portal.example.test"
URL = re.compile(r"https://\S+")
LINK_KINDS = [k for k, t in TEMPLATES.items() if t.link_purpose]
PLAIN_KINDS = [k for k, t in TEMPLATES.items() if not t.link_purpose]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def outbox():
    return SimulatedOutbox()


@pytest.fixture
def events():
    return []


@pytest.fixture
def service(clock, outbox, events):
    return ApplicantCorrespondenceService(
        portal_base_url=BASE, sender=outbox, clock=clock, audit=events.append
    )


def send(service, kind, *, key="idem-key-0001", case=CASE, recipient=RECIPIENT, **extra):
    return service.send_correspondence(
        case, recipient_ref=recipient, kind=kind, idempotency_key=key, actor=ACTOR, **extra
    )


def token_of(message) -> str:
    return URL.search(message.text_body).group(0).split("#t=")[1]


def error_code(call) -> str:
    with pytest.raises(CaseError) as raised:
        call()
    return raised.value.code


@pytest.mark.parametrize("kind", list(CorrespondenceKind))
def test_every_kind_sends_a_receipt_and_message(service, outbox, kind):
    receipt = send(service, kind)
    assert receipt.status is MessageStatus.SENT
    assert receipt.simulation is True
    assert receipt.alternate_route_included is TEMPLATES[kind].alternate_route
    assert outbox.messages[-1].kind is kind


@pytest.mark.parametrize("kind", list(CorrespondenceKind))
def test_messages_carry_no_case_specific_or_sensitive_content(service, outbox, kind):
    send(service, kind)
    message = outbox.messages[-1]
    for body in (message.text_body, message.html_body, message.subject):
        assert str(CASE) not in body
        assert str(RECIPIENT) not in body
        assert not re.search(r"\d{3}-\d{2}-\d{4}", body)
        assert not re.search(r"\$\s?\d", body)
        assert "FW-" not in body
    if not TEMPLATES[kind].link_purpose:
        assert "http" not in message.text_body


def test_the_only_per_case_variation_is_the_secure_link_and_its_expiry(service, outbox):
    other = uuid4()
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    send(service, CorrespondenceKind.VERIFICATION_INVITATION, case=other, recipient=uuid4())
    first, second = (re.sub(r"https://\S+", "<link>", m.text_body) for m in outbox.messages)
    assert first == second


@pytest.mark.parametrize("kind", LINK_KINDS)
def test_secure_link_uses_https_and_a_fragment_token(service, outbox, kind):
    receipt = send(service, kind)
    message = outbox.messages[-1]
    url = URL.search(message.text_body).group(0)
    assert url.startswith(BASE)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", url.split("#t=")[1])
    assert "?" not in url
    assert receipt.link_expires_at == datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert "expires 2026-12-12 12:00 UTC" in message.text_body


@pytest.mark.parametrize("kind", [k for k in CorrespondenceKind if TEMPLATES[k].alternate_route])
def test_action_messages_include_the_alternate_route(service, outbox, kind):
    send(service, kind)
    message = outbox.messages[-1]
    assert "assisted verification" in message.text_body
    assert "I cannot verify online" in message.text_body
    assert "not treated as a finding of wrongdoing" in message.text_body
    assert "If you cannot verify online" in message.html_body


def test_alternate_instructions_use_the_configured_contact(clock, outbox):
    service = ApplicantCorrespondenceService(
        portal_base_url=BASE,
        sender=outbox,
        clock=clock,
        assistance_contact="call the synthetic help line 000-0000",
    )
    send(service, CorrespondenceKind.ALTERNATE_VERIFICATION_INSTRUCTIONS)
    assert "call the synthetic help line 000-0000" in outbox.messages[-1].text_body


def test_html_is_simple_semantic_and_has_a_descriptive_link(service, outbox):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    page = outbox.messages[-1].html_body
    assert page.startswith('<!doctype html><html lang="en">')
    assert "<h1>" in page and "<title>" in page
    assert ">Start the identity check</a>" in page
    assert "<img" not in page and "style=" not in page
    assert "click here" not in page.lower()


def test_link_redeems_once_for_the_intended_recipient(service, outbox, events):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    token = token_of(outbox.messages[-1])
    redeemed = service.redeem_link(
        token, purpose="verification", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
    )
    assert redeemed.case_id == CASE
    assert (
        error_code(
            lambda: service.redeem_link(
                token, purpose="verification", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
            )
        )
        == "link_already_used"
    )
    assert [e.action for e in events][-2:] == ["link_redeemed", "link_replay_rejected"]


def test_link_expires(service, outbox, clock, events):
    send(service, CorrespondenceKind.DOCUMENT_UPLOAD_LINK)
    token = token_of(outbox.messages[-1])
    clock.advance(hours=25)
    assert (
        error_code(
            lambda: service.redeem_link(
                token, purpose="document_upload", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
            )
        )
        == "link_expired"
    )
    assert events[-1].action == "link_expired"


def test_wrong_recipient_or_purpose_looks_like_not_found_and_does_not_consume(
    service, outbox, events
):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    token = token_of(outbox.messages[-1])

    def redeem(purpose="verification", who=RECIPIENT):
        return service.redeem_link(token, purpose=purpose, signed_in_recipient_ref=who, actor=ACTOR)

    assert error_code(lambda: redeem(who=uuid4())) == "link_not_found"
    assert events[-1].action == "link_recipient_mismatch"
    assert error_code(lambda: redeem(purpose="document_upload")) == "link_not_found"
    assert redeem().case_id == CASE


@pytest.mark.parametrize("bad", ["", "short", "A" * 44, "!" * 43, None, 7])
def test_malformed_tokens_are_rejected(service, bad):
    assert (
        error_code(
            lambda: service.redeem_link(
                bad, purpose="verification", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
            )
        )
        == "invalid_link_token"
    )


def test_unknown_token_is_not_found(service):
    assert (
        error_code(
            lambda: service.redeem_link(
                "A" * 43, purpose="verification", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
            )
        )
        == "link_not_found"
    )


def test_a_newer_link_replaces_the_older_one(service, outbox):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION, key="idem-key-0001")
    send(service, CorrespondenceKind.ADDITIONAL_INFORMATION_REQUEST, key="idem-key-0002")
    old, new = (token_of(m) for m in outbox.messages)

    def redeem(token):
        return service.redeem_link(
            token, purpose="verification", signed_in_recipient_ref=RECIPIENT, actor=ACTOR
        )

    assert error_code(lambda: redeem(old)) == "link_not_found"
    assert redeem(new).case_id == CASE


def test_revoke_links_kills_unused_links(service, outbox, events):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert service.revoke_links(CASE, actor=ACTOR) == 1
    assert service.revoke_links(CASE, actor=ACTOR) == 0
    assert (
        error_code(
            lambda: service.redeem_link(
                token_of(outbox.messages[-1]),
                purpose="verification",
                signed_in_recipient_ref=RECIPIENT,
                actor=ACTOR,
            )
        )
        == "link_not_found"
    )
    assert events[-1].action == "links_revoked"


def test_send_is_idempotent_and_conflicting_reuse_is_rejected(service, outbox):
    first = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    again = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert again.message_id == first.message_id
    assert len(outbox.messages) == 1
    assert (
        error_code(
            lambda: send(service, CorrespondenceKind.VERIFICATION_INVITATION, recipient=uuid4())
        )
        == "idempotency_conflict"
    )
    assert (
        error_code(lambda: send(service, CorrespondenceKind.VERIFICATION_INVITATION, key="short"))
        == "invalid_idempotency_key"
    )


def test_delivery_failure_is_reported_honestly_and_can_be_retried(service, outbox, events):
    outbox.fail_with = "mailbox_unavailable"
    failed = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert failed.status is MessageStatus.DELIVERY_FAILED
    assert failed.sent_at is None
    assert failed.reason_codes == ["mailbox_unavailable"]
    assert events[-1].action == "correspondence_delivery_failed"
    outbox.fail_with = None
    retried = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert retried.status is MessageStatus.SENT
    assert retried.message_id == failed.message_id
    assert len(outbox.messages) == 1
    assert (
        service.redeem_link(
            token_of(outbox.messages[0]),
            purpose="verification",
            signed_in_recipient_ref=RECIPIENT,
            actor=ACTOR,
        ).case_id
        == CASE
    )


def test_unexpected_sender_errors_are_contained_and_not_logged_with_content(clock, caplog):
    class Broken:
        def send(self, message):
            raise RuntimeError(f"smtp failed for {message.text_body}")

    service = ApplicantCorrespondenceService(portal_base_url=BASE, sender=Broken(), clock=clock)
    with caplog.at_level(logging.DEBUG, logger="filewize.applicant_correspondence"):
        receipt = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert receipt.status is MessageStatus.DELIVERY_FAILED
    assert receipt.reason_codes == ["delivery_unavailable"]
    assert "smtp failed" not in caplog.text and "#t=" not in caplog.text


def test_a_failed_delivery_never_leaves_a_usable_link(clock):
    captured = []

    class Capture:
        def send(self, message):
            captured.append(message)
            raise DeliveryFailed("mailbox_unavailable")

    service = ApplicantCorrespondenceService(portal_base_url=BASE, sender=Capture(), clock=clock)
    send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    assert (
        error_code(
            lambda: service.redeem_link(
                token_of(captured[0]),
                purpose="verification",
                signed_in_recipient_ref=RECIPIENT,
                actor=ACTOR,
            )
        )
        == "link_not_found"
    )


def test_per_kind_limit_protects_the_applicant_from_spam(service, events):
    for index in range(5):
        send(service, CorrespondenceKind.VERIFICATION_IN_PROGRESS, key=f"idem-key-000{index}")
    assert (
        error_code(
            lambda: send(service, CorrespondenceKind.VERIFICATION_IN_PROGRESS, key="idem-key-0009")
        )
        == "correspondence_limit_reached"
    )
    assert events[-1].action == "correspondence_limit_reached"


def test_portal_channel_has_no_link(service, outbox):
    receipt = send(service, CorrespondenceKind.VERIFICATION_INVITATION, channel="portal")
    assert receipt.link_purpose is None and receipt.link_expires_at is None
    assert "http" not in outbox.messages[-1].text_body
    assert "Sign in to the portal to take this step." in outbox.messages[-1].text_body


def test_secrets_never_appear_in_receipts_audit_or_repr(service, outbox, events):
    receipt = send(service, CorrespondenceKind.VERIFICATION_INVITATION)
    message = outbox.messages[-1]
    token = token_of(message)
    stored = next(iter(service._links.values()))
    exposed = [
        receipt.model_dump_json(),
        *(event.model_dump_json() for event in events),
        repr(message),
        repr(stored),
        repr(service.list_correspondence(CASE)),
    ]
    for text in exposed:
        assert token not in text
        assert stored.token_hash not in text
        assert "#t=" not in text
    # The opaque recipient_ref is allowed in the outbound message (the sender adapter
    # needs it) but must not be copied into receipts or the delivered content.
    assert str(RECIPIENT) not in receipt.model_dump_json()
    assert str(RECIPIENT) not in message.text_body + message.html_body


def test_list_correspondence_is_per_case_and_ordered(service, clock):
    send(service, CorrespondenceKind.VERIFICATION_INVITATION, key="idem-key-0001")
    clock.advance(minutes=1)
    send(service, CorrespondenceKind.VERIFICATION_IN_PROGRESS, key="idem-key-0002")
    send(service, CorrespondenceKind.VERIFICATION_IN_PROGRESS, key="idem-key-0003", case=uuid4())
    kinds = [r.kind for r in service.list_correspondence(CASE)]
    assert kinds == [
        CorrespondenceKind.VERIFICATION_INVITATION,
        CorrespondenceKind.VERIFICATION_IN_PROGRESS,
    ]


@pytest.mark.parametrize(
    "url", ["http://portal.example.test", "ftp://x", "portal.example.test", "https://"]
)
def test_portal_url_must_be_https_outside_localhost(url):
    with pytest.raises(ValueError):
        ApplicantCorrespondenceService(portal_base_url=url)


def test_localhost_http_and_key_length_rules():
    ApplicantCorrespondenceService(portal_base_url="http://localhost:5173")
    with pytest.raises(ValueError):
        ApplicantCorrespondenceService(portal_base_url=BASE, hash_key=b"short")
