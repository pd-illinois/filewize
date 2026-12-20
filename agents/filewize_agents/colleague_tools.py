"""Deterministic human intents -> protected grants -> exact adapters and receipts."""

import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import httpx
from microsoft_agents.hosting.core import TurnContext
from pydantic import ValidationError

from .bindings import AgentFailure
from .colleague_actions import (
    METADATA,
    ActionGrant,
    ActionIntent,
    ActionRequest,
    EffectReceipt,
    EventAdmission,
    MeetingResource,
    PlannerResource,
    WordResource,
    adapter_digest,
    adapter_request,
    canonical_hash,
    load_policy,
    parse_action,
)
from .colleague_graph import AgentUserToken, HiredGraph
from .colleague_meeting_events import OccurrenceEvent
from .contracts import Contract, Principal


class EventPacket(Contract):
    schema_version: Literal["1"] = "1"
    intent: ActionIntent
    event: OccurrenceEvent


async def action_rpc(authority, request_id, policy_hash, request_digest, operation, **fields):
    key = uuid4()
    return await authority.colleague_action(
        ActionRequest(
            message_id=key,
            invocation_id=key,
            expires_at=datetime.now(UTC) + timedelta(seconds=15),
            operation=operation,
            request_id=request_id,
            policy_hash=policy_hash,
            request_digest=request_digest,
            **fields,
        )
    )


class RemoteEffects:
    def __init__(self, authority, grant):
        self.authority, self.grant = authority, grant

    async def call(self, operation, **fields):
        return await action_rpc(
            self.authority,
            self.grant.intent.request_id,
            self.grant.policy_hash,
            self.grant.request_digest,
            operation,
            **fields,
        )

    async def current(self):
        fresh = ActionGrant.model_validate(await self.call("authorize"))
        if fresh.model_dump(exclude={"effect_state"}) != self.grant.model_dump(
            exclude={"effect_state"}
        ) or fresh.expires_at <= datetime.now(UTC):
            raise AgentFailure("colleague_action_grant_changed")
        return fresh

    async def begin(self, request_id, request_digest):
        if (
            request_id != self.grant.intent.request_id
            or request_digest != self.grant.request_digest
        ):
            raise AgentFailure("colleague_effect_intent_mismatch")
        await self.call("begin")

    async def prepare(self, request_id, **metadata):
        self._id(request_id)
        await self.call("prepare", receipt=EffectReceipt(state="reserved", metadata=metadata))

    def _id(self, request_id):
        if request_id != self.grant.intent.request_id:
            raise AgentFailure("colleague_effect_intent_mismatch")

    async def record(
        self, request_id, *, state=None, outcome=None, provider_id=None, metadata=None, result=None
    ):
        self._id(request_id)
        if result is not None:
            metadata = {
                name: str(getattr(result, name)) for name in METADATA if hasattr(result, name)
            }
        await self.call(
            "record",
            receipt=EffectReceipt(
                state=state,
                outcome=outcome,
                provider_id=provider_id,
                metadata=metadata or {},
            ),
        )

    async def inspect(self):
        return (await self.call("inspect"))["effect"]


class ColleagueTools:
    def __init__(self, authority, scope, connections):
        self.authority, self.scope, self.connections = authority, scope, connections

    def _principal(self, context, resource, intent):
        self.scope.check_identity(context, self.authority)
        activity = context.activity
        if (
            activity.type != "message"
            or activity.channel_id is None
            or activity.channel_id.channel != "msteams"
            or activity.conversation is None
            or activity.from_property is None
        ):
            raise AgentFailure("colleague_explicit_teams_request_required")
        try:
            principal = Principal(
                tenant_id=activity.conversation.tenant_id,
                actor_id=activity.from_property.aad_object_id,
                conversation_id=activity.conversation.id,
                activity_id=activity.id,
            )
        except ValidationError:
            raise AgentFailure("colleague_explicit_identity_missing") from None
        if (
            principal.tenant_id != self.scope.tenant_id
            or principal.actor_id != self.scope.manager_id
        ):
            raise AgentFailure("colleague_explicit_manager_required")
        if intent.operation == "meeting_chat":
            mentions = [
                getattr(entity, "mentioned", None)
                for entity in activity.entities or []
                if getattr(entity, "type", None) == "mention"
            ]
            if (
                not isinstance(resource, MeetingResource)
                or activity.conversation.conversation_type != "groupChat"
                or principal.conversation_id != resource.chat_id
                or not any(
                    mention is not None and mention.id == resource.agent_mention_id
                    for mention in mentions
                )
            ):
                raise AgentFailure("colleague_addressed_meeting_required")
            intent = ActionIntent.model_validate(
                {
                    **intent.model_dump(),
                    "addressed_activity_id": principal.activity_id,
                }
            )
        elif activity.conversation.conversation_type != "personal":
            raise AgentFailure("colleague_private_explicit_request_required")
        return principal, intent

    def _compiled(self, policy, intent):
        resource = policy.resource(intent.resource)
        request = adapter_request(
            resource, intent, manager_id=self.scope.manager_id, case_id=resource.case_id
        )
        return resource, request, adapter_digest(resource, request)

    def _validate(self, grant, policy, intent, resource, digest):
        if (
            grant.intent != intent
            or grant.case_id != resource.case_id
            or grant.case_version != intent.case_version
            or grant.manager_id != self.scope.manager_id
            or grant.agent_user_id != self.scope.agent_user_id
            or grant.tenant_id != self.scope.tenant_id
            or grant.request_digest != digest
            or grant.policy_hash != policy.sha256
            or grant.expires_at <= datetime.now(UTC)
        ):
            raise AgentFailure("colleague_action_grant_mismatch")

    def _graph(self, context, resource):
        async def token():
            return await AgentUserToken.from_connections(
                self.connections(),
                context,
                tenant_id=self.scope.tenant_id,
                instance_id=self.scope.instance_id,
                user_id=self.scope.agent_user_id,
            )()

        return HiredGraph(
            token,
            user_id=self.scope.agent_user_id,
            download_host=resource.download_host if isinstance(resource, WordResource) else None,
        )

    async def explicit(self, context, intent):
        observed = parse_action(TurnContext.remove_recipient_mention(context.activity) or "")
        if observed is None or observed != intent:
            raise AgentFailure("colleague_explicit_activity_intent_required")
        policy = load_policy()
        resource = policy.resource(intent.resource)
        principal, intent = self._principal(context, resource, intent)
        resource, request, digest = self._compiled(policy, intent)
        key = uuid4()
        grant = ActionGrant.model_validate(
            await self.authority.colleague_action(
                ActionRequest(
                    message_id=key,
                    invocation_id=key,
                    expires_at=datetime.now(UTC) + timedelta(seconds=15),
                    operation="admit",
                    request_id=intent.request_id,
                    policy_hash=policy.sha256,
                    request_digest=digest,
                    principal=principal,
                    intent=intent,
                )
            )
        )
        self._validate(grant, policy, intent, resource, digest)
        effects = RemoteEffects(self.authority, grant)
        if grant.effect_state is None:
            await self._execute(context, resource, request, effects)
        receipt = await effects.inspect()
        return {
            "request_id": str(intent.request_id),
            "state": receipt["state"],
            "detail": receipt["metadata"].get("transcript_state", "effect_receipt_recorded"),
            "execution": "not_repeated" if grant.effect_state is not None else "receipted",
        }

    async def _execute(self, context, resource, request, effects):
        graph, grant = self._graph(context, resource), effects.grant

        async def authorize(candidate, *, phase, request_digest):
            if candidate != request or request_digest != grant.request_digest:
                raise AgentFailure("colleague_adapter_intent_mismatch")
            await effects.current()
            if isinstance(resource, WordResource):
                from .colleague_word import WorkingReportGrant

                return WorkingReportGrant(
                    request.case_id,
                    request.case_version,
                    request.manager_id,
                    request.request_id,
                    request.destination,
                    request_digest,
                    grant.tenant_id,
                    grant.agent_user_id,
                )
            if isinstance(resource, PlannerResource):
                from .colleague_planner import PlannerDestination, PlannerGrant

                return PlannerGrant(
                    request.request_id,
                    request.case_id,
                    request.case_version,
                    request.manager_id,
                    grant.agent_user_id,
                    PlannerDestination(
                        resource.group_id,
                        resource.plan_id,
                        resource.bucket_id,
                        resource.report_origin,
                    ),
                    request_digest,
                )
            from .colleague_meetings import MeetingGrant

            return MeetingGrant(
                request,
                request_digest,
                grant.agent_user_id,
                resource.organizer_id,
                resource.manager_email,
                resource.agent_email,
                resource.chat_id,
                resource.join_url,
                resource.participant_ids,
                request.addressed_activity_id,
            )

        if isinstance(resource, WordResource):
            from .colleague_word import WorkingReportAdapter

            await WorkingReportAdapter(
                graph, destination=request.destination, authorize=authorize, effects=effects
            ).edit(request)
        elif isinstance(resource, PlannerResource):
            from .colleague_planner import Planner, PlannerDestination

            await Planner(
                graph,
                destination=PlannerDestination(
                    resource.group_id, resource.plan_id, resource.bucket_id, resource.report_origin
                ),
                authorize=authorize,
                effects=effects,
            ).create(request)
        else:
            from .colleague_meetings import Meetings

            adapter = Meetings(graph, authorize=authorize, effects=effects)
            if request.action == "accept_invitation":
                await adapter.accept(request)
            elif request.action == "chat":
                await adapter.reply_when_addressed(request)
            else:
                if grant.effect_state is None:
                    await effects.begin(request.request_id, grant.request_digest)
                try:
                    result = await adapter.transcripts(request)
                except (AgentFailure, httpx.RequestError):
                    await effects.record(
                        request.request_id,
                        state="blocked",
                        metadata={"transcript_state": "unavailable"},
                    )
                    raise
                await effects.record(
                    request.request_id,
                    state="completed" if result["complete"] else "partial",
                    metadata={
                        "transcript_state": result["state"],
                        "transcript_count": str(len(result["parts"])),
                        "transcript_sha256": canonical_hash(
                            [part["sha256"] for part in result["parts"]]
                        ),
                    },
                )
                return result["state"]

    async def event(self, context):
        self.scope.check_identity(context, self.authority)
        activity = context.activity
        try:
            if len(json.dumps(activity.value).encode()) > 4096:
                raise ValueError
            packet = EventPacket.model_validate(activity.value)
            claims = context.identity.claims
            issuer = UUID(claims.get("azp") or claims.get("appid") or "")
            if claims.get("azp") and claims.get("appid") and claims["azp"] != claims["appid"]:
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            raise AgentFailure("colleague_meeting_event_invalid") from None
        policy = load_policy()
        resource, request, digest = self._compiled(policy, packet.intent)
        if (
            not isinstance(resource, MeetingResource)
            or packet.intent.operation != "meeting_transcripts"
            or activity.type != "invoke"
            or activity.name != "filewize.meeting.event"
            or issuer not in resource.event_issuer_ids
            or issuer
            in {
                self.scope.manager_id,
                self.scope.agent_user_id,
                self.scope.workload_id,
                self.scope.instance_id,
            }
            or activity.id != packet.event.event_id
            or getattr(activity, "timestamp", None) != packet.event.occurred_at
            or activity.conversation is None
            or activity.conversation.id != resource.chat_id
        ):
            raise AgentFailure("colleague_meeting_event_not_admitted")
        grant = ActionGrant.model_validate(
            await action_rpc(
                self.authority, packet.intent.request_id, policy.sha256, digest, "authorize"
            )
        )
        self._validate(grant, policy, packet.intent, resource, digest)
        effects = RemoteEffects(self.authority, grant)
        result = await effects.call(
            "meeting_event",
            event=EventAdmission(
                event=packet.event, issuer_id=issuer, conversation_id=activity.conversation.id
            ),
        )
        if not result["lease_token"]:
            return {
                "state": result["transcript_state"],
                "event_recorded": True,
                "transcript_read": False,
            }
        state = await self._execute(context, resource, request, effects)
        await effects.call(
            "transcript_result",
            occurrence_key=result["occurrence_key"],
            lease_token=result["lease_token"],
            transcript_state=state,
        )
        return {"state": state, "transcript_read": True}
