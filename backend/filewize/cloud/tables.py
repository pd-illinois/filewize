import json
from datetime import UTC, datetime
from itertools import islice
from uuid import UUID

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from filewize.contracts import CaseCommand, CaseState, HumanDecisionRequest
from filewize.errors import CaseError
from filewize.protected_store import digest


class QueueProjection:
    def __init__(self, table):
        self.table = table

    def update(self, command: CaseCommand, state: str, version: int, reason: str, **extra):
        partition, key = str(command.examiner_id), str(command.case_id)
        for _attempt in range(3):
            entity = {
                "PartitionKey": partition,
                "RowKey": key,
                "command_id": str(command.message_id),
                "correlation_id": str(command.correlation_id),
                "record_version": version,
                "state": state,
                "reason": reason,
                "expires_at": command.expires_at.isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                "synthetic": True,
                **extra,
            }
            try:
                previous = self.table.get_entity(partition, key)
            except ResourceNotFoundError:
                try:
                    self.table.create_entity(entity)
                    return
                except ResourceExistsError:
                    continue
            if previous["record_version"] > version:
                return
            if previous["record_version"] == version and previous["state"] in {
                "Held",
                "HoldReleased",
            }:
                entity["state"] = previous["state"]
                entity["reason"] = previous["reason"]
            try:
                self.table.update_entity(
                    entity,
                    mode=UpdateMode.MERGE,
                    etag=previous.metadata["etag"],
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except ResourceModifiedError:
                continue
        raise CaseError("projection_concurrency_conflict", 503)

    def list_for(self, examiner: UUID):
        return [
            self.public(entity)
            for entity in islice(
                self.table.query_entities(
                    "PartitionKey eq @owner",
                    parameters={"owner": str(examiner)},
                    results_per_page=100,
                ),
                100,
            )
        ]

    def get_for(self, examiner: UUID, case_id: UUID):
        try:
            return self.table.get_entity(str(examiner), str(case_id))
        except ResourceNotFoundError as exc:
            raise CaseError("case_not_found", 404) from exc

    def supervisor_overview(self, now=None):
        now = now or datetime.now(UTC)
        states = dict.fromkeys(
            [state.value for state in CaseState] + ["local_ack_pending", "recovery_required"], 0
        )
        overdue = 0
        oldest_update = None
        # This dedicated project table contains synthetic projections, not ledger authority.
        for index, entity in enumerate(
            self.table.query_entities(
                "synthetic eq true",
                select=["state", "expires_at", "updated_at"],
                results_per_page=100,
            )
        ):
            if index >= 10_000:
                raise CaseError("supervisor_projection_limit_exceeded", 503)
            state = entity.get("state")
            if state not in states:
                raise CaseError("supervisor_projection_invalid", 503)
            try:
                deadline = datetime.fromisoformat(entity["expires_at"])
                updated = datetime.fromisoformat(entity["updated_at"])
                if deadline.tzinfo is None or updated.tzinfo is None:
                    raise ValueError("aware timestamps required")
            except (KeyError, TypeError, ValueError):
                raise CaseError("supervisor_projection_invalid", 503) from None
            states[state] += 1
            if state not in {"Held", "HoldReleased"} and deadline <= now:
                overdue += 1
            if oldest_update is None or updated < oldest_update:
                oldest_update = updated
        return {
            "scope": "project_synthetic_projection",
            "observed_at": now.isoformat(),
            "oldest_projection_update": oldest_update.isoformat() if oldest_update else None,
            "case_count": sum(states.values()),
            "states": states,
            "exceptions": {
                "recovery_required": states["recovery_required"],
                "awaiting_examiner": states["NeedsExaminerReview"],
                "awaiting_taxpayer": states["AwaitingTaxpayer"],
                "overdue_nonterminal": overdue,
            },
            "metrics": dict.fromkeys(
                [
                    "fraud_losses",
                    "false_positives",
                    "release_delay",
                    "call_trends",
                    "model_drift",
                    "disparate_impact",
                    "appeals",
                    "reversals",
                ],
                "unavailable",
            ),
            "business_acknowledgment": "not_inferred",
        }

    @staticmethod
    def public(entity):
        allowed = {
            "record_version",
            "state",
            "reason",
            "expires_at",
            "updated_at",
            "synthetic",
            "last_decision_id",
            "last_decision_outcome",
            "risk_status",
            "risk_score",
            "document_status",
            "proofing_status",
            "proofing_source",
            "return_challenge_status",
        }
        return {
            "case_id": entity["RowKey"],
            **{key: entity[key] for key in allowed if key in entity},
        }


class ExaminerOutbox:
    def __init__(self, table):
        self.table = table

    def get(self, examiner, request_id):
        try:
            entity = self.table.get_entity(str(examiner), str(request_id))
        except ResourceNotFoundError:
            return None
        return HumanDecisionRequest.model_validate_json(entity["payload"])

    def stage(self, request: HumanDecisionRequest):
        content = request.model_dump(mode="json")
        # A retry key binds intent, not the timestamp generated for a later HTTP attempt.
        intent = {
            key: value for key, value in content.items() if key not in {"created_at", "expires_at"}
        }
        entity = {
            "PartitionKey": str(request.actor_id),
            "RowKey": str(request.message_id),
            "case_id": str(request.case_id),
            "payload": json.dumps(content),
            "intent_hash": digest(intent),
            "state": "pending",
        }
        try:
            self.table.create_entity(entity)
        except ResourceExistsError:
            prior = self.table.get_entity(entity["PartitionKey"], entity["RowKey"])
            if prior["intent_hash"] != entity["intent_hash"]:
                raise CaseError("idempotency_key_reused") from None
            return HumanDecisionRequest.model_validate_json(prior["payload"])
        return request

    def list_for(self, examiner: UUID):
        return [
            {
                "request_id": entity["RowKey"],
                "case_id": entity["case_id"],
                "delivery": entity["state"],
            }
            for entity in islice(
                self.table.query_entities(
                    "PartitionKey eq @owner",
                    parameters={"owner": str(examiner)},
                    results_per_page=100,
                ),
                100,
            )
        ]

    def flush(self, sender, now=None):
        now = now or datetime.now(UTC)
        for entity in self.table.query_entities(
            "state eq @pending",
            parameters={"pending": "pending"},
            results_per_page=100,
        ):
            request = HumanDecisionRequest.model_validate_json(entity["payload"])
            if request.expires_at <= now:
                entity["state"] = "expired"
            else:
                sender(request)
                entity["state"] = "published"
            self.table.update_entity(
                entity,
                mode=UpdateMode.MERGE,
                etag=entity.metadata["etag"],
                match_condition=MatchConditions.IfNotModified,
            )
