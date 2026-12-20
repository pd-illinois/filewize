from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from filewize_agents.colleague_graph import GraphFailure
from filewize_agents.colleague_meetings import (
    MeetingGrant,
    MeetingRequest,
    Meetings,
    verify_transcript_quote,
)
from filewize_agents.colleague_planner import (
    Planner,
    PlannerDestination,
    PlannerGrant,
    PlannerPartial,
    PlannerRequest,
    PlannerUncertain,
)


class Effects:
    def __init__(self):
        self.started, self.records = set(), []

    async def begin(self, request_id, request_digest):
        if request_id in self.started:
            raise GraphFailure("already_reserved")
        self.started.add(request_id)

    async def record(self, request_id, **fields):
        self.records.append(fields)


def planner(*, membership=True, create_status=201, patch_status=204):
    user, manager, group = uuid4(), uuid4(), uuid4()
    destination = PlannerDestination(group, "plan", "bucket", "https://case.example.test/reports")
    request = PlannerRequest(
        uuid4(),
        uuid4(),
        1,
        manager,
        "FW-2025-0123ABCD",
        "https://case.example.test/reports/0123ABCD.docx",
        manager,
        "Create the authorized follow-up.",
    )
    calls, details = [], {"@odata.etag": 'W/"own-details"', "description": ""}
    graph, effects = SimpleNamespace(user_id=user), Effects()
    port = None

    async def send(method, path, **fields):
        calls.append((method, path, fields))
        if path.startswith("/v1.0/groups/"):
            return httpx.Response(200, json={"id": str(group), "groupTypes": ["Unified"]})
        if path.endswith("/checkMemberGroups"):
            return httpx.Response(200, json={"value": [str(group)] if membership else []})
        if path == "/v1.0/planner/plans/plan":
            return httpx.Response(200, json={"id": "plan", "owner": str(group)})
        if path == "/v1.0/planner/buckets/bucket":
            return httpx.Response(200, json={"id": "bucket", "planId": "plan"})
        if path == "/v1.0/planner/tasks":
            return httpx.Response(create_status, json={"id": "task"})
        if path.endswith("/details"):
            if method == "PATCH":
                assert fields["headers"]["If-Match"] == 'W/"own-details"'
                if patch_status == 204:
                    details.update(fields["json"])
                return httpx.Response(patch_status)
            return httpx.Response(200, json=details)
        if path == "/v1.0/planner/plans/plan/tasks":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "task",
                            "title": port._title(request),
                            "planId": "plan",
                            "bucketId": "bucket",
                            "assignments": {str(manager): {}},
                        }
                    ]
                },
            )
        raise AssertionError((method, path))

    async def authorize(req, *, phase, request_digest):
        return PlannerGrant(
            req.request_id,
            req.case_id,
            req.case_version,
            req.manager_id,
            user,
            destination,
            request_digest,
        )

    graph.request = send
    port = Planner(graph, destination=destination, authorize=authorize, effects=effects)
    return SimpleNamespace(
        port=port, request=request, effects=effects, calls=calls, details=details
    )


async def test_planner_exact_membership_destination_own_etag_and_duplicate_reservation():
    p = planner()
    assert await p.port.create(p.request) == {"task_id": "task", "state": "completed"}
    assert p.effects.records[0] == {"state": "partial", "provider_id": "task"}
    with pytest.raises(GraphFailure, match="already_reserved"):
        await p.port.create(p.request)
    creates = [call for call in p.calls if call[:2] == ("POST", "/v1.0/planner/tasks")]
    assert len(creates) == 1
    assert p.request.report_url not in str(creates[0][2]["json"])


async def test_planner_denies_without_membership_before_task_post():
    p = planner(membership=False)
    with pytest.raises(GraphFailure, match="membership_intersection"):
        await p.port.create(p.request)
    assert p.effects.started == set()
    assert not any(path == "/v1.0/planner/tasks" for _, path, _ in p.calls)


async def test_planner_unknown_create_reconciles_marker_without_second_post():
    p = planner(create_status=503)
    with pytest.raises(PlannerUncertain):
        await p.port.create(p.request)
    assert p.effects.records[-1]["state"] == "uncertain"
    assert await p.port.reconcile(p.request) == {"task_id": "task", "state": "completed"}
    assert len([c for c in p.calls if c[:2] == ("POST", "/v1.0/planner/tasks")]) == 1


async def test_planner_details_failure_preserves_created_task_and_external_notes():
    p = planner(patch_status=412)
    with pytest.raises(PlannerPartial):
        await p.port.create(p.request)
    assert p.effects.records[-1] == {"state": "partial", "provider_id": "task"}
    p.details["description"] = "Another editor's note."
    before = len(p.calls)
    with pytest.raises(PlannerPartial, match="conflict"):
        await p.port.reconcile(p.request)
    assert not any(method == "PATCH" for method, *_ in p.calls[before:])


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.invalid/reports/one",
        "http://case.example.test/reports/one",
        "https://case.example.test/reports/one?token=forbidden",
    ],
)
async def test_planner_rejects_unscoped_or_tokenized_report_links(url):
    p = planner()
    with pytest.raises(GraphFailure):
        await p.port.create(replace(p.request, report_url=url))
    assert p.calls == []


def meeting(*, action="transcripts", matching_call=True, transcript_status=200, audience=True):
    user, manager, call = uuid4(), uuid4(), uuid4()
    request = MeetingRequest(
        uuid4(),
        uuid4(),
        1,
        manager,
        "calendar-event",
        "online-meeting",
        "occurrence",
        call,
        action,
        "addressed-activity" if action == "chat" else None,
    )
    event = {
        "id": "calendar-event",
        "type": "occurrence",
        "isCancelled": False,
        "isOnlineMeeting": True,
        "onlineMeetingProvider": "teamsForBusiness",
        "iCalUId": "occurrence",
        "onlineMeeting": {"joinUrl": "https://teams.example.test/join"},
        "organizer": {"emailAddress": {"address": "manager@example.test"}},
        "attendees": [{"emailAddress": {"address": "agent@example.test"}}],
        "responseStatus": {"response": "notResponded"},
    }
    calls, effects = [], Effects()
    graph = SimpleNamespace(user_id=user)

    async def send(method, path, **fields):
        calls.append((method, path, fields))
        if path.startswith("/v1.0/me/events/calendar-event?"):
            return httpx.Response(200, json=event)
        if path.endswith("/accept"):
            event["responseStatus"] = {"response": "accepted"}
            return httpx.Response(202)
        if path.endswith("/transcripts"):
            return httpx.Response(
                transcript_status,
                json={
                    "value": [
                        {
                            "id": "transcript",
                            "callId": str(call if matching_call else uuid4()),
                            "meetingId": "online-meeting",
                        }
                    ]
                },
            )
        if path.endswith("/content"):
            return httpx.Response(
                200,
                text="WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSynthetic meeting only.\n",
                headers={"content-type": "text/vtt"},
            )
        if path.endswith("/members?$top=100"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"userId": str(user)},
                        {"userId": str(manager if audience else uuid4())},
                    ]
                },
            )
        if path.endswith("/messages"):
            return httpx.Response(201, json={"id": "meeting-message"})
        return httpx.Response(
            200,
            json={
                "id": "online-meeting",
                "joinWebUrl": "https://teams.example.test/join",
                "chatInfo": {"threadId": "meeting-chat"},
                "participants": {"organizer": {"identity": {"user": {"id": str(manager)}}}},
            },
        )

    async def authorize(req, *, phase, request_digest):
        return MeetingGrant(
            req,
            request_digest,
            user,
            manager,
            "manager@example.test",
            "agent@example.test",
            "meeting-chat",
            "https://teams.example.test/join",
            frozenset({user, manager}),
            req.addressed_activity_id,
        )

    graph.request = send
    port = Meetings(graph, authorize=authorize, effects=effects)
    return SimpleNamespace(port=port, request=request, calls=calls, effects=effects, event=event)


async def test_meeting_invitation_requires_readback_and_cannot_repeat_acceptance():
    m = meeting(action="accept_invitation")
    result = await m.port.accept(m.request)
    assert result == {"state": "accepted", "live_av": "not_supported"}
    with pytest.raises(GraphFailure, match="already_reserved"):
        await m.port.accept(m.request)
    assert len([c for c in m.calls if c[1].endswith("/accept")]) == 1


async def test_meeting_chat_is_addressed_verified_and_contains_no_case_evidence():
    m = meeting(action="chat")
    assert (await m.port.reply_when_addressed(m.request))["evidence_disclosed"] is False
    message = next(c[2]["json"] for c in m.calls if c[0] == "POST")
    assert str(m.request.case_id) not in str(message)
    with pytest.raises(GraphFailure, match="addressed_activity_required"):
        await m.port.reply_when_addressed(replace(m.request, addressed_activity_id=None))


async def test_meeting_foreign_audience_and_cancelled_occurrence_have_no_effects():
    m = meeting(action="chat", audience=False)
    with pytest.raises(GraphFailure, match="audience_not_verified"):
        await m.port.reply_when_addressed(m.request)
    assert m.effects.started == set()
    m.event["isCancelled"] = True
    with pytest.raises(GraphFailure, match="invitation_required"):
        await m.port.reply_when_addressed(m.request)


async def test_transcripts_are_call_bound_complete_and_quotes_exactly_retrieved():
    m = meeting()
    result = await m.port.transcripts(m.request)
    assert result["complete"] is True
    assert verify_transcript_quote(result, "transcript", "Synthetic meeting only.")["sha256"]
    with pytest.raises(GraphFailure, match="quote_unverified"):
        verify_transcript_quote(result, "transcript", "Invented meeting statement.")
    for metadata in ("WEBVTT", "00:00:00.000"):
        with pytest.raises(GraphFailure, match="quote_unverified"):
            verify_transcript_quote(result, "transcript", metadata)
    assert not any(method != "GET" for method, *_ in m.calls)
    missing = meeting(matching_call=False)
    assert (await missing.port.transcripts(missing.request))["state"] == "pending"


async def test_transcript_permission_failure_does_not_return_partial_or_completed_report():
    m = meeting(transcript_status=403)
    result = await m.port.transcripts(m.request)
    assert result == {"state": "unavailable", "complete": False, "parts": []}
    assert m.effects.started == set()
