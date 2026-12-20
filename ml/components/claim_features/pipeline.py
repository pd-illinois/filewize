"""Local, generated-scenario engineering; never training or observed fraud labels."""

import argparse
import hashlib
import json
import math
import platform
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

PROFILE_SHA256 = "90c811ba5b647754153de12c190566c4d43502f4a45974645ec61b6fe5fcd605"
INPUT_SHA256 = "c7f4bf72da8a1c3b0cfc1494b9923aa1cac224f3ffa1a80be447673a50b5e695"
GENERATED = "authored-scenarios-v1"
TABLES = (
    "sources",
    "entities",
    "filings",
    "evidence",
    "session_events",
    "history",
    "verification_attempts",
    "outcomes",
)
WINDOWS = (
    ("train", "2026-02-01", "2026-03-01"),
    ("validation", "2026-03-01", "2026-04-01"),
    ("test", "2026-04-01", "2026-05-01"),
)
FAMILIES = (
    "first_time",
    "household_device",
    "preparer",
    "amendment",
    "income_change",
    "capture_failure",
    "provider_outage",
    "identity_attack",
)
FEATURES = {
    "wages_cents": ("USD cents", "Current filing W-2 wages", "required"),
    "withholding_cents": ("USD cents", "Current filing withholding", "required"),
    "requested_refund_cents": ("USD cents", "Requested amount, not entitlement", "required"),
    "refund_to_withholding_ratio": ("ratio", "Requested refund / withholding", "null if zero"),
    "filing_version": ("count", "Current immutable revision number", "required"),
    "telemetry_complete": ("boolean", "Complete generated event universe", "false if incomplete"),
    "prior_filings_24h": ("count", "Same-entity filing events in prior24h", "null if incomplete"),
    "prior_device_entities_24h": (
        "count",
        "Distinct OTHER entities using device in prior24h",
        "null if incomplete/no device",
    ),
    "device_seen_before": ("boolean", "Any prior24h device event", "null if incomplete/no device"),
    "history_available": ("boolean", "Prior wages observed before filing, known by score", "false"),
    "prior_wages_cents": ("USD cents", "Most recent eligible prior wages", "null if unknown"),
    "income_change_ratio": ("ratio", "Absolute wage delta / prior wages", "null if unknown/zero"),
    "w2_available": (
        "boolean",
        "Eligible wage evidence exists at score",
        "false, not proof missing",
    ),
    "w2_form_year_mismatch": (
        "boolean",
        "Any eligible wage document year differs from filing tax year",
        "null if absent",
    ),
    "w2_wage_gap_cents": (
        "USD cents",
        "Declared minus sum of latest eligible W-2 family wages",
        "null if unextracted",
    ),
    "identity_capture_quality": (
        "score0..1",
        "Minimum known latest eligible ID-family quality",
        "null if absent/unknown",
    ),
}


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or stamp(parsed) != value:
        raise ValueError("Timestamps must be canonical UTC with six fractional digits")
    return parsed


def encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def assessment_id(filing):
    return f"{filing['claim_id']}:{filing['version']}"


def make_scenarios():
    tables = {name: [] for name in TABLES}
    tables["sources"] = [
        {
            "source_id": GENERATED,
            "kind": "generated_scenario",
            "admission": "admitted",
            "release": "coverage-spec-v1",
            "reference": "pipeline.py; author intent, not observations",
        },
        {
            "source_id": "irs-al-profile",
            "kind": "published_aggregate",
            "admission": "admitted",
            "release": "IRS2023-AL",
            "reference": f"sha256:{PROFILE_SHA256}",
        },
    ]

    def add(table, **values):
        tables[table].append({"source_id": GENERATED, **values})

    for month in (2, 3, 4):
        families = FAMILIES + (("unseen_template", "unseen_template") if month == 4 else ())
        for index, family in enumerate(families):
            entity, claim = f"synthetic-e-{month}-{index}", f"synthetic-c-{month}-{index}"
            add("entities", entity_id=entity)
            device = f"synthetic-d-{month}-{index}"
            start = datetime(2026, month, 10, 12, tzinfo=UTC)
            wages = 10_000_000 if family == "income_change" else 5_000_000
            revisions = (1, 2) if family == "amendment" else (1,)
            for version in revisions:
                submitted = start + timedelta(hours=version - 1)
                score = submitted + timedelta(minutes=10)
                add(
                    "filings",
                    claim_id=claim,
                    version=version,
                    entity_id=entity,
                    tax_year=2025,
                    submitted_at=stamp(submitted),
                    available_at=stamp(submitted),
                    scoring_at=stamp(score),
                    wages_cents=wages,
                    withholding_cents=800_000,
                    requested_refund_cents=900_000 if family == "income_change" else 100_000,
                    device_id=device,
                    telemetry_coverage="complete",
                    scenario_family=family,
                    hard_negative=int(family not in ("identity_attack", "provider_outage")),
                )
                for role in ("wage_statement", "identity_document"):
                    evidence_id = f"{claim}-{version}-{role}"
                    add(
                        "evidence",
                        evidence_id=evidence_id,
                        claim_id=claim,
                        version=version,
                        entity_id=entity,
                        base_family_id=f"{entity}-{role}",
                        role=role,
                        template_id="generated-B" if family == "unseen_template" else "generated-A",
                        form_year=2025,
                        occurred_at=stamp(submitted),
                        available_at=stamp(submitted + timedelta(minutes=1)),
                        extracted_wages_cents=wages
                        if role == "wage_statement" and family != "capture_failure"
                        else None,
                        capture_quality=0.15 if family == "capture_failure" else 0.9,
                    )
                    add(
                        "outcomes",
                        outcome_id=f"{evidence_id}-label",
                        claim_id=claim,
                        version=version,
                        entity_id=entity,
                        target_type="document_alteration",
                        evidence_id=evidence_id,
                        value="unaltered",
                        label_basis="scenario_author_intent",
                        occurred_at=stamp(score),
                        available_at=stamp(score + timedelta(days=7)),
                    )
                verdict = "fraud" if family == "identity_attack" else "legitimate"
                if family == "provider_outage":
                    verdict = "unknown"
                for target, value in (
                    ("tax_identity_fraud", verdict),
                    ("identity_ownership", "unknown"),
                ):
                    add(
                        "outcomes",
                        outcome_id=f"{claim}-{version}-{target}",
                        claim_id=claim,
                        version=version,
                        entity_id=entity,
                        target_type=target,
                        evidence_id=None,
                        value=value,
                        label_basis="scenario_author_intent",
                        occurred_at=stamp(score),
                        available_at=stamp(score + timedelta(days=7)),
                    )
                outcome = {"capture_failure": "failed", "provider_outage": "unavailable"}.get(
                    family, "passed"
                )
                add(
                    "verification_attempts",
                    attempt_id=f"{claim}-{version}-attempt",
                    claim_id=claim,
                    version=version,
                    entity_id=entity,
                    provider_session_id=f"synthetic-session-{claim}-{version}",
                    method="simulated_check",
                    assurance="not_assessed",
                    outcome=outcome,
                    occurred_at=stamp(score + timedelta(hours=1)),
                    available_at=stamp(score + timedelta(hours=2)),
                )
                add(
                    "session_events",
                    event_id=f"{claim}-{version}-event",
                    entity_id=entity,
                    device_id=device,
                    event_type="filing_submitted",
                    occurred_at=stamp(submitted),
                    available_at=stamp(submitted),
                )
            if family in ("household_device", "preparer"):
                helper = f"{entity}-helper"
                add("entities", entity_id=helper)
                add(
                    "session_events",
                    event_id=f"{claim}-shared",
                    entity_id=helper,
                    device_id=device,
                    event_type="session_started",
                    occurred_at=stamp(start - timedelta(hours=1)),
                    available_at=stamp(start - timedelta(minutes=59)),
                )
            if family == "income_change":
                add(
                    "history",
                    history_id=f"{entity}-prior",
                    entity_id=entity,
                    occurred_at=stamp(start - timedelta(days=365)),
                    available_at=stamp(start - timedelta(days=364)),
                    wages_cents=5_000_000,
                )
    return {"schema_version": "1", "tables": tables}


def validate(bundle):
    if set(bundle) != {"schema_version", "tables"} or bundle["schema_version"] != "1":
        raise ValueError("Unsupported canonical envelope")
    tables = bundle["tables"]
    if set(tables) != set(TABLES):
        raise ValueError("Canonical tables must be complete")
    if not tables["filings"]:
        raise ValueError("No filing assessments")
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(Path(__file__).with_name("schema.sql").read_text())
        for table in TABLES:
            info = list(connection.execute(f"PRAGMA table_info({table})"))
            columns = [row[1] for row in info]
            for row in tables[table]:
                if set(row) != set(columns):
                    raise ValueError(f"Unexpected/missing canonical columns: {table}")
                for _, field, sql_type, required, _, primary_key in info:
                    value = row[field]
                    if value is None:
                        if required or primary_key:
                            raise ValueError(f"Required canonical field: {table}.{field}")
                        continue
                    allowed = {"TEXT": (str,), "INTEGER": (int,), "REAL": (int, float)}[sql_type]
                    if type(value) not in allowed:
                        raise ValueError(f"Incorrect canonical type: {table}.{field}")
                    if field.endswith("_at"):
                        parse_stamp(value)
                    if isinstance(value, float) and not math.isfinite(value):
                        raise ValueError("Nonfinite canonical observation")
                try:
                    connection.execute(
                        f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                        [row[name] for name in columns],
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"Canonical constraint failed: {table}: {exc}") from exc
    sources = {row["source_id"]: row for row in tables["sources"]}
    for table in TABLES[1:]:
        for row in tables[table]:
            source = sources[row["source_id"]]
            if source["kind"] != "generated_scenario" or source["admission"] != "admitted":
                raise ValueError("Only admitted generated case provenance is supported")
    claims, observed_labels = defaultdict(list), set()
    evidence = {row["evidence_id"]: row for row in tables["evidence"]}
    observations = set()
    for row in evidence.values():
        key = tuple(
            row[name]
            for name in ("claim_id", "version", "base_family_id", "occurred_at", "available_at")
        )
        if key in observations:
            raise ValueError("Ambiguous same-time document-family observations")
        observations.add(key)
    for row in tables["filings"]:
        claims[row["claim_id"]].append(row)
    for rows in claims.values():
        rows.sort(key=lambda row: row["version"])
        if len({row["entity_id"] for row in rows}) != 1:
            raise ValueError("Claim revisions cannot change entity")
        if [row["version"] for row in rows] != list(range(1, len(rows) + 1)):
            raise ValueError("Claim revisions must be contiguous")
        if any(
            a["submitted_at"] >= b["submitted_at"] for a, b in zip(rows, rows[1:], strict=False)
        ):
            raise ValueError("Claim revision submission times must increase")
    for row in tables["outcomes"]:
        key = (row["claim_id"], row["version"], row["target_type"], row["evidence_id"])
        if key in observed_labels:
            raise ValueError("Duplicate typed outcome")
        observed_labels.add(key)
        if row["evidence_id"] is not None:
            doc = evidence[row["evidence_id"]]
            if (doc["claim_id"], doc["version"]) != (row["claim_id"], row["version"]):
                raise ValueError("Document outcome belongs to another filing")


def partition(scoring_at):
    for name, start, end in WINDOWS:
        if f"{start}T00:00:00.000000Z" <= scoring_at < f"{end}T00:00:00.000000Z":
            return name
    return "outside_horizon"


def split_components(tables):
    parent = {}

    def root(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            key = parent[key]
        return key

    for row in tables["evidence"]:
        a, b = root(f"entity:{row['entity_id']}"), root(f"family:{row['base_family_id']}")
        parent[b] = a
    windows = defaultdict(set)
    for row in tables["filings"]:
        windows[root(f"entity:{row['entity_id']}")].add(partition(row["scoring_at"]))
    result = {}
    for row in tables["filings"]:
        cohort = windows[root(f"entity:{row['entity_id']}")]
        quarantined = len(cohort) != 1 or "outside_horizon" in cohort
        result[assessment_id(row)] = (
            "quarantine" if quarantined else next(iter(cohort)),
            (
                "outside_scoring_horizon"
                if "outside_horizon" in cohort
                else "identity_or_document_family_crosses_windows"
            )
            if quarantined
            else None,
        )
    return result


def engineer(bundle):
    validate(bundle)
    tables = bundle["tables"]
    splits = split_components(tables)
    features, labels = [], []
    for filing in tables["filings"]:
        submitted, score = filing["submitted_at"], filing["scoring_at"]
        lower = stamp(parse_stamp(submitted) - timedelta(hours=24))
        events = [
            row
            for row in tables["session_events"]
            if lower <= row["occurred_at"] < submitted and row["available_at"] < submitted
        ]
        same_device = [row for row in events if row["device_id"] == filing["device_id"]]
        complete = filing["telemetry_coverage"] == "complete"
        histories = [
            row
            for row in tables["history"]
            if row["entity_id"] == filing["entity_id"]
            and row["occurred_at"] < submitted
            and row["available_at"] <= score
        ]
        prior = max(histories, key=lambda row: row["occurred_at"]) if histories else None
        documents = {}
        for row in sorted(
            tables["evidence"], key=lambda row: (row["occurred_at"], row["available_at"])
        ):
            if (row["claim_id"], row["version"]) == (filing["claim_id"], filing["version"]):
                if row["occurred_at"] <= score and row["available_at"] <= score:
                    documents[row["base_family_id"]] = row
        wage_docs = [row for row in documents.values() if row["role"] == "wage_statement"]
        wages = [row["extracted_wages_cents"] for row in wage_docs]
        year_mismatch = any(row["form_year"] != filing["tax_year"] for row in wage_docs)
        qualities = [
            row["capture_quality"]
            for row in documents.values()
            if row["role"] == "identity_document"
        ]
        values = {
            "wages_cents": filing["wages_cents"],
            "withholding_cents": filing["withholding_cents"],
            "requested_refund_cents": filing["requested_refund_cents"],
            "refund_to_withholding_ratio": (
                filing["requested_refund_cents"] / filing["withholding_cents"]
                if filing["withholding_cents"]
                else None
            ),
            "filing_version": filing["version"],
            "telemetry_complete": complete,
            "prior_filings_24h": sum(
                row["entity_id"] == filing["entity_id"] and row["event_type"] == "filing_submitted"
                for row in events
            )
            if complete
            else None,
            "prior_device_entities_24h": len(
                {row["entity_id"] for row in same_device if row["entity_id"] != filing["entity_id"]}
            )
            if complete and filing["device_id"] is not None
            else None,
            "device_seen_before": bool(same_device) if complete and filing["device_id"] else None,
            "history_available": prior is not None,
            "prior_wages_cents": prior["wages_cents"] if prior else None,
            "income_change_ratio": (
                abs(filing["wages_cents"] - prior["wages_cents"]) / prior["wages_cents"]
                if prior and prior["wages_cents"]
                else None
            ),
            "w2_available": bool(wages),
            "w2_form_year_mismatch": year_mismatch if wage_docs else None,
            "w2_wage_gap_cents": filing["wages_cents"] - sum(wages)
            if wages and not year_mismatch and all(value is not None for value in wages)
            else None,
            "identity_capture_quality": min(qualities)
            if qualities and all(value is not None for value in qualities)
            else None,
        }
        split, reason = splits[assessment_id(filing)]
        features.append(
            {
                "assessment_id": assessment_id(filing),
                "claim_id": filing["claim_id"],
                "version": filing["version"],
                "entity_id": filing["entity_id"],
                "scoring_at": score,
                "split": split,
                "quarantine_reason": reason,
                "values": values,
            }
        )
        outcomes = [
            row
            for row in tables["outcomes"]
            if (row["claim_id"], row["version"], row["target_type"])
            == (filing["claim_id"], filing["version"], "tax_identity_fraud")
        ]
        freeze = next(
            (f"{end}T00:00:00.000000Z" for name, _, end in WINDOWS if name == split), None
        )
        label = outcomes[0] if outcomes else None
        eligible = label is not None and freeze is not None and label["available_at"] < freeze
        labels.append(
            {
                "assessment_id": assessment_id(filing),
                "target_type": "tax_identity_fraud",
                "value": label["value"] if eligible else None,
                "label_status": "scenario_only" if eligible else "unavailable_at_partition_freeze",
                "label_available_at": label["available_at"] if label else None,
                "partition_label_freeze": freeze,
                "source_kind": "generated_scenario",
            }
        )
    return features, labels


def write_pilot(aggregate_profile, output, canonical_input=None):
    payload = aggregate_profile.read_bytes()
    if hashlib.sha256(payload).hexdigest() != PROFILE_SHA256:
        raise ValueError("Admitted aggregate profile checksum mismatch")
    profile = json.loads(payload)
    if profile["input_sha256"] != INPUT_SHA256:
        raise ValueError("Unexpected aggregate source lineage")
    bundle = json.loads(canonical_input.read_text()) if canonical_input else make_scenarios()
    features, labels = engineer(bundle)
    profiles = {}
    for name in FEATURES:
        known = [row["values"][name] for row in features if row["values"][name] is not None]
        profiles[name] = {
            "known": len(known),
            "missing": len(features) - len(known),
            "min": min(known) if known else None,
            "max": max(known) if known else None,
            "distinct": len(set(known)),
        }
    report = {
        "scenario_spec": "coverage-spec-v1",
        "observed_claim_outcomes": 0,
        "rows_by_table": {name: len(rows) for name, rows in bundle["tables"].items()},
        "assessment_split_counts": dict(Counter(row["split"] for row in features)),
        "assessed_subject_split_counts": {
            split: len({row["entity_id"] for row in features if row["split"] == split})
            for split in ("train", "validation", "test", "quarantine")
        },
        "feature_profiles": profiles,
        "scenario_label_counts_not_population_prevalence": dict(
            Counter(row["value"] if row["value"] is not None else "unavailable" for row in labels)
        ),
        "missing_values": {
            name: sum(row["values"][name] is None for row in features) for name in FEATURES
        },
        "hard_negative_assessments": sum(
            row["hard_negative"] for row in bundle["tables"]["filings"]
        ),
        "test_only_scenario_families": sorted(
            {
                row["scenario_family"]
                for row in bundle["tables"]["filings"]
                if partition(row["scoring_at"]) == "test"
            }
            - {
                row["scenario_family"]
                for row in bundle["tables"]["filings"]
                if partition(row["scoring_at"]) in ("train", "validation")
            }
        ),
        "limitations": [
            "Generated coverage cells, not population samples or adjudicated fraud outcomes.",
            "IRS aggregates are context only; no case joins or sampled joint distributions.",
            "No document images, measured OCR, observed devices, ownership or online proofing.",
            "Initial features exclude labels, verification, release and linkage metadata.",
            "Author targets cannot establish real accuracy, calibration or fraud prevalence.",
            "No training, cloud execution or operational hold release performed.",
        ],
    }
    dictionary = [
        {
            "name": name,
            "unit": unit,
            "formula": formula,
            "missingness": missing,
            "stage": "initial",
            "coverage": "derived_from_generated_scenarios",
            "lookback_hours": 24
            if name in ("prior_filings_24h", "prior_device_entities_24h", "device_seen_before")
            else None,
            "availability_rule": (
                "event and availability strictly before submitted_at"
                if name in ("prior_filings_24h", "prior_device_entities_24h", "device_seen_before")
                else "observed by scoring_at; history event before submitted_at"
            ),
        }
        for name, (unit, formula, missing) in FEATURES.items()
    ]
    files = {
        "canonical.json": encoded(bundle),
        "report.json": encoded(report),
        "feature-dictionary.json": encoded(dictionary),
        "features.jsonl": b"".join(
            (json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode() for row in features
        ),
        "labels.jsonl": b"".join(
            (json.dumps(row, sort_keys=True, allow_nan=False) + "\n").encode() for row in labels
        ),
    }
    manifest = {
        "schema_version": "1",
        "scenario_spec": "coverage-spec-v1",
        "aggregate_profile_sha256": PROFILE_SHA256,
        "aggregate_source_sha256": INPUT_SHA256,
        "aggregate_usage": "descriptive_context_only_not_features_or_case_rows",
        "pipeline_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "runtime": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "schema_sha256": hashlib.sha256(
            Path(__file__).with_name("schema.sql").read_bytes()
        ).hexdigest(),
        "partition_windows": WINDOWS,
        "sha256": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
    }
    output.mkdir(parents=True, exist_ok=False)
    for name, content in {**files, "manifest.json": encoded(manifest)}.items():
        with (output / name).open("xb") as target:
            target.write(content)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aggregate-profile", type=Path, required=True)
    parser.add_argument("--canonical-input", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(write_pilot(args.aggregate_profile, args.output, args.canonical_input)))


if __name__ == "__main__":
    main()
