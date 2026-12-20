import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from azure.core.exceptions import AzureError
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.agent_authority import AgentAuthority, AuthenticatedInvocation, reference
from filewize.agent_delivery import AgentDelivery, enqueue_work, transition
from filewize.agent_exchange import AuthorityProcessor
from filewize.api import create_app
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.contracts import DraftClaimInformation, Filing
from filewize.document_reviews import DocumentReviews
from filewize.documents import Documents
from filewize.errors import CaseError
from filewize_agents.authority_exchange import AuthorityRequest
from filewize_agents.contracts import Principal as AgentPrincipal
from filewize_agents.contracts import Role, Task, Tool
from psycopg.types.json import Jsonb
from test_agent_binding import action, charge, incomplete


@pytest.fixture
def delivery(database, principal, sample_quarantine, monkeypatch):
    return create_delivery(database, principal, sample_quarantine, monkeypatch)


@pytest.mark.parametrize("simulation", [True, False])
def test_simulation_stamps_hash_bound_admission_only_when_enabled(
    database, principal, sample_quarantine, monkeypatch, simulation
):
    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="clean_eligible",
        simulation_enabled=simulation,
        clear_admissions=False,
    )
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT a.scan_result,a.scanner_version,a.admitted,a.content_sha256,"
            "u.content_sha256 AS uploaded_sha256,a.recorded_at,a.expires_at "
            "FROM document_admissions a JOIN uploaded_documents u USING (document_id) "
            "WHERE u.case_id=%s",
            (d.case.case_id,),
        ).fetchall()
    if not simulation:
        assert rows == []
        return
    assert len(rows) == len(d.documents)
    for row in rows:
        assert row["scan_result"] == "clean" and row["admitted"] is True
        assert row["scanner_version"] == "synthetic-simulation-v1"
        assert row["content_sha256"] == row["uploaded_sha256"]
        assert row["recorded_at"] < row["expires_at"]


def test_stamped_documents_are_admitted_for_the_agent(
    database, principal, sample_quarantine, monkeypatch
):
    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="clean_eligible",
        simulation_enabled=True,
        clear_admissions=False,
    )
    work, _, identity, task, lease = started(d)
    snapshot = d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert "evidence_not_admitted" not in snapshot.gaps
    assert all(item.admitted for item in snapshot.documents)


@pytest.fixture
def fraud_scoring_delivery(database, principal, sample_quarantine, monkeypatch):
    return create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="clean_eligible",
        simulation_enabled=True,
    )


def create_delivery(
    database,
    principal,
    sample_quarantine,
    monkeypatch,
    *,
    scenario="unavailable",
    simulation_enabled=False,
    clear_admissions=True,
):
    from filewize import document_reviews
    from filewize.contracts import DocumentType

    database.settings.tenant_id = uuid4()
    database.settings.simulation_enabled = simulation_enabled
    documents = [
        Documents(database)
        .upload(principal, kind, uuid4(), b"%PDF-1.7\nsynthetic-only", "application/pdf")[0]
        .document_id
        for kind in DocumentType
    ]
    info = DraftClaimInformation(
        full_name="FICTIONAL PERSON",
        address="TEST ADDRESS",
        total_income_cents=6000000,
        state_refund_cents=55800,
        tax_year=2025,
    )
    monkeypatch.setattr(
        document_reviews,
        "analyze_documents",
        MagicMock(return_value=(info, ["fixture review warning"], {"full_name": "PA-40"})),
    )
    key = uuid4()
    review = DocumentReviews(database).analyze(principal, documents, key)
    filing = Filing(
        synthetic_reference="SYN-DELIVERY-001",
        tax_year=2025,
        requested_refund_cents=55800,
        simulation_scenario=scenario,
        documents=documents,
        review_id=review.review_id,
        information_confirmed=True,
        confirmed_information={**info.model_dump(), "date_of_birth": "1980-01-02"},
    )
    case, _ = Cases(database).submit(principal, filing, key)
    with database.transaction() as connection:
        # Tests below set admission state explicitly; drop the simulation auto-stamp.
        if clear_admissions:
            connection.execute(
                "DELETE FROM document_admissions WHERE document_id = ANY(%s)", (documents,)
            )
    workloads = {role: uuid4() for role in Role}
    authority = AgentAuthority(database, workloads=workloads, operations_owner=EXAMINER)
    return SimpleNamespace(
        database=database,
        principal=principal,
        documents=documents,
        filing=filing,
        key=key,
        case=case,
        authority=authority,
        processor=AuthorityProcessor(authority),
        owner=Principal(EXAMINER, frozenset({"Examiner"})),
        uploaded=sample_quarantine,
    )


def works(d):
    return AgentDelivery(d.database).list_for(d.owner, d.case.case_id).work


def prepared(d, role=Role.FRAUD):
    work = next(w for w in works(d) if w.role == role.value)
    invocation = d.processor.issue_for_work(work.work_id)
    with d.database.transaction() as connection:
        dispatch = connection.execute(
            "SELECT * FROM agent_dispatches WHERE dispatch_id=%s", (invocation.dispatch_id,)
        ).fetchone()
    p = AgentPrincipal.model_validate(dispatch["principal"])
    identity = AuthenticatedInvocation(
        tenant_id=d.database.settings.tenant_id,
        actor_id=p.actor_id,
        workload_id=d.authority.workloads[role],
        role=role,
        conversation_id=p.conversation_id,
        activity_id=p.activity_id,
        expires_at=dispatch["expires_at"],
    )
    return work, invocation, identity


def request(invocation, operation="resolve_dispatch", **fields):
    return AuthorityRequest(
        message_id=uuid4(),
        dispatch_id=invocation.dispatch_id,
        invocation_id=invocation.invocation_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
        operation=operation,
        **fields,
    )


def started(d, role=Role.FRAUD):
    work, invocation, identity = prepared(d, role)
    ack = d.processor.process(request(invocation), queue_role=role)
    task = Task.model_validate(ack.result["task"])
    begin = request(invocation, "begin", task=task)
    reply = d.processor.process(begin, queue_role=role)
    assert reply.status == "committed"
    return work, invocation, identity, task, reply.result["lease"]


@pytest.mark.parametrize("change", ["case_version", "assignment", "evidence", "eligibility"])
def test_cached_tool_reply_revalidates_current_inputs(fraud_scoring_delivery, change):
    d = fraud_scoring_delivery
    role = Role.VERIFICATION if change == "eligibility" else Role.FRAUD
    _, invocation, identity, task, lease = started(d, role)
    lease = UUID(lease)
    tool = Tool.DOCUMENTS if role == Role.VERIFICATION else Tool.FEATURES
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        connection.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, now + timedelta(minutes=5), task.case_id),
        )
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    operation_id = reference(task.task_id, f"tool:{tool}:None")
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(tool),
        operation_id=operation_id,
    )
    first = d.processor.process(query, queue_role=role)
    assert first.status == "committed" and first.result["state"] == "completed"
    with d.database.transaction() as connection:
        before = connection.execute(
            "SELECT t.tool_credits, c.used FROM agent_tasks t "
            "JOIN agent_chains c ON c.chain_id=t.chain_id WHERE t.task_id=%s",
            (task.task_id,),
        ).fetchone()
    assert d.processor.process(query, queue_role=role) == first
    with d.database.transaction() as connection:
        after = connection.execute(
            "SELECT t.tool_credits, c.used FROM agent_tasks t "
            "JOIN agent_chains c ON c.chain_id=t.chain_id WHERE t.task_id=%s",
            (task.task_id,),
        ).fetchone()
        assert after == before
        if change == "case_version":
            connection.execute(
                "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s",
                (task.case_id,),
            )
        elif change == "assignment":
            connection.execute(
                "UPDATE cases SET examiner_id=%s WHERE case_id=%s", (uuid4(), task.case_id)
            )
        elif change == "evidence":
            connection.execute("UPDATE document_admissions SET admitted=false")
    if change == "eligibility":
        d.database.settings.simulation_enabled = False
    with pytest.raises(CaseError):
        d.processor.process(query, queue_role=role)


def test_cached_tool_reply_does_not_repeat_missing_operation(fraud_scoring_delivery):
    d = fraud_scoring_delivery
    _, invocation, identity, task, lease = started(d)
    lease = UUID(lease)
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    operation_id = reference(task.task_id, f"tool:{Tool.FEATURES}:None")
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(Tool.FEATURES),
        operation_id=operation_id,
    )
    assert d.processor.process(query, queue_role=Role.FRAUD).status == "committed"
    with d.database.transaction() as connection:
        connection.execute("DELETE FROM agent_operations WHERE operation_id=%s", (operation_id,))
    with pytest.raises(CaseError, match="authority_operation_missing"):
        d.processor.process(query, queue_role=Role.FRAUD)
    with d.database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM agent_operations WHERE operation_id=%s", (operation_id,)
            ).fetchone()
            is None
        )


@pytest.mark.parametrize(
    "change", ["case_version", "assignment", "evidence", "review", "eligibility"]
)
def test_outbox_withholds_stale_tool_reply(fraud_scoring_delivery, change):
    d = fraud_scoring_delivery
    role = Role.VERIFICATION if change == "eligibility" else Role.FRAUD
    _, invocation, identity, task, lease = started(d, role)
    lease = UUID(lease)
    tool = Tool.DOCUMENTS if role == Role.VERIFICATION else Tool.FEATURES
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        connection.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, now + timedelta(minutes=5), task.case_id),
        )
        connection.execute("UPDATE agent_authority_replies SET published_at=%s", (now,))
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(tool),
        operation_id=reference(task.task_id, f"tool:{tool}:None"),
    )
    first = d.processor.process(query, queue_role=role)
    assert first.status == "committed" and first.result["state"] == "completed"
    with d.database.transaction() as connection:
        if change == "case_version":
            connection.execute(
                "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s",
                (task.case_id,),
            )
        elif change == "assignment":
            connection.execute(
                "UPDATE cases SET examiner_id=%s WHERE case_id=%s", (uuid4(), task.case_id)
            )
        elif change == "evidence":
            connection.execute("UPDATE document_admissions SET admitted=false")
        elif change == "review":
            connection.execute(
                "UPDATE document_reviews SET result=jsonb_set(result,"
                "'{information,total_income_cents}','7000000') WHERE review_id=%s",
                (d.filing.review_id,),
            )
    if change == "eligibility":
        d.database.settings.simulation_enabled = False
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not d.processor.publish_once(Transport(), queue_role=role)
    assert sent == []
    with d.database.transaction() as connection:
        row = connection.execute(
            "SELECT payload,replay_context,published_at,suppression_code "
            "FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["published_at"] is None
        assert row["suppression_code"] == "revalidation_failed"
        assert row["payload"] == first.model_dump(mode="json")
        assert row["replay_context"]["operation"] == "invoke"
        assert "FICTIONAL PERSON" not in json.dumps(row["replay_context"])
        if change == "evidence":
            connection.execute("UPDATE document_admissions SET admitted=true")
    if change == "evidence":
        assert d.processor.process(query, queue_role=role) == first
        assert d.processor.publish_once(Transport(), queue_role=role)
        assert sent == [first.model_dump(mode="json")]


@pytest.mark.parametrize("bad_context", [None, {"operation": "invoke", "task_hash": "invalid"}])
def test_unverifiable_outbox_reply_requires_validated_redelivery(
    fraud_scoring_delivery, bad_context
):
    d = fraud_scoring_delivery
    _, invocation, identity, task, lease = started(d)
    lease = UUID(lease)
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        connection.execute("UPDATE agent_authority_replies SET published_at=%s", (now,))
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(Tool.FEATURES),
        operation_id=reference(task.task_id, f"tool:{Tool.FEATURES}:None"),
    )
    first = d.processor.process(query, queue_role=Role.FRAUD)
    with d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_authority_replies SET replay_context=%s WHERE message_id=%s",
            (Jsonb(bad_context) if bad_context is not None else None, query.message_id),
        )
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not d.processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert not sent
    with d.database.transaction() as connection:
        row = connection.execute(
            "SELECT payload,suppression_code FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["payload"] == first.model_dump(mode="json")
        assert row["suppression_code"] == "reconciliation_required"
    assert d.processor.process(query, queue_role=Role.FRAUD) == first
    assert d.processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert sent == [first.model_dump(mode="json")]


@pytest.mark.parametrize("change", ["revoke", "admit", "review"])
def test_outbox_serializes_evidence_changes_with_send(fraud_scoring_delivery, change):
    d = fraud_scoring_delivery
    _, invocation, identity, task, lease = started(d)
    lease = UUID(lease)
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        if change != "admit":
            connection.execute(
                "INSERT INTO document_admissions "
                "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
                "FROM uploaded_documents WHERE case_id=%s",
                (now, now + timedelta(minutes=5), task.case_id),
            )
        connection.execute("UPDATE agent_authority_replies SET published_at=%s", (now,))
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(Tool.FEATURES),
        operation_id=reference(task.task_id, f"tool:{Tool.FEATURES}:None"),
    )
    first = d.processor.process(query, queue_role=Role.FRAUD)
    sending, release, revoking = Event(), Event(), Event()
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sending.set()
            assert release.wait(5)
            sent.append(payload)

    def update_admission():
        with d.database.transaction() as connection:
            revoking.set()
            if change == "revoke":
                connection.execute("UPDATE document_admissions SET admitted=false")
            elif change == "admit":
                connection.execute(
                    "INSERT INTO document_admissions "
                    "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
                    "FROM uploaded_documents WHERE case_id=%s",
                    (now, now + timedelta(minutes=5), task.case_id),
                )
            else:
                connection.execute(
                    "UPDATE document_reviews SET result=jsonb_set(result,"
                    "'{information,total_income_cents}','7000000') WHERE review_id=%s",
                    (d.filing.review_id,),
                )

    with ThreadPoolExecutor(max_workers=2) as pool:
        publication = pool.submit(d.processor.publish_once, Transport(), queue_role=Role.FRAUD)
        try:
            assert sending.wait(5)
            revocation = pool.submit(update_admission)
            assert revoking.wait(5)
            with pytest.raises(TimeoutError):
                revocation.result(timeout=0.25)
        finally:
            release.set()
        assert publication.result(timeout=5)
        revocation.result(timeout=5)
    assert sent == [first.model_dump(mode="json")]
    expected_error = (
        "agent_work_input_changed" if change == "review" else "agent_evidence_admission_changed"
    )
    with pytest.raises(CaseError, match=expected_error):
        d.processor.process(query, queue_role=Role.FRAUD)


def route(d, *, fail=False):
    sent = []

    def send(role, invocation):
        sent.append((role, invocation))
        if fail:
            raise AzureError("Sensitive response body must never become a lifecycle reason")

    return SimpleNamespace(
        send=send,
        sent=sent,
        workloads=d.authority.workloads,
        hired_instance_ids={role: uuid4() for role in Role},
    )


def test_submission_atomically_queues_two_roles_once_even_on_parallel_retry(delivery):
    d = delivery
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(
            pool.map(lambda _: Cases(d.database).submit(d.principal, d.filing, d.key), range(3))
        )
    assert all(not created for _, created in results)
    queued = works(d)
    assert {w.role for w in queued} == {"FraudScoring", "Verification"}
    assert all(w.status == "queued" and w.executor_id is None for w in queued)
    assert all(len(w.events) == 1 and w.events[0].status == "queued" for w in queued)
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) n FROM outbox").fetchone()["n"] == 1


def test_no_hired_route_blocks_explicitly_without_fake_acceptance(delivery):
    d = delivery
    assert AgentDelivery(d.database).dispatch_once(d.processor) == "blocked"
    blocked = next(w for w in works(d) if w.status == "blocked")
    assert blocked.reason == "hired_route_unverified"
    assert blocked.accepted_at is None and blocked.started_at is None
    assert blocked.executor_id is None and blocked.task_id is None


def settle_fraud(d, status):
    with d.database.transaction() as c:
        c.execute(
            "UPDATE agent_delivery_work SET status=%s WHERE case_id=%s AND role='FraudScoring'",
            (status, d.case.case_id),
        )


@pytest.mark.parametrize("terminal", ["completed", "blocked"])
def test_verification_dispatch_waits_for_fraud_to_be_terminal(delivery, terminal):
    d = delivery
    transport = route(d)
    dispatcher = AgentDelivery(d.database)
    assert dispatcher.dispatch_once(d.processor, transport) == "published"
    assert [role for role, _ in transport.sent] == ["FraudScoring"]
    for _ in range(2):
        assert dispatcher.dispatch_once(d.processor, transport) == "idle"
    assert [role for role, _ in transport.sent] == ["FraudScoring"]
    verification = next(w for w in works(d) if w.role == "Verification")
    assert verification.status == "queued" and not verification.published_at

    # A blocked Fraud run must release Verification so it can take the risk-unavailable route.
    settle_fraud(d, terminal)
    assert dispatcher.dispatch_once(d.processor, transport) == "published"
    assert [role for role, _ in transport.sent] == ["FraudScoring", "Verification"]
    for w in works(d):
        assert w.published_at and not w.accepted_at and not w.started_at
        assert w.initiating_actor_id == d.principal.subject and w.examiner_id == EXAMINER
        assert w.executor_id is None
    assert all(
        set(inv.model_dump()) == {"schema_version", "dispatch_id", "invocation_id"}
        for _, inv in transport.sent
    )


def test_fraud_that_keeps_retrying_holds_verification(delivery):
    d = delivery
    transport = route(d, fail=True)
    dispatcher = AgentDelivery(d.database)
    now = datetime.now(UTC)
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "retrying"
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "idle"
    assert {role for role, _ in transport.sent} == {"FraudScoring"}
    verification = next(w for w in works(d) if w.role == "Verification")
    assert verification.status == "queued" and verification.attempts == 0


def add_face_attempt(d, status, reasons=()):
    with d.database.transaction() as c:
        c.execute(
            "INSERT INTO face_proofing_transactions (transaction_ref,case_id,evidence_version,"
            "nonce,face_session_id,status,reasons,created_at,updated_at,expires_at) "
            "VALUES (%s,%s,1,'n',%s,%s,%s,now(),now(),now()+interval '1 hour')",
            (f"idv_{uuid4().hex}", d.case.case_id, str(uuid4()), status, Jsonb(list(reasons))),
        )


def verification_sent(d, transport):
    AgentDelivery(d.database).dispatch_once(d.processor, transport, role="Verification")
    return any(role == "Verification" for role, _ in transport.sent)


@pytest.mark.parametrize(
    ("attempts", "released"),
    [
        ([], False),
        ([("pending", ())], False),
        ([("failed", ())], False),
        ([("failed", ()), ("failed", ()), ("expired", ())], True),
        ([("failed", ("liveness_spoof_suspected",))], True),
        ([("failed", ()), ("pending", ())], False),
        ([("review_required", ())], True),
        ([("verified", ())], True),
    ],
)
def test_verification_waits_for_a_final_camera_result_when_required(
    delivery, monkeypatch, attempts, released
):
    d = delivery
    monkeypatch.setattr(d.database.settings, "verification_requires_camera", True)
    transport = route(d)
    settle_fraud(d, "completed")
    for status, reasons in attempts:
        add_face_attempt(d, status, reasons)
    assert verification_sent(d, transport) is released
    waiting = next(w for w in works(d) if w.role == "Verification")
    assert bool(waiting.published_at) is released


def test_camera_gate_is_off_by_default(delivery):
    d = delivery
    assert d.database.settings.verification_requires_camera is False
    transport = route(d)
    settle_fraud(d, "completed")
    assert verification_sent(d, transport) is True


def test_camera_gate_never_holds_fraud(delivery, monkeypatch):
    d = delivery
    monkeypatch.setattr(d.database.settings, "verification_requires_camera", True)
    transport = route(d)
    assert AgentDelivery(d.database).dispatch_once(d.processor, transport) == "published"
    assert [role for role, _ in transport.sent] == ["FraudScoring"]


def test_held_verification_stays_pending_without_a_clock(delivery, monkeypatch):
    d = delivery
    monkeypatch.setattr(d.database.settings, "verification_requires_camera", True)
    transport = route(d)
    settle_fraud(d, "completed")
    dispatcher = AgentDelivery(d.database)
    assert dispatcher.dispatch_once(d.processor, transport, role="Verification") == "idle"
    later = datetime.now(UTC) + timedelta(days=3650)
    assert dispatcher.reconcile_once(now=later, role="Verification") == "idle"
    held = dispatcher.dispatch_once(d.processor, transport, now=later, role="Verification")
    assert held == "idle"
    verification = next(w for w in works(d) if w.role == "Verification")
    assert verification.status == "queued"
    assert verification.reason in (None, "awaiting_hired_dispatch")
    assert not transport.sent


def test_new_work_and_tasks_carry_no_expiry(delivery):
    from filewize.expiry import NO_EXPIRY

    d = delivery
    work, _, identity = prepared(d)
    assert work.expires_at == NO_EXPIRY and identity.expires_at == NO_EXPIRY
    with d.database.transaction() as c:
        chain = c.execute("SELECT expires_at FROM agent_chains").fetchone()
    assert chain["expires_at"] == NO_EXPIRY


def test_failed_fact_read_fails_closed_without_poisoning_the_worker_transaction(delivery, caplog):
    """A SQL error while loading release facts (e.g. a missing grant) must not crash the worker."""
    from filewize.agent_exchange import TransactionDatabase
    from filewize.release_eligibility import ReleaseEligibilityService, ReleaseOutcome
    from filewize.release_facts import DbReleaseFactsSource
    from filewize.release_store import ReleaseStore

    d = delivery
    recoveries = []

    def unreadable(connection, case, now):
        connection.execute("SELECT 1 FROM table_the_role_cannot_read")

    with d.database.transaction() as connection:
        bound = TransactionDatabase(d.database, connection)
        store = ReleaseStore(bound)
        service = ReleaseEligibilityService(
            facts=DbReleaseFactsSource(bound, store, assessments=unreadable),
            audit=store.record_audit,
        )
        authority = object.__new__(AgentAuthority)
        authority.release_service = service
        authority._recovery = lambda c, task, code, now, source: (
            c.execute("SELECT 1"),
            recoveries.append(code),
        )
        task = SimpleNamespace(case_id=d.case.case_id, role=Role.VERIFICATION, task_id=uuid4())
        observation = authority._evaluate_hold_release(connection, task, uuid4(), datetime.now(UTC))
        audited = connection.execute(
            "SELECT outcome FROM release_eligibility_audit WHERE case_id=%s "
            "AND action='release_eligibility_unavailable'",
            (d.case.case_id,),
        ).fetchall()

    assert observation.state == "unavailable"
    assert recoveries == ["hold_release_evaluation_unavailable"]
    assert [row["outcome"] for row in audited] == [ReleaseOutcome.VERIFICATION_INCOMPLETE.value]
    assert "error_class=UndefinedTable sqlstate=42P01" in caplog.text
    assert "table_the_role_cannot_read" not in caplog.text


@pytest.mark.parametrize("uncertain", [False, True])
def test_immediate_acknowledgment_is_not_locked_or_regressed_by_send_result(delivery, uncertain):
    d = delivery
    transport = route(d)

    def send(role, invocation):
        reply = d.processor.process(request(invocation), queue_role=Role(role))
        assert reply.status == "committed"
        if uncertain:
            raise AzureError("Uncertain send after authenticated acknowledgment")

    transport.send = send
    assert AgentDelivery(d.database).dispatch_once(d.processor, transport) == "accepted"
    accepted = next(w for w in works(d) if w.status == "accepted")
    assert [e.status for e in accepted.events] == ["queued", "accepted"]
    assert accepted.attempts == 1


def test_uncertain_publication_retries_same_reference_without_duplicate_notices(delivery):
    d = delivery
    transport = route(d, fail=True)
    dispatcher = AgentDelivery(d.database)
    now = datetime.now(UTC)
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "retrying"
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "idle"
    assert (
        dispatcher.dispatch_once(d.processor, transport, now=now + timedelta(seconds=6))
        == "retrying"
    )
    first_role, first = transport.sent[0]
    assert first_role == "FraudScoring"
    assert [inv for _, inv in transport.sent] == [first, first]
    fraud = next(w for w in works(d) if w.role == "FraudScoring")
    assert len(fraud.events) == 2 and fraud.executor_id is None
    assert "Sensitive" not in fraud.model_dump_json()
    assert len(next(w for w in works(d) if w.role == "Verification").events) == 1


def test_only_authenticated_agent_ack_and_lease_advance_status(delivery):
    d = delivery
    work, invocation, identity = prepared(d)
    assert next(w for w in works(d) if w.work_id == work.work_id).status == "queued"
    ack = request(invocation)
    with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
        d.processor.process(ack, queue_role=Role.VERIFICATION)
    admitted = d.processor.process(ack, queue_role=Role.FRAUD)
    task = Task.model_validate(admitted.result["task"])
    assert task.trigger == "submission" and task.actor_id == d.principal.subject
    assert task.examiner_id == EXAMINER and task.work_id == work.work_id
    assert d.processor.process(ack, queue_role=Role.FRAUD) == admitted
    accepted = next(w for w in works(d) if w.work_id == work.work_id)
    assert accepted.status == "accepted" and not accepted.started_at
    assert accepted.executor_id == identity.workload_id
    begin = request(invocation, "begin", task=task)
    first = d.processor.process(begin, queue_role=Role.FRAUD)
    assert d.processor.process(begin, queue_role=Role.FRAUD) == first
    d.processor.process(request(invocation), queue_role=Role.FRAUD)
    active = next(w for w in works(d) if w.work_id == work.work_id)
    assert active.status == "started" and active.started_at
    assert [e.status for e in active.events] == ["queued", "accepted", "started"]


def test_authorized_input_and_queue_safe_tool_preserve_declared_provenance(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    snapshot = d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert snapshot.confirmed_information.full_name == "FICTIONAL PERSON"
    assert "1980-01-02" not in snapshot.model_dump_json()
    with d.database.transaction() as connection:
        stored = connection.execute(
            "SELECT filing FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["filing"]
    assert stored["confirmed_information"]["date_of_birth"] == "1980-01-02"
    assert snapshot.information_provenance == "taxpayer_confirmed_declaration"
    assert {item.document_id for item in snapshot.documents} == set(d.documents)
    assert snapshot.document_observations == ()
    assert "history_signals_unavailable" in snapshot.gaps
    assert "device_signals_unavailable" in snapshot.gaps
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    observation = d.authority.invoke(
        identity,
        task,
        UUID(lease),
        action(Tool.FEATURES),
        reference(task.task_id, "tool:read_features:None"),
    )
    facts = json.loads(observation.evidence[0].text)
    assert facts["declared"]["total_income_cents"] == 6000000
    assert facts["declared"]["state_refund_cents"] == 55800
    assert "FICTIONAL PERSON" not in observation.model_dump_json()
    assert "TEST ADDRESS" not in observation.model_dump_json()
    assert "fixture review warning" not in observation.model_dump_json()
    assert not observation.evidence[0].quotable
    with pytest.raises(CaseError, match="agent_work_input_changed"):
        d.authority.read_claim_input(identity, task, UUID(lease), "0" * 64)


def test_unscanned_and_wrong_hash_evidence_cannot_be_read(delivery, monkeypatch):
    from uuid import UUID

    from filewize.azure_adapters import BlobQuarantine

    d = delivery
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    read = MagicMock()
    monkeypatch.setattr(BlobQuarantine, "read_document", read)
    with pytest.raises(CaseError, match="agent_evidence_not_admitted"):
        d.authority.read_document(identity, task, UUID(lease), d.documents[0], "0" * 64)
    read.assert_not_called()
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM uploaded_documents WHERE document_id=%s", (d.documents[0],)
        ).fetchone()
        c.execute(
            "INSERT INTO document_admissions VALUES (%s,%s,'clean','test-scanner',true,%s,%s)",
            (
                d.documents[0],
                row["content_sha256"],
                datetime.now(UTC),
                datetime.now(UTC) + timedelta(minutes=1),
            ),
        )
    with pytest.raises(CaseError, match="agent_evidence_hash_mismatch"):
        d.authority.read_document(identity, task, UUID(lease), d.documents[0], "0" * 64)
    read.return_value = d.uploaded[d.documents[0]][2]
    assert (
        d.authority.read_document(
            identity, task, UUID(lease), d.documents[0], row["content_sha256"]
        )
        == read.return_value
    )
    read.return_value = b"%PDF-1.7\nchanged"
    with pytest.raises(CaseError, match="agent_evidence_hash_mismatch"):
        d.authority.read_document(
            identity, task, UUID(lease), d.documents[0], row["content_sha256"]
        )
    with d.database.transaction() as c:
        c.execute(
            "UPDATE document_admissions SET expires_at=%s WHERE document_id=%s",
            (datetime.now(UTC) - timedelta(seconds=1), d.documents[0]),
        )
    read.reset_mock()
    with pytest.raises(CaseError, match="agent_evidence_not_admitted"):
        d.authority.read_document(
            identity, task, UUID(lease), d.documents[0], row["content_sha256"]
        )
    read.assert_not_called()
    with pytest.raises(CaseError, match="document_not_found"):
        d.authority.read_document(identity, task, UUID(lease), uuid4(), row["content_sha256"])


def test_cross_role_cross_case_stale_version_and_digest_are_rejected(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    with pytest.raises(CaseError, match="agent_identity_mismatch"):
        d.authority.read_claim_input(
            replace(identity, workload_id=d.authority.workloads[Role.VERIFICATION]),
            task,
            UUID(lease),
            work.input_digest,
        )
    with pytest.raises(CaseError, match="agent_task_payload_changed"):
        d.authority.read_claim_input(
            identity, task.model_copy(update={"case_id": uuid4()}), UUID(lease), work.input_digest
        )
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s", (task.case_id,)
        )
    with pytest.raises(CaseError, match="agent_task_stale_or_revoked"):
        d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert not next(w for w in works(d) if w.work_id == work.work_id).current


@pytest.mark.parametrize(
    "change,elapsed,error",
    [
        ("identity", 6, "agent_identity_mismatch"),
        ("admission_expiry", 6, "agent_evidence_not_admitted"),
        ("admission_revocation", 1, "agent_evidence_not_admitted"),
    ],
)
def test_document_io_cannot_extend_authority_or_scanner_admission(
    delivery, monkeypatch, change, elapsed, error
):
    from uuid import UUID

    from filewize import agent_authority
    from filewize.azure_adapters import BlobQuarantine

    d = delivery
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    now = datetime.now(UTC)
    if change == "identity":
        identity = replace(identity, expires_at=now + timedelta(seconds=5))
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM uploaded_documents WHERE document_id=%s", (d.documents[0],)
        ).fetchone()
        c.execute(
            "INSERT INTO document_admissions VALUES (%s,%s,'clean','test-scanner',true,%s,%s)",
            (
                d.documents[0],
                row["content_sha256"],
                now,
                now + timedelta(seconds=5 if change == "admission_expiry" else 120),
            ),
        )

    def read(_self, _row):
        if change == "admission_revocation":
            with d.database.transaction() as c:
                c.execute(
                    "UPDATE document_admissions SET admitted=false WHERE document_id=%s",
                    (d.documents[0],),
                )
        return d.uploaded[d.documents[0]][2]

    monkeypatch.setattr(BlobQuarantine, "read_document", read)
    monkeypatch.setattr(
        agent_authority, "time", SimpleNamespace(monotonic=MagicMock(side_effect=[0, elapsed]))
    )
    with pytest.raises(CaseError, match=error):
        d.authority.read_document(
            identity, task, UUID(lease), d.documents[0], row["content_sha256"], now=now
        )


@pytest.mark.parametrize("revoke", [False, True])
def test_cached_tool_observation_cannot_outlive_current_admission(delivery, revoke):
    from uuid import UUID

    d = delivery
    _, _, identity, task, lease = started(d)
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=5)
    with d.database.transaction() as c:
        c.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, expires, task.case_id),
        )
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1), now=now)
    operation = reference(task.task_id, "tool:read_features:None")
    first = d.authority.invoke(
        identity, task, UUID(lease), action(Tool.FEATURES), operation, now=now
    )
    assert first.evidence[0].expires_at == expires
    assert "persisted_pre_submission_review_summary" in first.evidence[0].text
    assert (
        d.authority.invoke(identity, task, UUID(lease), action(Tool.FEATURES), operation, now=now)
        == first
    )
    if revoke:
        with d.database.transaction() as c:
            c.execute("UPDATE document_admissions SET admitted=false")
    with pytest.raises(CaseError, match="agent_evidence_admission_changed"):
        d.authority.invoke(
            identity,
            task,
            UUID(lease),
            action(Tool.FEATURES),
            operation,
            now=now + timedelta(seconds=2 if revoke else 6),
        )


def test_workbench_contract_is_assigned_examiner_only_and_contains_no_claim_pii(delivery):
    from fastapi.testclient import TestClient

    d = delivery
    app = create_app(d.database.settings)
    path = f"/api/v1/examiner/cases/{d.case.case_id}/agent-work"

    def authenticated_as(actor):
        return lambda: actor

    for actor, status in [
        (d.principal, 403),
        (Principal(OTHER_EXAMINER, frozenset({"Examiner"})), 404),
        (d.owner, 200),
    ]:
        app.dependency_overrides[app.state.authentication] = authenticated_as(actor)
        with TestClient(app) as client:
            response = client.get(path)
        assert response.status_code == status
        if status == 200:
            assert response.headers["Cache-Control"] == "no-store"
            body = response.json()
            assert body["schema_version"] == "1" and len(body["work"]) == 2
            assert body["dispatch_gate"] == "hired_route_unverified"
            assert "FICTIONAL PERSON" not in response.text and "TEST ADDRESS" not in response.text


def test_input_versions_create_new_work_without_reusing_old_role_keys(delivery):
    d = delivery
    old = {w.work_id for w in works(d)}
    with d.database.transaction() as c:
        row = c.execute(
            "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (d.case.case_id,)
        ).fetchone()
        row["inputs"] = {**row["inputs"], "evidence": 2}
        c.execute(
            "UPDATE cases SET inputs=%s WHERE case_id=%s", (Jsonb(row["inputs"]), row["case_id"])
        )
        enqueue_work(c, row, datetime.now(UTC) + timedelta(hours=1))
        enqueue_work(c, row, datetime.now(UTC) + timedelta(hours=1))
    all_work = works(d)
    assert len(all_work) == 4
    assert {w.work_id for w in all_work if not w.current} == old
    assert len({w.work_id for w in all_work if w.current}) == 2


def test_documents_begin_before_risk_and_fail_closed_not_fake_complete(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d, Role.VERIFICATION)
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    result = d.authority.invoke(
        identity,
        task,
        UUID(lease),
        action(Tool.DOCUMENTS),
        reference(task.task_id, "tool:read_document_completeness:None"),
    )
    assert result.state == "unavailable" and "evidence_not_admitted" in result.evidence[0].text
    state = next(w for w in works(d) if w.work_id == work.work_id)
    assert state.status == "blocked" and state.reason == "evidence_not_admitted"
    assert state.started_at and not state.completed_at
    assert next(w for w in works(d) if w.role == "FraudScoring").status == "queued"


@pytest.mark.parametrize(
    "scenario,enabled,admission,expected",
    [
        ("clean_eligible", True, "valid", "complete"),
        ("missing_document", True, "valid", "missing"),
        ("conflicting_evidence", True, "valid", "conflicting"),
        ("provider_outage", True, "valid", "unavailable"),
        ("unavailable", True, "valid", "complete"),
        ("unavailable", False, "valid", "unavailable"),
        ("clean_eligible", False, "valid", "unavailable"),
        ("unavailable", True, "expired", "unavailable"),
        ("clean_eligible", True, "missing", "unavailable"),
        ("clean_eligible", True, "expired", "unavailable"),
    ],
)
def test_synthetic_document_read_requires_current_admission(
    database, principal, sample_quarantine, monkeypatch, scenario, enabled, admission, expected
):
    from uuid import UUID

    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario=scenario,
        simulation_enabled=enabled,
    )
    now = datetime.now(UTC)
    if admission != "missing":
        with d.database.transaction() as connection:
            documents = connection.execute(
                "SELECT document_id,content_sha256 FROM uploaded_documents WHERE case_id=%s",
                (d.case.case_id,),
            ).fetchall()
            for document in documents:
                connection.execute(
                    "INSERT INTO document_admissions VALUES "
                    "(%s,%s,'clean','test-scanner',true,%s,%s)",
                    (
                        document["document_id"],
                        document["content_sha256"],
                        now - timedelta(minutes=2),
                        now + timedelta(minutes=5)
                        if admission == "valid"
                        else now - timedelta(minutes=1),
                    ),
                )
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    operation = reference(task.task_id, f"tool:{Tool.DOCUMENTS}:None")
    observation = d.authority.invoke(identity, task, lease_id, action(Tool.DOCUMENTS), operation)
    facts = json.loads(observation.evidence[0].text)
    assert facts["synthetic_document_completeness"] == expected
    assert facts["document_completeness_basis"] == (
        "admitted_metadata_only"
        if scenario == "unavailable" and enabled
        else "mock_scenario_and_admitted_metadata_only"
    )
    assert observation.state == ("completed" if expected == "complete" else "unavailable")
    assert observation.risk is None and observation.verification is None
    assert "FICTIONAL PERSON" not in observation.model_dump_json()
    if expected == "complete":
        assert d.authority.invoke(identity, task, lease_id, action(Tool.DOCUMENTS), operation) == (
            observation
        )
        with d.database.transaction() as connection:
            connection.execute(
                "UPDATE document_admissions SET admitted=false WHERE document_id=%s",
                (documents[0]["document_id"],),
            )
        with pytest.raises(CaseError, match="agent_evidence_admission_changed"):
            d.authority.invoke(identity, task, lease_id, action(Tool.DOCUMENTS), operation)


def test_portal_style_claim_without_uploaded_pa40_is_complete(
    database, principal, sample_quarantine, monkeypatch
):
    from uuid import UUID

    from filewize.agent_delivery import input_digest

    d = create_delivery(
        database, principal, sample_quarantine, monkeypatch, simulation_enabled=True
    )
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        pa40 = connection.execute(
            "SELECT document_id FROM uploaded_documents WHERE case_id=%s AND document_type='pa40'",
            (d.case.case_id,),
        ).fetchone()["document_id"]
        connection.execute(
            "UPDATE document_reviews SET document_ids=array_remove(document_ids,%s) "
            "WHERE review_id=%s",
            (pa40, d.filing.review_id),
        )
        connection.execute("DELETE FROM uploaded_documents WHERE document_id=%s", (pa40,))
        for document in connection.execute(
            "SELECT document_id,content_sha256 FROM uploaded_documents WHERE case_id=%s",
            (d.case.case_id,),
        ).fetchall():
            connection.execute(
                "INSERT INTO document_admissions VALUES (%s,%s,'clean','test-scanner',true,%s,%s)",
                (
                    document["document_id"],
                    document["content_sha256"],
                    now - timedelta(minutes=2),
                    now + timedelta(minutes=5),
                ),
            )
        case_row = connection.execute(
            "SELECT * FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()
        connection.execute(
            "UPDATE agent_delivery_work SET input_digest=%s WHERE case_id=%s",
            (input_digest(connection, case_row), d.case.case_id),
        )
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    operation = reference(task.task_id, f"tool:{Tool.DOCUMENTS}:None")
    observation = d.authority.invoke(identity, task, lease_id, action(Tool.DOCUMENTS), operation)
    facts = json.loads(observation.evidence[0].text)
    assert facts["synthetic_document_completeness"] == "complete"
    assert observation.state == "completed"


def test_incomplete_report_is_not_labeled_assessment_completed(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    d.authority.invoke(
        identity,
        task,
        UUID(lease),
        action(Tool.FEATURES),
        reference(task.task_id, "tool:read_features:None"),
    )
    completion = incomplete(task)
    d.authority.commit(identity, task, UUID(lease), completion)
    d.authority.commit(identity, task, UUID(lease), completion)
    current = next(w for w in works(d) if w.work_id == work.work_id)
    assert current.status == "blocked" and current.reason == "incomplete_report_recorded"
    assert current.completed_at is None


def test_submission_and_queue_failure_roll_back_together(database, principal, monkeypatch):
    from filewize import agent_delivery

    original = agent_delivery.enqueue_work

    def fail_after_queue(connection, case, expires_at):
        original(connection, case, expires_at)
        raise CaseError("test_queue_failure")

    monkeypatch.setattr(agent_delivery, "enqueue_work", fail_after_queue)
    filing = Filing(synthetic_reference="SYN-ROLLBACK", tax_year=2025, requested_refund_cents=55800)
    with pytest.raises(CaseError, match="test_queue_failure"):
        Cases(database).submit(principal, filing, uuid4())
    with database.transaction() as c:
        for table in ("cases", "outbox", "agent_delivery_work", "agent_delivery_events"):
            assert c.execute(f"SELECT count(*) n FROM {table}").fetchone()["n"] == 0


def test_attempts_are_bounded_and_missing_hired_binding_never_sends(delivery):
    d = delivery
    transport = route(d, fail=True)
    dispatcher = AgentDelivery(d.database)
    now = datetime.now(UTC)
    for seconds in (0, 6, 17):
        at = now + timedelta(seconds=seconds)
        assert dispatcher.dispatch_once(d.processor, transport, now=at) == "retrying"
        assert dispatcher.dispatch_once(d.processor, transport, now=at) == "idle"
    fraud_end = now + timedelta(seconds=40)
    assert dispatcher.dispatch_once(d.processor, transport, now=fraud_end) == "blocked"
    # Exhausted Fraud work is terminal, so it releases Verification for its own bounded attempts.
    for seconds in (0, 6, 17):
        at = fraud_end + timedelta(seconds=seconds)
        assert dispatcher.dispatch_once(d.processor, transport, now=at) == "retrying"
    assert (
        dispatcher.dispatch_once(d.processor, transport, now=fraud_end + timedelta(seconds=40))
        == "blocked"
    )
    assert len(transport.sent) == 6
    assert all(w.reason == "dispatch_attempts_exhausted" and not w.accepted_at for w in works(d))


def test_wrong_hired_route_binding_blocks_without_issuing_task(delivery):
    d = delivery
    transport = route(d)
    transport.hired_instance_ids = {}
    assert AgentDelivery(d.database).dispatch_once(d.processor, transport) == "blocked"
    assert not transport.sent
    with d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 0


def test_hosted_instance_mode_sends_only_with_matching_workloads(delivery):
    d = delivery
    transport = route(d)
    transport.hired_instance_ids = {}
    transport.mode = "hosted_instance"
    dispatcher = AgentDelivery(d.database)
    assert dispatcher.dispatch_once(d.processor, transport) == "published"
    assert len(transport.sent) == 1

    mismatched = route(d)
    mismatched.hired_instance_ids = {}
    mismatched.mode = "hosted_instance"
    mismatched.workloads = {role: uuid4() for role in Role}
    assert dispatcher.dispatch_once(d.processor, mismatched) == "idle"
    settle_fraud(d, "completed")
    assert dispatcher.dispatch_once(d.processor, mismatched) == "blocked"
    assert not mismatched.sent
    assert any(w.reason == "hired_route_unverified" for w in works(d) if w.status == "blocked")


def test_dispatch_cycle_sends_each_role_once_and_retries_same_reference(delivery):
    from filewize.cloud.agent_dispatcher import dispatch_cycle

    d = delivery
    transport = route(d, fail=True)
    transport.mode = "hosted_instance"
    delivery_api = AgentDelivery(d.database)
    now = datetime.now(UTC)
    roles = [Role.FRAUD, Role.VERIFICATION]
    assert dispatch_cycle(delivery_api, d.processor, transport, roles, now=now) == {
        "FraudScoring": "retrying",
        "Verification": "idle",
    }
    assert dispatch_cycle(delivery_api, d.processor, transport, roles, now=now) == {
        "FraudScoring": "idle",
        "Verification": "idle",
    }
    transport.send = lambda role, invocation: transport.sent.append((role, invocation))
    later = now + timedelta(seconds=6)
    assert dispatch_cycle(delivery_api, d.processor, transport, roles, now=later) == {
        "FraudScoring": "published",
        "Verification": "idle",
    }
    assert transport.sent[0] == transport.sent[1]
    settle_fraud(d, "completed")
    assert dispatch_cycle(delivery_api, d.processor, transport, roles, now=later) == {
        "FraudScoring": "idle",
        "Verification": "published",
    }
    assert [role for role, _ in transport.sent] == ["FraudScoring", "FraudScoring", "Verification"]


def test_stale_dispatch_never_resends_and_does_not_fake_acceptance(delivery):
    d = delivery
    transport = route(d)
    dispatcher = AgentDelivery(d.database)
    now = datetime.now(UTC)
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "published"
    assert dispatcher.dispatch_once(d.processor, transport, now=now) == "idle"
    published = next(w for w in works(d) if w.role == "FraudScoring")
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s", (d.case.case_id,)
        )
    with pytest.raises(CaseError, match="agent_task_stale_or_revoked"):
        d.processor.issue_for_work(published.work_id)
    dispatcher.dispatch_once(d.processor, transport, now=now + timedelta(days=30))
    dispatcher.reconcile_once(now=now + timedelta(days=30))
    blocked = next(w for w in works(d) if w.role == "FraudScoring")
    assert blocked.status == "blocked" and blocked.reason == "stale_inputs"
    assert blocked.accepted_at is None and len(transport.sent) == 1


def test_elapsed_time_never_blocks_started_work(delivery):
    d = delivery
    work, _, _, _, _ = started(d)
    dispatcher = AgentDelivery(d.database)
    assert dispatcher.reconcile_once(now=datetime.now(UTC) + timedelta(minutes=10)) == "idle"
    assert dispatcher.reconcile_once(now=datetime.now(UTC) + timedelta(days=3650)) == "idle"
    current = next(w for w in works(d) if w.work_id == work.work_id)
    assert current.status == "started" and current.reason != "dispatch_expired"
    assert [e.status for e in current.events] == ["queued", "accepted", "started"]


def test_started_task_cannot_be_begun_twice(delivery):
    d = delivery
    _, _, identity, task, _ = started(d)
    with pytest.raises(CaseError, match="agent_task_busy"):
        d.authority.begin(identity, task, identity.activity_id)


def test_failed_run_ends_started_work_and_clears_the_owner_marker(delivery):
    d = delivery
    transport = route(d)

    def send(role, invocation):
        reply = d.processor.process(request(invocation), queue_role=Role(role))
        task = Task.model_validate(reply.result["task"])
        d.processor.process(request(invocation, "begin", task=task), queue_role=Role(role))
        d.processor.process(request(invocation), queue_role=Role(role))
        raise AzureError("Foundry run failed")

    transport.send = send
    assert AgentDelivery(d.database).dispatch_once(d.processor, transport) == "blocked"
    failed = next(w for w in works(d) if w.status == "blocked")
    assert failed.reason == "provider_unavailable" and failed.started_at is not None
    assert "Foundry" not in failed.model_dump_json()
    with d.database.transaction() as connection:
        status = connection.execute(
            "SELECT status FROM agent_tasks WHERE task_id=%s", (failed.task_id,)
        ).fetchone()["status"]
    assert status == "revoked"


def test_acknowledgment_without_start_stays_accepted_without_a_clock(delivery):
    d = delivery
    work, invocation, identity = prepared(d)
    d.processor.process(request(invocation), queue_role=Role.FRAUD)
    assert (
        AgentDelivery(d.database).reconcile_once(now=datetime.now(UTC) + timedelta(days=3650))
        == "idle"
    )
    pending = next(w for w in works(d) if w.work_id == work.work_id)
    assert pending.status == "accepted" and pending.accepted_at is not None
    assert pending.started_at is None


def test_system_transport_cannot_regress_authenticated_start(delivery):
    d = delivery
    work, _, _, _, _ = started(d)
    with pytest.raises(CaseError, match="agent_work_already_accepted"):
        with d.database.transaction() as c:
            row = c.execute(
                "SELECT * FROM agent_delivery_work WHERE work_id=%s", (work.work_id,)
            ).fetchone()
            transition(c, row, "retrying", "transport_unavailable", datetime.now(UTC))
    assert next(w for w in works(d) if w.work_id == work.work_id).status == "started"


def test_completed_requires_actual_assessment_prerequisites(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    completion = incomplete(task)
    with pytest.raises(CaseError, match="agent_completion_prerequisites_missing"):
        d.authority.commit(
            identity,
            task,
            UUID(lease),
            completion.model_copy(
                update={
                    "report": completion.report.model_copy(update={"status": "completed"}),
                    "gaps": (),
                    "handoffs": (),
                }
            ),
        )
    current = next(w for w in works(d) if w.work_id == work.work_id)
    assert current.completed_at is None and current.status == "started"


def test_manual_task_cannot_be_silently_adopted_as_submission(delivery):
    d = delivery
    with d.database.transaction() as c:
        c.execute("UPDATE cases SET state='Assessing' WHERE case_id=%s", (d.case.case_id,))
    manual = d.processor.issue_for_examiner(
        d.owner, d.case.case_id, Role.FRAUD, d.case.record_version, uuid4()
    )
    with pytest.raises(CaseError, match="agent_task_context_conflict"):
        prepared(d)
    with d.database.transaction() as c:
        assert (
            c.execute(
                "SELECT count(*) n FROM agent_dispatches WHERE dispatch_id=%s",
                (manual.dispatch_id,),
            ).fetchone()["n"]
            == 1
        )
    assert all(w.status == "queued" and w.task_id is None for w in works(d))


def test_parallel_dispatchers_publish_distinct_roles_without_waiting(delivery):
    d = delivery
    transport = route(d)
    dispatcher = AgentDelivery(d.database)
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(
            pool.map(lambda _: dispatcher.dispatch_once(d.processor, transport), range(2))
        )
    assert result.count("published") == 1
    assert {r for r, _ in transport.sent} == {"FraudScoring"}
    settle_fraud(d, "completed")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: dispatcher.dispatch_once(d.processor, transport), range(2)))
    assert {r for r, _ in transport.sent} == {"FraudScoring", "Verification"}
    assert len(transport.sent) == 2


def test_retained_review_is_separate_from_declaration_and_requires_admitted_evidence(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    snapshot = d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert snapshot.retained_review_summary is None
    assert "retained_review_not_admitted" in snapshot.gaps
    with d.database.transaction() as c:
        rows = c.execute(
            "SELECT * FROM uploaded_documents WHERE case_id=%s", (d.case.case_id,)
        ).fetchall()
        for row in rows:
            c.execute(
                "INSERT INTO document_admissions VALUES (%s,%s,'clean','test-scanner',true,%s,%s)",
                (
                    row["document_id"],
                    row["content_sha256"],
                    datetime.now(UTC),
                    datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
    snapshot = d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    summary = snapshot.retained_review_summary
    assert summary.information.full_name == "FICTIONAL PERSON"
    assert summary.provenance == "persisted_pre_submission_review_summary"
    assert summary.field_confidences is None and summary.provider_version is None
    assert summary.observed_at is None and summary.page_citations is None
    assert summary.warning_count == 1
    assert snapshot.document_observations == ()
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    result = d.authority.invoke(
        identity,
        task,
        UUID(lease),
        action(Tool.FEATURES),
        reference(task.task_id, "tool:read_features:None"),
    )
    facts = json.loads(result.evidence[0].text)
    assert facts["retained_extraction"]["total_income_cents"] == 6000000
    assert facts["retained_extraction"]["provenance"] != facts["declared"]["provenance"]
    assert "FICTIONAL PERSON" not in result.model_dump_json()
    assert "fixture review warning" not in result.model_dump_json()


@pytest.mark.parametrize("source_change", ["revoked", "missing", "eligibility"])
def test_synthetic_model_score_runs_through_protected_authority(
    fraud_scoring_delivery, source_change
):
    from uuid import UUID

    from filewize.fraud_scoring import FEATURE_SCHEMA_VERSION, MODEL_FEATURES
    from filewize_agents.contracts import Observation

    d = fraud_scoring_delivery

    class Scorer:
        def __init__(self):
            self.calls = []

        def score(self, features):
            self.calls.append((features,))
            return 0.42

    scorer = d.authority.fraud_scorer = Scorer()
    _, invocation, identity, task, lease = started(d)
    lease_id = UUID(lease)
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        stored_case = connection.execute(
            "SELECT controls,filing FROM cases WHERE case_id=%s", (task.case_id,)
        ).fetchone()
        connection.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, now + timedelta(minutes=5), task.case_id),
        )
    assert stored_case["controls"]["simulation_enabled"] is True
    assert stored_case["filing"]["simulation_scenario"] == "clean_eligible"
    assert stored_case["filing"]["confirmed_information"]["total_income_cents"] == 6_000_000

    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    feature_operation = reference(task.task_id, f"tool:{Tool.FEATURES}:None")
    features = d.authority.invoke(
        identity, task, lease_id, action(Tool.FEATURES), feature_operation
    )
    assert features.state == "completed"
    with d.database.transaction() as connection:
        connection.execute("UPDATE agent_authority_replies SET published_at=%s", (now,))

    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    score_operation = reference(task.task_id, f"tool:{Tool.SCORE}:None")
    score_request = request(
        invocation,
        "invoke",
        task=task,
        lease=lease_id,
        action=action(Tool.SCORE),
        operation_id=score_operation,
    )
    reply = d.processor.process(score_request, queue_role=Role.FRAUD)
    assert reply.status == "committed"
    observation = Observation.model_validate(reply.result)
    assert scorer.calls, observation.model_dump_json()
    assert observation.risk is not None
    assert observation.risk.source == "ml_model"
    assert observation.risk.feature_schema_version == FEATURE_SCHEMA_VERSION
    assert observation.risk.score == 0.42
    assert observation.risk.model_version == "fraud-scoring-synthetic-automl-v1"
    assert observation.risk.source_references == (features.evidence[0].reference,)
    assert "review_threshold_exceeded" in observation.risk.reason_codes
    assert len(scorer.calls) == 1
    assert tuple(scorer.calls[0][0]) == MODEL_FEATURES

    retry = d.authority.invoke(identity, task, lease_id, action(Tool.SCORE), score_operation)
    assert retry == observation and len(scorer.calls) == 1
    with d.database.transaction() as connection:
        if source_change == "revoked":
            connection.execute("UPDATE document_admissions SET admitted=false")
        elif source_change == "missing":
            connection.execute(
                "DELETE FROM agent_operations WHERE operation_id=%s", (feature_operation,)
            )
        else:
            connection.execute(
                "UPDATE cases SET controls=jsonb_set(controls,'{simulation_enabled}','false') "
                "WHERE case_id=%s",
                (task.case_id,),
            )
    expected_error = (
        "agent_provider_not_admitted"
        if source_change == "eligibility"
        else "agent_evidence_admission_changed"
    )
    with pytest.raises(CaseError, match=expected_error):
        d.processor.process(score_request, queue_role=Role.FRAUD)
    with pytest.raises(CaseError, match=expected_error):
        d.authority.invoke(identity, task, lease_id, action(Tool.SCORE), score_operation)
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not d.processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert not sent
    assert len(scorer.calls) == 1


@pytest.mark.parametrize("persona", [None, "established_clean", "suspicious_takeover"])
def test_unscripted_claim_is_scored_from_stored_signals_or_fails_closed(
    database, principal, sample_quarantine, monkeypatch, persona
):
    from uuid import UUID

    from filewize.fraud_scoring import MODEL_FEATURES
    from filewize.synthetic_signals import seed_profiles
    from filewize_agents.contracts import Observation

    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=True,
    )

    class Scorer:
        def __init__(self):
            self.calls = []

        def score(self, features):
            self.calls.append(dict(features))
            return 0.42

    scorer = d.authority.fraud_scorer = Scorer()
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        taxpayer_id = connection.execute(
            "SELECT taxpayer_id FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["taxpayer_id"]
        if persona:
            seed_profiles(connection, [taxpayer_id], now - timedelta(days=1), persona)
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)
    with d.database.transaction() as connection:
        connection.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, now + timedelta(minutes=5), task.case_id),
        )

    for tool in (Tool.FEATURES, Tool.SCORE):
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        observed = d.authority.invoke(
            identity, task, lease_id, action(tool), reference(task.task_id, f"tool:{tool}:None")
        )
    observation = Observation.model_validate(observed)
    if persona is None:
        assert observation.state == "unavailable" and observation.risk is None
        assert not scorer.calls
        return
    assert observation.state == "completed"
    assert observation.risk.reason_codes[0] == "synthetic_signal_inputs"
    assert tuple(scorer.calls[0]) == MODEL_FEATURES
    assert persona not in observation.model_dump_json()


@pytest.mark.parametrize("persona", [None, "established_clean", "suspicious_takeover"])
def test_signal_read_tools_return_label_free_evidence_or_fail_closed(
    database, principal, sample_quarantine, monkeypatch, persona
):
    from uuid import UUID

    from filewize.synthetic_signals import seed_profiles
    from filewize_agents.contracts import Observation

    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=True,
    )
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        taxpayer_id = connection.execute(
            "SELECT taxpayer_id FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["taxpayer_id"]
        if persona:
            seed_profiles(connection, [taxpayer_id], now - timedelta(days=1), persona)
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)
    signal_tools = (Tool.FILING_SIGNALS, Tool.DEVICE_SIGNALS, Tool.HISTORY_SIGNALS)

    texts = set()
    for tool in signal_tools:
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        operation = reference(task.task_id, f"tool:{tool}:None")
        observation = Observation.model_validate(
            d.authority.invoke(identity, task, lease_id, action(tool), operation)
        )
        if persona is None:
            assert observation.state == "unavailable" and not observation.evidence
            break
        assert observation.state == "completed" and observation.tool == tool
        (item,) = observation.evidence
        assert item.kind == "features" and item.audience == "internal" and not item.quotable
        assert persona not in item.text and "device_ref" not in item.text
        assert d.authority.invoke(identity, task, lease_id, action(tool), operation) == observation
        texts.add(item.text)
    if persona:
        assert len(texts) == 3


def test_signal_read_tools_are_fraud_only_and_require_simulation(
    database, principal, sample_quarantine, monkeypatch
):
    from uuid import UUID

    from filewize_agents.roles import CONFIGS

    assert all(
        tool not in CONFIGS[role].tools
        for role in (Role.VERIFICATION, Role.EXAMINER, Role.HELP)
        for tool in (Tool.FILING_SIGNALS, Tool.DEVICE_SIGNALS, Tool.HISTORY_SIGNALS)
    )
    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=False,
    )
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    observed = d.authority.invoke(
        identity,
        task,
        lease_id,
        action(Tool.DEVICE_SIGNALS),
        reference(task.task_id, f"tool:{Tool.DEVICE_SIGNALS}:None"),
    )
    assert observed.state == "unavailable" and not observed.evidence


@pytest.mark.parametrize("score,near", [(0.33, True), (0.29, True), (0.9, False), (0.1, False)])
def test_scores_near_threshold_carry_advisory_reason_code(
    database, principal, sample_quarantine, monkeypatch, score, near
):
    from filewize.synthetic_signals import seed_profiles
    from filewize_agents.contracts import Observation

    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="unavailable",
        simulation_enabled=True,
    )

    class Scorer:
        def score(self, features):
            return score

    d.authority.fraud_scorer = Scorer()
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        taxpayer_id = connection.execute(
            "SELECT taxpayer_id FROM cases WHERE case_id=%s", (d.case.case_id,)
        ).fetchone()["taxpayer_id"]
        seed_profiles(connection, [taxpayer_id], now - timedelta(days=1), "established_clean")
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)
    with d.database.transaction() as connection:
        connection.execute(
            "INSERT INTO document_admissions "
            "SELECT document_id,content_sha256,'clean','test-scanner',true,%s,%s "
            "FROM uploaded_documents WHERE case_id=%s",
            (now, now + timedelta(minutes=5), task.case_id),
        )
    for tool in (Tool.FEATURES, Tool.SCORE):
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        observed = d.authority.invoke(
            identity, task, lease_id, action(tool), reference(task.task_id, f"tool:{tool}:None")
        )
    risk = Observation.model_validate(observed).risk
    assert ("near_review_threshold" in risk.reason_codes) is near


def complete_synthetic_fraud(d):
    from uuid import UUID

    from filewize.fraud_scoring import validate_feature_vector

    class FakeScorer:
        def score(self, features):
            validate_feature_vector(features)
            return 0.42

    d.authority.fraud_scorer = FakeScorer()
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)
    for tool in (Tool.FEATURES, Tool.SCORE):
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        observed = d.authority.invoke(
            identity, task, lease_id, action(tool), reference(task.task_id, f"tool:{tool}:None")
        )
    base = incomplete(task)
    handoffs = tuple(
        base.handoffs[0].model_copy(
            update={
                "target": target,
                "action": action_name,
                "handoff_id": reference(task.task_id, f"handoff:{target}:{action_name}"),
            }
        )
        for target, action_name in [
            ("Verification", "risk_ready"),
            ("case-workflow", "assessment_ready"),
        ]
    )
    completion = base.model_copy(
        update={
            "report": base.report.model_copy(
                update={"status": "completed", "reason": "assessment_recorded"}
            ),
            "gaps": (),
            "risk": observed.risk,
            "handoffs": handoffs,
        }
    )
    d.authority.commit(identity, task, lease_id, completion)
    return task, observed.risk


def test_outbox_withholds_unavailable_risk_after_handoff_arrives(fraud_scoring_delivery):
    d = fraud_scoring_delivery
    _, invocation, identity, task, lease = started(d, Role.VERIFICATION)
    settle_fraud(d, "blocked")
    lease = UUID(lease)
    with d.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_authority_replies SET published_at=%s", (datetime.now(UTC),)
        )
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease,
        action=action(Tool.RISK),
        operation_id=reference(task.task_id, f"tool:{Tool.RISK}:None"),
    )
    reply = d.processor.process(query, queue_role=Role.VERIFICATION)
    assert reply.result["state"] == "unavailable"
    settle_fraud(d, "queued")
    complete_synthetic_fraud(d)
    with pytest.raises(CaseError, match="risk_handoff_binding_invalid"):
        d.processor.process(query, queue_role=Role.VERIFICATION)
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not d.processor.publish_once(Transport(), queue_role=Role.VERIFICATION)
    assert not sent
    with d.database.transaction() as connection:
        row = connection.execute(
            "SELECT suppression_code FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["suppression_code"] == "revalidation_failed"


@pytest.mark.parametrize(
    "change",
    ["none", "completion", "handoff", "evidence", "expired", "cross_case", "work_id", "score"],
)
def test_verification_reads_only_current_committed_fraud_handoff(fraud_scoring_delivery, change):
    from uuid import UUID

    from filewize_agents.contracts import Observation

    d = fraud_scoring_delivery
    fraud_task, risk = complete_synthetic_fraud(d)
    _, invocation, identity, task, lease = started(d, Role.VERIFICATION)
    if change != "none":
        with d.database.transaction() as connection:
            if change == "completion":
                connection.execute(
                    "UPDATE agent_completions SET canonical_hash='changed' WHERE task_id=%s",
                    (fraud_task.task_id,),
                )
            elif change == "handoff":
                connection.execute(
                    "DELETE FROM agent_handoffs WHERE handoff_id=%s",
                    (reference(fraud_task.task_id, "handoff:Verification:risk_ready"),),
                )
            elif change == "evidence":
                connection.execute(
                    "UPDATE agent_operations SET observation=jsonb_set("
                    "observation,'{evidence,0,text}',to_jsonb('changed'::text)) "
                    "WHERE operation_id=%s",
                    (reference(fraud_task.task_id, f"tool:{Tool.FEATURES}:None"),),
                )
            elif change == "expired":
                connection.execute(
                    "UPDATE agent_operations SET observation=jsonb_set("
                    "observation,'{evidence,0,expires_at}',to_jsonb(%s::text)) "
                    "WHERE operation_id=%s",
                    (
                        (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                        reference(fraud_task.task_id, f"tool:{Tool.FEATURES}:None"),
                    ),
                )
            elif change in {"cross_case", "work_id"}:
                field = "case_id" if change == "cross_case" else "work_id"
                connection.execute(
                    "UPDATE agent_tasks SET payload=jsonb_set(payload,ARRAY[%s]::text[],"
                    "to_jsonb(%s::text)) WHERE task_id=%s",
                    (field, str(uuid4()), fraud_task.task_id),
                )
            else:
                connection.execute(
                    "UPDATE agent_operations SET observation=jsonb_set("
                    "observation,'{risk,score}','0.99') WHERE operation_id=%s",
                    (reference(fraud_task.task_id, f"tool:{Tool.SCORE}:None"),),
                )
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    operation = reference(task.task_id, f"tool:{Tool.RISK}:None")
    if change == "none":
        reply = d.processor.process(
            request(
                invocation,
                "invoke",
                task=task,
                lease=lease_id,
                action=action(Tool.RISK),
                operation_id=operation,
            ),
            queue_role=Role.VERIFICATION,
        )
        assert reply.status == "committed"
        observation = Observation.model_validate(reply.result)
        assert observation.state == "completed" and observation.risk == risk
        assert tuple(item.reference for item in observation.evidence) == risk.source_references
        assert d.authority.invoke(identity, task, lease_id, action(Tool.RISK), operation) == (
            observation
        )
        with d.database.transaction() as connection:
            connection.execute(
                "UPDATE agent_completions SET canonical_hash='changed' WHERE task_id=%s",
                (fraud_task.task_id,),
            )
        with pytest.raises(CaseError, match="agent_completion_integrity_mismatch"):
            d.authority.invoke(identity, task, lease_id, action(Tool.RISK), operation)
    else:
        with pytest.raises(
            CaseError,
            match="risk_handoff_binding_invalid|agent_.*_invalid|"
            "agent_completion_integrity_mismatch",
        ):
            d.authority.invoke(identity, task, lease_id, action(Tool.RISK), operation)


def verification_work(d):
    return next(w for w in works(d) if w.role == "Verification")


def test_risk_handoff_survives_the_workflows_assessing_version_bump(fraud_scoring_delivery):
    from uuid import UUID

    from filewize_agents.contracts import Observation

    d = fraud_scoring_delivery
    fraud_task, risk = complete_synthetic_fraud(d)
    assert fraud_task.record_version == 1
    _workflow_step(d, fraud_task.case_id)
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    assert task.record_version == 2
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    observation = Observation.model_validate(
        d.authority.invoke(
            identity,
            task,
            lease_id,
            action(Tool.RISK),
            reference(task.task_id, f"tool:{Tool.RISK}:None"),
        )
    )
    assert observation.state == "completed" and observation.risk == risk
    assert {item.record_version for item in observation.evidence} == {task.record_version}


def test_risk_handoff_is_pending_and_retryable_while_fraud_is_not_terminal(fraud_scoring_delivery):
    from uuid import UUID

    d = fraud_scoring_delivery
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    operation = reference(task.task_id, f"tool:{Tool.RISK}:None")
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    for _ in range(2):
        pending = d.authority.invoke(identity, task, lease_id, action(Tool.RISK), operation)
        assert pending.state == "pending"
        assert pending.risk is None and not pending.evidence
    # A pending read is not a failure: the work stays started, only the examiner notice is recorded.
    assert verification_work(d).status == "started"
    with d.database.transaction() as connection:
        reasons = {
            r["reason"]
            for r in connection.execute(
                "SELECT reason FROM agent_recovery_tasks WHERE task_id=%s", (task.task_id,)
            ).fetchall()
        }
    assert reasons == {"risk_handoff_pending"}

    # The single reserved credit was not spent, so the retry after Fraud commits succeeds.
    _, risk = complete_synthetic_fraud(d)
    ready = d.authority.invoke(identity, task, lease_id, action(Tool.RISK), operation)
    assert ready.state == "completed" and ready.risk == risk
    assert verification_work(d).status == "started"


def test_risk_handoff_stays_pending_replay_until_fraud_commits(fraud_scoring_delivery):
    from uuid import UUID

    d = fraud_scoring_delivery
    _, invocation, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    query = request(
        invocation,
        "invoke",
        task=task,
        lease=lease_id,
        action=action(Tool.RISK),
        operation_id=reference(task.task_id, f"tool:{Tool.RISK}:None"),
    )
    assert d.processor.process(query, queue_role=Role.VERIFICATION).result["state"] == "pending"
    assert d.processor.process(query, queue_role=Role.VERIFICATION).result["state"] == "pending"
    assert verification_work(d).status == "started"


def test_verification_without_fraud_handoff_remains_unavailable(fraud_scoring_delivery):
    from uuid import UUID

    d = fraud_scoring_delivery
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    settle_fraud(d, "blocked")
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    observation = d.authority.invoke(
        identity,
        task,
        lease_id,
        action(Tool.RISK),
        reference(task.task_id, f"tool:{Tool.RISK}:None"),
    )
    assert observation.state == "unavailable"
    assert observation.risk is None and not observation.evidence
    blocked = verification_work(d)
    assert blocked.status == "blocked" and blocked.reason == "provider_unavailable"


def test_mock_proofing_is_not_admitted_by_default(fraud_scoring_delivery):
    from uuid import UUID

    d = fraud_scoring_delivery
    _, invocation, _, task, lease = started(d, Role.VERIFICATION)
    assert not task.allowed_proofing_paths
    proofing = action(Tool.PROOFING).model_copy(update={"proofing_path": "assisted_simulation"})
    reply = d.processor.process(
        request(
            invocation,
            "invoke",
            task=task,
            lease=UUID(lease),
            action=proofing,
            operation_id=reference(task.task_id, f"tool:{Tool.PROOFING}:assisted_simulation"),
        ),
        queue_role=Role.VERIFICATION,
    )
    assert reply.status == "rejected" and reply.error == "provider_not_admitted"


def _hold_release_call(d, role, tool, *, reserve=False, begun=None):
    from uuid import UUID

    _, _, identity, task, lease = begun or started(d, role)
    act = action(tool)
    if reserve:
        d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    return d.authority.invoke(
        identity,
        task,
        UUID(lease),
        act,
        reference(task.task_id, f"tool:{tool}:{act.proofing_path}"),
    )


def test_release_hold_without_stored_inputs_hands_off_and_never_releases(fraud_scoring_delivery):
    observation = _hold_release_call(
        fraud_scoring_delivery, Role.VERIFICATION, Tool.RELEASE_HOLD, reserve=True
    )
    assert observation.verification is None and observation.state == "completed"
    assert "route=examiner_review;" in observation.evidence[0].text


def _workflow_step(d, case_id, *, version=2, state="Assessing", inputs=None):
    with d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET record_version=%s,state=%s WHERE case_id=%s",
            (version, state, case_id),
        )
        if inputs is not None:
            c.execute("UPDATE cases SET inputs=%s WHERE case_id=%s", (Jsonb(inputs), case_id))


def test_workflow_assessing_step_does_not_stale_a_bound_submission_task(fraud_scoring_delivery):
    from uuid import UUID

    d = fraud_scoring_delivery
    work, _, identity, task, lease = started(d)
    assert task.record_version == 1
    _workflow_step(d, task.case_id)
    assert d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert next(w for w in works(d) if w.work_id == work.work_id).current
    assert AgentDelivery(d.database).reconcile_once(role=Role.FRAUD.value) == "idle"
    with d.database.transaction() as c:
        status = c.execute(
            "SELECT status FROM agent_delivery_work WHERE work_id=%s", (work.work_id,)
        ).fetchone()["status"]
    assert status == "started"


@pytest.mark.parametrize("change", ["inputs", "version_plus_two", "other_state"])
def test_only_the_assessing_step_is_tolerated_everything_else_stays_stale(
    fraud_scoring_delivery, change
):
    from uuid import UUID

    d = fraud_scoring_delivery
    work, _, identity, task, lease = started(d)
    with d.database.transaction() as c:
        inputs = c.execute("SELECT inputs FROM cases WHERE case_id=%s", (task.case_id,)).fetchone()[
            "inputs"
        ]
    if change == "inputs":
        _workflow_step(d, task.case_id, inputs={**inputs, "evidence": inputs["evidence"] + 1})
    elif change == "version_plus_two":
        _workflow_step(d, task.case_id, version=3)
    else:
        _workflow_step(d, task.case_id, state="NeedsExaminerReview")
    with pytest.raises(CaseError, match="agent_task_stale_or_revoked"):
        d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)
    assert not next(w for w in works(d) if w.work_id == work.work_id).current
    assert AgentDelivery(d.database).reconcile_once(role=Role.FRAUD.value) == "blocked"


def test_assessing_step_leaves_release_decisions_to_the_existing_gates(fraud_scoring_delivery):
    d = fraud_scoring_delivery
    begun = started(d, Role.VERIFICATION)
    _workflow_step(d, begun[3].case_id)
    observation = _hold_release_call(
        d, Role.VERIFICATION, Tool.RELEASE_HOLD, reserve=True, begun=begun
    )
    assert observation.verification is None
    assert "route=examiner_review;" in observation.evidence[0].text
    with d.database.transaction() as c:
        notices = c.execute(
            "SELECT count(*) AS n FROM auto_release_notice_outbox WHERE case_id=%s",
            (begun[3].case_id,),
        ).fetchone()["n"]
    assert notices == 0


def test_hold_release_tools_are_verification_only(fraud_scoring_delivery):
    begun = started(fraud_scoring_delivery, Role.FRAUD)
    for tool in (Tool.EVALUATE_HOLD_RELEASE, Tool.RELEASE_HOLD, Tool.REQUEST_EXAMINER_REVIEW):
        with pytest.raises(CaseError, match="agent_tool_not_permitted"):
            _hold_release_call(fraud_scoring_delivery, Role.FRAUD, tool, begun=begun)


def test_mock_proofing_requires_simulation(delivery):
    from uuid import UUID

    d = delivery
    d.database.settings.verification_mock_proofing_enabled = True
    _, invocation, _, task, lease = started(d, Role.VERIFICATION)
    assert not task.allowed_proofing_paths
    proofing = action(Tool.PROOFING).model_copy(update={"proofing_path": "assisted_simulation"})
    reply = d.processor.process(
        request(
            invocation,
            "invoke",
            task=task,
            lease=UUID(lease),
            action=proofing,
            operation_id=reference(task.task_id, f"tool:{Tool.PROOFING}:assisted_simulation"),
        ),
        queue_role=Role.VERIFICATION,
    )
    assert reply.status == "rejected" and reply.error == "provider_not_admitted"


@pytest.mark.parametrize(
    "scenario,proofing_outcome,challenge,tamper,cached_evaluation",
    [
        ("clean_eligible", "passed", "passed", "none", False),
        ("clean_eligible", "passed", "passed", "document", False),
        ("clean_eligible", "passed", "passed", "risk", False),
        ("clean_eligible", "passed", "passed", "disabled", False),
        ("proofing_failed", "failed", "not_started", "none", False),
        ("challenge_failed", "passed", "failed", "none", False),
        ("challenge_expired", "passed", "expired", "none", False),
        ("challenge_unavailable", "passed", "unavailable", "none", False),
        ("clean_eligible", "passed", "passed", "document", True),
        ("clean_eligible", "passed", "passed", "risk", True),
        ("clean_eligible", "passed", "passed", "disabled", True),
    ],
)
def test_opted_in_mock_proofing_requires_bound_observations(
    database,
    principal,
    sample_quarantine,
    monkeypatch,
    scenario,
    proofing_outcome,
    challenge,
    tamper,
    cached_evaluation,
):
    from uuid import UUID

    from filewize_agents.contracts import Observation

    d = create_delivery(
        database,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario=scenario,
        simulation_enabled=True,
    )
    d.database.settings.verification_mock_proofing_enabled = True
    if scenario != "clean_eligible":

        def fake_verification_test_features(**inputs):
            income = inputs["income_cents"] / 100
            refund = inputs["refund_cents"] / 100
            return {
                "tax_year": inputs["tax_year"],
                "reported_income": income,
                "refund_requested": refund,
                "refund_to_income_ratio": refund / income,
                "refund_change_percentage": 0.0,
                "has_prior_refund": False,
                "refund_destination_changed": False,
                "prior_filings_24h": 0,
                "days_since_previous_filing": 0.0,
                "has_prior_filing": False,
                "historical_filing_count": 0,
                "device_first_seen_days": 90.0,
                "is_new_device": False,
                "device_reputation_score": 50.0,
                "device_reputation_score_missing": False,
                "prior_device_other_taxpayer_count_30d": 0,
                "device_used_by_multiple_taxpayer_profiles": False,
                "telemetry_complete": True,
                "identity_mismatch_flag": False,
                "historical_filing_match": True,
                "identity_information_changed": False,
                "prior_identity_verification_failure": False,
                "prior_fraud_confirmed": False,
                "prior_year_filing_consistency": 0.5,
                "prior_year_filing_consistency_missing": False,
                "filing_channel__online": 0,
                "filing_channel__preparer": 0,
                "filing_channel__paper": 0,
                "filing_channel__unknown": 1,
                "device_type__desktop": 0,
                "device_type__mobile": 0,
                "device_type__tablet": 0,
                "device_type__unknown": 1,
            }

        monkeypatch.setattr(
            "filewize.agent_authority.build_synthetic_features", fake_verification_test_features
        )
    now = datetime.now(UTC)
    with d.database.transaction() as connection:
        documents = connection.execute(
            "SELECT document_id,content_sha256 FROM uploaded_documents WHERE case_id=%s",
            (d.case.case_id,),
        ).fetchall()
        for document in documents:
            connection.execute(
                "INSERT INTO document_admissions VALUES (%s,%s,'clean','test-scanner',true,%s,%s)",
                (
                    document["document_id"],
                    document["content_sha256"],
                    now - timedelta(minutes=1),
                    now + timedelta(minutes=5),
                ),
            )
    fraud_task, fraud_risk = complete_synthetic_fraud(d)
    _, invocation, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    assert task.allowed_proofing_paths == ("assisted_simulation",)
    for tool in (Tool.DOCUMENTS, Tool.RISK):
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        observed = d.authority.invoke(
            identity, task, lease_id, action(tool), reference(task.task_id, f"tool:{tool}:None")
        )
        assert observed.state == "completed"
    result_id = reference(task.task_id, f"tool:{Tool.PROOFING_RESULT}:None")
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    with pytest.raises(CaseError, match="proofing_request_missing"):
        d.authority.invoke(identity, task, lease_id, action(Tool.PROOFING_RESULT), result_id)
    proofing = action(Tool.PROOFING).model_copy(update={"proofing_path": "assisted_simulation"})
    request_id = reference(task.task_id, f"tool:{Tool.PROOFING}:assisted_simulation")
    requested = d.authority.invoke(identity, task, lease_id, proofing, request_id)
    assert requested.state == "completed" and requested.request_reference == request_id
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    reply = d.processor.process(
        request(
            invocation,
            "invoke",
            task=task,
            lease=lease_id,
            action=action(Tool.PROOFING_RESULT),
            operation_id=result_id,
        ),
        queue_role=Role.VERIFICATION,
    )
    assert reply.status == "committed"
    result = Observation.model_validate(reply.result)
    assert result.verification.proofing_outcome == proofing_outcome
    assert result.verification.return_challenge_outcome == challenge
    assert result.verification.risk_assessment_id == fraud_risk.assessment_id
    assert result.verification.evidence_references == (
        reference(task.task_id, f"tool:{Tool.DOCUMENTS}:None"),
    )
    assert result.verification.synthetic is True
    assert "FICTIONAL PERSON" not in result.model_dump_json()
    assert d.authority.invoke(
        identity, task, lease_id, action(Tool.PROOFING_RESULT), result_id
    ) == (result)
    if scenario == "clean_eligible":
        base = incomplete(task)
        completion = base.model_copy(
            update={
                "report": base.report.model_copy(
                    update={"status": "completed", "reason": "assessment_recorded"}
                ),
                "gaps": (),
                "risk": fraud_risk,
                "verification": result.verification,
                "handoffs": (
                    base.handoffs[0].model_copy(
                        update={
                            "handoff_id": reference(
                                task.task_id, "handoff:case-workflow:assessment_ready"
                            ),
                            "target": "case-workflow",
                            "action": "assessment_ready",
                        }
                    ),
                ),
            }
        )
        if tamper == "none":
            assert d.authority.commit(identity, task, lease_id, completion) == completion.result_id
            with d.database.transaction() as connection:
                case = connection.execute(
                    "SELECT state,controls FROM cases WHERE case_id=%s", (task.case_id,)
                ).fetchone()
            assert case["state"] == "Submitted" and case["controls"]["holds"] == ["identity"]
            return
        evaluation_id = reference(task.task_id, f"tool:{Tool.RELEASE_EVALUATION}:None")
        if cached_evaluation:
            d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
            evaluation_query = request(
                invocation,
                "invoke",
                task=task,
                lease=lease_id,
                action=action(Tool.RELEASE_EVALUATION),
                operation_id=evaluation_id,
            )
            with d.database.transaction() as connection:
                connection.execute(
                    "UPDATE agent_authority_replies SET published_at=%s WHERE dispatch_id=%s",
                    (datetime.now(UTC), invocation.dispatch_id),
                )
            evaluation = d.processor.process(evaluation_query, queue_role=Role.VERIFICATION)
            assert evaluation.result["state"] == "unavailable"
        if tamper == "disabled":
            d.database.settings.verification_mock_proofing_enabled = False
        else:
            with d.database.transaction() as connection:
                if tamper == "document":
                    connection.execute(
                        "UPDATE document_admissions SET admitted=false WHERE document_id=%s",
                        (documents[0]["document_id"],),
                    )
                else:
                    connection.execute(
                        "UPDATE agent_completions SET canonical_hash='changed' WHERE task_id=%s",
                        (fraud_task.task_id,),
                    )
        error = {
            "document": "proofing_prerequisites_missing",
            "risk": "agent_completion_integrity_mismatch",
            "disabled": "agent_provider_not_admitted",
        }[tamper]
        with pytest.raises(CaseError, match=error):
            d.authority.invoke(identity, task, lease_id, action(Tool.PROOFING_RESULT), result_id)
        d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
        with pytest.raises(CaseError, match=error):
            d.authority.invoke(
                identity,
                task,
                lease_id,
                action(Tool.RELEASE_EVALUATION),
                evaluation_id,
            )
        if cached_evaluation:
            with pytest.raises(CaseError, match=error):
                d.processor.process(evaluation_query, queue_role=Role.VERIFICATION)
            sent = []

            class Transport:
                def send(self, payload, ttl):
                    sent.append(payload)

            assert not d.processor.publish_once(Transport(), queue_role=Role.VERIFICATION)
            assert not sent
        completion_error = "agent_completion_prerequisites_missing" if cached_evaluation else error
        with pytest.raises(CaseError, match=completion_error):
            d.authority.commit(identity, task, lease_id, completion)
    d.database.settings.verification_mock_proofing_enabled = False
    with pytest.raises(CaseError, match="agent_provider_not_admitted"):
        d.authority.invoke(identity, task, lease_id, action(Tool.PROOFING_RESULT), result_id)


def test_scoring_provider_failure_is_persisted_as_unavailable(fraud_scoring_delivery):
    from uuid import UUID

    from filewize.fraud_scoring import FraudScoringUnavailable

    d = fraud_scoring_delivery

    class Scorer:
        def score(self, *_args, **_kwargs):
            raise FraudScoringUnavailable("fraud_scoring_provider_unavailable")

    d.authority.fraud_scorer = Scorer()
    _, _, identity, task, lease = started(d)
    lease_id = UUID(lease)

    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    feature_operation = reference(task.task_id, f"tool:{Tool.FEATURES}:None")
    d.authority.invoke(identity, task, lease_id, action(Tool.FEATURES), feature_operation)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    score_operation = reference(task.task_id, f"tool:{Tool.SCORE}:None")
    observation = d.authority.invoke(identity, task, lease_id, action(Tool.SCORE), score_operation)

    assert observation.state == "unavailable"
    assert observation.risk is None and not observation.evidence
    with d.database.transaction() as connection:
        recovery = connection.execute(
            "SELECT reason FROM agent_recovery_tasks WHERE task_id=%s", (task.task_id,)
        ).fetchone()
    assert recovery["reason"] == "agent_scoring_provider_unavailable"


def test_changed_retained_review_cannot_silently_change_agent_input(delivery):
    from uuid import UUID

    d = delivery
    work, _, identity, task, lease = started(d)
    with d.database.transaction() as c:
        c.execute(
            "UPDATE document_reviews SET result=jsonb_set(result,"
            "'{information,total_income_cents}','7000000') WHERE review_id=%s",
            (d.filing.review_id,),
        )
    with pytest.raises(CaseError, match="agent_work_input_changed"):
        d.authority.read_claim_input(identity, task, UUID(lease), work.input_digest)


def test_validated_completion_advances_lifecycle_atomically_once(delivery):
    """Only isolated provider observations are supplied; no scoring service is invoked."""
    from uuid import UUID

    from filewize_agents.contracts import Observation, Risk

    d = delivery
    work, _, identity, task, lease = started(d)
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    features = d.authority.invoke(
        identity,
        task,
        UUID(lease),
        action(Tool.FEATURES),
        reference(task.task_id, "tool:read_features:None"),
    )
    risk = Risk(
        assessment_id=uuid4(),
        case_id=task.case_id,
        inputs=task.inputs,
        source="simulation",
        model_version="isolated-test-fixture",
        score=0.5,
        reason_codes=("isolated_fixture_not_an_assessment",),
        source_references=(features.evidence[0].reference,),
        synthetic=True,
    )
    score = Observation(tool=Tool.SCORE, state="completed", evidence=(), risk=risk)
    with d.database.transaction() as c:
        c.execute(
            "INSERT INTO agent_operations VALUES (%s,%s,%s,%s)",
            (uuid4(), task.task_id, "0" * 64, Jsonb(score.model_dump(mode="json"))),
        )
    base = incomplete(task)
    handoffs = tuple(
        base.handoffs[0].model_copy(
            update={
                "target": target,
                "action": action_name,
                "handoff_id": reference(task.task_id, f"handoff:{target}:{action_name}"),
            }
        )
        for target, action_name in [
            ("Verification", "risk_ready"),
            ("case-workflow", "assessment_ready"),
        ]
    )
    completion = base.model_copy(
        update={
            "report": base.report.model_copy(
                update={"status": "completed", "reason": "assessment_recorded"}
            ),
            "gaps": (),
            "risk": risk,
            "handoffs": handoffs,
        }
    )
    d.authority.commit(identity, task, UUID(lease), completion)
    d.authority.commit(identity, task, UUID(lease), completion)
    done = next(w for w in works(d) if w.work_id == work.work_id)
    assert done.status == "completed" and done.completed_at is not None
    assert [e.status for e in done.events] == ["queued", "accepted", "started", "completed"]
    assert done.executor_id == identity.workload_id


class FakeExtractionStore:
    def __init__(self, items=None, error=None):
        self.items, self.error = items or {}, error

    def __enter__(self):
        if self.error:
            raise self.error
        return self

    def __exit__(self, *exc):
        return False

    def get(self, kind, ref):
        assert kind == "id_extraction"
        if ref not in self.items:
            from azure.core.exceptions import ResourceNotFoundError

            raise ResourceNotFoundError("missing")
        return self.items[ref]

    def put(self, kind, ref, payload):
        assert kind == "id_extraction"
        self.items[ref] = payload
        self.puts = getattr(self, "puts", 0) + 1


def stored_extraction(d, task, **changes):
    from filewize.id_extraction import IdExtractionResult, result_id_for

    with d.database.transaction() as connection:
        doc = connection.execute(
            "SELECT document_id, content_sha256 FROM uploaded_documents "
            "WHERE case_id=%s AND document_type='driver_license'",
            (d.case.case_id,),
        ).fetchone()
    result_id = result_id_for(
        d.case.case_id,
        doc["document_id"],
        doc["content_sha256"],
        f"record-version:{task.record_version}",
    )
    now = datetime.now(UTC)
    result = IdExtractionResult(
        result_id=result_id,
        document_id=doc["document_id"],
        case_id=d.case.case_id,
        status="inconclusive",
        document_type_detected="driver_license",
        fields={},
        missing_fields=[],
        mismatch_codes=["date_of_birth_mismatch"],
        reason_codes=["low_confidence_field"],
        review_recommendation="examiner_review",
        extractor_version="test",
        input_sha256="0" * 64,
        created_at=now,
        expires_at=now + timedelta(hours=1),
    ).model_copy(update=changes)
    return result_id, result


def read_extraction(d, monkeypatch, store_factory):
    from uuid import UUID

    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    monkeypatch.setattr("filewize.agent_authority.protected_store", lambda _s: store_factory(task))
    operation = reference(task.task_id, f"tool:{Tool.ID_EXTRACTION}:None")
    return identity, task, lease_id, operation


def test_id_extraction_tool_returns_only_codes_and_replays_idempotently(delivery, monkeypatch):
    d = delivery

    def store(task):
        rid, result = stored_extraction(d, task)
        return FakeExtractionStore({rid: result.model_dump(mode="json")})

    identity, task, lease, operation = read_extraction(d, monkeypatch, store)
    observation = d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation)
    assert observation.state == "completed"
    text = observation.evidence[0].text
    assert "date_of_birth_mismatch" in text and "authenticity_established=false" in text
    assert "FICTIONAL PERSON" not in observation.model_dump_json()
    assert "1980-01-02" not in observation.model_dump_json()
    assert observation.evidence[0].kind == "id_extraction" and not observation.evidence[0].quotable
    assert d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation) == (
        observation
    )


@pytest.mark.parametrize("failure", ["missing", "outage", "expired", "wrong_case"])
def test_id_extraction_tool_fails_closed_without_fabricating_success(
    delivery, monkeypatch, failure
):
    d = delivery

    def store(task):
        if failure == "outage":
            return FakeExtractionStore(error=AzureError("down"))
        if failure == "missing":
            return FakeExtractionStore()
        changes = (
            {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}
            if failure == "expired"
            else {"case_id": uuid4()}
        )
        rid, result = stored_extraction(d, task, **changes)
        return FakeExtractionStore({rid: result.model_dump(mode="json")})

    identity, task, lease, operation = read_extraction(d, monkeypatch, store)
    observation = d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation)
    assert observation.state == "unavailable" and not observation.evidence
    with d.database.transaction() as connection:
        recovery = connection.execute(
            "SELECT reason FROM agent_recovery_tasks WHERE task_id=%s", (task.task_id,)
        ).fetchall()
    assert [r["reason"] for r in recovery] == ["id_extraction_unavailable"]


class FakeIdAnalyzer:
    def __init__(self, analysis=None, error=None):
        self.analysis, self.error, self.calls = analysis, error, 0

    def analyze(self, _content, _content_type):
        from filewize.id_extraction import IdAnalyzerUnavailable

        self.calls += 1
        if self.error:
            raise IdAnalyzerUnavailable
        return self.analysis


def licence_analysis(**overrides):
    def field(value, kind="valueString"):
        return {kind: value, "content": value, "confidence": 0.95}

    fields = {
        "FirstName": field("FICTIONAL"),
        "LastName": field("PERSON"),
        "DateOfBirth": field("1980-01-02", "valueDate"),
        "DateOfExpiration": field("2099-05-06", "valueDate"),
        "DocumentNumber": field("99 999 999"),
        "Address": field("TEST ADDRESS"),
    }
    fields.update(overrides)
    return {"documents": [{"docType": "idDocument.driverLicense", "fields": fields}]}


def extract_with_analyzer(d, monkeypatch, analyzer, store):
    identity, task, lease, operation = read_extraction(d, monkeypatch, lambda _task: store)
    d.authority.id_analyzer = analyzer
    monkeypatch.setattr(
        "filewize.azure_adapters.BlobQuarantine.read_document",
        lambda _s, _row: b"%PDF-1.7\nsynthetic-only",
    )
    return identity, task, lease, operation


def stored_pointers(d):
    with d.database.transaction() as connection:
        return connection.execute(
            "SELECT evidence_version, payload FROM verification_results "
            "WHERE kind='document_extraction'"
        ).fetchall()


def test_id_extraction_tool_extracts_server_side_stores_and_returns_only_codes(
    delivery, monkeypatch
):
    d, store, analyzer = delivery, FakeExtractionStore(), FakeIdAnalyzer(licence_analysis())
    identity, task, lease, operation = extract_with_analyzer(d, monkeypatch, analyzer, store)
    observation = d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation)
    assert observation.state == "completed" and analyzer.calls == 1 and store.puts == 1
    assert "status=complete" in observation.evidence[0].text
    dumped = observation.model_dump_json()
    for value in ("FICTIONAL", "1980-01-02", "99 999 999", "TEST ADDRESS"):
        assert value not in dumped
    pointers = stored_pointers(d)
    assert len(pointers) == 1 and pointers[0]["evidence_version"] == task.inputs.evidence
    assert d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation) == (
        observation
    )
    assert analyzer.calls == 1
    with d.database.transaction() as connection:
        again = d.authority._read_id_extraction(connection, task, datetime.now(UTC))
    assert again.status == "complete" and analyzer.calls == 1 and len(stored_pointers(d)) == 1


@pytest.mark.parametrize("failure", ["analyzer_outage", "blob_unavailable", "malformed"])
def test_id_extraction_tool_fails_closed_when_extraction_cannot_complete(
    delivery, monkeypatch, failure
):
    d, store = delivery, FakeExtractionStore()
    analyzer = FakeIdAnalyzer(
        {"documents": [{"docType": "idDocument.driverLicense", "fields": 7}]}
        if failure == "malformed"
        else licence_analysis(),
        error=failure == "analyzer_outage",
    )
    identity, task, lease, operation = extract_with_analyzer(d, monkeypatch, analyzer, store)
    if failure == "blob_unavailable":

        def unavailable(_s, _row):
            raise CaseError("evidence_storage_unavailable", 503)

        monkeypatch.setattr("filewize.azure_adapters.BlobQuarantine.read_document", unavailable)
    observation = d.authority.invoke(identity, task, lease, action(Tool.ID_EXTRACTION), operation)
    assert observation.state == "unavailable" and not observation.evidence
    assert not store.items and not stored_pointers(d)
    with d.database.transaction() as connection:
        recovery = connection.execute(
            "SELECT reason FROM agent_recovery_tasks WHERE task_id=%s", (task.task_id,)
        ).fetchall()
    assert [r["reason"] for r in recovery] == ["id_extraction_unavailable"]


def test_id_extraction_tool_is_verification_only(delivery):
    from uuid import UUID

    d = delivery
    _, _, identity, task, lease = started(d, Role.FRAUD)
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    with pytest.raises(CaseError, match="agent_tool_not_permitted"):
        d.authority.invoke(
            identity,
            task,
            UUID(lease),
            action(Tool.ID_EXTRACTION),
            reference(task.task_id, f"tool:{Tool.ID_EXTRACTION}:None"),
        )


class FakeTamperingScorer:
    def __init__(self, classification="MANIPULATED", error=None):
        self.classification, self.error, self.calls = classification, error, []

    def assess(self, document_id, content):
        from filewize.release_eligibility import TamperingFinding
        from filewize.tampering_scoring import TamperingScoringUnavailable

        self.calls.append((document_id, content))
        if self.error:
            raise TamperingScoringUnavailable("tampering_provider_unavailable")
        return TamperingFinding(
            document_id=document_id,
            classification=self.classification,
            model_version="test-model-1",
            assessed_at=datetime.now(UTC),
        )


def assess_tampering(d, monkeypatch, scorer, read=lambda _row: b"synthetic image bytes"):
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    lease_id = UUID(lease)
    d.authority.reserve(identity, task, lease_id, uuid4(), charge(tool_calls=1))
    d.authority.tampering_scorer = scorer
    monkeypatch.setattr(
        "filewize.azure_adapters.BlobQuarantine.read_document", lambda _s, r: read(r)
    )
    operation = reference(task.task_id, f"tool:{Tool.TAMPERING}:None")
    return identity, task, lease_id, operation


def stored_tampering(d):
    with d.database.transaction() as connection:
        return connection.execute(
            "SELECT payload FROM verification_results WHERE kind='document_tampering'"
        ).fetchall()


def test_tampering_tool_scores_server_side_records_and_returns_only_the_classification(
    delivery, monkeypatch
):
    d, scorer = delivery, FakeTamperingScorer()
    identity, task, lease, operation = assess_tampering(d, monkeypatch, scorer)
    observation = d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation)
    assert observation.state == "completed"
    evidence = observation.evidence[0]
    assert evidence.kind == "document_tampering" and not evidence.quotable
    assert "MANIPULATED" in evidence.text and "test-model-1" in evidence.text
    assert "synthetic image bytes" not in observation.model_dump_json()
    assert len(scorer.calls) == 1 and scorer.calls[0][1] == b"synthetic image bytes"
    assert [r["payload"]["classification"] for r in stored_tampering(d)] == ["MANIPULATED"]
    assert d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation) == (
        observation
    )
    assert len(scorer.calls) == 1


def test_tampering_tool_reuses_a_current_finding_instead_of_scoring_again(delivery, monkeypatch):
    d, scorer = delivery, FakeTamperingScorer("NO_MANIPULATION_DETECTED")
    identity, task, lease, operation = assess_tampering(d, monkeypatch, scorer)
    d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation)
    again = FakeTamperingScorer("MANIPULATED")
    d.authority.tampering_scorer = again
    with d.database.transaction() as connection:
        reused = d.authority._assess_tampering(connection, task, datetime.now(UTC))
    assert reused.classification == "NO_MANIPULATION_DETECTED" and not again.calls


@pytest.mark.parametrize("failure", ["outage", "no_scorer", "blob_unavailable"])
def test_tampering_tool_fails_closed_without_fabricating_success(delivery, monkeypatch, failure):
    d = delivery
    scorer = None if failure == "no_scorer" else FakeTamperingScorer(error=failure == "outage")

    def read(_row):
        if failure == "blob_unavailable":
            raise CaseError("evidence_storage_unavailable", 503)
        return b"synthetic image bytes"

    identity, task, lease, operation = assess_tampering(d, monkeypatch, scorer, read)
    observation = d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation)
    assert observation.state == "unavailable" and not observation.evidence
    assert not stored_tampering(d)
    with d.database.transaction() as connection:
        recovery = connection.execute(
            "SELECT reason FROM agent_recovery_tasks WHERE task_id=%s", (task.task_id,)
        ).fetchall()
    assert [r["reason"] for r in recovery] == ["document_tampering_unavailable"]


@pytest.mark.parametrize(
    "tool", [Tool.REQUEST_EXAMINER_REVIEW, Tool.EVALUATE_HOLD_RELEASE, Tool.RELEASE_HOLD]
)
def test_examiner_review_and_release_evaluation_wait_for_a_tampering_attempt(
    delivery, monkeypatch, tool
):
    d = delivery
    identity, task, lease, operation = assess_tampering(d, monkeypatch, FakeTamperingScorer())
    d.authority.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    blocked = reference(task.task_id, f"tool:{tool}:None")
    with pytest.raises(CaseError, match="document_tampering_assessment_required"):
        d.authority.invoke(identity, task, lease, action(tool), blocked)
    d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation)
    try:
        d.authority.invoke(identity, task, lease, action(tool), blocked)
    except CaseError as error:
        assert str(error) != "document_tampering_assessment_required"


def test_completion_waits_for_a_tampering_attempt_but_an_unavailable_attempt_counts(
    delivery, monkeypatch
):
    d = delivery
    identity, task, lease, operation = assess_tampering(
        d, monkeypatch, FakeTamperingScorer(error=True)
    )
    completion = incomplete(task)
    with pytest.raises(CaseError, match="document_tampering_assessment_required"):
        d.authority.commit(identity, task, lease, completion)
    observation = d.authority.invoke(identity, task, lease, action(Tool.TAMPERING), operation)
    assert observation.state == "unavailable"
    d.authority.commit(identity, task, lease, completion)


def runtime_failure(task):
    base = incomplete(task)
    return base.model_copy(
        update={
            "report": base.report.model_copy(update={"status": "exception"}),
            "gaps": ("runtime_guard_failed",),
        }
    )


def test_runtime_failure_report_completes_without_a_tampering_attempt(delivery, monkeypatch):
    d = delivery
    identity, task, lease, _ = assess_tampering(d, monkeypatch, FakeTamperingScorer())
    d.authority.commit(identity, task, lease, runtime_failure(task))
    with d.database.transaction() as connection:
        state = connection.execute("SELECT status FROM agent_tasks").fetchall()
    assert state and all(row["status"] != "claimed" for row in state)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.model_copy(update={"gaps": ("dependency_unavailable",)}),
        lambda c: c.model_copy(
            update={"report": c.report.model_copy(update={"reason": "missing_evidence"})}
        ),
        lambda c: c.model_copy(
            update={"report": c.report.model_copy(update={"status": "incomplete"})}
        ),
    ],
)
def test_only_the_exact_runtime_failure_shape_skips_the_tampering_requirement(
    delivery, monkeypatch, mutate
):
    d = delivery
    identity, task, lease, _ = assess_tampering(d, monkeypatch, FakeTamperingScorer())
    with pytest.raises(CaseError) as raised:
        d.authority.commit(identity, task, lease, mutate(runtime_failure(task)))
    assert str(raised.value) == "document_tampering_assessment_required"


def test_tampering_attempt_is_not_required_without_a_scorer(delivery):
    d = delivery
    _, _, identity, task, lease = started(d, Role.VERIFICATION)
    assert d.authority.tampering_scorer is None
    d.authority.commit(identity, task, UUID(lease), incomplete(task))


def test_tampering_tool_is_verification_only(delivery):
    d = delivery
    _, _, identity, task, lease = started(d, Role.FRAUD)
    d.authority.reserve(identity, task, UUID(lease), uuid4(), charge(tool_calls=1))
    with pytest.raises(CaseError, match="agent_tool_not_permitted"):
        d.authority.invoke(
            identity,
            task,
            UUID(lease),
            action(Tool.TAMPERING),
            reference(task.task_id, f"tool:{Tool.TAMPERING}:None"),
        )
