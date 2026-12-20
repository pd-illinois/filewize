from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.agent_authority import reference
from filewize.agent_consumers import AgentConsumers
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.errors import CaseError
from filewize_agents.contracts import Role, Tool
from test_agent_binding import action, admitted, charge, incomplete
from test_agent_binding import setup as setup  # noqa: F401
from test_vertical_slice import start


def events(database):
    with database.transaction() as connection:
        return connection.execute("SELECT * FROM agent_binding_outbox ORDER BY event_id").fetchall()


def commit(setup, role=Role.FRAUD):
    service, database, *_ = setup
    identity, _, task, lease = admitted(setup, role)
    completion = incomplete(task)
    service.commit(identity, task, lease, completion)
    return AgentConsumers(database), task, completion


def test_owned_completion_report_human_work_and_recovery_commit_once(setup):
    _, database, taxpayer, owner, case = setup
    consumer, task, _ = commit(setup)
    for event in events(database):
        assert consumer.consume(event["event_id"]) == "available"
        assert consumer.consume(event["event_id"]) == "available"
    assert consumer.consume() == "idle"
    view = Cases(database).get(owner, case.case_id, examiner=True)
    assert len(view.agent_work) == 3
    assert {item.audience for item in view.agent_work} == {"assigned-examiner"}
    assert {item.status for item in view.agent_work} == {"available"}
    assert all(item.acknowledgment == "pending" for item in incomplete(task).handoffs)
    assert "agent_work" not in Cases(database).get(taxpayer, case.case_id).model_dump()
    with pytest.raises(CaseError, match="case_not_found"):
        Cases(database).get(
            Principal(OTHER_EXAMINER, frozenset({"Examiner"})), case.case_id, examiner=True
        )
    with database.transaction() as connection:
        assert (
            connection.execute("SELECT count(*) AS n FROM agent_consumer_receipts").fetchone()["n"]
            == 3
        )
        assert (
            connection.execute(
                "SELECT count(*) AS n FROM agent_binding_outbox "
                "WHERE consumed_at IS NOT NULL AND acknowledged_at IS NOT NULL"
            ).fetchone()["n"]
            == 3
        )


def test_tool_recovery_is_owned_before_an_agent_can_complete(setup):
    service, database, _, owner, case = setup
    identity, _, task, lease = admitted(setup, Role.HELP)
    service.reserve(identity, task, lease, uuid4(), charge(tool_calls=1))
    observation = service.invoke(
        identity,
        task,
        lease,
        action(Tool.GUIDANCE),
        reference(task.task_id, "tool:read_approved_guidance:None"),
    )
    assert observation.state == "unavailable"
    assert AgentConsumers(database).consume() == "available"
    view = Cases(database).get(owner, case.case_id, examiner=True)
    assert view.agent_work[0].reason == "agent_recovery_projected"
    assert view.reports == []


def test_recheck_is_owned_but_never_mints_an_attestation_or_ack(setup):
    service, database, _, owner, case = setup
    identity, _, task, lease = admitted(setup, Role.EXAMINER)
    service.reserve(identity, task, lease, uuid4(), charge(rechecks=1))
    completion = incomplete(task)
    recheck = completion.handoffs[0].model_copy(
        update={
            "target": "FraudScoring",
            "action": "targeted_recheck",
            "handoff_id": reference(task.task_id, "handoff:FraudScoring:targeted_recheck"),
        }
    )
    completion = completion.model_copy(update={"handoffs": (*completion.handoffs, recheck)})
    service.commit(identity, task, lease, completion)
    consumer = AgentConsumers(database)
    outcomes = [consumer.consume(event["event_id"]) for event in events(database)]
    assert outcomes.count("blocked") == 1
    view = Cases(database).get(owner, case.case_id, examiner=True)
    blocked = [item for item in view.agent_work if item.status == "blocked"]
    assert blocked[0].reason == "agent_recheck_attestation_not_bound"
    with database.transaction() as connection:
        event = connection.execute(
            "SELECT * FROM agent_binding_outbox WHERE reference=%s", (recheck.handoff_id,)
        ).fetchone()
        assert event["consumed_at"] and event["acknowledged_at"] is None
        assert connection.execute("SELECT count(*) AS n FROM agent_tasks").fetchone()["n"] == 1
        assert (
            connection.execute("SELECT used FROM agent_chains").fetchone()["used"]["rechecks"] == 1
        )
        assert (
            connection.execute(
                "SELECT payload FROM agent_handoffs WHERE handoff_id=%s", (recheck.handoff_id,)
            ).fetchone()["payload"]["acknowledgment"]
            == "pending"
        )


@pytest.mark.parametrize("change", ["expired", "inputs", "owner", "case", "canonical"])
def test_stale_expired_cross_case_and_changed_content_become_owned_rejections(setup, change):
    _, database, taxpayer, owner, case = setup
    consumer, _, _ = commit(setup)
    event = next(item for item in events(database) if item["kind"] == "agent.report.ready")
    now = datetime.now(UTC)
    with database.transaction() as connection:
        if change == "expired":
            now = event["expires_at"] + timedelta(seconds=1)
        elif change == "inputs":
            connection.execute("UPDATE cases SET inputs=jsonb_set(inputs,'{evidence}','2')")
        elif change == "owner":
            connection.execute("UPDATE cases SET examiner_id=%s", (OTHER_EXAMINER,))
        elif change == "canonical":
            connection.execute("UPDATE agent_completions SET canonical_hash='changed'")
    if change == "case":
        other, *_ = start(database, taxpayer)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE agent_binding_outbox SET case_id=%s WHERE event_id=%s",
                (other.case_id, event["event_id"]),
            )
    assert consumer.consume(event["event_id"], now=now) == "rejected"
    with database.transaction() as connection:
        work = connection.execute("SELECT * FROM agent_work_items").fetchone()
        assert work["case_id"] == case.case_id and work["reference"] is None
        assert work["examiner_id"] == (OTHER_EXAMINER if change == "owner" else EXAMINER)
        assert (
            connection.execute(
                "SELECT acknowledged_at FROM agent_binding_outbox WHERE event_id=%s",
                (event["event_id"],),
            ).fetchone()["acknowledged_at"]
            is None
        )


def test_projection_and_receipt_rollback_on_failure_and_recover(setup, monkeypatch):
    _, database, *_ = setup
    consumer, _, _ = commit(setup)
    event = events(database)[0]
    original = consumer._project

    def fail(*args):
        original(*args)
        raise CaseError("test_projection_failure")

    monkeypatch.setattr(consumer, "_project", fail)
    with pytest.raises(CaseError, match="test_projection_failure"):
        consumer.consume(event["event_id"])
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM agent_work_items").fetchone()["n"] == 0
        assert (
            connection.execute("SELECT count(*) AS n FROM agent_consumer_receipts").fetchone()["n"]
            == 0
        )
        assert (
            connection.execute(
                "SELECT consumed_at FROM agent_binding_outbox WHERE event_id=%s",
                (event["event_id"],),
            ).fetchone()["consumed_at"]
            is None
        )
    monkeypatch.setattr(consumer, "_project", original)
    assert consumer.consume(event["event_id"]) == "available"


def test_concurrent_consumers_and_changed_replay_do_not_repeat_work(setup):
    _, database, *_ = setup
    consumer, _, _ = commit(setup)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: consumer.consume(), range(8)))
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM agent_work_items").fetchone()["n"] == 3
        event = connection.execute("SELECT * FROM agent_binding_outbox LIMIT 1").fetchone()
        connection.execute(
            "UPDATE agent_binding_outbox SET reference=%s WHERE event_id=%s",
            (uuid4(), event["event_id"]),
        )
    with pytest.raises(CaseError, match="agent_outbox_replay_changed"):
        consumer.consume(event["event_id"])


def test_read_projection_rechecks_current_versions_after_ack(setup):
    _, database, _, owner, case = setup
    consumer, _, _ = commit(setup)
    while consumer.consume() != "idle":
        pass
    with database.transaction() as connection:
        connection.execute("UPDATE cases SET record_version=record_version+1")
    view = Cases(database).get(owner, case.case_id, examiner=True)
    assert {item.reason for item in view.agent_work} == {"agent_projection_stale"}
