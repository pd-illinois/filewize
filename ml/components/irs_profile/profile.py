"""Pure-input profiling of admitted IRS aggregate cells, never individual claims."""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

KEY = ("STATE", "zipcode", "agi_stub")
FIELDS = ("N1", "A00100", "N00200", "A00200", "N11902", "A11902")
MARKERS = ("**", "*", "D", "X", "-")


def profile_file(path: Path, expected_sha256: str) -> dict:
    payload = path.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected_sha256:
        raise ValueError("Input checksum mismatch; no profile accepted")
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    names = reader.fieldnames or []
    if not set(KEY + FIELDS).issubset(names) or len(names) != len(set(names)):
        raise ValueError("Missing or duplicate required CSV columns")
    keys = set()
    states, bands, special, blanks = Counter(), Counter(), Counter(), Counter()
    zip_codes = set()
    markers = defaultdict(Counter)
    nonnumeric = defaultdict(Counter)
    totals = defaultdict(lambda: {field: Decimal(0) for field in FIELDS})
    total_cells, total_missing = Counter(), Counter()
    minimum, maximum = {}, {}
    rows = 0
    for row in reader:
        rows += 1
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"Malformed CSV row {rows}")
        key = tuple(row[name] for name in KEY)
        if key in keys:
            raise ValueError(f"Duplicate aggregate key on row {rows}")
        keys.add(key)
        state, zipcode, band = key
        if len(zipcode) != 5 or not zipcode.isascii() or not zipcode.isdigit():
            raise ValueError(f"Invalid ZIP identifier on row {rows}")
        if band not in {"1", "2", "3", "4", "5", "6"}:
            raise ValueError(f"Invalid AGI band on row {rows}")
        states[state] += 1
        bands[band] += 1
        zip_codes.add((state, zipcode))
        if zipcode in ("00000", "99999"):
            special[zipcode] += 1
        for field, raw in row.items():
            if not raw.strip():
                blanks[field] += 1
            elif raw.strip() in MARKERS:
                markers[field][raw.strip()] += 1
        if zipcode == "00000":
            total_cells[(state, band)] += 1
        for field in FIELDS:
            raw = row[field].strip()
            try:
                value = Decimal(raw)
            except ArithmeticError:
                nonnumeric[field][raw] += 1
                if zipcode == "00000":
                    total_missing[field] += 1
                continue
            if not value.is_finite():
                raise ValueError(f"Nonfinite {field} on row {rows}")
            minimum[field] = min(minimum.get(field, value), value)
            maximum[field] = max(maximum.get(field, value), value)
            if zipcode == "00000":
                totals[band][field] += value
    expected_cells = {(state, str(band)) for state in states for band in range(1, 7)}
    if not states or set(total_cells) != expected_cells or total_missing:
        raise ValueError("Incomplete state-total bands; totals must not be inferred")
    if any(count != 1 for count in total_cells.values()):
        raise ValueError("State-total bands must be unique")
    total_returns = sum(values["N1"] for values in totals.values())
    if total_returns <= 0:
        raise ValueError("Nonpositive published-return denominator")
    by_band = []
    for band, values in sorted(totals.items()):
        by_band.append(
            {
                "agi_stub": band,
                **{field: str(value) for field, value in values.items()},
                "share_of_published_return_count_pct": round(
                    float(values["N1"] / total_returns * 100), 4
                ),
            }
        )
    return {
        "profile_schema_version": "1",
        "input_sha256": actual,
        "retained_csv_prefix_sha256": actual,
        "retained_csv_prefix_bytes": len(payload),
        "unit_of_observation": "state / published ZIP-code grouping / AGI band",
        "money_unit": "thousands of USD, per IRS 2023 ZIP guide",
        "rows": rows,
        "columns": len(names),
        "column_names": names,
        "proposed_key": list(KEY),
        "duplicate_keys": 0,
        "state_or_dc_groups_in_pilot": len(states),
        "state_row_counts": dict(sorted(states.items())),
        "state_zip_groups_including_special_codes": len(zip_codes),
        "agi_band_row_counts": dict(sorted(bands.items())),
        "special_zip_row_counts": dict(special),
        "blank_cells_by_column": dict(blanks),
        "recognized_marker_cells_by_column": {k: dict(v) for k, v in markers.items()},
        "selected_nonnumeric_cells": {k: dict(v) for k, v in nonnumeric.items()},
        "selected_field_min": {k: str(v) for k, v in minimum.items()},
        "selected_field_max": {k: str(v) for k, v in maximum.items()},
        "state_total_rows_by_band": {
            str(band): sum(count for (_, b), count in total_cells.items() if b == str(band))
            for band in range(1, 7)
        },
        "published_returns_summed_over_state_totals": str(total_returns),
        "state_totals_by_agi_band": by_band,
        "limitations": [
            "Public aggregate cells, not individual filings, history or fraud labels.",
            "Bounded Alabama pilot, not a national or representative population audit.",
            "Only ZIP 00000 contributes to state totals; 99999 is an other grouping.",
            "Amounts are thousands USD; counts are rounded/disclosure-protected.",
            "No blank or explicit suppression marker was converted to numeric zero.",
            "A numeric zero need not represent an unsuppressed observed absence.",
            "Marginal aggregate tables do not identify individual joint distributions.",
        ],
    }


def write_profile(path: Path, expected_sha256: str, output: Path, environment: str) -> dict:
    result = profile_file(path, expected_sha256)
    content = (json.dumps(result, indent=2, sort_keys=True) + "\n").encode()
    profile_hash = hashlib.sha256(content).hexdigest()
    lineage = {
        "input_sha256": result["input_sha256"],
        "profile_sha256": profile_hash,
        "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "environment_asset_id": environment,
    }
    metrics = {
        key: result[key]
        for key in (
            "rows",
            "columns",
            "duplicate_keys",
            "state_zip_groups_including_special_codes",
            "published_returns_summed_over_state_totals",
        )
    }
    output.mkdir(parents=True, exist_ok=True)
    with (output / "profile.json").open("xb") as target:
        target.write(content)
    for name, value in (("lineage.json", lineage), ("metrics.json", metrics)):
        with (output / name).open("x", encoding="utf-8") as target:
            json.dump(value, target, indent=2, sort_keys=True)
            target.write("\n")
    return {**metrics, **lineage}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--environment", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            write_profile(args.input, args.expected_sha256, args.output, args.environment),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
