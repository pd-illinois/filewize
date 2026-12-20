import hashlib
import importlib.util
import json
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "services" / "workflow" / "publish.py"
SPEC = importlib.util.spec_from_file_location("workflow_publisher", SOURCE)
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)

APP = "isolated-workflow"
PRIVATE_IP = "10.96.3.70"
SUBNET = "10.96.3.64/26"


@pytest.fixture
def publish_environment(tmp_path, monkeypatch):
    package = tmp_path / "workflow.zip"
    package.write_bytes(b"verified-workflow-package")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    monkeypatch.setenv("AZURE_CLIENT_ID", "publisher-identity")
    monkeypatch.setattr(
        publisher.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (PRIVATE_IP, 443))],
    )
    monkeypatch.setattr(publisher.time, "sleep", lambda _: None)

    class Credential:
        def __init__(self, client_id):
            assert client_id == "publisher-identity"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get_token(self, scope):
            assert scope == publisher.SCM_SCOPE
            return SimpleNamespace(token="opaque-token")

    monkeypatch.setattr(publisher, "ManagedIdentityCredential", Credential)
    return package, digest


def test_publisher_uploads_once_and_waits_for_matching_success(publish_environment, monkeypatch):
    package, digest = publish_environment
    requests = []
    responses = iter(
        [
            (202, b"deployment-123"),
            (202, b""),
            (200, json.dumps({"id": "deployment-123", "status": 4}).encode()),
        ]
    )

    class Client:
        def __init__(self, host, private_ip, token):
            assert (host, private_ip, token) == (
                f"{APP}.scm.azurewebsites.net",
                PRIVATE_IP,
                "opaque-token",
            )

        def request(self, method, path, body=None, length=None):
            requests.append((method, path, body.read() if body else None, length))
            return next(responses)

    monkeypatch.setattr(publisher, "ScmClient", Client)

    assert publisher.publish(package, digest, APP, PRIVATE_IP, SUBNET) == "deployment-123"
    assert requests == [
        (
            "POST",
            "/api/publish?RemoteBuild=false&Deployer=filewize",
            package.read_bytes(),
            package.stat().st_size,
        ),
        ("GET", "/api/deployments/deployment-123", None, None),
        ("GET", "/api/deployments/deployment-123", None, None),
    ]


def test_digest_mismatch_stops_before_authentication(publish_environment, monkeypatch):
    package, _ = publish_environment

    def unexpected_credentials(**kwargs):
        pytest.fail("Authentication must not happen for an unapproved artifact")

    monkeypatch.setattr(publisher, "ManagedIdentityCredential", unexpected_credentials)
    with pytest.raises(publisher.PublishError, match="digest does not match"):
        publisher.publish(package, "0" * 64, APP, PRIVATE_IP, SUBNET)


def test_public_or_unexpected_dns_is_rejected(publish_environment, monkeypatch):
    package, digest = publish_environment
    monkeypatch.setattr(
        publisher.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("203.0.113.1", 443))],
    )
    with pytest.raises(publisher.PublishError, match="does not resolve exclusively"):
        publisher.publish(package, digest, APP, PRIVATE_IP, SUBNET)
    with pytest.raises(publisher.PublishError, match="approved private subnet"):
        publisher.private_target(APP, "203.0.113.1", "203.0.113.0/24")


def test_ambiguous_upload_is_not_retried(publish_environment, monkeypatch):
    package, digest = publish_environment
    requests = []

    class Client:
        def __init__(self, *args):
            pass

        def request(self, method, path, **kwargs):
            requests.append((method, path))
            raise TimeoutError("connection closed after upload")

    monkeypatch.setattr(publisher, "ScmClient", Client)
    with pytest.raises(publisher.PublishError, match="Upload outcome is unknown"):
        publisher.publish(package, digest, APP, PRIVATE_IP, SUBNET)
    assert requests == [("POST", "/api/publish?RemoteBuild=false&Deployer=filewize")]


@pytest.mark.parametrize(
    "content,error",
    [
        (b'{"id":"other","status":4}', "does not match"),
        (b'{"id":"deployment-123","status":6}', "did not succeed"),
        (b'{"id":"deployment-123","status":true}', "malformed"),
    ],
)
def test_deployment_must_report_exact_success(content, error):
    client = SimpleNamespace(request=lambda *args: (200, content))
    with pytest.raises(publisher.PublishError, match=error):
        publisher.wait_for_deployment(client, "deployment-123")


def test_private_connection_uses_the_approved_ip_and_scm_sni(monkeypatch):
    calls = []
    sock = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(
        publisher.socket,
        "create_connection",
        lambda address, timeout: calls.append((address, timeout)) or sock,
    )
    connection = publisher.PrivateScmConnection(f"{APP}.scm.azurewebsites.net", PRIVATE_IP)
    connection._context = SimpleNamespace(
        wrap_socket=lambda value, server_hostname: calls.append((value, server_hostname)) or value
    )

    connection.connect()

    assert calls == [
        ((PRIVATE_IP, 443), 30),
        (sock, f"{APP}.scm.azurewebsites.net"),
    ]
