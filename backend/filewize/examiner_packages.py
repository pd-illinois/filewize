"""Examiner evidence packages and advisory recommendations.

The package is assembled by deterministic backend code from backend-held facts and the
deterministic release-eligibility policy; an agent never supplies a score, a result or a
recommendation. It stores opaque references, statuses and reason codes only. The
recommendation is advisory: it is neither a decision nor a release, and a failed or
unavailable verification route reads as ``needs_more_evidence``, never as fraud.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field

from filewize.contracts import Contract, InputVersions
from filewize.errors import CaseError
from filewize.release_eligibility import (
    CheckStatus,
    ReleaseEligibilityDecision,
    ReleaseFactsSource,
    ReleaseOutcome,
    ReleasePolicy,
    decide,
)

PACKAGE_NAMESPACE = uuid5(NAMESPACE_URL, "https://filewize.invalid/examiner-packages/v1")
Code = Annotated[str, Field(pattern=r"^[a-z0-9_:]{1,80}$")]


class Recommendation(StrEnum):
    RELEASE_REVIEW = "recommend_release_review"
    RETAIN_HOLD = "recommend_retain_hold"
    NEEDS_MORE_EVIDENCE = "needs_more_evidence"


# Eligibility only routes the case to the examiner. Manual review and a hold that
# verification cannot clear both keep the hold; incomplete verification asks for more evidence.
_RECOMMENDATION = {
    ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW: Recommendation.RELEASE_REVIEW,
    ReleaseOutcome.KEEP_ON_HOLD: Recommendation.RETAIN_HOLD,
    ReleaseOutcome.MANUAL_REVIEW_REQUIRED: Recommendation.RETAIN_HOLD,
    ReleaseOutcome.VERIFICATION_INCOMPLETE: Recommendation.NEEDS_MORE_EVIDENCE,
}
_SECTIONS = {
    "evidence": ("document_extraction", "document_analysis"),
    "risk": ("fraud_risk", "fraud_indicators"),
    "proofing": ("identity_result", "assertion_validity", "return_challenge"),
    "policy": ("hold_status", "examiner_requirements"),
}
_REFERENCES = {
    "fraud_risk": "risk",
    "identity_result": "identity",
    "assertion_validity": "identity",
    "document_extraction": "extraction",
    "document_analysis": "tampering_document",
    "return_challenge": "challenge",
}


class PackageItem(Contract):
    check: Code
    status: CheckStatus
    reference: UUID | None = None


class RiskSummary(Contract):
    assessment_id: UUID
    source: Literal["simulation", "rules_baseline", "ml_model"]
    model_version: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    score: float = Field(ge=0, le=1, allow_inf_nan=False)
    reason_codes: list[str] = Field(max_length=20)


class PackageContent(Contract):
    schema_version: Literal["1"] = "1"
    case_id: UUID
    record_version: int = Field(ge=1)
    inputs: InputVersions
    policy_version: str
    decision_id: UUID
    outcome: ReleaseOutcome
    recommendation: Recommendation
    reason_codes: list[str]
    simulation: bool
    risk: RiskSummary | None
    sections: dict[
        Literal["evidence", "risk", "proofing", "policy", "counterevidence"], list[PackageItem]
    ]
    gaps: list[Code]
    synthetic: Literal[True] = True


class StoredPackage(Contract):
    package_id: UUID
    package_version: int
    status: Literal["ready", "incomplete"]
    recommendation: Recommendation
    assembled_by: str
    assembled_at: AwareDatetime
    # False once the case record has moved on or a newer package exists.
    current: bool
    content: PackageContent


def build_content(
    decision: ReleaseEligibilityDecision, facts, record_version: int
) -> PackageContent:
    def item(name: str) -> PackageItem:
        reference = decision.references.get(_REFERENCES.get(name, ""))
        return PackageItem(check=name, status=decision.checks[name], reference=reference)

    sections = {name: [item(check) for check in checks] for name, checks in _SECTIONS.items()}
    # Mitigating results the examiner should weigh; the other sections show the same checks.
    sections["counterevidence"] = [
        entry
        for name in ("evidence", "risk", "proofing")
        for entry in sections[name]
        if entry.status is CheckStatus.PASS
    ]
    gaps = sorted(
        f"check:{name}"
        for name, status in decision.checks.items()
        if status is CheckStatus.INCOMPLETE
    )
    risk = facts.risk
    return PackageContent(
        case_id=decision.case_id,
        record_version=record_version,
        inputs=facts.inputs,
        policy_version=decision.policy_version,
        decision_id=decision.decision_id,
        outcome=decision.outcome,
        recommendation=_RECOMMENDATION[decision.outcome],
        reason_codes=decision.reason_codes,
        simulation=decision.simulation,
        risk=risk
        and RiskSummary(
            assessment_id=risk.assessment_id,
            source=risk.source,
            model_version=risk.model_version,
            score=risk.score,
            reason_codes=risk.reason_codes,
        ),
        sections=sections,
        gaps=gaps,
    )


def digest(content: PackageContent) -> str:
    payload = json.dumps(content.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


class ExaminerPackageService:
    def __init__(
        self,
        database,
        facts: ReleaseFactsSource,
        policy: ReleasePolicy | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self.database = database
        self._facts = facts
        self._policy = policy or ReleasePolicy()
        self._clock = clock or (lambda: datetime.now(UTC))

    def assemble(self, case_id: UUID, *, actor: str) -> StoredPackage:
        """Build, or return the identical existing, package for the case's current state.

        Fails closed: unreadable facts or a case that changes mid-assembly produce an error,
        never a partial or optimistic package.
        """
        now = self._clock()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT record_version FROM cases WHERE case_id=%s", (case_id,)
            ).fetchone()
        if row is None:
            raise CaseError("case_not_found", 404)
        record_version = row["record_version"]
        try:
            facts = self._facts.load(case_id)
        except Exception:
            facts = None
        if facts is None or facts.case_id != case_id:
            raise CaseError("package_facts_unavailable", 503)
        content = build_content(decide(facts, self._policy, now), facts, record_version)
        sha256 = digest(content)
        package_id = uuid5(PACKAGE_NAMESPACE, f"{case_id}:{sha256}")
        status = "incomplete" if content.gaps else "ready"
        with self.database.transaction() as connection:
            locked = connection.execute(
                "SELECT record_version FROM cases WHERE case_id=%s FOR UPDATE", (case_id,)
            ).fetchone()
            if locked is None or locked["record_version"] != record_version:
                raise CaseError("case_changed_during_assembly", 409)
            existing = connection.execute(
                "SELECT package_id FROM examiner_packages WHERE case_id=%s AND content_sha256=%s",
                (case_id, sha256),
            ).fetchone()
            action = "package_reused" if existing else "package_assembled"
            if not existing:
                version = connection.execute(
                    "SELECT COALESCE(MAX(package_version),0)+1 AS next "
                    "FROM examiner_packages WHERE case_id=%s",
                    (case_id,),
                ).fetchone()["next"]
                connection.execute(
                    "INSERT INTO examiner_packages (package_id,case_id,package_version,"
                    "record_version,evidence_version,policy_version,decision_id,outcome,"
                    "recommendation,status,simulation,content,content_sha256,assembled_by,"
                    "assembled_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        package_id,
                        case_id,
                        version,
                        record_version,
                        content.inputs.evidence,
                        content.policy_version,
                        content.decision_id,
                        content.outcome.value,
                        content.recommendation.value,
                        status,
                        content.simulation,
                        Jsonb(content.model_dump(mode="json")),
                        sha256,
                        actor,
                        now,
                    ),
                )
            connection.execute(
                "INSERT INTO examiner_package_audit (event_id,occurred_at,action,actor,case_id,"
                "package_id,recommendation,policy_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    uuid4(),
                    now,
                    action,
                    actor,
                    case_id,
                    package_id,
                    content.recommendation.value,
                    content.policy_version,
                ),
            )
        stored = self.get(case_id, package_id)
        if stored is None:
            raise CaseError("package_unavailable", 503)
        return stored

    def get(self, case_id: UUID, package_id: UUID) -> StoredPackage | None:
        return read_package(self.database, case_id, package_id)

    def latest(self, case_id: UUID) -> StoredPackage | None:
        return read_package(self.database, case_id)


def read_package(
    database, case_id: UUID, package_id: UUID | None = None, *, owner: UUID | None = None
) -> StoredPackage | None:
    """Read one package (default: the newest) with its currency; ``owner`` scopes to the
    examiner who currently owns the case, so a reassigned case's package follows the case."""
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT p.package_id,p.package_version,p.record_version,p.status,p.recommendation,"
            "p.assembled_by,p.assembled_at,p.content, c.record_version AS case_record_version, "
            "p.package_version = (SELECT MAX(package_version) FROM examiner_packages "
            "WHERE case_id=p.case_id) AS newest "
            "FROM examiner_packages p JOIN cases c USING (case_id) "
            "WHERE p.case_id=%s AND (%s::uuid IS NULL OR p.package_id=%s) "
            "AND (%s::uuid IS NULL OR c.examiner_id=%s) "
            "ORDER BY p.package_version DESC LIMIT 1",
            (case_id, package_id, package_id, owner, owner),
        ).fetchone()
    if row is None:
        return None
    return StoredPackage(
        package_id=row["package_id"],
        package_version=row["package_version"],
        status=row["status"],
        recommendation=row["recommendation"],
        assembled_by=row["assembled_by"],
        assembled_at=row["assembled_at"],
        current=bool(row["newest"]) and row["case_record_version"] == row["record_version"],
        content=PackageContent.model_validate(row["content"]),
    )


def build_package_service(database) -> ExaminerPackageService:
    """Production binding: the same DB-backed facts and policy as release eligibility."""
    from filewize.release_facts import DbReleaseFactsSource
    from filewize.release_store import ReleaseStore

    return ExaminerPackageService(
        database,
        DbReleaseFactsSource(database, ReleaseStore(database)),
        ReleasePolicy(simulation_mode=bool(database.settings.simulation_enabled)),
    )
