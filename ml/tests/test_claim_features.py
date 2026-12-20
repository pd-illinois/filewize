import copy
import hashlib
import json

import pytest

from ml.components.claim_features import pipeline
from ml.components.claim_features.pipeline import (
    FEATURES,
    engineer,
    make_scenarios,
    validate,
    write_pilot,
)


def first_values(bundle):
    return engineer(bundle)[0][0]["values"]


def test_coverage_includes_hard_negatives_and_nonidentifiable_author_targets():
    bundle = make_scenarios()
    features, labels = engineer(bundle)
    assert len(features) == 29
    assert {row["split"] for row in features} == {"train", "validation", "test"}
    by_id = {row["assessment_id"]: row["values"] for row in features}
    assert by_id["synthetic-c-2-0:1"] == by_id["synthetic-c-2-7:1"]
    by_label = {row["assessment_id"]: row["value"] for row in labels}
    assert by_label["synthetic-c-2-0:1"] == "legitimate"
    assert by_label["synthetic-c-2-7:1"] == "fraud"
    assert by_label["synthetic-c-2-5:1"] == "legitimate"
    assert by_label["synthetic-c-2-6:1"] == "unknown"
    assert by_id["synthetic-c-2-1:1"]["prior_device_entities_24h"] == 1
    assert by_id["synthetic-c-2-4:1"]["refund_to_withholding_ratio"] > 1
    assert by_id["synthetic-c-2-3:1"]["prior_filings_24h"] == 0
    assert by_id["synthetic-c-2-3:2"]["prior_filings_24h"] == 1
    assert by_id["synthetic-c-2-5:1"]["w2_wage_gap_cents"] is None
    assert all(set(row["values"]) == set(FEATURES) for row in features)


def test_future_or_late_arriving_events_do_not_change_initial_features():
    bundle = make_scenarios()
    expected = first_values(bundle)
    event = copy.deepcopy(bundle["tables"]["session_events"][0])
    event.update(
        event_id="late-event",
        occurred_at="2026-02-10T11:00:00.000000Z",
        available_at="2026-02-10T12:01:00.000000Z",
    )
    bundle["tables"]["session_events"].append(event)
    future = {
        **event,
        "event_id": "future-event",
        "occurred_at": "2026-02-11T12:00:00.000000Z",
        "available_at": "2026-02-11T12:00:00.000000Z",
    }
    bundle["tables"]["session_events"].append(future)
    assert first_values(bundle) == expected


def test_evidence_and_history_require_event_and_availability_cutoffs():
    bundle = make_scenarios()
    evidence = bundle["tables"]["evidence"][0]
    evidence["available_at"] = "2026-02-10T12:11:00.000000Z"
    prior = copy.deepcopy(bundle["tables"]["history"][0])
    prior.update(
        history_id="late-history",
        entity_id="synthetic-e-2-0",
        occurred_at="2025-02-10T12:00:00.000000Z",
        available_at="2026-02-10T12:11:00.000000Z",
    )
    bundle["tables"]["history"].append(prior)
    values = first_values(bundle)
    assert not values["w2_available"]
    assert values["w2_wage_gap_cents"] is None
    assert not values["history_available"]
    prior["available_at"] = "2026-02-10T12:09:00.000000Z"
    assert first_values(bundle)["prior_wages_cents"] == prior["wages_cents"]


def test_downstream_labels_verification_and_scenario_metadata_cannot_leak():
    bundle = make_scenarios()
    before = engineer(bundle)[0]
    for row in bundle["tables"]["verification_attempts"]:
        row["outcome"] = "failed"
    for row in bundle["tables"]["outcomes"]:
        if row["target_type"] == "tax_identity_fraud":
            row["value"] = "unknown"
    for row in bundle["tables"]["filings"]:
        row["scenario_family"] = "renamed-author-folder"
        row["hard_negative"] = 0
    assert engineer(bundle)[0] == before


@pytest.mark.parametrize("coverage", ["partial", "unavailable"])
def test_incomplete_telemetry_and_zero_denominators_are_not_imputed(coverage):
    bundle = make_scenarios()
    filing = bundle["tables"]["filings"][0]
    filing["telemetry_coverage"] = coverage
    filing["withholding_cents"] = 0
    values = first_values(bundle)
    for name in (
        "refund_to_withholding_ratio",
        "prior_filings_24h",
        "prior_device_entities_24h",
        "device_seen_before",
    ):
        assert values[name] is None
    assert not values["telemetry_complete"]


def test_wrong_tax_year_is_not_compared_as_current_wage_evidence():
    bundle = make_scenarios()
    bundle["tables"]["evidence"][0]["form_year"] = 2024
    assert first_values(bundle)["w2_form_year_mismatch"] is True
    assert first_values(bundle)["w2_wage_gap_cents"] is None


def test_known_zero_history_is_not_confused_with_unknown_history():
    bundle = make_scenarios()
    prior = bundle["tables"]["history"][0]
    prior["entity_id"] = "synthetic-e-2-0"
    prior["wages_cents"] = 0
    values = first_values(bundle)
    assert values["history_available"]
    assert values["prior_wages_cents"] == 0
    assert values["income_change_ratio"] is None


@pytest.mark.parametrize("link", ["entity", "document"])
def test_cross_window_identity_and_document_families_are_wholly_quarantined(link):
    bundle = make_scenarios()
    tables = bundle["tables"]
    if link == "entity":
        for table in ("filings", "evidence", "verification_attempts", "outcomes"):
            for row in tables[table]:
                if row["entity_id"] == "synthetic-e-3-0":
                    row["entity_id"] = "synthetic-e-2-0"
    else:
        docs = [row for row in tables["evidence"] if row["role"] == "wage_statement"]
        next(row for row in docs if row["claim_id"] == "synthetic-c-3-0")["base_family_id"] = docs[
            0
        ]["base_family_id"]
    features, _ = engineer(bundle)
    affected = [
        row for row in features if row["claim_id"] in ("synthetic-c-2-0", "synthetic-c-3-0")
    ]
    assert len(affected) == 2
    assert all(row["split"] == "quarantine" and row["quarantine_reason"] for row in affected)


def test_late_labels_are_excluded_from_partition_freeze_not_marked_legitimate():
    bundle = make_scenarios()
    for row in bundle["tables"]["outcomes"]:
        if row["claim_id"] == "synthetic-c-2-0":
            row["available_at"] = "2026-03-02T00:00:00.000000Z"
    label = engineer(bundle)[1][0]
    assert label["value"] is None
    assert label["label_status"] == "unavailable_at_partition_freeze"


def test_outside_horizon_has_explicit_quarantine_reason():
    bundle = make_scenarios()
    bundle["tables"]["filings"][0]["scoring_at"] = "2026-05-01T00:00:00.000000Z"
    row = engineer(bundle)[0][0]
    assert row["split"] == "quarantine"
    assert row["quarantine_reason"] == "outside_scoring_horizon"


@pytest.mark.parametrize(
    "corruption,error",
    [
        ("aggregate", "provenance"),
        ("duplicate", "constraint"),
        ("wrong_entity", "constraint"),
        ("float_money", "type"),
        ("nan_quality", "Nonfinite"),
        ("ambiguous", "Ambiguous"),
        ("foreign_label", "another filing"),
    ],
)
def test_invalid_provenance_relationships_and_types_fail_closed(corruption, error):
    bundle = make_scenarios()
    tables = bundle["tables"]
    if corruption == "aggregate":
        tables["evidence"][0]["source_id"] = "irs-al-profile"
    elif corruption == "duplicate":
        tables["filings"].append(copy.deepcopy(tables["filings"][0]))
    elif corruption == "wrong_entity":
        tables["evidence"][0]["entity_id"] = "synthetic-e-2-1"
    elif corruption == "float_money":
        tables["filings"][0]["wages_cents"] = 1.5
    elif corruption == "nan_quality":
        tables["evidence"][0]["capture_quality"] = float("nan")
    elif corruption == "ambiguous":
        doc = {**tables["evidence"][0], "evidence_id": "ambiguous-doc"}
        tables["evidence"].append(doc)
    else:
        tables["outcomes"][0]["evidence_id"] = tables["evidence"][2]["evidence_id"]
    with pytest.raises(ValueError, match=error):
        validate(bundle)


def test_wrong_aggregate_input_is_rejected_before_output(tmp_path):
    wrong = tmp_path / "not-admitted.json"
    wrong.write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        write_pilot(wrong, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_outputs_are_reproducible_checksummed_and_never_overwritten(tmp_path, monkeypatch):
    profile = tmp_path / "test-profile.json"
    payload = json.dumps({"input_sha256": pipeline.INPUT_SHA256}).encode()
    profile.write_bytes(payload)
    monkeypatch.setattr(pipeline, "PROFILE_SHA256", hashlib.sha256(payload).hexdigest())
    first, second = tmp_path / "first", tmp_path / "second"
    report = write_pilot(profile, first)
    write_pilot(profile, second)
    assert report["assessment_split_counts"] == {"train": 9, "validation": 9, "test": 11}
    assert report["test_only_scenario_families"] == ["unseen_template"]
    for path in first.iterdir():
        assert path.read_bytes() == (second / path.name).read_bytes()
    manifest = json.loads((first / "manifest.json").read_bytes())
    for name, checksum in manifest["sha256"].items():
        assert hashlib.sha256((first / name).read_bytes()).hexdigest() == checksum
    with pytest.raises(FileExistsError):
        write_pilot(profile, first)
