import json
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import filewize.azure_adapters as adapters
import pytest
from filewize.cases import Cases
from filewize.config import Settings
from filewize.contracts import Filing, InputVersions, RiskAssessment, VerificationAssessment
from filewize.errors import CaseError
from pydantic import ValidationError

SCENARIOS = json.loads(
    (Path(__file__).parent / "fixtures" / "scenarios.json").read_text(encoding="utf-8")
)["scenarios"]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario["id"])
def test_fabricated_scenarios_are_saved_without_importing_truth_into_runtime(
    database, principal, scenario
):
    filing = Filing.model_validate(scenario["filing"])
    case, _ = Cases(database).submit(principal, filing, uuid4())
    with database.transaction() as connection:
        stored = connection.execute(
            "SELECT filing FROM cases WHERE case_id = %s", (case.case_id,)
        ).fetchone()["filing"]
    assert stored == filing.model_dump(mode="json", exclude={"face_draft_id"})
    assert case.state == "Submitted" and case.delivery == "pending"
    assert "authored_truth" not in stored and "eventual_expected" not in stored


def test_w2_completeness_does_not_establish_identity_proofing():
    body = {
        "assessment_id": uuid4(),
        "case_id": uuid4(),
        "inputs": InputVersions(filing=1, evidence=1, proofing_requirement=1, policy="pending"),
        "risk_assessment_id": uuid4(),
        "evidence_references": [uuid4()],
        "document_completeness": "complete",
        "proofing_outcome": "passed",
        "proofing_source": "none",
        "method_version": "specimen-w2-v1",
    }
    with pytest.raises(ValidationError, match="not identity proofing"):
        VerificationAssessment.model_validate(body)
    review = VerificationAssessment.model_validate(body | {"proofing_outcome": "not_started"})
    assert review.proofing_outcome == "not_started"
    with pytest.raises(ValidationError, match="return challenge cannot pass"):
        VerificationAssessment.model_validate(
            body
            | {
                "proofing_source": "provider_simulation",
                "document_completeness": "missing",
                "return_challenge_outcome": "passed",
            }
        )


@pytest.mark.parametrize("score", [-0.1, 1.01, float("nan"), float("inf")])
def test_risk_contract_rejects_missing_or_invalid_score(score):
    with pytest.raises(ValidationError):
        RiskAssessment(
            assessment_id=uuid4(),
            case_id=uuid4(),
            inputs=InputVersions(filing=1, evidence=1, proofing_requirement=1, policy="pending"),
            source="simulation",
            model_version="test-v1",
            score=score,
            reason_codes=["synthetic_only"],
            source_references=[uuid4()],
        )


def test_missing_cloud_configuration_never_creates_mock_integrations():
    settings = Settings(
        _env_file=None,
        servicebus_namespace=None,
        blob_account_url=None,
        quarantine_container=None,
    )
    with pytest.raises(CaseError, match="messaging_not_configured"):
        adapters.AzureExchange(settings)
    with pytest.raises(CaseError, match="evidence_storage_not_configured"):
        adapters.BlobQuarantine(settings)


def test_blob_adapter_only_writes_quarantine_with_no_overwrite(monkeypatch):
    service = MagicMock()
    credential = MagicMock()
    monkeypatch.setattr(adapters, "BlobServiceClient", service)
    monkeypatch.setattr(adapters, "DefaultAzureCredential", credential)
    settings = Settings(
        _env_file=None,
        blob_account_url="https://synthetic.blob.core.windows.net",
        quarantine_container="quarantine",
    )
    evidence_id = uuid4()
    reference = adapters.BlobQuarantine(settings).upload_specimen(
        uuid4(), evidence_id, b"%PDF-1.7\nsynthetic-unit-test-only"
    )
    blob = service.return_value.__enter__.return_value.get_blob_client.return_value
    kwargs = blob.upload_blob.call_args.kwargs
    assert reference == evidence_id
    assert kwargs["overwrite"] is False
    assert kwargs["metadata"]["scan_status"] == "pending"
    assert kwargs["metadata"]["classification"] == "synthetic"
    assert service.call_args.kwargs["logging_enable"] is False


def test_invalid_blob_specimen_does_not_call_azure(monkeypatch):
    service = MagicMock()
    monkeypatch.setattr(adapters, "BlobServiceClient", service)
    settings = Settings(
        _env_file=None,
        blob_account_url="https://synthetic.blob.core.windows.net",
        quarantine_container="quarantine",
    )
    with pytest.raises(CaseError, match="invalid_pdf_specimen"):
        adapters.BlobQuarantine(settings).upload_specimen(uuid4(), uuid4(), b"not a pdf")
    service.assert_not_called()


def test_blank_optional_environment_settings_stay_unavailable(monkeypatch):
    for name in [
        "DATABASE_URL",
        "TENANT_ID",
        "API_CLIENT_ID",
        "EXAMINER_ID",
        "SERVICEBUS_NAMESPACE",
        "COMMAND_QUEUE",
        "RESULT_QUEUE",
    ]:
        monkeypatch.setenv(f"FILEWIZE_{name}", "")
    settings = Settings(_env_file=None)
    assert settings.database_url is None
    assert not settings.identity_configured and not settings.messaging_configured


@pytest.mark.parametrize("fail_open", [False, True])
def test_exchange_opens_before_short_poll_and_closes_partial_resources(monkeypatch, fail_open):
    credential, client, renewer = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(adapters, "DefaultAzureCredential", credential)
    monkeypatch.setattr(adapters, "ServiceBusClient", client)
    monkeypatch.setattr(adapters, "AutoLockRenewer", renewer)
    connection = client.return_value.__enter__.return_value
    receiver = connection.get_queue_receiver.return_value
    if fail_open:
        receiver.__enter__.side_effect = RuntimeError("synthetic link-open failure")
    settings = Settings(
        _env_file=None,
        servicebus_namespace="synthetic.servicebus.windows.net",
        command_queue="commands",
        result_queue="results",
    )
    if fail_open:
        with pytest.raises(RuntimeError, match="link-open"):
            adapters.AzureExchange(settings).__enter__()
    else:
        with adapters.AzureExchange(settings) as exchange:
            receiver.__enter__.assert_called_once()
            exchange.receive()
            receiver.__enter__.return_value.receive_messages.assert_called_once_with(
                max_message_count=10, max_wait_time=5
            )
        receiver.__exit__.assert_called_once()
    connection.get_queue_sender.return_value.close.assert_called_once()
    renewer.return_value.close.assert_called_once()
    client.return_value.__exit__.assert_called_once()
    credential.return_value.__exit__.assert_called_once()
