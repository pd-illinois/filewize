"""Scheduled synthetic meetings only: invitations, addressed chat and available transcripts."""

import hashlib
import html
import json
import re
from dataclasses import asdict, dataclass
from urllib.parse import quote
from uuid import UUID

import httpx

from .colleague_graph import GraphFailure, graph_json, graph_pages


@dataclass(frozen=True)
class MeetingRequest:
    request_id: UUID
    case_id: UUID
    case_version: int
    manager_id: UUID
    calendar_event_id: str
    meeting_id: str
    occurrence_id: str
    call_id: UUID
    action: str
    addressed_activity_id: str | None = None


@dataclass(frozen=True)
class MeetingGrant:
    request: MeetingRequest
    request_digest: str
    agent_user_id: UUID
    organizer_id: UUID
    manager_email: str
    agent_email: str
    chat_id: str
    join_url: str
    participant_ids: frozenset[UUID]
    addressed_activity_id: str | None


class MeetingUncertain(GraphFailure):
    pass


class Meetings:
    def __init__(self, graph, *, authorize, effects):
        self.graph, self.authorize, self.effects = graph, authorize, effects

    @staticmethod
    def _intent(request):
        if request.action not in {"accept_invitation", "chat", "transcripts"}:
            raise GraphFailure("meeting_action_not_supported_no_live_av")
        if request.action == "chat" and not request.addressed_activity_id:
            raise GraphFailure("meeting_addressed_activity_required")
        return hashlib.sha256(
            json.dumps(asdict(request), default=str, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    async def _grant(self, request, intent, phase):
        grant = await self.authorize(request, phase=phase, request_digest=intent)
        if (
            not isinstance(grant, MeetingGrant)
            or grant.request != request
            or grant.request_digest != intent
            or grant.agent_user_id != self.graph.user_id
            or not {grant.agent_user_id, request.manager_id} <= grant.participant_ids
            or (
                request.action == "chat"
                and grant.addressed_activity_id != request.addressed_activity_id
            )
        ):
            raise GraphFailure("meeting_case_grant_required")
        return grant

    async def _calendar(self, request, grant):
        path = f"/v1.0/me/events/{quote(request.calendar_event_id, safe='')}"
        event = graph_json(
            await self.graph.request(
                "GET",
                path + "?$select=id,type,organizer,attendees,onlineMeetingProvider,"
                "isOnlineMeeting,onlineMeeting,iCalUId,isCancelled,responseStatus",
            )
        )
        attendees = {
            entry.get("emailAddress", {}).get("address", "").casefold()
            for entry in event.get("attendees", [])
        }
        organizer = event.get("organizer", {}).get("emailAddress", {}).get("address", "").casefold()
        if (
            event.get("id") != request.calendar_event_id
            or event.get("type") not in {"singleInstance", "occurrence"}
            or event.get("isCancelled") is not False
            or not event.get("isOnlineMeeting")
            or event.get("onlineMeetingProvider") != "teamsForBusiness"
            or event.get("iCalUId") != request.occurrence_id
            or event.get("onlineMeeting", {}).get("joinUrl") != grant.join_url
            or grant.manager_email.casefold() not in attendees | {organizer}
            or grant.agent_email.casefold() not in attendees
        ):
            raise GraphFailure("scheduled_authorized_meeting_invitation_required")
        online = graph_json(
            await self.graph.request(
                "GET",
                f"/v1.0/users/{grant.organizer_id}/onlineMeetings/"
                f"{quote(request.meeting_id, safe='')}",
            )
        )
        if (
            online.get("id") != request.meeting_id
            or online.get("joinWebUrl") != grant.join_url
            or online.get("chatInfo", {}).get("threadId") != grant.chat_id
            or online.get("participants", {})
            .get("organizer", {})
            .get("identity", {})
            .get("user", {})
            .get("id")
            != str(grant.organizer_id)
        ):
            raise GraphFailure("meeting_calendar_online_linkage_unverified")
        return event

    async def accept(self, request: MeetingRequest):
        if request.action != "accept_invitation":
            raise GraphFailure("meeting_action_mismatch")
        intent = self._intent(request)
        grant = await self._grant(request, intent, "read")
        await self._calendar(request, grant)
        await self._audience(grant)
        await self.effects.begin(request.request_id, intent)
        await self._grant(request, intent, "accept")
        await self._audience(grant)
        try:
            response = await self.graph.request(
                "POST",
                f"/v1.0/me/events/{quote(request.calendar_event_id, safe='')}/accept",
                json={
                    "comment": "Accepted for the authorized synthetic meeting.",
                    "sendResponse": True,
                },
            )
        except (httpx.RequestError, GraphFailure):
            await self.effects.record(request.request_id, state="uncertain")
            raise MeetingUncertain("invitation_acceptance_unconfirmed") from None
        if response.status_code != 202:
            await self.effects.record(
                request.request_id,
                state=("blocked" if 400 <= response.status_code < 500 else "uncertain"),
            )
            raise MeetingUncertain("invitation_acceptance_unconfirmed")
        return await self.reconcile_acceptance(request)

    async def reconcile_acceptance(self, request):
        intent = self._intent(request)
        grant = await self._grant(request, intent, "readback")
        event = await self._calendar(request, grant)
        await self._audience(grant)
        if event.get("responseStatus", {}).get("response") != "accepted":
            await self.effects.record(request.request_id, state="uncertain")
            raise MeetingUncertain("invitation_acceptance_not_observed")
        await self.effects.record(
            request.request_id, state="completed", provider_id=request.calendar_event_id
        )
        return {"state": "accepted", "live_av": "not_supported"}

    async def _audience(self, grant):
        members = await graph_pages(
            self.graph, f"/v1.0/chats/{quote(grant.chat_id, safe='')}/members?$top=100"
        )
        if {row.get("userId") for row in members} != {
            str(member) for member in grant.participant_ids
        } or len(members) != len(grant.participant_ids):
            raise GraphFailure("meeting_audience_not_verified")

    async def reply_when_addressed(self, request: MeetingRequest):
        if request.action != "chat":
            raise GraphFailure("meeting_action_mismatch")
        intent = self._intent(request)
        grant = await self._grant(request, intent, "read")
        await self._calendar(request, grant)
        await self._audience(grant)
        await self.effects.begin(request.request_id, intent)
        await self._grant(request, intent, "chat_write")
        await self._audience(grant)
        try:
            response = await self.graph.request(
                "POST",
                f"/v1.0/chats/{quote(grant.chat_id, safe='')}/messages",
                json={
                    "body": {
                        "contentType": "text",
                        "content": (
                            "I can help with authorized working reports and available transcripts. "
                            "No taxpayer evidence is shared in this reply. "
                            f"[filewize-meeting:{request.request_id}]"
                        ),
                    }
                },
            )
        except (httpx.RequestError, GraphFailure):
            await self.effects.record(request.request_id, state="uncertain")
            raise MeetingUncertain("meeting_chat_outcome_unknown") from None
        if response.status_code != 201:
            await self.effects.record(request.request_id, state="uncertain")
            raise MeetingUncertain("meeting_chat_outcome_unknown")
        payload = graph_json(response, status=201)
        if not isinstance(payload.get("id"), str) or not payload["id"]:
            await self.effects.record(request.request_id, state="uncertain")
            raise MeetingUncertain("meeting_chat_id_missing")
        await self.effects.record(request.request_id, state="completed", provider_id=payload["id"])
        return {"state": "sent", "message_id": payload["id"], "evidence_disclosed": False}

    async def reconcile_chat(self, request):
        intent = self._intent(request)
        grant = await self._grant(request, intent, "reconcile")
        await self._calendar(request, grant)
        await self._audience(grant)
        messages = await graph_pages(
            self.graph,
            f"/v1.0/chats/{quote(grant.chat_id, safe='')}/messages?$top=50",
            max_pages=3,
        )
        marker = f"[filewize-meeting:{request.request_id}]"
        matches = [
            row
            for row in messages
            if (
                marker in row.get("body", {}).get("content", "")
                and row.get("from", {}).get("user", {}).get("id") == str(grant.agent_user_id)
            )
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("id"), str):
            raise MeetingUncertain("meeting_chat_reconciliation_unresolved")
        await self.effects.record(
            request.request_id, state="completed", provider_id=matches[0]["id"]
        )
        return {"state": "sent", "message_id": matches[0]["id"], "evidence_disclosed": False}

    async def transcripts(self, request: MeetingRequest):
        if request.action != "transcripts":
            raise GraphFailure("meeting_action_mismatch")
        intent = self._intent(request)
        grant = await self._grant(request, intent, "transcripts")
        await self._calendar(request, grant)
        await self._audience(grant)
        path = (
            f"/v1.0/users/{grant.organizer_id}/onlineMeetings/"
            f"{quote(request.meeting_id, safe='')}/transcripts"
        )
        try:
            metadata = await graph_pages(self.graph, path)
        except GraphFailure as error:
            if str(error) == "graph_pagination_incomplete":
                return {"state": "incomplete", "complete": False, "parts": []}
            if str(error) in {"graph_operation_unavailable:403", "graph_operation_unavailable:404"}:
                return {
                    "state": "unavailable" if str(error).endswith(":403") else "pending",
                    "complete": False,
                    "parts": [],
                }
            raise
        matches = [
            item
            for item in metadata
            if (
                item.get("callId") == str(request.call_id)
                and item.get("meetingId") == request.meeting_id
            )
        ]
        if not matches:
            return {"state": "pending", "complete": False, "parts": []}
        if len(matches) > 10:
            return {"state": "incomplete", "complete": False, "parts": []}
        parts = []
        for item in matches:
            if not isinstance(item.get("id"), str) or not item["id"]:
                raise GraphFailure("transcript_id_missing")
            await self._grant(request, intent, "transcript_read")
            await self._audience(grant)
            response = await self.graph.request(
                "GET",
                path + f"/{quote(item['id'], safe='')}/content",
                headers={"Accept": "text/vtt"},
            )
            if response.status_code in {403, 404}:
                return {"state": "unavailable", "complete": False, "parts": []}
            if (
                response.status_code != 200
                or response.headers.get("content-type", "").split(";")[0] != "text/vtt"
                or not response.text.lstrip("\ufeff").startswith("WEBVTT")
            ):
                raise GraphFailure("transcript_content_unverified")
            parts.append(
                {
                    "transcript_id": item["id"],
                    "call_id": str(request.call_id),
                    "sha256": hashlib.sha256(response.content).hexdigest(),
                    "text": response.text,
                }
            )
        return {"state": "available", "complete": True, "parts": parts}


def verify_transcript_quote(bundle, transcript_id, quotation):
    if (
        not bundle.get("complete")
        or not isinstance(quotation, str)
        or not 1 <= len(quotation) <= 2000
    ):
        raise GraphFailure("transcript_quote_unverified")
    matches = []
    timestamp = (
        r"(?:\d{2,}:)?\d{2}:\d{2}\.\d{3} --> "
        r"(?:\d{2,}:)?\d{2}:\d{2}\.\d{3}(?: [^\n]{1,200})?"
    )
    for part in bundle["parts"]:
        if part["transcript_id"] != transcript_id:
            continue
        for block in re.split(r"\r?\n\s*\r?\n", part["text"].lstrip("\ufeff")):
            lines = block.splitlines()
            if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                continue
            index = 0 if re.fullmatch(timestamp, lines[0]) else 1
            if len(lines) <= index or not re.fullmatch(timestamp, lines[index]):
                continue
            speech = html.unescape(re.sub(r"<[^>]{1,200}>", "", "\n".join(lines[index + 1 :])))
            if quotation in speech:
                matches.append((part, lines[index]))
    if len(matches) != 1:
        raise GraphFailure("transcript_quote_unverified")
    return {
        "transcript_id": transcript_id,
        "sha256": matches[0][0]["sha256"],
        "cue": matches[0][1],
        "match_basis": "decoded_vtt_cue_text",
        "quotation": quotation,
    }
