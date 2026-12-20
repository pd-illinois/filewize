import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import filewize.cloud.functions as functions
import pytest
from azure.durable_functions.models.DurableOrchestrationStatus import (
    DurableOrchestrationStatus,
)
from filewize.cloud.functions import incoming, monitor, route
from filewize.cloud.orchestration import (
    AGENT_POLL_INTERVAL,
    IDLE_POLL_INTERVAL,
    MAX_AGENT_POLLS,
    SLOW_POLL_INTERVAL,
    SLOW_POLL_ROUNDS,
    orchestrate,
    poll_interval,
    wait,
)
from filewize.cloud.policy import operation_id, stable_id
from filewize.contracts import (
    CaseCommand,
    ExecutionReceipt,
    HumanDecisionRecorded,
    InputVersions,
    ResultAcknowledgment,
    SimulatedReceipt,
)
from filewize.errors import CaseError
from filewize.expiry import NO_EXPIRY
from pydantic import ValidationError
from test_vertical_slice import Artifacts


def test_activity_binding_avoids_durable_data_collision_and_preserves_input(monkeypatch):
    registered = functions.app.get_functions()
    activity = next(item for item in registered if item.get_function_name() == "case_activity")
    binding = json.loads(activity.get_function_json())["bindings"][0]
    # Durable's binding contract reserves "data"; that name disables the real host activity.
    assert binding["name"] != "data"
    payload = {"operation": "risk", "snapshot": {"snapshot_id": str(uuid4())}}
    runtime = object()
    dispatch = Mock(return_value="synthetic-artifact-reference")
    monkeypatch.setattr(functions, "cloud_runtime", lambda: nullcontext(runtime))
    monkeypatch.setattr(functions, "run_activity", dispatch)
    assert activity.get_user_function()(**{binding["name"]: payload}) == (
        "synthetic-artifact-reference"
    )
    dispatch.assert_called_once_with(runtime, "risk", payload)


def command(expires_at=None):
    now = datetime.now(UTC)
    return CaseCommand(
        message_id=uuid4(),
        case_id=uuid4(),
        correlation_id=uuid4(),
        examiner_id=uuid4(),
        record_version=1,
        inputs=InputVersions(
            filing=1,
            evidence=1,
            proofing_requirement=1,
            policy="synthetic-v1",
        ),
        created_at=now,
        expires_at=expires_at or now + timedelta(hours=1),
    )


class Task:
    def __init__(self, kind, value=None):
        self.kind, self.value, self.result = kind, value, None

    def cancel(self):
        self.kind = "cancelled_timer"


class Context:
    def __init__(self, case_command, timeout=False, serialized_events=False, auto_release=False):
        self.command = case_command
        self.current_utc_datetime = case_command.created_at
        self.calls = []
        self.events = {}
        self.timeout = timeout
        self.serialized_events = serialized_events
        self.auto_release = auto_release
        self.timerless_waits = 0
        self.timers = []

    def get_input(self):
        return self.command.model_dump(mode="json")

    def call_activity_with_retry(self, _name, _retry, data):
        self.calls.append(data)
        return Task("activity", data)

    def wait_for_external_event(self, name):
        return Task("event", name)

    def create_timer(self, deadline):
        self.timers.append(deadline)
        return Task("timer", deadline)

    def task_any(self, tasks):
        return Task("any", tasks)

    def task_all(self, tasks):
        return Task("all", tasks)

    def resolve(self, task):
        if task.kind == "event":
            self.timerless_waits += 1
            return self.event_result(task)
        if task.kind == "any":
            event, timer = task.value
            if self.timeout:
                return timer
            event.result = self.event_result(event)
            return event
        if task.kind == "all":
            return [self.resolve(child) for child in task.value]
        data = task.value
        return self.activity_result(data)

    def event_result(self, event):
        if event.value == "examiner_decision":
            decision = HumanDecisionRecorded(
                message_id=uuid4(),
                case_id=self.command.case_id,
                correlation_id=self.command.correlation_id,
                created_at=self.command.created_at,
                expires_at=self.command.expires_at,
                command_id=self.command.message_id,
                request_id=uuid4(),
                action="release_hold_simulated",
                record_version=4,
                outcome="recorded",
                reason="authorized_examiner",
            )
            self.events[event.value] = decision.model_dump(mode="json")
        result = self.events[event.value]
        return json.dumps(result) if self.serialized_events else result

    def activity_result(self, data):
        operation = data["operation"]
        if operation == "publish":
            message = data["message"]
            kind = message["kind"]
            if kind == "case.progressed.v1":
                version = 2 if message["state"] == "Assessing" else 3
                self.events[f"ack:{message['message_id']}"] = {"record_version": version}
            elif kind == "case.snapshot-requested.v1":
                self.events[f"reply:{message['message_id']}"] = {"snapshot_id": str(uuid4())}
            else:
                self.events[f"reply:{message['message_id']}"] = {
                    "message_id": str(uuid4()),
                    "record_version": 3,
                }
            return message["message_id"]
        if operation in {"risk", "verification"}:
            return str(uuid4())
        if operation == "policy":
            if self.auto_release:
                return {
                    "action": "release_hold_simulated",
                    "policy_id": str(uuid4()),
                    "reason": "auto_release_low_risk",
                }
            reviewed = bool(data.get("human_decision_id"))
            return {
                "action": "release_hold_simulated" if reviewed else "review",
                "policy_id": str(uuid4()),
                "reason": (
                    "authorized_examiner_release" if reviewed else "human_approval_required"
                ),
            }
        if operation == "execute":
            reference = str(uuid4())
            self.events[f"ack:{reference}"] = {"record_version": 4}
            return reference
        if operation == "project":
            return "recorded"
        raise AssertionError(operation)


def drive(context):
    generator = orchestrate(context)
    yielded = next(generator)
    while True:
        try:
            yielded = generator.send(context.resolve(yielded))
        except StopIteration as finished:
            return finished.value


@pytest.mark.parametrize("serialized_events", [False, True])
def test_durable_history_fanout_and_local_ack_boundary(serialized_events):
    context = Context(command(), serialized_events=serialized_events)
    assert drive(context) == "synthetic_hold_release_confirmed"
    assert [call["operation"] for call in context.calls] == [
        "publish",
        "publish",
        "risk",
        "verification",
        "policy",
        "publish",
        "project",
        "publish",
        "policy",
        "publish",
        "execute",
    ]
    history = json.dumps(context.calls)
    for protected in (
        "requested_refund_cents",
        "proofing_outcome",
        "return_challenge_outcome",
        "filing_content",
        "score",
    ):
        assert protected not in history


def test_auto_release_skips_examiner_wait_and_authorizes_without_a_human_decision():
    context = Context(command(), auto_release=True)
    assert drive(context) == "synthetic_hold_auto_release_confirmed"
    assert [call["operation"] for call in context.calls] == [
        "publish",
        "publish",
        "risk",
        "verification",
        "policy",
        "publish",
        "execute",
    ]
    kinds = [call["message"]["kind"] for call in context.calls if call["operation"] == "publish"]
    assert "NeedsExaminerReview" not in json.dumps(context.calls)
    authorization = context.calls[5]["message"]
    assert authorization["human_decision_id"] is None
    assert kinds[-1] == authorization["kind"]


@pytest.mark.parametrize("payload", ["not-json", "[]", []])
def test_durable_external_event_rejects_malformed_or_non_object_payload(payload):
    submitted = command()
    context = Context(submitted)
    context.events["ack"] = payload
    generator = wait(context, "ack", submitted.expires_at)
    waiting = next(generator)
    with pytest.raises(CaseError, match="invalid_workflow_event"):
        generator.send(context.resolve(waiting))


@pytest.mark.parametrize("committed_after", [None, 2])
def test_agent_required_orchestration_polls_for_the_committed_assessments(committed_after):
    class Polling(Context):
        def __init__(self, case_command):
            super().__init__(case_command)
            self.risk_calls = 0

        def resolve(self, task):
            if task.kind == "activity" and task.value["operation"] in {"risk", "verification"}:
                if task.value["operation"] == "risk":
                    self.risk_calls += 1
                if committed_after is None or self.risk_calls <= committed_after - 1:
                    return "agent_assessments_pending"
            if task.kind == "timer":
                self.current_utc_datetime += timedelta(seconds=60)
                return None
            return super().resolve(task)

    submitted = command()
    context = Polling(submitted)
    result = drive(context)
    operations = [call["operation"] for call in context.calls]
    snapshots = [
        call["message"]["message_id"]
        for call in context.calls
        if call["operation"] == "publish"
        and call["message"]["kind"] == "case.snapshot-requested.v1"
    ]
    if committed_after is None:
        assert "policy" not in operations
    else:
        assert "policy" in operations
        assert len(snapshots) >= committed_after
        assert str(stable_id(submitted.message_id, "agent-snapshot-1")) in snapshots
        assert (str(stable_id(submitted.message_id, "agent-snapshot-2")) in snapshots) is False
    assert len(set(snapshots)) == len(snapshots)
    assert result in {"pending", "synthetic_hold_release_confirmed"}
    assert "simulat" not in json.dumps(context.calls)


def test_no_expiry_workflow_creates_no_durable_timer_and_still_completes():
    context = Context(command(NO_EXPIRY))
    assert drive(context) == "synthetic_hold_release_confirmed"
    assert context.timers == []
    assert context.timerless_waits >= 5
    sent = [call["message"]["expires_at"] for call in context.calls if "message" in call]
    assert sent and all(value.startswith("3000-01-01") for value in sent)


@pytest.mark.parametrize("serialized_events", [False, True])
def test_no_expiry_event_payloads_are_still_validated(serialized_events):
    context = Context(command(NO_EXPIRY), serialized_events=serialized_events)
    context.events["ack"] = "not-json"
    generator = wait(context, "ack", NO_EXPIRY)
    with pytest.raises(CaseError, match="invalid_workflow_event"):
        generator.send(context.resolve(next(generator)))


def test_no_expiry_assessment_polling_never_gives_up_and_slows_down():
    commit_after = MAX_AGENT_POLLS + SLOW_POLL_ROUNDS + 3

    class Slow(Context):
        risk_calls = 0

        def activity_result(self, data):
            if data["operation"] == "risk":
                self.risk_calls += 1
            if data["operation"] in {"risk", "verification"} and self.risk_calls <= commit_after:
                return "agent_assessments_pending"
            return super().activity_result(data)

        def resolve(self, task):
            if task.kind == "timer":
                self.current_utc_datetime = task.value
                return None
            return super().resolve(task)

    context = Slow(command(NO_EXPIRY))
    assert drive(context) == "synthetic_hold_release_confirmed"
    gaps = [
        later - earlier for earlier, later in zip(context.timers, context.timers[1:], strict=False)
    ]
    assert len(context.timers) == commit_after
    assert gaps[0] == AGENT_POLL_INTERVAL
    assert SLOW_POLL_INTERVAL in gaps and gaps[-1] == IDLE_POLL_INTERVAL
    assert gaps == sorted(gaps)


def test_bounded_deadline_still_gives_up_polling_and_times_out():
    assert poll_interval(1) == AGENT_POLL_INTERVAL
    assert poll_interval(MAX_AGENT_POLLS + 1) == SLOW_POLL_INTERVAL
    assert poll_interval(MAX_AGENT_POLLS + SLOW_POLL_ROUNDS + 1) == IDLE_POLL_INTERVAL
    context = Context(command(), timeout=True)
    assert drive(context) == "pending"
    assert context.timers and context.timerless_waits == 0


def test_durable_timeout_does_not_invent_an_authorization_or_receipt():
    context = Context(command(), timeout=True)
    assert drive(context) == "pending"
    assert [call["operation"] for call in context.calls] == ["publish", "project"]
    assert context.calls[-1]["reason"] == "assessment_not_acknowledged"


@pytest.mark.parametrize("missing_status", [None, DurableOrchestrationStatus()])
def test_start_marker_prevents_duplicate_or_uncertain_workflow_restarts(caplog, missing_status):
    caplog.set_level("INFO", logger="filewize.cloud")
    submitted = command()
    store = Artifacts()
    marker = Mock()
    store.blob = Mock(return_value=marker)
    runtime = SimpleNamespace(store=store, projection=Mock())
    client = SimpleNamespace(
        get_status=AsyncMock(return_value=object()),
        start_new=AsyncMock(),
    )
    asyncio.run(route(runtime, client, submitted))
    client.start_new.assert_not_called()
    client.get_status.return_value = missing_status
    marker.get_blob_properties.return_value.metadata = {"start_attempted": "true"}
    with pytest.raises(CaseError, match="workflow_start_uncertain"):
        asyncio.run(route(runtime, client, submitted))
    client.start_new.assert_not_called()
    marker.get_blob_properties.return_value.metadata = {}
    asyncio.run(route(runtime, client, submitted))
    assert client.start_new.await_count == 1
    assert client.start_new.call_args.kwargs["instance_id"] == str(submitted.message_id)
    assert caplog.text.count("cloud_workflow_found instance_id=") == 1
    assert caplog.text.count("cloud_workflow_start_requested instance_id=") == 1
    assert str(submitted.message_id) in caplog.text
    assert "inputs" not in caplog.text


@pytest.mark.parametrize("missing_status", [None, DurableOrchestrationStatus()])
def test_local_acknowledgment_waits_when_durable_sdk_status_is_empty(missing_status):
    submitted = command()
    result_id = uuid4()
    store = Artifacts()
    store.put(
        "command",
        result_id,
        {
            "command": submitted.model_dump(mode="json"),
            "message": {"case_id": str(submitted.case_id)},
            "target_state": None,
        },
    )
    acknowledgment = ResultAcknowledgment(
        message_id=uuid4(),
        case_id=submitted.case_id,
        correlation_id=submitted.correlation_id,
        created_at=submitted.created_at,
        expires_at=submitted.expires_at,
        result_id=result_id,
        record_version=2,
    )
    client = SimpleNamespace(
        get_status=AsyncMock(return_value=missing_status),
        raise_event=AsyncMock(),
    )
    with pytest.raises(CaseError, match="workflow_not_available") as raised:
        asyncio.run(route(SimpleNamespace(store=store, projection=Mock()), client, acknowledgment))
    assert raised.value.status == 503
    client.raise_event.assert_not_awaited()


@pytest.mark.parametrize(
    ("reconciled", "wrong_operation"), [(False, False), (True, False), (True, True)]
)
def test_receipt_acknowledgment_binds_recovery_to_original_wait(reconciled, wrong_operation):
    submitted = command()
    receipt = SimulatedReceipt(
        operation_id=operation_id(submitted.case_id),
        authorization_id=uuid4(),
        case_id=submitted.case_id,
        inputs=submitted.inputs,
        policy_decision_id=uuid4(),
        executed_at=submitted.created_at,
    )
    original = ExecutionReceipt(
        message_id=stable_id(receipt.authorization_id, "receipt"),
        case_id=submitted.case_id,
        correlation_id=submitted.correlation_id,
        created_at=submitted.created_at,
        expires_at=submitted.expires_at,
        command_id=submitted.message_id,
        operation_id=receipt.operation_id,
        receipt_id=receipt.operation_id,
    )
    notification = original.model_copy(
        update={
            "message_id": uuid4() if reconciled else original.message_id,
            "operation_id": uuid4() if wrong_operation else original.operation_id,
        }
    )
    store = Artifacts()
    store.put("receipt", receipt.operation_id, receipt.model_dump(mode="json"))
    for delivery in (original, notification):
        store.put(
            "command",
            delivery.message_id,
            {
                "command": submitted.model_dump(mode="json"),
                "message": delivery.model_dump(mode="json"),
                "target_state": "HoldReleased",
            },
        )
    acknowledgment = ResultAcknowledgment(
        message_id=uuid4(),
        case_id=submitted.case_id,
        correlation_id=submitted.correlation_id,
        created_at=submitted.created_at,
        expires_at=submitted.expires_at,
        result_id=notification.message_id,
        record_version=4,
    )
    client = SimpleNamespace(get_status=AsyncMock(return_value=object()), raise_event=AsyncMock())
    runtime = SimpleNamespace(store=store, projection=Mock())
    if wrong_operation:
        with pytest.raises(CaseError, match="acknowledgment_binding_mismatch"):
            asyncio.run(route(runtime, client, acknowledgment))
        client.raise_event.assert_not_awaited()
        runtime.projection.update.assert_not_called()
    else:
        asyncio.run(route(runtime, client, acknowledgment))
        client.raise_event.assert_awaited_once_with(
            str(submitted.message_id),
            f"ack:{original.message_id}",
            acknowledgment.model_dump(mode="json"),
        )


def test_recovery_monitor_surfaces_failure_without_restarting_or_executing():
    submitted = command()
    store = Artifacts()
    store.put("command", submitted.message_id, {"command": submitted.model_dump(mode="json")})
    row = {
        "command_id": str(submitted.message_id),
        "record_version": 2,
        "expires_at": submitted.expires_at.isoformat(),
    }
    projection = Mock()
    projection.table.query_entities.return_value = [row]
    client = SimpleNamespace(
        get_status=AsyncMock(
            return_value=SimpleNamespace(
                runtime_status=SimpleNamespace(value="Failed"),
            )
        ),
    )
    asyncio.run(monitor(SimpleNamespace(store=store, projection=projection), client))
    assert projection.update.call_args.args[1:] == (
        "recovery_required",
        2,
        "workflow_failed",
    )


def test_workflow_channel_cannot_impersonate_a_workforce_decision():
    submitted = command()
    content = submitted.model_dump(mode="json") | {"kind": "examiner.decision-requested.v1"}
    with pytest.raises(ValidationError):
        incoming.validate_python(content)
