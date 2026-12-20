from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.cases import Cases
from filewize.colleague import ColleagueService, HiredBinding
from filewize.errors import CaseError
from filewize_agents.colleague import ColleagueRequest, Command, NoticeReceipt
from filewize_agents.contracts import Principal, Role
from test_agent_delivery import delivery as delivery
from test_agent_delivery import prepared, request, started, works


@pytest.fixture(autouse=True)
def enable_colleague_hooks(monkeypatch):
    monkeypatch.setenv("FILEWIZE_FRAUD_COLLABORATION_ENABLED", "true")


@pytest.fixture
def colleague(delivery):
    d = delivery
    binding = HiredBinding(
        d.database.settings.tenant_id,
        EXAMINER,
        uuid4(),
        d.authority.workloads[Role.FRAUD],
        datetime.now(UTC) + timedelta(hours=1),
    )
    return d, ColleagueService(d.database, binding)


def command(service, name="process", reference=None, **fields):
    return ColleagueRequest(
        message_id=uuid4(),
        invocation_id=uuid4(),
        principal=Principal(
            tenant_id=service.binding.tenant_id,
            actor_id=service.binding.manager_id,
            conversation_id="synthetic-private-conversation",
            activity_id="synthetic-command-activity",
        ),
        command=Command(name=name, reference=reference),
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
        **fields,
    )


def handle(service, message):
    return service.handle(message, queue_role=Role.FRAUD, workload=service.binding.workload_id)


def test_submission_and_command_share_work_without_fabricating_execution(colleague):
    d, service = colleague
    message = command(service, reference=d.filing.synthetic_reference)
    for _ in range(3):
        reply = handle(service, message)
        assert reply.result["status"] == "queued"
        assert reply.result["execution"] == "not_inferred"
        assert reply.result["processing_request"] == "persisted_dispatch_intent"
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM colleague_triggers").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM colleague_requests").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 0
        trigger = c.execute("SELECT * FROM colleague_triggers").fetchone()
        assert trigger["source"] == "submission"
        assert trigger["actor_id"] == d.principal.subject
        assert (
            c.execute("SELECT actor_id FROM colleague_requests").fetchone()["actor_id"] == EXAMINER
        )
        assert c.execute("SELECT count(*) n FROM colleague_status_outbox").fetchone()["n"] == 0


@pytest.fixture
def submission_colleague(monkeypatch, request):
    monkeypatch.setenv("FILEWIZE_FRAUD_SUBMISSION_NOTICES_ENABLED", "true")
    return request.getfixturevalue("colleague")


def test_submission_stages_one_fraud_card_alongside_examiner_event(submission_colleague):
    d, service = submission_colleague
    replay, created = Cases(d.database).submit(d.principal, d.filing, d.key)
    assert not created and replay.case_id == d.case.case_id
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM examiner_submission_outbox").fetchone()["n"] == 1
        rows = c.execute(
            "SELECT w.role, n.reason FROM colleague_status_outbox n "
            "JOIN agent_delivery_work w ON w.work_id=n.work_id"
        ).fetchall()
        assert rows == [{"role": "FraudScoring", "reason": "claim_submitted"}]
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 0
    data = next_notice(service)
    assert data["reference"] == d.case.claim_reference
    assert data["reason"] == "claim_submitted" and data["status"] == "queued"
    assert "FICTIONAL PERSON" not in str(data) and "TEST ADDRESS" not in str(data)
    assert handle(
        service,
        service_command(
            service,
            "notice_check",
            notice=NoticeReceipt(event_id=data["event_id"], token=data["token"]),
        ),
    ).result == {"current": True}


def test_reassigned_submission_card_cannot_send(submission_colleague):
    d, service = submission_colleague
    data = next_notice(service)
    receipt = NoticeReceipt(event_id=data["event_id"], token=data["token"])
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET examiner_id=%s,record_version=record_version+1 WHERE case_id=%s",
            (OTHER_EXAMINER, d.case.case_id),
        )
    with pytest.raises(CaseError, match="notice_lease_expired"):
        handle(service, service_command(service, "notice_check", notice=receipt))


@pytest.mark.parametrize("mismatch", ["actor", "tenant", "workload", "role", "expired_binding"])
def test_untrusted_or_unassigned_callers_have_no_command_effect(colleague, mismatch):
    d, service = colleague
    message = command(service, reference=d.filing.synthetic_reference)
    workload, role = service.binding.workload_id, Role.FRAUD
    if mismatch in {"actor", "tenant"}:
        field = "actor_id" if mismatch == "actor" else "tenant_id"
        message = message.model_copy(
            update={"principal": message.principal.model_copy(update={field: uuid4()})}
        )
    elif mismatch == "workload":
        workload = uuid4()
    elif mismatch == "role":
        role = Role.VERIFICATION
    else:
        service.binding = replace(service.binding, verified_until=datetime.now(UTC))
    with pytest.raises(CaseError, match="colleague_not_authorized"):
        service.handle(message, queue_role=role, workload=workload)
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM colleague_requests").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 0


def test_help_access_and_queue_are_case_free_and_do_not_claim_m365_grants(colleague):
    _, service = colleague
    help_message = handle(service, command(service, "help")).result["message"]
    assert "Here's how I work:" in help_message
    assert "You (the manager) always have access." in help_message
    assert "Automatic processing is off." in help_message
    access = handle(service, command(service, "access")).result
    assert access["m365_grants"] == "unverified"
    assert access["hired_event_route"] == "unverified"
    page = handle(service, command(service, "queue")).result
    assert len(page["work"]) == 1
    assert page["work"][0]["role"] == "FraudScoring"
    assert "FICTIONAL PERSON" not in str(page) and "TEST ADDRESS" not in str(page)
    assert not page["has_more"] and page["next_cursor"] is None


def test_reassignment_revokes_cached_command_and_queue_visibility(colleague):
    d, service = colleague
    message = command(service, reference=d.filing.synthetic_reference)
    handle(service, message)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET examiner_id=%s,record_version=record_version+1 WHERE case_id=%s",
            (OTHER_EXAMINER, d.case.case_id),
        )
    with pytest.raises(CaseError, match="colleague_case_not_found"):
        handle(service, message)
    assert handle(service, command(service, "queue")).result["work"] == []


def test_changed_request_id_intent_is_rejected_without_new_dispatch(colleague):
    d, service = colleague
    message = command(service, reference=d.filing.synthetic_reference)
    handle(service, message)
    changed = message.model_copy(update={"invocation_id": uuid4()})
    with pytest.raises(CaseError, match="colleague_request_reused"):
        handle(service, changed)
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM agent_dispatches").fetchone()["n"] == 0


def test_unverified_route_attempt_blocks_fraud_without_touching_verification(colleague):
    d, service = colleague
    assert service.run_once(d.processor) == "blocked"
    states = {w.role: w for w in works(d)}
    assert states["FraudScoring"].reason == "hired_route_unverified"
    assert states["Verification"].status == "queued"
    with d.database.transaction() as c:
        notices = c.execute("SELECT * FROM colleague_status_outbox").fetchall()
        assert len(notices) == 1 and notices[0]["status"] == "blocked"
        assert notices[0]["executor_id"] is None


def test_only_authenticated_begin_stages_one_actual_started_notice(colleague):
    d, _ = colleague
    _, invocation, _ = prepared(d)
    ack = d.processor.process(request(invocation), queue_role=Role.FRAUD)
    with d.database.transaction() as c:
        assert (
            c.execute(
                "SELECT count(*) n FROM colleague_status_outbox WHERE status='started'"
            ).fetchone()["n"]
            == 0
        )
    from filewize_agents.contracts import Task

    task = Task.model_validate(ack.result["task"])
    begin = request(invocation, "begin", task=task)
    d.processor.process(begin, queue_role=Role.FRAUD)
    d.processor.process(begin, queue_role=Role.FRAUD)
    with d.database.transaction() as c:
        notices = c.execute(
            "SELECT * FROM colleague_status_outbox WHERE status='started'"
        ).fetchall()
        assert len(notices) == 1
        assert notices[0]["executor_id"] == d.authority.workloads[Role.FRAUD]
        assert notices[0]["examiner_id"] == EXAMINER


def test_reconciliation_does_not_steal_active_lease_or_duplicate_work(colleague):
    d, service = colleague
    work, *_ = started(d)
    result = handle(service, command(service, "reconcile")).result
    assert result["work"][0]["status"] == "started"
    assert service.run_once(d.processor) == "idle"
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM colleague_triggers").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 1
    assert next(w for w in works(d) if w.work_id == work.work_id).status == "started"


def service_command(service, name, **fields):
    return command(service, name, **fields).model_copy(update={"principal": None})


def next_notice(service):
    for _ in range(5):
        result = handle(service, service_command(service, "notice_next")).result
        if result.get("notice"):
            return result["notice"]
    raise AssertionError("current lifecycle notice not found")


def test_notification_claim_and_acknowledgment_are_idempotent_and_case_fenced(colleague):
    d, service = colleague
    started(d)
    data = next_notice(service)
    assert data["status"] == "started" and data["mode"] == "send"
    receipt = NoticeReceipt(event_id=data["event_id"], token=data["token"])
    assert handle(service, service_command(service, "notice_check", notice=receipt)).result == {
        "current": True
    }
    acknowledgment = service_command(
        service,
        "notice_ack",
        notice=receipt.model_copy(update={"outcome": "sent", "provider_id": "provider-123"}),
    )
    handle(service, acknowledgment)
    handle(service, acknowledgment)
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM colleague_status_outbox WHERE event_id=%s", (receipt.event_id,)
        ).fetchone()
        assert row["send_state"] == "sent" and row["provider_id"] == "provider-123"
        assert row["attempts"] == 1
    assert handle(service, service_command(service, "notice_next")).result["notice"] is None


def test_worker_crash_requires_reconciliation_never_blind_resend(colleague):
    d, service = colleague
    started(d)
    original = next_notice(service)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE colleague_status_outbox SET sending_at=%s WHERE event_id=%s",
            (datetime.now(UTC) - timedelta(seconds=31), original["event_id"]),
        )
    recovered = next_notice(service)
    assert recovered["mode"] == "reconcile"
    assert recovered["token"] != original["token"]
    receipt = NoticeReceipt(event_id=recovered["event_id"], token=recovered["token"])
    with pytest.raises(CaseError, match="uncertain_retry_forbidden"):
        handle(
            service,
            service_command(
                service, "notice_ack", notice=receipt.model_copy(update={"outcome": "retry"})
            ),
        )
    with pytest.raises(CaseError, match="notice_stale"):
        handle(
            service,
            service_command(
                service,
                "notice_check",
                notice=NoticeReceipt(event_id=original["event_id"], token=original["token"]),
            ),
        )


def test_reassignment_prevents_notification_but_retains_late_delivery_evidence(colleague):
    d, service = colleague
    started(d)
    data = next_notice(service)
    receipt = NoticeReceipt(event_id=data["event_id"], token=data["token"])
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET examiner_id=%s,record_version=record_version+1 WHERE case_id=%s",
            (OTHER_EXAMINER, d.case.case_id),
        )
    with pytest.raises(CaseError, match="notice_lease_expired"):
        handle(service, service_command(service, "notice_check", notice=receipt))
    handle(
        service,
        service_command(
            service,
            "notice_ack",
            notice=receipt.model_copy(update={"outcome": "sent", "provider_id": "late-receipt"}),
        ),
    )
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM colleague_status_outbox WHERE event_id=%s", (receipt.event_id,)
        ).fetchone()
        assert row["provider_id"] == "late-receipt"


def test_hired_reconciliation_is_attributed_to_transport_not_forged_examiner(colleague):
    d, service = colleague
    handle(service, service_command(service, "reconcile"))
    with d.database.transaction() as c:
        row = c.execute("SELECT * FROM colleague_requests").fetchone()
        assert row["caller_kind"] == "hired_transport"
        assert row["actor_id"] == service.binding.workload_id
        assert row["actor_id"] != EXAMINER


def test_daily_cursor_survives_run_boundary_and_wraps_only_after_final_page(colleague):
    from filewize.cases import Cases
    from filewize.contracts import Filing

    d, service = colleague
    for number in range(2):
        Cases(d.database).submit(
            d.principal,
            Filing(
                synthetic_reference=f"SYN-RECOVERY-{number}",
                tax_year=2025,
                requested_refund_cents=0,
            ),
            uuid4(),
        )
    seen = []
    for _ in range(3):
        page = handle(service, service_command(service, "reconcile", limit=1)).result
        seen.append(page["work"][0]["work_id"])
    assert len(set(seen)) == 3 and not page["has_more"]
    wrapped = handle(service, service_command(service, "reconcile", limit=1)).result
    assert wrapped["work"][0]["work_id"] == seen[0]


EXPIRY_REASONS = {"dispatch_expired", "acknowledgment_expired", "lease_expired"}


@pytest.mark.parametrize("state", ["accepted", "started"])
@pytest.mark.parametrize("expired", [False, True])
def test_daily_recovery_never_blocks_agent_work_on_elapsed_time(colleague, state, expired):
    d, service = colleague
    work, invocation, _ = prepared(d)
    if state == "started":
        from filewize_agents.contracts import Task

        ack = d.processor.process(request(invocation), queue_role=Role.FRAUD)
        task = Task.model_validate(ack.result["task"])
        d.processor.process(request(invocation, "begin", task=task), queue_role=Role.FRAUD)
    else:
        d.processor.process(request(invocation), queue_role=Role.FRAUD)
    if expired:
        with d.database.transaction() as c:
            if state == "started":
                c.execute(
                    "UPDATE agent_delivery_work SET expires_at=%s WHERE work_id=%s",
                    (datetime.now(UTC) - timedelta(seconds=1), work.work_id),
                )
            else:
                c.execute(
                    "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
                    (datetime.now(UTC) - timedelta(seconds=1), invocation.dispatch_id),
                )
    page = handle(service, service_command(service, "reconcile")).result
    assert page["expired_blocked"] == 0
    item = next(w for w in works(d) if w.work_id == work.work_id)
    assert item.status == state and item.reason not in EXPIRY_REASONS
    assert service.run_once(d.processor) == "idle"
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 1


def test_daily_cleanup_blocks_no_work_for_elapsed_time(colleague):
    d, service = colleague
    work, *_ = started(d)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE agent_delivery_work SET expires_at=%s",
            (datetime.now(UTC) - timedelta(seconds=1),),
        )
    page = handle(service, service_command(service, "reconcile")).result
    assert page["expired_blocked"] == 0
    states = {w.role: w for w in works(d)}
    assert states["FraudScoring"].status == "started"
    assert states["FraudScoring"].reason not in EXPIRY_REASONS
    assert states["Verification"].status == "queued"
    assert states["FraudScoring"].work_id == work.work_id


def test_status_notice_is_not_suppressed_by_elapsed_time(colleague):
    d, service = colleague
    work, *_ = started(d)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE agent_delivery_work SET expires_at=%s WHERE work_id=%s",
            (datetime.now(UTC) - timedelta(seconds=1), work.work_id),
        )
    notice = next_notice(service)
    assert notice["status"] == "started" and notice["reason"] not in EXPIRY_REASONS


@pytest.mark.asyncio
async def test_durable_effect_reservations_cannot_duplicate_or_reset_uncertain_work(colleague):
    from unittest.mock import AsyncMock

    from filewize.colleague_effects import Effects

    d, service = colleague
    work = next(w for w in works(d) if w.role == "FraudScoring")
    request_id, request_digest = uuid4(), "a" * 64
    ledger = Effects(
        d.database,
        service.binding,
        work_id=work.work_id,
        case_version=d.case.record_version,
        request_id=request_id,
        request_digest=request_digest,
        kind="planner",
        authorize=AsyncMock(),
    )
    await ledger.begin(request_id, request_digest)
    await ledger.record(request_id, state="uncertain")
    with pytest.raises(CaseError, match="already_reserved"):
        await ledger.begin(request_id, request_digest)
    with pytest.raises(CaseError, match="unsafe_retry"):
        await ledger.prepare(request_id, before_etag='"old"')
    await ledger.record(request_id, state="partial", provider_id="one-task")
    with pytest.raises(CaseError, match="provider_conflict"):
        await ledger.record(request_id, state="partial", provider_id="duplicate-task")
    assert (await ledger.inspect())["provider_id"] == "one-task"


@pytest.mark.asyncio
async def test_effects_revoke_old_owner_but_retain_committed_receipt(colleague):
    from unittest.mock import AsyncMock

    from filewize.colleague_effects import Effects

    d, service = colleague
    work = next(w for w in works(d) if w.role == "FraudScoring")
    request_id, request_digest = uuid4(), "b" * 64
    ledger = Effects(
        d.database,
        service.binding,
        work_id=work.work_id,
        case_version=d.case.record_version,
        request_id=request_id,
        request_digest=request_digest,
        kind="word",
        authorize=AsyncMock(),
    )
    await ledger.begin(request_id, request_digest)
    await ledger.prepare(request_id, before_etag='"before"', after_sha256="c" * 64)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET examiner_id=%s,record_version=record_version+1 WHERE case_id=%s",
            (OTHER_EXAMINER, d.case.case_id),
        )
    with pytest.raises(CaseError, match="not_authorized"):
        await ledger.inspect()
    await ledger.record(request_id, outcome="verified", metadata={"after_etag": '"after"'})
    await ledger.record(request_id, outcome="uncertain")
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM colleague_effects WHERE request_id=%s", (request_id,)
        ).fetchone()
        assert row["state"] == "completed" and row["metadata"]["after_etag"] == '"after"'


@pytest.mark.asyncio
async def test_meeting_events_reorder_deduplicate_and_resume_crashed_transcript_read(colleague):
    from unittest.mock import AsyncMock

    from filewize.colleague_effects import Effects
    from filewize.colleague_meetings import Occurrences
    from filewize_agents.colleague_meeting_events import OccurrenceEvent

    d, service = colleague
    work = next(w for w in works(d) if w.role == "FraudScoring")
    scope = Effects(
        d.database,
        service.binding,
        work_id=work.work_id,
        case_version=d.case.record_version,
        request_id=uuid4(),
        request_digest="d" * 64,
        kind="meeting",
        authorize=AsyncMock(),
    )
    events = Occurrences(scope, admit_event=AsyncMock())
    event = OccurrenceEvent(
        event_id="synthetic-transcript-first",
        meeting_id="synthetic-meeting",
        occurrence_id="synthetic-occurrence",
        call_id=uuid4(),
        kind="transcript_ready",
        occurred_at=datetime.now(UTC),
    )
    key = await events.record(event)
    assert await events.record(event) == key
    with pytest.raises(CaseError, match="event_reused"):
        await events.record(event.model_copy(update={"kind": "ended"}))
    for kind in ("ended", "started"):
        await events.record(
            event.model_copy(update={"event_id": f"synthetic-{kind}", "kind": kind})
        )
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM colleague_meeting_occurrences WHERE occurrence_key=%s", (key,)
        ).fetchone()
        assert row["started"] and row["ended"] and row["transcript_ready"]
        assert c.execute("SELECT count(*) n FROM colleague_meeting_events").fetchone()["n"] == 3
    claim = await events.claim_transcript()
    assert claim["occurrence_key"] == key
    assert await events.claim_transcript() is None
    with d.database.transaction() as c:
        c.execute(
            "UPDATE colleague_meeting_occurrences SET lease_until=%s WHERE occurrence_key=%s",
            (datetime.now(UTC) - timedelta(seconds=1), key),
        )
    recovered = await events.claim_transcript()
    assert recovered["lease_token"] != claim["lease_token"]
    with pytest.raises(CaseError, match="lease_stale"):
        await events.transcript_result(key, claim["lease_token"], "available")
    await events.transcript_result(key, recovered["lease_token"], "available")
    assert await events.claim_transcript() is None
