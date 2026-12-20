import asyncio
import base64
import json
import logging
import re
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from azure.ai.agentserver.activity import FoundryStorage
from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from azure.ai.agentserver.core.storage import (
    FoundryStorageApiError,
    FoundryStorageClient,
    FoundryStorageNotFoundError,
)
from conftest import ScriptedPlanner, action, make_task, uid
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core.app.proactive import Conversation
from microsoft_agents.hosting.core.header_propagation import (
    HeaderPropagationContext,
    HeaderValueProvider,
)
from starlette.applications import Starlette
from starlette.routing import Route
from test_diagnostics import diagnostics, safe_diagnostics  # noqa: F401
from test_host_sdk import PROJECT, OfflineCredential
from test_invocations import OfflineDispatchBinding, post

from filewize_agents.bindings import AgentFailure
from filewize_agents.contracts import Principal, Role
from filewize_agents.dispatch_notify import (
    ConditionReport,
    DispatchNotifier,
    ExaminerConversation,
    create_dispatch_notifier,
    decode_reference,
    encode_reference,
    platform_context,
)
from filewize_agents.invocations import InvocationAdmission, invocation_handler
from filewize_agents.runtime import AgentRuntime

AGENT_USER = uid("agent-user")
INSTANCE = uid("instance")
MANAGER = uid("manager")
TENANT = uid("tenant")
REFERENCE = "FW-2026-00F70D35"
CALL_ID = "synthetic-call"
WITH_CALL = {"x-agent-foundry-call-id": CALL_ID}
NOTICE_CODE = re.compile(r"[a-z0-9_]{1,80}")


class FakeTarget:
    def __init__(self, conversation="ref", error=None, read_error=None, report=None):
        self.conversation, self.error, self.sent = conversation, error, []
        self.read_error, self.report, self.report_error = read_error, report, None

    async def load(self):
        if self.read_error:
            raise self.read_error
        return self.conversation

    async def diagnostic(self):
        if self.report_error:
            raise self.report_error
        return self.report

    async def send(self, conversation, text):
        if self.error:
            raise self.error
        self.sent.append(text)


def notifier(target=None, role=Role.FRAUD):
    return DispatchNotifier(target or FakeTarget(), role=role)


def hook_report(error="", **override):
    flags = {name: True for name in ConditionReport.FLAGS}
    flags.update(override)
    return ConditionReport(flags, error)


async def test_notice_posts_reference_only_once_per_invocation():
    target, invocation = FakeTarget(), uid("invocation")
    sender = notifier(target)
    assert await sender.notify(REFERENCE, invocation, WITH_CALL) == "sent"
    assert await sender.notify(REFERENCE, invocation, WITH_CALL) == "duplicate_suppressed"
    assert await sender.notify(REFERENCE, uid("second"), WITH_CALL) == "sent"
    assert len(target.sent) == 2
    assert REFERENCE in target.sent[0] and target.sent[0].startswith("FraudScoring agent:")


async def test_missing_reference_reports_why_and_is_not_remembered():
    sender, invocation = notifier(FakeTarget(conversation=None)), uid("invocation")
    assert await sender.notify(REFERENCE, invocation, WITH_CALL) == "no_ref_hook_unseen"
    # Without the platform call-id every Foundry storage read is unscoped, so say so.
    assert await sender.notify(REFERENCE, invocation, {}) == "no_ref_hook_unseen_no_call_id"
    assert invocation not in sender.sent


class StatusError(Exception):
    status_code = 403


async def test_send_failures_report_only_a_fixed_code_without_the_message():
    sender = notifier(FakeTarget(error=StatusError("https://secret.example/trace-1234")))
    code = await sender.notify(REFERENCE, uid("invocation"), WITH_CALL)
    assert code == "send_failed_statuserror_403"
    assert "secret" not in code
    assert (
        await notifier(FakeTarget(error=ValueError("x"))).notify(REFERENCE, uid("other"), WITH_CALL)
        == "send_failed_valueerror"
    )
    assert (
        await notifier(FakeTarget(error=ValueError("x"))).notify(REFERENCE, uid("third"), {})
        == "send_failed_valueerror_no_call_id"
    )
    assert (
        await sender.notify("not-a-reference", uid("invocation"), WITH_CALL) == "reference_invalid"
    )


async def test_reference_read_failures_are_distinct_from_a_missing_reference():
    unavailable = FoundryStorageApiError("https://secret.example/state", status_code=500)
    sender = notifier(FakeTarget(read_error=unavailable))
    code = await sender.notify(REFERENCE, uid("invocation"), WITH_CALL)
    assert code == "reference_read_failed_foundrystorageapierror_500"
    assert "secret" not in code
    assert await sender.notify(REFERENCE, uid("other"), {}) == (
        "reference_read_failed_foundrystorageapierror_500_no_call_id"
    )


async def test_missing_reference_folds_in_what_the_hook_recorded():
    # One character per flag, in ConditionReport.FLAGS order: the fifth is the sender check.
    other_sender = hook_report(sender=False)
    sender = notifier(FakeTarget(conversation=None, report=other_sender))
    assert await sender.notify(REFERENCE, uid("invocation"), WITH_CALL) == "no_ref_diag_1111011111"
    stored_failed = hook_report(error="write_failed_runtimeerror", stored=False)
    sender = notifier(FakeTarget(conversation=None, report=stored_failed))
    assert (
        await sender.notify(REFERENCE, uid("other"), WITH_CALL)
        == "no_ref_diag_1111111110_write_failed_runtimeerror"
    )
    # The ninth flag is whether the hook's own turn carried a platform call id.
    hook_without_call_id = hook_report(call_id=False)
    sender = notifier(FakeTarget(conversation=None, report=hook_without_call_id))
    assert await sender.notify(REFERENCE, uid("third"), {}) == "no_ref_diag_1111111101_no_call_id"


async def test_an_unreadable_hook_report_is_reported_without_hiding_the_cause():
    target = FakeTarget(conversation=None)
    target.report_error = FoundryStorageApiError("https://secret.example", status_code=503)
    code = await notifier(target).notify(REFERENCE, uid("invocation"), WITH_CALL)
    assert code == "no_ref_diag_failed_foundrystorageapierror_503"
    assert "secret" not in code


def test_a_stored_report_keeps_only_flags_and_a_fixed_code_shape():
    longest = "write_failed_" + "a" * 28 + "_503"
    stored = ConditionReport.from_json_to_store_item(
        hook_report(error=longest).store_item_to_json()
    )
    assert stored.error == longest
    tampered = ConditionReport.from_json_to_store_item(
        {"flags": {"sender": True, "other": "x"}, "error": "https://secret.example/trace"}
    )
    assert tampered.error == "" and tampered.flags["sender"] is True
    assert "other" not in tampered.flags
    assert ConditionReport.from_json_to_store_item({"flags": "x"}).flags == {}


class MemoryStorage:
    def __init__(self):
        self.items = {}

    async def write(self, changes):
        self.items.update(changes)

    async def read(self, keys, target_cls=None):
        return {key: self.items[key] for key in keys if key in self.items}


class RecordingExaminer(ExaminerConversation):
    """The real reference store, with the Teams send recorded instead of performed."""

    def __init__(self, storage, send_error=None):
        app = SimpleNamespace(options=SimpleNamespace(storage=storage))
        super().__init__(
            app, role=Role.FRAUD, manager_id=MANAGER, agent_user_id=AGENT_USER, tenant_id=TENANT
        )
        self.sent, self.send_error = [], send_error

    async def send(self, conversation, text):
        if self.send_error:
            raise self.send_error
        self.sent.append((conversation, text))


def examiner(storage=None, send_error=None):
    return RecordingExaminer(storage or MemoryStorage(), send_error)


def teams_activity(**override):
    base = {
        "type": "message",
        "channel_id": "msteams",
        "conversation": {"id": "a:1", "conversationType": "personal", "tenantId": str(TENANT)},
        "from": {"id": "29:x", "aadObjectId": str(MANAGER)},
        "recipient": {
            "id": "28:y",
            "role": "agenticUser",
            "agenticUserId": str(AGENT_USER),
            "agenticAppId": str(INSTANCE),
            "tenantId": str(TENANT),
        },
        "serviceUrl": "https://smba.example/",
    }
    base.update(override)
    return Activity.model_validate(base)


def test_only_the_examiners_personal_chat_with_this_agent_user_is_remembered():
    target = examiner()
    assert target.matches(teams_activity())
    other = str(uid("someone-else"))
    assert not target.matches(teams_activity(**{"from": {"id": "29:x", "aadObjectId": other}}))
    assert not target.matches(
        teams_activity(
            conversation={"id": "a:1", "conversationType": "groupChat", "tenantId": str(TENANT)}
        )
    )
    assert not target.matches(
        teams_activity(
            conversation={"id": "a:1", "conversationType": "personal", "tenantId": other}
        )
    )
    assert not target.matches(teams_activity(recipient={"id": "28:y", "role": "agenticUser"}))
    assert not target.matches(teams_activity(type="event"))


async def test_before_turn_hook_stores_the_reference_and_never_blocks_the_turn():
    storage = MemoryStorage()
    target = examiner(storage)
    context = SimpleNamespace(activity=teams_activity(), identity=None)
    assert await target.remember(context, None) is True
    assert list(storage.items) == [target.key, target.diagnostic_key]
    stored = (await target.load()).conversation_reference
    assert stored.conversation.id == "a:1"
    unrelated = SimpleNamespace(activity=teams_activity(type="event"), identity=None)
    assert await examiner(MemoryStorage()).remember(unrelated, None) is True

    class Broken:
        async def write(self, changes):
            raise RuntimeError("boom")

    assert await examiner(Broken()).remember(context, None) is True


async def test_unmatched_message_records_only_pass_fail_flags():
    storage = MemoryStorage()
    target = examiner(storage)
    other = str(uid("someone-else"))
    activity = teams_activity(**{"from": {"id": "29:x", "aadObjectId": other}})
    await target.remember(SimpleNamespace(activity=activity, identity=None), None)
    report = storage.items[target.key + "/diagnostic"]
    assert report.flags["sender"] is False and report.flags["agentic_user"] is True
    assert other not in str(report.store_item_to_json())
    assert target.key not in storage.items


def test_notifier_requires_distinct_users_and_explicit_enablement(monkeypatch):
    app = SimpleNamespace(
        options=SimpleNamespace(storage=None), before_turn=lambda handler: handler
    )
    with pytest.raises(AgentFailure):
        ExaminerConversation(
            app, role=Role.FRAUD, manager_id=MANAGER, agent_user_id=MANAGER, tenant_id=TENANT
        )
    monkeypatch.delenv("FILEWIZE_DISPATCH_NOTIFY_ENABLED", raising=False)
    assert create_dispatch_notifier(app, Role.FRAUD, TENANT) is None
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_ENABLED", "true")
    with pytest.raises(AgentFailure):
        create_dispatch_notifier(app, Role.FRAUD, TENANT)
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_MANAGER_ID", str(MANAGER))
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_AGENT_USER_ID", str(AGENT_USER))
    hooks = []
    app.before_turn = hooks.append
    assert create_dispatch_notifier(app, Role.FRAUD, TENANT) is not None
    assert len(hooks) == 1


class ReferenceBinding(OfflineDispatchBinding):
    reference: str | None = REFERENCE

    async def admit_invocation(self, request):
        admission = await super().admit_invocation(request)
        return InvocationAdmission(
            principal=admission.principal, task=admission.task, claim_reference=self.reference
        )


class RecordingNotifier:
    def __init__(self, outcome="sent"):
        self.calls, self.outcome = [], outcome

    async def notify(self, reference, invocation_id, headers):
        self.calls.append((reference, invocation_id, headers.get("x-agent-foundry-call-id")))
        return self.outcome


def app_with(notifier_, reference=REFERENCE):
    task = make_task()
    binding = ReferenceBinding(task)
    binding.reference = reference
    runtime = AgentRuntime(binding, ScriptedPlanner([action(gaps=("human_required",))]))
    app = Starlette(
        routes=[
            Route(
                "/invocations",
                invocation_handler(runtime, task.tenant_id, task.role, notifier_),
                methods=["POST"],
            )
        ]
    )
    body = {
        "schema_version": "1",
        "invocation_id": str(uid("invocation")),
        "dispatch_id": str(uid("dispatch")),
    }
    return app, body


async def test_dispatch_notice_is_sent_before_run_and_does_not_change_the_result():
    recorder = RecordingNotifier("graph_post_403")
    app, body = app_with(recorder)
    response = await post(app, json=body, headers=WITH_CALL)
    assert response.status_code == 200
    assert response.json()["notice"] == "graph_post_403"
    assert recorder.calls == [(REFERENCE, UUID(body["invocation_id"]), CALL_ID)]
    assert CALL_ID not in response.text


async def test_dispatch_notice_receives_no_call_id_when_the_platform_sent_none():
    recorder = RecordingNotifier()
    app, body = app_with(recorder)
    response = await post(app, json=body)
    assert response.json()["notice"] == "sent"
    assert recorder.calls == [(REFERENCE, UUID(body["invocation_id"]), None)]


async def test_no_reference_or_no_notifier_sends_nothing():
    recorder = RecordingNotifier()
    app, body = app_with(recorder, reference=None)
    response = await post(app, json=body)
    assert response.status_code == 200
    assert response.json()["notice"] == "no_reference"
    assert recorder.calls == []
    app, body = app_with(None)
    response = await post(app, json=body)
    assert response.status_code == 200
    assert response.json()["notice"] == "disabled"


def test_claim_reference_is_validated_on_the_admission():
    task = make_task()
    principal = Principal(
        tenant_id=task.tenant_id,
        actor_id=task.actor_id,
        conversation_id="c",
        activity_id=str(uid("invocation")),
    )
    with pytest.raises(ValueError):
        InvocationAdmission(principal=principal, task=task, claim_reference="FW-bad")


class StubResponse:
    status_code = 200

    def __init__(self, body):
        self.body, self.headers = body, {}

    def text(self):
        return json.dumps(self.body)


def decode_segment(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)).decode()


class FoundryStateService:
    """Offline Foundry state-store service that answers 404 to any call without a call-id."""

    def __init__(self):
        self.stores, self.requests = {}, []

    def handle(self, request):
        call_id = request.headers.get("x-agent-foundry-call-id")
        self.requests.append((request.method, call_id))
        if call_id is None:
            raise FoundryStorageNotFoundError("missing", status_code=404)
        tail = urlsplit(request.url).path.split("/state_stores", 1)[1]
        parts = [part for part in tail.split("/") if part]
        if request.method == "POST" and not parts:
            name = json.loads(request.content)["name"]
            self.stores.setdefault(name, {})
            return StubResponse(self.state_store(name))
        name = decode_segment(parts[0])
        if name not in self.stores:
            raise FoundryStorageNotFoundError("missing", status_code=404)
        if len(parts) == 1:
            return StubResponse(self.state_store(name))
        key = decode_segment(parts[2])
        if request.method == "PUT":
            self.stores[name][key] = json.loads(request.content)["value"]
            return StubResponse(self.item(key))
        if key not in self.stores[name]:
            raise FoundryStorageNotFoundError("missing", status_code=404)
        return StubResponse(self.item(key, self.stores[name][key]))

    @staticmethod
    def state_store(name):
        return {
            "id": name,
            "object": "state_store",
            "name": name,
            "user_isolation": False,
            "item_ttl_seconds": 1,
            "created_at": 1,
            "updated_at": 1,
        }

    @staticmethod
    def item(key, value=None):
        item = {
            "id": "i",
            "object": "state_store.item",
            "key": key,
            "etag": "e",
            "created_at": 1,
            "updated_at": 1,
        }
        return item if value is None else {**item, "value": value}


async def test_real_foundry_storage_serves_the_reference_only_under_a_platform_call_id(
    monkeypatch,
):
    service = FoundryStateService()

    async def serve(_client, request):
        return service.handle(request)

    monkeypatch.setenv("FOUNDRY_HOSTING_ENVIRONMENT", "hosted")
    monkeypatch.setattr(FoundryStorageClient, "_send_storage_request", serve)
    storage = FoundryStorage(credential=OfflineCredential(), endpoint=PROJECT)
    try:
        target = examiner(storage)
        # The Teams turn runs under the platform request context.
        token = set_request_context(FoundryAgentRequestContext(call_id="turn-call"))
        try:
            context = SimpleNamespace(activity=teams_activity(), identity=None)
            assert await target.remember(context, None) is True
        finally:
            reset_request_context(token)
        assert {call for _, call in service.requests} == {"turn-call"}
        assert set(service.stores) == {target.key, target.diagnostic_key}
        with platform_context({"x-agent-foundry-call-id": "turn-call"}):
            assert (await target.diagnostic()).code() == "diag_1111111111"

        # The dispatcher's POST carries its own call-id and must read under that one.
        before = len(service.requests)
        sender = notifier(target)
        assert await sender.notify(REFERENCE, uid("invocation"), WITH_CALL) == "sent"
        assert {call for _, call in service.requests[before:]} == {CALL_ID}
        [(conversation, text)] = target.sent
        assert text.startswith("FraudScoring agent:") and REFERENCE in text
        reference = conversation.conversation_reference
        assert reference.conversation.id == "a:1"
        assert reference.get_continuation_activity().is_agentic_request()
        assert get_request_context().call_id is None

        # The live symptom: with no call-id the reference the Teams turn stored cannot be seen.
        assert await sender.notify(REFERENCE, uid("second"), {}) == "no_ref_hook_unseen_no_call_id"
    finally:
        await storage.aclose()


def test_platform_context_scopes_only_the_call_id_and_always_restores_the_caller():
    assert get_request_context().call_id is None
    with platform_context(WITH_CALL) as present:
        assert present is True
        assert get_request_context().call_id == CALL_ID
    assert get_request_context().call_id is None

    token = set_request_context(FoundryAgentRequestContext(call_id="outer-call"))
    try:
        # A request without a call-id must not borrow one from whatever is already bound.
        with platform_context({}) as present:
            assert present is False
            assert get_request_context().call_id is None
        with pytest.raises(RuntimeError), platform_context(WITH_CALL):
            raise RuntimeError("boom")
        assert get_request_context().call_id == "outer-call"
    finally:
        reset_request_context(token)
    assert get_request_context().call_id is None


class FailingStorage(MemoryStorage):
    """Fails the writes of either the reference (diagnostic=False) or the report."""

    def __init__(self, error, *, diagnostic):
        super().__init__()
        self.error, self.diagnostic = error, diagnostic

    async def write(self, changes):
        if any(key.endswith("/diagnostic") == self.diagnostic for key in changes):
            raise self.error
        await super().write(changes)


async def test_report_write_failure_never_blocks_the_turn_or_leaks_the_cause(
    safe_diagnostics,  # noqa: F811
):
    storage = FailingStorage(RuntimeError("secret detail"), diagnostic=True)
    target = examiner(storage)
    context = SimpleNamespace(activity=teams_activity(), identity=None)

    assert await target.remember(context, None) is True

    assert list(storage.items) == [target.key]
    events = diagnostics(safe_diagnostics)
    outcomes = [event["outcome"] for event in events if event["event"] == "dispatch_notify_hook"]
    assert outcomes == ["report_write_failed_runtimeerror"]
    assert "secret" not in safe_diagnostics.getvalue()


async def test_the_longest_report_code_still_fits_the_dispatchers_notice_contract():
    failure = type("VeryLongStorageFailureNameThatKeepsGoing", (Exception,), {"status_code": 503})
    storage = FailingStorage(failure("secret detail"), diagnostic=False)
    target = examiner(storage)
    context = SimpleNamespace(activity=teams_activity(), identity=None)

    assert await target.remember(context, None) is True
    assert list(storage.items) == [target.diagnostic_key]

    code = await notifier(target).notify(REFERENCE, uid("invocation"), {})

    assert code == "no_ref_diag_1111111100_write_failed_verylongstoragefailurenameth_503_no_call_id"
    assert len(code) <= 80 and NOTICE_CODE.fullmatch(code)


async def test_a_stalled_reference_lookup_is_abandoned_with_a_fixed_code(monkeypatch):
    class Stalled(FakeTarget):
        async def load(self):
            await asyncio.Event().wait()

    monkeypatch.setattr("filewize_agents.dispatch_notify.NOTIFY_TIMEOUT_SECONDS", 0.01)
    sender = notifier(Stalled())

    assert await sender.notify(REFERENCE, uid("invocation"), WITH_CALL) == "timeout"
    assert await sender.notify(REFERENCE, uid("other"), {}) == "timeout_no_call_id"
    assert not sender.sent


def test_only_the_notifier_outcome_template_is_allowlisted_in_diagnostics(
    safe_diagnostics,  # noqa: F811
):
    hook = logging.getLogger("filewize_agents")
    hook.info("dispatch_notify_hook outcome=%s", "diag_1111111110")
    hook.info("dispatch_notify_hook outcome=%s", "Secret: https://x.example/y")
    hook.info("dispatch_notify_hook outcome=%s", "a" * 81)
    hook.info("dispatch_notify_hook outcome=%s extra=%s", "diag_1111111110", "Secret: x")
    logging.getLogger("filewize_agents.other").info(
        "dispatch_notify_hook outcome=%s", "diag_1111111110"
    )

    events = diagnostics(safe_diagnostics)

    assert (events[0]["event"], events[0]["outcome"]) == ("dispatch_notify_hook", "diag_1111111110")
    assert [event["event"] for event in events[1:]] == ["sdk_diagnostic"] * 4
    assert all("outcome" not in event for event in events[1:])
    assert "Secret" not in safe_diagnostics.getvalue()


def hook_conversation(**override):
    """The reference the hook captures from the examiner's Teams message."""
    activity = teams_activity(**{"id": "act-1", "text": "hi", **override})
    return Conversation.from_turn_context(SimpleNamespace(activity=activity, identity=None))


def selftest_context(**override):
    """A Teams turn for the examiner's message, plus the replies the turn is asked to send."""
    replies = []

    async def send_activity(text):
        replies.append(text)

    activity = teams_activity(**{"text": "notify-test", "id": "act-1", **override})
    return SimpleNamespace(activity=activity, identity=None, send_activity=send_activity), replies


def set_selftest_timing(monkeypatch, *, delay, timeout=None):
    monkeypatch.setattr("filewize_agents.dispatch_notify.SELFTEST_DELAY_SECONDS", delay)
    if timeout is not None:
        monkeypatch.setattr("filewize_agents.dispatch_notify.SELFTEST_TIMEOUT_SECONDS", timeout)
        monkeypatch.setattr("filewize_agents.dispatch_notify.NOTIFY_TIMEOUT_SECONDS", timeout)


async def test_notify_test_from_the_examiner_probes_in_and_after_the_turn_then_replies(
    monkeypatch,
    safe_diagnostics,  # noqa: F811
):
    set_selftest_timing(monkeypatch, delay=0.01)
    storage = MemoryStorage()
    target = examiner(storage)
    context, replies = selftest_context(text=" Notify-TEST ")

    assert await target.remember(context, None) is False

    # The examiner's message is still remembered, and only the in-turn probe has been sent: the
    # second one is scheduled, so the reply is not held up and really arrives after the turn.
    assert target.key in storage.items
    assert [text for _, text in target.sent] == [
        "FraudScoring agent self-test T2: proactive message during your message."
    ]
    assert len(target.background) == 1
    [reply] = replies
    assert "T2, proactive message during this turn: sent" in reply
    assert "after this turn: scheduled" in reply
    assert "Service host: smba.example" in reply
    assert "Anonymous claims: yes" in reply
    [encoded] = re.findall(r"```\n(\S+)\n```", reply)
    assert decode_reference(encoded).conversation_reference.conversation.id == "a:1"
    assert "act-1" not in decode_segment(encoded)

    await asyncio.gather(*target.background)

    assert [text for _, text in target.sent][1:] == [
        "FraudScoring agent self-test T3: proactive message after the turn ended."
    ]
    assert not target.background
    stages = [
        (event["stage"], event["outcome"])
        for event in diagnostics(safe_diagnostics)
        if event["event"] == "dispatch_notify_selftest"
    ]
    assert stages == [("t2", "sent"), ("t3", "sent")]


@pytest.mark.parametrize(
    "override",
    [
        {"text": "hello"},
        {"text": "notify-test please"},
        {"from": {"id": "29:x", "aadObjectId": str(uid("someone-else"))}},
        {"conversation": {"id": "a:1", "conversationType": "groupChat", "tenantId": str(TENANT)}},
    ],
    ids=["other-text", "extra-words", "other-sender", "group-chat"],
)
async def test_only_the_examiners_exact_notify_test_message_is_consumed(override):
    target = examiner()
    context, replies = selftest_context(**override)

    assert await target.remember(context, None) is True

    assert not target.sent and not replies and not target.background


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RuntimeError("secret detail"), "send_failed_runtimeerror"),
        (StatusError("secret detail"), "send_failed_statuserror_403"),
    ],
)
async def test_notify_test_reports_a_failed_send_as_a_fixed_code_and_still_replies(
    monkeypatch, error, code
):
    set_selftest_timing(monkeypatch, delay=0)
    target = examiner(send_error=error)
    context, replies = selftest_context()

    assert await target.remember(context, None) is False
    await asyncio.gather(*target.background)

    [reply] = replies
    assert f"proactive message during this turn: {code}\n" in reply
    assert "secret" not in reply and not target.sent


async def test_notify_test_gives_up_on_a_stalled_send_with_a_timeout_code(monkeypatch):
    class Stalled(RecordingExaminer):
        async def send(self, conversation, text):
            await asyncio.Event().wait()

    set_selftest_timing(monkeypatch, delay=0, timeout=0.01)
    target = Stalled(MemoryStorage())
    context, replies = selftest_context()

    assert await target.remember(context, None) is False
    await asyncio.gather(*target.background)

    assert "proactive message during this turn: timeout\n" in replies[0]


async def test_notify_test_never_raises_when_the_reply_fails_and_logs_only_fixed_codes(
    monkeypatch,
    safe_diagnostics,  # noqa: F811
):
    set_selftest_timing(monkeypatch, delay=0)
    target = examiner(send_error=RuntimeError("secret detail"))
    context, _ = selftest_context()

    async def refuse(text):
        raise RuntimeError("secret detail")

    context.send_activity = refuse

    assert await target.remember(context, None) is False
    await asyncio.gather(*target.background)

    stages = sorted(
        (event["stage"], event["outcome"])
        for event in diagnostics(safe_diagnostics)
        if event["event"] == "dispatch_notify_selftest"
    )
    assert stages == [
        ("reply", "selftest_failed_runtimeerror"),
        ("t2", "send_failed_runtimeerror"),
        ("t3", "send_failed_runtimeerror"),
    ]
    assert "secret" not in safe_diagnostics.getvalue()


def test_an_encoded_reference_round_trips_without_the_activity_id_and_ignores_line_breaks():
    conversation = hook_conversation()
    assert conversation.conversation_reference.activity_id == "act-1"

    encoded = encode_reference(conversation)
    restored = decode_reference(encoded)

    assert re.fullmatch(r"[A-Za-z0-9_-]+", encoded)
    assert restored.conversation_reference.activity_id is None
    assert restored.conversation_reference.conversation.id == "a:1"
    assert str(restored.conversation_reference.service_url) == "https://smba.example/"
    pasted = "\r\n  ".join(encoded[start : start + 40] for start in range(0, len(encoded), 40))
    assert decode_reference(f"\n{pasted}\n").conversation_reference.conversation.id == "a:1"


def reference_without(*path):
    """A valid encoded reference with one entry of its conversation reference removed."""
    item = json.loads(decode_segment(encode_reference(hook_conversation())))
    holder = item["conversation_reference"]
    for name in path[:-1]:
        holder = holder[name]
    del holder[path[-1]]
    return base64.urlsafe_b64encode(json.dumps(item).encode()).decode()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "!!!",
        "not-a-reference",
        base64.urlsafe_b64encode(b"not json").decode(),
        base64.urlsafe_b64encode(b'["claims"]').decode(),
        base64.urlsafe_b64encode(b'{"claims":{}}').decode(),
        reference_without("serviceUrl"),
        reference_without("conversation", "id"),
    ],
    ids=[
        "empty",
        "blank",
        "punctuation",
        "not-base64-json",
        "not-json",
        "not-an-object",
        "no-reference",
        "no-service-url",
        "no-conversation-id",
    ],
)
def test_a_malformed_reference_is_rejected_with_only_a_fixed_code(value):
    with pytest.raises(AgentFailure) as failure:
        decode_reference(value)

    assert str(failure.value) == "dispatch_notify_configuration_invalid"
    assert failure.value.__suppress_context__


def configured(monkeypatch, value):
    """An app and its registered hooks, with the notifier enabled for the examiner's chat."""
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_ENABLED", "true")
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_MANAGER_ID", str(MANAGER))
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_AGENT_USER_ID", str(AGENT_USER))
    monkeypatch.setenv("FILEWIZE_DISPATCH_NOTIFY_STATIC_REFERENCE", value)
    hooks = []
    return SimpleNamespace(options=SimpleNamespace(storage=None), before_turn=hooks.append), hooks


async def test_a_configured_reference_is_used_with_no_storage_and_no_call_id(monkeypatch):
    app, hooks = configured(monkeypatch, f"  {encode_reference(hook_conversation())}\n")

    sender = create_dispatch_notifier(app, Role.FRAUD, TENANT)

    assert sender is not None and len(hooks) == 1
    sent = []

    async def record(conversation, text):
        sent.append((conversation, text))

    sender.target.send = record
    assert await sender.notify(REFERENCE, uid("invocation"), {}) == "sent"
    [(conversation, text)] = sent
    assert conversation.conversation_reference.conversation.id == "a:1"
    assert REFERENCE in text


@pytest.mark.parametrize(
    "override",
    [
        {
            "conversation": {
                "id": "a:1",
                "conversationType": "personal",
                "tenantId": str(uid("other-tenant")),
            }
        },
        {"from": {"id": "29:x", "aadObjectId": str(uid("someone-else"))}},
        {
            "recipient": {
                "id": "28:y",
                "role": "agenticUser",
                "agenticUserId": str(uid("other-agent-user")),
                "agenticAppId": str(INSTANCE),
                "tenantId": str(TENANT),
            }
        },
        {"serviceUrl": "http://smba.example/"},
        {"conversation": {"id": "a:1", "conversationType": "groupChat", "tenantId": str(TENANT)}},
    ],
    ids=["other-tenant", "other-sender", "other-agent-user", "plain-http", "group-chat"],
)
def test_a_configured_reference_to_any_other_chat_is_refused_before_any_hook_is_added(
    monkeypatch, override
):
    app, hooks = configured(monkeypatch, encode_reference(hook_conversation(**override)))

    with pytest.raises(AgentFailure, match="dispatch_notify_configuration_invalid"):
        create_dispatch_notifier(app, Role.FRAUD, TENANT)

    assert not hooks


def test_a_garbled_configured_reference_is_refused_and_a_blank_one_means_none(monkeypatch):
    app, hooks = configured(monkeypatch, "not-a-reference")
    with pytest.raises(AgentFailure, match="dispatch_notify_configuration_invalid"):
        create_dispatch_notifier(app, Role.FRAUD, TENANT)
    assert not hooks

    app, hooks = configured(monkeypatch, " \n")
    sender = create_dispatch_notifier(app, Role.FRAUD, TENANT)
    assert sender.target.static_reference is None and len(hooks) == 1


class FakeAdapter:
    """Records what the SDK's proactive path hands the channel adapter, and the headers then."""

    def __init__(self, error=None):
        self.error, self.calls, self.sent = error, [], []

    async def continue_conversation_with_claims(self, claims, continuation, callback):
        self.calls.append(
            SimpleNamespace(
                anonymous=claims.allow_anonymous,
                continuation=continuation,
                headers=HeaderPropagationContext.collect_headers(),
            )
        )
        if self.error:
            raise self.error

        async def send_activity(activity):
            self.sent.append(activity)

        await callback(SimpleNamespace(send_activity=send_activity))


def proactive_examiner(adapter):
    """The real send path over a fake adapter, so no network and no Teams are involved."""
    app = SimpleNamespace(
        options=SimpleNamespace(storage=MemoryStorage()),
        adapter=adapter,
        _agent_name="FraudScoring",
    )
    return ExaminerConversation(
        app, role=Role.FRAUD, manager_id=MANAGER, agent_user_id=AGENT_USER, tenant_id=TENANT
    )


async def test_a_send_outside_any_turn_carries_the_agents_identity_headers_and_restores_them():
    HeaderPropagationContext.reset()
    adapter = FakeAdapter()

    await proactive_examiner(adapter).send(hook_conversation(), "hello")

    [call] = adapter.calls
    assert call.anonymous is True
    assert (call.continuation.type, call.continuation.name) == ("event", "ContinueConversation")
    assert call.headers == {
        "AgentRegistrar": "A365",
        "AgentID": str(INSTANCE),
        "AgentName": "FraudScoring",
        "Agent-Referrer": "msteams",
    }
    assert [(activity.type, activity.text) for activity in adapter.sent] == [("message", "hello")]
    assert HeaderPropagationContext.providers() == []


async def test_a_send_inside_a_turn_leaves_the_turns_own_header_providers_alone():
    class TurnProvider(HeaderValueProvider):
        def get_headers(self):
            return {"X-Turn": "own"}

    provider = TurnProvider()
    HeaderPropagationContext.reset()
    HeaderPropagationContext.register(provider)
    adapter = FakeAdapter()
    try:
        await proactive_examiner(adapter).send(hook_conversation(), "hello")

        assert adapter.calls[0].headers == {"X-Turn": "own"}
        assert HeaderPropagationContext.providers() == [provider]
    finally:
        HeaderPropagationContext.reset()


async def test_a_failed_send_outside_any_turn_propagates_and_still_restores_the_headers():
    HeaderPropagationContext.reset()
    adapter = FakeAdapter(error=StatusError("secret detail"))

    with pytest.raises(StatusError):
        await proactive_examiner(adapter).send(hook_conversation(), "hello")

    assert HeaderPropagationContext.providers() == []


async def test_a_reference_stored_by_the_hook_is_delivered_by_the_real_proactive_send():
    adapter = FakeAdapter()
    target = proactive_examiner(adapter)
    turn = SimpleNamespace(activity=teams_activity(), identity=None)
    assert await target.remember(turn, None) is True

    assert await notifier(target).notify(REFERENCE, uid("invocation"), WITH_CALL) == "sent"

    [activity] = adapter.sent
    assert activity.text.startswith("FraudScoring agent:") and REFERENCE in activity.text
    assert adapter.calls[0].headers["AgentID"] == str(INSTANCE)


def test_only_the_selftest_template_with_code_shaped_arguments_is_allowlisted_in_diagnostics(
    safe_diagnostics,  # noqa: F811
):
    template = "dispatch_notify_selftest stage=%s outcome=%s"
    selftest = logging.getLogger("filewize_agents")
    selftest.info(template, "t2", "send_failed_statuserror_403")
    selftest.info(template, "T2", "sent")
    selftest.info(template, "a" * 17, "sent")
    selftest.info(template, "t2", "Secret: https://x.example/y")
    selftest.info(template, "t2", "a" * 81)
    selftest.info("dispatch_notify_selftest stage=%s", "t2")
    logging.getLogger("filewize_agents.other").info(template, "t2", "sent")

    events = diagnostics(safe_diagnostics)

    assert (events[0]["event"], events[0]["stage"], events[0]["outcome"]) == (
        "dispatch_notify_selftest",
        "t2",
        "send_failed_statuserror_403",
    )
    assert [event["event"] for event in events[1:]] == ["sdk_diagnostic"] * 6
    assert all("outcome" not in event and "stage" not in event for event in events[1:])
    assert "Secret" not in safe_diagnostics.getvalue()
