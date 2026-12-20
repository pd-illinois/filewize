import hashlib
import io
import json
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from ml.components.public_tax_eda.profile import (
    BANDS,
    DISCLOSURE_FORMAT,
    Workbook,
    profile_workbook,
    validate_xlsx,
)
from ml.components.public_tax_eda.review import render
from ml.data_sources.acquire_public_eda import IRS_URL, MIME, Budget, acquire


def workbook_bytes(*, row=None, extra=None):
    with io.BytesIO() as output:
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            archive.writestr(
                "[Content_Types].xml",
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Override PartName="/xl/workbook.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.'
                'spreadsheetml.sheet.main+xml"/></Types>',
            )
            archive.writestr(
                "xl/workbook.xml",
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Public table" sheetId="1" r:id="r1"/></sheets></workbook>',
            )
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="r1" Target="worksheets/sheet1.xml" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>'
                "</Relationships>",
            )
            row = row or (
                '<row r="2"><c r="A2" t="inlineStr"><is><t>00123</t></is></c>'
                '<c r="B2"><v>0</v></c><c r="C2" t="inlineStr"><is><t>**</t></is></c>'
                '<c r="D2"/><c r="E2"><f>1+2</f><v>3</v></c></row>'
            )
            archive.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{row}</sheetData></worksheet>",
            )
            if extra:
                archive.writestr(*extra)
        return output.getvalue()


def workbook(tmp_path, **kwargs):
    payload = workbook_bytes(**kwargs)
    path = tmp_path / "structural-unit-fixture.xlsx"
    path.write_bytes(payload)
    return Workbook(path, hashlib.sha256(payload).hexdigest())


def test_read_preserves_identifiers_zero_suppression_blank_and_formula_cache(tmp_path):
    book = workbook(tmp_path)
    try:
        number, cells, formulas, errors = next(book.rows(book.sheets[0]))
        assert number == 2
        assert cells == {1: "00123", 2: "0", 3: "**", 4: None, 5: "3"}
        assert formulas == {5: {"formula": "1+2", "cached_value": "3"}}
        assert not errors
    finally:
        book.close()


@pytest.mark.parametrize(
    "extra",
    [
        ("../escape.xml", "<x/>"),
        ("xl/vbaProject.bin", "not-executable"),
        ("xl/externalLinks/externalLink1.xml", "<x/>"),
        ("xl/unsafe.xml", '<!DOCTYPE x [<!ENTITY a "expanded">]><x>&a;</x>'),
    ],
)
def test_unsafe_workbook_parts_rejected_without_extraction(extra):
    with pytest.raises(ValueError):
        validate_xlsx(workbook_bytes(extra=extra))


def test_checksum_is_checked_before_workbook_parsing(tmp_path):
    path = tmp_path / "changed.xlsx"
    path.write_bytes(b"not-the-admitted-input")
    with pytest.raises(ValueError, match="checksum"):
        Workbook(path, "a" * 64)


@pytest.mark.parametrize(
    "row",
    [
        '<row r="2"><c r="A12"><v>1</v></c></row>',
        '<row r="2"><c r="A2"/><c r="A2"><v>2</v></c></row>',
        '<row r="2"><c r="A2" t="s"><v>999</v></c></row>',
    ],
)
def test_invalid_cell_coordinates_and_string_indices_fail_explicitly(tmp_path, row):
    book = workbook(tmp_path, row=row)
    try:
        with pytest.raises(ValueError):
            list(book.rows(book.sheets[0]))
    finally:
        book.close()


class Response(io.BytesIO):
    status = 200

    def __init__(self, data, *, length=None, mime=MIME):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.headers["Content-Length"] = str(len(data) if length is None else length)
        self.calls = []

    def geturl(self):
        return IRS_URL

    def read(self, size=-1):
        self.calls.append(size)
        return super().read(size)


def test_acquisition_is_bounded_checksummed_and_never_refetched(tmp_path):
    response = Response(workbook_bytes())
    opener = SimpleNamespace(open=Mock(return_value=response))
    budget = Budget()
    result = acquire(IRS_URL, tmp_path, budget, opener=opener)
    assert result["bytes"] == budget.transferred
    assert len(list((tmp_path / "raw").glob("*.xlsx"))) == 1
    with pytest.raises(FileExistsError):
        acquire(IRS_URL, tmp_path, budget, opener=opener)
    opener.open.assert_called_once()


@pytest.mark.parametrize("kind", ["oversize", "html", "truncated"])
def test_acquisition_rejects_bad_responses_without_raw_admission(tmp_path, kind):
    payload = workbook_bytes()
    response = Response(
        payload,
        length=100_000_000 if kind == "oversize" else len(payload) + (kind == "truncated"),
        mime="text/html" if kind == "html" else MIME,
    )
    budget = Budget()
    with pytest.raises(ValueError):
        acquire(IRS_URL, tmp_path, budget, opener=SimpleNamespace(open=lambda *a, **k: response))
    assert not (tmp_path / "raw").exists()
    assert not (tmp_path / "acquisition.json").exists()
    assert budget.transferred == (len(payload) if kind == "truncated" else 0)


def test_unqualified_pa_or_other_source_is_metadata_only(tmp_path):
    opener = SimpleNamespace(open=Mock())
    with pytest.raises(ValueError, match="rights-qualified"):
        acquire("https://www.pa.gov/not-admitted.xlsx", tmp_path, Budget(), opener=opener)
    opener.open.assert_not_called()


def test_shared_budget_never_reads_beyond_remaining_body_bytes():
    response = Response(b"12345678")
    budget = Budget(4)
    assert budget.read(response, 4) == b"1234"
    with pytest.raises(ValueError, match="budget"):
        budget.read(response, 1)
    assert response.calls == [4]


def public_table_fixture(*, missing_detail_band=False):
    """Source-shaped aggregate cells only; no taxpayer/claim/label fixtures."""
    from xml.sax.saxutils import escape

    def row(index, cells):
        body = []
        for column, value in cells.items():
            letters = ""
            while column:
                column, digit = divmod(column - 1, 26)
                letters = chr(65 + digit) + letters
            if value is not None:
                body.append(
                    f'<c r="{letters}{index}" t="inlineStr"><is>'
                    f"<t>{escape(str(value))}</t></is></c>"
                )
        return f'<row r="{index}">{"".join(body)}</row>'

    rows = [
        row(1, {1: "PENNSYLVANIA"}),
        row(2, {1: "Tax Year 2023"}),
        row(3, {1: "[Money amounts are in thousands of dollars]"}),
        row(4, {col: "Number of returns" for col in range(3, 166)}),
        row(5, {}),
        row(6, {col: f"-{col - 2}" for col in range(3, 166)}),
    ]
    index = 7
    for zip_group in ("0", "00123", "99999"):
        for band_index, band in enumerate(BANDS):
            cells = {col: 60 if band_index == 0 else 10 for col in range(3, 166)}
            cells.update({1: zip_group, 2: band if band_index or zip_group == "0" else None})
            if zip_group == "00123" and band_index == 1:
                cells.update({3: 0, 4: "**", 5: None})
                if missing_detail_band:
                    cells[2] = None
            rows.append(row(index, cells))
            index += 1
    rows.append(row(index, {1: "** Not shown to avoid disclosure; number rounded to nearest ten"}))
    return workbook_bytes(row="".join(rows))


def test_source_profile_keeps_totals_grains_suppression_and_blank_distinct(tmp_path):
    payload = public_table_fixture()
    path = tmp_path / "structural-table.xlsx"
    path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    first = profile_workbook(path, sha, tmp_path / "first")
    second = profile_workbook(path, sha, tmp_path / "second")
    assert first == second
    profile = json.loads((tmp_path / "first" / "profile.json").read_text())
    assert profile["data_rows"] == 21
    assert profile["ordinary_zip_groups"] == 1
    assert profile["quality_by_grain"]["zip_agi_detail"]["suppressed"] == 1
    assert profile["quality_by_grain"]["zip_agi_detail"]["blank"] == 1
    assert profile["quality_by_grain"]["zip_agi_detail"]["zero"] == 1
    reconciliations = profile["reconciliation"]["within_geography_total_vs_six_bands"]
    assert reconciliations["m002"]["incomplete_disclosure_or_blank"] == 1
    assert reconciliations["m003"]["incomplete_disclosure_or_blank"] == 1
    assert reconciliations["m001"]["different"] == 1
    assert profile["ordinary_zip_all_AGI_distributions"]["m001"]["median"] == 60
    with pytest.raises(FileExistsError):
        profile_workbook(path, sha, tmp_path / "first")


def test_missing_detail_class_is_not_silently_treated_as_another_total(tmp_path):
    payload = public_table_fixture(missing_detail_band=True)
    path = tmp_path / "structural-table.xlsx"
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="AGI class"):
        profile_workbook(path, hashlib.sha256(payload).hexdigest(), tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_actual_irs_style_encodes_withheld_zero_and_combined_nonzero_not_plain_numbers(tmp_path):
    from xml.sax.saxutils import quoteattr

    book = workbook(
        tmp_path,
        row='<row r="2"><c r="A2" s="1"><v>0</v></c>'
        '<c r="B2" s="1"><v>40</v></c><c r="C2"><v>0</v></c></row>',
        extra=(
            "xl/styles.xml",
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<numFmts><numFmt numFmtId="168" formatCode={quoteattr(DISCLOSURE_FORMAT)}/>'
            '</numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="168"/></cellXfs></styleSheet>',
        ),
    )
    try:
        assert next(book.rows(book.sheets[0]))[1] == {1: "**", 2: "** 40", 3: "0"}
    finally:
        book.close()


def test_review_derives_chart_counts_field_quality_and_escapes_source_text(tmp_path):
    payload = public_table_fixture()
    path = tmp_path / "structural-table.xlsx"
    path.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    profile_workbook(path, sha, tmp_path / "local-profile-v2")
    (tmp_path / "acquisition.json").write_text(
        json.dumps(
            {
                "sha256": sha,
                "bytes": len(payload),
                "expanded_bytes": 100000,
                "parts": 4,
                "body_bytes_transferred": len(payload),
            }
        )
    )
    (tmp_path / "source-register.json").write_text(
        json.dumps(
            {"sources": [{"source_id": "<script>unsafe()</script>", "admission": "unit-test-only"}]}
        )
    )
    (tmp_path / "compatibility.json").write_text(
        json.dumps(
            {"features": [], "readiness": "No model selected.", "after_review_decisions": []}
        )
    )
    result = render(tmp_path)
    assert sum(result["ZIP_total_return_count_histogram"].values()) == 1
    fields = {row["id"]: row for row in result["ordinary_ZIP_AGI_detail_field_quality"]}
    assert fields["m002"]["withheld"] == 1
    assert fields["m003"]["blank"] == 1
    assert fields["m001"]["published_zero"] == 1
    html = (tmp_path / "review.html").read_text()
    assert html.count("<figure>") == 3
    assert "&lt;script&gt;unsafe()&lt;/script&gt;" in html
    assert "<script>" not in html
    assert result["cloud"]["verified"] is False
    acquisition = json.loads((tmp_path / "acquisition.json").read_text())
    acquisition["sha256"] = "0" * 64
    (tmp_path / "acquisition.json").write_text(json.dumps(acquisition))
    with pytest.raises(ValueError, match="lineage mismatch"):
        render(tmp_path)
