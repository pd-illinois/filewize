import hashlib
import json
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from filewize.errors import CaseError
from filewize.id_extraction import (
    ExpectedIdentity,
    IdAnalyzerUnavailable,
    extract_id_document,
    result_evidence_text,
    result_id_for,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-bytes"
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
EXPECTED = ExpectedIdentity(
    first_name="Sample",
    last_name="Person",
    date_of_birth=date(1980, 1, 2),
    address="1 Test Street Harrisburg PA 17101",
    document_number="99 999 999",
)


def field(value, confidence=0.95, kind="valueString"):
    return {kind: value, "content": value, "confidence": confidence}


def license_analysis(**overrides):
    fields = {
        "FirstName": field("Sample"),
        "LastName": field("Person"),
        "DateOfBirth": field("1980-01-02", kind="valueDate"),
        "DateOfExpiration": field("2030-05-06", kind="valueDate"),
        "DocumentNumber": field("99 999 999"),
        "Address": field("1 Test Street, Harrisburg, PA 17101"),
    }
    for key, value in overrides.items():
        if value is None:
            fields.pop(key, None)
        else:
            fields[key] = value
    return {"documents": [{"docType": "idDocument.driverLicense", "fields": fields}]}


class Fake:
    def __init__(self, analysis=None, error=None):
        self.analysis, self.error, self.calls = analysis, error, 0

    def analyze(self, content, content_type):
        self.calls += 1
        if self.error:
            raise self.error
        return self.analysis


def run(
    analysis=None,
    error=None,
    content=PNG,
    content_type="image/png",
    expected=EXPECTED,
    case_input_version="rev-1",
    waiver=frozenset(),
):
    return extract_id_document(
        content=content,
        content_type=content_type,
        document_id=uuid4(),
        case_id=uuid4(),
        analyzer=Fake(analysis, error),
        expected=expected,
        case_input_version=case_input_version,
        now=NOW,
        specimen_waiver_sha256=waiver,
    )


def test_consistent_extraction_is_complete_but_not_authenticity():
    result, values = run(license_analysis())
    assert result.status == "complete"
    assert result.mismatch_codes == [] and result.missing_fields == []
    assert result.review_recommendation == "none_additional"
    assert result.authenticity_established is False
    assert values is not None and values.name == "Sample Person"


def test_agent_safe_result_has_no_extracted_values_or_repr_leak():
    result, values = run(license_analysis())
    dumped = json.dumps(result.model_dump(mode="json"))
    for secret in ("Sample", "Person", "1980", "99 999", "Test Street", "2030-05-06"):
        assert secret not in dumped
    assert "Sample" not in repr(values) and "Sample" not in repr(EXPECTED)


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"LastName": field("Other")}, "name_mismatch"),
        ({"DateOfBirth": field("1981-01-02", kind="valueDate")}, "date_of_birth_mismatch"),
        ({"Address": field("9 Elsewhere Rd, Erie, PA 16501")}, "address_mismatch"),
        ({"DocumentNumber": field("11 111 111")}, "document_number_mismatch"),
        ({"DateOfExpiration": field("2026-12-03", kind="valueDate")}, "document_expired"),
    ],
)
def test_mismatches_route_to_examiner_review(override, code):
    result, _ = run(license_analysis(**override))
    assert code in result.mismatch_codes
    assert result.review_recommendation == "examiner_review"


def test_expiry_on_current_day_is_not_expired():
    result, _ = run(license_analysis(DateOfExpiration=field("2026-12-04", kind="valueDate")))
    assert "document_expired" not in result.mismatch_codes


@pytest.mark.parametrize(
    "missing", ["FirstName", "DateOfBirth", "DateOfExpiration", "DocumentNumber"]
)
def test_missing_required_field_is_inconclusive(missing):
    result, _ = run(license_analysis(**{missing: None}))
    assert result.status == "inconclusive"
    assert result.review_recommendation == "examiner_review"
    assert result.missing_fields


def test_low_confidence_required_field_is_inconclusive():
    result, _ = run(license_analysis(DateOfBirth=field("1980-01-02", 0.4, "valueDate")))
    assert result.status == "inconclusive"
    assert "date_of_birth_low_confidence" in result.reason_codes
    assert result.fields["date_of_birth"].low_confidence


LOW_ANALYSIS = {
    "DateOfBirth": field("1980-01-02", 0.76, "valueDate"),
    "DocumentNumber": field("99 999 999", 0.71),
    "Address": field("1 Test Street, Harrisburg, PA 17101", 0.65),
}
ALLOWLIST = frozenset({hashlib.sha256(PNG).hexdigest()})


def test_specimen_waiver_accepts_low_readings_for_an_allowlisted_upload_and_labels_them():
    result, _ = run(license_analysis(**LOW_ANALYSIS), waiver=ALLOWLIST)
    assert result.status == "complete"
    assert result.waived_fields == ["date_of_birth", "document_number", "address"]
    assert "demo_specimen_waiver" in result.reason_codes
    assert not any(code.endswith("_low_confidence") for code in result.reason_codes)
    assert result.fields["document_number"].low_confidence
    assert result.authenticity_established is False
    assert "demo_specimen_waiver=address:0.65,date_of_birth:0.76,document_number:0.71" in (
        result_evidence_text(result)
    )


def test_same_low_readings_without_an_allowlisted_digest_stay_inconclusive():
    for waiver in (frozenset(), frozenset({"0" * 64})):
        result, _ = run(license_analysis(**LOW_ANALYSIS), waiver=waiver)
        assert result.status == "inconclusive" and result.waived_fields == []
        assert "document_number_low_confidence" in result.reason_codes
        assert "demo_specimen_waiver" not in result_evidence_text(result)


@pytest.mark.parametrize(
    "override",
    [
        {"LastName": field("Other")},
        {"DateOfExpiration": field("2026-12-03", kind="valueDate")},
        {"DocumentNumber": None},
        {"DateOfExpiration": None},
    ],
)
def test_specimen_waiver_never_covers_mismatch_expiry_or_missing_fields(override):
    analysis = license_analysis(**(LOW_ANALYSIS | override))
    result, _ = run(analysis, waiver=ALLOWLIST)
    assert result.status == "inconclusive" or result.mismatch_codes
    assert result.review_recommendation == "examiner_review"


def test_specimen_waiver_changes_the_result_id():
    case, document = uuid4(), uuid4()
    digest = "a" * 64
    assert result_id_for(case, document, digest, "rev-1") != result_id_for(
        case, document, digest, "rev-1", True
    )


def test_missing_confidence_is_treated_as_low():
    result, _ = run(license_analysis(DocumentNumber={"valueString": "99 999 999"}))
    assert result.status == "inconclusive"


def test_missing_confidence_on_one_name_part_is_low():
    result, _ = run(license_analysis(FirstName={"valueString": "Sample"}))
    assert result.status == "inconclusive"
    assert "name_low_confidence" in result.reason_codes


@pytest.mark.parametrize("bad", [7, -0.5, "high", True])
def test_malformed_confidence_fails_closed_as_low(bad):
    result, _ = run(license_analysis(DocumentNumber=field("99 999 999", bad)))
    assert result.status == "inconclusive"
    assert "document_number_low_confidence" in result.reason_codes


def test_document_number_digit_order_must_match():
    result, _ = run(
        license_analysis(DocumentNumber=field("999 99 999")),
        expected=ExpectedIdentity(
            first_name="Sample",
            last_name="Person",
            date_of_birth=date(1980, 1, 2),
            document_number="99 999 999",
        ),
    )
    assert "document_number_mismatch" not in result.mismatch_codes
    reordered, _ = run(
        license_analysis(DocumentNumber=field("12 34")),
        expected=ExpectedIdentity(
            first_name="Sample",
            last_name="Person",
            date_of_birth=date(1980, 1, 2),
            document_number="34 12",
        ),
    )
    assert "document_number_mismatch" in reordered.mismatch_codes


def test_swapped_first_and_last_name_is_a_mismatch():
    result, _ = run(license_analysis(FirstName=field("Person"), LastName=field("Sample")))
    assert "name_mismatch" in result.mismatch_codes
    assert result.review_recommendation == "examiner_review"


def test_middle_name_in_first_name_field_still_matches():
    result, _ = run(license_analysis(FirstName=field("Sample Middle")))
    assert "name_mismatch" not in result.mismatch_codes


def test_expected_identity_requires_both_names():
    with pytest.raises(ValueError):
        ExpectedIdentity(first_name="Sample", last_name=" ", date_of_birth=date(1980, 1, 2))


def test_low_confidence_address_needs_review_but_stays_complete():
    result, _ = run(license_analysis(Address=field("1 Test Street", 0.3)))
    assert result.status == "complete"
    assert "address_low_confidence" in result.reason_codes
    assert result.review_recommendation == "examiner_review"


def test_unexpected_document_number_is_not_compared_and_needs_review():
    expected = ExpectedIdentity(
        first_name="Sample", last_name="Person", date_of_birth=date(1980, 1, 2)
    )
    result, _ = run(license_analysis(), expected=expected)
    assert "document_number_not_compared" in result.reason_codes
    assert "address_not_compared" in result.reason_codes
    assert result.review_recommendation == "examiner_review"


def test_unexpected_date_of_birth_is_not_compared_and_needs_review():
    expected = ExpectedIdentity(first_name="Sample", last_name="Person")
    result, _ = run(license_analysis(), expected=expected)
    assert "date_of_birth_not_compared" in result.reason_codes
    assert result.review_recommendation == "examiner_review"


def test_result_id_changes_with_case_input_version():
    document_id, case_id = uuid4(), uuid4()

    def result_id(version):
        return extract_id_document(
            content=PNG,
            content_type="image/png",
            document_id=document_id,
            case_id=case_id,
            analyzer=Fake(license_analysis()),
            expected=EXPECTED,
            case_input_version=version,
            now=NOW,
        )[0].result_id

    assert result_id("rev-1") == result_id("rev-1")
    assert result_id("rev-1") != result_id("rev-2")


def test_missing_address_alone_does_not_block_completion():
    result, _ = run(license_analysis(Address=None))
    assert result.status == "complete"
    assert "address_missing" in result.reason_codes


def test_non_license_document_is_unsupported_not_fraud():
    analysis = {"documents": [{"docType": "idDocument.passport", "fields": {}}]}
    result, values = run(analysis)
    assert result.status == "unsupported" and values is None
    assert result.document_type_detected == "other"
    assert result.review_recommendation == "examiner_review"
    assert run({"documents": []})[0].reason_codes == ["document_type_not_detected"]


@pytest.mark.parametrize("error", [IdAnalyzerUnavailable(), TimeoutError(), RuntimeError("secret")])
def test_analyzer_failure_fails_closed_without_leaking(error):
    result, values = run(error=error)
    assert result.status == "unavailable" and values is None
    assert result.review_recommendation == "assisted_route"
    assert "secret" not in json.dumps(result.model_dump(mode="json"))


def test_malformed_provider_response_fails_closed():
    result, values = run({"documents": [{"docType": "idDocument.driverLicense", "fields": 7}]})
    assert result.status == "unavailable" and values is None


@pytest.mark.parametrize(
    ("content", "content_type", "code"),
    [
        (b"", "image/png", "document_size_invalid"),
        (b"not a png", "image/png", "document_format_invalid"),
        (PNG, "text/plain", "document_format_invalid"),
    ],
)
def test_invalid_input_is_rejected_before_analysis(content, content_type, code):
    analyzer = Fake(license_analysis())
    with pytest.raises(CaseError) as raised:
        extract_id_document(
            content=content,
            content_type=content_type,
            document_id=uuid4(),
            case_id=uuid4(),
            analyzer=analyzer,
            expected=EXPECTED,
            case_input_version="rev-1",
            now=NOW,
        )
    assert raised.value.code == code and analyzer.calls == 0


def test_result_is_deterministic_for_same_inputs():
    document_id, case_id = uuid4(), uuid4()
    args = dict(
        content=PNG,
        content_type="image/png",
        document_id=document_id,
        case_id=case_id,
        analyzer=Fake(license_analysis()),
        expected=EXPECTED,
        case_input_version="rev-1",
        now=NOW,
    )
    assert extract_id_document(**args)[0].result_id == extract_id_document(**args)[0].result_id


def test_specimen_allowlist_needs_simulation_flag_and_valid_digests():
    from filewize.config import Settings
    from filewize.release_facts import release_policy

    digest = "AB" * 32
    both = {"simulation_enabled": True, "demo_specimen_waiver_enabled": True}
    on = Settings(_env_file=None, demo_specimen_sha256=f" {digest} ,", **both)
    assert on.specimen_waiver_digests == {digest.lower()}
    assert release_policy(on).allow_demo_specimen_waiver
    for off in (
        Settings(_env_file=None, demo_specimen_sha256=digest, simulation_enabled=True),
        Settings(_env_file=None, demo_specimen_sha256=digest, demo_specimen_waiver_enabled=True),
        Settings(_env_file=None, **both),
    ):
        assert off.specimen_waiver_digests == frozenset()
        assert not release_policy(off).allow_demo_specimen_waiver
    with pytest.raises(ValueError):
        Settings(_env_file=None, demo_specimen_sha256="not-a-digest", **both)
