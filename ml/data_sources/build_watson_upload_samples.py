"""Build exactly three held-out fictional intake PDFs; no network or model operations.

Requires the already installed PyMuPDF and Pillow authoring tools, not AML runtime
dependencies. Expected answers are written separately from taxpayer upload files.
"""

import argparse
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path

import pymupdf as pdf
from PIL import Image, ImageDraw

SOURCE_SHA256 = "6a52ad63693de54220a3326b22c4d0fb34f4c25084366537087312975a55ae96"
SOURCE_URL = "https://www.irs.gov/pub/irs-prior/fw2--2025.pdf"
CASE = {
    "version": "john-watson-upload-2025-v1",
    "case_reference": "FW-DEMO-JW-2025-V1",
    "tax_year": "2025",
    "name": "John Watson",
    "taxpayer_id": "000-00-0000",
    "employer_id": "00-0000000",
    "employer": "Fictional Example Works (DEMO)",
    "street": "100 Demo Test Lane",
    "city_state_zip": "Fictional City, ZZ 00000",
    "employer_street": "200 Synthetic Example Road",
    "jurisdiction": "Filewize Demo Territory (fictional)",
    "jurisdiction_code": "ZZ",
    "specimen_id": "DEMO-NOT-ID-JW-001",
    "wages_cents": 6_000_000,
    "federal_withholding_cents": 720_000,
    "social_security_tax_cents": 372_000,
    "medicare_tax_cents": 87_000,
    "state_deduction_cents": 1_500_000,
    "state_taxable_cents": 4_500_000,
    "state_tax_cents": 180_000,
    "state_withholding_cents": 240_000,
    "state_refund_cents": 60_000,
}
FILENAMES = (
    "01-john-watson-2025-demo-state-return.pdf",
    "02-john-watson-2025-w2-state-copy.pdf",
    "03-john-watson-specimen-id-front-back.pdf",
)
NAVY, RED, MUTED = (0.08, 0.16, 0.25), (0.75, 0.08, 0.10), (0.34, 0.40, 0.47)
PALE, BLUE = (0.95, 0.97, 0.99), (0.05, 0.20, 0.35)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def money(cents):
    return f"{Decimal(cents) / 100:,.2f}"


def normalize(text):
    return " ".join(text.split())


def text(page, rectangle, value, size=10, *, bold=False, color=NAVY, align=0):
    rect = pdf.Rect(rectangle)
    fontname = "hebo" if bold else "helv"
    font = pdf.Font(fontname)
    lines = []
    for paragraph in str(value).split("\n"):
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}".strip()
            if font.text_length(candidate, fontsize=size) > rect.width:
                if not line or font.text_length(word, fontsize=size) > rect.width:
                    raise ValueError(f"Unbreakable text does not fit: {word!r}")
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
    height = (font.ascender - font.descender) * size + (len(lines) - 1) * size * 1.2
    if height > rect.height + 0.01:
        raise ValueError(f"Text does not fit: {value!r} in {rectangle}")
    baseline = rect.y0 + font.ascender * size
    for line in lines:
        width = font.text_length(line, fontsize=size)
        x = rect.x0 + (rect.width - width) / 2 if align == 1 else rect.x0
        page.insert_text((x, baseline), line, fontsize=size, fontname=fontname, color=color)
        baseline += size * 1.2


def page_marks(page, *, identity=False):
    page.draw_rect(pdf.Rect(5, 5, 607, 787), color=RED, width=2)
    page.draw_rect(pdf.Rect(6, 6, 606, 27), color=RED, fill=RED)
    heading = (
        "SYNTHETIC TEST DOCUMENT - NOT VALID ID"
        if identity
        else "SYNTHETIC TEST DOCUMENT - DEMO ONLY - NOT FOR FILING"
    )
    text(page, (10, 10, 602, 25), heading, 10, bold=True, color=(1, 1, 1), align=1)
    text(
        page,
        (18, 767, 594, 782),
        f"FICTIONAL / TEST ONLY | {CASE['case_reference']} | NO REAL PERSON OR VALID CREDENTIAL",
        7.5,
        color=RED,
        align=1,
    )


def field(page, regions, key, rectangle, value, *, size=11, kind="text", bold=False):
    text(page, rectangle, money(value) if kind == "money" else value, size, bold=bold, color=BLUE)
    regions[key] = {"page": page.number, "rect": list(rectangle), "kind": kind, "expected": value}


def finish(document, title):
    document.set_metadata(
        {
            "title": title,
            "author": "Filewize Synthetic Test Fixtures",
            "subject": "Held-out fictional intake fixture; not training, filing or identity proof",
            "keywords": "SYNTHETIC, DEMO, TEST ONLY, NOT VALID ID, NOT FOR FILING",
        }
    )
    data = document.tobytes(garbage=4, deflate=True, no_new_id=True)
    document.close()
    return data


def state_return():
    doc, regions = pdf.open(), {}
    page = doc.new_page(width=612, height=792)
    page_marks(page)
    text(page, (38, 45, 574, 80), "2025 DEMO STATE RETURN", 23, bold=True)
    text(page, (38, 86, 574, 104), CASE["jurisdiction"], 13, bold=True)
    text(
        page,
        (38, 109, 574, 144),
        "A completed fictional-jurisdiction intake fixture, NOT any real state's tax return.\n"
        "All amounts and the illustrative calculation below are authored test data.",
        10,
    )
    page.draw_rect(pdf.Rect(35, 154, 577, 300), color=None, fill=PALE)
    for label, top in (("TAXPAYER", 165), ("INVALID TEST TAXPAYER ID", 202), ("ADDRESS", 239)):
        text(page, (47, top, 300, top + 14), label, 8, bold=True, color=MUTED)
    field(page, regions, "name", (47, 180, 400, 200), CASE["name"], size=14, bold=True)
    field(page, regions, "taxpayer_id", (47, 217, 300, 237), CASE["taxpayer_id"])
    field(
        page, regions, "address", (47, 254, 550, 287), f"{CASE['street']}\n{CASE['city_state_zip']}"
    )
    text(page, (38, 313, 574, 335), "Filing status: SINGLE | Jurisdiction code: ZZ (fictional)", 11)
    text(page, (38, 342, 574, 362), "ILLUSTRATIVE STATE CALCULATION - USD", 12, bold=True)
    rows = (
        ("wages_cents", "1. W-2 wages / total income"),
        ("state_deduction_cents", "2. Authored demo deduction (not agency tax law)"),
        ("state_taxable_cents", "3. Demo taxable income (line 1 minus line 2)"),
        ("state_tax_cents", "4. Illustrative tax: line 3 x 4.00%"),
        ("state_withholding_cents", "5. State withholding from W-2 box 17"),
        ("state_refund_cents", "6. Requested demo refund (line 5 minus line 4)"),
    )
    for i, (key, label) in enumerate(rows):
        top = 371 + i * 36
        if i % 2 == 0:
            page.draw_rect(pdf.Rect(36, top - 3, 576, top + 29), color=None, fill=PALE)
        text(page, (44, top, 437, top + 26), label, 10, bold=i == 5)
        field(
            page,
            regions,
            key,
            (448, top, 567, top + 24),
            CASE[key],
            kind="money",
            size=12,
            bold=i == 5,
        )
    text(
        page,
        (38, 603, 574, 648),
        "Payment method: NONE. No bank, routing or account credentials are supplied.\n"
        "Unsigned test fixture. No legal filing, refund entitlement or hold release is asserted.",
        10,
    )
    text(
        page,
        (38, 665, 574, 735),
        f"Case: {CASE['case_reference']}\n"
        "Supporting evidence: 2025 W-2 employee/state copy and two-page Filewize specimen ID.\n"
        "The ID is deliberately invalid and cannot establish identity ownership.\n"
        "Synthetic-only test project: never real human taxpayer documents.",
        9,
    )
    return finish(doc, "John Watson - fictional 2025 state return - NOT FOR FILING"), regions


def w2_return(source):
    if sha256(source) != SOURCE_SHA256:
        raise ValueError("Admitted W-2 template checksum mismatch")
    original = pdf.open(stream=source, filetype="pdf")
    selected = original[7]
    original_text = normalize(selected.get_text())
    if "Copy 2" not in original_text or "2025" not in original_text:
        raise ValueError("Expected admitted employee/state copy on source page8")
    rectangles = {}
    for widget in selected.widgets() or []:
        match = re.search(r"\.f2_(\d+)\[0\]$", widget.field_name)
        if match:
            rectangles[int(match.group(1))] = pdf.Rect(widget.rect)
    doc, regions = pdf.open(), {}
    page = doc.new_page(width=612, height=792)
    # Import the original static template, not interactive widgets or their answer values.
    page.show_pdf_page(page.rect, original, 7)
    values = {
        1: ("taxpayer_id", CASE["taxpayer_id"], "text"),
        2: ("employer_id", CASE["employer_id"], "text"),
        3: (
            "employer",
            f"{CASE['employer']}\n{CASE['employer_street']}\n{CASE['city_state_zip']}",
            "text",
        ),
        4: ("case_reference", CASE["case_reference"], "text"),
        5: ("first_name", "John", "text"),
        6: ("last_name", "Watson", "text"),
        8: ("address", f"{CASE['street']}\n{CASE['city_state_zip']}", "text"),
        9: ("wages_cents", CASE["wages_cents"], "money"),
        10: ("federal_withholding_cents", CASE["federal_withholding_cents"], "money"),
        11: ("social_security_wages_cents", CASE["wages_cents"], "money"),
        12: ("social_security_tax_cents", CASE["social_security_tax_cents"], "money"),
        13: ("medicare_wages_cents", CASE["wages_cents"], "money"),
        14: ("medicare_tax_cents", CASE["medicare_tax_cents"], "money"),
        29: ("jurisdiction_code", CASE["jurisdiction_code"], "text"),
        30: ("employer_state_id", "DEMO-EMP-000", "text"),
        33: ("state_wages_cents", CASE["wages_cents"], "money"),
        35: ("state_withholding_cents", CASE["state_withholding_cents"], "money"),
    }
    for number, (key, value, kind) in values.items():
        rect = rectangles[number]
        # Tiny official single-line fields require a baseline, not a wrapped textbox.
        if rect.height < 15:
            rendered = money(value) if kind == "money" else value
            if pdf.get_text_length(rendered, fontname="helv", fontsize=9) > rect.width - 2:
                raise ValueError(f"W-2 field width overflow: {key}")
            page.insert_text(
                (rect.x0 + 1, rect.y1 - 2), rendered, fontsize=9, fontname="helv", color=BLUE
            )
            regions[key] = {
                "page": 0,
                "rect": list(rect),
                "kind": kind,
                "expected": value,
            }
        else:
            field(page, regions, key, rect, value, size=10, kind=kind)
    original.close()
    page_marks(page)
    text(page, (38, 391, 574, 427), "SYNTHETIC - NOT FOR FILING", 25, bold=True, color=RED)
    text(
        page, (38, 444, 574, 471), "FICTIONAL EMPLOYEE: JOHN WATSON | TAX YEAR 2025", 13, bold=True
    )
    text(
        page,
        (38, 486, 574, 553),
        "All-zero SSN/EIN and ZZ/00000 are deliberately INVALID test values.\n"
        "ZZ denotes Filewize Demo Territory, not a real state or tax agency.\n"
        "All populated values were authored for this held-out intake fixture.\n"
        "Unused boxes are intentionally blank; no bank credentials are present.",
        11,
    )
    text(
        page,
        (38, 580, 574, 660),
        "SOURCE ATTRIBUTION: Internal Revenue Service, official 2025 Form W-2,\n"
        "employee/state Copy 2 (page 8 of the acquired 11-page blank PDF).\n"
        f"{SOURCE_URL}\n"
        "IRS reuse policy: irs.gov/about-irs/use-of-content-from-irsgov\n"
        "Official blank layout reused with fictional entries; no IRS endorsement.",
        9,
    )
    return finish(doc, "John Watson - 2025 W-2 state copy - SYNTHETIC NOT FOR FILING"), regions


def specimen_id():
    doc, regions = pdf.open(), {}
    for side in ("FRONT", "BACK"):
        page = doc.new_page(width=612, height=792)
        page_marks(page, identity=True)
        text(page, (38, 52, 574, 87), f"FILEWIZE SPECIMEN ID / {side}", 21, bold=True)
        text(
            page,
            (38, 95, 574, 129),
            "A custom fictional test layout. Not a replica of any government ID.",
            11,
        )
        page.draw_rect(pdf.Rect(36, 152, 576, 557), color=RED, fill=PALE, width=3)
        text(
            page,
            (50, 165, 562, 201),
            "SYNTHETIC TEST DOCUMENT - NOT VALID ID",
            15,
            bold=True,
            color=RED,
            align=1,
        )
        if side == "FRONT":
            page.draw_rect(pdf.Rect(55, 220, 184, 389), color=MUTED, fill=(0.89, 0.91, 0.93))
            page.draw_circle(pdf.Point(120, 262), 22, color=None, fill=(0.61, 0.65, 0.69))
            page.draw_rect(
                pdf.Rect(82, 292, 158, 337), color=None, fill=(0.61, 0.65, 0.69), radius=0.25
            )
            text(page, (59, 346, 180, 384), "NON-BIOMETRIC\nPLACEHOLDER", 9, align=1)
            text(page, (205, 217, 558, 234), "FICTIONAL HOLDER", 9, bold=True, color=MUTED)
            field(page, regions, "name", (205, 239, 556, 274), CASE["name"], size=22, bold=True)
            field(
                page,
                regions,
                "address",
                (205, 281, 556, 322),
                f"{CASE['street']}\n{CASE['city_state_zip']}",
                size=12,
            )
            text(page, (205, 339, 556, 359), "DOB: 01 Jan 1990 (authored fictional value)", 10)
            field(
                page,
                regions,
                "specimen_id",
                (205, 370, 556, 395),
                CASE["specimen_id"],
                size=13,
                bold=True,
            )
            text(page, (55, 417, 558, 438), "INVALID TEST TAXPAYER REFERENCE", 9, bold=True)
            field(page, regions, "taxpayer_id", (55, 442, 400, 468), CASE["taxpayer_id"], size=17)
        else:
            text(page, (56, 221, 556, 245), "HOLDER AND MATCHING TEST REFERENCE", 10, bold=True)
            field(page, regions, "back_name", (56, 256, 556, 285), CASE["name"], size=20, bold=True)
            field(
                page, regions, "back_specimen_id", (56, 302, 556, 329), CASE["specimen_id"], size=15
            )
            field(
                page,
                regions,
                "back_address",
                (56, 347, 556, 393),
                f"{CASE['street']}\n{CASE['city_state_zip']}",
                size=12,
            )
            text(
                page,
                (56, 417, 556, 471),
                "NO BARCODE. NO MACHINE-READABLE ZONE. NO SECURITY SEAL.\n"
                "These are deliberately absent. No scannable identity credential exists.",
                10,
            )
        text(
            page,
            (54, 493, 560, 542),
            "ISSUER: Filewize Synthetic Test Lab - NOT a government.\n"
            "Not a driver's license, state ID, identity proof or ownership assertion.",
            10,
            bold=True,
        )
        text(
            page,
            (38, 592, 574, 671),
            f"CASE: {CASE['case_reference']} | Scenario tax year: 2025\n"
            "Front and back are two pages of ONE specimen, not separate identity evidence.\n"
            "No genuine agency seal, real-person photo, signature or barcode is used.\n"
            "Synthetic-only test project: never real human taxpayer documents.",
            10,
        )
    return finish(doc, "John Watson - FRONT and BACK - SPECIMEN NOT VALID ID"), regions


def verify(data, regions, pages):
    if not data.startswith(b"%PDF-"):
        raise ValueError("Output is not PDF")
    observed = {}
    with pdf.open(stream=data, filetype="pdf") as doc:
        if len(doc) != pages or doc.is_encrypted or doc.embfile_count():
            raise ValueError("Unexpected pages, encryption or embedded files")
        for page in doc:
            content = page.get_text()
            if "SYNTHETIC" not in content or not any(
                marker in content for marker in ("NOT FOR FILING", "NOT VALID ID")
            ):
                raise ValueError("Missing conspicuous per-page test marking")
            if list(page.widgets() or []) or list(page.annots() or []):
                raise ValueError("Outputs must be flattened, without interactive annotations")
        for key, region in regions.items():
            actual = normalize(doc[region["page"]].get_textbox(pdf.Rect(region["rect"])))
            if region["kind"] == "money":
                actual = int(Decimal(actual.replace(",", "")) * 100)
            if actual != (
                region["expected"] if region["kind"] == "money" else normalize(region["expected"])
            ):
                raise ValueError(f"Rendered field mismatch for {key}: {actual!r}")
            observed[key] = actual
    return observed


def verify_consistency(state, w2, identity):
    if not (
        state["name"]
        == f"{w2['first_name']} {w2['last_name']}"
        == identity["name"]
        == identity["back_name"]
        and state["address"] == w2["address"] == identity["address"] == identity["back_address"]
        and state["taxpayer_id"] == w2["taxpayer_id"] == identity["taxpayer_id"]
        and state["wages_cents"] == w2["wages_cents"] == w2["state_wages_cents"]
        and state["state_withholding_cents"] == w2["state_withholding_cents"]
        and identity["specimen_id"] == identity["back_specimen_id"]
        and state["wages_cents"] - state["state_deduction_cents"] == state["state_taxable_cents"]
        and state["state_taxable_cents"] * 4 == state["state_tax_cents"] * 100
        and state["state_withholding_cents"] - state["state_tax_cents"]
        == state["state_refund_cents"]
    ):
        raise ValueError("Cross-document identity/financial consistency failed")


def build(template, output, manifest, review):
    for path in (output, manifest.parent, review):
        if path.exists():
            raise FileExistsError(f"Refusing to overwrite fixture/review path: {path}")
    documents = (state_return(), w2_return(template.read_bytes()), specimen_id())
    observations = [
        verify(data, regions, pages)
        for (data, regions), pages in zip(documents, (1, 1, 2), strict=True)
    ]
    verify_consistency(*observations)
    output.mkdir(parents=True)
    manifest.parent.mkdir(parents=True)
    review.mkdir(parents=True)
    files, thumbnails = [], []
    for name, (data, regions), observed in zip(FILENAMES, documents, observations, strict=True):
        path = output / name
        path.write_bytes(data)
        with pdf.open(path) as doc:
            for number, page in enumerate(doc, 1):
                preview = review / f"{path.stem}-page-{number}.png"
                page.get_pixmap(matrix=pdf.Matrix(1.5, 1.5), alpha=False).save(preview)
                with Image.open(preview) as image:
                    image.thumbnail((459, 594))
                    thumbnails.append(image.copy())
            files.append(
                {
                    "path": str(path),
                    "sha256": sha256(data),
                    "bytes": len(data),
                    "pages": len(doc),
                    "rendered_field_observations": observed,
                    "developer_expected_regions": regions,
                }
            )
    sheet = Image.new("RGB", (938, 1208), "white")
    draw = ImageDraw.Draw(sheet)
    for index, image in enumerate(thumbnails):
        x, y = 10 + (index % 2) * 469, 10 + (index // 2) * 604
        sheet.paste(image, (x, y))
        draw.rectangle((x, y, x + image.width, y + image.height), outline="#cccccc")
    sheet.save(review / "contact-sheet.png")
    result = {
        "audience": "DEVELOPER ONLY: keep this manifest/expected values out of agent uploads",
        "partition": "held-out end-to-end intake fixtures; EXCLUDED FROM TRAINING",
        "case": CASE,
        "live_case_or_persona_identity_binding": None,
        "basis": "New explicitly authored coherent case, NOT renamed/joined public persons",
        "source": {
            "url": SOURCE_URL,
            "sha256": SOURCE_SHA256,
            "source_page": 8,
            "copy": "Copy2 employee state/city/local tax return",
            "acquisition": "previously approved",
            "rights": "IRS employee-created content; requested credit; no endorsement",
            "rights_url": "https://www.irs.gov/about-irs/use-of-content-from-irsgov",
            "custom_layouts": (
                "State return and specimenID authored by Filewize; no real jurisdiction"
            ),
            "no_link_to_other_datasets": "No IRS aggregate/IDNet/scenario JSON/person-row linkage",
        },
        "script_sha256": sha256(Path(__file__).read_bytes()),
        "authoring_runtime": {"pymupdf": pdf.VersionBind},
        "files": files,
        "upload_order": list(FILENAMES),
        "expected_observations": [
            "Authored USD wages60000, state withholding2400, illustrative tax1800/refund600",
            "All-zero tax identifiers and ZZ/00000 are intentionally invalid",
            "SpecimenID front/back match; NOT identity proof, real ID or an ownership label",
            "No adjudicated fraud label, model probability or authority to release holds",
        ],
        "limitations": [
            "Portal acceptance, OCR extraction, agent execution and model accuracy NOT tested",
            "No cloud upload/job/training; local render/extraction checks only",
            "Do not upload this manifest or review PNGs; upload ONLY the three PDFs",
            "Synthetic-only test project: never real human taxpayer documents",
        ],
    }
    manifest.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--w2-template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    args = parser.parse_args()
    result = build(args.w2_template, args.output, args.manifest, args.review)
    for entry in result["files"]:
        print(f"{Path(entry['path']).name}: {entry['pages']}page(s), {entry['bytes']}B")


if __name__ == "__main__":
    main()
