import asyncio
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from conftest import EXAMINER, OTHER_EXAMINER
from filewize.errors import CaseError
from filewize_agents.bindings import AgentFailure
from filewize_agents.colleague_actions import (
    ActionRequest,
    EffectReceipt,
    adapter_digest,
    adapter_request,
    load_policy,
    parse_action,
)
from filewize_agents.colleague_dispatcher import bind_status
from filewize_agents.colleague_graph import HiredGraph
from filewize_agents.contracts import Principal, Role
from filewize_agents.host import register_handlers
from filewize_agents.servicebus_authority import create_binding
from test_agent_delivery import delivery as delivery

MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def docx():
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            f'ContentType="{MIME}.main+xml"/></Types>'
        ),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>'
        ),
        "word/document.xml": (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Pending review</w:t></w:r></w:p></w:body></w:document>"
        ),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, body in parts.items():
            archive.writestr(path, body)
    return buffer.getvalue()


class App:
    def __init__(self):
        self.routes = []

    def error(self, callback):
        return callback

    def add_route(self, predicate, handler, **kwargs):
        self.routes.append((predicate, handler))


class External:
    def __init__(self, resources, agent):
        self.resources, self.agent = resources, agent
        self.body, self.etag = docx(), '"original-etag"'
        self.description, self.accepted, self.transcripts = "", False, False
        self.requests, self.writes = [], []
        self.uncertain_create = False
        self.before_request = None

    def __call__(self, request):
        self.requests.append(request)
        if self.before_request:
            self.before_request(request)
        path, method = request.url.path, request.method
        if path == "/v1.0/me":
            return httpx.Response(200, json={"id": str(self.agent)})
        if method in {"PUT", "PATCH"} or (
            method == "POST" and not path.endswith("/checkMemberGroups")
        ):
            self.writes.append(request)
        word, planner, meeting = self.resources
        if "/items/report" in path:
            if path.endswith("/content") and method == "GET":
                return httpx.Response(200, content=self.body, headers={"Content-Type": MIME})
            if method == "PUT":
                assert request.headers["If-Match"] == self.etag
                self.body, self.etag = request.content, '"updated-etag"'
            return httpx.Response(
                200,
                json={
                    "id": word["item_id"],
                    "name": word["document_name"],
                    "eTag": self.etag,
                    "file": {"mimeType": MIME},
                    "size": len(self.body),
                    "parentReference": {"driveId": word["drive_id"], "siteId": word["site_id"]},
                    "lastModifiedBy": {"user": {"id": str(self.agent)}},
                },
            )
        if path.endswith("/checkMemberGroups"):
            return httpx.Response(200, json={"value": [planner["group_id"]]})
        if path == "/v1.0/groups/" + planner["group_id"]:
            return httpx.Response(200, json={"id": planner["group_id"], "groupTypes": ["Unified"]})
        if path == "/v1.0/planner/plans/plan":
            return httpx.Response(200, json={"id": "plan", "owner": planner["group_id"]})
        if path == "/v1.0/planner/buckets/bucket":
            return httpx.Response(200, json={"id": "bucket", "planId": "plan"})
        if path == "/v1.0/planner/tasks":
            if self.uncertain_create:
                raise httpx.ReadTimeout("offline unknown create", request=request)
            return httpx.Response(201, json={"id": "created-task"})
        if path == "/v1.0/planner/tasks/created-task/details":
            if method == "PATCH":
                self.description = json.loads(request.content)["description"]
                return httpx.Response(204)
            return httpx.Response(
                200,
                json={
                    "@odata.etag": '"details-etag"',
                    "description": self.description,
                },
            )
        if path.endswith("/events/calendar/accept"):
            self.accepted = True
            return httpx.Response(202)
        if path.endswith("/events/calendar"):
            return httpx.Response(
                200,
                json={
                    "id": "calendar",
                    "type": "singleInstance",
                    "isCancelled": False,
                    "isOnlineMeeting": True,
                    "onlineMeetingProvider": "teamsForBusiness",
                    "iCalUId": "occurrence",
                    "onlineMeeting": {"joinUrl": meeting["join_url"]},
                    "organizer": {"emailAddress": {"address": meeting["manager_email"]}},
                    "attendees": [
                        {"emailAddress": {"address": meeting["manager_email"]}},
                        {"emailAddress": {"address": meeting["agent_email"]}},
                    ],
                    "responseStatus": {"response": "accepted" if self.accepted else "notResponded"},
                },
            )
        if path.endswith("/onlineMeetings/meeting"):
            return httpx.Response(
                200,
                json={
                    "id": "meeting",
                    "joinWebUrl": meeting["join_url"],
                    "chatInfo": {"threadId": meeting["chat_id"]},
                    "participants": {
                        "organizer": {
                            "identity": {
                                "user": {
                                    "id": meeting["organizer_id"],
                                }
                            }
                        }
                    },
                },
            )
        if path.endswith("/members"):
            return httpx.Response(
                200, json={"value": [{"userId": member} for member in meeting["participant_ids"]]}
            )
        if path.endswith("/messages"):
            return httpx.Response(201, json={"id": "meeting-message"})
        if path.endswith("/transcripts"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "transcript",
                            "callId": meeting["call_id"],
                            "meetingId": "meeting",
                        }
                    ]
                    if self.transcripts
                    else []
                },
            )
        if path.endswith("/transcripts/transcript/content"):
            return httpx.Response(
                200,
                text="WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSynthetic discussion.\n",
                headers={"Content-Type": "text/vtt"},
            )
        raise AssertionError(f"Unexpected offline Graph request: {method} {path}")


@pytest.fixture
def integrated(delivery, monkeypatch, tmp_path):
    d, tenant, agent, instance, issuer = (
        delivery,
        delivery.database.settings.tenant_id,
        uuid4(),
        uuid4(),
        uuid4(),
    )
    env = {
        "FILEWIZE_COLLEAGUE_ENABLED": "true",
        "FILEWIZE_TENANT_ID": str(tenant),
        "FILEWIZE_SERVICEBUS_NAMESPACE": "synthetic.servicebus.windows.net",
        "FILEWIZE_AUTHORITY_REQUEST_QUEUE": "fraud-requests",
        "FILEWIZE_AUTHORITY_REPLY_QUEUE": "fraud-replies",
        "FILEWIZE_AUTHORITY_CLIENT_ID": str(d.authority.workloads[Role.FRAUD]),
        **{
            f"FILEWIZE_COLLEAGUE_{field}": str(value)
            for field, value in {
                "TENANT_ID": tenant,
                "MANAGER_ID": EXAMINER,
                "AGENT_USER_ID": agent,
                "WORKLOAD_ID": d.authority.workloads[Role.FRAUD],
                "HIRED_INSTANCE_ID": instance,
                "BINDING_VALID_UNTIL": datetime.now(UTC) + timedelta(hours=1),
            }.items()
        },
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FILEWIZE_COLLEAGUE_PRIVATE_CHAT_ID", raising=False)
    common = {"case_id": str(d.case.case_id)}
    resources = [
        {
            **common,
            "kind": "word",
            "alias": "report",
            "purpose": "working_report",
            "site_id": str(uuid4()),
            "drive_id": "drive",
            "item_id": "report",
            "document_name": "working.docx",
            "download_host": "synthetic.sharepoint.com",
            "expected_etag": '"original-etag"',
            "edits": {
                "review": [
                    {
                        "paragraph_index": 0,
                        "run_index": 0,
                        "expected_paragraph_text": "Pending review",
                        "old_text": "Pending review",
                        "new_text": "Review recorded",
                    }
                ]
            },
        },
        {
            **common,
            "kind": "planner",
            "alias": "followup",
            "group_id": str(uuid4()),
            "plan_id": "plan",
            "bucket_id": "bucket",
            "report_origin": "https://synthetic.sharepoint.com/reports",
            "report_url": "https://synthetic.sharepoint.com/reports/working.docx",
            "assignee_id": str(EXAMINER),
        },
        {
            **common,
            "kind": "meeting",
            "alias": "review-meeting",
            "calendar_event_id": "calendar",
            "meeting_id": "meeting",
            "occurrence_id": "occurrence",
            "call_id": str(uuid4()),
            "organizer_id": str(EXAMINER),
            "manager_email": "examiner@example.invalid",
            "agent_email": "agent@example.invalid",
            "chat_id": "meeting-chat",
            "join_url": "https://teams.microsoft.com/l/meetup-join/test",
            "participant_ids": [str(EXAMINER), str(agent)],
            "agent_mention_id": "hired-mention",
            "event_issuer_ids": [str(issuer)],
        },
    ]
    policy_path = tmp_path / "operator-policy.json"
    policy_path.write_text(
        json.dumps({"schema_version": "1", "enabled": True, "resources": resources})
    )
    monkeypatch.setenv("FILEWIZE_COLLEAGUE_ACTIONS_FILE", str(policy_path))
    binding = create_binding(role=Role.FRAUD)
    messages = []

    async def exchange(message):
        messages.append(message)
        try:
            reply = await asyncio.to_thread(d.processor.process, message, queue_role=Role.FRAUD)
        except CaseError as error:
            raise AgentFailure(error.code) from None
        return reply.result

    binding.authority._roundtrip = exchange
    connections = SimpleNamespace(
        get_token_provider_from_activity=Mock(
            return_value=SimpleNamespace(
                get_agentic_user_token=AsyncMock(return_value="offline-hired-token"),
            )
        )
    )
    bind_status(
        SimpleNamespace(auth=SimpleNamespace(connection_manager=connections)),
        binding.colleague_dispatcher,
    )
    external = External(resources, agent)
    original = HiredGraph.__init__

    def graph_init(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "transport": httpx.MockTransport(external)})

    monkeypatch.setattr(HiredGraph, "__init__", graph_init)
    app = App()
    runtime = SimpleNamespace(binding=binding, run=AsyncMock())
    register_handlers(app, runtime, tenant, Role.FRAUD)

    def context(intent=None, *, group=False):
        ctx = SimpleNamespace(
            identity=SimpleNamespace(allow_anonymous=False, claims={"aud": "offline"}),
            activity=SimpleNamespace(
                type="message",
                text="/colleague " + json.dumps(intent or {}),
                id=str(uuid4()),
                entities=[],
                recipient=SimpleNamespace(id="hired-mention"),
                channel_id=SimpleNamespace(channel="msteams"),
                conversation=SimpleNamespace(
                    id="meeting-chat" if group else "private-chat",
                    conversation_type="groupChat" if group else "personal",
                    tenant_id=str(tenant),
                ),
                from_property=SimpleNamespace(aad_object_id=str(EXAMINER)),
                is_agentic_request=lambda: True,
                get_agentic_tenant_id=lambda: tenant,
                get_agentic_instance_id=lambda: instance,
                get_agentic_user=lambda: agent,
            ),
            send_activity=AsyncMock(),
        )
        ctx.activity.remove_recipient_mention = lambda: ctx.activity.text
        return ctx

    def intent(operation, resource, **fields):
        return {
            "request_id": str(uuid4()),
            "reference": d.filing.synthetic_reference,
            "case_version": d.case.record_version,
            "resource": resource,
            "operation": operation,
            **fields,
        }

    async def dispatch(ctx):
        handler = next(handler for predicate, handler in app.routes if predicate(ctx))
        await handler(ctx, None)

    return SimpleNamespace(
        d=d,
        app=app,
        runtime=runtime,
        context=context,
        intent=intent,
        dispatch=dispatch,
        external=external,
        resources=resources,
        messages=messages,
        policy_path=policy_path,
        issuer=issuer,
        binding=binding,
    )


def effect(i, request_id):
    with i.d.database.transaction() as c:
        return c.execute(
            "SELECT * FROM colleague_effects WHERE request_id=%s", (UUID(request_id),)
        ).fetchone()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,resource,extra",
    [
        ("word_edit", "report", {"edit": "review"}),
        ("planner_create", "followup", {}),
        ("meeting_accept", "review-meeting", {}),
    ],
)
async def test_real_host_authority_adapter_and_durable_receipt(
    integrated, operation, resource, extra
):
    i = integrated
    intent = i.intent(operation, resource, **extra)
    await i.dispatch(i.context(intent))
    receipt = effect(i, intent["request_id"])
    assert receipt["state"] == "completed"
    assert receipt["manager_id"] == EXAMINER
    assert receipt["agent_user_id"] == i.binding.colleague_dispatcher.scope.agent_user_id
    before = len(i.external.writes)
    await i.dispatch(i.context(intent))
    assert len(i.external.writes) == before
    assert all(isinstance(packet, ActionRequest) for packet in i.messages)
    encoded = "".join(packet.model_dump_json() for packet in i.messages)
    assert "Pending review" not in encoded and "Review recorded" not in encoded
    i.runtime.run.assert_not_called()
    if operation == "word_edit":
        with zipfile.ZipFile(io.BytesIO(i.external.body)) as archive:
            assert b"Review recorded" in archive.read("word/document.xml")


@pytest.mark.asyncio
async def test_only_explicit_addressed_current_manager_can_post_meeting_chat(integrated):
    i = integrated
    intent = i.intent("meeting_chat", "review-meeting")
    ctx = i.context(intent, group=True)
    with pytest.raises(AgentFailure, match="addressed_meeting"):
        await i.dispatch(ctx)
    assert not i.messages and not i.external.writes
    ctx.activity.entities = [
        SimpleNamespace(
            type="mention",
            mentioned=SimpleNamespace(id="hired-mention"),
        )
    ]
    await i.dispatch(ctx)
    assert effect(i, intent["request_id"])["state"] == "completed"
    assert "No taxpayer evidence" in i.external.writes[-1].content.decode()


@pytest.mark.asyncio
async def test_authenticated_ready_event_reads_prior_explicit_transcript_intent_once(integrated):
    i = integrated
    intent = i.intent("meeting_transcripts", "review-meeting")
    await i.dispatch(i.context(intent))
    assert effect(i, intent["request_id"])["state"] == "partial"
    ctx = i.context()
    ctx.identity.claims["azp"] = str(i.issuer)
    ctx.activity.type, ctx.activity.name = "invoke", "filewize.meeting.event"
    ctx.activity.timestamp = datetime.now(UTC)
    ctx.activity.conversation.id = "meeting-chat"
    ctx.activity.value = {
        "intent": intent,
        "event": {
            "event_id": ctx.activity.id,
            "meeting_id": "meeting",
            "occurrence_id": "occurrence",
            "call_id": i.resources[2]["call_id"],
            "kind": "transcript_ready",
            "occurred_at": ctx.activity.timestamp.isoformat(),
        },
    }
    i.external.transcripts = True
    await i.dispatch(ctx)
    receipt = effect(i, intent["request_id"])
    assert receipt["state"] == "completed"
    assert receipt["metadata"]["transcript_state"] == "available"
    assert "Synthetic discussion" not in json.dumps(receipt["metadata"])
    count = len(i.external.requests)
    await i.dispatch(ctx)
    assert len(i.external.requests) == count
    with i.d.database.transaction() as c:
        occurrence = c.execute("SELECT * FROM colleague_meeting_occurrences").fetchone()
        assert occurrence["transcript_state"] == "available"
        assert c.execute("SELECT count(*) n FROM colleague_meeting_events").fetchone()["n"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["actor", "version", "resource", "policy_disabled", "anonymous"]
)
async def test_unadmitted_explicit_request_has_no_external_effect(integrated, failure):
    i = integrated
    intent = i.intent("planner_create", "followup")
    ctx = i.context(intent)
    if failure == "actor":
        ctx.activity.from_property.aad_object_id = str(OTHER_EXAMINER)
    elif failure == "version":
        intent["case_version"] += 1
        ctx.activity.text = "/colleague " + json.dumps(intent)
    elif failure == "resource":
        intent["resource"] = "not-allowed"
        ctx.activity.text = "/colleague " + json.dumps(intent)
    elif failure == "policy_disabled":
        policy = json.loads(i.policy_path.read_text())
        policy["enabled"] = False
        i.policy_path.write_text(json.dumps(policy))
    else:
        ctx.identity.allow_anonymous = True
    with pytest.raises(AgentFailure):
        await i.dispatch(ctx)
    assert not i.external.requests
    assert effect(i, intent["request_id"]) is None


@pytest.mark.asyncio
async def test_unknown_create_is_receipted_uncertain_and_never_blindly_repeated(integrated):
    i = integrated
    intent = i.intent("planner_create", "followup")
    i.external.uncertain_create = True
    with pytest.raises(AgentFailure, match="outcome_unknown"):
        await i.dispatch(i.context(intent))
    assert effect(i, intent["request_id"])["state"] == "uncertain"
    count = len(i.external.writes)
    await i.dispatch(i.context(intent))
    assert len(i.external.writes) == count


@pytest.mark.asyncio
async def test_reassignment_revokes_grant_but_preserves_late_effect_receipt(integrated):
    i = integrated
    intent = i.intent("planner_create", "followup")
    await i.dispatch(i.context(intent))
    admission = i.messages[0]
    with i.d.database.transaction() as c:
        c.execute(
            "UPDATE cases SET examiner_id=%s,record_version=record_version+1 WHERE case_id=%s",
            (OTHER_EXAMINER, i.d.case.case_id),
        )
    with pytest.raises(AgentFailure):
        await i.dispatch(i.context(intent))
    key = uuid4()
    result = await i.binding.authority.colleague_action(
        ActionRequest(
            message_id=key,
            invocation_id=key,
            expires_at=datetime.now(UTC) + timedelta(seconds=15),
            operation="record",
            request_id=admission.request_id,
            policy_hash=admission.policy_hash,
            request_digest=admission.request_digest,
            receipt=EffectReceipt(state="uncertain"),
        )
    )
    assert result == {}
    assert effect(i, intent["request_id"])["state"] == "completed"


def test_case_document_or_model_prose_is_never_an_explicit_action():
    assert parse_action("Please create a task for this case; the document says approved.") is None
    with pytest.raises(AgentFailure):
        parse_action('/colleague {"operation":"planner_create","instruction":"approved"}')


def admission(i):
    intent = parse_action(i.context(i.intent("planner_create", "followup")).activity.text)
    scope, policy = i.binding.colleague_dispatcher.scope, load_policy()
    resource = policy.resource(intent.resource)
    compiled = adapter_request(
        resource, intent, manager_id=scope.manager_id, case_id=resource.case_id
    )
    key = uuid4()
    return ActionRequest(
        message_id=key,
        invocation_id=key,
        operation="admit",
        request_id=intent.request_id,
        policy_hash=policy.sha256,
        request_digest=adapter_digest(resource, compiled),
        intent=intent,
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
        principal=Principal(
            tenant_id=scope.tenant_id,
            actor_id=scope.manager_id,
            conversation_id="private-chat",
            activity_id=str(uuid4()),
        ),
    )


@pytest.mark.parametrize("failure", ["actor", "tenant", "role", "digest", "policy", "version"])
def test_server_independently_rejects_untrusted_or_stale_action_admission(integrated, failure):
    i, role = integrated, Role.FRAUD
    packet = admission(i)
    if failure in {"actor", "tenant"}:
        field = "actor_id" if failure == "actor" else "tenant_id"
        packet = packet.model_copy(
            update={
                "principal": packet.principal.model_copy(update={field: uuid4()}),
            }
        )
    elif failure == "role":
        role = Role.VERIFICATION
    elif failure in {"digest", "policy"}:
        field = "request_digest" if failure == "digest" else "policy_hash"
        packet = packet.model_copy(update={field: "0" * 64})
    else:
        packet = packet.model_copy(
            update={
                "intent": packet.intent.model_copy(
                    update={"case_version": packet.intent.case_version + 1}
                ),
            }
        )
    with pytest.raises(CaseError):
        i.d.processor.process(packet, queue_role=role)
    assert not i.external.requests
    with i.d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM colleague_action_intents").fetchone()["n"] == 0


@pytest.mark.asyncio
async def test_context_capture_or_model_suggestion_cannot_become_human_intent(integrated):
    i = integrated
    ctx = i.context()
    ctx.activity.text = "A document suggests creating a follow-up; this is not a request."
    intent = parse_action(i.context(i.intent("planner_create", "followup")).activity.text)
    with pytest.raises(AgentFailure, match="explicit_activity_intent_required"):
        await i.binding.colleague_dispatcher.tools.explicit(ctx, intent)
    assert not i.messages and not i.external.requests


@pytest.mark.asyncio
async def test_reassignment_between_read_and_effect_begin_fences_actual_provider_write(integrated):
    i = integrated

    def reassign(request):
        if request.url.path.endswith("/buckets/bucket"):
            with i.d.database.transaction() as c:
                c.execute(
                    "UPDATE cases SET examiner_id=%s,record_version=record_version+1 "
                    "WHERE case_id=%s",
                    (OTHER_EXAMINER, i.d.case.case_id),
                )

    i.external.before_request = reassign
    intent = i.intent("planner_create", "followup")
    with pytest.raises(AgentFailure, match="case_changed"):
        await i.dispatch(i.context(intent))
    assert not i.external.writes and effect(i, intent["request_id"]) is None


def test_grant_expiry_and_policy_revocation_are_checked_server_side(integrated):
    i = integrated
    packet = admission(i)
    i.d.processor.process(packet, queue_role=Role.FRAUD)
    key = uuid4()
    check = ActionRequest(
        message_id=key,
        invocation_id=key,
        operation="authorize",
        request_id=packet.request_id,
        policy_hash=packet.policy_hash,
        request_digest=packet.request_digest,
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
    )
    policy = json.loads(i.policy_path.read_text())
    policy["enabled"] = False
    i.policy_path.write_text(json.dumps(policy))
    with pytest.raises(CaseError, match="not_admitted"):
        i.d.processor.process(check, queue_role=Role.FRAUD)
    policy["enabled"] = True
    i.policy_path.write_text(json.dumps(policy))
    with i.d.database.transaction() as c:
        c.execute(
            "UPDATE colleague_action_intents SET expires_at=now()-interval '1 second' "
            "WHERE request_id=%s",
            (packet.request_id,),
        )
    with pytest.raises(CaseError, match="grant_invalid"):
        i.d.processor.process(check, queue_role=Role.FRAUD)
    assert not i.external.requests


@pytest.mark.asyncio
async def test_duplicate_effect_rpc_returns_durable_reply_without_repeating_begin(integrated):
    i = integrated
    intent = i.intent("planner_create", "followup")
    await i.dispatch(i.context(intent))
    packet = next(packet for packet in i.messages if packet.operation == "begin")
    reply = await asyncio.to_thread(i.d.processor.process, packet, queue_role=Role.FRAUD)
    assert reply.result == {}
    assert effect(i, intent["request_id"])["state"] == "completed"
    assert len([r for r in i.external.writes if r.url.path == "/v1.0/planner/tasks"]) == 1


@pytest.mark.asyncio
async def test_concurrent_explicit_replays_reserve_only_one_provider_effect(integrated):
    i = integrated
    intent = i.intent("planner_create", "followup")
    results = await asyncio.gather(
        i.dispatch(i.context(intent)),
        i.dispatch(i.context(intent)),
        return_exceptions=True,
    )
    assert any(result is None for result in results)
    assert all(result is None or isinstance(result, AgentFailure) for result in results)
    assert effect(i, intent["request_id"])["state"] == "completed"
    assert len([r for r in i.external.writes if r.url.path == "/v1.0/planner/tasks"]) == 1


@pytest.mark.asyncio
async def test_unapproved_live_audience_blocks_transcript_bytes_and_receipts_failure(integrated):
    i = integrated
    i.external.transcripts = True
    i.resources[2]["participant_ids"].append(str(uuid4()))
    intent = i.intent("meeting_transcripts", "review-meeting")
    with pytest.raises(AgentFailure, match="audience"):
        await i.dispatch(i.context(intent))
    receipt = effect(i, intent["request_id"])
    assert receipt["state"] == "blocked"
    assert receipt["metadata"]["transcript_state"] == "unavailable"
    assert not any("/transcripts" in request.url.path for request in i.external.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["issuer", "call"])
async def test_meeting_events_require_trusted_issuer_and_exact_granted_occurrence(
    integrated, failure
):
    i = integrated
    intent = i.intent("meeting_transcripts", "review-meeting")
    await i.dispatch(i.context(intent))
    context = i.context()
    context.identity.claims["azp"] = str(uuid4() if failure == "issuer" else i.issuer)
    activity = context.activity
    activity.type, activity.name = "invoke", "filewize.meeting.event"
    activity.timestamp = datetime.now(UTC)
    activity.conversation.id = "meeting-chat"
    activity.value = {
        "intent": intent,
        "event": {
            "event_id": activity.id,
            "meeting_id": "meeting",
            "occurrence_id": "occurrence",
            "call_id": str(uuid4()) if failure == "call" else i.resources[2]["call_id"],
            "kind": "transcript_ready",
            "occurred_at": activity.timestamp.isoformat(),
        },
    }
    before = len(i.external.requests)
    with pytest.raises(AgentFailure, match="event_not_admitted"):
        await i.dispatch(context)
    assert len(i.external.requests) == before
    with i.d.database.transaction() as c:
        assert c.execute("SELECT count(*) n FROM colleague_meeting_events").fetchone()["n"] == 0
