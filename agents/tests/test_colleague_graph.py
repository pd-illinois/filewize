from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest

from filewize_agents.colleague_graph import AgentUserToken, GraphFailure, HiredGraph, graph_pages
from filewize_agents.colleague_notifications import (
    NotificationRejected,
    NotificationUncertain,
    PrivateStatus,
)


async def test_graph_requires_actual_hired_user_before_resource_access():
    actual, expected = uuid4(), uuid4()
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(200, json={"id": str(actual)})

    graph = HiredGraph(
        AsyncMock(return_value="test-token"),
        user_id=expected,
        transport=httpx.MockTransport(transport),
    )
    with pytest.raises(GraphFailure, match="identity_mismatch"):
        await graph.request("POST", "/v1.0/planner/tasks", json={"title": "not sent"})
    assert len(calls) == 1 and calls[0].url.path == "/v1.0/me"


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.invalid/v1.0/me",
        "//evil.invalid/v1.0/me",
        "/v1.0/../me",
        "/v1.0/%2e%2e/me",
        "/v1.0/me#fragment",
        "/v1.0/me\\private",
    ],
)
async def test_untrusted_graph_paths_never_request_tokens(path):
    token = AsyncMock()
    with pytest.raises(GraphFailure):
        await HiredGraph(token, user_id=uuid4()).request("GET", path)
    token.assert_not_called()


async def test_sdk_context_never_falls_back_to_default_or_human():
    authorization = SimpleNamespace(get_agentic_user_token=AsyncMock())
    context = SimpleNamespace(
        identity=SimpleNamespace(allow_anonymous=False, claims={"aud": "synthetic"}),
        activity=SimpleNamespace(is_agentic_request=lambda: False),
    )
    token = AgentUserToken(
        authorization, context, tenant_id=uuid4(), instance_id=uuid4(), user_id=uuid4()
    )
    with pytest.raises(GraphFailure, match="hired_agent_user_context_required"):
        await token()
    authorization.get_agentic_user_token.assert_not_called()


async def test_pagination_never_returns_partial_results_or_follows_foreign_host():
    graph = SimpleNamespace(
        request=AsyncMock(
            return_value=httpx.Response(
                200,
                json={
                    "value": [{"id": "one"}],
                    "@odata.nextLink": "https://evil.invalid/v1.0/items",
                },
            )
        )
    )
    with pytest.raises(GraphFailure, match="next_link_untrusted"):
        await graph_pages(graph, "/v1.0/items")
    graph.request.assert_awaited_once()


def sender(*, members=None, outcome=201, messages=()):
    manager, agent = uuid4(), uuid4()
    post_count = []

    async def request(method, path, **fields):
        if path.endswith("/members?$top=100"):
            return httpx.Response(
                200,
                json={"value": [{"userId": str(member)} for member in members or (manager, agent)]},
            )
        if method == "POST":
            post_count.append(fields["json"])
            return httpx.Response(outcome, json={"id": "provider-message"})
        return httpx.Response(200, json={"value": list(messages)})

    return PrivateStatus(
        SimpleNamespace(request=request),
        chat_id="synthetic-chat",
        manager_id=manager,
        agent_user_id=agent,
    ), post_count


def notice():
    return {
        "event_id": str(uuid4()),
        "reference": "FW-2025-0123ABCD",
        "status": "started",
        "reason": "lease_acquired",
    }


async def test_actual_started_notification_has_stable_marker_and_private_audience():
    port, posts = sender()
    authorize, data = AsyncMock(), notice()
    assert await port.send(data, authorize) == "provider-message"
    assert authorize.await_count == 2 and len(posts) == 1
    content = posts[0]["body"]["content"]
    assert "I have started the Fraud assessment for FW-2025-0123ABCD." in content
    assert f"filewize-event:{data['event_id']}" in content


@pytest.mark.parametrize("submitted", [False, True])
async def test_foreign_audience_prevents_all_status_disclosure(submitted):
    port, posts = sender(members=[uuid4(), uuid4(), uuid4()])
    data = notice()
    if submitted:
        data.update(status="queued", reason="claim_submitted")
    with pytest.raises(NotificationRejected):
        await port.send(data, AsyncMock())
    assert posts == []


async def test_uncertain_submission_requires_matching_hired_sender_and_card():
    messages = []
    port, posts = sender(outcome=503, messages=messages)
    data = {**notice(), "status": "queued", "reason": "claim_submitted"}
    authorize = AsyncMock()
    with pytest.raises(NotificationUncertain):
        await port.send(data, authorize)
    row = {
        "id": "provider-message",
        "body": {"content": f"filewize-event:{data['event_id']}"},
        "from": {"user": {"id": port.agent_user_id}},
    }
    messages.append(row)
    assert await port.reconcile(data, authorize) is None
    row["attachments"] = [
        {
            "id": UUID(data["event_id"]).hex,
            "contentType": "application/vnd.microsoft.card.adaptive",
        }
    ]
    assert await port.reconcile(data, authorize) == "provider-message"
    assert len(posts) == 1


async def test_uncertain_send_is_not_automatically_retried_and_lookup_does_not_send():
    port, posts = sender(outcome=503)
    data = notice()
    with pytest.raises(NotificationUncertain):
        await port.send(data, AsyncMock())
    assert len(posts) == 1
    assert await port.reconcile(data, AsyncMock()) is None
    assert len(posts) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.invalid/file?secret=test",
        "http://tenant.sharepoint.com/file",
        "https://tenant.sharepoint.com.evil.invalid/file",
        "https://other.sharepoint.com/file",
        "https://tenant.sharepoint.com:8443/file",
        "https://user@tenant.sharepoint.com/file",
    ],
)
def test_signed_docx_download_requires_exact_approved_microsoft_host(url):
    graph = HiredGraph(AsyncMock(), user_id=uuid4(), download_host="tenant.sharepoint.com")
    with pytest.raises(GraphFailure, match="redirect_not_approved"):
        graph._download_url(url)


async def test_standard_graph_docx_redirect_uses_separate_token_free_download(monkeypatch):
    user = uuid4()
    calls = []

    def transport(request):
        calls.append(request)
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"id": str(user)})
        return httpx.Response(
            302, headers={"location": "https://tenant.sharepoint.com/report?tempauth=synthetic"}
        )

    graph = HiredGraph(
        AsyncMock(return_value="test-bearer"),
        user_id=user,
        download_host="tenant.sharepoint.com",
        transport=httpx.MockTransport(transport),
    )
    downloaded = []

    def download(url):
        downloaded.append(url)
        return b"synthetic bounded DOCX bytes"

    monkeypatch.setattr(graph, "_download", download)
    response = await graph.request("GET", "/v1.0/drives/drive/items/report/content")
    assert response.content == b"synthetic bounded DOCX bytes"
    assert len(calls) == 2 and all(r.url.host == "graph.microsoft.com" for r in calls)
    assert downloaded == ["https://tenant.sharepoint.com/report?tempauth=synthetic"]
