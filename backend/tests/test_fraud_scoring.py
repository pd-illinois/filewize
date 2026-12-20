import json
import runpy
from pathlib import Path
from uuid import uuid4

import pytest
from filewize.config import Settings
from filewize.contracts import RiskAssessment
from filewize.fraud_scoring import (
    FEATURE_SCHEMA_VERSION,
    MODEL_FEATURES,
    AzureMLFraudScorer,
    FraudScoringUnavailable,
    build_synthetic_features,
    validate_feature_vector,
)


def feature_row(scenario="clean_eligible"):
    return build_synthetic_features(
        case_id="10000000-0000-4000-8000-000000000001",
        scenario=scenario,
        tax_year=2025,
        income_cents=6_000_000,
        refund_cents=55_800,
    )


def test_synthetic_fixture_is_reproducible_complete_and_schema_aligned():
    schema_path = (
        Path(__file__).resolve().parents[2]
        / "ml"
        / "fraud_scoring"
        / "src"
        / "fraud_scoring"
        / "features"
        / "feature_schema.py"
    )
    canonical_features = runpy.run_path(str(schema_path))["FEATURE_COLUMNS"]
    row = feature_row()

    assert tuple(row) == MODEL_FEATURES == canonical_features
    assert feature_row() == row
    assert row["telemetry_complete"] is True
    assert row["tax_year"] == 2025
    assert row["refund_requested"] == 558
    assert row["refund_to_income_ratio"] == row["refund_requested"] / row["reported_income"]
    assert FEATURE_SCHEMA_VERSION == "tax-fraud-features-v1"
    assert feature_row("high_risk") != row


@pytest.mark.parametrize(
    ("scenario", "income_cents"),
    [("unavailable", 6_000_000), ("provider_outage", 6_000_000), ("clean_eligible", 0)],
)
def test_synthetic_fixture_fails_closed_for_unsupported_or_incomplete_input(scenario, income_cents):
    with pytest.raises(FraudScoringUnavailable):
        build_synthetic_features(
            case_id="10000000-0000-4000-8000-000000000001",
            scenario=scenario,
            tax_year=2025,
            income_cents=income_cents,
            refund_cents=55_800,
        )


def test_online_scorer_uses_aad_and_sends_only_one_validated_synthetic_row():
    row = feature_row()
    seen = {}

    class Credential:
        def get_token(self, scope):
            seen["scope"] = scope
            return type("Token", (), {"token": "test-token"})()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size):
            assert size > 1
            return b'{"probabilities":[0.42]}'

    def opener(request, *, timeout):
        seen["request"] = request
        seen["timeout"] = timeout
        return Response()

    scorer = AzureMLFraudScorer(
        "https://fw-fraud-scoring.northcentralus.inference.ml.azure.com/score",
        credential=Credential(),
        opener=opener,
    )

    assert scorer.score(row, timeout_seconds=2) == 0.42
    assert seen["scope"] == "https://ml.azure.com/.default"
    assert seen["request"].get_header("Authorization") == "Bearer test-token"
    assert seen["timeout"] == 2
    assert set(json.loads(seen["request"].data)["data"][0]) == set(MODEL_FEATURES)


@pytest.mark.parametrize(
    "body",
    [
        b'{"probabilities":[]}',
        b'{"probabilities":[1.01]}',
        b'{"probabilities":[true]}',
        b'{"probabilities":[0.4],"extra":"unexpected"}',
        b"not-json",
    ],
)
def test_online_scorer_rejects_malformed_or_invalid_probabilities(body):
    class Credential:
        def get_token(self, _scope):
            return type("Token", (), {"token": "test-token"})()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size):
            return body

    scorer = AzureMLFraudScorer(
        "https://fw-fraud-scoring.northcentralus.inference.ml.azure.com/score",
        credential=Credential(),
        opener=lambda *_args, **_kwargs: Response(),
    )

    with pytest.raises(FraudScoringUnavailable):
        scorer.score(feature_row())


def test_online_scorer_turns_timeout_into_unavailable_not_a_low_score():
    class Credential:
        def get_token(self, _scope):
            return type("Token", (), {"token": "test-token"})()

    def timeout(*_args, **_kwargs):
        raise TimeoutError

    scorer = AzureMLFraudScorer(
        "https://fw-fraud-scoring.northcentralus.inference.ml.azure.com/score",
        credential=Credential(),
        opener=timeout,
    )

    with pytest.raises(FraudScoringUnavailable):
        scorer.score(feature_row())


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fw-fraud-scoring.northcentralus.inference.ml.azure.com/score",
        "https://attacker.example/score",
        "https://fw-fraud-scoring.northcentralus.inference.ml.azure.com/score?key=secret",
    ],
)
def test_settings_reject_untrusted_scoring_endpoint(endpoint):
    with pytest.raises(ValueError, match="Azure ML managed endpoint"):
        Settings(_env_file=None, fraud_scoring_endpoint_url=endpoint)


def test_online_scorer_rejects_invalid_feature_vectors_before_network_use():
    row = feature_row()
    row["refund_to_income_ratio"] = 0.1
    with pytest.raises(ValueError, match="refund ratio"):
        validate_feature_vector(row)


def test_ml_risk_wire_contract_persists_model_schema_and_case_input_versions():
    from filewize_agents.contracts import Risk, Versions

    risk = Risk(
        assessment_id=uuid4(),
        case_id=uuid4(),
        inputs=Versions(filing=1, evidence=2, proofing_requirement=1, policy="synthetic-v1"),
        source="ml_model",
        model_version="fraud-scoring-synthetic-automl-v1",
        feature_schema_version=FEATURE_SCHEMA_VERSION,
        score=0.42,
        reason_codes=("synthetic_scenario_inputs", "review_threshold_exceeded"),
        source_references=(uuid4(),),
        synthetic=True,
    )
    restored = RiskAssessment.model_validate_json(risk.model_dump_json())

    assert restored.source == "ml_model"
    assert restored.model_version == risk.model_version
    assert restored.feature_schema_version == FEATURE_SCHEMA_VERSION
    assert restored.inputs.model_dump() == risk.inputs.model_dump()
