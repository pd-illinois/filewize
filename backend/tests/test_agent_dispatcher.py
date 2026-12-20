import json
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from uuid import uuid4

import pytest
from azure.core.exceptions import AzureError, HttpResponseError, ServiceRequestError
from filewize.cloud.agent_dispatcher import Dispatcher, FoundryInvocationRoute, _notice_code
from filewize.config import Settings
from filewize.contracts import AgentRole

ENDPOINT = "https://example-foundry.services.ai.azure.com/api/projects/demo"


class Response:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        return b'{"status":"report_committed"}'


def invocation():
    return SimpleNamespace(
        model_dump=lambda mode: {
            "schema_version": "1",
            "invocation_id": str(uuid4()),
            "dispatch_id": str(uuid4()),
        }
    )


def make_route(opener):
    credential = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="synthetic-token"))
    return FoundryInvocationRoute(
        project_endpoint=ENDPOINT,
        agent_names={AgentRole.FRAUD: "fraud-agent"},
        workloads={AgentRole.FRAUD: uuid4()},
        credential=credential,
        opener=opener,
    )


def test_send_posts_reference_only_body_to_agent_invocations_endpoint():
    seen = []

    def opener(request, timeout):
        seen.append((request, timeout))
        return Response()

    make_route(opener).send("FraudScoring", invocation())
    request, timeout = seen[0]
    assert request.full_url == (
        f"{ENDPOINT}/agents/fraud-agent/endpoint/protocols/invocations?api-version=v1"
    )
    assert set(json.loads(request.data)) == {"schema_version", "invocation_id", "dispatch_id"}
    assert request.get_header("Authorization") == "Bearer synthetic-token"
    assert timeout > 0


@pytest.mark.parametrize(
    "payload, expected",
    [
        (b'{"notice":"graph_post_403"}', "graph_post_403"),
        (b'{"notice":"Bearer abc.def"}', None),
        (b'{"notice":"' + b"a" * 81 + b'"}', None),
        (b"not json", None),
        (b'{"status":"report_committed"}', None),
    ],
)
def test_notice_code_is_logged_only_when_it_is_a_fixed_code(payload, expected):
    assert _notice_code(payload) == expected


@pytest.mark.parametrize("status", [400, 401, 429, 503])
def test_rejected_invocation_is_a_retryable_transport_failure_without_body_leak(status):
    def opener(request, timeout):
        raise HTTPError(request.full_url, status, "Sensitive body detail", {}, None)

    with pytest.raises(HttpResponseError) as error:
        make_route(opener).send("FraudScoring", invocation())
    assert "Sensitive" not in str(error.value)


@pytest.mark.parametrize("failure", [URLError("down"), TimeoutError(), ConnectionResetError()])
def test_unreachable_agent_is_a_transport_failure(failure):
    def opener(request, timeout):
        raise failure

    with pytest.raises(ServiceRequestError):
        make_route(opener).send("FraudScoring", invocation())


def test_unconfigured_role_fails_closed_without_network_call():
    def opener(request, timeout):
        raise AssertionError("network must not be used")

    with pytest.raises(AzureError):
        make_route(opener).send("Verification", invocation())


def test_route_never_claims_a_hired_instance():
    assert make_route(lambda *a, **k: Response()).hired_instance_ids == {}


def settings(**overrides):
    values = {
        "tenant_id": uuid4(),
        "servicebus_namespace": "demo.servicebus.windows.net",
        "foundry_project_endpoint": ENDPOINT,
        "agent_route_mode": "hosted_instance",
        "agent_workloads": {AgentRole.FRAUD: uuid4(), AgentRole.VERIFICATION: uuid4()},
        "agent_names": {AgentRole.FRAUD: "fraud-agent", AgentRole.VERIFICATION: "verify-agent"},
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_built_authority_binds_the_release_evaluator_but_no_release_executor():
    from filewize.cloud.agent_dispatcher import build_authority

    config = settings(agent_operations_owner=uuid4())
    processor = build_authority(config, SimpleNamespace(settings=config))
    assert processor.authority.release_service is not None
    assert processor.authority.release_service_factory is not None
    assert getattr(processor.authority, "hold_release_executor", None) is None


def test_dispatcher_requires_explicit_mode_and_complete_role_configuration():
    Dispatcher(settings(), object(), object())
    with pytest.raises(ValueError):
        Dispatcher(settings(agent_route_mode=None), object(), object())
    with pytest.raises(ValueError):
        Dispatcher(settings(agent_names={AgentRole.FRAUD: "fraud-agent"}), object(), object())


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://example-foundry.services.ai.azure.com/api/projects/demo",
        "https://evil.example.com/api/projects/demo",
        "https://example-foundry.services.ai.azure.com/api/projects/demo?x=1",
        "https://example-foundry.services.ai.azure.com/other",
    ],
)
def test_untrusted_foundry_endpoint_is_rejected(endpoint):
    with pytest.raises(ValueError):
        settings(foundry_project_endpoint=endpoint)
