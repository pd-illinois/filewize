"""Build a plain one-state synthetic 2025 W-2 for John Watson (sample use only).

Unlike the v2 fixture, this page has no explanatory text and no empty second state row,
so OCR sees exactly one box 15-17 entry. All identifiers are intentionally invalid.
"""

import argparse
from pathlib import Path

import pymupdf as pdf

from ml.data_sources.build_watson_upload_samples import finish, money, sha256

OUTPUT = Path("samples/taxpayer-upload/john-watson-pa-2025-v3/john-watson-2025-w2-pa-simple.pdf")
INK, LABEL, LINE = (0, 0, 0), (0.3, 0.3, 0.3), (0.2, 0.2, 0.2)
WAGES = 6_000_000
VALUES = {
    "a": ("a  Employee's social security number", "111-11-1111", (36, 70, 330, 100)),
    "b": ("b  Employer identification number (EIN)", "00-0000000", (36, 100, 330, 130)),
    "c": (
        "c  Employer's name, address, and ZIP code",
        "FICTIONAL EXAMPLE WORKS (TEST)\n200 SYNTHETIC TEST RD\nDEMO TOWN, PA 00000",
        (36, 130, 330, 190),
    ),
    "d": ("d  Control number", "FW-PA-JW-2025-V3", (36, 190, 330, 220)),
    "e1": ("e  Employee's first name and initial", "JOHN", (36, 220, 183, 250)),
    "e2": ("Last name", "WATSON", (183, 220, 330, 250)),
    "f": (
        "f  Employee's address and ZIP code",
        "221B BAKER STREET\nLONDON, PA 18042",
        (36, 250, 330, 310),
    ),
    "1": ("1  Wages, tips, other compensation", money(WAGES), (330, 70, 453, 100)),
    "2": ("2  Federal income tax withheld", money(720_000), (453, 70, 576, 100)),
    "3": ("3  Social security wages", money(WAGES), (330, 100, 453, 130)),
    "4": ("4  Social security tax withheld", money(372_000), (453, 100, 576, 130)),
    "5": ("5  Medicare wages and tips", money(WAGES), (330, 130, 453, 160)),
    "6": ("6  Medicare tax withheld", money(87_000), (453, 130, 576, 160)),
    "7": ("7  Social security tips", "", (330, 160, 453, 190)),
    "8": ("8  Allocated tips", "", (453, 160, 576, 190)),
    "10": ("10  Dependent care benefits", "", (453, 190, 576, 220)),
    "11": ("11  Nonqualified plans", "", (330, 190, 453, 220)),
    "12a": ("12a", "", (453, 220, 576, 250)),
    "13": ("13  Statutory / Retirement / Sick pay", "", (330, 220, 453, 250)),
    "12b": ("12b", "", (453, 250, 576, 280)),
    "14": ("14  Other", "", (330, 250, 453, 310)),
    "12c": ("12c", "", (453, 280, 576, 310)),
}
STATE_ROW = (
    ("15  State", "PA", (36, 310, 76, 350)),
    ("Employer's state ID number", "00000000", (76, 310, 176, 350)),
    ("16  State wages, tips, etc.", money(WAGES), (176, 310, 276, 350)),
    ("17  State income tax", money(240_000), (276, 310, 376, 350)),
    ("18  Local wages", "", (376, 310, 446, 350)),
    ("19  Local income tax", "", (446, 310, 516, 350)),
    ("20  Locality name", "", (516, 310, 576, 350)),
)


def box(page, label, value, rect, value_size=10):
    r = pdf.Rect(rect)
    page.draw_rect(r, color=LINE, width=0.6)
    page.insert_text((r.x0 + 3, r.y0 + 8), label, fontsize=5.8, fontname="helv", color=LABEL)
    for index, line in enumerate(str(value).split("\n") if value else []):
        page.insert_text(
            (r.x0 + 4, r.y0 + 21 + index * 12),
            line,
            fontsize=value_size,
            fontname="helv",
            color=INK,
        )


def build():
    doc = pdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((36, 50), "W-2", fontsize=22, fontname="hebo", color=INK)
    page.insert_text((84, 50), "Wage and Tax Statement", fontsize=13, fontname="hebo", color=INK)
    page.insert_text((470, 50), "2025", fontsize=22, fontname="hebo", color=INK)
    page.insert_text((36, 63), "Copy 2 - To be filed with employee's state, city, or local income "
                     "tax return", fontsize=6.5, fontname="helv", color=LABEL)
    for label, value, rect in VALUES.values():
        box(page, label, value, rect)
    for label, value, rect in STATE_ROW:
        box(page, label, value, rect)
    page.insert_text(
        (36, 374),
        "Department of the Treasury - Internal Revenue Service",
        fontsize=6.5,
        fontname="helv",
        color=LABEL,
    )
    page.insert_text(
        (188, 780),
        "SAMPLE - SYNTHETIC TEST DATA - NOT FOR FILING",
        fontsize=7.5,
        fontname="helv",
        color=LABEL,
    )
    return finish(doc, "John Watson - 2025 PA W2 (simple) - SAMPLE")


def verify(data):
    doc = pdf.open(stream=data, filetype="pdf")
    page_text = doc[0].get_text()
    expected = ("2025", "JOHN", "WATSON", "60,000.00", "7,200.00", "2,400.00", "00000000")
    missing = [value for value in expected if value not in page_text]
    states = [w for w in page_text.split() if w == "PA"]
    if len(doc) != 1 or missing or len(states) != 3:
        raise ValueError(f"Unexpected W-2 content: pages={len(doc)} missing={missing}")
    doc.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    data = build()
    verify(data)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(data)
    print(f"{args.output} sha256={sha256(data)}")


if __name__ == "__main__":
    main()
