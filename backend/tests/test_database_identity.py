from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from azure.core.exceptions import ClientAuthenticationError
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.config import Settings
from filewize.db import POSTGRES_TOKEN_SCOPE, Database
from filewize.errors import CaseError
from psycopg.rows import dict_row
from pydantic import ValidationError


def managed_settings(**changes):
    values = {
        "database_url": None,
        "database_host": "filewize-pg.postgres.database.azure.com",
        "database_name": "filewize",
        "database_user": "filewize-app",
        "database_identity_client_id": uuid4(),
    }
    return Settings(_env_file=None, **(values | changes))


def test_managed_database_refreshes_token_for_each_verified_connection(monkeypatch):
    credential = MagicMock()
    credential.return_value.get_token.side_effect = [
        SimpleNamespace(token="first-token"),
        SimpleNamespace(token="renewed-token"),
    ]
    connect = MagicMock()
    monkeypatch.setattr("filewize.db.ManagedIdentityCredential", credential)
    monkeypatch.setattr("filewize.db.psycopg.connect", connect)
    settings = managed_settings()
    database = Database(settings)

    with database.transaction():
        pass
    with database.transaction():
        pass

    credential.assert_called_once_with(client_id=str(settings.database_identity_client_id))
    assert credential.return_value.get_token.call_count == 2
    credential.return_value.get_token.assert_called_with(POSTGRES_TOKEN_SCOPE)
    assert [call.kwargs["password"] for call in connect.call_args_list] == [
        "first-token",
        "renewed-token",
    ]
    kwargs = connect.call_args.kwargs
    assert kwargs["host"] == settings.database_host
    assert kwargs["user"] == settings.database_user
    assert kwargs["dbname"] == settings.database_name
    assert kwargs["sslmode"] == "verify-full"
    assert kwargs["sslrootcert"] == settings.database_sslrootcert
    assert kwargs["row_factory"] is dict_row


@pytest.mark.parametrize(
    "changes",
    [
        {"database_host": None},
        {"database_user": None},
        {"database_identity_client_id": None},
        {"database_url": "postgresql://localhost/filewize"},
        {"database_host": "filewize-pg.postgres.database.azure.com.attacker.invalid"},
        {"database_host": "filewize-pg.postgres.database.azure.com:5432"},
        {"database_host": "127.0.0.1"},
        {"database_name": "filewize?sslmode=disable"},
        {"database_sslrootcert": "relative.pem"},
    ],
)
def test_managed_database_rejects_incomplete_or_untrusted_configuration(changes):
    with pytest.raises(ValidationError):
        managed_settings(**changes)


def test_managed_identity_failure_is_explicit_and_never_opens_database(monkeypatch):
    credential = MagicMock()
    credential.return_value.get_token.side_effect = ClientAuthenticationError(
        message="private-provider-detail"
    )
    connect = MagicMock()
    monkeypatch.setattr("filewize.db.ManagedIdentityCredential", credential)
    monkeypatch.setattr("filewize.db.psycopg.connect", connect)
    settings = managed_settings(tenant_id=uuid4(), api_client_id=uuid4())

    with pytest.raises(CaseError, match="database_identity_unavailable"):
        with Database(settings).transaction():
            pass
    with TestClient(create_app(settings)) as client:
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["database"] == "unavailable"
    assert "private-provider-detail" not in response.text
    connect.assert_not_called()


def test_existing_local_database_url_keeps_its_connection_behavior(monkeypatch):
    credential, connect = MagicMock(), MagicMock()
    monkeypatch.setattr("filewize.db.ManagedIdentityCredential", credential)
    monkeypatch.setattr("filewize.db.psycopg.connect", connect)
    database = Database(Settings(_env_file=None, database_url="postgresql://localhost/filewize"))

    with database.transaction():
        pass

    assert connect.call_args.args == ("postgresql://localhost/filewize",)
    assert connect.call_args.kwargs["row_factory"] is dict_row
    credential.assert_not_called()
