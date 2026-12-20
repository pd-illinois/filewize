import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from uuid import UUID, uuid5

from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential
from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb

from filewize.auth import Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.contracts import (
    DocumentReview,
    DraftClaimInformation,
    Pa40Correction,
    Pa40Draft,
    Pa40TaxYear,
)
from filewize.db import Database
from filewize.documents import validate_attachments
from filewize.errors import CaseError
from filewize.id_extraction import _field_date
from filewize.pa40 import wage_only_draft, whole_dollars
from filewize.pa40_signatures import require_signature

MODELS = {
    "pa40": "prebuilt-layout",
    "w2": "prebuilt-tax.us.w2",
    "driver_license": "prebuilt-idDocument",
}


def money(value: str | None) -> int | None:
    if not value or not re.fullmatch(
        r"\$?\s*(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", value.strip()
    ):
        return None
    try:
        return int(Decimal(value.replace("$", "").replace(",", "").strip()) * 100)
    except InvalidOperation:
        return None


def pa40_information(result: dict) -> dict:
    text = result.get("content", "")
    if not re.search(r"\bPA-40\b", text):
        return {}
    values = {}
    name = re.search(r"(?im)^Name\(s\)[ \t]*\n([^\n]+)", text)
    # An empty Name(s) box is followed by the next printed line (e.g. "12. PA Tax Liability").
    if name and not re.match(r"\s*\d+[a-z]?\.", name[1]):
        values["full_name"] = name[1].strip()
    else:
        last = re.findall(r"(?m)^Last Name[ \t]+([A-Z][A-Z'. -]*)$", text)
        first = re.findall(r"(?m)^First Name[ \t]*\n(?:MI[ \t]*\n)?([A-Z][A-Z'. -]*)$", text)
        if len(last) == 1 and len(first) == 1:
            values["full_name"] = f"{first[0].strip()} {last[0].strip()}"
    year = re.search(r"\bPA-40[^\n]*\b(202\d|2030)\b", text)
    if not year:
        year = re.search(r"(?m)^\s*(202\d|2030)\s*$", text[:500])
    if year:
        values["tax_year"] = int(year[1])
    for line, label, key in [
        ("9", "Total PA Taxable Income", "total_income_cents"),
        ("30", "Refund", "state_refund_cents"),
    ]:
        if not re.search(rf"(?im)^\s*{line}\.\s*{label}\b", text):
            continue
        candidates = []
        for table in result.get("tables", []):
            for row in range(table["rowCount"]):
                cells = [c["content"] for c in table["cells"] if c["rowIndex"] == row]
                if cells and re.match(rf"\s*{line}\.\s*{label}\b", cells[0], re.I):
                    amount = money(cells[-1]) if len(cells) >= 3 else None
                    if amount is not None:
                        candidates.append(amount)
        if not candidates:
            matches = re.findall(
                rf"(?m)^\s*{line}\.\s*\n\s*(\$?\s*\d[\d,]*(?:\.\d{{1,2}})?)\s*$",
                text,
            )
            if line == "30":
                matches += re.findall(
                    r"(?im)^\s*30\.\s*Refund[^\n]*\bREFUND\s+30\.\s*"
                    r"(\$?\s*\d[\d,]*(?:\.\d{1,2})?)\s*$",
                    text,
                )
            candidates = [money(value) for value in matches]
        unique = {value for value in candidates if value is not None}
        if len(unique) == 1:
            values[key] = unique.pop()
    street = re.search(
        r"(?im)^First Line of Address[ \t]+(.+?)(?:[ \t]+Second Line of Address[ \t]*)?$", text
    )
    second_line = re.search(r"(?im)^Second Line of Address[ \t]+([^\n]+)", text)
    if street:
        lines = [street[1].strip()]
        if second_line:
            lines.append(second_line[1].strip())
        for table in result.get("tables", []):
            cells = table["cells"]
            header = next((c for c in cells if "City or Post Office" in c["content"]), None)
            if header:
                row = {
                    c["columnIndex"]: c["content"].strip()
                    for c in cells
                    if c["rowIndex"] == header["rowIndex"] + 1
                }
                city, state, postal = row.get(0), row.get(2), row.get(3)
                if city and state and postal:
                    values["address"] = ", ".join([*lines, city, f"{state} {postal}"])
        if "address" not in values:
            # Flattened fillable forms have no table; city/state/ZIP are plain text lines.
            city_line = re.search(r"(?m)^City or Post Office[ \t]+([A-Z][A-Z .'-]*)$", text)
            state_zip = re.search(
                r"(?m)^State[ \t]*\nZIP Code[ \t]*\n([A-Z]{2})[ \t]*\n(\d{5}(?:-\d{4})?)[ \t]*$",
                text,
            )
            if city_line and state_zip:
                values["address"] = ", ".join(
                    [*lines, city_line[1].strip(), f"{state_zip[1]} {state_zip[2]}"]
                )
    return values


def normalized(value) -> str:
    return re.sub(r"[\W_]+", "", str(value)).casefold()


def read_documents(settings, rows):
    if not settings.document_intelligence_endpoint:
        raise CaseError("document_analysis_not_configured", 503)
    try:
        with (
            DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
            DocumentIntelligenceClient(
                settings.document_intelligence_endpoint,
                credential,
                logging_enable=False,
                retry_total=1,
            ) as client,
        ):
            for row in rows:
                content = BlobQuarantine(settings).read_document(row)
                result = (
                    client.begin_analyze_document(
                        MODELS[row["document_type"]],
                        content,
                        content_type=row["content_type"],
                        connection_timeout=10,
                        read_timeout=30,
                    )
                    .result(timeout=180)
                    .as_dict()
                )
                yield row["document_type"], result
    except (AzureError, TimeoutError):
        raise CaseError("document_analysis_unavailable", 503) from None


def field_text(field):
    return (field.get("valueString") or field.get("content") or "").strip()


def blank_state_row(row):
    # The W-2 model returns the empty second box 15-20 line as a row with no values; a row
    # carrying any value is never ignored, so real second jurisdictions stay unsupported.
    return not any(
        field.get(key) not in (None, "")
        for field in row.values()
        for key in ("valueString", "content", "valueCurrency", "valueNumber")
    )


def license_dates(result, warnings):
    licenses = [
        d for d in result.get("documents", []) if d.get("docType") == "idDocument.driverLicense"
    ]
    if not licenses:
        warnings.append(
            "The ID model did not recognize a driver's license. "
            "Check your selected ID document; this does not verify identity."
        )
    for document in licenses:
        dob, _ = _field_date(document.get("fields") or {}, "DateOfBirth")
        if dob:
            yield dob


def analyze_documents(settings, rows) -> tuple[DraftClaimInformation, list[str], dict[str, str]]:
    candidates: dict[str, list[tuple[object, str]]] = {}
    secondary: dict[str, list[tuple[object, str]]] = {}
    warnings = [
        "Total income uses PA-40 line 9; refund due uses line 30, not withholding or overpayment.",
    ]
    for kind, result in read_documents(settings, rows):
        if kind == "pa40":
            for key, value in pa40_information(result).items():
                source = {
                    "total_income_cents": "PA-40 line 9",
                    "state_refund_cents": "PA-40 line 30",
                }.get(key, "PA-40")
                candidates.setdefault(key, []).append((value, source))
        elif kind == "w2":
            for document in result.get("documents", []):
                fields = document.get("fields", {})
                employee = fields.get("Employee", {}).get("valueObject", {})
                for key, field in [
                    ("full_name", employee.get("Name", {})),
                    ("address", employee.get("Address", {})),
                    ("tax_year", fields.get("TaxYear", {})),
                ]:
                    value = field_text(field)
                    if key == "tax_year":
                        value = int(value) if re.fullmatch(r"202\d|2030", value) else None
                    if value:
                        secondary.setdefault(key, []).append((value, "W-2"))
        else:
            for dob in license_dates(result, warnings):
                candidates.setdefault("date_of_birth", []).append((dob, "Driver's license"))
    values, sources = {}, {}
    for key in DraftClaimInformation.model_fields:
        origin = "driver's license" if key == "date_of_birth" else "PA-40"
        options = candidates.get(key) or secondary.get(key) or []
        if len({normalized(v) for v, _ in options}) == 1:
            values[key], sources[key] = options[0]
        elif options:
            warnings.append(
                f"Conflicting {key.replace('_', ' ')} values were found. "
                f"Enter the correct value from your {origin}."
            )
        if key in candidates and key in secondary:
            if any(normalized(v) != normalized(values.get(key)) for v, _ in secondary[key]):
                warnings.append(
                    f"PA-40 and W-2 {key.replace('_', ' ')} may differ. Verify before confirming."
                )
        if key not in values:
            warnings.append(
                f"Could not reliably extract {key.replace('_', ' ')}. Enter it from your {origin}."
            )
    return DraftClaimInformation(**values), list(dict.fromkeys(warnings)), sources


def w2_amount(field, maximum):
    number = field.get("valueNumber")
    amount = money(str(number) if number is not None else field.get("content"))
    return amount if amount is not None and amount <= maximum else None


def synthetic_ssn_last4(value: str | None) -> str | None:
    # Only recognizable test numbers are kept: area 000/666/9xx are never issued as SSNs,
    # and a single repeated digit (111-11-1111) is the project's documented test value.
    digits = re.sub(r"[\s-]", "", value or "")
    if not re.fullmatch(r"\d{9}", digits):
        return None
    if digits[:3] in {"000", "666"} or digits[0] == "9" or len(set(digits)) == 1:
        return digits[-4:]
    return None


def analyze_pa40_documents(settings, rows, tax_year: Pa40TaxYear):
    info = DraftClaimInformation(tax_year=tax_year)
    warnings: list[str] = []
    sources: dict[str, str] = {}
    dates = set()
    wages = withholding = ssn_last4 = None
    for kind, result in read_documents(settings, rows):
        if kind == "driver_license":
            dates.update(license_dates(result, warnings))
            continue
        documents = result.get("documents", [])
        if len(documents) != 1:
            raise CaseError("pa40_w2_unreadable", 422)
        fields = documents[0].get("fields", {})
        year = field_text(fields.get("TaxYear", {}))
        if not re.fullmatch(r"\d{4}", year):
            raise CaseError("pa40_w2_unreadable", 422)
        if int(year) != tax_year:
            raise CaseError("pa40_w2_year_mismatch", 422)
        states = [
            row
            for item in fields.get("StateTaxInfos", {}).get("valueArray", [])
            if (row := item.get("valueObject", {})) and not blank_state_row(row)
        ]
        if len(states) != 1 or field_text(states[0].get("State", {})).upper() != "PA":
            raise CaseError("pa40_w2_state_unsupported", 422)
        if field_text(fields.get("IsStatutoryEmployee", {})).lower() == "true":
            raise CaseError("pa40_wages_unsupported", 422)
        wages = w2_amount(states[0].get("StateWagesTipsEtc", {}), 100000000000)
        withholding = w2_amount(states[0].get("StateIncomeTax", {}), 100000000)
        employee = fields.get("Employee", {}).get("valueObject", {})
        info.full_name = field_text(employee.get("Name", {})) or None
        info.address = field_text(employee.get("Address", {})) or None
        ssn_text = field_text(employee.get("SocialSecurityNumber", {}))
        ssn_last4 = synthetic_ssn_last4(ssn_text)
        if ssn_text and ssn_last4 is None:
            warnings.append(
                "The W-2 Social Security number is not a recognized test number and was not used."
            )
    for key in ("full_name", "address"):
        if getattr(info, key):
            sources[key] = "W-2"
    if ssn_last4:
        sources["ssn"] = "W-2 box a (test SSN)"
    if len(dates) == 1:
        info.date_of_birth = dates.pop()
        sources["date_of_birth"] = "Driver's license"
    elif dates:
        warnings.append(
            "Your driver's license files show different dates of birth. Check the date."
        )
    return (
        info,
        list(dict.fromkeys(warnings)),
        sources,
        wage_only_draft(tax_year, wages, withholding),
        ssn_last4,
    )


def pa40_review_information(info, sources, draft: Pa40Draft):
    sources = dict(sources)
    if draft.wages_cents is not None:
        sources["total_income_cents"] = "PA-40 line 9, from W-2 box 16"
    if draft.refund_cents is not None:
        sources["state_refund_cents"] = "Calculated PA-40 line 30"
    return info.model_copy(
        update={
            "total_income_cents": (
                whole_dollars(draft.wages_cents) * 100 if draft.wages_cents is not None else None
            ),
            "state_refund_cents": draft.refund_cents,
        }
    ), sources


class DocumentReviews:
    def __init__(self, database: Database):
        self.database = database

    def analyze(
        self,
        principal: Principal,
        document_ids: list[UUID],
        key: UUID,
        *,
        tax_year: Pa40TaxYear | None = None,
        correction: Pa40Correction | None = None,
    ) -> DocumentReview:
        if "Taxpayer" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        if len(set(document_ids)) != len(document_ids):
            raise CaseError("documents_required", 422)
        if correction and tax_year is None:
            raise CaseError("document_review_required", 422)
        review_name = f"review:{key}"
        if tax_year is not None:
            correction_digest = (
                sha256(correction.model_dump_json().encode()).hexdigest() if correction else ""
            )
            review_name += f":pa40:{tax_year}:{correction_digest}"
        review_id = uuid5(principal.subject, review_name)
        now = datetime.now(UTC)
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"review:{principal.subject}:{key}",),
                )
                existing = connection.execute(
                    "SELECT * FROM document_reviews WHERE taxpayer_id=%s AND idempotency_key=%s",
                    (principal.subject, key),
                ).fetchone()
                if existing:
                    if (
                        set(existing["document_ids"]) != set(document_ids)
                        or existing["review_id"] != review_id
                    ):
                        raise CaseError("document_key_reused")
                    if existing["expires_at"] <= now:
                        raise CaseError("document_review_expired", 422)
                    return DocumentReview.model_validate(existing["result"])
                rows = validate_attachments(connection, principal, document_ids)
                legacy = any(row["document_type"] == "pa40" for row in rows)
                if legacy != (tax_year is None):
                    raise CaseError("documents_required", 422)
                draft = None
                ssn_last4 = None
                expires_at = datetime.now(UTC) + timedelta(hours=24)
                if tax_year is None:
                    information, warnings, sources = analyze_documents(self.database.settings, rows)
                elif correction:
                    original = connection.execute(
                        "SELECT * FROM document_reviews WHERE review_id=%s AND taxpayer_id=%s",
                        (correction.source_review_id, principal.subject),
                    ).fetchone()
                    if not original or set(original["document_ids"]) != set(document_ids):
                        raise CaseError("document_review_required", 422)
                    if original["expires_at"] <= now:
                        raise CaseError("document_review_expired", 422)
                    prior = DocumentReview.model_validate(original["result"])
                    if not prior.pa40_draft or prior.pa40_draft.tax_year != tax_year:
                        raise CaseError("document_review_required", 422)
                    information, warnings, sources = (
                        prior.information,
                        prior.warnings,
                        prior.sources,
                    )
                    draft = wage_only_draft(
                        tax_year, correction.wages_cents, correction.withholding_cents
                    )
                    ssn_last4 = prior.ssn_last4
                    expires_at = original["expires_at"].astimezone(UTC)
                else:
                    if sum(row["document_type"] == "w2" for row in rows) != 1:
                        raise CaseError("pa40_one_w2_required", 422)
                    information, warnings, sources, draft, ssn_last4 = analyze_pa40_documents(
                        self.database.settings, rows, tax_year
                    )
                if draft:
                    information, sources = pa40_review_information(information, sources, draft)
                review = DocumentReview(
                    review_id=review_id,
                    information=information,
                    warnings=warnings,
                    sources=sources,
                    expires_at=expires_at,
                    pa40_draft=draft,
                    ssn_last4=ssn_last4,
                )
                connection.execute(
                    "INSERT INTO document_reviews "
                    "(review_id,taxpayer_id,idempotency_key,document_ids,result,expires_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        review.review_id,
                        principal.subject,
                        key,
                        document_ids,
                        Jsonb(review.model_dump(mode="json")),
                        review.expires_at,
                    ),
                )
                return review
        except LockNotAvailable:
            raise CaseError("document_analysis_busy", 409) from None


def validate_review(connection, principal, filing, now, *, require_pa40=False):
    if not (
        require_pa40
        or filing.review_id
        or filing.confirmed_information
        or filing.information_confirmed
    ):
        return
    if not (filing.review_id and filing.confirmed_information and filing.information_confirmed):
        raise CaseError("document_review_required", 422)
    row = connection.execute(
        "SELECT * FROM document_reviews WHERE review_id=%s AND taxpayer_id=%s",
        (filing.review_id, principal.subject),
    ).fetchone()
    if not row or set(row["document_ids"]) != set(filing.documents):
        raise CaseError("document_review_required", 422)
    if row["expires_at"] <= now:
        raise CaseError("document_review_expired", 422)
    if (
        filing.confirmed_information.state_refund_cents != filing.requested_refund_cents
        or filing.confirmed_information.tax_year != filing.tax_year
    ):
        raise CaseError("document_review_required", 422)
    if require_pa40:
        review = DocumentReview.model_validate(row["result"])
        if (
            not review.pa40_draft
            or review.pa40_draft.refund_cents is None
            or review.pa40_draft.tax_year != filing.tax_year
            or review.pa40_draft.refund_cents != filing.requested_refund_cents
            or review.information.total_income_cents
            != filing.confirmed_information.total_income_cents
        ):
            raise CaseError("document_review_required", 422)
        require_signature(
            connection,
            filing.review_id,
            principal.subject,
            review,
            filing.confirmed_information.full_name,
            filing.confirmed_information.address,
        )
