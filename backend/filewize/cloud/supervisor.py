import json
from datetime import UTC, datetime, timedelta
from itertools import islice
from uuid import UUID, uuid4, uuid5

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.data.tables import UpdateMode

from filewize.errors import CaseError
from filewize.protected_store import digest
from filewize.supervisor import ACTIVE_STATES, SupervisorCommand, SupervisorSnapshot


class SupervisorProjection:
    """A project-isolated outbound exchange, not a second case authority."""

    def __init__(self, table, store, project_id, *, reassignment_enabled=False):
        self.table, self.store, self.project_id = table, store, project_id
        self.partition = str(project_id)
        self.reassignment_enabled = reassignment_enabled

    def get(self, key):
        try:
            return self.table.get_entity(self.partition, key)
        except ResourceNotFoundError:
            if key.startswith("case|"):
                raise CaseError("case_not_found", 404) from None
            raise CaseError("supervisor_projection_pending", 503) from None

    def rows(self, kind, *, limit=10000, extra="", parameters=None):
        values = list(
            islice(
                self.table.query_entities(
                    "PartitionKey eq @project and kind eq @kind" + extra,
                    parameters={"project": self.partition, "kind": kind, **(parameters or {})},
                    results_per_page=100,
                ),
                limit + 1,
            )
        )
        if len(values) > limit:
            raise CaseError("supervisor_projection_limit_exceeded", 503)
        return values

    def require_owner(self, subject, case_id):
        row = self.get(f"case|{case_id}")
        if row["owner"] != str(subject):
            raise CaseError("case_not_found", 404)
        if row["fence"]:
            raise CaseError("assignment_handoff_pending", 503)
        return row

    def owned(self, subject, case_id):
        try:
            row = self.table.get_entity(self.partition, f"case|{case_id}")
        except ResourceNotFoundError:
            # Unreplicated rows confer no assignment authority.
            return False
        return row["owner"] == str(subject) and not row["fence"]

    def snapshot(self, case_id):
        row = self.get(f"case|{case_id}")
        value = self.store.get("supervisor_snapshot", UUID(row["reference"]))
        if digest(value) != row["sha256"]:
            raise CaseError("supervisor_snapshot_digest_mismatch")
        snapshot = SupervisorSnapshot.model_validate(value)
        if (
            snapshot.project_id != self.project_id
            or snapshot.submission.case.case_id != case_id
            or str(snapshot.submission.examiner_id) != row["owner"]
            or snapshot.submission.case.record_version != row["version"]
        ):
            raise CaseError("supervisor_snapshot_binding_mismatch")
        return snapshot

    def audit_read(self, actor, case_id, action, document_id=None):
        self.table.create_entity(
            {
                "PartitionKey": self.partition,
                "RowKey": f"audit|{uuid4()}",
                "kind": "audit",
                "actor": str(actor),
                "case_id": str(case_id),
                "action": action,
                "document_id": str(document_id) if document_id else "",
                "occurred_at": datetime.now(UTC).isoformat(),
            }
        )

    def cases(self, *, after=None, state=None, examiner_id=None, reference=None, escalated=False):
        clauses, parameters = "", {}
        if after:
            clauses += " and RowKey gt @after"
            parameters["after"] = f"case|{UUID(after)}"
        if state:
            clauses += " and state eq @state"
            parameters["state"] = state
        if examiner_id:
            clauses += " and owner eq @owner"
            parameters["owner"] = str(examiner_id)
        if reference:
            clauses += " and claim_reference eq @reference"
            parameters["reference"] = reference
        if escalated:
            clauses += " and open_escalations gt @zero"
            parameters["zero"] = 0
        rows = list(
            islice(
                self.table.query_entities(
                    "PartitionKey eq @project and kind eq @kind" + clauses,
                    parameters={"project": self.partition, "kind": "case", **parameters},
                    results_per_page=51,
                ),
                51,
            )
        )
        return {
            "cases": [self.summary(row) for row in rows[:50]],
            "next": rows[49]["case_id"] if len(rows) > 50 else None,
            "scope": self.partition,
            **self.freshness(),
        }

    @staticmethod
    def summary(row):
        return {
            **json.loads(row["summary"]),
            "handoff_pending": bool(row["fence"]),
            "intervention_pending": bool(row["pending_request"]),
        }

    def freshness(self):
        heartbeat = self.get("sync")
        synced_at = datetime.fromisoformat(heartbeat["synced_at"])
        return {
            "observed_at": datetime.now(UTC).isoformat(),
            "last_successful_sync": synced_at.isoformat(),
            "replication_stale": datetime.now(UTC) - synced_at > timedelta(seconds=60),
        }

    def overview(self):
        rows = self.rows("case")
        summaries = [self.summary(row) for row in rows]
        states, workload = {}, {}
        open_escalations = 0
        now = datetime.now(UTC)
        expired = followup = pending = 0
        for item in summaries:
            state = item["state"]
            states[state] = states.get(state, 0) + 1
            open_escalations += item["open_escalations"]
            followup += int(item["assignment_follow_up"])
            pending += int(item["handoff_pending"])
            expired += int(
                state in ACTIVE_STATES
                and datetime.fromisoformat(item["operational_deadline"]) <= now
            )
            member = workload.setdefault(
                item["examiner_id"],
                {
                    "examiner_id": item["examiner_id"],
                    "name": item["examiner_name"],
                    "active": 0,
                    "total": 0,
                    "escalations": 0,
                },
            )
            member["active"] += int(state in ACTIVE_STATES)
            member["total"] += 1
            member["escalations"] += item["open_escalations"]
        return {
            "scope": self.partition,
            "case_count": len(rows),
            "states": states,
            "open_escalations": open_escalations,
            "workload": list(workload.values()),
            "attention": {
                "expired_workflow_windows": expired,
                "assignment_follow_up": followup,
                "pending_handoffs": pending,
            },
            "metrics": {
                key: "unavailable"
                for key in (
                    "fraud_losses",
                    "false_positives",
                    "release_delay",
                    "calls",
                    "drift",
                    "disparate_impact",
                    "appeals",
                    "reversals",
                )
            },
            **self.freshness(),
        }

    def roster(self):
        row = self.get("roster")
        deadline = datetime.fromisoformat(row["expires_at"])
        if deadline <= datetime.now(UTC):
            raise CaseError("examiner_roster_stale", 503)
        return json.loads(row["members"])

    def stage(self, actor, role, case_id, intent):
        key = f"command|{intent.request_id}"
        try:
            existing = self.table.get_entity(self.partition, key)
        except ResourceNotFoundError:
            existing = None
        if existing:
            prior = SupervisorCommand.model_validate_json(existing["payload"])
            if (
                prior.actor_id != actor
                or prior.actor_role != role
                or prior.case_id != case_id
                or prior.intent != intent
            ):
                raise CaseError("idempotency_key_reused")
            return self.result(existing)
        row = self.get(f"case|{case_id}")
        if role == "Examiner":
            self.require_owner(actor, case_id)
        if (intent.action == "escalate") != (role == "Examiner"):
            raise CaseError("role_not_permitted", 403)
        if row["fence"]:
            raise CaseError("assignment_handoff_pending")
        if row["pending_request"]:
            raise CaseError("supervisor_request_pending")
        if row["version"] != intent.expected_record_version:
            raise CaseError("stale_record_version")
        if row["state"] not in ACTIVE_STATES:
            raise CaseError("supervisor_case_not_actionable")
        fresh = self.freshness()
        if fresh["replication_stale"]:
            raise CaseError("supervisor_projection_stale", 503)
        if intent.action == "reassign":
            if not self.reassignment_enabled:
                raise CaseError("supervisor_reassignment_not_activated")
            eligible = {entry["examiner_id"] for entry in self.roster()}
            if str(intent.target_examiner_id) not in eligible:
                raise CaseError("target_examiner_ineligible")
        now = datetime.now(UTC)
        command = SupervisorCommand(
            project_id=self.project_id,
            actor_id=actor,
            actor_role=role,
            case_id=case_id,
            created_at=now,
            expires_at=now + timedelta(minutes=5),
            intent=intent,
        )
        entity = {
            "PartitionKey": self.partition,
            "RowKey": key,
            "kind": "command",
            "actor": str(actor),
            "case_id": str(case_id),
            "status": "pending",
            "payload": command.model_dump_json(),
            "result": "",
        }
        change = {
            "PartitionKey": self.partition,
            "RowKey": row["RowKey"],
            "fence": str(intent.request_id) if intent.action == "reassign" else "",
            "pending_request": str(intent.request_id),
        }
        # Intent and old-owner fence are admitted atomically in one project partition.
        self.table.submit_transaction(
            [
                ("create", entity),
                (
                    "update",
                    change,
                    {
                        "mode": UpdateMode.MERGE,
                        "etag": row.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                ),
            ]
        )
        return self.result(entity)

    @staticmethod
    def result(row):
        return {
            "request_id": row["RowKey"].split("|")[1],
            **(
                json.loads(row["result"])
                if row["result"]
                else {"status": "pending_local_ack", "code": "awaiting_authoritative_ledger"}
            ),
        }

    def request_status(self, actor, request_id):
        row = self.get(f"command|{request_id}")
        if row["actor"] != str(actor):
            raise CaseError("supervisor_request_not_found", 404)
        return self.result(row)

    def publish(self, snapshot, *, acknowledgment=None):
        if snapshot.project_id != self.project_id:
            raise CaseError("supervisor_scope_mismatch", 403)
        value = snapshot.model_dump(mode="json")
        sha = digest(value)
        case = snapshot.submission.case
        reference = uuid5(case.case_id, f"supervisor:{sha}")
        key = f"case|{case.case_id}"
        try:
            previous = self.table.get_entity(self.partition, key)
        except ResourceNotFoundError:
            previous = None
        if (
            previous
            and previous["pending_request"]
            and (
                acknowledgment is None
                or previous["pending_request"] != acknowledgment[0]["RowKey"].split("|")[1]
            )
        ):
            return False
        if previous and previous["version"] > case.record_version:
            raise CaseError("supervisor_projection_regression")
        if previous is None or previous["sha256"] != sha:
            self.store.put("supervisor_snapshot", reference, value)
        summary = {
            **case.model_dump(mode="json"),
            "examiner_id": str(snapshot.submission.examiner_id),
            "examiner_name": snapshot.examiner_name,
            "operational_deadline": snapshot.operational_deadline.isoformat(),
            "assignment_follow_up": snapshot.assignment_follow_up,
            "open_escalations": sum(
                item["status"] in {"requested", "under_review"} for item in snapshot.escalations
            ),
        }
        entity = {
            "PartitionKey": self.partition,
            "RowKey": key,
            "kind": "case",
            "case_id": str(case.case_id),
            "owner": str(snapshot.submission.examiner_id),
            "version": case.record_version,
            "open_escalations": sum(
                item["status"] in {"requested", "under_review"} for item in snapshot.escalations
            ),
            "state": str(case.state),
            "claim_reference": case.claim_reference,
            "fence": "",
            "pending_request": "",
            "reference": str(reference),
            "sha256": sha,
            "summary": json.dumps(summary, separators=(",", ":")),
        }
        operations = [
            ("create", entity)
            if previous is None
            else (
                "update",
                entity,
                {
                    "mode": UpdateMode.REPLACE,
                    "etag": previous.metadata["etag"],
                    "match_condition": MatchConditions.IfNotModified,
                },
            )
        ]
        if acknowledgment:
            request, result = acknowledgment
            operations.append(
                (
                    "update",
                    {
                        "PartitionKey": self.partition,
                        "RowKey": request["RowKey"],
                        "status": "acknowledged",
                        "result": json.dumps(result),
                    },
                    {
                        "mode": UpdateMode.MERGE,
                        "etag": request.metadata["etag"],
                        "match_condition": MatchConditions.IfNotModified,
                    },
                )
            )
        self.table.submit_transaction(operations)
        return True

    def heartbeat(self):
        self.table.upsert_entity(
            {
                "PartitionKey": self.partition,
                "RowKey": "sync",
                "kind": "sync",
                "synced_at": datetime.now(UTC).isoformat(),
            }
        )


def synchronize(ledger, projection, names=None):
    with ledger.database.transaction() as connection:
        acquired = connection.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS acquired",
            (f"supervisor-sync:{projection.project_id}",),
        ).fetchone()["acquired"]
        if not acquired:
            raise CaseError("supervisor_sync_already_running", 503)
        _synchronize(ledger, projection, names)


def _synchronize(ledger, projection, names):
    pending = projection.rows(
        "command", limit=1000, extra=" and status eq @status", parameters={"status": "pending"}
    )
    for request in pending:
        command = SupervisorCommand.model_validate_json(request["payload"])
        if str(command.intent.request_id) != request["RowKey"].split("|")[1]:
            raise CaseError("supervisor_request_binding_mismatch")
        result = ledger.apply(command)
        snapshots = ledger.snapshots(names)
        snapshot = next(
            (item for item in snapshots if item.submission.case.case_id == command.case_id), None
        )
        if snapshot is None:
            raise CaseError("supervisor_case_projection_missing", 503)
        if not projection.publish(snapshot, acknowledgment=(request, result)):
            raise CaseError("assignment_handoff_pending", 503)
    for snapshot in ledger.snapshots(names):
        projection.publish(snapshot)
    projection.heartbeat()
