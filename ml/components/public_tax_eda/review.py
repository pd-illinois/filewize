"""Render the existing public-data EDA as one offline page; no external assets."""

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from html import escape
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def table(headers, rows):
    return (
        "<div class='scroll'><table><thead><tr>"
        + "".join(f"<th>{escape(str(value))}</th>" for value in headers)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
            for row in rows
        )
        + "</tbody></table></div>"
    )


def bars(title, labels, values, unit):
    maximum = max(values)
    height = 50 + len(values) * 44
    content = []
    for index, (label, value) in enumerate(zip(labels, values, strict=True)):
        y = 12 + index * 44
        width = 460 * value / maximum if maximum else 0
        content.append(
            f"<text x='5' y='{y + 19}'>{escape(label)}</text>"
            f"<rect x='245' y='{y}' width='{width:.3f}' height='27' fill='#0969da'/>"
            f"<text x='{255 + width:.3f}' y='{y + 19}'>{value:,}</text>"
        )
    return (
        f"<figure><figcaption>{escape(title)}</figcaption>"
        f"<svg viewBox='0 0 840 {height}' role='img' aria-label='{escape(title, quote=True)}'>"
        + "".join(content)
        + f"<text x='245' y='{height - 5}'>{escape(unit)}</text></svg></figure>"
    )


def render(root):
    profile = load(root / "local-profile-v2" / "profile.json")
    lineage = load(root / "local-profile-v2" / "lineage.json")
    acquisition = load(root / "acquisition.json")
    dictionary = load(root / "local-profile-v2" / "dictionary.json")
    if not lineage["source_sha256"] == acquisition["sha256"] == profile["container"]["sha256"]:
        raise ValueError("Report input/lineage mismatch")
    sources = load(root / "source-register.json")
    compatibility = load(root / "compatibility.json")
    cloud_path = root / "aml-verification.json"
    cloud = load(cloud_path) if cloud_path.exists() else {"verified": False}
    studio_link = ""
    if cloud.get("verified") is True:
        submission = load(root / "aml-submission.json")
        jobs = [
            item for item in submission["operations"] if item["kind"] == "single_job_submission"
        ]
        if len(jobs) != 1:
            raise ValueError("Expected exactly one submitted profiling run")
        url = jobs[0]["result"]["services"]["Studio"]["endpoint"]
        if not url.startswith("https://ml.azure.com/runs/"):
            raise ValueError("Unexpected returned Studio URL")
        studio_link = (
            f"<p><a href='{escape(url, quote=True)}'>"
            "Open the completed profiling run in Azure ML Studio</a> "
            "(existing authorized sign-in required).</p>"
        )
    quality = profile["quality_by_grain"]
    total_cells = sum(row["measure_cells"] for row in quality.values())
    withheld = sum(row.get("suppressed", 0) for row in quality.values())
    zeros = sum(row.get("zero", 0) for row in quality.values())
    negative = sum(row.get("negative", 0) for row in quality.values())
    numeric = sum(row.get("numeric", 0) for row in quality.values())
    within = profile["reconciliation"]["within_geography_total_vs_six_bands"]
    recon = {
        key: sum(row.get(key, 0) for row in within.values())
        for key in ("exact", "different", "incomplete_disclosure_or_blank")
    }
    state = profile["state_rows"][0]
    ratio = state["m161"] * 1000 / state["m160"]
    return_distribution = profile["ordinary_zip_all_AGI_distributions"]["m001"]
    bounds = (0, 1000, 2500, 5000, 10000, 20000, float("inf"))
    histogram = [0] * (len(bounds) - 1)
    detail_quality = defaultdict(Counter)
    with (root / "local-profile-v2" / "normalized.csv").open(
        encoding="utf-8", newline=""
    ) as source:
        for row in csv.DictReader(source):
            if row["geography_level"] == "zip" and row["agi_band"] != "Total":
                for field in dictionary:
                    value = row[field["id"]]
                    status = (
                        "blank"
                        if value == ""
                        else "withheld"
                        if value == "**"
                        else "combined"
                        if value.startswith("** ")
                        else "numeric"
                    )
                    detail_quality[field["id"]][status] += 1
                    if status == "numeric":
                        detail_quality[field["id"]]["published_zero"] += int(value) == 0
                        detail_quality[field["id"]]["negative"] += int(value) < 0
            if row["geography_level"] != "zip" or row["agi_band"] != "Total":
                continue
            value = int(row["m001"])
            for index in range(len(histogram)):
                if bounds[index] <= value < bounds[index + 1]:
                    histogram[index] += 1
                    break
    histogram_labels = (
        "Under 1,000",
        "1,000-2,499",
        "2,500-4,999",
        "5,000-9,999",
        "10,000-19,999",
        "20,000 or more",
    )
    assert sum(histogram) == profile["ordinary_zip_groups"]
    field_quality = [
        {
            **{key: field[key] for key in ("id", "header", "subheader", "unit")},
            **{
                key: detail_quality[field["id"]][key]
                for key in (
                    "numeric",
                    "withheld",
                    "combined",
                    "blank",
                    "published_zero",
                    "negative",
                )
            },
        }
        for field in dictionary
    ]
    summary = {
        "source_sha256": acquisition["sha256"],
        "profiler_sha256": lineage["profiler_sha256"],
        "data_rows": profile["data_rows"],
        "ordinary_zip_groups": profile["ordinary_zip_groups"],
        "measure_cells": total_cells,
        "withheld": withheld,
        "published_zero": zeros,
        "negative_numeric": negative,
        "numeric": numeric,
        "withheld_percent": round(withheld / total_cells * 100, 4),
        "reconciliation": recon,
        "ZIP_total_return_count_histogram": dict(zip(histogram_labels, histogram, strict=True)),
        "ordinary_ZIP_AGI_detail_field_quality": field_quality,
        "state_federal_refund_aggregate_ratio_USD_per_refunded_return": round(ratio, 4),
        "individual_fraud_probability_or_percentile": None,
        "cloud": cloud,
        "model_or_AutoML_selected_or_trained": False,
    }
    preview = profile["state_rows"] + [
        row for row in profile["public_zip_preview"] if row["zip_group"] == "18042"
    ]
    source_rows = [
        (
            row["source_id"],
            row["admission"].replace("_", " "),
            row.get("limitation", row.get("rights_evidence", "")),
        )
        for row in sources["sources"]
    ]
    state_reconciliation = profile["reconciliation"][
        "state_total_vs_all_geography_totals_including_other"
    ]["m001"]
    zip_return_sum = state["m001"] - state_reconciliation["delta"]
    group_count = profile["zip_groups_including_state_and_other"]
    cloud_text = (
        "COMPLETED: the single AML run reproduced normalized.csv, dictionary.json, "
        "profile.json and lineage.json byte-for-byte, verified full source/profiler hashes "
        "and observed current/target compute nodes 0."
        if cloud.get("verified") is True
        else "Cloud reproduction is not yet verified; consult the execution witness, "
        "not submission status."
    )
    unit_columns = [
        "ZIP grouping",
        "AGI class",
        "Returns",
        "AGI ($000)",
        "Wage returns",
        "Wages ($000)",
        "Refunded returns",
        "Federal refunded ($000)",
    ]
    content = [
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='Content-Security-Policy' "
        "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
        "base-uri 'none'; form-action 'none'\">"
        "<title>Filewize | Actual Pennsylvania public-data EDA</title>"
        "<style>body{font:16px/1.55 system-ui,Arial,sans-serif;color:#1f2328;background:#fff;"
        "max-width:1120px;margin:40px auto;padding:0 22px}h1{line-height:1.15;font-size:36px}"
        "h2{margin-top:42px;border-bottom:1px solid #d0d7de;padding-bottom:8px}"
        ".notice{padding:18px;background:#ddf4ff;border-left:5px solid #0969da}"
        ".warning{padding:18px;background:#fff8c5;border-left:5px solid #9a6700}"
        ".scroll{overflow:auto}table{border-collapse:collapse;width:100%;font-size:14px}"
        "th,td{text-align:left;padding:9px;border-bottom:1px solid #d0d7de;vertical-align:top}"
        "th{background:#f6f8fa}figure{padding:20px;margin:24px 0;background:#f6f8fa}"
        "figcaption{font-weight:650;margin-bottom:12px}svg{width:100%;height:auto}"
        "svg text{font:14px Arial,sans-serif;fill:#1f2328}code{overflow-wrap:anywhere}"
        "a{color:#0969da}small{color:#59636e}.metrics{font-size:22px;font-weight:650}</style>"
        "<h1>Actual Pennsylvania public-data EDA</h1>"
        "<p>Official IRS workbook, nominal tax year 2023. Reviewed November 18, 2026.</p>"
        "<div class='notice'><b>Data first. No model selected or trained.</b> "
        "This is descriptive federal tax-return aggregate context, not a personal-fraud dataset. "
        "John's existing uploaded sample remains application-test-only, outside these "
        "public tables; no additional claims, labels, histories or sample document packs "
        "were generated.</div>",
        f"<p class='metrics'>{profile['data_rows']:,} aggregate rows &nbsp;|&nbsp; "
        f"{profile['ordinary_zip_groups']:,} ordinary ZIP groups &nbsp;|&nbsp; "
        f"{profile['measures']} measures</p>",
        "<h2>1. What was actually gathered</h2>"
        f"<p>The IRS PA workbook is {acquisition['bytes']:,} bytes "
        f"({acquisition['expanded_bytes']:,} expanded; {acquisition['parts']} ZIP parts). "
        f"One source-body request transferred {acquisition['body_bytes_transferred']:,} bytes "
        "within the combined 16 MiB "
        "acquisition budget. No PA DOR workbook body was downloaded: "
        "its reuse grant is unresolved. "
        "Its previously reported HEAD size is metadata, not inspected data.</p>"
        "<p>One visible sheet, 165 meaningful columns: 2 keys + 163 measures. Two additional "
        "trailing styled columns contain no data. Normalized CSV adds source-row and geography "
        f"provenance, yielding 167 columns. All {group_count:,} geography groups "
        "(including state 00000 "
        "and pooled other 99999) have one all-AGI total plus six AGI-class rows. "
        f"That is {group_count:,} totals + {group_count * 6:,} detail rows, not "
        f"{profile['data_rows']:,} independent observations. "
        "Never sum state + ZIP rows or all-AGI totals + their detail.</p>",
        table(("Source", "Current admission", "Evidence / limitation"), source_rows),
        "<p>IRS federal-employee reuse permits copying with credit requested; no IRS endorsement "
        "is implied. PA's visitor privacy/public-information policy is not assumed to license "
        "state statistical workbooks. Traditional IRS PUF files are currently withdrawn; "
        "the primary page describes a forthcoming synthetic replacement. Bounded research "
        "did not verify observed individual-tax-fraud labels, not proof none exist globally.</p>"
        "<h2>2. Actual public rows</h2>"
        "<p>Amounts below are <b>thousands of USD</b>; counts are returns rounded to tens. "
        "00000 is the state total, not a ZIP. ZIP 18042 is public geographic context only; "
        "no person was joined or assigned an AGI band.</p>",
        table(
            unit_columns,
            [
                [
                    row[key]
                    for key in (
                        "zip_group",
                        "agi_band",
                        "m001",
                        "m017",
                        "m020",
                        "m021",
                        "m160",
                        "m161",
                    )
                ]
                for row in preview
            ],
        ),
        "<p>Per-measure disclosure coverage is also retained, not just an overall percentage. "
        "These are the most frequently withheld ordinary-ZIP/AGI-detail fields, not selected "
        "model features; every field's counts are in the review data.</p>",
        table(
            ("Measure", "Subfield", "Unit", "Withheld / 8,172 ZIP-detail rows"),
            [
                (row["header"], row["subheader"] or "", row["unit"], f"{row['withheld']:,}")
                for row in sorted(field_quality, key=lambda row: (-row["withheld"], row["id"]))[:8]
            ],
        ),
        bars(
            "Statewide returns by published AGI class (do not add the all-AGI total)",
            [row["agi_band"] for row in profile["state_rows"][1:]],
            [row["m001"] for row in profile["state_rows"][1:]],
            "Published rounded return count",
        ),
        "<h2>3. Quality, suppression and honest reconciliation</h2>"
        f"<div class='warning'><b>{withheld:,} withheld measure cells "
        f"({withheld / total_cells:.1%} of {total_cells:,}) are not zeros.</b> "
        "The workbook's custom number format displays selected underlying numeric zero cells "
        "as <code>**</code>. Reading raw numeric values alone would silently misclassify them. "
        "The tested adapter retains the disclosure marker; adjacent classes can contain combined "
        "values and are not exact unsuppressed cohorts. Nothing is imputed or recovered.</div>",
        table(
            (
                "Grain",
                "Rows",
                "Measure cells",
                "Numeric",
                "Published zero",
                "Withheld",
                "Combined-marked",
                "Blank",
                "Negative numeric",
            ),
            [
                (
                    grain,
                    row["rows"],
                    row["measure_cells"],
                    row.get("numeric", 0),
                    row.get("zero", 0),
                    row.get("suppressed", 0),
                    row.get("disclosure_combined", 0),
                    row.get("blank", 0),
                    row.get("negative", 0),
                )
                for grain, row in sorted(quality.items())
            ],
        ),
        bars(
            "Cell states across source totals and detail (quality counts, not people)",
            ["Numeric nonzero", "Published zero", "Withheld **"],
            [numeric - zeros, zeros, withheld],
            "Measure cells; overlapping grains remain separate above",
        ),
        f"<p>No duplicate normalized keys, literal missing data cells, formulas or error cells "
        f"were observed in the admitted data region. Published zeros remain rounded observations, "
        f"not proof no underlying taxpayers exist. {negative:,} numeric negative cells remain "
        "signed: legitimate net-loss items exist and are not recoded as fraud.</p>"
        f"<p>Within-geography total-versus-six-band checks: <b>{recon['exact']:,} exact, "
        f"{recon['different']:,} different, {recon['incomplete_disclosure_or_blank']:,} "
        "not calculable without suppressed/combined/blank cells</b>. No suppressed cell is "
        "inferred by subtracting from totals. Across geography totals, rounded counts differ: "
        f"state returns {state['m001']:,} versus summed ZIP/other totals {zip_return_sum:,} "
        f"(delta {state_reconciliation['delta']:,}). "
        "AGI, wage amounts and federal refunded amounts reconcile exactly in published $000. "
        "The source warns about rounding; discrepancies are reported, not repaired.</p>"
        "<h2>4. Descriptive patterns, not individual risk</h2>"
        f"<p>State totals: {state['m001']:,} returns; "
        f"${state['m017'] / 1_000_000:,.6f} billion federal AGI; "
        f"${state['m021'] / 1_000_000:,.6f} billion salaries/wages in AGI; "
        f"${state['m161'] / 1_000_000:,.6f} billion federal overpayments refunded on "
        f"{state['m160']:,} returns. The ratio is ${ratio:,.2f} per "
        "reported refunded return, an aggregate ratio using rounded counts—not a distribution "
        "of individual refunds, a PA refund benchmark, percentile or fraud probability.</p>"
        f"<p>Ordinary ZIP return-count median {return_distribution['median']:,.0f}; "
        f"Q1 {return_distribution['q1']:,.1f}, Q3 {return_distribution['q3']:,.1f}; "
        f"range {return_distribution['min']:,}-{return_distribution['max']:,}. "
        f"{return_distribution['outside_1_5_IQR']} ZIP totals lie outside a descriptive "
        "1.5-IQR fence. Large ZIP populations and income concentration are not fraud labels. "
        "No individual outlier threshold or anomaly model is being fitted.</p>",
        bars(
            "Ordinary ZIP groups by published all-AGI return count",
            histogram_labels,
            histogram,
            "Number of ordinary ZIP groups; state/other excluded",
        ),
        "<p>The source covers returns initially processed during calendar 2024, including "
        "earlier tax years, and does not incorporate subsequent amendments/corrections. "
        "Its September 2026 source footnote and October 2026 file modification do not turn "
        "2023 statistics into a 2025 case observation or individual longitudinal history.</p>"
        "<h2>5. Application-input and source compatibility</h2>"
        "<p>Existing sample coverage is the five-field review snapshot observed November 17: "
        "name, mailing address, tax year, total income and state refund. Detailed W-2/ID "
        "observations, field confidences/citations, AGI, device/history and observed outcomes "
        "are not retained typed inputs. There was no new database/provider read. The earlier "
        "W-2 synthetic-template provenance and unestablished driver's-license provenance "
        "remain recorded; "
        "calling these sample data does not erase provenance or turn exceptions into labels.</p>",
        table(
            ("Application input", "Actual retention", "Public source", "Permitted use / no join"),
            [
                (
                    row["application_input"],
                    row["retention"],
                    row["public_source"],
                    row["allowed_use"] + " " + row["combination"],
                )
                for row in compatibility["features"]
            ],
        ),
        "<p>PA compensation/W-2 wages are not federal AGI, and a PA refund is not a federal "
        "overpayment refund. Missing sample AGI is not inferred from income. No county crosswalk "
        "was acquired and no ZIP/county join is justified. No training table was manufactured "
        "from these aggregates or another domain's labels; "
        "IRS audit selection is not prevalence.</p>"
        "<h2>6. Reproducibility and execution witness</h2>"
        f"<p>{escape(cloud_text)}</p>"
        + studio_link
        + "<p>Existing min0/max1 dedicated DS1_v2 only; single instance, timeout900s, "
        "idle120s, managed identity, credentialless scoped Blob datastores. "
        "Pinned environment sklearn-1.5:58; profiler uses the standard library only. "
        "Public dedicated Linux rate $0.073/node-hour: 15 execution + 2 idle minutes "
        "about $0.0207 before startup, actual allocation lifetime, disks/storage/network/"
        "telemetry or negotiated billing. No fixed cost-cap or zero-idle-cost claim. "
        "No new infrastructure, grants, networks, sample processing, agent/portal change or "
        "training/AutoML run. The older preliminary local-profile-v1 was rejected for missing "
        "number-format semantics; use only local-profile-v2/current cloud witness.</p>"
        f"<p>Input SHA256: <code>{escape(lineage['source_sha256'])}</code><br>"
        f"Profiler SHA256: <code>{escape(lineage['profiler_sha256'])}</code></p>"
        "<p><a href='"
        f"raw/irs-pa-2023-{escape(acquisition['sha256'])}.xlsx'>Admitted original XLSX</a> | "
        "<a href='acquisition.json'>Acquisition manifest</a> | "
        "<a href='source-register.json'>Source register</a> | "
        "<a href='compatibility.json'>Compatibility register</a> | "
        "<a href='local-profile-v2/normalized.csv'>Actual normalized public rows (CSV)</a> | "
        "<a href='local-profile-v2/dictionary.json'>All 163 measure definitions</a> | "
        "<a href='local-profile-v2/profile.json'>Full EDA and source footnotes</a> | "
        "<a href='review-data.json'>Chart counts and per-field quality</a> | "
        "<a href='local-profile-v2/lineage.json'>Output checksums</a> | "
        "<a href='aml-verification.json'>Cloud verification witness</a></p>"
        "<h2>7. What can be decided after reviewing this data</h2>"
        f"<p><b>{escape(compatibility['readiness'])}</b> Model/task selection remains open.</p>"
        "<ol>"
        + "".join(f"<li>{escape(item)}</li>" for item in compatibility["after_review_decisions"])
        + "</ol>"
        "<p>No model recommendation, AutoML launch, acquisition of another corpus, broad "
        "consent or resource request follows automatically from this report.</p>"
        "<small>Source credit: Internal Revenue Service, Statistics of Income Division. "
        "Independent descriptive analysis; no IRS endorsement. All artifacts stay in the "
        "existing authoritative docs tree, without Library copies.<br>"
        "<a href='https://www.irs.gov/statistics/"
        "soi-tax-stats-individual-income-tax-statistics-2023-zip-code-data-soi'>"
        "Official IRS release</a> | "
        "<a href='https://www.irs.gov/about-irs/use-of-content-from-irsgov'>IRS reuse notice</a> | "
        "<a href='https://www.pa.gov/agencies/revenue/resources/reports-and-statistics'>"
        "PA DOR statistics index (metadata only)</a> | "
        "<a href='https://www.pa.gov/privacy-policy'>PA website privacy policy, "
        "not a verified workbook reuse grant</a></small></html>",
    ]
    page = "\n".join(content)
    (root / "review.html").write_text(page, encoding="utf-8", newline="\n")
    (root / "review-data.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    return {"report_sha256": hashlib.sha256(page.encode()).hexdigest(), **summary}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    result = render(parser.parse_args().root)
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "report_sha256",
                    "data_rows",
                    "ordinary_zip_groups",
                    "withheld",
                    "withheld_percent",
                    "cloud",
                    "model_or_AutoML_selected_or_trained",
                )
            },
            indent=2,
        )
    )
