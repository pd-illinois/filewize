"""Read-only, time-ordered log of one claim's journey for the Examiner Workbench.

Every row is derived from a persisted backend record. A stage with no record is reported as
``unknown`` or ``not_yet``, never guessed. Only timestamps, status words and fixed labels leave
this module: no scores, document data, identifiers or free text.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from filewize.auth import Principal
from filewize.contracts import Contract
from filewize.errors import CaseError

Status = Literal[
    "completed", "in_progress", "waiting", "blocked", "not_yet", "not_applicable", "unknown"
]
Source = Literal["recorded", "inferred"]
FinishBasis = Literal["hold_released", "hold_retained"]
CLAIM_REFERENCE = re.compile(r"FW-[0-9]{4}-[A-F0-9]{8}")
AGENT_ROLES = {"FraudScoring": "fraud", "Verification": "verification"}
OPEN_STATUSES = {"in_progress", "waiting", "blocked"}

# Each lifecycle event and the only actor kind allowed to have written it.
EVENT_ACTORS = {
    "case.progressed.v1": "workflow_transport",
    "agent.completion_recorded": "agent_workload",
    "agent.tool_recorded": "agent_workload",
    "examiner.decision_recorded": "examiner_gateway",
    "execution.reserved": "workflow_transport",
    "execution.confirmed_simulated": "workflow_transport",
    "policy.auto_release_authorized": "policy_system",
}
FAILED_OUTCOMES = {"unavailable", "incomplete", "exception"}

# (stage label, Azure service). The position is the tie-break rank for equal timestamps.
CATALOGUE: tuple[tuple[str, str], ...] = (
    ("Filed from Portal", "Portal (Container App)"),
    ("Saved to database, outbox queued", "PostgreSQL"),
    ("Published to case-commands queue", "Service Bus"),
    ("Workflow picked up command", "Function App"),
    ("Workflow result applied to case", "Function App, PostgreSQL"),
    ("Documents attached", "Blob storage, PostgreSQL"),
    ("Document extraction recorded", "Document Intelligence"),
    ("Examiner notification published", "Service Bus"),
    ("Fraud work queued", "PostgreSQL"),
    ("Fraud work handed to dispatcher", "Service Bus, Dispatcher app"),
    ("Fraud agent accepted work", "Foundry (Fraud agent)"),
    ("Fraud tools called", "fraud-mcp, simulated AML"),
    ("Fraud report recorded", "Foundry, Dispatcher app"),
    ("Verification agent invoked", "Dispatcher app, Foundry"),
    ("Identity proofing recorded", "Verification agent"),
    ("Release eligibility evaluated", "Backend policy"),
    ("Examiner package assembled", "Backend"),
    ("Awaiting examiner review", "Examiner Workbench"),
    ("Examiner decision", "Examiner Workbench"),
    ("release_hold simulator receipt", "Backend simulator"),
)
(
    FILED,
    SAVED,
    BUS,
    PICKED_UP,
    APPLIED,
    DOCUMENTS,
    EXTRACTION,
    NOTIFIED,
    FRAUD_QUEUED,
    FRAUD_HANDED_OFF,
    FRAUD_ACCEPTED,
    FRAUD_TOOLS,
    FRAUD_REPORT,
    VERIFICATION_INVOKED,
    IDENTITY,
    ELIGIBILITY,
    PACKAGE,
    AWAITING,
    DECISION,
    RECEIPT,
) = range(len(CATALOGUE))
# Documents are uploaded before the claim is filed; every other earlier record is ignored.
PRE_FILING_OK = {DOCUMENTS}


class Phases(Contract):
    automated_seconds: float | None = None
    examiner_wait_seconds: float | None = None
    execution_seconds: float | None = None


class JourneyRow(Contract):
    seq: int
    at: datetime | None = None
    stage: str
    status: Status
    service: str
    source: Source | None = None
    step_seconds: float | None = None
    since_filing_seconds: float | None = None


class ClaimJourneyView(Contract):
    claim_reference: str
    filed_by: str
    filed_at: datetime
    as_of: datetime
    finished: bool
    finish_basis: FinishBasis | None = None
    finished_at: datetime | None = None
    total_seconds: float
    phases: Phases
    rows: list[JourneyRow]


class ClaimJourneyListItem(Contract):
    claim_reference: str
    filed_by: str
    filed_at: datetime
    current_stage: str
    stage_status: Status
    finished: bool
    total_seconds: float


@dataclass
class Evidence:
    status: Status
    at: datetime | None = None
    source: Source = "recorded"


def _seconds(start: datetime, end: datetime) -> float:
    return round(max((end - start).total_seconds(), 0.0), 1)


def _scope(principal: Principal) -> tuple[str, tuple]:
    if "Examiner" not in principal.roles:
        raise CaseError("role_not_permitted", 403)
    return "examiner_id = %s", (principal.subject,)


def _done(at: datetime | None) -> Evidence | None:
    return Evidence("completed", at) if at is not None else None


def _agent_stages(row, tools, completions, queued, handed_off, accepted, tool_stage, report):
    """Evidence for one agent's queue, hand-off, start, tool and report stages."""
    found: dict[int, Evidence] = {}
    if row is None:
        return found
    found[queued] = Evidence("completed", row["queued_at"])
    if row["published_at"] is not None:
        found[handed_off] = Evidence("completed", row["published_at"])
    elif row["status"] in ("queued", "retrying"):
        found[handed_off] = Evidence("in_progress", row["queued_at"])
    start = row["accepted_at"] or row["started_at"]
    if start is not None:
        found[accepted] = Evidence("completed", start)
    elif row["published_at"] is not None and row["status"] != "blocked":
        found[accepted] = Evidence("in_progress", row["published_at"])
    if tools:
        failed = any(item["outcome"] in FAILED_OUTCOMES for item in tools)
        pending = any(item["outcome"] == "pending" for item in tools)
        found[tool_stage] = Evidence(
            "blocked" if failed else "in_progress" if pending else "completed",
            max(item["at"] for item in tools),
        )
    outcomes = {item["outcome"]: item["at"] for item in completions or []}
    failed_at = next((outcomes[name] for name in FAILED_OUTCOMES if name in outcomes), None)
    if failed_at is not None:
        found[report] = Evidence("blocked", failed_at)
    elif "completed" in outcomes:
        found[report] = Evidence("completed", outcomes["completed"])
    elif "pending" in outcomes:
        found[report] = Evidence("in_progress", outcomes["pending"])
    elif row["completed_at"] is not None:
        found[report] = Evidence("completed", row["completed_at"])
    elif row["started_at"] is not None:
        found[report] = Evidence("in_progress", row["started_at"])
    if row["status"] == "blocked" and report not in found:
        pending_stage = next(
            (stage for stage in (accepted, tool_stage, report) if stage not in found), report
        )
        found[pending_stage] = Evidence("blocked", row["queued_at"])
    elif row["status"] == "blocked" and found[report].status != "completed":
        found[report] = Evidence("blocked", found[report].at)
    return found


def build(case, facts, as_of: datetime, filed_by: str) -> ClaimJourneyView:
    """Project stored records into the journey. Pure: all database reads happen in the caller."""
    filed_at = case["created_at"]
    state = case["state"]
    events = facts["events"]

    def event(code, role=None):
        return events.get((code, role))

    found: dict[int, Evidence] = {FILED: Evidence("completed", filed_at)}
    outbox = facts["exam_outbox"]
    found[SAVED] = Evidence("completed", outbox["created_at"] if outbox else filed_at)
    submitted = facts["case_outbox"]
    if submitted is not None:
        found[BUS] = (
            Evidence("completed", submitted["published_at"])
            if submitted["published_at"] is not None
            else Evidence("in_progress", filed_at)
        )
    applied = _done(event("case.progressed.v1"))
    if applied:
        found[APPLIED] = applied
        found[PICKED_UP] = Evidence("completed", None, "inferred")
    if facts["documents_at"] is not None:
        found[DOCUMENTS] = Evidence("completed", facts["documents_at"])
    if facts["extraction_at"] is not None:
        found[EXTRACTION] = Evidence("completed", facts["extraction_at"])
    if outbox is not None:
        found[NOTIFIED] = (
            Evidence("completed", outbox["published_at"])
            if outbox["published_at"] is not None
            else Evidence("in_progress", outbox["created_at"])
        )
    found.update(
        _agent_stages(
            facts["work"].get("fraud"),
            facts["tools"].get("fraud"),
            facts["completions"].get("fraud"),
            FRAUD_QUEUED,
            FRAUD_HANDED_OFF,
            FRAUD_ACCEPTED,
            FRAUD_TOOLS,
            FRAUD_REPORT,
        )
    )
    verification = facts["work"].get("verification")
    if verification is not None:
        start = (
            verification["accepted_at"]
            or verification["started_at"]
            or verification["published_at"]
        )
        if start is not None:
            found[VERIFICATION_INVOKED] = Evidence("completed", start)
        elif verification["status"] == "blocked":
            found[VERIFICATION_INVOKED] = Evidence("blocked", verification["queued_at"])
        else:
            found[VERIFICATION_INVOKED] = Evidence("in_progress", verification["queued_at"])
    if facts["identity_at"] is not None:
        found[IDENTITY] = Evidence("completed", facts["identity_at"])
    elif verification is not None and verification["status"] == "blocked":
        found[IDENTITY] = Evidence("blocked", verification["queued_at"])
    eligibility = facts["eligibility"]
    if eligibility is not None:
        found[ELIGIBILITY] = Evidence(
            "blocked"
            if eligibility["latest_action"] == "release_eligibility_unavailable"
            else "completed",
            eligibility["first_at"],
        )
    package_at = facts["package_at"]
    if package_at is not None:
        found[PACKAGE] = Evidence("completed", package_at)

    decision = event("examiner.decision_recorded")
    auto_release = event("policy.auto_release_authorized")
    receipt = event("execution.confirmed_simulated") or facts["confirmed_at"]
    released = state == "HoldReleased" and receipt is not None
    retained = state == "Held" and decision is not None
    if decision is not None:
        found[AWAITING] = Evidence(
            "completed", package_at, "recorded" if package_at is not None else "inferred"
        )
        found[DECISION] = Evidence("completed", decision)
    elif auto_release is not None:
        found[AWAITING] = Evidence("not_applicable", None)
        found[DECISION] = Evidence("not_applicable", None)
    elif state == "NeedsExaminerReview":
        found[AWAITING] = Evidence("waiting", package_at)
    if released:
        found[RECEIPT] = Evidence("completed", receipt)
    elif retained:
        found[RECEIPT] = Evidence("not_applicable", None)
    elif state == "ExecutionPending":
        found[RECEIPT] = Evidence("in_progress", event("execution.reserved"))

    # Records older than the filing are clock skew or leftovers, except documents.
    for stage, item in list(found.items()):
        if item.at is not None and item.at < filed_at and stage not in PRE_FILING_OK:
            del found[stage]

    latest_reached = max(found)
    rows: list[JourneyRow] = []
    running = filed_at
    keyed = []
    for stage, (label, service) in enumerate(CATALOGUE):
        item = found.get(stage)
        if item is None:
            status: Status = "unknown" if stage < latest_reached else "not_yet"
            item = Evidence(status, None, "recorded")
        key = item.at if item.at is not None else running
        if item.at is not None and item.at >= running:
            running = item.at
        keyed.append((key, stage, label, service, item))
    keyed.sort(key=lambda entry: (entry[0], entry[1]))

    previous: datetime | None = None
    for seq, (_, _, label, service, item) in enumerate(keyed, start=1):
        step = since = None
        post_filing = item.at is not None and item.at >= filed_at
        if post_filing:
            since = _seconds(filed_at, item.at)
            if item.source == "recorded" and previous is not None:
                step = _seconds(previous, item.at)
            previous = item.at
        has_source = item.status not in ("not_yet", "unknown", "not_applicable")
        rows.append(
            JourneyRow(
                seq=seq,
                at=item.at,
                stage=label,
                status=item.status,
                service=service,
                source=item.source if has_source else None,
                step_seconds=step,
                since_filing_seconds=since,
            )
        )

    finished = released or retained
    finished_at = receipt if released else decision if retained else None
    finish_basis: FinishBasis | None = (
        "hold_released" if released else "hold_retained" if retained else None
    )
    end = finished_at if finished_at is not None else as_of
    wait_end = decision if decision is not None else None
    phases = Phases(
        automated_seconds=_seconds(filed_at, package_at) if package_at is not None else None,
        examiner_wait_seconds=(
            _seconds(package_at, wait_end)
            if package_at is not None and wait_end is not None
            else _seconds(package_at, as_of)
            if package_at is not None and state == "NeedsExaminerReview"
            else None
        ),
        execution_seconds=(
            _seconds(decision, receipt) if released and decision is not None else None
        ),
    )
    return ClaimJourneyView(
        claim_reference=case["claim_reference"],
        filed_by=filed_by,
        filed_at=filed_at,
        as_of=as_of,
        finished=finished,
        finish_basis=finish_basis,
        finished_at=finished_at,
        total_seconds=_seconds(filed_at, end),
        phases=phases,
        rows=rows,
    )


def current_stage(view: ClaimJourneyView) -> JourneyRow:
    """The open row if any, else the last row that has been reached."""
    open_rows = [row for row in view.rows if row.status in OPEN_STATUSES]
    if open_rows:
        return open_rows[-1]
    reached = [row for row in view.rows if row.status == "completed"]
    return reached[-1] if reached else view.rows[0]


class ClaimJourney:
    def __init__(self, database):
        self.database = database

    def _enabled(self):
        if not self.database.settings.journey_dashboard_enabled:
            raise CaseError("case_not_found", 404)

    def _persona(self, taxpayer_id) -> str:
        return self.database.settings.journey_personas.get(taxpayer_id, "Unlabelled taxpayer")

    def list_for(self, principal: Principal) -> list[ClaimJourneyListItem]:
        self._enabled()
        scope, params = _scope(principal)
        with self.database.transaction() as connection:
            cases = connection.execute(
                "SELECT case_id,claim_reference,taxpayer_id,state,created_at FROM cases "
                f"WHERE {scope} ORDER BY created_at DESC LIMIT 100",
                params,
            ).fetchall()
            facts = {case["case_id"]: self._facts(connection, case["case_id"]) for case in cases}
        as_of = datetime.now(UTC)
        items = []
        for case in cases:
            view = build(case, facts[case["case_id"]], as_of, self._persona(case["taxpayer_id"]))
            stage = current_stage(view)
            items.append(
                ClaimJourneyListItem(
                    claim_reference=view.claim_reference,
                    filed_by=view.filed_by,
                    filed_at=view.filed_at,
                    current_stage=stage.stage,
                    stage_status=stage.status,
                    finished=view.finished,
                    total_seconds=view.total_seconds,
                )
            )
        return items

    def get(self, principal: Principal, claim_reference: str) -> ClaimJourneyView:
        self._enabled()
        scope, params = _scope(principal)
        if not CLAIM_REFERENCE.fullmatch(claim_reference):
            raise CaseError("case_not_found", 404)
        with self.database.transaction() as connection:
            case = connection.execute(
                "SELECT case_id,claim_reference,taxpayer_id,state,created_at FROM cases "
                f"WHERE claim_reference = %s AND {scope}",
                (claim_reference, *params),
            ).fetchone()
            if case is None:
                raise CaseError("case_not_found", 404)
            facts = self._facts(connection, case["case_id"])
        return build(case, facts, datetime.now(UTC), self._persona(case["taxpayer_id"]))

    @staticmethod
    def _facts(connection, case_id) -> dict:
        """Gather the minimal columns granted to the journey role; no payloads or identifiers."""
        exam_outbox = connection.execute(
            "SELECT created_at,published_at FROM examiner_submission_outbox WHERE case_id=%s",
            (case_id,),
        ).fetchone()
        case_outbox = connection.execute(
            "SELECT published_at FROM outbox WHERE case_id=%s AND kind='case.submitted.v1' "
            "ORDER BY published_at NULLS LAST LIMIT 1",
            (case_id,),
        ).fetchone()
        documents_at = connection.execute(
            "SELECT MAX(uploaded_at) AS at FROM uploaded_documents WHERE case_id=%s", (case_id,)
        ).fetchone()["at"]
        verification_at = {
            row["kind"]: row["at"]
            for row in connection.execute(
                "SELECT kind,MIN(recorded_at) AS at FROM verification_results WHERE case_id=%s "
                "AND kind IN ('document_extraction','identity_proofing') GROUP BY kind",
                (case_id,),
            ).fetchall()
        }
        eligibility = connection.execute(
            "SELECT MIN(occurred_at) AS first_at,"
            "(ARRAY_AGG(action ORDER BY occurred_at DESC))[1] AS latest_action "
            "FROM release_eligibility_audit WHERE case_id=%s HAVING COUNT(*) > 0",
            (case_id,),
        ).fetchone()
        package_at = connection.execute(
            "SELECT MIN(assembled_at) AS at FROM examiner_packages WHERE case_id=%s", (case_id,)
        ).fetchone()["at"]
        confirmed_at = connection.execute(
            "SELECT confirmed_at FROM operations WHERE case_id=%s AND status='confirmed'",
            (case_id,),
        ).fetchone()
        work_rows = connection.execute(
            "SELECT DISTINCT ON (role) role,status,queued_at,published_at,accepted_at,"
            "started_at,completed_at FROM agent_delivery_work WHERE case_id=%s "
            "ORDER BY role,queued_at DESC",
            (case_id,),
        ).fetchall()
        event_rows = connection.execute(
            "SELECT code,actor_kind,execution->>'agent_role' AS role,"
            "execution->>'outcome' AS outcome,MIN(occurred_at) AS at,MAX(occurred_at) AS last_at "
            "FROM case_events WHERE case_id=%s AND code = ANY(%s) "
            "GROUP BY code,actor_kind,execution->>'agent_role',execution->>'outcome'",
            (case_id, list(EVENT_ACTORS)),
        ).fetchall()
        events: dict[tuple[str, str | None], datetime] = {}
        tools: dict[str, list] = defaultdict(list)
        completions: dict[str, list] = defaultdict(list)
        for row in event_rows:
            if EVENT_ACTORS.get(row["code"]) != row["actor_kind"]:
                continue
            agent = AGENT_ROLES.get(row["role"])
            if row["code"] == "agent.tool_recorded":
                if agent:
                    tools[agent].append({"outcome": row["outcome"], "at": row["last_at"]})
            elif row["code"] == "agent.completion_recorded":
                if agent:
                    completions[agent].append({"outcome": row["outcome"], "at": row["at"]})
            else:
                key = (row["code"], None)
                events[key] = min(row["at"], events.get(key, row["at"]))
        return {
            "exam_outbox": exam_outbox,
            "case_outbox": case_outbox,
            "documents_at": documents_at,
            "extraction_at": verification_at.get("document_extraction"),
            "identity_at": verification_at.get("identity_proofing"),
            "eligibility": eligibility,
            "package_at": package_at,
            "confirmed_at": confirmed_at["confirmed_at"] if confirmed_at else None,
            "work": {
                AGENT_ROLES[row["role"]]: row for row in work_rows if row["role"] in AGENT_ROLES
            },
            "events": events,
            "tools": dict(tools),
            "completions": dict(completions),
        }
