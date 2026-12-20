"""Bounded Graph transport using only the current authenticated hired-agent user."""

import asyncio
import re
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

import httpx
from microsoft_agents.activity import TokenResponse

from .bindings import AgentFailure


class GraphFailure(AgentFailure):
    pass


class AgentUserToken:
    @classmethod
    def from_connections(cls, connections, context, **scope):
        class Authorization:
            async def get_agentic_user_token(self, turn, scopes):
                provider = connections.get_token_provider_from_activity(
                    turn.identity, turn.activity
                )
                token = await provider.get_agentic_user_token(
                    str(scope["tenant_id"]),
                    str(scope["instance_id"]),
                    str(scope["user_id"]),
                    scopes,
                )
                return TokenResponse(token=token)

        return cls(Authorization(), context, **scope)

    def __init__(
        self,
        authorization,
        context,
        *,
        tenant_id: UUID,
        instance_id: UUID,
        user_id: UUID,
        scope="https://graph.microsoft.com/.default",
    ):
        self.authorization, self.context = authorization, context
        self.tenant_id, self.instance_id, self.user_id = tenant_id, instance_id, user_id
        if scope not in {
            "https://graph.microsoft.com/.default",
            "api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask",
        }:
            raise GraphFailure("agent_user_scope_not_approved")
        self.scope = scope

    async def __call__(self):
        activity = self.context.activity
        if (
            self.context.identity is None
            or self.context.identity.allow_anonymous
            or not self.context.identity.claims
            or not activity.is_agentic_request()
            or str(activity.get_agentic_tenant_id()) != str(self.tenant_id)
            or str(activity.get_agentic_instance_id()) != str(self.instance_id)
            or str(activity.get_agentic_user()) != str(self.user_id)
        ):
            raise GraphFailure("hired_agent_user_context_required")
        response = await self.authorization.get_agentic_user_token(self.context, [self.scope])
        if not response or not response.token:
            raise GraphFailure("hired_agent_user_token_unavailable")
        return response.token


class HiredGraph:
    def __init__(self, token, *, user_id: UUID, transport=None, download_host=None):
        self.token, self.user_id, self.transport = token, user_id, transport
        self.download_host = download_host
        if download_host is not None and not re.fullmatch(
            r"[a-z0-9][a-z0-9-]*\.sharepoint\.com", download_host
        ):
            raise GraphFailure("approved_sharepoint_download_host_required")

    @staticmethod
    def path(path):
        parsed = urlsplit(path)
        decoded = unquote(parsed.path)
        if (
            len(path) > 2048
            or parsed.scheme
            or parsed.netloc
            or parsed.fragment
            or not decoded.startswith("/v1.0/")
            or "\\" in decoded
            or any(part in {".", ".."} for part in decoded.split("/"))
            or not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]+", path)
        ):
            raise GraphFailure("graph_relative_path_required")
        return "https://graph.microsoft.com" + path

    async def _send(self, method, path, token, *, headers=None, json=None, content=None):
        url = self.path(path)
        if method not in {"GET", "POST", "PATCH", "PUT"} or any(
            key.lower()
            not in {
                "if-match",
                "accept",
                "content-type",
                "prefer",
                "client-request-id",
                "return-client-request-id",
            }
            for key in headers or {}
        ):
            raise GraphFailure("graph_request_not_permitted")
        normalized = {key.lower(): value for key, value in (headers or {}).items()}
        if "client-request-id" in normalized:
            try:
                UUID(normalized["client-request-id"])
            except (TypeError, ValueError):
                raise GraphFailure("graph_request_id_invalid") from None
        if normalized.get("return-client-request-id", "true") != "true":
            raise GraphFailure("graph_request_id_invalid")
        async with httpx.AsyncClient(
            transport=self.transport, timeout=20, follow_redirects=False, trust_env=False
        ) as client:
            async with client.stream(
                method,
                url,
                headers={**(headers or {}), "Authorization": f"Bearer {token}"},
                json=json,
                content=content,
                follow_redirects=False,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 8 * 1024 * 1024:
                        raise GraphFailure("graph_response_too_large")
                    body.extend(chunk)
                return httpx.Response(
                    response.status_code,
                    headers={
                        key: value
                        for key, value in response.headers.items()
                        if key.lower() not in {"content-encoding", "content-length"}
                    },
                    content=bytes(body),
                    request=response.request,
                )

    async def request(self, method, path, *, headers=None, json=None, content=None):
        self.path(path)
        token = await self.verify_identity()
        response = await self._send(
            method, path, token, headers=headers, json=json, content=content
        )
        if (
            method == "GET"
            and urlsplit(path).path.endswith("/content")
            and response.status_code == 302
        ):
            location = response.headers.get("location", "")
            self._download_url(location)
            body = await asyncio.to_thread(self._download, location)
            return httpx.Response(200, content=body, request=response.request)
        return response

    async def verify_identity(self):
        token = await self.token()
        identity = graph_json(await self._send("GET", "/v1.0/me?$select=id", token))
        if identity.get("id") != str(self.user_id):
            raise GraphFailure("graph_identity_mismatch")
        return token

    def _download_url(self, url):
        parsed = urlsplit(url)
        if (
            self.download_host is None
            or parsed.scheme != "https"
            or parsed.hostname != self.download_host
            or parsed.port not in {None, 443}
            or parsed.username
            or parsed.password
            or parsed.fragment
            or "\\" in url
            or len(url) > 8192
        ):
            raise GraphFailure("graph_download_redirect_not_approved")

    def _download(self, url):
        self._download_url(url)

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        # urllib does not emit httpx's URL-bearing request log for the short-lived signed URL.
        opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            with opener.open(Request(url, method="GET"), timeout=20) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                if response.status != 200 or len(body) > 8 * 1024 * 1024:
                    raise GraphFailure("graph_download_unavailable")
                return body
        except (HTTPError, URLError, TimeoutError):
            raise GraphFailure("graph_download_unavailable") from None


def graph_json(response, *, status=200):
    if response.status_code != status:
        raise GraphFailure(f"graph_operation_unavailable:{response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise GraphFailure("graph_response_invalid") from None
    if not isinstance(payload, dict):
        raise GraphFailure("graph_response_invalid")
    return payload


async def graph_pages(graph, path, *, max_pages=5):
    values = []
    seen = set()
    for _ in range(max_pages):
        if path in seen:
            raise GraphFailure("graph_pagination_cycle")
        seen.add(path)
        page = graph_json(await graph.request("GET", path))
        rows = page.get("value")
        if not isinstance(rows, list) or len(rows) > 100:
            raise GraphFailure("graph_page_invalid")
        values.extend(rows)
        link = page.get("@odata.nextLink")
        if not link:
            return values
        if not isinstance(link, str) or not link.startswith("https://graph.microsoft.com/v1.0/"):
            raise GraphFailure("graph_next_link_untrusted")
        path = link.removeprefix("https://graph.microsoft.com")
        HiredGraph.path(path)
    raise GraphFailure("graph_pagination_incomplete")
