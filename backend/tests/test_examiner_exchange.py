"""Examiner Assistant exchange: roster and assignment checks, replay, fail-closed behavior."""

import io
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.cloud.bootstrap import grant_examiner_assistant
from filewize.errors import CaseError
from filewize.examiner_exchange import (
    ExaminerAssistantService,
    consume_examiner_once,
    publish_examiner_reply,
)
from filewize.examiner_packages import ExaminerPackageService
from filewize_agents.contracts import Role
from filewize_agents.examiner_contract import (
    ExaminerCommand,
    ExaminerPrincipal,
    ExaminerReply,
    ExaminerRequest,
)
from psycopg import errors, sql
from pydantic import ValidationError
from test_agent_delivery import delivery as delivery  # noqa: F401
from test_cloud_bootstrap import RoleDatabase
from test_examiner_packages import facts_for
from test_release_eligibility import Clock, Source

DECISION_FIELDS = {"decision_surface", "claim_reference", "package", "workbench_link"}


@pytest.fixture(autouse=True)
def enable_exchange(monkeypatch, database):
    monkeypatch.setenv("FILEWIZE_EXAMINER_ASSISTANT_ENABLED", "true")
    with database.transaction() as connection:
        connection.execute("TRUNCATE examiner_assistant_requests CASCADE")


def case_facts(d):
    with d.database.transaction() as connection:
        inputs = connection.execute(
            "SELECT inputs FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["inputs"]
    from filewize.contracts import InputVersions

    return facts_for(
        SimpleNamespace(case_id=d.case.case_id, inputs=InputVersions.model_validate(inputs))
    )


def service(d, source=None):
    packages = ExaminerPackageService(d.database, source or Source(case_facts(d)), clock=Clock())
    return ExaminerAssistantService(d.database, packages)


def make_request(d, name="build_package", *, actor=EXAMINER, tenant=None, reference=None, **fields):
    return ExaminerRequest(
        message_id=fields.pop("message_id", uuid4()),
        invocation_id=uuid4(),
        principal=ExaminerPrincipal(
            tenant_id=tenant or d.database.settings.tenant_id,
            actor_id=actor,
            conversation_id="synthetic-conversation",
            activity_id="synthetic-activity",
        ),
        expires_at=fields.pop("expires_at", datetime.now(UTC) + timedelta(seconds=15)),
        command=ExaminerCommand(name=name, reference=reference or d.case.claim_reference),
    )


def handle(d, request, *, svc=None, role=Role.EXAMINER):
    return (svc or service(d)).handle(
        request, queue_role=role, workload=d.authority.workloads[Role.EXAMINER]
    )


def case_events(d, code):
    with d.database.transaction() as connection:
        return connection.execute(
            "SELECT actor_id,actor_kind FROM case_events WHERE code=%s", (code,)
        ).fetchall()


def test_build_then_get_returns_the_advisory_package_and_audits_each_view(delivery):  # noqa: F811
    built = handle(delivery, make_request(delivery, "build_package"))
    package = built.result["package"]
    assert built.status == "committed"
    assert package["recommendation"] == "recommend_release_review"
    assert package["current"] is True and "assembled_by" not in package
    assert built.result["decision_surface"] == "examiner_workbench"
    fetched = handle(delivery, make_request(delivery, "get_package"))
    assert fetched.result["package"]["package_id"] == package["package_id"]
    assert [
        (e["actor_id"], e["actor_kind"])
        for e in case_events(delivery, "examiner_assistant.package_built")
    ] == [(EXAMINER, "examiner")]
    assert len(case_events(delivery, "examiner_assistant.package_viewed")) == 1


def test_build_never_changes_the_case_or_records_a_decision(delivery):  # noqa: F811
    with delivery.database.transaction() as c:
        before = c.execute(
            "SELECT state,record_version FROM cases WHERE case_id=%s", (delivery.case.case_id,)
        ).fetchone()
    handle(delivery, make_request(delivery, "build_package"))
    with delivery.database.transaction() as c:
        after = c.execute(
            "SELECT state,record_version FROM cases WHERE case_id=%s", (delivery.case.case_id,)
        ).fetchone()
        decisions = c.execute("SELECT count(*) n FROM examiner_package_decisions").fetchone()["n"]
    assert before == after and decisions == 0


def test_get_package_before_assembly_reports_not_found(delivery):  # noqa: F811
    reply = handle(delivery, make_request(delivery, "get_package"))
    assert (reply.status, reply.error) == ("rejected", "examiner_package_not_found")


def test_workbench_link_is_included_only_when_configured(delivery):  # noqa: F811
    delivery.database.settings.workbench_origin = "https://examiner.example.test"
    reply = handle(delivery, make_request(delivery, "build_package"))
    assert reply.result["workbench_link"] == (
        f"https://examiner.example.test/#/claims/{delivery.case.case_id}"
    )


@pytest.mark.parametrize("roster", ["missing", "ineligible", "stale"])
def test_examiner_must_be_a_fresh_eligible_roster_member(delivery, roster):  # noqa: F811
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
    reply = handle(delivery, make_request(delivery))
    assert (reply.status, reply.error) == ("rejected", "examiner_not_authorized")
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_packages").fetchone()["n"] == 0
    assert case_events(delivery, "examiner_assistant.package_built") == []


def test_a_roster_examiner_who_is_not_assigned_sees_nothing(delivery):  # noqa: F811
    with delivery.database.transaction() as c:
        c.execute(
            "INSERT INTO examiner_roster VALUES (%s,%s,true,'entra_role_assignment')",
            (OTHER_EXAMINER, datetime.now(UTC)),
        )
    reply = handle(delivery, make_request(delivery, actor=OTHER_EXAMINER))
    assert (reply.status, reply.error) == ("rejected", "examiner_case_not_found")
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_packages").fetchone()["n"] == 0


def test_unknown_reference_is_not_found_and_duplicate_reference_is_ambiguous(delivery):  # noqa: F811
    missing = handle(delivery, make_request(delivery, reference="FW-2026-DEADBEEF"))
    assert missing.error == "examiner_case_not_found"
    with delivery.database.transaction() as c:
        row = c.execute("SELECT * FROM cases WHERE case_id=%s", (delivery.case.case_id,)).fetchone()
        clone = {
            **row,
            "case_id": uuid4(),
            "idempotency_key": uuid4(),
            "filing_hash": "0" * 64,
            "filing": {**row["filing"], "synthetic_reference": row["claim_reference"]},
        }
        clone.pop("claim_reference")
        clone.pop("search_text", None)
        columns = ",".join(clone)
        values = ",".join(["%s"] * len(clone))
        from psycopg.types.json import Jsonb

        c.execute(
            f"INSERT INTO cases ({columns}) VALUES ({values})",
            [Jsonb(v) if isinstance(v, (dict, list)) else v for v in clone.values()],
        )
    ambiguous = handle(delivery, make_request(delivery))
    assert ambiguous.error == "examiner_case_ambiguous"


def test_unavailable_facts_fail_closed_without_a_package(delivery):  # noqa: F811
    source = Source(case_facts(delivery))
    source.error = RuntimeError("facts store down")
    reply = handle(delivery, make_request(delivery), svc=service(delivery, source))
    assert (reply.status, reply.error) == ("rejected", "examiner_package_unavailable")
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_packages").fetchone()["n"] == 0


def test_incomplete_evidence_reads_as_needs_more_evidence_not_fraud(delivery):  # noqa: F811
    facts = case_facts(delivery).model_copy(update={"identity": None})
    reply = handle(delivery, make_request(delivery), svc=service(delivery, Source(facts)))
    package = reply.result["package"]
    assert package["status"] == "incomplete"
    assert package["recommendation"] == "needs_more_evidence"


def test_decision_status_reports_claim_state_and_the_latest_binding(delivery):  # noqa: F811
    none_yet = handle(delivery, make_request(delivery, "decision_status"))
    assert none_yet.result["decision"] is None
    assert none_yet.result["claim_state"] == delivery.case.state.value
    built = handle(delivery, make_request(delivery, "build_package")).result["package"]
    request_id = uuid4()
    with delivery.database.transaction() as c:
        c.execute(
            "INSERT INTO examiner_package_decisions (request_id,case_id,package_id,actor_id,"
            "expected_record_version,action,rationale,requested_at) "
            "VALUES (%s,%s,%s,%s,1,'retain_hold','additional_review_required',now())",
            (request_id, delivery.case.case_id, built["package_id"], EXAMINER),
        )
        c.execute(
            "INSERT INTO examiner_decision_audit (event_id,occurred_at,action,actor_id,case_id,"
            "package_id,request_id,decision_action,outcome_code) "
            "VALUES (%s,now(),'decision_staged',%s,%s,%s,%s,'retain_hold','pending_local_ack')",
            (uuid4(), EXAMINER, delivery.case.case_id, built["package_id"], request_id),
        )
    status = handle(delivery, make_request(delivery, "decision_status")).result
    assert status["decision"]["status"] == "staged"
    assert status["decision"]["action"] == "retain_hold"
    assert len(case_events(delivery, "examiner_assistant.decision_status_viewed")) == 2


def test_replayed_request_has_no_second_effect_and_rearms_the_reply(delivery):  # noqa: F811
    request = make_request(delivery)
    first = handle(delivery, request)
    sent = []

    class Sender:
        def send(self, payload, ttl):
            sent.append(payload)

    assert publish_examiner_reply(delivery.database, Sender(), queue_role=Role.EXAMINER)
    assert not publish_examiner_reply(delivery.database, Sender(), queue_role=Role.EXAMINER)
    assert handle(delivery, request) == first
    assert publish_examiner_reply(delivery.database, Sender(), queue_role=Role.EXAMINER)
    assert len(case_events(delivery, "examiner_assistant.package_built")) == 1


def test_reusing_a_message_id_for_a_different_intent_is_rejected(delivery):  # noqa: F811
    message_id = uuid4()
    handle(delivery, make_request(delivery, "build_package", message_id=message_id))
    with pytest.raises(CaseError) as error:
        handle(delivery, make_request(delivery, "decision_status", message_id=message_id))
    assert error.value.status == 409


@pytest.mark.parametrize(
    "change",
    ["wrong_queue", "wrong_tenant", "expired", "too_far", "disabled", "no_tenant"],
)
def test_unauthorized_or_unconfigured_requests_fail_closed(delivery, monkeypatch, change):  # noqa: F811
    kwargs, role = {}, Role.EXAMINER
    if change == "wrong_queue":
        role = Role.HELP
    if change == "wrong_tenant":
        kwargs["tenant"] = uuid4()
    if change == "expired":
        kwargs["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    if change == "too_far":
        kwargs["expires_at"] = datetime.now(UTC) + timedelta(minutes=5)
    if change == "disabled":
        monkeypatch.setenv("FILEWIZE_EXAMINER_ASSISTANT_ENABLED", "false")
    request = make_request(delivery, **kwargs)
    if change == "no_tenant":
        delivery.database.settings.tenant_id = None
    with pytest.raises(CaseError) as error:
        handle(delivery, request, role=role)
    assert error.value.status in {403, 503}
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_assistant_requests").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) n FROM examiner_packages").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "build_package", "reference": "FW-2025-lowercase"},
        {"name": "build_package", "reference": "not a reference"},
        {"name": "record_decision", "reference": "FW-2026-DEADBEEF"},
        {"name": "release_hold", "reference": "FW-2026-DEADBEEF"},
        {"name": "get_package", "reference": "FW-2026-DEADBEEF", "case_id": str(uuid4())},
    ],
)
def test_contract_has_no_decision_command_and_rejects_malformed_input(fields):
    with pytest.raises(ValidationError):
        ExaminerCommand(**fields)


def test_reply_must_be_consistently_committed_or_rejected():
    base = {"request_id": uuid4(), "invocation_id": uuid4(), "expires_at": datetime.now(UTC)}
    with pytest.raises(ValidationError):
        ExaminerReply(**base, status="committed")
    with pytest.raises(ValidationError):
        ExaminerReply(**base, status="rejected", result={}, error="examiner_unavailable")


def test_consumer_completes_valid_and_rejects_foreign_requests(delivery, monkeypatch):  # noqa: F811
    import filewize.agent_exchange as exchange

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
    good = Message(make_request(delivery))
    foreign = Message(make_request(delivery, tenant=uuid4()))
    not_examiner = Message(object())
    transport = Transport([good, foreign, not_examiner])
    published = consume_examiner_once(
        service(delivery), transport, workload=delivery.authority.workloads[Role.EXAMINER]
    )
    assert published is True
    assert transport.completed == [good]
    assert [m for m, _ in transport.rejected] == [foreign, not_examiner]
    assert not transport.abandoned


def test_processor_routes_and_publishes_only_on_the_examiner_queue(delivery, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    delivery.processor.authority.database.settings  # noqa: B018
    request = make_request(delivery, "decision_status")
    reply = delivery.processor.process(request, queue_role=Role.EXAMINER)
    assert isinstance(reply, ExaminerReply)
    sent = []

    class Sender:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not publish_examiner_reply(delivery.database, Sender(), queue_role=Role.HELP)
    assert delivery.processor.publish_once(Sender(), queue_role=Role.EXAMINER)
    assert [p["request_id"] for p in sent] == [str(reply.request_id)]
    assert str(EXAMINER) not in caplog.text
    assert delivery.case.claim_reference not in caplog.text


def stored_summary(d):
    from docx import Document

    with d.database.transaction() as c:
        row = c.execute("SELECT * FROM examiner_case_summaries").fetchone()
        filing = c.execute(
            "SELECT filing FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["filing"]
    document = Document(io.BytesIO(bytes(row["document"])))
    text = "\n".join(
        [p.text for p in document.paragraphs]
        + [cell.text for table in document.tables for r in table.rows for cell in r.cells]
    )
    return row, document, text, filing


def test_summary_has_four_attributed_sections_and_no_identifying_data(delivery):  # noqa: F811
    delivery.database.settings.workbench_origin = "https://examiner.example.test"
    handle(delivery, make_request(delivery, "build_package"))
    reply = handle(delivery, make_request(delivery, "build_summary"))
    assert reply.status == "committed"
    assert reply.result["sections"] == [
        "fraud_agent",
        "verification_agent",
        "examiner_assistant",
        "human_examiner",
    ]
    assert reply.result["decision_recorded"] is False
    assert reply.result["workbench_link"] == (
        f"https://examiner.example.test/#/claims/{delivery.case.case_id}"
    )
    row, document, text, filing = stored_summary(delivery)
    headings = [p.text for p in document.paragraphs if p.style.name == "Heading 1"]
    assert headings == [
        "Claim",
        "1. Fraud agent",
        "2. Verification agent",
        "3. Examiner Assistant",
        "4. Human examiner",
    ]
    assert "None recorded" in text and delivery.case.claim_reference in text
    assert row["generated_by"] == f"examiner_assistant:{EXAMINER}"
    for value in (filing.get("confirmed_information") or {}).values():
        if isinstance(value, str) and len(value) > 4:
            assert value not in text
    assert [e["actor_id"] for e in case_events(delivery, "examiner_assistant.summary_built")] == [
        EXAMINER
    ]
    with delivery.database.transaction() as c:
        state = c.execute("SELECT state FROM cases").fetchone()["state"]
        assert c.execute("SELECT count(*) n FROM examiner_package_decisions").fetchone()["n"] == 0
    assert state == delivery.case.state.value


def test_summary_assembles_the_current_package_itself_and_stores_one_document(delivery):  # noqa: F811
    reply = handle(delivery, make_request(delivery, "build_summary"))
    assert reply.status == "committed"
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_case_summaries").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM examiner_packages").fetchone()["n"] == 1


def test_summary_render_failure_fails_closed(delivery, monkeypatch):  # noqa: F811
    import filewize.examiner_summary as summary

    handle(delivery, make_request(delivery, "build_package"))

    def broken(**_):
        raise RuntimeError("renderer down")

    monkeypatch.setattr(summary, "render_docx", broken)
    reply = handle(delivery, make_request(delivery, "build_summary"))
    assert (reply.status, reply.error) == ("rejected", "examiner_summary_unavailable")
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_case_summaries").fetchone()["n"] == 0


def test_summary_replay_stores_one_document_and_audits_once(delivery):  # noqa: F811
    handle(delivery, make_request(delivery, "build_package"))
    request = make_request(delivery, "build_summary")
    first = handle(delivery, request)
    assert handle(delivery, request) == first
    with delivery.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_case_summaries").fetchone()["n"] == 1
    assert len(case_events(delivery, "examiner_assistant.summary_built")) == 1


def test_summary_is_immutable_and_refused_for_an_unassigned_examiner(delivery):  # noqa: F811
    handle(delivery, make_request(delivery, "build_package"))
    handle(delivery, make_request(delivery, "build_summary"))
    for statement in (
        "UPDATE examiner_case_summaries SET filename=filename",
        "DELETE FROM examiner_case_summaries",
    ):
        with pytest.raises(errors.Error), delivery.database.transaction() as c:
            c.execute(statement)
    with delivery.database.transaction() as c:
        c.execute(
            "INSERT INTO examiner_roster VALUES (%s,%s,true,'entra_role_assignment')",
            (OTHER_EXAMINER, datetime.now(UTC)),
        )
    other = handle(delivery, make_request(delivery, "build_summary", actor=OTHER_EXAMINER))
    assert other.error == "examiner_case_not_found"


def test_assistant_role_cannot_rewrite_summaries_or_read_document_files(delivery):  # noqa: F811
    role = f"test_examiner_assistant_{uuid4().hex[:12]}"
    with delivery.database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_assistant(connection, name, role)
    restricted = RoleDatabase(delivery.database, role)
    svc = ExaminerAssistantService(restricted)
    workload = delivery.authority.workloads[Role.EXAMINER]
    handle(delivery, make_request(delivery, "build_package"))
    reply = svc.handle(
        make_request(delivery, "build_summary"), queue_role=Role.EXAMINER, workload=workload
    )
    assert reply.status == "committed"
    for statement in (
        "UPDATE examiner_case_summaries SET filename=filename",
        "DELETE FROM examiner_case_summaries",
        "SELECT content_sha256 FROM uploaded_documents",
        "SELECT size_bytes FROM uploaded_documents",
        "UPDATE uploaded_documents SET document_type=document_type",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)


def test_assistant_role_serves_the_exchange_and_cannot_write_decisions_or_holds(delivery):  # noqa: F811
    role = f"test_examiner_assistant_{uuid4().hex[:12]}"
    with delivery.database.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_assistant(connection, name, role)
        grant_examiner_assistant(connection, name, role)
    restricted = RoleDatabase(delivery.database, role)
    svc = ExaminerAssistantService(restricted)
    workload = delivery.authority.workloads[Role.EXAMINER]
    built = svc.handle(make_request(delivery), queue_role=Role.EXAMINER, workload=workload)
    assert built.status == "committed"
    fetched = svc.handle(
        make_request(delivery, "get_package"), queue_role=Role.EXAMINER, workload=workload
    )
    assert fetched.result["package"]["package_id"] == built.result["package"]["package_id"]
    for statement in (
        "UPDATE cases SET state=state",
        "UPDATE cases SET record_version=record_version",
        "UPDATE cases SET controls=controls",
        "DELETE FROM cases",
        "INSERT INTO examiner_package_decisions SELECT * FROM examiner_package_decisions",
        "UPDATE examiner_packages SET status=status",
        "DELETE FROM examiner_packages",
        "UPDATE examiner_roster SET eligible=true",
        "UPDATE verification_results SET payload=payload",
        "INSERT INTO verification_results SELECT * FROM verification_results",
        "UPDATE agent_tasks SET status=status",
        "SELECT * FROM uploaded_documents",
        "UPDATE case_events SET code=code",
        "DELETE FROM examiner_package_audit",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)
