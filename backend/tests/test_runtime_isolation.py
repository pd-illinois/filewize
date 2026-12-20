from contextlib import nullcontext
from unittest.mock import MagicMock, call
from uuid import uuid4

import pytest
from filewize.cloud import runtime, workforce
from filewize.config import Settings
from filewize.protected_store import protected_store
from pydantic import ValidationError


@pytest.mark.parametrize("prefix", ["", "Azure"])
def test_workflow_and_workbench_use_matching_isolated_projection_tables(monkeypatch, prefix):
    settings = Settings(
        _env_file=None,
        table_prefix=prefix,
        table_account_url="https://synthetic.table.core.windows.net",
        exchange_account_url="https://synthetic.blob.core.windows.net",
        servicebus_namespace="synthetic.servicebus.windows.net",
        command_queue="isolated-commands",
        result_queue="isolated-results",
        examiner_queue="isolated-decisions",
        examiner_notification_queue="isolated-notices",
        supervisor_project_id=uuid4(),
    )
    table_service = MagicMock()
    tables = table_service.return_value.__enter__.return_value
    for module in (runtime, workforce):
        monkeypatch.setattr(module, "DefaultAzureCredential", MagicMock())
        monkeypatch.setattr(module, "TableServiceClient", table_service)
        monkeypatch.setattr(module, "ServiceBusClient", MagicMock())
    monkeypatch.setattr(runtime, "BlobServiceClient", MagicMock())
    monkeypatch.setattr(workforce, "protected_store", lambda _settings: nullcontext(MagicMock()))

    with runtime.cloud_runtime(settings):
        pass
    workflow_tables = [call.args[0] for call in tables.get_table_client.call_args_list]
    tables.get_table_client.reset_mock()
    with workforce.workforce_runtime(settings):
        pass
    workbench_tables = [call.args[0] for call in tables.get_table_client.call_args_list]

    assert workflow_tables == [f"{prefix}CaseQueue"]
    assert set(workbench_tables) == {
        f"{prefix}CaseQueue",
        f"{prefix}ExaminerClaims",
        f"{prefix}ExaminerNotifications",
        f"{prefix}ExaminerOutbox",
        f"{prefix}SupervisorWorkbench",
    }


@pytest.mark.parametrize("prefix", ["Azure-", "1Azure", "A" * 42])
def test_invalid_table_prefix_cannot_route_to_unexpected_tables(prefix):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, table_prefix=prefix)


@pytest.mark.parametrize("prefix", ["", "taxpayer-"])
def test_workflow_and_publisher_use_matching_protected_containers(monkeypatch, prefix):
    from filewize import protected_store as store_module

    settings = Settings(
        _env_file=None,
        protected_container_prefix=prefix,
        table_account_url="https://synthetic.table.core.windows.net",
        exchange_account_url="https://synthetic.blob.core.windows.net",
        servicebus_namespace="synthetic.servicebus.windows.net",
        command_queue="isolated-commands",
        result_queue="isolated-results",
    )
    blob_service = MagicMock()
    blobs = blob_service.return_value.__enter__.return_value
    for module in (runtime, store_module):
        monkeypatch.setattr(module, "DefaultAzureCredential", MagicMock())
        monkeypatch.setattr(module, "BlobServiceClient", blob_service)
    monkeypatch.setattr(runtime, "TableServiceClient", MagicMock())
    monkeypatch.setattr(runtime, "ServiceBusClient", MagicMock())
    reference = uuid4()
    with runtime.cloud_runtime(settings) as workflow:
        workflow.store.blob("examiner_submission", reference)
    with protected_store(settings) as publisher:
        publisher.blob("examiner_submission", reference)
    assert blobs.get_blob_client.call_args_list == [
        call(f"{prefix}examiner-submissions", f"{reference}.json"),
        call(f"{prefix}examiner-submissions", f"{reference}.json"),
    ]


@pytest.mark.parametrize("prefix", ["Taxpayer-", "taxpayer", "bad--prefix-", "a" * 43 + "-"])
def test_invalid_protected_container_prefix_is_rejected(prefix):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, protected_container_prefix=prefix)
