import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
from pathlib import Path

from azure.core.exceptions import AzureError
from azure.identity import ManagedIdentityCredential

SCM_SCOPE = "https://appservice.azure.com/.default"
PRIVATE_RANGES = tuple(
    ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


class PublishError(RuntimeError):
    pass


def private_target(app_name: str, private_ip: str, private_subnet: str):
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,58}[a-z0-9])?", app_name):
        raise PublishError("Invalid Function App name")
    try:
        address = ipaddress.ip_address(private_ip)
        subnet = ipaddress.ip_network(private_subnet)
    except ValueError as exc:
        raise PublishError("Invalid private endpoint address or subnet") from exc
    if (
        address.version != 4
        or subnet.version != 4
        or not any(subnet.subnet_of(private_range) for private_range in PRIVATE_RANGES)
        or address not in subnet
        or address in (subnet.network_address, subnet.broadcast_address)
    ):
        raise PublishError("Function App endpoint is not in the approved private subnet")
    host = f"{app_name}.scm.azurewebsites.net"
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        resolved = {ipaddress.ip_address(record[4][0]) for record in records}
    except (OSError, ValueError) as exc:
        raise PublishError("Private SCM DNS resolution failed") from exc
    if resolved != {address}:
        raise PublishError("SCM DNS does not resolve exclusively to the approved private endpoint")
    return host, str(address)


class PrivateScmConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, private_ip: str):
        super().__init__(host, port=443, timeout=30, context=ssl.create_default_context())
        self.private_ip = private_ip

    def connect(self):
        sock = socket.create_connection((self.private_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except (OSError, ssl.SSLError):
            sock.close()
            raise


class ScmClient:
    def __init__(self, host: str, private_ip: str, token: str):
        self.host = host
        self.private_ip = private_ip
        self.token = token

    def request(self, method: str, path: str, body=None, length: int | None = None):
        headers = {"Authorization": f"Bearer {self.token}", "Cache-Control": "no-cache"}
        if body is not None:
            headers.update({"Content-Type": "application/zip", "Content-Length": str(length)})
        connection = PrivateScmConnection(self.host, self.private_ip)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read(65537)
            if len(content) > 65536:
                raise PublishError("SCM response exceeded the size limit")
            return response.status, content
        finally:
            connection.close()


def deployment_id(content: bytes):
    try:
        value = content.decode("utf-8").strip()
        if value.startswith(('"', "{")):
            value = json.loads(value)
            if isinstance(value, dict):
                value = value.get("id")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishError("Publish was accepted but its deployment ID is unknown") from exc
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", value)
        or value.casefold() == "latest"
    ):
        raise PublishError("Publish was accepted but its deployment ID is unknown")
    return value


def wait_for_deployment(client, identifier: str):
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        try:
            status, content = client.request("GET", f"/api/deployments/{identifier}")
        except (OSError, http.client.HTTPException):
            time.sleep(5)
            continue
        if status in (202, 404, 429, 500, 502, 503, 504):
            time.sleep(5)
            continue
        if status != 200:
            raise PublishError(f"Deployment status is unknown (HTTP {status})")
        try:
            result = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PublishError("Deployment status response is malformed") from exc
        if not isinstance(result, dict) or result.get("id") != identifier:
            raise PublishError("Deployment status does not match the submitted deployment")
        state = result.get("status")
        if type(state) is not int:
            raise PublishError("Deployment status response is malformed")
        if state == 4:
            return
        if state in (-1, 3, 5, 6):
            raise PublishError(f"Deployment did not succeed (status {state})")
        if state not in (0, 1, 2):
            raise PublishError("Deployment returned an unknown status")
        time.sleep(5)
    raise PublishError("Deployment status timed out; inspect it before retrying")


def publish(package_path: Path, expected_sha256: str, app_name: str, private_ip: str, subnet: str):
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise PublishError("Invalid approved package digest")
    with package_path.open("rb") as package:
        length = os.fstat(package.fileno()).st_size
        if not length:
            raise PublishError("Workflow package is empty")
        actual = hashlib.file_digest(package, "sha256").hexdigest()
        if actual != expected_sha256:
            raise PublishError("Package digest does not match the approved artifact")
        package.seek(0)
        host, address = private_target(app_name, private_ip, subnet)
        with ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"]) as credential:
            token = credential.get_token(SCM_SCOPE).token
            client = ScmClient(host, address, token)
            try:
                status, content = client.request(
                    "POST",
                    "/api/publish?RemoteBuild=false&Deployer=filewize",
                    body=package,
                    length=length,
                )
            except (OSError, http.client.HTTPException, PublishError) as exc:
                raise PublishError("Upload outcome is unknown; inspect it before retrying") from exc
            if status != 202:
                raise PublishError(
                    f"Publish was not confirmed (HTTP {status}); inspect before retrying"
                )
            identifier = deployment_id(content)
            print(
                f"Workflow deployment accepted: {identifier}; package sha256: {actual}", flush=True
            )
            wait_for_deployment(client, identifier)
            return identifier


def main():
    try:
        identifier = publish(
            Path("/app/workflow.zip"),
            os.environ["FILEWIZE_WORKFLOW_PACKAGE_SHA256"],
            os.environ["FILEWIZE_WORKFLOW_NAME"].lower(),
            os.environ["FILEWIZE_WORKFLOW_PRIVATE_IP"],
            os.environ["FILEWIZE_WORKFLOW_PRIVATE_SUBNET"],
        )
    except (AzureError, KeyError, OSError, PublishError) as exc:
        print(f"Workflow publish failed: {exc}", file=sys.stderr)
        return 1
    print(f"Workflow deployment succeeded: {identifier}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
