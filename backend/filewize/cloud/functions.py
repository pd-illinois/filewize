import logging
from datetime import UTC, datetime
from itertools import islice
from typing import Annotated
from uuid import UUID

import azure.durable_functions as df
import azure.functions as func
from pydantic import Field, TypeAdapter, ValidationError

from filewize.cloud.activities import reconcile, run_activity
from filewize.cloud.orchestration import orchestrate
from filewize.cloud.policy import operation_id, stable_id
from filewize.cloud.runtime import cloud_runtime
from filewize.contracts import (
    CaseCommand,
    ExecutionAuthorized,
    ExecutionReceipt,
    HumanDecisionRecorded,
    ReconcileRequest,
    ResultAcknowledgment,
    SimulatedReceipt,
    SnapshotReady,
)
from filewize.errors import CaseError

logger = logging.getLogger("filewize.cloud")
logging.getLogger("azure").setLevel(logging.WARNING)
app = df.DFApp()
incoming = TypeAdapter(
    Annotated[
        CaseCommand
        | SnapshotReady
        | ExecutionAuthorized
        | ResultAcknowledgment
        | HumanDecisionRecorded
        | ReconcileRequest,
        Field(discriminator="kind"),
    ]
)


async def route(runtime, client, message):
    now = datetime.now(UTC)
    if message.created_at > now or message.expires_at <= now:
        raise CaseError("cloud_message_expired")
    if isinstance(message, CaseCommand):
        runtime.store.put(
            "command",
            message.message_id,
            {
                "command": message.model_dump(mode="json"),
            },
        )
        runtime.projection.update(
            message,
            "local_ack_pending",
            1,
            "workflow_start_pending",
        )
        marker = runtime.store.blob("command", message.message_id)
        lease = marker.acquire_lease(lease_duration=30)
        try:
            status = await client.get_status(str(message.message_id))
            if status:
                logger.info("cloud_workflow_found instance_id=%s", message.message_id)
                return
            metadata = marker.get_blob_properties(lease=lease).metadata
            if metadata.get("start_attempted") == "true":
                runtime.projection.update(
                    message,
                    "recovery_required",
                    1,
                    "workflow_start_uncertain",
                )
                raise CaseError("workflow_start_uncertain", 503)
            marker.set_blob_metadata({"start_attempted": "true"}, lease=lease)
            await client.start_new(
                "case_orchestration",
                instance_id=str(message.message_id),
                client_input=message.model_dump(mode="json"),
            )
            logger.info("cloud_workflow_start_requested instance_id=%s", message.message_id)
        finally:
            lease.release()
        return
    command_record = (
        runtime.store.get("command", message.command_id) if hasattr(message, "command_id") else None
    )
    if isinstance(message, ResultAcknowledgment):
        sent = runtime.store.get("command", message.result_id)
        command = CaseCommand.model_validate(sent["command"])
    else:
        command = CaseCommand.model_validate(command_record["command"])
        sent = None
    if message.case_id != command.case_id or message.correlation_id != command.correlation_id:
        raise CaseError("cloud_reply_binding_mismatch")
    instance_id = str(command.message_id)
    if isinstance(message, ReconcileRequest):
        if message.operation_id != operation_id(message.case_id):
            raise CaseError("operation_id_mismatch")
        reconcile(runtime, message, command)
        return
    if isinstance(message, ResultAcknowledgment):
        if sent["message"]["case_id"] != str(message.case_id):
            raise CaseError("acknowledgment_binding_mismatch")
        event_name = f"ack:{message.result_id}"
        if sent["message"].get("kind") == "execution.receipted.v1":
            notification = ExecutionReceipt.model_validate(sent["message"])
            receipt = SimulatedReceipt.model_validate(
                runtime.store.get("receipt", notification.receipt_id)
            )
            original_id = stable_id(receipt.authorization_id, "receipt")
            original = ExecutionReceipt.model_validate(
                runtime.store.get("command", original_id)["message"]
            )
            if (
                receipt.case_id != command.case_id
                or receipt.operation_id != operation_id(command.case_id)
                or original.message_id != original_id
            ):
                raise CaseError("acknowledgment_binding_mismatch")
            for delivery in (notification, original):
                if (
                    delivery.case_id != command.case_id
                    or delivery.correlation_id != command.correlation_id
                    or delivery.command_id != command.message_id
                    or delivery.operation_id != receipt.operation_id
                    or delivery.receipt_id != receipt.operation_id
                ):
                    raise CaseError("acknowledgment_binding_mismatch")
            event_name = f"ack:{original_id}"
        if sent["target_state"]:
            runtime.projection.update(
                command,
                sent["target_state"],
                message.record_version,
                "local_ledger_acknowledged",
            )
    elif isinstance(message, HumanDecisionRecorded):
        state = (
            "recovery_required"
            if message.outcome == "rejected"
            else "Held"
            if message.action == "retain_hold"
            else "DecisionRecorded"
        )
        runtime.projection.update(
            command,
            state,
            message.record_version,
            message.reason,
            last_decision_id=str(message.request_id),
            last_decision_outcome=message.outcome,
        )
        event_name = "examiner_decision"
    else:
        request = runtime.store.get("command", message.request_id)["message"]
        if request["case_id"] != str(message.case_id):
            raise CaseError("reply_request_binding_mismatch")
        if isinstance(message, SnapshotReady):
            if (
                request["kind"] != "case.snapshot-requested.v1"
                or message.snapshot_id != message.request_id
                or message.record_version != request["expected_record_version"]
            ):
                raise CaseError("snapshot_reply_invalid")
        elif isinstance(message, ExecutionAuthorized):
            if (
                request["kind"] != "execution.authorization-requested.v1"
                or str(message.operation_id) != request["operation_id"]
                or str(message.policy_decision_id) != request["policy_decision_id"]
                or message.inputs != command.inputs
            ):
                raise CaseError("authorization_reply_invalid")
            runtime.projection.update(
                command,
                "ExecutionPending",
                message.record_version,
                "execution_unconfirmed",
            )
        event_name = f"reply:{message.request_id}"
    status = await client.get_status(instance_id)
    if not status:
        raise CaseError("workflow_not_available", 503)
    await client.raise_event(instance_id, event_name, message.model_dump(mode="json"))


async def monitor(runtime, client, now=None):
    now = now or datetime.now(UTC)
    rows = runtime.projection.table.query_entities(
        "state ne @released and state ne @held and state ne @recovery",
        parameters={"released": "HoldReleased", "held": "Held", "recovery": "recovery_required"},
        results_per_page=100,
    )
    for row in islice(rows, 100):
        state = await client.get_status(row["command_id"])
        status = str(state.runtime_status.value) if state else "NotFound"
        expired = datetime.fromisoformat(row["expires_at"]) <= now
        if expired or status in {"Failed", "Terminated", "Canceled"}:
            command = CaseCommand.model_validate(
                runtime.store.get("command", UUID(row["command_id"]))["command"]
            )
            runtime.projection.update(
                command,
                "recovery_required",
                row["record_version"],
                "workflow_deadline_expired" if expired else "workflow_failed",
            )


@app.service_bus_queue_trigger(
    arg_name="message",
    queue_name="%FILEWIZE_COMMAND_QUEUE%",
    connection="ServiceBusConnection",
)
@app.durable_client_input(client_name="client")
async def command_received(message: func.ServiceBusMessage, client):
    body = message.get_body()
    if len(body) > 65536:
        raise CaseError("message_too_large")
    try:
        parsed = incoming.validate_json(body)
    except ValidationError:
        raise CaseError("invalid_cloud_contract") from None
    if str(message.message_id) != str(parsed.message_id) or str(message.correlation_id) != str(
        parsed.correlation_id
    ):
        raise CaseError("transport_metadata_mismatch")
    logger.info("cloud_message_received message_id=%s kind=%s", parsed.message_id, parsed.kind)
    with cloud_runtime() as runtime:
        await route(runtime, client, parsed)
    logger.info("cloud_message_recorded message_id=%s", parsed.message_id)


@app.orchestration_trigger(context_name="context")
def case_orchestration(context: df.DurableOrchestrationContext):
    return (yield from orchestrate(context))


@app.activity_trigger(input_name="activity_input")
def case_activity(activity_input: dict):
    with cloud_runtime() as runtime:
        return run_activity(runtime, activity_input["operation"], activity_input)


@app.timer_trigger(
    schedule="0 */5 * * * *",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
@app.durable_client_input(client_name="client")
async def workflow_recovery_monitor(timer: func.TimerRequest, client):
    with cloud_runtime() as runtime:
        await monitor(runtime, client)
