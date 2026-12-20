"""Explicit, exact-destination Planner work with no automatic POST retries."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

from .colleague import REFERENCE
from .colleague_graph import GraphFailure, graph_json, graph_pages


class PlannerUncertain(GraphFailure):
    pass


class PlannerPartial(GraphFailure):
    pass


@dataclass(frozen=True)
class PlannerDestination:
    group_id: UUID
    plan_id: str
    bucket_id: str
    report_origin: str


@dataclass(frozen=True)
class PlannerRequest:
    request_id: UUID
    case_id: UUID
    case_version: int
    manager_id: UUID
    reference: str
    report_url: str
    assignee_id: UUID
    instruction: str


@dataclass(frozen=True)
class PlannerGrant:
    request_id: UUID
    case_id: UUID
    case_version: int
    manager_id: UUID
    agent_user_id: UUID
    destination: PlannerDestination
    request_digest: str


class Planner:
    def __init__(self, graph, *, destination: PlannerDestination, authorize, effects):
        self.graph, self.destination = graph, destination
        self.authorize, self.effects = authorize, effects

    def _intent(self, request):
        parsed, origin = urlsplit(request.report_url), urlsplit(self.destination.report_origin)
        if (
            not request.instruction.strip()
            or len(request.instruction) > 4000
            or not re.fullmatch(REFERENCE, request.reference)
            or parsed.scheme != "https"
            or parsed.netloc != origin.netloc
            or origin.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port not in {None, 443}
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith(origin.path.rstrip("/") + "/")
        ):
            raise GraphFailure("planner_explicit_protected_report_request_required")
        return hashlib.sha256(
            json.dumps(
                {"request": asdict(request), "destination": asdict(self.destination)},
                default=str,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    async def _grant(self, request, intent, phase):
        grant = await self.authorize(request, phase=phase, request_digest=intent)
        if not isinstance(grant, PlannerGrant) or (
            grant.request_id != request.request_id
            or grant.case_id != request.case_id
            or grant.case_version != request.case_version
            or grant.manager_id != request.manager_id
            or grant.destination != self.destination
            or grant.request_digest != intent
            or grant.agent_user_id != self.graph.user_id
            or grant.agent_user_id == grant.manager_id
        ):
            raise GraphFailure("planner_grant_mismatch")
        return grant

    async def _access(self, request, grant):
        destination = self.destination
        group_id = str(destination.group_id)
        group = graph_json(
            await self.graph.request("GET", f"/v1.0/groups/{group_id}?$select=id,groupTypes")
        )
        if group.get("id") != group_id or "Unified" not in group.get("groupTypes", []):
            raise GraphFailure("planner_group_not_approved")
        for user in dict.fromkeys((grant.agent_user_id, request.manager_id, request.assignee_id)):
            path = (
                "/v1.0/me/checkMemberGroups"
                if user == grant.agent_user_id
                else (f"/v1.0/users/{user}/checkMemberGroups")
            )
            member = graph_json(
                await self.graph.request("POST", path, json={"groupIds": [group_id]})
            )
            if member.get("value") != [group_id]:
                raise GraphFailure("planner_membership_intersection_required")
        plan = graph_json(
            await self.graph.request(
                "GET", f"/v1.0/planner/plans/{quote(destination.plan_id, safe='')}"
            )
        )
        bucket = graph_json(
            await self.graph.request(
                "GET", f"/v1.0/planner/buckets/{quote(destination.bucket_id, safe='')}"
            )
        )
        if (
            plan.get("id") != destination.plan_id
            or plan.get("owner") != group_id
            or bucket.get("id") != destination.bucket_id
            or bucket.get("planId") != destination.plan_id
        ):
            raise GraphFailure("planner_destination_mismatch")

    @staticmethod
    def _title(request):
        return f"Fraud follow-up {request.reference} [FW:{request.request_id}]"

    async def create(self, request: PlannerRequest):
        intent = self._intent(request)
        grant = await self._grant(request, intent, "read")
        await self._access(request, grant)
        await self.effects.begin(request.request_id, intent)
        await self._grant(request, intent, "write")
        try:
            response = await self.graph.request(
                "POST",
                "/v1.0/planner/tasks",
                json={
                    "planId": self.destination.plan_id,
                    "bucketId": self.destination.bucket_id,
                    "title": self._title(request),
                    "assignments": {
                        str(request.assignee_id): {
                            "@odata.type": "#microsoft.graph.plannerAssignment",
                            "orderHint": " !",
                        }
                    },
                },
            )
        except (httpx.RequestError, GraphFailure):
            await self.effects.record(request.request_id, state="uncertain")
            raise PlannerUncertain("planner_create_outcome_unknown") from None
        if response.status_code != 201:
            state = "blocked" if 400 <= response.status_code < 500 else "uncertain"
            await self.effects.record(request.request_id, state=state)
            if state == "uncertain":
                raise PlannerUncertain("planner_create_outcome_unknown")
            raise GraphFailure("planner_create_rejected")
        try:
            created = response.json()
        except ValueError:
            created = None
        task_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(task_id, str) or not 1 <= len(task_id) <= 200:
            await self.effects.record(request.request_id, state="uncertain")
            raise PlannerUncertain("planner_create_id_missing")
        await self.effects.record(request.request_id, state="partial", provider_id=task_id)
        return await self._details(request, intent, task_id)

    async def _details(self, request, intent, task_id):
        await self._grant(request, intent, "details")
        path = f"/v1.0/planner/tasks/{quote(task_id, safe='')}/details"
        details = graph_json(await self.graph.request("GET", path))
        description = f"Protected case working report: {request.report_url}"
        if details.get("description") == description:
            await self.effects.record(request.request_id, state="completed", provider_id=task_id)
            return {"task_id": task_id, "state": "completed"}
        etag = details.get("@odata.etag")
        if details.get("description") or not isinstance(etag, str) or not etag:
            raise PlannerPartial("planner_details_conflict_task_preserved")
        await self._grant(request, intent, "details_write")
        try:
            response = await self.graph.request(
                "PATCH", path, headers={"If-Match": etag}, json={"description": description}
            )
        except (httpx.RequestError, GraphFailure):
            raise PlannerPartial("planner_details_outcome_unconfirmed_task_preserved") from None
        if response.status_code != 204:
            raise PlannerPartial("planner_details_failed_task_preserved")
        verified = graph_json(await self.graph.request("GET", path))
        if verified.get("description") != description:
            raise PlannerPartial("planner_details_readback_unconfirmed")
        await self.effects.record(request.request_id, state="completed", provider_id=task_id)
        return {"task_id": task_id, "state": "completed"}

    async def reconcile(self, request: PlannerRequest):
        intent = self._intent(request)
        grant = await self._grant(request, intent, "reconcile")
        await self._access(request, grant)
        tasks = await graph_pages(
            self.graph, f"/v1.0/planner/plans/{quote(self.destination.plan_id, safe='')}/tasks"
        )
        matches = [
            task
            for task in tasks
            if (
                task.get("title") == self._title(request)
                and task.get("planId") == self.destination.plan_id
                and task.get("bucketId") == self.destination.bucket_id
                and str(request.assignee_id) in task.get("assignments", {})
            )
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("id"), str):
            raise PlannerUncertain("planner_reconciliation_unresolved_no_new_task_created")
        task_id = matches[0]["id"]
        await self.effects.record(request.request_id, state="partial", provider_id=task_id)
        return await self._details(request, intent, task_id)
