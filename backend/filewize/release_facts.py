"""Backend-held facts for hold-release eligibility, loaded from durable state only.

``DbReleaseFactsSource`` is the production ``ReleaseFactsSource``. It is read-only and
composes the case controls, the committed Fraud/Verification assessments, the stored
verification results and the protected ID-extraction result. A caller never supplies
facts. Every gap, mismatch or storage failure surfaces as an absent fact or an exception;
``ReleaseEligibilityService`` turns both into a non-eligible decision, never a clean one.
"""

import logging
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID

from azure.core.exceptions import AzureError
from pydantic import ValidationError

from filewize.contracts import InputVersions
from filewize.errors import CaseError
from filewize.id_extraction import IdExtractionResult
from filewize.protected_store import protected_store
from filewize.release_eligibility import (
    HoldStatus,
    ReleaseEligibilityService,
    ReleaseFacts,
    ReleasePolicy,
)
from filewize.release_store import CHALLENGE, EXTRACTION, IDENTITY, TAMPERING, ReleaseStore

logger = logging.getLogger("filewize.release_facts")

_DUPLICATE_STATES = {"clear", "unavailable", "duplicate"}


def hold_status(controls) -> HoldStatus:
    """Map case controls to a hold status; anything malformed is UNKNOWN, never "no hold"."""
    holds = controls.get("holds") if isinstance(controls, dict) else None
    if not isinstance(holds, list) or not all(isinstance(item, str) for item in holds):
        return HoldStatus.UNKNOWN
    if not holds:
        return HoldStatus.NO_HOLD
    return HoldStatus.IDENTITY_HOLD if holds == ["identity"] else HoldStatus.OTHER_HOLD


def read_cached_extraction(settings, connection, case_row, now, store_factory=protected_store):
    """Return the cached ID extraction recorded for the case's current evidence version.

    The extraction is located through a recorded pointer, not a record-version key, so an
    unrelated record-version bump (an examiner decision) does not orphan it. A pointer for
    an older evidence version is stale and reads as absent.
    """
    pointer = ReleaseStore.latest(connection, case_row["case_id"], EXTRACTION)
    inputs = case_row["inputs"]
    evidence = inputs.get("evidence") if isinstance(inputs, dict) else None
    if pointer is None or evidence is None or pointer.evidence_version != evidence:
        return None
    try:
        with store_factory(settings) as store:
            result = IdExtractionResult.model_validate(
                store.get("id_extraction", pointer.result_id)
            )
    except (AzureError, CaseError, ValidationError, ValueError):
        logger.warning("release_facts_extraction_unavailable")
        return None
    if (
        result.case_id == case_row["case_id"]
        and result.result_id == pointer.result_id
        and result.document_id == pointer.document_id
        and result.expires_at > now
    ):
        return result
    return None


class DbReleaseFactsSource:
    def __init__(
        self,
        database,
        results: ReleaseStore,
        *,
        clock: Callable[[], datetime] | None = None,
        assessments: Callable | None = None,
        extraction_reader: Callable = read_cached_extraction,
    ):
        self.database = database
        self.results = results
        self._clock = clock or (lambda: datetime.now(UTC))
        self._assessments = assessments
        self._extraction_reader = extraction_reader

    def _read_assessments(self, connection, case, now):
        if self._assessments is not None:
            return self._assessments(connection, case, now)
        from filewize.agent_consumers import AgentConsumers

        return AgentConsumers(self.database).read_assessments(connection, case, now)

    @contextmanager
    def _load_scope(self):
        # A savepoint keeps a failed read from aborting the caller's shared transaction, so
        # the unavailable decision can still be audited and routed to the examiner.
        with self.database.transaction() as connection, connection.transaction():
            yield connection

    def load(self, case_id: UUID) -> ReleaseFacts | None:
        now = self._clock()
        with self._load_scope() as connection:
            case = connection.execute("SELECT * FROM cases WHERE case_id=%s", (case_id,)).fetchone()
            if case is None:
                return None
            controls = case["controls"]
            assessed = self._read_assessments(connection, case, now)
            risk, verification = assessed if assessed else (None, None)
            duplicate = (
                controls.get("duplicate_check") if isinstance(controls, dict) else "unavailable"
            )
            indicators = []
            if verification is not None and verification.document_completeness == "conflicting":
                indicators.append("conflicting_document_data")
            requirements = []
            if connection.execute(
                "SELECT 1 FROM taxpayer_inquiries WHERE case_id=%s AND status='open' LIMIT 1",
                (case_id,),
            ).fetchone():
                requirements.append("taxpayer_inquiry_open")
            if connection.execute(
                "SELECT 1 FROM supervisor_escalations WHERE case_id=%s "
                "AND status IN ('requested','under_review') LIMIT 1",
                (case_id,),
            ).fetchone():
                requirements.append("supervisor_escalation_open")
            # Neither representative route is identity proof, so either keeps the case in review.
            representative = connection.execute(
                "SELECT route FROM case_representatives WHERE case_id=%s", (case_id,)
            ).fetchone()
            if representative:
                requirements.append(f"representative_filing_{representative['route']}")
            return ReleaseFacts(
                case_id=case_id,
                inputs=InputVersions.model_validate(case["inputs"]),
                hold_status=hold_status(controls),
                duplicate_check=duplicate if duplicate in _DUPLICATE_STATES else "unavailable",
                risk=risk,
                unresolved_fraud_indicators=indicators,
                outstanding_examiner_requirements=requirements,
                identity=self.results.latest(connection, case_id, IDENTITY),
                extraction=self._extraction_reader(self.database.settings, connection, case, now),
                tampering=self.results.latest(connection, case_id, TAMPERING),
                challenge=self.results.latest(connection, case_id, CHALLENGE),
            )


def release_policy(settings) -> ReleasePolicy:
    """Demo exceptions apply only while simulating and only when their own switch is on."""
    simulating = bool(settings.simulation_enabled)
    return ReleasePolicy(
        simulation_mode=simulating,
        allow_demo_assurance=simulating and bool(settings.demo_assurance_enabled),
        allow_demo_specimen_waiver=bool(settings.specimen_waiver_digests),
        waive_unavailable_duplicate_check=simulating
        and bool(settings.demo_duplicate_waiver_enabled),
    )


def build_release_service(database) -> ReleaseEligibilityService:
    """Production binding: DB-backed facts and audit; simulated results only while simulating."""
    store = ReleaseStore(database)
    return ReleaseEligibilityService(
        facts=DbReleaseFactsSource(database, store),
        policy=release_policy(database.settings),
        audit=store.record_audit,
    )
