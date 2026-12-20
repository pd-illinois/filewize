import base64
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from azure.core.exceptions import ServiceRequestError
from conftest import OTHER_TAXPAYER
from filewize.auth import Principal
from filewize.contracts import DraftClaimInformation
from filewize.document_reviews import analyze_documents, money, pa40_information

PA40 = {
    "content": (
        "PA-40 2025\nName(s)\nMAYA PATEL\n"
        "First Line of Address 400 TEST AVENUE\n"
        "9. Total PA Taxable Income. Add the positive amounts.\n9.\n72000\n"
        "13. Total PA Tax Withheld.\n13.\n3000\n"
        "29. OVERPAYMENT.\n29.\n850\n"
        "30. Refund - Amount of Line 29 you want as a check. REFUND 30. 450\n"
        "31. Credit - Amount carried forward.\n31.\n400\n"
    ),
    "tables": [
        {
            "rowCount": 2,
            "cells": [
                {"rowIndex": 0, "columnIndex": 0, "content": "City or Post Office"},
                {"rowIndex": 1, "columnIndex": 0, "content": "DEMO CITY"},
                {"rowIndex": 1, "columnIndex": 2, "content": "PA"},
                {"rowIndex": 1, "columnIndex": 3, "content": "17000"},
            ],
        }
    ],
}


def test_pa40_uses_taxable_income_and_refund_not_withholding_or_overpayment():
    assert pa40_information(PA40) == {
        "full_name": "MAYA PATEL",
        "address": "400 TEST AVENUE, DEMO CITY, PA 17000",
        "total_income_cents": 7200000,
        "state_refund_cents": 45000,
        "tax_year": 2025,
    }


def test_pa40_flattened_form_uses_page_one_name_and_address_not_next_printed_line():
    content = (
        "PA-40 Pennsylvania Income Tax Return\n2025\n"
        "Last Name PATEL\nFirst Name\nMI\nMAYA\n"
        "First Line of Address 400 TEST AVENUE Second Line of Address\n"
        "City or Post Office DEMO CITY\nState\nZIP Code\nPA\n17000\n"
        "PA-40 2025 04-25 (FI)\nName(s)\n"
        "12. PA Tax Liability. Multiply Line 11 by 3.07 percent (0.0307).\n12.\n1,842.00\n"
    )
    result = pa40_information({"content": content})
    assert result["full_name"] == "MAYA PATEL"
    assert result["address"] == "400 TEST AVENUE, DEMO CITY, PA 17000"
    label = "12. PA Tax Liability. Multiply Line 11 by 3.07 percent.\n"
    blank = pa40_information({"content": "PA-40 2025\nName(s)\n" + label})
    assert "full_name" not in blank and "address" not in blank


def test_pa40_does_not_invent_missing_values_or_treat_other_documents_as_pa40():
    assert pa40_information({"content": "W-2\nWages 72000\nRefund 850"}) == {}
    result = pa40_information({"content": "PA-40 2025\n29. OVERPAYMENT.\n29.\n850"})
    assert "state_refund_cents" not in result and "total_income_cents" not in result
    result = pa40_information({"content": "PA-40\n9. Total PA Taxable Income.\n9.\n600\n9.\n800"})
    assert "total_income_cents" not in result


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$60,000.50", 6000050),
        ("0", 0),
        ("558", 55800),
        ("1,2", None),
        ("unknown", None),
    ],
)
def test_money_preserves_cents_and_rejects_unreliable_values(value, expected):
    assert money(value) == expected


def test_azure_adapter_preserves_conflicts_and_reports_provider_failure(database, monkeypatch):
    import filewize.document_reviews as reviews

    database.settings.document_intelligence_endpoint = "https://demo.cognitiveservices.azure.com"
    client = MagicMock()
    monkeypatch.setattr(reviews, "DocumentIntelligenceClient", client)
    monkeypatch.setattr(reviews, "DefaultAzureCredential", MagicMock())
    monkeypatch.setattr(reviews.BlobQuarantine, "read_document", lambda *_: b"%PDF-sample")
    database.settings.blob_account_url = "https://demo.blob.core.windows.net"
    database.settings.quarantine_container = "quarantine"
    instance = client.return_value.__enter__.return_value
    instance.begin_analyze_document.return_value.result.return_value.as_dict.side_effect = [
        PA40,
        {**PA40, "content": PA40["content"].replace("72000", "90000")},
    ]
    info, warnings, sources = analyze_documents(
        database.settings,
        [
            {"document_type": "pa40", "content_type": "application/pdf"},
            {"document_type": "pa40", "content_type": "application/pdf"},
        ],
    )
    assert info.total_income_cents is None
    assert info.state_refund_cents == 45000
    assert "total_income_cents" not in sources
    assert any("Conflicting total income" in warning for warning in warnings)
    instance.begin_analyze_document.side_effect = ServiceRequestError("sensitive provider details")
    with pytest.raises(reviews.CaseError, match="document_analysis_unavailable"):
        analyze_documents(database.settings, [{"document_type": "w2", "content_type": "image/png"}])


def test_license_date_of_birth_is_extracted_without_low_confidence_noise(database, monkeypatch):
    import filewize.document_reviews as reviews

    database.settings.document_intelligence_endpoint = "https://demo.cognitiveservices.azure.com"
    client = MagicMock()
    monkeypatch.setattr(reviews, "DocumentIntelligenceClient", client)
    monkeypatch.setattr(reviews, "DefaultAzureCredential", MagicMock())
    monkeypatch.setattr(reviews.BlobQuarantine, "read_document", lambda *_: b"sample")
    database.settings.blob_account_url = "https://demo.blob.core.windows.net"
    database.settings.quarantine_container = "quarantine"
    w2 = {
        "documents": [
            {
                "fields": {
                    "Employee": {
                        "valueObject": {"Address": {"content": "1 A ST", "confidence": 0.3}}
                    }
                }
            }
        ]
    }
    license_ = {
        "documents": [
            {
                "docType": "idDocument.driverLicense",
                "fields": {"DateOfBirth": {"valueDate": "1980-01-02", "confidence": 0.7}},
            }
        ]
    }
    instance = client.return_value.__enter__.return_value
    instance.begin_analyze_document.return_value.result.return_value.as_dict.side_effect = [
        PA40,
        w2,
        license_,
    ]
    info, warnings, sources = analyze_documents(
        database.settings,
        [
            {"document_type": "pa40", "content_type": "application/pdf"},
            {"document_type": "w2", "content_type": "image/png"},
            {"document_type": "driver_license", "content_type": "image/png"},
        ],
    )
    assert str(info.date_of_birth) == "1980-01-02"
    assert sources["date_of_birth"] == "Driver's license"
    assert not any(w.startswith(("Double-check", "Check every value")) for w in warnings)


@pytest.fixture
def extraction(monkeypatch):
    import filewize.document_reviews as reviews

    mock = MagicMock(
        return_value=(
            DraftClaimInformation(**pa40_information(PA40)),
            ["Check each value."],
            {"total_income_cents": "PA-40 line 9", "state_refund_cents": "PA-40 line 30"},
        )
    )
    monkeypatch.setattr(reviews, "analyze_documents", mock)
    return mock


def request_review(client, documents, key=None, **options):
    return client.post(
        "/api/v1/document-reviews",
        json={"documents": documents, **options},
        headers={"Idempotency-Key": str(key or uuid4())},
    )


def reviewed_filing(documents, review):
    return {
        "synthetic_reference": "SYN-REVIEW-001",
        "tax_year": 2025,
        "requested_refund_cents": 45000,
        "documents": documents,
        "review_id": review["review_id"],
        "confirmed_information": review["information"],
        "information_confirmed": True,
    }


# 1x1 transparent PNG
PNG_1X1 = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
    )
).decode()


def signature_body(review, **overrides):
    return {
        "method": "drawn",
        "declaration_accepted": True,
        "full_name": review["information"]["full_name"],
        "address": review["information"]["address"],
        "signature_image": PNG_1X1,
        **overrides,
    }


def sign_review(client, review, **overrides):
    return client.post(
        f"/api/v1/document-reviews/{review['review_id']}/signature",
        json=signature_body(review, **overrides),
    )


@pytest.fixture
def w2_read(monkeypatch):
    states = [
        {
            "valueObject": {
                "State": {"valueString": "PA"},
                "StateWagesTipsEtc": {"valueNumber": 60000.49},
                "StateIncomeTax": {"content": "2,400.50"},
            }
        }
    ]
    fields = {
        "Employee": {
            "valueObject": {
                "Name": {"valueString": "John Watson"},
                "Address": {"content": "400 TEST AVENUE, DEMO CITY PA 17000"},
                "SocialSecurityNumber": {"valueString": "111-11-1111"},
            }
        },
        "TaxYear": {"valueString": "2025"},
        "FederalIncomeTaxWithheld": {"valueNumber": 12345},
        "StateTaxInfos": {"valueArray": states},
    }
    mock = MagicMock(
        return_value=[
            ("w2", {"documents": [{"fields": fields}]}),
            (
                "driver_license",
                {
                    "documents": [
                        {
                            "docType": "idDocument.driverLicense",
                            "fields": {
                                "DateOfBirth": {"valueDate": "1980-01-02", "confidence": 0.9}
                            },
                        }
                    ]
                },
            ),
        ]
    )
    monkeypatch.setattr("filewize.document_reviews.read_documents", mock)
    return mock, fields


@pytest.mark.parametrize("year", [2020, 2024, 2025])
def test_generated_pa40_uses_pa_boxes_and_binds_the_confirmed_filing(
    client, required_documents, w2_read, year
):
    reader, fields = w2_read
    fields["TaxYear"]["valueString"] = str(year)
    documents = [required_documents[0], required_documents[2]]
    key = uuid4()
    result = request_review(client, documents, key, tax_year=year)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    review = result.json()
    assert review["pa40_draft"] == {
        "rule_version": f"pa40-{year}-wages-v1",
        "tax_year": year,
        "wages_cents": 6000049,
        "withholding_cents": 240050,
        "total_withheld_cents": 240100,
        "tax_liability_cents": 184200,
        "refund_cents": 55900,
        "balance_due_cents": 0,
    }
    assert review["information"]["date_of_birth"] == "1980-01-02"
    assert review["information"]["total_income_cents"] == 6000000
    assert review["information"]["tax_year"] == year
    assert request_review(client, documents, key, tax_year=year).json() == review
    assert request_review(client, documents, key).status_code == 409
    other_year = 2024 if year == 2025 else 2025
    assert request_review(client, documents, key, tax_year=other_year).status_code == 409
    reader.assert_called_once()

    filing = {
        **reviewed_filing(documents, review),
        "tax_year": year,
        "requested_refund_cents": 55900,
    }
    for rejected in [
        {**filing, "review_id": None, "confirmed_information": None, "information_confirmed": None},
        {
            **filing,
            "tax_year": other_year,
            "confirmed_information": {
                **filing["confirmed_information"],
                "tax_year": other_year,
            },
        },
        {
            **filing,
            "requested_refund_cents": 99900,
            "confirmed_information": {
                **filing["confirmed_information"],
                "state_refund_cents": 99900,
            },
        },
        {
            **filing,
            "confirmed_information": {
                **filing["confirmed_information"],
                "total_income_cents": 0,
            },
        },
    ]:
        response = client.post(
            "/api/v1/cases", json=rejected, headers={"Idempotency-Key": str(uuid4())}
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "document_review_required"
    headers = {"Idempotency-Key": str(uuid4())}
    unsigned = client.post("/api/v1/cases", json=filing, headers=headers)
    assert unsigned.status_code == 422
    assert unsigned.json()["error"]["code"] == "pa40_signature_required"
    assert review["ssn_last4"] == "1111"
    assert "111-11-1111" not in result.text
    sign_review(client, review)
    saved = client.post("/api/v1/cases", json=filing, headers=headers)
    assert saved.status_code == 201
    assert saved.json()["tax_year"] == year
    assert client.post("/api/v1/cases", json=filing, headers=headers).status_code == 200
    snapshot = client.get(f"/api/v1/cases/{saved.json()['case_id']}/submission").json()
    assert snapshot["confirmed_information"] == filing["confirmed_information"]
    assert {item["document_type"] for item in snapshot["documents"]} == {"w2", "driver_license"}


def test_correcting_an_incomplete_draft_does_not_reread_documents(
    client, database, required_documents, w2_read
):
    reader, fields = w2_read
    year = 2024
    fields["TaxYear"]["valueString"] = str(year)
    del fields["StateTaxInfos"]["valueArray"][0]["valueObject"]["StateIncomeTax"]
    documents = [required_documents[0], required_documents[2]]
    review = request_review(client, documents, tax_year=year).json()
    assert review["pa40_draft"]["withholding_cents"] is None
    assert review["pa40_draft"]["refund_cents"] is None
    incomplete = {
        **reviewed_filing(documents, review),
        "tax_year": year,
        "requested_refund_cents": 0,
    }
    incomplete["confirmed_information"]["state_refund_cents"] = 0
    response = client.post(
        "/api/v1/cases", json=incomplete, headers={"Idempotency-Key": str(uuid4())}
    )
    assert response.json()["error"]["code"] == "document_review_required"

    inputs = {
        "source_review_id": review["review_id"],
        "wages_cents": 6000000,
        "withholding_cents": 100000,
    }
    key = uuid4()
    wrong_year = request_review(client, documents, tax_year=2025, correction=inputs)
    assert wrong_year.json()["error"]["code"] == "document_review_required"
    result = request_review(client, documents, key, tax_year=year, correction=inputs)
    assert result.status_code == 200
    revised = result.json()
    assert revised["review_id"] != review["review_id"]
    assert revised["expires_at"] == review["expires_at"]
    assert revised["pa40_draft"]["tax_year"] == year
    assert revised["pa40_draft"]["rule_version"] == "pa40-2024-wages-v1"
    assert revised["pa40_draft"]["balance_due_cents"] == 84200
    assert revised["information"]["state_refund_cents"] == 0
    assert (
        request_review(client, documents, key, tax_year=year, correction=inputs).json() == revised
    )
    assert (
        request_review(
            client,
            documents,
            key,
            tax_year=year,
            correction={
                **inputs,
                "withholding_cents": 184200,
            },
        ).status_code
        == 409
    )
    even = request_review(
        client, documents, tax_year=year, correction={**inputs, "withholding_cents": 184200}
    ).json()["pa40_draft"]
    assert even["refund_cents"] == even["balance_due_cents"] == 0
    with database.transaction() as connection:
        connection.execute(
            "UPDATE document_reviews SET expires_at=%s WHERE review_id=%s",
            (datetime.now(UTC) - timedelta(seconds=1), review["review_id"]),
        )
    expired = request_review(client, documents, tax_year=year, correction=inputs)
    assert expired.json()["error"]["code"] == "document_review_expired"
    reader.assert_called_once()


def test_pa40_rejects_an_unsupported_tax_year_before_reading_uploads(
    client, required_documents, w2_read
):
    result = request_review(client, [required_documents[0], required_documents[2]], tax_year=2026)
    assert result.status_code == 422
    w2_read[0].assert_not_called()


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("TaxYear", {"valueString": "2024"}, "pa40_w2_year_mismatch"),
        ("TaxYear", {}, "pa40_w2_unreadable"),
        ("StateTaxInfos", {"valueArray": []}, "pa40_w2_state_unsupported"),
        (
            "StateTaxInfos",
            {
                "valueArray": [
                    {"valueObject": {"State": {"valueString": "PA"}}},
                    {"valueObject": {"StateIncomeTax": {"valueCurrency": {"amount": 5}}}},
                ]
            },
            "pa40_w2_state_unsupported",
        ),
        ("IsStatutoryEmployee", {"valueString": "true"}, "pa40_wages_unsupported"),
    ],
)
def test_pa40_rejects_w2s_outside_the_demo_scope(
    client, required_documents, w2_read, field, value, code
):
    w2_read[1][field] = value
    result = request_review(client, [required_documents[0], required_documents[2]], tax_year=2025)
    assert result.status_code == 422
    assert result.json()["error"]["code"] == code


def test_empty_second_state_line_from_ocr_is_ignored(client, required_documents, w2_read):
    blank = {"State": {"confidence": 0.97}, "StateIncomeTax": {"confidence": 0.95, "content": ""}}
    w2_read[1]["StateTaxInfos"]["valueArray"].append({"valueObject": blank})
    result = request_review(client, [required_documents[0], required_documents[2]], tax_year=2025)
    assert result.status_code in (200, 201), result.text


def test_review_is_owned_idempotent_and_requires_matching_explicit_confirmation(
    client, database, required_documents, extraction
):
    key = uuid4()
    first = request_review(client, required_documents, key)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    review = first.json()
    again = request_review(client, required_documents, key)
    assert again.json() == review
    extraction.assert_called_once()
    changed = request_review(client, [str(uuid4()), *required_documents[1:]], key)
    assert changed.status_code == 409
    payload = reviewed_filing(required_documents, review)
    payload["confirmed_information"] = {
        **payload["confirmed_information"],
        "full_name": "MAYA PATEL CORRECTED",
    }
    headers = {"Idempotency-Key": str(uuid4())}
    for bad in [
        {**payload, "information_confirmed": None},
        {**payload, "requested_refund_cents": 85000},
        {**payload, "review_id": str(uuid4())},
    ]:
        response = client.post("/api/v1/cases", json=bad, headers=headers)
        assert response.status_code == 422
    result = client.post("/api/v1/cases", json=payload, headers=headers)
    assert result.status_code == 201
    snapshot = client.get(f"/api/v1/cases/{result.json()['case_id']}/submission")
    assert snapshot.status_code == 200
    assert snapshot.json()["confirmed_information"] == {
        **payload["confirmed_information"],
        "date_of_birth": None,
    }
    with database.transaction() as connection:
        stored = connection.execute("SELECT filing FROM cases").fetchone()["filing"]
        connection.execute(
            "UPDATE document_reviews SET expires_at = %s",
            (datetime.now(UTC) - timedelta(seconds=1),),
        )
    assert stored["confirmed_information"]["full_name"] == "MAYA PATEL CORRECTED"
    assert review["information"]["full_name"] == "MAYA PATEL"
    assert client.post("/api/v1/cases", json=payload, headers=headers).status_code == 200


def test_review_cannot_read_other_taxpayers_uploads_or_be_used_by_another_account(
    client, required_documents, extraction
):
    review = request_review(client, required_documents).json()
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert request_review(client, required_documents).status_code == 422
    assert extraction.call_count == 1
    result = client.post(
        "/api/v1/cases",
        json=reviewed_filing(required_documents, review),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert result.status_code == 422
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Examiner"})
    )
    assert request_review(client, required_documents).status_code == 403


def test_expired_reviews_and_unconfigured_extraction_are_explicit_errors(
    client, database, required_documents, extraction, monkeypatch
):
    key = uuid4()
    review = request_review(client, required_documents, key).json()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE document_reviews SET expires_at=%s", (datetime.now(UTC) - timedelta(seconds=1),)
        )
    assert (
        request_review(client, required_documents, key).json()["error"]["code"]
        == "document_review_expired"
    )
    result = client.post(
        "/api/v1/cases",
        json=reviewed_filing(required_documents, review),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert result.json()["error"]["code"] == "document_review_expired"
    monkeypatch.undo()
    # No provider request is made when the analysis endpoint is unconfigured.
    database.settings.document_intelligence_endpoint = None
    assert (
        request_review(client, required_documents).json()["error"]["code"]
        == "document_analysis_not_configured"
    )


def generated_review(client, required_documents, **options):
    documents = [required_documents[0], required_documents[2]]
    review = request_review(client, documents, tax_year=2025).json()
    filing = {
        **reviewed_filing(documents, review),
        "requested_refund_cents": review["pa40_draft"]["refund_cents"],
    }
    return documents, review, filing


def file_case(client, filing):
    return client.post("/api/v1/cases", json=filing, headers={"Idempotency-Key": str(uuid4())})


def test_signature_is_idempotent_stored_and_binds_the_filing(
    client, database, required_documents, w2_read
):
    _, review, filing = generated_review(client, required_documents)
    first = sign_review(client, review)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    body = first.json()
    assert body["method"] == "drawn" and body["signed_name"] == "John Watson"
    assert "signature_image" not in body
    assert sign_review(client, review).json()["signature_id"] == body["signature_id"]
    with database.transaction() as connection:
        rows = connection.execute("SELECT method, actor FROM pa40_signatures").fetchall()
    assert len(rows) == 1 and rows[0]["method"] == "drawn"

    changed_name = {
        **filing,
        "confirmed_information": {**filing["confirmed_information"], "full_name": "Jon Watson"},
    }
    assert file_case(client, changed_name).json()["error"]["code"] == "pa40_signature_required"
    assert file_case(client, filing).status_code == 201


def test_typed_signature_alternative_is_accepted(client, required_documents, w2_read):
    _, review, filing = generated_review(client, required_documents)
    result = sign_review(
        client, review, method="typed", signature_image=None, typed_name="John Watson"
    )
    assert result.status_code == 200 and result.json()["method"] == "typed"
    assert file_case(client, filing).status_code == 201


def test_a_correction_invalidates_the_earlier_signature(client, required_documents, w2_read):
    documents, review, _ = generated_review(client, required_documents)
    sign_review(client, review)
    revised = request_review(
        client,
        documents,
        tax_year=2025,
        correction={
            "source_review_id": review["review_id"],
            "wages_cents": 6000000,
            "withholding_cents": 100000,
        },
    ).json()
    filing = {
        **reviewed_filing(documents, revised),
        "requested_refund_cents": revised["pa40_draft"]["refund_cents"],
    }
    assert file_case(client, filing).json()["error"]["code"] == "pa40_signature_required"
    assert sign_review(client, revised).status_code == 200
    assert file_case(client, filing).status_code == 201


@pytest.mark.parametrize(
    "overrides",
    [
        {"signature_image": "not base64!"},
        {"signature_image": base64.b64encode(b"GIF89a" + bytes(60)).decode()},
        {"signature_image": base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(200_000)).decode()},
        {"method": "typed", "typed_name": "John Watson"},
        {"method": "typed", "signature_image": None},
        {"declaration_accepted": False},
        {"full_name": " "},
    ],
)
def test_invalid_signatures_are_rejected_and_nothing_is_stored(
    client, database, required_documents, w2_read, overrides
):
    _, review, _ = generated_review(client, required_documents)
    assert sign_review(client, review, **overrides).status_code == 422
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM pa40_signatures").fetchone()["n"] == 0


def test_signature_requires_an_owned_current_complete_review(
    client, database, required_documents, w2_read
):
    documents, review, _ = generated_review(client, required_documents)
    unknown = client.post(
        f"/api/v1/document-reviews/{uuid4()}/signature", json=signature_body(review)
    )
    assert unknown.json()["error"]["code"] == "document_review_required"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE document_reviews SET expires_at=%s", (datetime.now(UTC) - timedelta(seconds=1),)
        )
    assert sign_review(client, review).json()["error"]["code"] == "document_review_expired"
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert sign_review(client, review).json()["error"]["code"] == "document_review_required"
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Examiner"})
    )
    assert sign_review(client, review).status_code == 403


@pytest.mark.parametrize(
    ("value", "last4"),
    [
        ("111-11-1111", "1111"),
        ("000-12-3456", "3456"),
        ("987-65-4321", "4321"),
        ("123-45-6789", None),
        ("11111111", None),
        (None, None),
    ],
)
def test_only_recognizable_test_ssns_are_kept(value, last4):
    from filewize.document_reviews import synthetic_ssn_last4

    assert synthetic_ssn_last4(value) == last4


def test_a_real_looking_ssn_is_dropped_with_a_warning(client, required_documents, w2_read):
    _, fields = w2_read
    fields["Employee"]["valueObject"]["SocialSecurityNumber"] = {"valueString": "123-45-6789"}
    documents = [required_documents[0], required_documents[2]]
    result = request_review(client, documents, tax_year=2025)
    review = result.json()
    assert review["ssn_last4"] is None and "6789" not in result.text
    assert any("not a recognized test number" in w for w in review["warnings"])
