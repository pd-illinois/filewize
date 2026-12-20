import json
from pathlib import Path, PureWindowsPath

import pytest

samples = pytest.importorskip(
    "ml.data_sources.build_watson_pa_v2",
    reason="Optional PDF-authoring tools are required for held-out fixture verification",
    exc_type=ImportError,
)


def saved_fixtures():
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads(
        (root / "ml" / "fixtures" / "john-watson-pa-2025-v2" / "manifest.json").read_text()
    )
    return [
        (
            root.joinpath(*PureWindowsPath(record["path"]).parts).read_bytes(),
            record["developer_expected_regions"],
            record["pages"],
        )
        for record in manifest["files"]
    ]


def test_actual_rendered_pa_return_rejects_old_fictional_tax_and_refund():
    pa, wage = [samples.verify(*fixture) for fixture in saved_fixtures()]
    samples.verify_consistency(pa, wage)
    pa["12. PA Tax Liability. Multiply Line 11 by 3.07%"] = 180000
    pa["29. OVERPAYMENT"] = pa["30. Refund"] = 60000
    with pytest.raises(ValueError, match="arithmetic"):
        samples.verify_consistency(pa, wage)


def test_original_2026_year_and_second_copy_are_not_hidden_in_form_content():
    data, regions, _ = saved_fixtures()[1]
    with samples.pdf.open(stream=data, filetype="pdf") as doc:
        page = doc[0]
        assert page.get_text().count("Copy 2") == 1
        assert page.get_textbox(samples.pdf.Rect(regions["tax_year"]["rect"])).strip() == "2025"
        assert not page.search_for("2026")
        assert "NOT an official 2025 form release" not in page.get_text()
        assert "PA WITHHOLDING EXPLANATION" in page.get_text()
        assert "$1,842.00" in page.get_text()
        assert "$558.00" in page.get_text()
        assert "$2,400.00" in page.get_text()


def test_revised_taxpayer_values_replace_old_values_without_changing_employer():
    pa, wage = [samples.verify(*fixture) for fixture in saved_fixtures()]
    samples.verify_consistency(pa, wage)
    assert pa["page1_Enter SSN shown first without dashes or spaces"] == "111111111"
    assert pa["page2_Enter SSN shown first without dashes or spaces"] == "111111111"
    assert wage["taxpayer_id"] == "111-11-1111"
    assert pa["page1_Use all caps to enter First Line of Address"] == "221B BAKER STREET"
    assert pa["page1_Use all caps to enter City or Post Office"] == "LONDON"
    assert pa["page1_Enter five digit Zip Code"] == "18042"
    assert wage["address"] == "221B BAKER STREET LONDON, PA 18042"
    assert wage["employer"] == (
        "FICTIONAL EXAMPLE WORKS (TEST) 200 SYNTHETIC TEST RD DEMO TOWN, PA 00000"
    )
    for data, _, _ in saved_fixtures():
        with samples.pdf.open(stream=data, filetype="pdf") as doc:
            for page in doc:
                content = page.get_text()
                assert content.count(samples.SAMPLE_FOOTER) == 1
                assert "000-00-0000" not in content
                assert "000000000" not in content
                assert "100 SYNTHETIC TEST LN" not in content
                assert "SYNTHETIC TEST DOCUMENT" not in content
                assert "SOURCE / YEAR DISCLOSURE" not in content
                assert "INVALID TEST IDS / ADDRESS" not in content
                assert not list(page.widgets() or [])
                footers = [
                    span
                    for block in page.get_text("dict")["blocks"]
                    for line in block.get("lines", [])
                    for span in line["spans"]
                    if span["text"] == samples.SAMPLE_FOOTER
                ]
                assert len(footers) == 1
                assert footers[0]["size"] <= 8
                assert footers[0]["bbox"][1] >= 765


@pytest.mark.parametrize("change", ["external-edit", "unexpected-file"])
def test_in_place_replacement_refuses_untracked_fixture_changes(tmp_path, change):
    output = tmp_path / "uploads"
    output.mkdir()
    records = []
    for name in samples.FILENAMES:
        path = output / name
        path.write_bytes(b"prior fixture")
        records.append({"path": str(path), "sha256": samples.sha256(path.read_bytes())})
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"case": samples.CASE, "files": records}))
    if change == "external-edit":
        (output / samples.FILENAMES[0]).write_bytes(b"external edit")
    else:
        (output / "do-not-touch.pdf").write_bytes(b"unrelated file")
    with pytest.raises(ValueError, match="changed|Unexpected"):
        samples.replacement_hashes(output, manifest, replace_existing=True)


def test_footer_is_mandatory_even_without_intrusive_warnings():
    doc = samples.pdf.open()
    doc.new_page()
    payload = doc.tobytes()
    doc.close()
    with pytest.raises(ValueError, match="sample footer"):
        samples.verify(payload, {}, 1)


def test_year_change_requires_explicit_authorization_before_template_processing():
    with pytest.raises(ValueError, match="authorization"):
        samples.w2(b"not-a-template", adapt_supplied_year=False)


def test_populated_template_is_not_propagated_into_another_identity():
    doc = samples.pdf.open()
    page = doc.new_page()
    widget = samples.pdf.Widget()
    widget.field_name = "Unrelated fixture"
    widget.field_type = samples.pdf.PDF_WIDGET_TYPE_TEXT
    widget.field_value = "ANOTHER SYNTHETIC SUBJECT"
    widget.rect = samples.pdf.Rect(20, 20, 300, 45)
    page.add_widget(widget)
    payload = doc.tobytes()
    doc.close()
    with pytest.raises(ValueError, match="populated"):
        samples.checked_template(payload, samples.sha256(payload))
