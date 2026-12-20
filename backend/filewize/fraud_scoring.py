"""Synthetic-only feature fixtures and Azure ML online scoring."""

import hashlib
import json
import logging
import math
import random
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from azure.core.exceptions import AzureError

logger = logging.getLogger("filewize.fraud_scoring")

FEATURE_SCHEMA_VERSION = "tax-fraud-features-v1"
MODEL_FEATURES = (
    "tax_year",
    "reported_income",
    "refund_requested",
    "refund_to_income_ratio",
    "refund_change_percentage",
    "has_prior_refund",
    "refund_destination_changed",
    "prior_filings_24h",
    "days_since_previous_filing",
    "has_prior_filing",
    "historical_filing_count",
    "device_first_seen_days",
    "is_new_device",
    "device_reputation_score",
    "device_reputation_score_missing",
    "prior_device_other_taxpayer_count_30d",
    "device_used_by_multiple_taxpayer_profiles",
    "telemetry_complete",
    "identity_mismatch_flag",
    "historical_filing_match",
    "identity_information_changed",
    "prior_identity_verification_failure",
    "prior_fraud_confirmed",
    "prior_year_filing_consistency",
    "prior_year_filing_consistency_missing",
    "filing_channel__online",
    "filing_channel__preparer",
    "filing_channel__paper",
    "filing_channel__unknown",
    "device_type__desktop",
    "device_type__mobile",
    "device_type__tablet",
    "device_type__unknown",
)

_BOOL_FEATURES = {
    "has_prior_refund",
    "refund_destination_changed",
    "has_prior_filing",
    "is_new_device",
    "device_reputation_score_missing",
    "device_used_by_multiple_taxpayer_profiles",
    "telemetry_complete",
    "identity_mismatch_flag",
    "historical_filing_match",
    "identity_information_changed",
    "prior_identity_verification_failure",
    "prior_fraud_confirmed",
    "prior_year_filing_consistency_missing",
}
_INT_FEATURES = {
    "tax_year",
    "prior_filings_24h",
    "historical_filing_count",
    "prior_device_other_taxpayer_count_30d",
    "filing_channel__online",
    "filing_channel__preparer",
    "filing_channel__paper",
    "filing_channel__unknown",
    "device_type__desktop",
    "device_type__mobile",
    "device_type__tablet",
    "device_type__unknown",
}
_SCENARIO_PROFILES = {
    "clean_eligible": (0.12, 0.04, 0.05, 0.08),
    "high_risk": (0.70, 0.65, 0.65, 0.55),
}
_AML_TOKEN_SCOPE = "https://ml.azure.com/.default"
_MAX_RESPONSE_BYTES = 32768


class FraudScoringUnavailable(Exception):
    """A safe, non-sensitive signal that the model cannot provide a score."""


def build_synthetic_features(
    *,
    case_id,
    scenario: str,
    tax_year: int,
    income_cents: int,
    refund_cents: int,
) -> dict:
    """Build a reproducible, explicitly synthetic feature vector for demo scenarios."""
    profile = _SCENARIO_PROFILES.get(scenario)
    if profile is None or income_cents <= 0 or refund_cents < 0:
        raise FraudScoringUnavailable("synthetic_feature_source_unavailable")

    seed = int.from_bytes(
        hashlib.sha256(f"{case_id}:{FEATURE_SCHEMA_VERSION}:{scenario}".encode()).digest()[:8],
        "big",
    )
    rng = random.Random(seed)
    probabilities = [min(0.99, max(0.01, value + rng.gauss(0, 0.1))) for value in profile]
    new_device, mismatch, destination_changed, identity_changed = (
        rng.random() < probability for probability in probabilities
    )
    income = income_cents / 100
    refund = refund_cents / 100
    historical_count = rng.randint(0, 14)
    has_prior = historical_count > 0
    prior_filings_24h = rng.randint(0, min(historical_count, 8)) if has_prior else 0
    other_taxpayers = (
        rng.randint(1, 5) if rng.random() < (0.75 if scenario == "high_risk" else 0.2) else 0
    )
    has_prior_refund = has_prior and rng.random() < 0.8
    filing_channel = rng.choices(("online", "preparer", "paper"), weights=(0.65, 0.25, 0.1), k=1)[0]
    device_type = rng.choices(("desktop", "mobile", "tablet"), weights=(0.5, 0.4, 0.1), k=1)[0]
    device_age = rng.randint(0, 30) if new_device else rng.randint(31, 3000)
    features = {
        "tax_year": tax_year,
        "reported_income": income,
        "refund_requested": refund,
        "refund_to_income_ratio": refund / income,
        "refund_change_percentage": rng.uniform(-80, 200) if has_prior_refund else 0.0,
        "has_prior_refund": has_prior_refund,
        "refund_destination_changed": destination_changed,
        "prior_filings_24h": prior_filings_24h,
        "days_since_previous_filing": rng.randint(30, 1800) if has_prior else 0.0,
        "has_prior_filing": has_prior,
        "historical_filing_count": historical_count,
        "device_first_seen_days": float(device_age),
        "is_new_device": device_age <= 30,
        "device_reputation_score": rng.betavariate(5, 2) * 100,
        "device_reputation_score_missing": False,
        "prior_device_other_taxpayer_count_30d": other_taxpayers,
        "device_used_by_multiple_taxpayer_profiles": other_taxpayers > 0,
        "telemetry_complete": True,
        "identity_mismatch_flag": mismatch,
        "historical_filing_match": rng.random() >= probabilities[1],
        "identity_information_changed": identity_changed,
        "prior_identity_verification_failure": rng.random() < probabilities[1] * 0.5,
        "prior_fraud_confirmed": rng.random() < 0.01,
        "prior_year_filing_consistency": rng.betavariate(5, 2),
        "prior_year_filing_consistency_missing": False,
    }
    features.update(
        {
            f"filing_channel__{name}": int(name == filing_channel)
            for name in ("online", "preparer", "paper", "unknown")
        }
    )
    features.update(
        {
            f"device_type__{name}": int(name == device_type)
            for name in ("desktop", "mobile", "tablet", "unknown")
        }
    )
    validate_feature_vector(features)
    return features


def validate_feature_vector(features: dict) -> None:
    if not isinstance(features, dict) or set(features) != set(MODEL_FEATURES):
        raise ValueError("Fraud model inputs do not match the versioned feature schema.")
    for name, value in features.items():
        if name in _BOOL_FEATURES:
            if type(value) is not bool:
                raise ValueError(f"Fraud model feature `{name}` must be Boolean.")
        elif name in _INT_FEATURES:
            if type(value) is not int:
                raise ValueError(f"Fraud model feature `{name}` must be an integer.")
        elif (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"Fraud model feature `{name}` must be a finite number.")

    if features["tax_year"] < 1900 or features["tax_year"] > 2100:
        raise ValueError("Fraud model tax year is outside the feature schema.")
    if features["reported_income"] <= 0 or features["refund_requested"] < 0:
        raise ValueError("Fraud model income and refund are outside the feature schema.")
    if features["device_reputation_score"] < 0 or features["device_reputation_score"] > 100:
        raise ValueError("Fraud model device reputation is outside the feature schema.")
    if not 0 <= features["prior_year_filing_consistency"] <= 1:
        raise ValueError("Fraud model consistency is outside the feature schema.")
    if any(features[name] < 0 for name in _INT_FEATURES):
        raise ValueError("Fraud model count and one-hot features must be non-negative.")
    if features["prior_filings_24h"] > features["historical_filing_count"]:
        raise ValueError("Fraud model filing history is inconsistent.")
    if features["has_prior_filing"] != (features["historical_filing_count"] > 0):
        raise ValueError("Fraud model prior-filing flag is inconsistent.")
    if features["device_used_by_multiple_taxpayer_profiles"] != (
        features["prior_device_other_taxpayer_count_30d"] > 0
    ):
        raise ValueError("Fraud model device-sharing flag is inconsistent.")
    if features["is_new_device"] != (features["device_first_seen_days"] <= 30):
        raise ValueError("Fraud model device-age flag is inconsistent.")
    expected_ratio = features["refund_requested"] / features["reported_income"]
    if not math.isclose(features["refund_to_income_ratio"], expected_ratio, rel_tol=1e-9):
        raise ValueError("Fraud model refund ratio is inconsistent.")
    for group in (
        (
            "filing_channel__online",
            "filing_channel__preparer",
            "filing_channel__paper",
            "filing_channel__unknown",
        ),
        (
            "device_type__desktop",
            "device_type__mobile",
            "device_type__tablet",
            "device_type__unknown",
        ),
    ):
        if (
            any(features[name] not in (0, 1) for name in group)
            or sum(features[name] for name in group) != 1
        ):
            raise ValueError("Fraud model one-hot features are inconsistent.")


class AzureMLFraudScorer:
    """AAD-authenticated client for the pinned Azure ML managed online endpoint."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        timeout_seconds: float = 5,
        credential=None,
        opener=urlopen,
    ):
        parsed = urlparse(endpoint_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".inference.ml.azure.com")
            or parsed.username
            or parsed.password
            or parsed.path != "/score"
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("A trusted Azure ML managed endpoint scoring URL is required.")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("A positive finite scoring timeout is required.")
        self.endpoint_url = endpoint_url
        self.timeout_seconds = timeout_seconds
        self.credential = credential
        self.opener = opener

    def score(self, features: dict, *, timeout_seconds: float | None = None) -> float:
        validate_feature_vector(features)
        timeout = min(self.timeout_seconds, timeout_seconds or self.timeout_seconds)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("A positive finite scoring timeout is required.")
        try:
            credential = self.credential
            if credential is None:
                from azure.identity import DefaultAzureCredential

                credential = self.credential = DefaultAzureCredential(
                    exclude_interactive_browser_credential=True
                )
            token = credential.get_token(_AML_TOKEN_SCOPE).token
            request = Request(
                self.endpoint_url,
                data=json.dumps(
                    {"data": [features]}, separators=(",", ":"), allow_nan=False
                ).encode(),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            with self.opener(request, timeout=timeout) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise FraudScoringUnavailable("fraud_scoring_response_invalid")
            result = json.loads(body)
            probabilities = result.get("probabilities") if isinstance(result, dict) else None
            if (
                not isinstance(result, dict)
                or set(result) != {"probabilities"}
                or not isinstance(probabilities, list)
                or len(probabilities) != 1
                or isinstance(probabilities[0], bool)
                or not isinstance(probabilities[0], (int, float))
                or not math.isfinite(probabilities[0])
                or not 0 <= probabilities[0] <= 1
            ):
                raise FraudScoringUnavailable("fraud_scoring_response_invalid")
            return float(probabilities[0])
        except FraudScoringUnavailable:
            raise
        except (AzureError, OSError, TimeoutError, ValueError):
            logger.warning("fraud_scoring_provider_unavailable")
            raise FraudScoringUnavailable("fraud_scoring_provider_unavailable") from None
