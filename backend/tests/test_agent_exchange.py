import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from azure.core.exceptions import AzureError
from azure.servicebus.amqp import AmqpMessageBodyType
from filewize.agent_exchange import (
    AuthorityProcessor,
    consume_once,
    decode_request,
)
from filewize.errors import CaseError
from filewize_agents.authority_binding import ProtectedAgentBinding
from filewize_agents.authority_exchange import AuthorityReply, AuthorityRequest
from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import Principal, Role, Task, Tool
from filewize_agents.servicebus_authority import ServiceBusAuthority
from pydantic import ValidationError
from test_agent_binding import (
    AuthenticatedInvocation,
    action,
    charge,
    incomplete,
    reference,
)
from test_agent_binding import (
    setup as agent_setup,  # noqa: F401
)


@pytest.fixture
def dispatch(request):
    service, database, _, owner, case = request.getfixturevalue("agent_setup")
    conversation = str(uuid4())
    service.grant(owner, case.case_id, Role.FRAUD, conversation)
    identity = AuthenticatedInvocation(
        tenant_id=database.settings.tenant_id,
        actor_id=owner.subject,
        workload_id=service.workloads[Role.FRAUD],
        role=Role.FRAUD,
        conversation_id=conversation,
        activity_id=str(uuid4()),
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    processor = AuthorityProcessor(service)
    return processor, processor.issue_dispatch(identity), identity


@pytest.fixture
def issuer_setup(request):
    return request.getfixturevalue("agent_setup")


def pin_dispatch_deadline(database, invocation, deadline):
    # Production dispatches expire with their work item; expiry-edge tests pin a short deadline.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
            (deadline, invocation.dispatch_id),
        )


def request(dispatch, operation="resolve_dispatch", **fields):
    _, invocation, _ = dispatch
    return AuthorityRequest(
        message_id=uuid4(),
        dispatch_id=invocation.dispatch_id,
        invocation_id=invocation.invocation_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
        operation=operation,
        **fields,
    )


@pytest.mark.parametrize("change", ["case_version", "assignment", "budget"])
def test_cached_admission_rejects_stale_context(dispatch, change):
    processor, _, identity = dispatch
    query = request(dispatch)
    first = processor.process(query, queue_role=Role.FRAUD)
    assert first.status == "committed"
    assert processor.process(query, queue_role=Role.FRAUD) == first
    case_id = first.result["task"]["case_id"]
    with processor.authority.database.transaction() as connection:
        if change == "case_version":
            connection.execute(
                "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s", (case_id,)
            )
        elif change == "assignment":
            connection.execute(
                "UPDATE cases SET examiner_id=%s WHERE case_id=%s", (uuid4(), case_id)
            )
        else:
            connection.execute(
                "UPDATE agent_chains SET used=jsonb_set(used,'{tool_calls}','1') WHERE case_id=%s",
                (case_id,),
            )
    expected_error = (
        "authority_context_changed" if change == "budget" else "agent_task_stale_or_revoked"
    )
    with pytest.raises(CaseError, match=expected_error):
        processor.process(query, queue_role=identity.role)


def amqp(payload, *, reply=False):
    return SimpleNamespace(
        body_type=AmqpMessageBodyType.DATA,
        body=[payload.model_dump_json().encode()],
        content_type="application/json",
        message_id=str(payload.request_id if reply else payload.message_id),
        correlation_id=str(payload.invocation_id),
        session_id=str(payload.request_id) if reply else None,
    )


def test_examiner_issues_bound_dispatch_and_retry_preserves_expiry(issuer_setup):
    service, database, _, owner, case = issuer_setup
    from filewize.cases import Cases

    version = Cases(database).get(owner, case.case_id, examiner=True).record_version
    processor = AuthorityProcessor(service)
    key, now = uuid4(), datetime.now(UTC)
    first = processor.issue_for_examiner(owner, case.case_id, Role.FRAUD, version, key, now=now)
    with database.transaction() as connection:
        expiry = connection.execute(
            "SELECT expires_at FROM agent_dispatches WHERE dispatch_id=%s",
            (first.dispatch_id,),
        ).fetchone()["expires_at"]
    assert expiry > now + timedelta(hours=1)
    assert (
        processor.issue_for_examiner(
            owner, case.case_id, Role.FRAUD, version, key, now=now + timedelta(seconds=20)
        )
        == first
    )
    reply = processor.process(request((processor, first, None)), queue_role=Role.FRAUD, now=now)
    assert reply.result["principal"]["actor_id"] == str(owner.subject)
    assert reply.result["task"]["record_version"] == version
    with database.transaction() as connection:
        rows = connection.execute("SELECT * FROM agent_dispatches").fetchall()
        assert len(rows) == 1 and rows[0]["expires_at"] == expiry
        assert rows[0]["workload_id"] == service.workloads[Role.FRAUD]
    with pytest.raises(CaseError, match="agent_task_expired"):
        processor.issue_for_examiner(
            owner,
            case.case_id,
            Role.FRAUD,
            version,
            key,
            now=expiry + timedelta(seconds=1),
        )


def test_dispatch_key_cannot_change_role_and_rejection_rolls_back_grant(issuer_setup):
    service, database, _, owner, case = issuer_setup
    from filewize.cases import Cases

    version = Cases(database).get(owner, case.case_id, examiner=True).record_version
    processor, key = AuthorityProcessor(service), uuid4()
    processor.issue_for_examiner(owner, case.case_id, Role.FRAUD, version, key)
    with pytest.raises(CaseError, match="agent_dispatch_reused"):
        processor.issue_for_examiner(owner, case.case_id, Role.VERIFICATION, version, key)
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) n FROM agent_tasks").fetchone()["n"] == 1
        assert connection.execute("SELECT count(*) n FROM agent_dispatches").fetchone()["n"] == 1
    with pytest.raises(CaseError, match="stale_record_version"):
        processor.issue_for_examiner(owner, case.case_id, Role.FRAUD, version + 1, uuid4())


def test_dispatch_api_requires_assigned_examiner_and_forbids_caller_identity(issuer_setup):
    from fastapi.testclient import TestClient
    from filewize.api import create_app
    from filewize.auth import Principal as UserPrincipal
    from filewize.cases import Cases
    from filewize.contracts import AgentRole

    service, database, taxpayer, owner, case = issuer_setup
    settings = database.settings
    settings.agent_workloads = {
        AgentRole(role.value): identity for role, identity in service.workloads.items()
    }
    settings.agent_operations_owner = owner.subject
    app = create_app(settings)
    app.dependency_overrides[app.state.authentication] = lambda: owner
    path = f"/api/v1/examiner/cases/{case.case_id}/agent-dispatches"
    body = {
        "agent_role": "FraudScoring",
        "expected_record_version": Cases(database)
        .get(owner, case.case_id, examiner=True)
        .record_version,
    }
    headers = {"Idempotency-Key": str(uuid4())}

    def authenticated_as(identity):
        return lambda: identity

    with TestClient(app) as client:
        for principal, status in [
            (taxpayer, 403),
            (UserPrincipal(owner.subject, frozenset({"Supervisor"})), 403),
            (UserPrincipal(uuid4(), frozenset({"Examiner"})), 404),
        ]:
            app.dependency_overrides[app.state.authentication] = authenticated_as(principal)
            assert client.post(path, json=body, headers=headers).status_code == status
        app.dependency_overrides[app.state.authentication] = lambda: owner
        bad = client.post(path, json=body | {"actor_id": str(uuid4())}, headers=headers)
        assert bad.status_code == 422 and bad.json() == {"error": {"code": "invalid_request"}}
        first = client.post(path, json=body, headers=headers)
        assert first.status_code == 201 and first.json()["delivery"] == "pending"
        assert client.post(path, json=body, headers=headers).json() == first.json()
        settings.agent_workloads = {}
        unavailable = client.post(path, json=body, headers=headers)
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "agent_admission_not_configured"


def test_dispatch_binds_original_actor_queue_role_and_expiry(dispatch):
    processor, invocation, identity = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    assert reply.result["principal"]["actor_id"] == str(identity.actor_id)
    assert reply.result["principal"]["activity_id"] == str(invocation.invocation_id)
    assert reply.result["claim_reference"].startswith("FW-")
    assert "claim_reference" not in reply.result["task"]
    with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
        processor.process(query, queue_role=Role.VERIFICATION)
    with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
        processor.process(
            query.model_copy(update={"invocation_id": uuid4()}), queue_role=Role.FRAUD
        )
    with pytest.raises(CaseError, match="authority_request_expired"):
        processor.process(query, queue_role=Role.FRAUD, now=identity.expires_at)
    with pytest.raises(ValidationError):
        AuthorityRequest.model_validate(query.model_dump() | {"actor_id": uuid4()})
    with pytest.raises(CaseError, match="agent_identity_mismatch"):
        processor.issue_dispatch(replace(identity, workload_id=uuid4()))


def test_only_fraud_dispatch_carries_claim_reference():
    assert (
        AuthorityProcessor._notice_reference(
            None, SimpleNamespace(case_id=uuid4()), Role.VERIFICATION
        )
        is None
    )


@pytest.mark.parametrize("admission_offset", [1, 80])
def test_transport_caps_requests_to_authoritative_dispatch_expiry(
    issuer_setup, monkeypatch, admission_offset
):
    from filewize.cases import Cases
    from filewize_agents import servicebus_authority as transport_module

    service, database, _, owner, case = issuer_setup
    version = Cases(database).get(owner, case.case_id, examiner=True).record_version
    issued = datetime.now(UTC)
    processor = AuthorityProcessor(service)
    invocation = processor.issue_for_examiner(
        owner, case.case_id, Role.FRAUD, version, uuid4(), now=issued
    )
    deadline = issued + timedelta(seconds=90)
    pin_dispatch_deadline(database, invocation, deadline)
    current_time = issued + timedelta(seconds=admission_offset)
    sent = []

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_time

    monkeypatch.setattr(transport_module, "datetime", FrozenDateTime)
    transport = ServiceBusAuthority(
        role=Role.FRAUD,
        namespace="approved.servicebus.windows.net",
        requests="requests",
        replies="replies",
    )

    async def local_roundtrip(query):
        reply = processor.process(query, queue_role=Role.FRAUD, now=current_time)
        sent.append((query, reply))
        return reply.result

    monkeypatch.setattr(transport, "_roundtrip", local_roundtrip)

    async def run():
        nonlocal current_time
        admission = await transport.resolve_dispatch(invocation, Role.FRAUD)
        initial_expiry = issued + timedelta(seconds=admission_offset) + timedelta(days=1)
        assert sent[0][0].expires_at == initial_expiry
        assert sent[0][1].expires_at == min(initial_expiry, deadline)
        assert datetime.fromisoformat(sent[0][1].result["dispatch_expires_at"]) == deadline
        with database.transaction() as connection:
            row = connection.execute(
                "SELECT expires_at FROM agent_authority_replies WHERE message_id=%s",
                (sent[0][0].message_id,),
            ).fetchone()
            assert row["expires_at"] == min(initial_expiry, deadline)

        current_time = issued + timedelta(seconds=max(admission_offset, 74))
        lease = await transport.begin(admission.task, str(invocation.invocation_id))
        assert sent[-1][0].expires_at == min(current_time + timedelta(days=1), deadline)
        current_time = issued + timedelta(seconds=80)
        await transport.assert_current(admission.task, lease)
        assert sent[-1][0].expires_at == deadline
        query, reply = sent[-1]
        assert processor.process(query, queue_role=Role.FRAUD, now=current_time) == reply
        with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
            processor.process(
                query.model_copy(update={"expires_at": deadline + timedelta(seconds=1)}),
                queue_role=Role.FRAUD,
                now=current_time,
            )
        if admission_offset == 80:
            assert (
                processor.process(sent[0][0], queue_role=Role.FRAUD, now=current_time) == sent[0][1]
            )
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE agent_authority_replies SET published_at=%s WHERE message_id=%s",
                    (current_time, sent[0][0].message_id),
                )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
                (issued + timedelta(seconds=85), invocation.dispatch_id),
            )
        if admission_offset == 80:
            with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
                processor.process(sent[0][0], queue_role=Role.FRAUD, now=current_time)
            with database.transaction() as connection:
                assert (
                    connection.execute(
                        "SELECT published_at FROM agent_authority_replies WHERE message_id=%s",
                        (sent[0][0].message_id,),
                    ).fetchone()["published_at"]
                    == current_time
                )
        with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
            processor.process(query, queue_role=Role.FRAUD, now=current_time)
        current_time = deadline
        with pytest.raises(AgentFailure, match="authority_dispatch_expired"):
            await transport.assert_current(admission.task, lease)
        with pytest.raises(CaseError, match="authority_request_expired"):
            processor.process(query, queue_role=Role.FRAUD, now=current_time)
        assert len(sent) == 3

    asyncio.run(run())


def test_dispatch_expiring_while_waiting_for_lock_is_rejected(issuer_setup, monkeypatch):
    from filewize import agent_exchange as exchange_module
    from filewize.cases import Cases

    service, database, _, owner, case = issuer_setup
    version = Cases(database).get(owner, case.case_id, examiner=True).record_version
    issued = datetime.now(UTC)
    processor = AuthorityProcessor(service)
    invocation = processor.issue_for_examiner(
        owner, case.case_id, Role.FRAUD, version, uuid4(), now=issued
    )
    deadline = issued + timedelta(seconds=90)
    pin_dispatch_deadline(database, invocation, deadline)
    current_time = issued + timedelta(seconds=80)
    started = Event()

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            started.set()
            return current_time

    monkeypatch.setattr(exchange_module, "datetime", FrozenDateTime)
    query = AuthorityRequest(
        message_id=uuid4(),
        invocation_id=invocation.invocation_id,
        dispatch_id=invocation.dispatch_id,
        operation="resolve_dispatch",
        expires_at=deadline + timedelta(seconds=5),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with database.transaction() as connection:
            connection.execute(
                "SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE", (case.case_id,)
            )
            future = pool.submit(processor.process, query, queue_role=Role.FRAUD)
            assert started.wait(timeout=5)
            current_time = deadline
        with pytest.raises(CaseError, match="authority_dispatch_mismatch"):
            future.result(timeout=10)
    with database.transaction() as connection:
        assert (
            connection.execute("SELECT count(*) n FROM agent_authority_replies").fetchone()["n"]
            == 0
        )


@pytest.mark.parametrize("invalid", ["missing", "expired", "after_task", "wrong_actor"])
def test_transport_rejects_unconfirmed_dispatch_deadline(dispatch, monkeypatch, invalid):
    processor, invocation, _ = dispatch
    reply = processor.process(request(dispatch), queue_role=Role.FRAUD)
    result = dict(reply.result)
    if invalid == "missing":
        result.pop("dispatch_expires_at")
    elif invalid == "expired":
        result["dispatch_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif invalid == "after_task":
        task = Task.model_validate(result["task"])
        result["dispatch_expires_at"] = (task.expires_at + timedelta(seconds=1)).isoformat()
    else:
        result["principal"] = dict(result["principal"], actor_id=str(uuid4()))
    transport = ServiceBusAuthority(
        role=Role.FRAUD,
        namespace="approved.servicebus.windows.net",
        requests="requests",
        replies="replies",
    )
    responses = iter((reply.result, result))

    async def local_roundtrip(query):
        assert query.operation == "resolve_dispatch"
        return next(responses)

    monkeypatch.setattr(transport, "_roundtrip", local_roundtrip)

    async def run():
        await transport.resolve_dispatch(invocation, Role.FRAUD)
        with pytest.raises(AgentFailure, match="authority_dispatch_unconfirmed"):
            await transport.resolve_dispatch(invocation, Role.FRAUD)
        assert transport.context.get() is None
        with pytest.raises(AgentFailure, match="authority_invocation_mismatch"):
            await transport.begin(
                Task.model_validate(result["task"]), str(invocation.invocation_id)
            )

    asyncio.run(run())


def test_begin_reply_and_effect_commit_atomically_and_deduplicate(dispatch):
    processor, _, _ = dispatch
    task = processor.authority.resolve(
        dispatch[2],
        Principal(
            tenant_id=dispatch[2].tenant_id,
            actor_id=dispatch[2].actor_id,
            conversation_id=dispatch[2].conversation_id,
            activity_id=dispatch[2].activity_id,
        ),
        Role.FRAUD,
    )
    begin = request(dispatch, "begin", task=task)
    first = processor.process(begin, queue_role=Role.FRAUD)
    assert processor.process(begin, queue_role=Role.FRAUD) == first
    with processor.authority.database.transaction() as connection:
        assert connection.execute("SELECT count(*) n FROM agent_invocations").fetchone()["n"] == 1
        assert (
            connection.execute("SELECT count(*) n FROM agent_authority_replies").fetchone()["n"]
            == 1
        )
    changed = begin.model_copy(update={"task": task.model_copy(update={"record_version": 99})})
    with pytest.raises(CaseError, match="authority_request_reused"):
        processor.process(changed, queue_role=Role.FRAUD)


def test_stale_versions_reject_before_lease_and_persist_only_fixed_error(dispatch, caplog):
    processor, _, _ = dispatch
    admission = processor.process(request(dispatch), queue_role=Role.FRAUD)
    task = Task.model_validate(admission.result["task"])
    with processor.authority.database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET record_version=record_version+1 WHERE case_id=%s", (task.case_id,)
        )
    reply = processor.process(request(dispatch, "begin", task=task), queue_role=Role.FRAUD)
    assert reply.status == "rejected"
    assert reply.result is None and reply.error == "authority_rejected"
    assert str(task.case_id) not in caplog.text
    with processor.authority.database.transaction() as connection:
        assert connection.execute("SELECT count(*) n FROM agent_invocations").fetchone()["n"] == 0


def test_full_managed_identity_transport_uses_persisted_authority_not_message_claims(
    dispatch, monkeypatch
):
    from filewize_agents import servicebus_authority as transport_module

    processor, invocation, _ = dispatch
    credential_ids = []
    clients = []

    class Credential:
        def __init__(self, *, client_id, logging_enable):
            credential_ids.append(client_id)
            assert logging_enable is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Client:
        def __init__(self, namespace, credential, **options):
            assert namespace == "approved.servicebus.windows.net"
            transport = options.pop("transport_type")
            options.pop("ssl_context", None)
            assert transport == transport_module.TransportType.AmqpOverWebsocket
            assert options == {"retry_total": 0, "logging_enable": False}
            self.reply = None
            self.completed = []
            clients.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get_queue_sender(self, queue):
            assert queue == "fraud-requests"
            return self

        async def send_messages(self, message):
            query = AuthorityRequest.model_validate_json(b"".join(message.body))
            assert decode_request(message) == query
            self.reply = processor.process(query, queue_role=Role.FRAUD)

        def get_queue_receiver(self, queue, **options):
            assert queue == "fraud-replies"
            assert options["session_id"] == str(self.reply.request_id)
            assert options["prefetch_count"] == 0
            return self

        async def receive_messages(self, **options):
            return [amqp(self.reply, reply=True)]

        async def complete_message(self, message):
            self.completed.append(message)

    monkeypatch.setattr(transport_module, "ManagedIdentityCredential", Credential)
    monkeypatch.setattr(transport_module, "ServiceBusClient", Client)
    client_id = uuid4()
    authority = ServiceBusAuthority(
        role=Role.FRAUD,
        namespace="approved.servicebus.windows.net",
        requests="fraud-requests",
        replies="fraud-replies",
        client_id=client_id,
    )
    binding = ProtectedAgentBinding(role=Role.FRAUD, authority=authority)

    async def run():
        admission = await binding.admit_invocation(invocation)
        task = admission.task
        await binding.begin(task, str(invocation.invocation_id))
        await binding.assert_current(task)
        assert (await binding.reserve(task, charge(total_tokens=100))).total_tokens == 100
        with pytest.raises(AgentFailure, match="authority_rejected"):
            await binding.invoke(
                task,
                action(Tool.SCORE),
                reference(task.task_id, f"tool:{Tool.SCORE}:None"),
            )
        completion = incomplete(task)
        assert await binding.commit(task, completion) == completion.result_id
        await binding.assert_current(task)
        with pytest.raises(AgentFailure, match="agent_invocation_replayed"):
            await binding.begin(task, str(invocation.invocation_id))

    asyncio.run(run())
    assert credential_ids and set(credential_ids) == {str(client_id)}
    assert all(len(client.completed) == 1 for client in clients)


@pytest.mark.parametrize("field", ["request_id", "dispatch_id", "invocation_id"])
def test_reply_correlation_and_expiry_are_not_business_acceptance(dispatch, field):
    query = request(dispatch)
    reply = AuthorityReply(
        request_id=query.message_id,
        dispatch_id=query.dispatch_id,
        invocation_id=query.invocation_id,
        expires_at=query.expires_at,
        status="committed",
        result={},
    )
    invalid = reply.model_copy(update={field: uuid4()})
    with pytest.raises(AgentFailure):
        ServiceBusAuthority._reply(amqp(invalid, reply=True), query)
    expired = reply.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)})
    with pytest.raises(AgentFailure):
        ServiceBusAuthority._reply(amqp(expired, reply=True), query)


def test_reply_outbox_survives_broker_outage_and_request_redelivery(dispatch):
    processor, _, _ = dispatch
    query = request(dispatch)

    class Transport:
        def __init__(self):
            self.messages = [amqp(query)]
            self.completed = []
            self.sent = []
            self.outage = True

        def receive(self):
            return self.messages

        def complete(self, message):
            self.completed.append(message)

        def send(self, payload, ttl):
            if self.outage:
                raise AzureError("OFFLINE_BROKER_CANARY")
            self.sent.append(payload)

    transport = Transport()
    assert consume_once(processor, transport, queue_role=Role.FRAUD) is False
    assert len(transport.completed) == 1
    with processor.authority.database.transaction() as connection:
        assert (
            connection.execute("SELECT published_at FROM agent_authority_replies").fetchone()[
                "published_at"
            ]
            is None
        )
    transport.outage = False
    assert consume_once(processor, transport, queue_role=Role.FRAUD) is True
    assert len(transport.completed) == 2 and len(transport.sent) == 1
    with processor.authority.database.transaction() as connection:
        assert (
            connection.execute("SELECT count(*) n FROM agent_authority_replies").fetchone()["n"]
            == 1
        )


def test_outbox_publishes_current_authority_acknowledgments(dispatch):
    processor, _, _ = dispatch
    sent = []

    class Transport:
        def send(self, payload, ttl):
            assert ttl.total_seconds() > 0
            sent.append(payload)

    def exchange(query):
        reply = processor.process(query, queue_role=Role.FRAUD)
        assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
        assert sent[-1] == reply.model_dump(mode="json")
        return reply

    admission = exchange(request(dispatch))
    task = Task.model_validate(admission.result["task"])
    lease = UUID(exchange(request(dispatch, "begin", task=task)).result["lease"])
    current = request(dispatch, "assert_current", task=task, lease=lease)
    current_reply = exchange(current)
    with processor.authority.database.transaction() as connection:
        lease_until = connection.execute(
            "SELECT lease_until FROM agent_tasks WHERE task_id=%s", (task.task_id,)
        ).fetchone()["lease_until"]
    assert processor.process(current, queue_role=Role.FRAUD) == current_reply
    with processor.authority.database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT lease_until FROM agent_tasks WHERE task_id=%s", (task.task_id,)
            ).fetchone()["lease_until"]
            == lease_until
        )
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
    reservation = request(
        dispatch,
        "reserve",
        task=task,
        lease=lease,
        operation_id=uuid4(),
        charge=charge(tool_calls=1),
    )
    reserved = exchange(reservation)
    assert processor.process(reservation, queue_role=Role.FRAUD) == reserved
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
    denied = exchange(
        request(
            dispatch,
            "invoke",
            task=task,
            lease=lease,
            action=action(Tool.SCORE),
            operation_id=reference(task.task_id, f"tool:{Tool.SCORE}:None"),
        )
    )
    assert denied.status == "rejected"
    completion = incomplete(task)
    committed = exchange(request(dispatch, "commit", task=task, lease=lease, completion=completion))
    assert committed.result == {"result_id": str(completion.result_id)}
    with processor.authority.database.transaction() as connection:
        assert (
            connection.execute(
                "SELECT count(*) n FROM agent_reservations WHERE task_id=%s", (task.task_id,)
            ).fetchone()["n"]
            == 1
        )
        assert (
            connection.execute(
                "SELECT count(*) n FROM agent_completions WHERE task_id=%s", (task.task_id,)
            ).fetchone()["n"]
            == 1
        )


def test_outbox_withholds_admission_after_dispatch_deadline_changes(dispatch):
    processor, invocation, _ = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    old_deadline = datetime.fromisoformat(reply.result["dispatch_expires_at"])
    with processor.authority.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_dispatches SET expires_at=%s WHERE dispatch_id=%s",
            (old_deadline - timedelta(seconds=10), invocation.dispatch_id),
        )
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert not sent
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT payload,suppression_code FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["payload"] == reply.model_dump(mode="json")
        assert row["suppression_code"] == "revalidation_failed"


def test_outbox_records_expired_replies_after_publishing_current_replies(dispatch):
    processor, _, _ = dispatch
    now = datetime.now(UTC)
    expired = request(dispatch).model_copy(update={"expires_at": now + timedelta(seconds=5)})
    current = request(dispatch).model_copy(update={"expires_at": now + timedelta(seconds=20)})
    expired_reply = processor.process(expired, queue_role=Role.FRAUD, now=now)
    current_reply = processor.process(current, queue_role=Role.FRAUD, now=now)
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    later = now + timedelta(seconds=6)
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD, now=later)
    assert sent == [current_reply.model_dump(mode="json")]
    assert not processor.publish_once(Transport(), queue_role=Role.FRAUD, now=later)
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT payload,published_at,suppression_code FROM agent_authority_replies "
            "WHERE message_id=%s",
            (expired.message_id,),
        ).fetchone()
    assert row["payload"] == expired_reply.model_dump(mode="json")
    assert row["published_at"] is None
    assert row["suppression_code"] == "revalidation_failed"


def test_outbox_rechecks_expiry_after_waiting_for_case_lock(dispatch, monkeypatch):
    from filewize import agent_exchange as exchange_module

    processor, _, _ = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    current_time = datetime.now(UTC)
    started = Event()
    sent = []

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = current_time
            started.set()
            return value

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    monkeypatch.setattr(exchange_module, "datetime", FrozenDateTime)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with processor.authority.database.transaction() as connection:
            connection.execute(
                "SELECT case_id FROM cases WHERE case_id=%s FOR UPDATE",
                (reply.result["task"]["case_id"],),
            )
            future = pool.submit(processor.publish_once, Transport(), queue_role=Role.FRAUD)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.25)
            current_time = reply.expires_at
        assert not future.result(timeout=5)
    assert not sent
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT published_at FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["published_at"] is None


def test_stale_reservation_acknowledgment_does_not_spend_again(dispatch):
    processor, _, _ = dispatch
    admission = processor.process(request(dispatch), queue_role=Role.FRAUD)
    task = Task.model_validate(admission.result["task"])
    lease = UUID(
        processor.process(request(dispatch, "begin", task=task), queue_role=Role.FRAUD).result[
            "lease"
        ]
    )
    with processor.authority.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_authority_replies SET published_at=%s", (datetime.now(UTC),)
        )
    first = request(
        dispatch,
        "reserve",
        task=task,
        lease=lease,
        operation_id=uuid4(),
        charge=charge(total_tokens=5),
    )
    first_reply = processor.process(first, queue_role=Role.FRAUD)
    assert processor.process(first, queue_role=Role.FRAUD) == first_reply
    second = request(
        dispatch,
        "reserve",
        task=task,
        lease=lease,
        operation_id=uuid4(),
        charge=charge(total_tokens=10),
    )
    processor.process(second, queue_role=Role.FRAUD)
    with processor.authority.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_authority_replies SET published_at=%s WHERE message_id=%s",
            (datetime.now(UTC), second.message_id),
        )
    with pytest.raises(CaseError, match="authority_context_changed"):
        processor.process(first, queue_role=Role.FRAUD)
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    assert not processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert not sent
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT used FROM agent_chains WHERE chain_id=%s", (task.chain_id,)
        ).fetchone()
        assert row["used"]["total_tokens"] == 15
        assert (
            connection.execute(
                "SELECT count(*) n FROM agent_reservations WHERE task_id=%s", (task.task_id,)
            ).fetchone()["n"]
            == 2
        )


def test_rejected_authority_message_logs_only_the_fixed_reason_code(dispatch, caplog):
    processor, _, _ = dispatch
    rejected = []

    class Message:
        body_type = None
        content_type = "application/json"
        body = [b"secret-looking-content"]

    class Transport:
        def receive(self):
            return [Message()]

        def reject(self, message, code):
            rejected.append(code)

        def send(self, payload, ttl):
            raise AssertionError("nothing to publish")

    with caplog.at_level("WARNING", logger="filewize.agent_exchange"):
        consume_once(processor, Transport(), queue_role=Role.FRAUD)
    assert rejected == ["authority_request_rejected"]
    assert "authority_request_not_accepted code=invalid_authority_message" in caplog.text
    assert "secret-looking-content" not in caplog.text


def test_outbox_retries_when_admission_configuration_is_temporarily_unavailable(dispatch):
    processor, _, _ = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    owner = processor.authority.operations_owner
    processor.authority.operations_owner = None
    sent = []

    class Transport:
        def receive(self):
            return []

        def send(self, payload, ttl):
            sent.append(payload)

    assert not consume_once(processor, Transport(), queue_role=Role.FRAUD)
    assert not sent
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT published_at,suppressed_at FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["published_at"] is None and row["suppressed_at"] is None
    processor.authority.operations_owner = owner
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert sent == [reply.model_dump(mode="json")]


def test_concurrent_outbox_publishers_do_not_deadlock_or_duplicate(dispatch):
    processor, _, _ = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    sending, release, second_started = Event(), Event(), Event()
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sending.set()
            assert release.wait(5)
            sent.append(payload)

    def publish_second():
        second_started.set()
        return processor.publish_once(Transport(), queue_role=Role.FRAUD)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(processor.publish_once, Transport(), queue_role=Role.FRAUD)
        try:
            assert sending.wait(5)
            second = pool.submit(publish_second)
            assert second_started.wait(5)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.25)
        finally:
            release.set()
        assert first.result(timeout=5)
        assert not second.result(timeout=5)
    assert sent == [reply.model_dump(mode="json")]


def test_outbox_publication_and_request_replay_use_same_lock_order(dispatch):
    processor, _, _ = dispatch
    query = request(dispatch)
    reply = processor.process(query, queue_role=Role.FRAUD)
    sending, release, replaying = Event(), Event(), Event()
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sending.set()
            assert release.wait(5)
            sent.append(payload)

    def replay():
        replaying.set()
        return processor.process(query, queue_role=Role.FRAUD)

    with ThreadPoolExecutor(max_workers=2) as pool:
        publication = pool.submit(processor.publish_once, Transport(), queue_role=Role.FRAUD)
        try:
            assert sending.wait(5)
            replay_result = pool.submit(replay)
            assert replaying.wait(5)
            with pytest.raises(TimeoutError):
                replay_result.result(timeout=0.25)
        finally:
            release.set()
        assert publication.result(timeout=5)
        assert replay_result.result(timeout=5) == reply
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
    assert sent == [reply.model_dump(mode="json")] * 2
    with processor.authority.database.transaction() as connection:
        assert (
            connection.execute("SELECT count(*) n FROM agent_authority_replies").fetchone()["n"]
            == 1
        )


@pytest.mark.parametrize("state", ["current", "legacy", "reply_expired", "legacy_expired"])
def test_outbox_preserves_commit_acknowledgment_without_repeating_commit(dispatch, state):
    processor, _, _ = dispatch
    admitted = processor.process(request(dispatch), queue_role=Role.FRAUD)
    task = Task.model_validate(admitted.result["task"])
    begun = processor.process(request(dispatch, "begin", task=task), queue_role=Role.FRAUD)
    lease = UUID(begun.result["lease"])
    with processor.authority.database.transaction() as connection:
        connection.execute(
            "UPDATE agent_authority_replies SET published_at=%s", (datetime.now(UTC),)
        )
    completion = incomplete(task)
    query = request(dispatch, "commit", task=task, lease=lease, completion=completion)
    reply = processor.process(query, queue_role=Role.FRAUD)
    assert reply.status == "committed"
    if state in {"legacy", "legacy_expired"}:
        with processor.authority.database.transaction() as connection:
            connection.execute(
                "UPDATE agent_authority_replies SET replay_context=NULL WHERE message_id=%s",
                (query.message_id,),
            )
    elif state == "current":
        assert processor.process(query, queue_role=Role.FRAUD) == reply
    sent = []

    class Transport:
        def send(self, payload, ttl):
            sent.append(payload)

    publication_time = reply.expires_at if state in {"reply_expired", "legacy_expired"} else None
    assert processor.publish_once(Transport(), queue_role=Role.FRAUD, now=publication_time) == (
        state == "current"
    )
    with processor.authority.database.transaction() as connection:
        row = connection.execute(
            "SELECT payload,suppression_code FROM agent_authority_replies WHERE message_id=%s",
            (query.message_id,),
        ).fetchone()
        assert row["payload"] == reply.model_dump(mode="json")
        assert (
            connection.execute(
                "SELECT count(*) AS n FROM agent_completions WHERE task_id=%s", (task.task_id,)
            ).fetchone()["n"]
            == 1
        )
    if state != "current":
        assert not sent
        assert row["suppression_code"] == "reconciliation_required"
        if state == "legacy":
            assert processor.process(query, queue_role=Role.FRAUD) == reply
            assert processor.publish_once(Transport(), queue_role=Role.FRAUD)
            assert sent == [reply.model_dump(mode="json")]
    else:
        assert sent == [reply.model_dump(mode="json")]
        assert row["suppression_code"] is None
