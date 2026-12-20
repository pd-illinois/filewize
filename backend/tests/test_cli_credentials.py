from uuid import uuid4

import pytest
from filewize import cli


def test_authority_exchange_uses_explicit_managed_identity(monkeypatch):
    client_id = uuid4()
    credential = object()
    calls = []

    def managed_identity_credential(*, client_id):
        calls.append(("managed_identity", client_id))
        return credential

    def azure_cli_credential(**kwargs):
        pytest.fail("Managed identity selection must not fall back to Azure CLI")

    monkeypatch.setattr(cli, "ManagedIdentityCredential", managed_identity_credential)
    monkeypatch.setattr(cli, "AzureCliCredential", azure_cli_credential)

    assert cli.authority_exchange_credential(uuid4(), client_id) is credential
    assert calls == [("managed_identity", str(client_id))]


def test_authority_exchange_keeps_azure_cli_for_local_development(monkeypatch):
    tenant_id = uuid4()
    credential = object()
    calls = []

    def azure_cli_credential(*, tenant_id):
        calls.append(tenant_id)
        return credential

    monkeypatch.setattr(cli, "AzureCliCredential", azure_cli_credential)

    assert cli.authority_exchange_credential(tenant_id, None) is credential
    assert calls == [str(tenant_id)]


def test_authority_exchange_requires_tenant_without_managed_identity():
    with pytest.raises(ValueError, match="tenant ID is required"):
        cli.authority_exchange_credential(None, None)
