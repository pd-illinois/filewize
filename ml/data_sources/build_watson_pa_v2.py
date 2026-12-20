"""Populate the exact user-supplied PA40/W2 templates as held-out synthetic intake evidence."""

import argparse
import json
import re
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import pymupdf as pdf
from PIL import Image

from ml.data_sources.build_watson_upload_samples import (
    finish,
    money,
    normalize,
    sha256,
    text,
)

PA_SHA = "fcd7648601f3ce5a7a258be49c54aa1c604e1c61c1fe9175351451ac6087d8b3"
W2_SHA = "61eca7c81f16d3965819fe1f31be4fe68c1b2887a81f51172f1d2ed2b2b9f087"
INSTRUCTIONS_URL = (
    "https://www.pa.gov/content/dam/copapwp-pagov/en/revenue/documents/"
    "formsandpublications/formsforindividuals/pit/documents/2025/2025_pa-40in.pdf"
)
INSTRUCTIONS_SHA = "e8996504a4302a65055e697ba6301a3e41a411a4802645a5fc5f653f7538c172"
CASE = {
    "version": "john-watson-pa-2025-v2",
    "reference": "FW-PA-JW-2025-V2",
    "first_name": "JOHN",
    "last_name": "WATSON",
    "tax_year": "2025",
    "taxpayer_id_digits": "111111111",
    "employer_id": "00-0000000",
    "street": "221B BAKER STREET",
    "city": "LONDON",
    "state": "PA",
    "zip": "18042",
    "employer": "FICTIONAL EXAMPLE WORKS (TEST)",
    "employer_street": "200 SYNTHETIC TEST RD",
    "employer_city": "DEMO TOWN",
    "employer_zip": "00000",
    "wages_cents": 6_000_000,
    "federal_withholding_cents": 720_000,
    "social_security_tax_cents": 372_000,
    "medicare_tax_cents": 87_000,
    "state_tax_cents": 184_200,
    "state_withholding_cents": 240_000,
    "state_refund_cents": 55_800,
}
FILENAMES = (
    "01-john-watson-2025-pa40-synthetic.pdf",
    "02-john-watson-2025-w2-pa-synthetic.pdf",
)
BLACK, GRAY = (0, 0, 0), (0.25, 0.25, 0.25)
SAMPLE_FOOTER = "SAMPLE \u2014 NOT FOR FILING"


def marks(page):
    # Embed the existing local font so the em dash is not silently replaced by a dot.
    font = pdf.Font("helv")
    page.insert_font(fontname="sampleFooter", fontbuffer=font.buffer)
    page.insert_text(
        ((page.rect.width - font.text_length(SAMPLE_FOOTER, fontsize=7.5)) / 2, 780),
        SAMPLE_FOOTER,
        fontsize=7.5,
        fontname="sampleFooter",
        color=GRAY,
    )


def checked_template(data, expected):
    if sha256(data) != expected:
        raise ValueError("Exact supplied template checksum mismatch")
    doc = pdf.open(stream=data, filetype="pdf")
    if any(w.field_value not in (None, "", "Off", "/Off") for p in doc for w in p.widgets() or []):
        doc.close()
        raise ValueError("Template contains populated fields; do not propagate other identities")
    return doc


def put(page, regions, key, rectangle, value, *, monetary=False, whole=False, size=11):
    rect = pdf.Rect(rectangle)
    if monetary and whole and value % 100:
        raise ValueError("PA whole-dollar fixture cannot silently round fractional cents")
    rendered = str(value // 100) if monetary and whole else money(value) if monetary else value
    rect.x0 += 2
    rect.x1 -= 2
    text(page, rect, rendered, size, color=BLACK)
    regions[key] = {
        "page": page.number,
        "rect": list(rectangle),
        "kind": "money" if monetary else "text",
        "expected": value,
    }


def pa40(data):
    original = checked_template(data, PA_SHA)
    if len(original) != 2 or any("2025" not in p.get_text() for p in original):
        raise ValueError("Expected the supplied two-page2025 PA40")
    doc, regions, selected_marks = pdf.open(), {}, []
    for i, source_page in enumerate(original):
        page = doc.new_page(width=612, height=792)
        page.show_pdf_page(page.rect, original, i)
        widgets = list(source_page.widgets() or [])
        fields = {w.field_name: pdf.Rect(w.rect) for w in widgets if w.field_type_string == "Text"}
        values = (
            {
                "Enter SSN shown first without dashes or spaces": CASE["taxpayer_id_digits"],
                "Use all caps to enter taxpayer's last name": CASE["last_name"],
                "Use all caps to enter taxpayer's first name": CASE["first_name"],
                "Use all caps to enter First Line of Address": CASE["street"],
                "Use all caps to enter City or Post Office": CASE["city"],
                "Use all caps to enter two character State abbreviation": CASE["state"],
                "Enter five digit Zip Code": CASE["zip"],
                "Enter five digit School Code from list on pags 42 & 43": "00000",
                "Name of School District": "DEMO ONLY",
                "Your Occupation": "TEST STAFF",
            }
            if i == 0
            else {
                "Enter SSN shown first without dashes or spaces": CASE["taxpayer_id_digits"],
                "Name(s)": f"{CASE['first_name']} {CASE['last_name']}",
            }
        )
        for name, value in values.items():
            put(
                page,
                regions,
                f"page{i + 1}_{name}",
                fields[name],
                value,
                size=8 if name in ("Name of School District", "Your Occupation") else 12,
            )
        if i == 0:
            amounts = {
                "1a. Gross Compensation": CASE["wages_cents"],
                "1b. Unreimbursed Employee Business Expenses": 0,
                "1c. Net Compensation": CASE["wages_cents"],
                "2. Interest Income": 0,
                "3. Dividend  and Capital Gains Distributions Income": 0,
                "4. Net Income or Loss from the Operation of a Business, etc": 0,
                "5. Net Gain or Loss from Sale, etc. of Property": 0,
                "6. Net Income or Loss from Rents, etc": 0,
                "7. Estate or Trust income": 0,
                "8. Gambling and Lottery Winnings": 0,
                "9. Total PA Taxable Income": CASE["wages_cents"],
                "10.  Other Deductions": 0,
                "11. Adjusted PA Taxable Income": CASE["wages_cents"],
            }
            for name in ("Residency Status", "Filing Status"):
                rect = min(
                    (pdf.Rect(w.rect) for w in widgets if w.field_name == name), key=lambda r: r.y0
                )
                page.draw_oval(rect, color=BLACK, fill=BLACK)
                selected_marks.append({"page": 0, "name": name, "rect": list(rect)})
        else:
            amounts = {
                "12. PA Tax Liability. Multiply Line 11 by 3.07%": CASE["state_tax_cents"],
                "13. Total PA Tax Withheld": CASE["state_withholding_cents"],
                "14. Credit from your PA Income Tax Return": 0,
                "15. Estimated Installment Payments": 0,
                "16. Extension Payment": 0,
                "17. Nonredsident Tax Withheld": 0,
                "18.Total Estimated Payments and Credits": 0,
                "21. Tax Forgiveness Credit": 0,
                "22. Resident Credit": 0,
                "23.Total Other Credits": 0,
                "24. Total Payments and Credits": CASE["state_withholding_cents"],
                "25. USE TAX": 0,
                "26. TAX DUE": 0,
                "27.Penalties and Interest": 0,
                "28. TOTAL PAYMENT": 0,
                "29. OVERPAYMENT": CASE["state_refund_cents"],
                "30. Refund": CASE["state_refund_cents"],
                "31. Credit": 0,
                **{f"{n}. Refund donation line": 0 for n in range(32, 37)},
            }
            signature = next(w.rect for w in widgets if w.field_name == "Signature")
            text(page, signature, "UNSIGNED", 9, color=GRAY)
        for name, value in amounts.items():
            put(page, regions, name, fields[name], value, monetary=True, whole=True, size=12)
        marks(page)
    original.close()
    return finish(doc, "John Watson - 2025 PA40 - SAMPLE"), regions, selected_marks


def verify_resident_marks(data, selected):
    with pdf.open(stream=data, filetype="pdf") as doc:
        for item in selected:
            pix = doc[item["page"]].get_pixmap(
                clip=pdf.Rect(item["rect"]), colorspace=pdf.csGRAY, alpha=False
            )
            if pix.pixel(pix.width // 2, pix.height // 2)[0] > 30:
                raise ValueError("Resident/single oval was not actually rendered")


def w2(data, *, adapt_supplied_year):
    if not adapt_supplied_year:
        raise ValueError("Explicit authorization required to adapt supplied2026 W2 layout to2025")
    original = checked_template(data, W2_SHA)
    source = original[7]
    if "Copy 2" not in source.get_text() or not source.search_for("2026"):
        raise ValueError("Expected the supplied2026 employee/state Copy2 on page8")
    fields = {}
    for widget in source.widgets() or []:
        match = re.search(r"\.f2_(\d+)\[0\]$", widget.field_name)
        if match and widget.rect.y0 < 386:
            fields[int(match.group(1))] = pdf.Rect(widget.rect)
    years = [r for r in source.search_for("2026") if r.y0 < 386]
    if len(years) != 1:
        raise ValueError("Ambiguous upper-copy year; no speculative redaction")
    year = pdf.Rect(years[0])
    source.add_redact_annot(year, fill=(1, 1, 1))
    # Remove, rather than merely hide, the second copy's text before clipping.
    source.add_redact_annot(pdf.Rect(0, 386, 612, 792), fill=(1, 1, 1))
    source.apply_redactions()
    doc, regions = pdf.open(), {}
    page = doc.new_page(width=612, height=792)
    page.show_pdf_page(pdf.Rect(0, 0, 612, 386), original, 7, clip=pdf.Rect(0, 0, 612, 386))
    replacement = "2025"
    size = 18
    width = pdf.get_text_length(replacement, fontname="cour", fontsize=size)
    page.insert_text(
        (year.x0, year.y1 - 4),
        replacement,
        fontname="cour",
        fontsize=size,
        color=BLACK,
        morph=(pdf.Point(year.x0, year.y1 - 4), pdf.Matrix(year.width / width, 1)),
    )
    regions["tax_year"] = {
        "page": 0,
        "rect": list(year),
        "kind": "text",
        "expected": replacement,
    }
    digits = CASE["taxpayer_id_digits"]
    values = {
        1: ("taxpayer_id", f"{digits[:3]}-{digits[3:5]}-{digits[5:]}", False),
        2: ("employer_id", CASE["employer_id"], False),
        3: (
            "employer",
            f"{CASE['employer']}\n{CASE['employer_street']}\n"
            f"{CASE['employer_city']}, PA {CASE['employer_zip']}",
            False,
        ),
        4: ("case_reference", CASE["reference"], False),
        5: ("first_name", CASE["first_name"], False),
        6: ("last_name", CASE["last_name"], False),
        8: ("address", f"{CASE['street']}\n{CASE['city']}, PA {CASE['zip']}", False),
        9: ("wages_cents", CASE["wages_cents"], True),
        10: ("federal_withholding_cents", CASE["federal_withholding_cents"], True),
        11: ("social_security_wages_cents", CASE["wages_cents"], True),
        12: ("social_security_tax_cents", CASE["social_security_tax_cents"], True),
        13: ("medicare_wages_cents", CASE["wages_cents"], True),
        14: ("medicare_tax_cents", CASE["medicare_tax_cents"], True),
        31: ("state", "PA", False),
        32: ("employer_state_id", "TEST-PA-000", False),
        35: ("state_wages_cents", CASE["wages_cents"], True),
        37: ("state_withholding_cents", CASE["state_withholding_cents"], True),
    }
    for number, (key, value, monetary) in values.items():
        rect = fields[number]
        if rect.height < 15:
            rendered = money(value) if monetary else value
            if pdf.get_text_length(rendered, fontsize=9, fontname="helv") > rect.width - 3:
                raise ValueError(f"W2 field width overflow: {key}")
            page.insert_text(
                (rect.x0 + 1, rect.y1 - 2), rendered, fontsize=9, fontname="helv", color=BLACK
            )
            regions[key] = {
                "page": 0,
                "rect": list(rect),
                "kind": "money" if monetary else "text",
                "expected": value,
            }
        else:
            put(page, regions, key, rect, value, monetary=monetary, size=10)
    original.close()
    marks(page)
    text(page, (38, 407, 574, 425), "PA WITHHOLDING EXPLANATION", 10, bold=True)
    text(
        page,
        (38, 430, 574, 475),
        f"Regular PA withholding at 3.07%: ${money(CASE['state_tax_cents'])}. "
        f"Additional payroll withholding: ${money(CASE['state_refund_cents'])}.\n"
        f"Total PA withholding: ${money(CASE['state_withholding_cents'])}. "
        "The excess was not reimbursed during 2025.",
        10,
    )
    return finish(doc, "John Watson - 2025 PA W2 - SAMPLE"), regions


def verify(data, regions, pages):
    """Validate the revised marking without changing the frozen v1 pack verifier."""
    if not data.startswith(b"%PDF-"):
        raise ValueError("Output is not PDF")
    observed = {}
    with pdf.open(stream=data, filetype="pdf") as doc:
        if len(doc) != pages or doc.is_encrypted or doc.embfile_count():
            raise ValueError("Unexpected pages, encryption or embedded files")
        for page in doc:
            content = page.get_text()
            if content.count(SAMPLE_FOOTER) != 1 or SAMPLE_FOOTER not in page.get_textbox(
                pdf.Rect(0, 765, page.rect.width, page.rect.height)
            ):
                raise ValueError("Missing or misplaced sample footer")
            if list(page.widgets() or []) or list(page.annots() or []):
                raise ValueError("Outputs must be flattened, without interactive annotations")
            if any(old in content for old in ("000000000", "000-00-0000", "100 SYNTHETIC TEST LN")):
                raise ValueError("Previous taxpayer SSN/address remains in page content")
            if any(
                old in content
                for old in (
                    "SYNTHETIC TEST DOCUMENT",
                    "SOURCE / YEAR DISCLOSURE",
                    "NOT an official 2025 form release",
                    "AUTHORED TEST EXPLANATION",
                    "INVALID TEST IDS / ADDRESS",
                    "All-zero SSN/EIN",
                )
            ):
                raise ValueError("Intrusive previous warning remains in page content")
        for key, region in regions.items():
            actual = normalize(doc[region["page"]].get_textbox(pdf.Rect(region["rect"])))
            if region["kind"] == "money":
                actual = int(Decimal(actual.replace(",", "")) * 100)
            expected = (
                region["expected"] if region["kind"] == "money" else normalize(region["expected"])
            )
            if actual != expected:
                raise ValueError(f"Rendered field mismatch for {key}: {actual!r}")
            observed[key] = actual
    return observed


def verify_consistency(pa, wage):
    first = pa["page1_Use all caps to enter taxpayer's first name"]
    last = pa["page1_Use all caps to enter taxpayer's last name"]
    taxpayer_id = pa["page1_Enter SSN shown first without dashes or spaces"]
    if not (
        first == wage["first_name"] == CASE["first_name"]
        and last == wage["last_name"] == CASE["last_name"]
        and pa["page2_Name(s)"] == f"{first} {last}"
        and taxpayer_id
        == pa["page2_Enter SSN shown first without dashes or spaces"]
        == wage["taxpayer_id"].replace("-", "")
        == CASE["taxpayer_id_digits"]
        and pa["page1_Use all caps to enter First Line of Address"] == CASE["street"]
        and pa["page1_Use all caps to enter City or Post Office"] == CASE["city"]
        and pa["page1_Use all caps to enter two character State abbreviation"]
        == wage["state"]
        == "PA"
        and pa["page1_Enter five digit Zip Code"] == CASE["zip"]
        and wage["address"] == normalize(f"{CASE['street']}\n{CASE['city']}, PA {CASE['zip']}")
        and wage["tax_year"] == CASE["tax_year"] == "2025"
        and pa["1a. Gross Compensation"]
        == pa["1c. Net Compensation"]
        == pa["9. Total PA Taxable Income"]
        == pa["11. Adjusted PA Taxable Income"]
        == wage["wages_cents"]
        == wage["state_wages_cents"]
        == CASE["wages_cents"]
        and pa["10.  Other Deductions"] == 0
        and pa["12. PA Tax Liability. Multiply Line 11 by 3.07%"] * 10000
        == pa["11. Adjusted PA Taxable Income"] * 307
        and pa["13. Total PA Tax Withheld"]
        == pa["24. Total Payments and Credits"]
        == wage["state_withholding_cents"]
        == CASE["state_withholding_cents"]
        and pa["29. OVERPAYMENT"]
        == pa["30. Refund"]
        == CASE["state_refund_cents"]
        == pa["24. Total Payments and Credits"]
        - pa["12. PA Tax Liability. Multiply Line 11 by 3.07%"]
        - pa["25. USE TAX"]
        - pa["27.Penalties and Interest"]
        and pa["30. Refund"]
        + pa["31. Credit"]
        + sum(pa[f"{n}. Refund donation line"] for n in range(32, 37))
        == pa["29. OVERPAYMENT"]
    ):
        raise ValueError("PA2025 cross-form arithmetic/name/year/address consistency failed")


def replacement_hashes(output, manifest, *, replace_existing):
    if not replace_existing:
        if output.exists() or manifest.parent.exists():
            raise FileExistsError(
                "Explicit replacement authorization required for existing fixtures"
            )
        return {output / name: None for name in FILENAMES} | {manifest: None}
    previous_bytes = manifest.read_bytes()
    previous = json.loads(previous_bytes)
    expected = {output / name for name in FILENAMES}
    recorded = {Path(item["path"]).resolve(): item["sha256"] for item in previous["files"]}
    if (
        previous["case"]["version"] != CASE["version"]
        or set(output.iterdir()) != expected
        or set(recorded) != {path.resolve() for path in expected}
    ):
        raise ValueError("Unexpected fixture revision/files; refusing replacement")
    hashes = {path: recorded[path.resolve()] for path in expected}
    hashes[manifest] = sha256(previous_bytes)
    for path, expected_hash in hashes.items():
        if sha256(path.read_bytes()) != expected_hash:
            raise ValueError(f"Existing fixture changed outside its manifest: {path.name}")
    return hashes


def build(
    pa_path, w2_path, output, manifest, review, *, adapt_supplied_year, replace_existing=False
):
    previous_hashes = replacement_hashes(output, manifest, replace_existing=replace_existing)
    if review.exists():
        raise FileExistsError("Use a new review directory; preserve previous rendered reviews")
    pa_source, w2_source = pa_path.read_bytes(), w2_path.read_bytes()
    pa_data, pa_regions, selected = pa40(pa_source)
    wage_data, wage_regions = w2(w2_source, adapt_supplied_year=adapt_supplied_year)
    pa_observed = verify(pa_data, pa_regions, 2)
    wage_observed = verify(wage_data, wage_regions, 1)
    verify_resident_marks(pa_data, selected)
    verify_consistency(pa_observed, wage_observed)
    with pdf.open(stream=wage_data, filetype="pdf") as doc:
        if doc[0].get_text().count("Copy 2") != 1:
            raise ValueError("W2 contains duplicate copies/hidden original copy text")
        for region in doc[0].search_for("2026"):
            if region.y0 < 386:
                raise ValueError("Original2026 tax-year text remains in form area")
    output.mkdir(parents=True, exist_ok=replace_existing)
    manifest.parent.mkdir(parents=True, exist_ok=replace_existing)
    review.mkdir(parents=True)
    records, previews = [], []
    pending = {}
    for filename, data, regions, observed in (
        (FILENAMES[0], pa_data, pa_regions, pa_observed),
        (FILENAMES[1], wage_data, wage_regions, wage_observed),
    ):
        path = output / filename
        pending[path] = data
        with pdf.open(stream=data, filetype="pdf") as doc:
            for i, page in enumerate(doc, 1):
                render = review / f"{path.stem}-page-{i}.png"
                if render.exists():
                    raise FileExistsError(f"Existing review image: {render}")
                page.get_pixmap(matrix=pdf.Matrix(1.5, 1.5), alpha=False).save(render)
                with Image.open(render) as image:
                    image.thumbnail((459, 594))
                    previews.append(image.copy())
            records.append(
                {
                    "path": str(path),
                    "sha256": sha256(data),
                    "bytes": len(data),
                    "pages": len(doc),
                    "developer_expected_regions": regions,
                    "rendered_field_observations": observed,
                }
            )
    sheet = Image.new("RGB", (1407, 614), "white")
    for i, image in enumerate(previews):
        sheet.paste(image, (10 + i * 469, 10))
    sheet.save(review / "pa-v2-contact-sheet.png")
    if sha256(pa_path.read_bytes()) != PA_SHA or sha256(w2_path.read_bytes()) != W2_SHA:
        raise ValueError("Original supplied attachment changed during generation")
    result = {
        "audience": "DEVELOPER ONLY: do not upload this manifest/expected values to agents",
        "partition": "held-out synthetic-only end-to-end intake fixture; NOT TRAINING",
        "case": CASE,
        "sources": [
            {"attachment": pa_path.name, "sha256": PA_SHA, "original_year": 2025},
            {
                "attachment": w2_path.name,
                "sha256": W2_SHA,
                "original_year": 2026,
                "adaptation": "Explicitly authorized2025 synthetic year; source layout remains2026",
                "source_page": 8,
                "selected_copy": "upper employee/state Copy2 only",
            },
        ],
        "regulatory_basis": {
            "url": INSTRUCTIONS_URL,
            "sha256": INSTRUCTIONS_SHA,
            "bytes": 883846,
            "pages": {
                "1": "2025 rate3.07%",
                "9": "No standard deduction/personal exemptions",
                "21": "Line12 tax, line13 documentation if withholding exceeds3.07%",
                "24": "Line29 overpayment and line30 check refund",
            },
        },
        "assumptions": [
            "Single full-year PA resident,60000 USD wholly taxable PA wages, no other income",
            "No PA deductions, business expenses, SP/other credits or estimated payments",
            "No use tax, penalties/interest, carryforward election or donations",
            "Payroll over-withholding2400 includes558 excess not reimbursed during tax year",
            "Excess-withholding explanation on W2 is authored context, not employer attestation",
            "User-designated fictional test SSN111111111 and mailing address "
            "221B BAKER STREET, LONDON, PA18042; neither verified nor asserted impossible",
            "Employer EIN00-0000000, state IDTEST-PA-000 and employer ZIP/school code00000 "
            "remain test placeholders; employer address unchanged",
        ],
        "marking_policy": {
            "per_page_footer": SAMPLE_FOOTER,
            "style": "Small neutral footer; no generated warning banner or page border",
            "year_provenance": "Developer manifest only; original form instructions preserved",
        },
        "source_attachments_unchanged": True,
        "signatures": "Intentionally unsigned; no genuine execution claimed",
        "identity_document": "Not revised/included; user's separate PA synthetic DL not checked",
        "live_case_or_persona_identity_binding": None,
        "script_sha256": sha256(Path(__file__).read_bytes()),
        "shared_layout_helpers_sha256": sha256(
            Path(__file__).with_name("build_watson_upload_samples.py").read_bytes()
        ),
        "files": records,
        "selected_resident_single_ovals": selected,
        "limitations": [
            "Supplied W2 is2026 layout explicitly adapted, not an official2025 release",
            "Only local PDF rendering/parsing; no portal upload, OCR/provider/agent execution",
            "No valid filing, refund entitlement, identity proof or model accuracy assertion",
            "No model data acquisition, cloud job/training, application edits or old-pack deletion",
        ],
    }
    pending[manifest] = (json.dumps(result, indent=2, sort_keys=True) + "\n").encode("utf-8")
    # Validate the full new bundle and recheck all old hashes before replacing any output.
    with TemporaryDirectory(prefix=".pa-v2-", dir=manifest.parent) as directory:
        staged = {}
        for i, (path, data) in enumerate(pending.items()):
            staged[path] = Path(directory) / str(i)
            staged[path].write_bytes(data)
        for path, expected_hash in previous_hashes.items():
            current_hash = sha256(path.read_bytes()) if path.exists() else None
            if current_hash != expected_hash:
                raise ValueError(f"Concurrent fixture change; refusing replacement: {path.name}")
        if set(output.iterdir()) != (set(pending) - {manifest} if replace_existing else set()):
            raise ValueError("Unexpected concurrent file in fixture directory")
        for path, staged_path in staged.items():
            staged_path.replace(path)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pa40-template", type=Path, required=True)
    parser.add_argument("--w2-template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--adapt-supplied-2026-w2-to-2025", action="store_true")
    parser.add_argument("--replace-existing-fixture", action="store_true")
    args = parser.parse_args()
    result = build(
        args.pa40_template,
        args.w2_template,
        args.output,
        args.manifest,
        args.review,
        adapt_supplied_year=args.adapt_supplied_2026_w2_to_2025,
        replace_existing=args.replace_existing_fixture,
    )
    print(json.dumps([{"file": p["path"], "pages": p["pages"]} for p in result["files"]], indent=2))


if __name__ == "__main__":
    main()
