"""Leased, uncertain-aware status outbox accessed through the exclusive hired queue."""

import os
from datetime import timedelta
from uuid import uuid4, uuid5

from filewize_agents.colleague import CLAIM_SUBMITTED_NOTICE

from filewize.agent_delivery import input_digest, reconcile_work
from filewize.errors import CaseError


def current_notice(connection, service, event_id, now):
    meta = connection.execute(
        "SELECT w.case_id FROM colleague_status_outbox n JOIN agent_delivery_work w "
        "ON w.work_id=n.work_id WHERE n.event_id=%s",
        (event_id,),
    ).fetchone()
    if not meta:
        raise CaseError("colleague_notice_not_found", 404)
    case = connection.execute(
        "SELECT * FROM cases WHERE case_id=%s FOR UPDATE", (meta["case_id"],)
    ).fetchone()
    row = connection.execute(
        "SELECT n.*,w.inputs,w.input_digest,w.record_version,w.status AS work_status,"
        "w.reason AS work_reason,w.examiner_id AS work_examiner_id,"
        "w.role,w.expires_at,w.task_id,t.lease_until,"
        "d.expires_at AS dispatch_expires_at "
        "FROM colleague_status_outbox n JOIN agent_delivery_work w ON w.work_id=n.work_id "
        "LEFT JOIN agent_tasks t ON t.task_id=w.task_id "
        "LEFT JOIN agent_dispatches d ON d.dispatch_id=w.dispatch_id "
        "WHERE n.event_id=%s FOR UPDATE OF n,w",
        (event_id,),
    ).fetchone()
    same_assignment = row["examiner_id"] == case["examiner_id"] == service.binding.manager_id
    submission = row["reason"] == CLAIM_SUBMITTED_NOTICE
    if not submission and same_assignment:
        work = {**row, "status": row["work_status"], "reason": row["work_reason"]}
        if reconcile_work(connection, case, work, now) == "blocked":
            current = connection.execute(
                "SELECT status,reason FROM agent_delivery_work WHERE work_id=%s", (row["work_id"],)
            ).fetchone()
            row["work_status"], row["work_reason"] = current["status"], current["reason"]
    valid = (
        row["role"] == "FraudScoring"
        and same_assignment
        and row["inputs"] == case["inputs"]
        and row["input_digest"] == input_digest(connection, case)
        and row["record_version"] == case["record_version"]
    )
    if submission:
        # An arrival notice describes the original event, not the current work status.
        valid = (
            valid
            and os.environ.get("FILEWIZE_FRAUD_SUBMISSION_NOTICES_ENABLED") == "true"
            and row["status"] == "queued"
            and row["work_examiner_id"] == row["examiner_id"]
            and row["event_id"] == uuid5(row["work_id"], "queued")
        )
    else:
        valid = (
            valid
            and row["status"] == row["work_status"]
            and row["reason"] == row["work_reason"]
            and (row["status"] != "started" or row["executor_id"] == service.binding.workload_id)
        )
    return row, case, valid


def status_operation(connection, service, request, now):
    if request.command.name == "notice_next":
        if not service._request(connection, request, None, service.binding.workload_id, now):
            return {"notice": None, "duplicate_request": True}
        candidate = connection.execute(
            "SELECT event_id FROM colleague_status_outbox WHERE examiner_id=%s "
            "AND send_state IN ('pending','sending','uncertain') "
            "AND (next_attempt_at IS NULL OR next_attempt_at<=%s) "
            "AND (sending_at IS NULL OR sending_at<=%s) "
            "ORDER BY created_at,event_id LIMIT 1",
            (service.binding.manager_id, now, now - timedelta(seconds=30)),
        ).fetchone()
        if not candidate:
            return {"notice": None}
        row, case, valid = current_notice(connection, service, candidate["event_id"], now)
        if row["send_state"] not in {"pending", "sending", "uncertain"} or (
            row["sending_at"] and row["sending_at"] > now - timedelta(seconds=30)
        ):
            return {"notice": None}
        if not valid or row["attempts"] >= 5:
            connection.execute(
                "UPDATE colleague_status_outbox SET send_state='blocked',"
                "delivery_reason=%s WHERE event_id=%s",
                (
                    "stale_or_superseded" if not valid else "notification_attempts_exhausted",
                    row["event_id"],
                ),
            )
            return {"notice": None, "blocked": True}
        mode = "send" if row["send_state"] == "pending" else "reconcile"
        token = uuid4()
        connection.execute(
            "UPDATE colleague_status_outbox SET send_state=%s,send_token=%s,sending_at=%s,"
            "attempts=attempts+1 WHERE event_id=%s",
            ("sending" if mode == "send" else "uncertain", token, now, row["event_id"]),
        )
        return {
            "notice": {
                "event_id": str(row["event_id"]),
                "token": str(token),
                "mode": mode,
                "reference": case["claim_reference"],
                "status": row["status"],
                "reason": row["reason"],
                "executor_id": str(row["executor_id"]) if row["executor_id"] else None,
                "record_version": row["record_version"],
                "input_digest": row["input_digest"],
            }
        }
    receipt = request.notice
    row, _, valid = current_notice(connection, service, receipt.event_id, now)
    if row["send_token"] != receipt.token or row["send_state"] not in {
        "sending",
        "uncertain",
        "sent",
    }:
        raise CaseError("colleague_notice_stale", 409)
    if request.command.name == "notice_check":
        if (
            not valid
            or row["send_state"] == "sent"
            or row["sending_at"] is None
            or row["sending_at"] <= now - timedelta(seconds=30)
        ):
            raise CaseError("colleague_notice_lease_expired", 409)
        return {"current": True}
    state = {"sent": "sent", "uncertain": "uncertain", "retry": "pending", "blocked": "blocked"}[
        receipt.outcome
    ]
    if row["send_state"] == "sent":
        if state != "sent" or row["provider_id"] != receipt.provider_id:
            raise CaseError("colleague_notice_receipt_conflict", 409)
        return {"recorded": True}
    # A reconciliation miss never authorizes another POST.
    if row["send_state"] == "uncertain" and state == "pending":
        raise CaseError("colleague_notice_uncertain_retry_forbidden", 409)
    connection.execute(
        "UPDATE colleague_status_outbox SET send_state=%s,provider_id=%s,"
        "next_attempt_at=%s,sending_at=NULL,delivery_reason=%s WHERE event_id=%s",
        (state, receipt.provider_id, now + timedelta(seconds=30), receipt.outcome, row["event_id"]),
    )
    return {"recorded": True}
