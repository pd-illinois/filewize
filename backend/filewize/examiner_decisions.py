"""Examiner-scoped access to evidence packages and package-bound decisions.

The decision always belongs to the authenticated examiner. This module only checks that the
examiner is deciding on the current evidence package for a case they own, binds the request
to that package, and audits the attempt. Staging and executing the decision stay with the
existing examiner-decision workflow. No agent identity holds the Examiner role, and nothing
here mints an approval: a release is never authorized by a package or a recommendation.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from filewize.auth import Principal
from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.examiner_packages import Recommendation, StoredPackage, read_package
from filewize.release_eligibility import DEFAULT_DECISION_TTL

RELEASE = "release_hold_simulated"


class PackageDecisionInput(Contract):
    request_id: UUID
    package_id: UUID
    expected_record_version: int
    action: Literal["release_hold_simulated", "retain_hold"]
    rationale: Literal["reviewed_synthetic_evidence", "additional_review_required"]


class ExaminerDecisions:
    def __init__(self, database, *, clock: Callable[[], datetime] | None = None):
        self.database = database
        self._clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def _examiner(principal: Principal) -> UUID:
        if "Examiner" not in principal.roles:
            raise CaseError("examiner_role_required", 403)
        return principal.subject

    def package(self, principal: Principal, case_id: UUID) -> StoredPackage:
        found = read_package(self.database, case_id, owner=self._examiner(principal))
        if found is None:
            raise CaseError("package_not_found", 404)
        return found

    def authorize(self, principal: Principal, case_id: UUID, body: PackageDecisionInput) -> bool:
        """Validate and bind the request; True when this exact request was already staged.

        A release must rest on a fresh, complete package that recommends release review.
        Retaining a hold is always safe, so it only needs the package to be current.
        """
        actor = self._examiner(principal)
        now = self._clock()
        package = read_package(self.database, case_id, body.package_id, owner=actor)
        if package is None:
            raise CaseError("package_not_found", 404)
        try:
            bound = self._bind(actor, case_id, body, now)
        except CaseError as error:
            self._audit("decision_rejected", actor, case_id, body, error.code, now)
            raise
        if bound and self._staged(body.request_id):
            return True
        self._audit("decision_requested", actor, case_id, body, "requested", now)
        try:
            self._check(package, body, now)
        except CaseError as error:
            self._audit("decision_rejected", actor, case_id, body, error.code, now)
            raise
        return False

    def staged(self, principal: Principal, case_id: UUID, body: PackageDecisionInput) -> None:
        self._audit(
            "decision_staged", principal.subject, case_id, body, "pending_local_ack", self._clock()
        )

    def rejected(
        self, principal: Principal, case_id: UUID, body: PackageDecisionInput, code: str
    ) -> None:
        self._audit("decision_rejected", principal.subject, case_id, body, code, self._clock())

    @staticmethod
    def _check(package: StoredPackage, body: PackageDecisionInput, now: datetime) -> None:
        if not package.current:
            raise CaseError("package_stale", 409)
        if package.content.record_version != body.expected_record_version:
            raise CaseError("stale_record_version", 409)
        if body.action != RELEASE:
            return
        if package.status != "ready" or package.recommendation is not Recommendation.RELEASE_REVIEW:
            raise CaseError("release_not_recommended", 409)
        if package.assembled_at + DEFAULT_DECISION_TTL <= now:
            raise CaseError("package_expired", 409)

    def _bind(self, actor: UUID, case_id: UUID, body: PackageDecisionInput, now: datetime) -> bool:
        """Insert the immutable binding; True when an identical one already existed."""
        with self.database.transaction() as connection:
            created = connection.execute(
                "INSERT INTO examiner_package_decisions (request_id,case_id,package_id,actor_id,"
                "expected_record_version,action,rationale,requested_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (request_id) DO NOTHING "
                "RETURNING request_id",
                (
                    body.request_id,
                    case_id,
                    body.package_id,
                    actor,
                    body.expected_record_version,
                    body.action,
                    body.rationale,
                    now,
                ),
            ).fetchone()
            row = connection.execute(
                "SELECT case_id,package_id,actor_id,expected_record_version,action,rationale "
                "FROM examiner_package_decisions WHERE request_id=%s",
                (body.request_id,),
            ).fetchone()
        same = (
            row["case_id"] == case_id
            and row["package_id"] == body.package_id
            and row["actor_id"] == actor
            and row["expected_record_version"] == body.expected_record_version
            and row["action"] == body.action
            and row["rationale"] == body.rationale
        )
        if not same:
            raise CaseError("idempotency_key_reused", 409)
        return created is None

    def _staged(self, request_id: UUID) -> bool:
        with self.database.transaction() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM examiner_decision_audit WHERE request_id=%s "
                    "AND action='decision_staged' LIMIT 1",
                    (request_id,),
                ).fetchone()
                is not None
            )

    def _audit(
        self,
        action: str,
        actor: UUID,
        case_id: UUID,
        body: PackageDecisionInput,
        code: str,
        now: datetime,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO examiner_decision_audit (event_id,occurred_at,action,actor_id,"
                "case_id,package_id,request_id,decision_action,outcome_code) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    uuid4(),
                    now,
                    action,
                    actor,
                    case_id,
                    body.package_id,
                    body.request_id,
                    body.action,
                    code,
                ),
            )
