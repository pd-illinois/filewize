import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER, OTHER_TAXPAYER, TAXPAYER
from filewize.auth import Principal
from filewize.cloud.bootstrap import grant_examiner_journey, grant_taxpayer_help
from filewize.errors import CaseError
from filewize.help_inquiries import HelpInquiries
from filewize.help_service import HelpService, publish_help_reply
from filewize_agents.contracts import Role
from filewize_agents.help_contract import HelpCommand, HelpPrincipal, HelpReply, HelpRequest
from psycopg import errors, sql
from pydantic import ValidationError
from test_agent_delivery import delivery as delivery  # noqa: F401
from test_cloud_bootstrap import RoleDatabase

FORBIDDEN_KEYS = {"case_id", "examiner_id", "record_version", "risk", "score", "indicators"}


@pytest.fixture(autouse=True)
def enable_help(monkeypatch, database):
    monkeypatch.setenv("FILEWIZE_TAXPAYER_HELP_ENABLED", "true")
    with database.transaction() as connection:
        connection.execute("TRUNCATE help_requests CASCADE")


def help_request(d, name="claim_status", *, actor=TAXPAYER, tenant=None, **fields):
    return HelpRequest(
        message_id=fields.pop("message_id", uuid4()),
        invocation_id=uuid4(),
        principal=HelpPrincipal(
            tenant_id=tenant or d.database.settings.tenant_id,
            actor_id=actor,
            conversation_id="synthetic-conversation",
            activity_id="synthetic-activity",
        ),
        expires_at=fields.pop("expires_at", datetime.now(UTC) + timedelta(seconds=15)),
        command=HelpCommand(name=name, **fields),
    )


def handle(d, request, role=Role.HELP):
    service = HelpService(d.database)
    return service.handle(request, queue_role=role, workload=d.authority.workloads[Role.HELP])


def set_state(d, state):
    with d.database.transaction() as connection:
        connection.execute("UPDATE cases SET state=%s WHERE case_id=%s", (state, d.case.case_id))


def test_status_returns_only_taxpayer_safe_fields(delivery):  # noqa: F811
    reply = handle(delivery, help_request(delivery))
    (claim,) = reply.result["claims"]
    assert set(claim) == {
        "claim_reference",
        "tax_year",
        "submitted_at",
        "state",
        "next_step",
        "updated_at",
        "action_required",
        "documents_received",
    }
    assert claim["claim_reference"] == delivery.case.claim_reference
    assert claim["action_required"] == "none" and "requested_action" not in claim
    assert claim["documents_received"]
    assert set(claim["documents_received"][0]) == {"type", "received_at"}
    assert not FORBIDDEN_KEYS & set(claim) and "examiner_id" not in reply.model_dump_json()


def set_reason(d, state, reason):
    with d.database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET state=%s, action_reason=%s WHERE case_id=%s",
            (state, reason, d.case.case_id),
        )


@pytest.mark.parametrize(
    ("reason", "phrase"),
    [
        ("documents_required", "Supporting documents"),
        ("proofing_required", "Identity verification"),
        (None, "A step is needed"),
    ],
)
def test_awaiting_taxpayer_says_what_is_needed_in_fixed_safe_wording(delivery, reason, phrase):  # noqa: F811
    set_reason(delivery, "AwaitingTaxpayer", reason)
    (claim,) = handle(delivery, help_request(delivery)).result["claims"]
    action = claim["requested_action"]
    assert phrase in action["summary"] and "portal" in action["how"]
    text = (action["summary"] + action["how"]).lower()
    assert not {"fraud", "risk", "score", "suspicious", "flagged"} & set(text.split())


def test_requested_action_is_absent_outside_the_awaiting_taxpayer_state(delivery):  # noqa: F811
    set_reason(delivery, "NeedsExaminerReview", "documents_required")
    (claim,) = handle(delivery, help_request(delivery)).result["claims"]
    assert "requested_action" not in claim


def test_documents_are_never_shown_to_another_taxpayer_or_the_examiner_view(delivery):  # noqa: F811
    reference = delivery.case.claim_reference
    other = help_request(delivery, actor=OTHER_TAXPAYER, reference=reference)
    assert handle(delivery, other).result == {"claims": []}
    (claim,) = handle(delivery, help_request(delivery, actor=EXAMINER, reference=reference)).result[
        "claims"
    ]
    assert "documents_received" not in claim


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("Assessing", []),
        ("AwaitingTaxpayer", ["taxpayer_verification"]),
        ("NeedsExaminerReview", []),
    ],
)
def test_verification_request_flags_only_taxpayer_actions(delivery, state, expected):  # noqa: F811
    set_state(delivery, state)
    reply = handle(delivery, help_request(delivery, "verification_request"))
    assert [r["action_required"] for r in reply.result["requests"]] == expected


def test_examiner_review_is_reported_as_follow_up_not_fraud(delivery):  # noqa: F811
    set_state(delivery, "Held")
    (claim,) = handle(delivery, help_request(delivery)).result["claims"]
    assert claim["action_required"] == "examiner_follow_up"
    assert "not a fraud finding" in claim["next_step"]


def test_other_taxpayer_cannot_see_or_open_inquiry_on_a_case(delivery):  # noqa: F811
    other = help_request(delivery, actor=OTHER_TAXPAYER)
    assert handle(delivery, other).result == {"claims": []}
    by_reference = help_request(
        delivery,
        "claim_status",
        actor=OTHER_TAXPAYER,
        reference=delivery.case.claim_reference,
    )
    assert handle(delivery, by_reference).result == {"claims": []}
    inquiry = help_request(
        delivery,
        "inquiry",
        actor=OTHER_TAXPAYER,
        reference=delivery.case.claim_reference,
        category="other",
    )
    reply = handle(delivery, inquiry)
    assert (reply.status, reply.error) == ("rejected", "help_case_not_found")
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM taxpayer_inquiries").fetchone()["n"] == 0


def examiner_events(d):
    with d.database.transaction() as c:
        return c.execute(
            "SELECT actor_id,actor_kind FROM case_events WHERE code='help.examiner_status_viewed'"
        ).fetchall()


def test_roster_examiner_can_look_up_any_claim_by_reference_and_is_audited(delivery):  # noqa: F811
    reference = delivery.case.claim_reference
    reply = handle(delivery, help_request(delivery, actor=EXAMINER, reference=reference))
    (claim,) = reply.result["claims"]
    assert reply.result["viewer"] == "examiner"
    assert claim["claim_reference"] == reference
    assert not FORBIDDEN_KEYS & set(claim) and "taxpayer_id" not in reply.model_dump_json()
    assert [(e["actor_id"], e["actor_kind"]) for e in examiner_events(delivery)] == [
        (EXAMINER, "examiner")
    ]
    set_state(delivery, "AwaitingTaxpayer")
    pending = handle(
        delivery,
        help_request(delivery, "verification_request", actor=EXAMINER, reference=reference),
    )
    assert [r["action_required"] for r in pending.result["requests"]] == ["taxpayer_verification"]


def test_examiner_without_a_reference_sees_only_own_claims(delivery):  # noqa: F811
    assert handle(delivery, help_request(delivery, actor=EXAMINER)).result == {"claims": []}
    assert examiner_events(delivery) == []


@pytest.mark.parametrize("roster", ["missing", "ineligible", "stale"])
def test_examiner_access_fails_closed_without_a_fresh_eligible_roster_entry(delivery, roster):  # noqa: F811
    with delivery.database.transaction() as c:
        if roster == "missing":
            c.execute("DELETE FROM examiner_roster WHERE examiner_id=%s", (EXAMINER,))
        elif roster == "ineligible":
            c.execute("UPDATE examiner_roster SET eligible=false WHERE examiner_id=%s", (EXAMINER,))
        else:
            c.execute(
                "UPDATE examiner_roster SET verified_at=%s WHERE examiner_id=%s",
                (datetime.now(UTC) - timedelta(days=30), EXAMINER),
            )
    request = help_request(delivery, actor=EXAMINER, reference=delivery.case.claim_reference)
    assert handle(delivery, request).result == {"claims": []}
    assert examiner_events(delivery) == []


def test_examiner_cannot_open_taxpayer_inquiries_on_other_claims(delivery):  # noqa: F811
    inquiry = help_request(
        delivery,
        "inquiry",
        actor=EXAMINER,
        reference=delivery.case.claim_reference,
        category="other",
    )
    reply = handle(delivery, inquiry)
    assert (reply.status, reply.error) == ("rejected", "help_case_not_found")


def test_inquiry_is_audited_once_and_deduplicated_per_case(delivery):  # noqa: F811
    first = handle(delivery, help_request(delivery, "inquiry", category="claim_status"))
    assert first.result["already_open"] is False
    assert first.result["routed_to"] == "assigned_examiner"
    second = handle(delivery, help_request(delivery, "inquiry", category="other"))
    assert second.result["already_open"] is True
    with delivery.database.transaction() as c:
        rows = c.execute("SELECT * FROM taxpayer_inquiries").fetchall()
        events = c.execute(
            "SELECT actor_id,actor_kind FROM case_events WHERE code='help.inquiry_opened'"
        ).fetchall()
        examiner = c.execute(
            "SELECT examiner_id FROM cases WHERE case_id=%s", (delivery.case.case_id,)
        ).fetchone()["examiner_id"]
    assert len(rows) == 1 and rows[0]["examiner_id"] == examiner and rows[0]["status"] == "open"
    assert [(e["actor_id"], e["actor_kind"]) for e in events] == [(TAXPAYER, "taxpayer")]


def test_replayed_request_has_no_second_effect_and_rearms_reply(delivery):  # noqa: F811
    request = help_request(delivery, "inquiry", category="claim_status")
    first = handle(delivery, request)
    with delivery.database.transaction() as c:
        c.execute("UPDATE help_replies SET published_at=now()")
    assert handle(delivery, request).result == first.result
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM taxpayer_inquiries").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM help_requests").fetchone()["n"] == 1
        assert c.execute("SELECT published_at FROM help_replies").fetchone()["published_at"] is None


def test_reusing_a_message_id_for_a_different_intent_is_rejected(delivery):  # noqa: F811
    message_id = uuid4()
    handle(delivery, help_request(delivery, message_id=message_id))
    with pytest.raises(CaseError) as error:
        handle(delivery, help_request(delivery, "verification_request", message_id=message_id))
    assert error.value.status == 409


@pytest.mark.parametrize(
    "change",
    ["wrong_queue", "wrong_tenant", "expired", "too_far", "disabled", "no_tenant"],
)
def test_unauthorized_or_unconfigured_requests_fail_closed(delivery, monkeypatch, change):  # noqa: F811
    kwargs = {}
    role = Role.HELP
    if change == "wrong_queue":
        role = Role.FRAUD
    if change == "wrong_tenant":
        kwargs["tenant"] = uuid4()
    if change == "expired":
        kwargs["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    if change == "too_far":
        kwargs["expires_at"] = datetime.now(UTC) + timedelta(minutes=5)
    if change == "disabled":
        monkeypatch.setenv("FILEWIZE_TAXPAYER_HELP_ENABLED", "false")
    request = help_request(delivery, **kwargs)
    if change == "no_tenant":
        delivery.database.settings.tenant_id = None
    with pytest.raises(CaseError) as error:
        handle(delivery, request, role)
    assert error.value.status in {403, 503}
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM help_requests").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "claim_status", "reference": "FW-2025-lowercase"},
        {"name": "claim_status", "category": "other"},
        {"name": "inquiry"},
        {"name": "inquiry", "category": "free text with 123-45-6789"},
        {"name": "case_lookup"},
        {"name": "claim_status", "case_id": str(uuid4())},
    ],
)
def test_contract_rejects_malformed_commands(fields):
    with pytest.raises(ValidationError):
        HelpCommand(**fields)


def test_reply_must_be_consistently_committed_or_rejected():
    base = {"request_id": uuid4(), "invocation_id": uuid4(), "expires_at": datetime.now(UTC)}
    with pytest.raises(ValidationError):
        HelpReply(**base, status="committed")
    with pytest.raises(ValidationError):
        HelpReply(**base, status="rejected", result={}, error="help_unavailable")


def test_help_role_serves_status_and_inquiries_and_nothing_else(delivery):  # noqa: F811
    role = f"test_help_{uuid4().hex[:12]}"
    with delivery.database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_taxpayer_help(connection, name, role)
        grant_taxpayer_help(connection, name, role)
    restricted = RoleDatabase(delivery.database, role)
    service = HelpService(restricted)
    workload = delivery.authority.workloads[Role.HELP]
    status = service.handle(help_request(delivery), queue_role=Role.HELP, workload=workload)
    assert status.result["claims"][0]["claim_reference"] == delivery.case.claim_reference
    inquiry = help_request(delivery, "inquiry", category="claim_status")
    opened = service.handle(inquiry, queue_role=Role.HELP, workload=workload)
    assert opened.result["already_open"] is False

    class Sender:
        def send(self, payload, ttl):
            pass

    assert publish_help_reply(restricted, Sender(), queue_role=Role.HELP)
    for statement in (
        "SELECT inputs FROM cases",
        "SELECT controls FROM cases",
        "SELECT * FROM cases",
        "SELECT * FROM agent_reports",
        "SELECT * FROM agent_work_items",
        "SELECT * FROM uploaded_documents",
        "SELECT content_sha256 FROM uploaded_documents",
        "SELECT taxpayer_id FROM uploaded_documents",
        "SELECT actor_id FROM case_events",
        "SELECT source FROM examiner_roster",
        "UPDATE examiner_roster SET eligible=true",
        "UPDATE cases SET state=state",
        "DELETE FROM taxpayer_inquiries",
        "DELETE FROM help_replies",
        "UPDATE help_requests SET command=command",
        "UPDATE taxpayer_inquiries SET status='closed'",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)


def test_help_consumer_completes_valid_and_rejects_foreign_requests(delivery, monkeypatch):  # noqa: F811
    import filewize.agent_exchange as exchange
    from filewize.help_service import consume_help_once

    class Message:
        def __init__(self, request):
            self.request = request

    class Transport:
        def __init__(self, messages):
            self.messages, self.completed, self.rejected, self.abandoned = messages, [], [], []

        def receive(self):
            return self.messages

        def complete(self, message):
            self.completed.append(message)

        def reject(self, message, code):
            self.rejected.append((message, code))

        def abandon(self, message):
            self.abandoned.append(message)

        def send(self, payload, ttl):
            pass

    monkeypatch.setattr(exchange, "decode_request", lambda message: message.request)
    good = Message(help_request(delivery))
    foreign = Message(help_request(delivery, tenant=uuid4()))
    not_help = Message(object())
    transport = Transport([good, foreign, not_help])
    service = HelpService(delivery.database)
    published = consume_help_once(
        service, transport, workload=delivery.authority.workloads[Role.HELP]
    )
    assert published is True
    assert transport.completed == [good]
    assert [m for m, _ in transport.rejected] == [foreign, not_help]
    assert not transport.abandoned


def test_processor_routes_and_publishes_help_replies_only_on_the_help_queue(
    delivery,  # noqa: F811
    caplog,
):
    caplog.set_level(logging.DEBUG)
    reply = delivery.processor.process(help_request(delivery), queue_role=Role.HELP)
    assert isinstance(reply, HelpReply)
    sent = []

    class Sender:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not publish_help_reply(delivery.database, Sender(), queue_role=Role.FRAUD)
    assert delivery.processor.publish_once(Sender(), queue_role=Role.HELP)
    assert [p["request_id"] for p in sent] == [str(reply.request_id)]
    assert not delivery.processor.publish_once(Sender(), queue_role=Role.HELP)
    assert str(TAXPAYER) not in caplog.text and delivery.case.claim_reference not in caplog.text


EXAMINER_PRINCIPAL = Principal(EXAMINER, frozenset({"Examiner"}))


def test_assigned_examiner_lists_inquiries_read_only_and_others_see_none(delivery):  # noqa: F811
    assert HelpInquiries(delivery.database).list_for(EXAMINER_PRINCIPAL) == []
    handle(delivery, help_request(delivery, "inquiry", category="verification_help"))
    (item,) = HelpInquiries(delivery.database).list_for(EXAMINER_PRINCIPAL)
    assert (item.claim_reference, item.category, item.status) == (
        delivery.case.claim_reference,
        "verification_help",
        "open",
    )
    assert set(item.model_dump()) == {
        "inquiry_id",
        "case_id",
        "claim_reference",
        "category",
        "status",
        "created_at",
    }
    other = Principal(OTHER_EXAMINER, frozenset({"Examiner"}))
    assert HelpInquiries(delivery.database).list_for(other) == []
    for roles in (frozenset({"Taxpayer"}), frozenset()):
        with pytest.raises(CaseError) as error:
            HelpInquiries(delivery.database).list_for(Principal(EXAMINER, roles))
        assert (error.value.code, error.value.status) == ("examiner_role_required", 403)


def test_examiner_workbench_role_reads_inquiries_without_taxpayer_columns(delivery):  # noqa: F811
    handle(delivery, help_request(delivery, "inquiry", category="other"))
    role = f"test_examiner_journey_{uuid4().hex[:12]}"
    with delivery.database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_journey(connection, name, role)
    restricted = RoleDatabase(delivery.database, role)
    assert len(HelpInquiries(restricted).list_for(EXAMINER_PRINCIPAL)) == 1
    for statement in (
        "SELECT taxpayer_id FROM taxpayer_inquiries",
        "SELECT request_id FROM taxpayer_inquiries",
        "UPDATE taxpayer_inquiries SET status='closed'",
        "DELETE FROM taxpayer_inquiries",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)
