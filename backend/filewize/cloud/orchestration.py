import json
from datetime import UTC, timedelta

from filewize.cloud.policy import AGENT_ASSESSMENTS_PENDING, operation_id, stable_id
from filewize.contracts import (
    AuthorizationRequest,
    CaseCommand,
    HumanDecisionRecorded,
    ProgressResult,
    SnapshotRequest,
)
from filewize.errors import CaseError
from filewize.expiry import NO_EXPIRY

AGENT_POLL_INTERVAL = timedelta(seconds=60)
MAX_AGENT_POLLS = 30
# With no deadline the loop is unbounded, so the interval grows to keep the durable history small.
SLOW_POLL_INTERVAL = timedelta(minutes=10)
IDLE_POLL_INTERVAL = timedelta(hours=1)
SLOW_POLL_ROUNDS = 36


def poll_interval(polls):
    if polls <= MAX_AGENT_POLLS:
        return AGENT_POLL_INTERVAL
    if polls <= MAX_AGENT_POLLS + SLOW_POLL_ROUNDS:
        return SLOW_POLL_INTERVAL
    return IDLE_POLL_INTERVAL


def wait(context, name, deadline):
    event = context.wait_for_external_event(name)
    if deadline >= NO_EXPIRY:
        # No clock applies, so no timer is created: a year-3000 durable timer would only add
        # history and risk a platform limit.
        return decode_event((yield event))
    timer = context.create_timer(deadline)
    winner = yield context.task_any([event, timer])
    if winner == timer:
        return None
    timer.cancel()
    return decode_event(event.result)


def decode_event(result):
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            raise CaseError("invalid_workflow_event") from None
    if not isinstance(result, dict):
        raise CaseError("invalid_workflow_event")
    return result


def orchestrate(context):
    command = CaseCommand.model_validate(context.get_input())
    deadline = command.expires_at
    common = {"command": command.model_dump(mode="json")}

    def envelope(purpose):
        now = context.current_utc_datetime
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return {
            "message_id": stable_id(command.message_id, purpose),
            "case_id": command.case_id,
            "correlation_id": command.correlation_id,
            "created_at": now,
            "expires_at": deadline,
            "command_id": command.message_id,
        }

    def publish(message, state=None):
        return context.call_activity_with_retry(
            "case_activity",
            retry_options(),
            {
                "operation": "publish",
                **common,
                "message": message.model_dump(mode="json"),
                "target_state": state,
            },
        )

    def pending(state, version, reason, **extra):
        return context.call_activity_with_retry(
            "case_activity",
            retry_options(),
            {
                "operation": "project",
                **common,
                "state": state,
                "record_version": version,
                "reason": reason,
                **extra,
            },
        )

    start = ProgressResult(
        **envelope("assessing"),
        expected_record_version=command.record_version,
        inputs=command.inputs,
        state="Assessing",
        reason="assessment_started",
    )
    yield publish(start, "Assessing")
    acknowledgment = yield from wait(context, f"ack:{start.message_id}", deadline)
    if acknowledgment is None:
        yield pending("local_ack_pending", 1, "assessment_not_acknowledged")
        return "pending"
    version = acknowledgment["record_version"]
    snapshot_request = SnapshotRequest(
        **envelope("initial-snapshot"),
        expected_record_version=version,
        inputs=command.inputs,
    )
    yield publish(snapshot_request)
    snapshot = yield from wait(context, f"reply:{snapshot_request.message_id}", deadline)
    if snapshot is None:
        yield pending("snapshot_pending", version, "local_snapshot_unavailable")
        return "pending"
    work = {"snapshot": snapshot}
    risk_id = verification_id = AGENT_ASSESSMENTS_PENDING
    polls = 0
    while AGENT_ASSESSMENTS_PENDING in (risk_id, verification_id):
        work = {"snapshot": snapshot}
        risk_task = context.call_activity_with_retry(
            "case_activity",
            retry_options(),
            {"operation": "risk", **work},
        )
        verification_task = context.call_activity_with_retry(
            "case_activity",
            retry_options(),
            {"operation": "verification", **work},
        )
        risk_id, verification_id = yield context.task_all([risk_task, verification_task])
        if AGENT_ASSESSMENTS_PENDING not in (risk_id, verification_id):
            break
        # Only reachable when the workflow requires the agent's committed assessments. It
        # re-snapshots and never falls back to authored ones. A bounded deadline gives up before
        # it; with no deadline it keeps polling at a growing interval.
        polls += 1
        resume = context.current_utc_datetime + poll_interval(polls)
        if resume.tzinfo is None:
            resume = resume.replace(tzinfo=UTC)
        if deadline < NO_EXPIRY and (polls > MAX_AGENT_POLLS or resume >= deadline):
            yield pending("recovery_required", version, "agent_assessments_not_committed")
            return "pending"
        yield context.create_timer(resume)
        snapshot_request = SnapshotRequest(
            **envelope(f"agent-snapshot-{polls}"),
            expected_record_version=version,
            inputs=command.inputs,
        )
        yield publish(snapshot_request)
        snapshot = yield from wait(context, f"reply:{snapshot_request.message_id}", deadline)
        if snapshot is None:
            yield pending("snapshot_pending", version, "local_snapshot_unavailable")
            return "pending"
    work |= {"risk_id": risk_id, "verification_id": verification_id}
    policy = yield context.call_activity_with_retry(
        "case_activity",
        retry_options(),
        {"operation": "policy", **work},
    )
    human_id = None
    if policy["action"] != "release_hold_simulated":
        review = ProgressResult(
            **envelope("review"),
            expected_record_version=version,
            inputs=command.inputs,
            state="NeedsExaminerReview",
            reason="human_review_required",
        )
        yield publish(review, "NeedsExaminerReview")
        ack = yield from wait(context, f"ack:{review.message_id}", deadline)
        if ack is None:
            yield pending("local_ack_pending", version, "review_not_acknowledged")
            return "pending"
        version = ack["record_version"]
        yield pending("NeedsExaminerReview", version, policy["reason"], **work)
        received = yield from wait(context, "examiner_decision", deadline)
        if received is None:
            yield pending("recovery_required", version, "examiner_deadline_expired")
            return "pending"
        decision = HumanDecisionRecorded.model_validate(received)
        version = decision.record_version
        if decision.outcome != "recorded":
            yield pending("recovery_required", version, decision.reason)
            return "pending"
        if decision.action == "retain_hold":
            yield pending("Held", version, "examiner_retained_hold")
            return "held"
        human_id = decision.request_id
        snapshot_request = SnapshotRequest(
            **envelope("human-snapshot"),
            expected_record_version=version,
            inputs=command.inputs,
        )
        yield publish(snapshot_request)
        snapshot = yield from wait(context, f"reply:{snapshot_request.message_id}", deadline)
        if snapshot is None:
            yield pending("snapshot_pending", version, "local_snapshot_unavailable")
            return "pending"
        work |= {"snapshot": snapshot, "human_decision_id": str(human_id)}
        policy = yield context.call_activity_with_retry(
            "case_activity",
            retry_options(),
            {"operation": "policy", **work},
        )
        if policy["action"] != "release_hold_simulated":
            yield pending("recovery_required", version, policy["reason"])
            return "pending"
    authorization_request = AuthorizationRequest(
        **envelope("authorization"),
        expected_record_version=version,
        inputs=command.inputs,
        policy_decision_id=policy["policy_id"],
        operation_id=operation_id(command.case_id),
        human_decision_id=human_id,
    )
    yield publish(authorization_request)
    authorization = yield from wait(
        context,
        f"reply:{authorization_request.message_id}",
        deadline,
    )
    if authorization is None:
        yield pending("authorization_pending", version, "local_authority_not_acknowledged")
        return "pending"
    receipt_message_id = yield context.call_activity_with_retry(
        "case_activity",
        retry_options(),
        {
            "operation": "execute",
            **common,
            "authorization_id": authorization["message_id"],
        },
    )
    ack = yield from wait(context, f"ack:{receipt_message_id}", deadline)
    if ack is None:
        yield pending("ExecutionPending", authorization["record_version"], "execution_unconfirmed")
        return "pending"
    return (
        "synthetic_hold_release_confirmed"
        if human_id is not None
        else "synthetic_hold_auto_release_confirmed"
    )


def retry_options():
    from azure.durable_functions import RetryOptions

    return RetryOptions(first_retry_interval_in_milliseconds=5000, max_number_of_attempts=3)
