"""Durable portal-to-agent trigger for the cloud taxpayer stack.

One process drains the transactional outbox (agent_delivery_work) by sending an opaque,
single-use reference to each agent's Foundry /invocations endpoint, and serves the agents'
authority requests over Service Bus. The agent acknowledges only through that authenticated
exchange, so a successful HTTP send never marks work accepted.
"""

import json
import logging
import os
import re
import threading
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from azure.core.exceptions import AzureError, HttpResponseError, ServiceRequestError
from filewize_agents.contracts import Role
from psycopg import OperationalError

from filewize.agent_authority import AgentAuthority
from filewize.agent_delivery import AgentDelivery
from filewize.agent_exchange import AuthorityProcessor, RoleQueueTransport
from filewize.agent_exchange import consume_once as consume_authority
from filewize.agent_receipts import (
    WEBHOOK_URL_ENV,
    WebhookSender,
    publish_next,
    receipts_enabled,
    valid_webhook_url,
)

logger = logging.getLogger("filewize.dispatcher")

FOUNDRY_SCOPE = "https://ai.azure.com/.default"
_NOTICE_CODE = re.compile(r"[a-z0-9_]{1,80}")
QUEUES = {
    Role.FRAUD: ("fraud-hired-authority-requests", "fraud-hired-authority-replies"),
    Role.VERIFICATION: ("verification-authority-requests", "verification-authority-replies"),
}


def _notice_code(payload):
    """Return the agent's fixed notice code, or None; never echo arbitrary response content."""
    try:
        value = json.loads(payload).get("notice")
    except (ValueError, AttributeError, TypeError):
        return None
    if isinstance(value, str) and _NOTICE_CODE.fullmatch(value):
        return value
    return None


class FoundryInvocationRoute:
    """Hosted-instance route: POSTs a reference-only body to an agent's invocations endpoint."""

    mode = "hosted_instance"
    # No hiring selector exists; the workload binding below is still enforced by dispatch_once.
    hired_instance_ids: dict = {}

    def __init__(
        self,
        *,
        project_endpoint,
        agent_names,
        workloads,
        credential,
        timeout_seconds=3600,
        opener=urlopen,
    ):
        self.project_endpoint = project_endpoint.rstrip("/")
        self.agent_names = {str(role): name for role, name in agent_names.items()}
        self.workloads = dict(workloads)
        self.credential = credential
        self.timeout_seconds = timeout_seconds
        self.opener = opener

    def send(self, role, invocation):
        name = self.agent_names.get(str(role))
        if not name:
            raise HttpResponseError(message="agent_route_not_configured")
        body = json.dumps(invocation.model_dump(mode="json"), separators=(",", ":")).encode()
        if len(body) > 4096:
            raise HttpResponseError(message="agent_invocation_too_large")
        try:
            token = self.credential.get_token(FOUNDRY_SCOPE).token
            request = Request(
                f"{self.project_endpoint}/agents/{name}/endpoint/protocols/invocations"
                "?api-version=v1",
                data=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with self.opener(request, timeout=self.timeout_seconds) as response:
                payload = response.read(65536)
            notice = _notice_code(payload)
            if notice:
                logger.info("agent_invocation_notice role=%s notice=%s", role, notice)
        except HTTPError as exc:
            # Response bodies are never copied into errors, logs or lifecycle reasons.
            logger.warning("agent_invocation_http_error role=%s status=%s", role, exc.code)
            raise HttpResponseError(message="agent_invocation_rejected") from None
        except AzureError as exc:
            logger.warning("agent_invocation_azure_error role=%s type=%s", role, type(exc).__name__)
            raise
        except (URLError, TimeoutError, OSError) as exc:
            logger.warning("agent_invocation_unreachable role=%s type=%s", role, type(exc).__name__)
            raise ServiceRequestError(message="agent_invocation_unreachable") from None


def build_authority(settings, database):
    from filewize.release_facts import build_release_service

    roles = [role for role in QUEUES if role in settings.agent_workloads]
    if not roles or not settings.agent_operations_owner:
        raise ValueError("Dispatcher workloads and operations owner are required")
    # The evaluator is bound so the agent's release step sees real facts and reason codes;
    # without it every case ends at release_evaluator_not_bound. No release executor is
    # bound: the hold itself is released only by the case workflow.
    return AuthorityProcessor(
        AgentAuthority(
            database,
            workloads={role: settings.agent_workloads[role] for role in roles},
            operations_owner=settings.agent_operations_owner,
            release_service_factory=build_release_service,
        )
    )


def dispatch_cycle(delivery, processor, route, roles, *, now=None):
    """Reconcile expiries, then send at most one due reference per role."""
    results = {}
    for role in roles:
        now_value = now or datetime.now(UTC)
        delivery.reconcile_once(now=now_value, role=str(role))
        results[str(role)] = delivery.dispatch_once(processor, route, now=now_value, role=str(role))
    return results


class Dispatcher:
    def __init__(self, settings, database, credential, *, poll_seconds=2):
        if settings.agent_route_mode != "hosted_instance":
            raise ValueError("The hosted-instance route must be explicitly enabled")
        if not (
            settings.foundry_project_endpoint
            and settings.servicebus_namespace
            and settings.tenant_id
        ):
            raise ValueError("Foundry project, Service Bus namespace and tenant are required")
        self.settings = settings
        self.database = database
        self.credential = credential
        self.poll_seconds = poll_seconds
        self.roles = [role for role in QUEUES if role in settings.agent_workloads]
        missing = [role for role in self.roles if role not in settings.agent_names]
        if not self.roles or missing:
            raise ValueError("Every dispatched role requires a workload and an agent name")
        self.stop = threading.Event()
        self.failed = False

    def route(self):
        return FoundryInvocationRoute(
            project_endpoint=self.settings.foundry_project_endpoint,
            agent_names=self.settings.agent_names,
            workloads=self.settings.agent_workloads,
            credential=self.credential,
        )

    def _guard(self, name, body):
        try:
            while not self.stop.is_set():
                try:
                    body()
                except (OperationalError, AzureError):
                    logger.error("agent_dispatcher_dependency_pending worker=%s", name)
                    self.stop.wait(5)
        except Exception as exc:
            logger.error(
                "agent_dispatcher_worker_failed worker=%s type=%s", name, type(exc).__name__
            )
            self.failed = True
            self.stop.set()

    def _dispatch_loop(self):
        delivery = AgentDelivery(self.database)
        processor = build_authority(self.settings, self.database)
        route = self.route()

        def once():
            results = dispatch_cycle(delivery, processor, route, self.roles)
            logger.info("agent_dispatch_cycle %s", results)
            if all(result == "idle" for result in results.values()):
                self.stop.wait(self.poll_seconds)

        self._guard("dispatch", once)

    def _consume_loop(self, role):
        requests, replies = QUEUES[role]
        processor = build_authority(self.settings, self.database)

        def connected():
            with RoleQueueTransport(
                namespace=self.settings.servicebus_namespace,
                requests=requests,
                replies=replies,
                credential=self.credential,
            ) as transport:
                logger.info("authority_exchange_connected role=%s", role)
                while not self.stop.is_set():
                    consume_authority(processor, transport, queue_role=role)

        self._guard(f"authority-{role}", connected)

    def _receipt_loop(self, sender):
        def once():
            try:
                handled = publish_next(self.database, sender, now=datetime.now(UTC))
            except (OperationalError, AzureError):
                raise
            except Exception as exc:
                # A receipt problem must never stop claim dispatch.
                logger.error("agent_receipt_failed type=%s", type(exc).__name__)
                handled = False
            if not handled:
                self.stop.wait(self.poll_seconds)

        self._guard("receipts", once)

    def receipt_sender(self):
        if not receipts_enabled():
            return None
        url = os.environ.get(WEBHOOK_URL_ENV, "")
        if not valid_webhook_url(url):
            logger.error("agent_receipts_not_configured")
            return None
        return WebhookSender(url)

    def run(self):
        threads = [threading.Thread(target=self._dispatch_loop, name="dispatch", daemon=True)]
        threads += [
            threading.Thread(target=self._consume_loop, args=(role,), name=str(role), daemon=True)
            for role in self.roles
        ]
        sender = self.receipt_sender()
        if sender:
            threads.append(
                threading.Thread(
                    target=self._receipt_loop, args=(sender,), name="receipts", daemon=True
                )
            )
        for thread in threads:
            thread.start()
        try:
            self.stop.wait()
        except KeyboardInterrupt:
            self.stop.set()
        for thread in threads:
            thread.join(timeout=10)
        return not self.failed
