import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from filewize_agents.colleague_graph import GraphFailure
from filewize_agents.colleague_workiq import MeetingWorkIQ


def port(*, enabled=True):
    graph = SimpleNamespace(user_id=uuid4(), verify_identity=AsyncMock(), request=AsyncMock())
    return MeetingWorkIQ(graph, AsyncMock(return_value="test-token"), enabled=enabled)


async def test_workiq_unapproved_or_unscoped_reads_never_call_service():
    reader = port(enabled=False)
    reader._call = AsyncMock()
    with pytest.raises(GraphFailure, match="activation_not_approved"):
        await reader.request("GET", "/v1.0/me/events/event")
    with pytest.raises(GraphFailure, match="path_not_admitted"):
        await reader.request("GET", "/v1.0/me/messages")
    reader._call.assert_not_called()
    reader.graph.request.assert_not_called()


async def test_workiq_reads_use_verified_agent_user_and_exact_reference_not_search():
    reader = port()
    reader._call = AsyncMock(
        return_value={
            "results": [{"statusCode": 200, "data": {"id": "event"}}],
        }
    )
    response = await reader.request("GET", "/v1.0/me/events/event?$select=id")
    assert response.json() == {"id": "event"}
    reader.graph.verify_identity.assert_awaited_once()
    reader._call.assert_awaited_once_with("fetch", {"entityUrls": ["/me/events/event?$select=id"]})
    reader.graph.request.assert_not_called()


@pytest.mark.parametrize("size", [0, 10000000])
async def test_workiq_transcript_invalid_blob_never_becomes_observed_text(size):
    reader = port()
    reader._call = AsyncMock(
        return_value={
            "statusCode": 200,
            "base64Content": base64.b64encode(b"WEBVTT\n").decode(),
            "sizeBytes": size,
            "contentType": "text/vtt",
        }
    )
    with pytest.raises(GraphFailure):
        await reader.request(
            "GET", f"/v1.0/users/{uuid4()}/onlineMeetings/meeting/transcripts/transcript/content"
        )


async def test_workiq_valid_transcript_and_unsupported_pagination_are_explicit():
    reader = port()
    body = b"WEBVTT\n\nSynthetic only."
    reader._call = AsyncMock(
        return_value={
            "statusCode": 200,
            "base64Content": base64.b64encode(body).decode(),
            "sizeBytes": len(body),
            "contentType": "text/vtt",
        }
    )
    response = await reader.request(
        "GET", f"/v1.0/users/{uuid4()}/onlineMeetings/meeting/transcripts/transcript/content"
    )
    assert response.content == body
    with pytest.raises(GraphFailure, match="pagination_incomplete"):
        await reader.request(
            "GET", f"/v1.0/users/{uuid4()}/onlineMeetings/meeting/transcripts?$skiptoken=opaque"
        )


async def test_workiq_cannot_ask_model_or_log_raw_tool_errors(monkeypatch, caplog):
    reader = port()
    with pytest.raises(GraphFailure, match="activation_not_approved"):
        await reader._call("ask", {"question": "never sent"})
    assert caplog.text == ""


async def test_meeting_writes_use_actual_graph_port_not_workiq_model():
    reader = port()
    reader.graph.request.return_value = httpx.Response(202)
    result = await reader.request(
        "POST", "/v1.0/me/events/event/accept", json={"sendResponse": True}
    )
    assert result.status_code == 202
    reader.graph.request.assert_awaited_once()
