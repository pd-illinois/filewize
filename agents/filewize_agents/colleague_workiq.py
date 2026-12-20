"""Case-admitted meeting reads via hired-user Work IQ; no search, ask or payload logging."""

import asyncio
import base64
import binascii
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client

from .colleague_graph import GraphFailure, HiredGraph

ENDPOINT = "https://workiq.svc.cloud.microsoft/mcp"


class BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        size = 0
        async for chunk in self.stream:
            size += len(chunk)
            if size > 4_000_000:
                raise GraphFailure("workiq_response_too_large")
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def bound_response(response):
    if response.is_redirect or response.headers.get("content-encoding", "identity") != "identity":
        raise GraphFailure("workiq_transport_response_not_admitted")
    response.stream = BoundedStream(response.stream)


class MeetingWorkIQ:
    def __init__(self, graph, token, *, enabled=False, transport=None):
        self.graph, self.token = graph, token
        self.user_id, self.enabled, self.transport = graph.user_id, enabled, transport

    async def _call(self, tool, arguments):
        if not self.enabled or tool not in {"fetch", "fetch_blob"}:
            raise GraphFailure("workiq_activation_not_approved")
        try:
            async with asyncio.timeout(30):
                token = await self.token()
                async with (
                    httpx.AsyncClient(
                        headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                        event_hooks={"response": [bound_response]},
                        timeout=20,
                        follow_redirects=False,
                        trust_env=False,
                        transport=self.transport,
                    ) as client,
                    streamable_http_client(ENDPOINT, http_client=client) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    result = await session.call_tool(tool, arguments)
        except (McpError, httpx.RequestError, TimeoutError):
            raise GraphFailure("workiq_meeting_read_unavailable") from None
        if result.isError:
            raise GraphFailure("workiq_tool_rejected")
        data = result.structuredContent
        if data is None:
            texts = [part.text for part in result.content if part.type == "text"]
            if len(texts) != 1 or len(texts[0].encode()) > 4_000_000:
                raise GraphFailure("workiq_response_invalid")
            try:
                data = json.loads(texts[0])
            except ValueError:
                raise GraphFailure("workiq_response_invalid") from None
        if not isinstance(data, dict) or len(json.dumps(data).encode()) > 4_000_000:
            raise GraphFailure("workiq_response_invalid")
        return data

    async def request(self, method, path, *, headers=None, json=None, content=None):
        HiredGraph.path(path)
        resource = urlsplit(path).path
        if {"$skip", "$skiptoken"} & parse_qs(urlsplit(path).query).keys():
            raise GraphFailure("graph_pagination_incomplete")
        if not re.fullmatch(
            r"/v1\.0/(?:me/events/[^/]+(?:/accept)?|users/[0-9a-f-]+/onlineMeetings/[^/]+"
            r"(?:/transcripts(?:/[^/]+/content)?)?|chats/[^/]+/(?:members|messages))",
            resource,
        ):
            raise GraphFailure("workiq_meeting_path_not_admitted")
        if method != "GET":
            if method != "POST" or not resource.endswith(("/accept", "/messages")):
                raise GraphFailure("meeting_write_not_admitted")
            return await self.graph.request(
                method, path, headers=headers, json=json, content=content
            )
        if resource.endswith("/accept"):
            raise GraphFailure("meeting_read_not_admitted")
        if not self.enabled:
            raise GraphFailure("workiq_activation_not_approved")
        await self.graph.verify_identity()
        relative = path.removeprefix("/v1.0")
        if resource.endswith("/content"):
            result = await self._call("fetch_blob", {"path": relative + "?$format=text/vtt"})
            status = result.get("statusCode")
            if status in {403, 404}:
                return httpx.Response(status)
            encoded, size = result.get("base64Content"), result.get("sizeBytes")
            mime = result.get("contentType")
            if (
                status != 200
                or type(size) is not int
                or not 0 <= size <= 2_000_000
                or not isinstance(encoded, str)
                or len(encoded) > 2_666_668
                or not isinstance(mime, str)
                or mime.split(";")[0].strip().lower() != "text/vtt"
            ):
                raise GraphFailure("workiq_transcript_blob_invalid")
            try:
                decoded = base64.b64decode(encoded, validate=True)
                decoded.decode("utf-8-sig")
            except (ValueError, binascii.Error):
                raise GraphFailure("workiq_transcript_blob_invalid") from None
            if len(decoded) != size:
                raise GraphFailure("workiq_transcript_blob_size_mismatch")
            return httpx.Response(200, content=decoded, headers={"content-type": "text/vtt"})
        result = await self._call("fetch", {"entityUrls": [relative]})
        rows = result.get("results")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise GraphFailure("workiq_metadata_invalid")
        row = rows[0]
        status = row.get("statusCode")
        if type(status) is not int or not 100 <= status <= 599:
            raise GraphFailure("workiq_status_invalid")
        if status != 200:
            return httpx.Response(status)
        data = row.get("data")
        if not isinstance(data, dict):
            raise GraphFailure("workiq_metadata_invalid")
        return httpx.Response(200, json=data)
