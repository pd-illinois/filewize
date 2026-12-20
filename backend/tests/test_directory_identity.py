from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import URLError
from uuid import uuid4

import pytest
from azure.core.exceptions import ClientAuthenticationError
from filewize.config import Settings
from filewize.errors import CaseError
from filewize.examiner_directory import (
    GRAPH_SCOPE,
    NoRedirect,
    directory_reader,
    graph_get,
    managed_graph_get,
)


def test_hosted_directory_uses_managed_identity_and_rejects_redirects(monkeypatch):
    client_id = uuid4()
    credential = MagicMock()
    credential.return_value.__enter__.return_value.get_token.return_value = SimpleNamespace(
        token="private-token"
    )
    opener = MagicMock()
    response = opener.return_value.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"value":[]}'
    monkeypatch.setattr("filewize.examiner_directory.ManagedIdentityCredential", credential)
    monkeypatch.setattr("filewize.examiner_directory.build_opener", opener)

    with directory_reader(Settings(_env_file=None, directory_identity_client_id=client_id)) as read:
        assert read("servicePrincipals?$select=id") == {"value": []}
        first = opener.return_value.open.call_args.args[0]
        read("servicePrincipals?$filter=appId eq 'x'&$select=id,appRoles")
        filtered = opener.return_value.open.call_args.args[0]

    credential.assert_called_once_with(client_id=str(client_id))
    credential.return_value.__enter__.return_value.get_token.assert_called_with(GRAPH_SCOPE)
    assert first.full_url == "https://graph.microsoft.com/v1.0/servicePrincipals?$select=id"
    assert filtered.full_url == (
        "https://graph.microsoft.com/v1.0/servicePrincipals"
        "?$filter=appId%20eq%20'x'&$select=id,appRoles"
    )
    assert isinstance(opener.call_args.args[0], NoRedirect)
    result = opener.call_args.args[0].redirect_request(None, None, 302, "", {}, "https://invalid")
    assert result is None


@pytest.mark.parametrize("failure", [URLError("private-detail"), ClientAuthenticationError()])
def test_hosted_directory_errors_are_explicit_and_do_not_leak_details(monkeypatch, failure):
    credential = MagicMock()
    credential.get_token.return_value = SimpleNamespace(token="private-token")
    opener = MagicMock()
    opener.return_value.open.side_effect = failure
    monkeypatch.setattr("filewize.examiner_directory.build_opener", opener)
    with pytest.raises(CaseError, match="examiner_directory_unavailable") as error:
        managed_graph_get("users/00000000-0000-0000-0000-000000000001", credential)
    assert "private-detail" not in str(error.value)


def test_existing_local_directory_still_uses_operator_cli():
    with directory_reader(Settings(_env_file=None, directory_identity_client_id=None)) as read:
        assert read is graph_get
