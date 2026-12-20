"""Tell the assigned examiner in Teams that a dispatched claim was received.

Uses the Agents SDK proactive route over the agent's own Teams conversation with the examiner.
The reference is captured when the examiner first messages the agent, then reused for
notices with no Teams turn required. The message carries only the claim reference and a
status sentence. It is a courtesy signal: failures are reported as a fixed code and never
change the invocation outcome.

Foundry storage is scoped by the platform call id. The activity endpoint binds it for Teams
turns, but the custom /invocations route does not, so `platform_context` binds it from the
request headers around the notifier's storage calls.

A reference written by a Teams turn has not been readable from a dispatch call, so a reference
can also be configured statically (`FILEWIZE_DISPATCH_NOTIFY_STATIC_REFERENCE`, produced by
`encode_reference`). The examiner's `notify-test` message exercises the send from inside a turn
and after it, and replies with that encoded reference. That self-test is temporary.
"""

import asyncio
import base64
import json
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from urllib.parse import urlparse
from uuid import UUID

from azure.ai.agentserver.core import (
    FoundryAgentRequestContext,
    get_request_context,
    reset_request_context,
    set_request_context,
)
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core.app.proactive import Conversation, Proactive, ProactiveOptions
from microsoft_agents.hosting.core.header_propagation import (
    AgenticHeaderProvider,
    HeaderPropagationContext,
)
from microsoft_agents.hosting.core.storage import StoreItem

from .bindings import AgentFailure
from .contracts import Role

logger = logging.getLogger("filewize_agents")
REFERENCE = re.compile(r"FW-[0-9]{4}-[A-F0-9]{8}")
NOTIFY_TIMEOUT_SECONDS = 15
REMEMBERED = 512
CALL_ID_HEADER = "x-agent-foundry-call-id"
MAX_CODE = 80  # the dispatcher accepts only [a-z0-9_]{1,80}
NO_CALL_ID = "_no_call_id"
SELFTEST_COMMAND = "notify-test"
SELFTEST_TIMEOUT_SECONDS = 10
SELFTEST_DELAY_SECONDS = 20


@contextmanager
def platform_context(headers: Mapping[str, str]) -> Iterator[bool]:
    """Bind the platform call id from request headers; yields whether one was present.

    Foundry storage resolves the agent's stores from this id. It is never logged or returned.
    """
    call_id = headers.get(CALL_ID_HEADER) or None
    token = set_request_context(FoundryAgentRequestContext(call_id=call_id))
    try:
        yield call_id is not None
    finally:
        reset_request_context(token)


def _failure_code(prefix: str, error: Exception) -> str:
    """Reduce an SDK error to a fixed code; messages can carry URLs and trace details."""
    name = re.sub(r"[^a-z0-9]+", "_", type(error).__name__.lower())[:28].strip("_")
    code = f"{prefix}_{name}"
    for attribute in ("status_code", "status"):
        status = getattr(error, attribute, None)
        if isinstance(status, int) and 100 <= status <= 599:
            return f"{code}_{status}"[:MAX_CODE]
    return code[:MAX_CODE]


def _code(base: str, *, call_id: bool) -> str:
    """Failure codes say when no call id reached storage, which scopes every read and write."""
    if call_id:
        return base[:MAX_CODE]
    return base[: MAX_CODE - len(NO_CALL_ID)] + NO_CALL_ID


def encode_reference(conversation: Conversation) -> str:
    """One line of base64url for a conversation reference; carries identifiers, never a token.

    The activity id belongs to one turn and has no effect on a proactive send, so it is dropped.
    """
    item = conversation.store_item_to_json()
    item["conversation_reference"].pop("activityId", None)
    raw = json.dumps(item, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_reference(value: str) -> Conversation:
    """Inverse of `encode_reference`; whitespace from a copied chat message is ignored."""
    try:
        compact = "".join(value.split())
        raw = base64.urlsafe_b64decode(compact + "=" * (-len(compact) % 4))
        conversation = Conversation.from_json_to_store_item(json.loads(raw))
        conversation.validate()
    except Exception:
        raise AgentFailure("dispatch_notify_configuration_invalid") from None
    return conversation


@contextmanager
def agentic_headers(continuation: Activity, agent_name: str) -> Iterator[None]:
    """Give a send made outside any turn the identity headers a turn registers for itself.

    The activity pipeline registers an `AgenticHeaderProvider` per turn, and the connector merges
    its headers into every request. A dispatch call has no turn, so it would send none. A send
    made in or after a turn already has the turn's provider and is left alone.
    """
    if HeaderPropagationContext.providers():
        yield
        return
    HeaderPropagationContext.reset()
    HeaderPropagationContext.register(AgenticHeaderProvider(continuation, agent_name))
    try:
        yield
    finally:
        HeaderPropagationContext.reset()


class ConditionReport(StoreItem):
    """What the before-turn hook saw for one message: booleans and a fixed code, no identifiers."""

    FLAGS = (
        "message",
        "teams",
        "personal",
        "conversation_tenant",
        "sender",
        "agentic",
        "agentic_tenant",
        "agentic_user",
        "call_id",
        "stored",
    )

    def __init__(self, flags: dict[str, bool], error: str = ""):
        self.flags, self.error = flags, error

    def code(self) -> str:
        """`diag_` plus one 0/1 character per entry of FLAGS, then the write error if any."""
        bits = "".join("1" if self.flags.get(name) is True else "0" for name in self.FLAGS)
        return f"diag_{bits}_{self.error}" if self.error else f"diag_{bits}"

    def store_item_to_json(self) -> dict:
        return {"flags": self.flags, "error": self.error}

    @staticmethod
    def from_json_to_store_item(json_data: dict) -> "ConditionReport":
        flags, error = json_data.get("flags"), json_data.get("error")
        return ConditionReport(
            {name: flags.get(name) is True for name in ConditionReport.FLAGS}
            if isinstance(flags, dict)
            else {},
            error if isinstance(error, str) and re.fullmatch(r"[a-z0-9_]{1,48}", error) else "",
        )


class ExaminerConversation:
    """The agent's personal Teams conversation with its examiner, kept in app storage."""

    def __init__(
        self,
        app,
        *,
        role: Role,
        manager_id: UUID,
        agent_user_id: UUID,
        tenant_id: UUID,
        static_reference: Conversation | None = None,
    ):
        if agent_user_id == manager_id:
            raise AgentFailure("dispatch_notify_configuration_invalid")
        self.app, self.role, self.manager_id = app, role, manager_id
        self.agent_user_id, self.tenant_id = agent_user_id, tenant_id
        if static_reference is not None and not self._is_examiner_reference(static_reference):
            raise AgentFailure("dispatch_notify_configuration_invalid")
        self.static_reference = static_reference
        # Not matched by the platform's per-user scoping, so a dispatch call can read it back.
        self.key = f"filewize/notify-target/{role.value}/{manager_id}"
        self.diagnostic_key = self.key + "/diagnostic"
        self.background: set[asyncio.Task] = set()

    @property
    def _storage(self):
        return self.app.options.storage

    @property
    def _agent_name(self) -> str:
        """The name the activity pipeline puts in its identity headers, when the app has one."""
        return str(getattr(self.app, "_agent_name", "") or self.role.value)

    def _is_examiner_reference(self, conversation: Conversation) -> bool:
        """True for a reference to the examiner's personal chat with this agent, over https."""
        try:
            reference = conversation.conversation_reference
            probe = Activity(type="message")
            probe.apply_conversation_reference(reference, is_incoming=True)
            return str(reference.service_url).startswith("https://") and self.matches(probe)
        except Exception:
            return False

    def matches(self, activity: Activity) -> bool:
        """True only for the examiner's personal chat with this agent instance's user."""
        conversation = activity.conversation
        sender = activity.from_property
        try:
            return bool(
                activity.type == "message"
                and activity.channel_id is not None
                and activity.channel_id.channel == "msteams"
                and conversation is not None
                and conversation.conversation_type == "personal"
                and str(conversation.tenant_id) == str(self.tenant_id)
                and sender is not None
                and str(sender.aad_object_id) == str(self.manager_id)
                and activity.is_agentic_request()
                and str(activity.get_agentic_tenant_id()) == str(self.tenant_id)
                and str(activity.get_agentic_user()) == str(self.agent_user_id)
            )
        except Exception:
            return False

    def diagnose(self, activity: Activity) -> dict[str, bool]:
        """Which match conditions hold, as booleans only; hosted logs are redacted."""
        conversation, sender = activity.conversation, activity.from_property

        def check(test) -> bool:
            try:
                return bool(test())
            except Exception:
                return False

        return {
            "message": activity.type == "message",
            "teams": check(lambda: activity.channel_id.channel == "msteams"),
            "personal": check(lambda: conversation.conversation_type == "personal"),
            "conversation_tenant": check(
                lambda: str(conversation.tenant_id) == str(self.tenant_id)
            ),
            "sender": check(lambda: str(sender.aad_object_id) == str(self.manager_id)),
            "agentic": check(activity.is_agentic_request),
            "agentic_tenant": check(
                lambda: str(activity.get_agentic_tenant_id()) == str(self.tenant_id)
            ),
            "agentic_user": check(
                lambda: str(activity.get_agentic_user()) == str(self.agent_user_id)
            ),
        }

    async def remember(self, context, _state) -> bool:
        """Before-turn hook: store the reference and a flag report; never blocks the turn.

        The outcome is logged as a fixed code only, because hosted logs are redacted. The one
        message it consumes is the examiner's own `notify-test`.
        """
        activity = context.activity
        if activity.type != "message":
            return True
        from_examiner = self.matches(activity)
        outcome = "hook_failed"
        try:
            report = ConditionReport(self.diagnose(activity))
            report.flags["call_id"] = get_request_context().call_id is not None
            report.flags["stored"] = False
            if from_examiner:
                try:
                    await self._storage.write({self.key: Conversation.from_turn_context(context)})
                    report.flags["stored"] = True
                except Exception as failure:
                    report.error = _failure_code("write_failed", failure)
            try:
                await self._storage.write({self.diagnostic_key: report})
                outcome = report.code()
            except Exception as failure:
                outcome = _failure_code("report_write_failed", failure)
        except Exception:
            pass
        logger.info("dispatch_notify_hook outcome=%s", outcome)
        if from_examiner and " ".join((activity.text or "").split()).lower() == SELFTEST_COMMAND:
            await self._selftest(context)
            return False
        return True

    async def load(self) -> Conversation | None:
        """The configured reference when there is one; otherwise what the hook stored."""
        if self.static_reference is not None:
            return self.static_reference
        found = await self._storage.read([self.key], target_cls=Conversation)
        return found.get(self.key)

    async def diagnostic(self) -> ConditionReport | None:
        found = await self._storage.read([self.diagnostic_key], target_cls=ConditionReport)
        return found.get(self.diagnostic_key)

    async def send(self, conversation: Conversation, text: str) -> None:
        proactive = Proactive(self.app, ProactiveOptions(storage=self._storage))
        continuation = conversation.conversation_reference.get_continuation_activity()
        with agentic_headers(continuation, self._agent_name):
            await proactive.send_activity(
                self.app.adapter, conversation, Activity(type="message", text=text)
            )

    # --- Temporary self-test: remove with SELFTEST_* once the notifier is proven or dropped. ---

    async def _probe(self, conversation: Conversation, text: str, seconds: float) -> str:
        """Send once and return a fixed code; proves the proactive path, never raises."""
        try:
            async with asyncio.timeout(seconds):
                await self.send(conversation, text)
        except TimeoutError:
            return "timeout"
        except Exception as failure:
            return _failure_code("send_failed", failure)
        return "sent"

    async def _delayed_probe(self, conversation: Conversation) -> None:
        try:
            await asyncio.sleep(SELFTEST_DELAY_SECONDS)
            outcome = await self._probe(
                conversation,
                f"{self.role.value} agent self-test T3: proactive message after the turn ended.",
                NOTIFY_TIMEOUT_SECONDS,
            )
        except Exception as failure:
            outcome = _failure_code("probe_failed", failure)
        logger.info("dispatch_notify_selftest stage=%s outcome=%s", "t3", outcome)

    def _selftest_text(self, conversation: Conversation, t2: str) -> str:
        """Identifiers only: the host, whether claims are anonymous, and the encoded reference."""
        host = urlparse(str(conversation.conversation_reference.service_url)).hostname
        anonymous = Conversation.identity_from_claims(conversation.claims).allow_anonymous
        return "\n\n".join(
            (
                f"{self.role.value} agent notify self-test.",
                f"T2, proactive message during this turn: {t2}",
                f"T3, proactive message {SELFTEST_DELAY_SECONDS} seconds after this turn: "
                "scheduled",
                f"Service host: {host or 'unknown'}",
                f"Anonymous claims: {'yes' if anonymous else 'no'}",
                f"Reference:\n```\n{encode_reference(conversation)}\n```",
            )
        )

    async def _selftest(self, context) -> None:
        """Run both probes from the examiner's own turn and reply with the results; never raises."""
        stage = "setup"
        try:
            conversation = Conversation.from_turn_context(context)
            stage = "t2"
            t2 = await self._probe(
                conversation,
                f"{self.role.value} agent self-test T2: proactive message during your message.",
                SELFTEST_TIMEOUT_SECONDS,
            )
            logger.info("dispatch_notify_selftest stage=%s outcome=%s", "t2", t2)
            task = asyncio.create_task(self._delayed_probe(conversation))
            self.background.add(task)
            task.add_done_callback(self.background.discard)
            stage = "reply"
            await context.send_activity(self._selftest_text(conversation, t2))
        except Exception as failure:
            outcome = _failure_code("selftest_failed", failure)
            logger.info("dispatch_notify_selftest stage=%s outcome=%s", stage, outcome)


class DispatchNotifier:
    def __init__(self, target: ExaminerConversation, *, role: Role):
        self.target, self.role = target, role
        self.sent: OrderedDict[UUID, None] = OrderedDict()

    async def notify(
        self, claim_reference: str, invocation_id: UUID, headers: Mapping[str, str]
    ) -> str:
        """Return a fixed outcome code; never raises for delivery problems.

        `headers` are the inbound request's, a case-insensitive mapping; they carry the
        platform call id that scopes the storage reads.
        """
        if not REFERENCE.fullmatch(claim_reference):
            return "reference_invalid"
        # Per-process memory only: a restart can repeat a courtesy notice, which is harmless.
        if invocation_id in self.sent:
            return "duplicate_suppressed"
        text = (
            f"{self.role.value} agent: I received claim {claim_reference} "
            "and will process it. I will report any outcome that needs your attention."
        )
        with platform_context(headers) as call_id:
            code = await self._deliver(text, call_id=call_id)
        if code == "sent":
            self.sent[invocation_id] = None
            while len(self.sent) > REMEMBERED:
                self.sent.popitem(last=False)
        return code

    async def _deliver(self, text: str, *, call_id: bool) -> str:
        stage = "reference_read_failed"
        try:
            async with asyncio.timeout(NOTIFY_TIMEOUT_SECONDS):
                conversation = await self.target.load()
                if conversation is None:
                    return _code(await self._missing_reference(), call_id=call_id)
                stage = "send_failed"
                await self.target.send(conversation, text)
        except TimeoutError:
            return _code("timeout", call_id=call_id)
        except Exception as error:
            return _code(_failure_code(stage, error), call_id=call_id)
        return "sent"

    async def _missing_reference(self) -> str:
        """Explain a missing reference from the hook's report, when it left one."""
        try:
            report = await self.target.diagnostic()
        except Exception as error:
            return _failure_code("no_ref_diag_failed", error)
        return "no_ref_hook_unseen" if report is None else f"no_ref_{report.code()}"


def create_dispatch_notifier(app, role: Role, tenant_id: UUID) -> DispatchNotifier | None:
    if os.environ.get("FILEWIZE_DISPATCH_NOTIFY_ENABLED") != "true":
        return None
    try:
        manager, agent_user = (
            UUID(os.environ[f"FILEWIZE_DISPATCH_NOTIFY_{name}"])
            for name in ("MANAGER_ID", "AGENT_USER_ID")
        )
        encoded = os.environ.get("FILEWIZE_DISPATCH_NOTIFY_STATIC_REFERENCE", "").strip()
        target = ExaminerConversation(
            app,
            role=role,
            manager_id=manager,
            agent_user_id=agent_user,
            tenant_id=tenant_id,
            static_reference=decode_reference(encoded) if encoded else None,
        )
    except (KeyError, ValueError):
        raise AgentFailure("dispatch_notify_configuration_invalid") from None
    app.before_turn(target.remember)
    return DispatchNotifier(target, role=role)
