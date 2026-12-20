"""Bounded, read-only public XLSX inspection; never execute workbook formulas."""

import argparse
import csv
import hashlib
import io
import json
import posixpath
import re
import stat
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

MAX_BODY = 16 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_PARTS = 2048
MAX_CELLS = 3_000_000
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
DISCLOSURE_FORMAT = r'"** "#,##0;"** "\-#,##0;"**";@'
BANDS = (
    "Total",
    "$1 under $25,000",
    "$25,000 under $50,000",
    "$50,000 under $75,000",
    "$75,000 under $100,000",
    "$100,000 under $200,000",
    "$200,000 or more",
)


class CheckedXML:
    def __init__(self, stream):
        self.stream, self.tail = stream, b""

    def read(self, size=-1):
        block = self.stream.read(size)
        if b"\x00" in block:
            raise ValueError("Only ordinary non-NUL XLSX XML is admitted")
        probe = (self.tail + block).upper()
        if b"<!DOCTYPE" in probe or b"<!ENTITY" in probe:
            raise ValueError("DTD/entity declarations are not admitted")
        self.tail = probe[-16:]
        return block


def validate_xlsx(payload: bytes) -> dict:
    if not payload.startswith(b"PK\x03\x04") or not 0 < len(payload) <= MAX_BODY:
        raise ValueError("Expected bounded XLSX ZIP body")
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            parts = archive.infolist()
            names = [part.filename for part in parts]
            if not parts or len(parts) > MAX_PARTS or len(names) != len(set(names)):
                raise ValueError("Invalid/duplicate/excessive XLSX parts")
            expanded = sum(part.file_size for part in parts)
            if expanded > MAX_EXPANDED:
                raise ValueError("Workbook expansion exceeds limit")
            for part in parts:
                path = PurePosixPath(part.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in part.filename
                    or part.flag_bits & 1
                    or stat.S_ISLNK(part.external_attr >> 16)
                    or part.file_size > max(1, part.compress_size) * 500
                ):
                    raise ValueError("Unsafe XLSX part")
                if any(
                    token in part.filename.lower()
                    for token in ("vbaproject", "activex/", "embeddings/", "externallinks/")
                ):
                    raise ValueError("Active/embedded/external-workbook content is not admitted")
                with archive.open(part) as stream:
                    checked = (
                        CheckedXML(stream) if part.filename.endswith((".xml", ".rels")) else stream
                    )
                    while checked.read(65536):
                        pass
            required = {"[Content_Types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"}
            if not required.issubset(names):
                raise ValueError("Missing XLSX workbook parts")
            types = ET.fromstring(archive.read("[Content_Types].xml"))
            if not any(
                node.get("PartName") == "/xl/workbook.xml"
                and node.get("ContentType")
                == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
                for node in types
            ):
                raise ValueError("Expected non-macro XLSX workbook type")
    except (BadZipFile, ET.ParseError) as error:
        raise ValueError("Invalid XLSX container/XML") from error
    return {
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
        "parts": len(parts),
        "expanded_bytes": expanded,
    }


def column_index(reference):
    match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", reference or "")
    if not match:
        raise ValueError("Invalid cell reference")
    value = 0
    for char in match[1]:
        value = value * 26 + ord(char) - ord("A") + 1
    if value > 16384 or int(match[2]) > 1048576:
        raise ValueError("Cell reference exceeds Excel limits")
    return value


class Workbook:
    def __init__(self, path: Path, expected_sha256: str):
        if path.stat().st_size > MAX_BODY:
            raise ValueError("Workbook body exceeds limit")
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != expected_sha256:
            raise ValueError("Input checksum mismatch")
        self.manifest = validate_xlsx(payload)
        self.archive = ZipFile(io.BytesIO(payload))
        self.style_formats = []
        if "xl/styles.xml" in self.archive.namelist():
            styles = ET.fromstring(self.archive.read("xl/styles.xml"))
            formats = {
                node.get("numFmtId"): node.get("formatCode")
                for node in styles.findall(f"{NS}numFmts/{NS}numFmt")
            }
            self.style_formats = [
                formats.get(node.get("numFmtId")) for node in styles.findall(f"{NS}cellXfs/{NS}xf")
            ]
            if any(fmt and "**" in fmt and fmt != DISCLOSURE_FORMAT for fmt in self.style_formats):
                raise ValueError("Unreviewed disclosure number format")
        self.strings = []
        if "xl/sharedStrings.xml" in self.archive.namelist():
            with self.archive.open("xl/sharedStrings.xml") as stream:
                for _, node in ET.iterparse(CheckedXML(stream), events=("end",)):
                    if node.tag == f"{NS}si":
                        self.strings.append(
                            "".join(part.text or "" for part in node.iter(f"{NS}t"))
                        )
                        node.clear()
        workbook = ET.fromstring(self.archive.read("xl/workbook.xml"))
        relationships = ET.fromstring(self.archive.read("xl/_rels/workbook.xml.rels"))
        targets = {
            node.get("Id"): node.get("Target")
            for node in relationships
            if node.get("Type", "").endswith("/worksheet") and node.get("TargetMode") != "External"
        }
        self.sheets = []
        self.merges = {}
        for node in workbook.findall(f"{NS}sheets/{NS}sheet"):
            target = targets.get(node.get(f"{REL}id"))
            if not target:
                raise ValueError("Missing/internal worksheet relationship required")
            member = posixpath.normpath(
                target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            )
            if member not in self.archive.namelist() or not member.startswith("xl/worksheets/"):
                raise ValueError("Unsafe/missing worksheet target")
            self.sheets.append(
                {"name": node.get("name"), "part": member, "state": node.get("state", "visible")}
            )

    def close(self):
        self.archive.close()

    def rows(self, sheet):
        cells = 0
        previous_row = 0
        self.merges[sheet["part"]] = []
        with self.archive.open(sheet["part"]) as stream:
            for _, row in ET.iterparse(CheckedXML(stream), events=("end",)):
                if row.tag == f"{NS}mergeCell":
                    self.merges[sheet["part"]].append(row.get("ref"))
                if row.tag != f"{NS}row":
                    continue
                number = int(row.get("r", "0"))
                if not previous_row < number <= 1048576:
                    raise ValueError("Duplicate/out-of-order worksheet row")
                previous_row = number
                values, formulas, errors = {}, {}, {}
                for cell in row.findall(f"{NS}c"):
                    cells += 1
                    if cells > MAX_CELLS:
                        raise ValueError("Worksheet cell limit exceeded")
                    reference = cell.get("r")
                    index = column_index(reference)
                    if int(re.search(r"[0-9]+$", reference)[0]) != number or index in values:
                        raise ValueError("Duplicate/mismatched cell reference")
                    raw = cell.find(f"{NS}v")
                    value = raw.text if raw is not None else None
                    kind = cell.get("t")
                    if kind == "s":
                        if value is None or not value.isascii() or not value.isdecimal():
                            raise ValueError("Invalid shared-string index")
                        try:
                            value = self.strings[int(value)]
                        except IndexError:
                            raise ValueError("Shared-string index out of bounds") from None
                    elif kind == "inlineStr":
                        value = "".join(part.text or "" for part in cell.iter(f"{NS}t"))
                    elif kind == "e":
                        errors[index] = value
                    if self.style_formats:
                        style = int(cell.get("s", "0"))
                        if not 0 <= style < len(self.style_formats):
                            raise ValueError("Invalid cell style index")
                        if (
                            value is not None
                            and kind in (None, "n")
                            and self.style_formats[style] == DISCLOSURE_FORMAT
                        ):
                            value = "**" if Decimal(value) == 0 else f"** {value}"
                    formula = cell.find(f"{NS}f")
                    if formula is not None:
                        formulas[index] = {"formula": formula.text, "cached_value": value}
                    values[index] = value
                yield number, values, formulas, errors
                row.clear()

    def inspect(self):
        result = []
        for sheet in self.sheets:
            populated, stored, formulas, errors = 0, 0, 0, Counter()
            preview, tail = [], []
            last_row, max_column = 0, 0
            for number, values, formula, error in self.rows(sheet):
                last_row = number
                stored += len(values)
                formulas += len(formula)
                errors.update(str(value) for value in error.values())
                if values:
                    max_column = max(max_column, max(values))
                nonempty = {str(key): value for key, value in values.items() if value is not None}
                if nonempty:
                    populated += 1
                    record = {"row": number, "cells": nonempty}
                    if len(preview) < 12:
                        preview.append(record)
                    tail = (tail + [record])[-8:]
            result.append(
                {
                    **sheet,
                    "populated_rows": populated,
                    "last_stored_row": last_row,
                    "max_column": max_column,
                    "stored_cells": stored,
                    "formula_cells": formulas,
                    "formula_execution": "never; cached values only",
                    "error_cells": dict(errors),
                    "merged_ranges": self.merges[sheet["part"]],
                    "preview": preview,
                    "tail": tail,
                }
            )
        return {"container": self.manifest, "sheets": result}


def text(value):
    return " ".join((value or "").split())


def number(value):
    if value in (None, "**"):
        return value
    combined = value.startswith("** ")
    if combined:
        value = value[3:]
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"Unexpected published numeric token: {value!r}") from error
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise ValueError("Expected finite integer in this published count/thousands table")
    return f"** {int(parsed)}" if combined else int(parsed)


def measure_dictionary(headers, merges):
    if not {4, 5, 6}.issubset(headers):
        raise ValueError("Incomplete source measure headers")
    parent = dict(headers[4])
    for reference in merges:
        start, end = reference.split(":") if ":" in reference else (reference, reference)
        if re.search(r"[0-9]+$", start)[0] == "4":
            for col in range(column_index(start), column_index(end) + 1):
                parent[col] = parent.get(column_index(start))
    result = []
    for col in range(3, 166):
        main, sub = text(parent.get(col)), text(headers[5].get(col))
        if not main or headers[6].get(col) != f"-{col - 2}":
            raise ValueError("Changed/missing source item header")
        if sub.startswith("Amount") or main.startswith("Adjusted gross income"):
            unit = "USD_thousands"
        elif sub.startswith("Number") or main.startswith("Number"):
            unit = "individuals" if "Number of individuals" in main else "returns"
        else:
            raise ValueError(f"Unresolved measure unit at source column {col}")
        result.append(
            {
                "id": f"m{col - 2:03}",
                "source_column": col,
                "source_item": col - 2,
                "header": main,
                "subheader": sub or None,
                "unit": unit,
                "missing": "empty published cell, never imputed",
                "suppression": "'**'; disclosure-combined into adjacent class/totals; never zero",
                "disclosure_combined": "'** <number>'; includes adjacent withheld class; not "
                "a value attributable to this AGI class; excluded from numeric distributions/sums",
                "zero": "published zero at source precision, not proof of no underlying taxpayers",
            }
        )
    return result


def decode_table(book):
    if len(book.sheets) != 1 or book.sheets[0]["state"] != "visible":
        raise ValueError("Expected one visible IRS PA table")
    headers, records, notes = {}, [], []
    groups, keys = defaultdict(list), set()
    footer = False
    for source_row, cells, formulas, errors in book.rows(book.sheets[0]):
        if formulas or errors:
            raise ValueError("This source-specific profile requires literal, error-free values")
        if source_row <= 6:
            headers[source_row] = cells
            continue
        nonempty = {col: value for col, value in cells.items() if value is not None}
        if not nonempty:
            continue
        raw_zip = cells.get(1) or ""
        if not re.fullmatch(r"(?:0|[0-9]{5})", raw_zip):
            footer = True
            if any(col != 1 for col in nonempty):
                raise ValueError("Unexpected non-data/footer structure")
            notes.append({"source_row": source_row, "text": cells[1]})
            continue
        if footer or any(col > 165 for col in nonempty):
            raise ValueError("Changed data-table boundary/width")
        zip_group = raw_zip.zfill(5)
        ordinal = len(groups[zip_group])
        if ordinal >= len(BANDS):
            raise ValueError("Duplicate/extra ZIP class row")
        band = text(cells.get(2))
        expected = BANDS[ordinal]
        if band != expected and not (ordinal == 0 and not band and zip_group != "00000"):
            raise ValueError("Missing/out-of-order AGI class; blank accepted only at ZIP total")
        key = (zip_group, expected)
        if key in keys:
            raise ValueError("Duplicate source key")
        keys.add(key)
        record = {
            "source_row": source_row,
            "zip_group": zip_group,
            "geography_level": (
                "state" if zip_group == "00000" else "other" if zip_group == "99999" else "zip"
            ),
            "agi_band": expected,
            **{f"m{col - 2:03}": number(cells.get(col)) for col in range(3, 166)},
        }
        records.append(record)
        groups[zip_group].append(record)
    if (
        text(headers.get(1, {}).get(1)) != "PENNSYLVANIA"
        or "Tax Year 2023" not in text(headers.get(2, {}).get(1))
        or text(headers.get(3, {}).get(1)) != "[Money amounts are in thousands of dollars]"
        or "00000" not in groups
        or "99999" not in groups
        or not set(groups).difference({"00000", "99999"})
        or any(len(group) != 7 for group in groups.values())
        or not any("nearest ten" in note["text"] for note in notes)
        or not any("avoid disclosure" in note["text"] for note in notes)
    ):
        raise ValueError("Incomplete/changed source identity, grain or disclosure notes")
    dictionary = measure_dictionary(headers, book.merges[book.sheets[0]["part"]])
    return records, dictionary, notes


def numeric(value):
    return isinstance(value, int)


def distribution(values):
    values = sorted(values)
    if not values:
        return {"numeric": 0}

    def quantile(fraction):
        position = (len(values) - 1) * fraction
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        return values[lower] + (values[upper] - values[lower]) * (position - lower)

    q1, median, q3 = (quantile(q) for q in (0.25, 0.5, 0.75))
    iqr = q3 - q1
    return {
        "numeric": len(values),
        "min": values[0],
        "q1": q1,
        "median": median,
        "q3": q3,
        "max": values[-1],
        "outside_1_5_IQR": sum(
            value < q1 - 1.5 * iqr or value > q3 + 1.5 * iqr for value in values
        ),
        "interpretation": "Descriptive ZIP aggregate distribution; not individual anomaly/fraud",
    }


def reconcile(total, parts):
    if not numeric(total) or not all(numeric(value) for value in parts):
        return {"status": "incomplete_disclosure_or_blank", "delta": None}
    delta = total - sum(parts)
    return {"status": "exact" if delta == 0 else "different", "delta": delta}


def build_profile(records, dictionary, notes, container, merges):
    by_zip = defaultdict(list)
    quality = defaultdict(Counter)
    for record in records:
        by_zip[record["zip_group"]].append(record)
        grain = record["geography_level"] + (
            "_total" if record["agi_band"] == "Total" else "_agi_detail"
        )
        quality[grain]["rows"] += 1
        for field in dictionary:
            value = record[field["id"]]
            quality[grain]["measure_cells"] += 1
            status = (
                "blank"
                if value is None
                else "suppressed"
                if value == "**"
                else "disclosure_combined"
                if isinstance(value, str)
                else "numeric"
            )
            quality[grain][status] += 1
            if numeric(value):
                quality[grain]["zero"] += value == 0
                quality[grain]["negative"] += value < 0
    zip_totals = [
        row for row in records if row["geography_level"] == "zip" and row["agi_band"] == "Total"
    ]
    within, statewide = {}, {}
    for field in dictionary:
        name = field["id"]
        counts, examples = Counter(), []
        max_abs_delta = 0
        for zip_group, rows in by_zip.items():
            comparison = reconcile(rows[0][name], [row[name] for row in rows[1:]])
            counts[comparison["status"]] += 1
            if comparison["delta"] is not None:
                max_abs_delta = max(max_abs_delta, abs(comparison["delta"]))
            if comparison["status"] == "different":
                examples.append({"zip_group": zip_group, "delta": comparison["delta"]})
        within[name] = {
            **dict(counts),
            "max_abs_delta": max_abs_delta,
            "largest_differences": sorted(
                examples, key=lambda row: (-abs(row["delta"]), row["zip_group"])
            )[:5],
        }
        statewide[name] = reconcile(
            by_zip["00000"][0][name],
            [rows[0][name] for code, rows in by_zip.items() if code != "00000"],
        )
    selected = ("m001", "m017", "m020", "m021", "m160", "m161")
    return {
        "schema_version": "1",
        "source_id": "irs-pa-2023-zip",
        "container": container,
        "population": "Returns initially processed in calendar 2024, including earlier tax years; "
        "nominal tax year 2023; September 2026 source release footnote",
        "grain": "Published geography group x six AGI classes plus one overlapping all-AGI total",
        "key": ["zip_group", "agi_band"],
        "data_rows": len(records),
        "source_meaningful_columns": 165,
        "normalized_columns": len(dictionary) + 4,
        "measures": len(dictionary),
        "zip_groups_including_state_and_other": len(by_zip),
        "ordinary_zip_groups": len(zip_totals),
        "duplicate_keys": len(records) - len({(r["zip_group"], r["agi_band"]) for r in records}),
        "formula_cells": 0,
        "formula_execution": "none",
        "number_format_interpretation": {
            "recognized_disclosure_format": DISCLOSURE_FORMAT,
            "formatted_zero": "** = withheld, not numeric zero",
            "formatted_nonzero": "** <number> = combined adjacent-class value; not separately "
            "attributable to the nominal AGI class",
            "unmarked_zero": "Published zero at source precision; never used to impute suppression",
            "raw_cells": "Preserved in immutable source XLSX; normalized values retain ** markers",
        },
        "merged_ranges": merges,
        "quality_by_grain": {key: dict(value) for key, value in sorted(quality.items())},
        "ordinary_zip_all_AGI_distributions": {
            field["id"]: {
                "header": field["header"],
                "subheader": field["subheader"],
                "unit": field["unit"],
                **distribution(
                    [row[field["id"]] for row in zip_totals if numeric(row[field["id"]])]
                ),
                "suppressed": sum(row[field["id"]] == "**" for row in zip_totals),
                "disclosure_combined": sum(
                    isinstance(row[field["id"]], str) and row[field["id"]].startswith("** ")
                    for row in zip_totals
                ),
                "blank": sum(row[field["id"]] is None for row in zip_totals),
            }
            for field in dictionary
        },
        "reconciliation": {
            "delta_definition": "Published total minus sum of published detail, in source units",
            "caution": "Rounding differences are retained, not repaired. Disclosure-combined "
            "adjacent classes are not exact unsuppressed populations. Incomplete means no sum.",
            "within_geography_total_vs_six_bands": within,
            "state_total_vs_all_geography_totals_including_other": statewide,
        },
        "state_rows": [
            {key: row[key] for key in ("source_row", "zip_group", "agi_band", *selected)}
            for row in by_zip["00000"]
        ],
        "public_zip_preview": [
            {key: row[key] for key in ("source_row", "zip_group", "agi_band", *selected)}
            for row in records
            if row["zip_group"] in {zip_totals[0]["zip_group"], "18042"}
        ],
        "largest_return_count_zip_totals": [
            {key: row[key] for key in ("zip_group", *selected)}
            for row in sorted(zip_totals, key=lambda row: (-row["m001"], row["zip_group"]))[:10]
        ],
        "notes": notes,
        "training_model_selection_AutoML": "deferred; no training table or individual fraud labels",
        "application_sample": "excluded; no case data included in this profiler",
    }


def write_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as target:
        json.dump(value, target, indent=2, sort_keys=True, ensure_ascii=True)
        target.write("\n")


def profile_workbook(input_path, expected_sha256, output):
    names = ("normalized.csv", "dictionary.json", "profile.json", "lineage.json")
    if any((output / name).exists() for name in names):
        raise FileExistsError("Never overwrite an existing EDA result")
    book = Workbook(input_path, expected_sha256)
    try:
        records, dictionary, notes = decode_table(book)
        profile = build_profile(
            records, dictionary, notes, book.manifest, book.merges[book.sheets[0]["part"]]
        )
    finally:
        book.close()
    output.mkdir(parents=True, exist_ok=True)
    with (output / "normalized.csv").open("x", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=list(records[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
    write_json(output / "dictionary.json", dictionary)
    write_json(output / "profile.json", profile)
    lineage = {
        "schema_version": "1",
        "source_sha256": expected_sha256,
        "profiler_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "python_dependencies": "standard library only; no installation or formula execution",
        "outputs": {
            name: {
                "sha256": hashlib.sha256((output / name).read_bytes()).hexdigest(),
                "bytes": (output / name).stat().st_size,
            }
            for name in names[:-1]
        },
    }
    write_json(output / "lineage.json", lineage)
    return {"data_rows": len(records), **lineage}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(profile_workbook(args.input, args.expected_sha256, args.output), indent=2))


if __name__ == "__main__":
    main()
