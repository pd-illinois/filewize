"""Examiner case summary: a Word document for one claim, built by the Examiner Assistant.

The summary restates what the backend already holds and keeps four voices apart: the Fraud agent,
the Verification agent, the Examiner Assistant and the human examiner. It contains statuses,
reason codes, opaque references and workbench links only. It never reads filing details that
identify a person (name, address, date of birth, ID numbers), extracted ID values, raw images or
free text, and it states no finding about the taxpayer: an incomplete or failed check is a gap,
not a fraud finding.
"""

import hashlib
import io
from datetime import datetime
from uuid import UUID

from filewize.errors import CaseError
from filewize.examiner_packages import StoredPackage, read_package

SYNTHETIC_NOTICE = (
    "Synthetic demonstration data. This summary lists statuses, reason codes, opaque "
    "references and links only. It is advisory: it is not a fraud finding, a decision or a "
    "hold release."
)
_AGENT_ROLES = {"fraud": "FraudScoring", "verification": "Verification"}
_WORDS = str.maketrans({"_": " ", ":": ": "})


def words(code: str | None) -> str:
    return (code or "none").translate(_WORDS)


def _stamp(value) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.strftime("%Y-%m-%d %H:%M UTC")


def workbench_link(origin: str | None, case_id: UUID) -> str | None:
    return f"{origin}/#/claims/{case_id}" if origin else None


def gather(connection, target: dict, package: StoredPackage, decision: dict | None) -> dict:
    """Read the summary facts. Only the columns named here are read."""
    case_id = target["case_id"]
    case = connection.execute(
        "SELECT taxpayer_id,examiner_id,created_at,filing->>'synthetic_reference' AS reference,"
        "filing->>'tax_year' AS tax_year,"
        "filing->>'requested_refund_cents' AS refund_cents FROM cases WHERE case_id=%s",
        (case_id,),
    ).fetchone()
    if case is None:
        raise CaseError("examiner_case_not_found", 404)
    documents = connection.execute(
        "SELECT document_id,document_type,uploaded_at FROM uploaded_documents "
        "WHERE case_id=%s ORDER BY uploaded_at,document_id",
        (case_id,),
    ).fetchall()
    reports = {}
    rows = connection.execute(
        "SELECT role,payload->>'status' AS status,payload->>'reason' AS reason,"
        "payload->>'created_at' AS reported_at FROM agent_reports WHERE case_id=%s "
        "ORDER BY payload->>'created_at'",
        (case_id,),
    ).fetchall()
    for row in rows:
        reports[row["role"]] = row
    return {"case": case, "documents": documents, "reports": reports, "decision": decision}


def _hyperlink(paragraph, url: str):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    relation = paragraph.part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), relation)
    run = OxmlElement("w:r")
    properties = OxmlElement("w:rPr")
    style = OxmlElement("w:rStyle")
    style.set(qn("w:val"), "Hyperlink")
    properties.append(style)
    run.append(properties)
    text = OxmlElement("w:t")
    text.text = url
    run.append(text)
    link.append(run)
    paragraph._p.append(link)


def render_docx(
    *,
    target: dict,
    package: StoredPackage,
    facts: dict,
    generated_at: datetime,
    generated_by: str,
    link: str | None,
) -> bytes:
    from docx import Document

    case = facts["case"]
    content = package.content
    document = Document()
    document.core_properties.author = "Filewize Examiner Assistant"
    document.core_properties.title = f"Case summary {target['claim_reference']}"
    document.add_heading(f"Case summary: {target['claim_reference']}", level=0)
    document.add_paragraph(SYNTHETIC_NOTICE)

    def table(rows: list[tuple[str, str]]):
        grid = document.add_table(rows=0, cols=2)
        grid.style = "Light Grid Accent 1"
        for label, value in rows:
            cells = grid.add_row().cells
            cells[0].text, cells[1].text = label, value
        return grid

    def link_line(label: str):
        if link:
            paragraph = document.add_paragraph(f"{label}: ")
            _hyperlink(paragraph, link)

    document.add_heading("Claim", level=1)
    refund = case["refund_cents"]
    table(
        [
            ("Claim reference", target["claim_reference"]),
            ("Synthetic filing reference", case["reference"] or "not recorded"),
            ("Filed by", f"Taxpayer, opaque id {case['taxpayer_id']}"),
            ("Filed at", _stamp(case["created_at"])),
            ("Tax year", case["tax_year"] or "not recorded"),
            (
                "Requested refund (synthetic)",
                f"${int(refund) / 100:,.2f}" if refund is not None else "not recorded",
            ),
            ("Claim state", words(target["state"])),
            ("Assigned examiner (opaque id)", str(case["examiner_id"])),
        ]
    )
    link_line("Claim in the examiner workbench")

    document.add_heading("Submitted documents", level=2)
    if facts["documents"]:
        grid = document.add_table(rows=1, cols=3)
        grid.style = "Light Grid Accent 1"
        for cell, heading in zip(
            grid.rows[0].cells, ("Type", "Document id", "Uploaded"), strict=True
        ):
            cell.text = heading
        for item in facts["documents"]:
            cells = grid.add_row().cells
            cells[0].text = words(item["document_type"])
            cells[1].text = str(item["document_id"])
            cells[2].text = _stamp(item["uploaded_at"])
        document.add_paragraph(
            "Open the claim in the workbench (link above) to download the files under your "
            "own sign-in. The files are not malware-scanned and are not attached here."
        )
    else:
        document.add_paragraph("No submitted documents are recorded.")

    def agent_report(key: str):
        report = facts["reports"].get(_AGENT_ROLES[key])
        if report is None:
            document.add_paragraph("No report from this agent is recorded for this claim.")
            return
        table(
            [
                ("Agent report status", words(report["status"])),
                ("Reason code", words(report["reason"])),
                ("Reported at", _stamp(report["reported_at"]) if report["reported_at"] else "n/a"),
            ]
        )

    def checks(*names: str):
        rows = [
            (
                words(item.check),
                words(item.status.value) + (f" (ref {item.reference})" if item.reference else ""),
            )
            for name in names
            for item in content.sections.get(name, [])
        ]
        if rows:
            table(rows)

    document.add_heading("1. Fraud agent", level=1)
    document.add_paragraph("Source: the Fraud agent's report and the backend fraud-risk result.")
    agent_report("fraud")
    risk = content.risk
    if risk is None:
        document.add_paragraph("No fraud-risk assessment is recorded (a gap, not a finding).")
    else:
        table(
            [
                ("Risk score", f"{risk.score:.2f} (uncalibrated signal, not a probability)"),
                ("Source", words(risk.source)),
                ("Model version", risk.model_version),
                ("Reason codes", ", ".join(words(code) for code in risk.reason_codes) or "none"),
                ("Assessment reference", str(risk.assessment_id)),
            ]
        )
    checks("risk")

    document.add_heading("2. Verification agent", level=1)
    document.add_paragraph(
        "Source: the Verification agent's report and the backend identity, document and "
        "return-challenge results."
    )
    agent_report("verification")
    checks("evidence", "proofing")

    document.add_heading("3. Examiner Assistant", level=1)
    document.add_paragraph(f"Generated {_stamp(generated_at)} by {generated_by}.")
    table(
        [
            ("Advisory recommendation", words(content.recommendation.value)),
            ("Policy outcome", words(content.outcome.value)),
            ("Policy version", content.policy_version),
            ("Reason codes", ", ".join(words(code) for code in content.reason_codes) or "none"),
            ("Open gaps", ", ".join(words(code) for code in content.gaps) or "none"),
            (
                "Evidence package",
                f"{package.package_id} v{package.package_version}, "
                f"{'current' if package.current else 'superseded'}",
            ),
            ("Simulation", "yes" if content.simulation else "no"),
        ]
    )
    passed = content.sections.get("counterevidence", [])
    document.add_paragraph(
        "Checks that support the taxpayer: "
        + (", ".join(words(item.check) for item in passed) or "none recorded")
        + "."
    )
    document.add_paragraph("The recommendation is advisory. The examiner makes the decision.")

    document.add_heading("4. Human examiner", level=1)
    decision = facts["decision"]
    if decision is None:
        table([("Decision", "None recorded")])
    else:
        table(
            [
                ("Decision requested", words(decision["action"])),
                ("Requested at", _stamp(decision["requested_at"])),
                ("Status", words(decision["status"])),
                ("Outcome code", words(decision["outcome_code"])),
            ]
        )
    document.add_paragraph(
        "Decisions are recorded only in the examiner workbench, under the examiner's own "
        "sign-in. This document does not record or imply a decision."
    )
    link_line("Decide in the workbench")

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def read_latest_summary(database, case_id: UUID, *, owner: UUID) -> dict | None:
    """Newest stored summary for a case, only while the caller owns it."""
    with database.transaction() as connection:
        return connection.execute(
            "SELECT s.filename,s.document,s.generated_at FROM examiner_case_summaries s "
            "JOIN cases c USING (case_id) WHERE s.case_id=%s AND c.examiner_id=%s "
            "ORDER BY s.generated_at DESC LIMIT 1",
            (case_id, owner),
        ).fetchone()


def build_summary(
    database,
    connection,
    target: dict,
    *,
    examiner_id: UUID,
    request_id: UUID,
    decision: dict | None,
    now: datetime,
    origin: str | None,
) -> dict:
    """Render and store the summary, returning the reply payload. Fails closed with a CaseError."""
    package = read_package(database, target["case_id"], owner=examiner_id)
    if package is None:
        raise CaseError("examiner_package_not_found", 404)
    facts = gather(connection, target, package, decision)
    generated_by = f"examiner_assistant:{examiner_id}"
    link = workbench_link(origin, target["case_id"])
    try:
        document = render_docx(
            target=target,
            package=package,
            facts=facts,
            generated_at=now,
            generated_by=generated_by,
            link=link,
        )
    except Exception:
        raise CaseError("examiner_summary_unavailable", 503) from None
    filename = f"{target['claim_reference']}-case-summary.docx"
    connection.execute(
        "INSERT INTO examiner_case_summaries (summary_id,case_id,record_version,package_id,"
        "requested_by,generated_by,generated_at,filename,document_sha256,document) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            request_id,
            target["case_id"],
            target["record_version"],
            package.package_id,
            examiner_id,
            generated_by,
            now,
            filename,
            hashlib.sha256(document).hexdigest(),
            document,
        ),
    )
    result = {
        "claim_reference": target["claim_reference"],
        "summary_id": str(request_id),
        "filename": filename,
        "generated_at": now.isoformat(),
        "sections": ["fraud_agent", "verification_agent", "examiner_assistant", "human_examiner"],
        "recommendation": package.content.recommendation.value,
        "gaps": package.content.gaps,
        "decision_recorded": decision is not None,
        "decision_surface": "examiner_workbench",
        "download": "Open the claim in the workbench and choose Download case summary (.docx).",
    }
    if link:
        result["workbench_link"] = link
    return result
