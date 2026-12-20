"""Private hired-agent status messages, separate from examiner submission notifications."""

import html
import json
import re
from urllib.parse import quote
from uuid import UUID

import httpx

from .colleague import CLAIM_SUBMITTED_NOTICE, REFERENCE, Command, NoticeReceipt
from .colleague_graph import GraphFailure, graph_pages


class NotificationRejected(GraphFailure):
    pass


class NotificationRetry(GraphFailure):
    pass


class NotificationUncertain(GraphFailure):
    pass


def submission_message(reference: str, event_id: UUID) -> dict:
    if not re.fullmatch(r"FW-[0-9]{4}-[A-F0-9]{8}", reference):
        raise NotificationRejected("private_status_reference_invalid")
    attachment_id = event_id.hex
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.2",
        "body": [
            {
                "type": "TextBlock",
                "text": "New taxpayer claim submitted",
                "weight": "Bolder",
                "wrap": True,
            },
            {
                "type": "FactSet",
                "facts": [
                    {"title": "Claim reference", "value": reference},
                    {"title": "Assigned work", "value": "Fraud review"},
                ],
            },
            {
                "type": "TextBlock",
                "text": "Synthetic claim. This notice does not start an assessment.",
                "wrap": True,
            },
        ],
    }
    return {
        "body": {
            "contentType": "html",
            "content": (
                f'<attachment id="{attachment_id}"></attachment><p>filewize-event:{event_id}</p>'
            ),
        },
        "attachments": [
            {
                "id": attachment_id,
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": json.dumps(card),
            }
        ],
    }


class PrivateStatus:
    def __init__(self, graph, *, chat_id, manager_id, agent_user_id):
        self.graph, self.chat_id = graph, quote(chat_id, safe="")
        self.manager_id, self.agent_user_id = str(manager_id), str(agent_user_id)

    async def _audience(self):
        members = await graph_pages(
            self.graph, f"/v1.0/chats/{self.chat_id}/members?$top=100", max_pages=1
        )
        if len(members) != 2 or {row.get("userId") for row in members} != {
            self.manager_id,
            self.agent_user_id,
        }:
            raise NotificationRejected("private_status_audience_not_authorized")

    async def send(self, notice, authorize):
        if not re.fullmatch(REFERENCE, notice["reference"]):
            raise NotificationRejected("private_status_reference_invalid")
        await authorize()
        await self._audience()
        marker = f"filewize-event:{notice['event_id']}"
        if notice.get("reason") == CLAIM_SUBMITTED_NOTICE:
            message = submission_message(notice["reference"], UUID(notice["event_id"]))
        else:
            if notice["status"] == "started":
                text = f"I have started the Fraud assessment for {notice['reference']}."
            else:
                text = f"Fraud work {notice['reference']}: {notice['status']} ({notice['reason']})."
            message = {
                "body": {"contentType": "html", "content": html.escape(text + "\n" + marker)}
            }
        await authorize()
        try:
            response = await self.graph.request(
                "POST",
                f"/v1.0/chats/{self.chat_id}/messages",
                json=message,
            )
        except (httpx.TransportError, GraphFailure):
            raise NotificationUncertain("private_status_outcome_unknown") from None
        if response.status_code == 429:
            raise NotificationRetry("private_status_throttled")
        if 400 <= response.status_code < 500:
            raise NotificationRejected("private_status_not_authorized")
        if response.status_code != 201:
            raise NotificationUncertain("private_status_outcome_unknown")
        try:
            provider_id = response.json().get("id")
        except ValueError:
            provider_id = None
        if not isinstance(provider_id, str) or not provider_id:
            raise NotificationUncertain("private_status_id_missing")
        return provider_id

    async def reconcile(self, notice, authorize):
        await authorize()
        await self._audience()
        rows = await graph_pages(
            self.graph, f"/v1.0/chats/{self.chat_id}/messages?$top=50", max_pages=3
        )
        marker = f"filewize-event:{notice['event_id']}"
        matches = [
            row["id"]
            for row in rows
            if marker in row.get("body", {}).get("content", "")
            and row.get("from", {}).get("user", {}).get("id") == self.agent_user_id
            and isinstance(row.get("id"), str)
            and (
                notice.get("reason") != CLAIM_SUBMITTED_NOTICE
                or any(
                    attachment.get("id") == UUID(notice["event_id"]).hex
                    and attachment.get("contentType") == "application/vnd.microsoft.card.adaptive"
                    for attachment in row.get("attachments") or []
                )
            )
        ]
        return matches[0] if len(matches) == 1 else None


async def deliver_status_once(authority, sender):
    result = await authority.colleague_command(None, Command(name="notice_next"))
    notice = result.get("notice")
    if notice is None:
        return result
    receipt = NoticeReceipt(event_id=notice["event_id"], token=notice["token"])

    async def authorize():
        return await authority.colleague_command(None, Command(name="notice_check"), notice=receipt)

    provider_id, outcome = None, "uncertain"
    try:
        if notice["mode"] == "reconcile":
            provider_id = await sender.reconcile(notice, authorize)
        else:
            provider_id = await sender.send(notice, authorize)
        if provider_id:
            outcome = "sent"
    except NotificationUncertain:
        outcome = "uncertain"
    except NotificationRetry:
        outcome = "retry" if notice["mode"] == "send" else "uncertain"
    except (NotificationRejected, GraphFailure):
        outcome = "blocked"
    except httpx.TransportError:
        outcome = "retry" if notice["mode"] == "send" else "uncertain"
    await authority.colleague_command(
        None,
        Command(name="notice_ack"),
        notice=receipt.model_copy(update={"outcome": outcome, "provider_id": provider_id}),
    )
    return {"event_id": notice["event_id"], "delivery": outcome}
