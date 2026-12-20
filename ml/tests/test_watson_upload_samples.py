import pytest

samples = pytest.importorskip(
    "ml.data_sources.build_watson_upload_samples",
    reason="Optional local PDF authoring tools are required for fixture verification",
    exc_type=ImportError,
)


def test_changed_rendered_amount_is_not_accepted_as_ground_truth():
    data, regions = samples.state_return()
    with samples.pdf.open(stream=data, filetype="pdf") as document:
        region = samples.pdf.Rect(regions["wages_cents"]["rect"])
        document[0].add_redact_annot(region)
        document[0].apply_redactions()
        samples.text(document[0], region, "60,001.00", 12)
        changed = document.tobytes()
    with pytest.raises(ValueError, match="Rendered field mismatch"):
        samples.verify(changed, regions, 1)


def test_identity_front_and_back_are_actual_extracted_matching_pages():
    data, regions = samples.specimen_id()
    observed = samples.verify(data, regions, 2)
    assert observed["name"] == observed["back_name"] == "John Watson"
    assert observed["specimen_id"] == observed["back_specimen_id"]
    with pytest.raises(ValueError, match="pages"):
        samples.verify(data, regions, 1)


def test_unadmitted_template_rejected_before_rendering():
    with pytest.raises(ValueError, match="checksum"):
        samples.w2_return(b"%PDF-1.7\n%%EOF")


def test_existing_output_is_never_overwritten(tmp_path):
    output = tmp_path / "existing"
    output.mkdir()
    marker = output / "user-file.txt"
    marker.write_text("preserve")
    with pytest.raises(FileExistsError):
        samples.build(
            tmp_path / "missing-template.pdf",
            output,
            tmp_path / "developer" / "manifest.json",
            tmp_path / "review",
        )
    assert marker.read_text() == "preserve"
