import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_EXAMINER, OTHER_TAXPAYER, TAXPAYER
from filewize.auth import Principal
from filewize.claim_journey import CATALOGUE, ClaimJourney, build, current_stage
from filewize.cloud.bootstrap import grant_examiner_journey
from psycopg import errors, sql
from test_agent_delivery import create_delivery
from test_cloud_bootstrap import RoleDatabase

EXAMINER_PRINCIPAL = Principal(EXAMINER, frozenset({"Examiner"}))
T0 = datetime(2026, 12, 18, 13, 2, 11, tzinfo=UTC)


def at(seconds):
    return T0 + timedelta(seconds=seconds)


def case(state="Submitted"):
    return {"claim_reference": "FW-2026-0A1B2C3D", "state": state, "created_at": T0}


def work(**times):
    base = {"status": "completed", "queued_at": at(14), "published_at": None}
    base.update(accepted_at=None, started_at=None, completed_at=None)
    return {**base, **times}


def facts(**override):
    base = {
        "exam_outbox": {"created_at": at(0), "published_at": at(7)},
        "case_outbox": {"published_at": at(3)},
        "documents_at": None,
        "extraction_at": None,
        "identity_at": None,
        "eligibility": None,
        "package_at": None,
        "confirmed_at": None,
        "work": {},
        "events": {("case.progressed.v1", None): at(8)},
        "tools": {},
        "completions": {},
    }
    return {**base, **override}


NOW = at(600)


def render(state="Submitted", now=NOW, **override):
    return build(case(state), facts(**override), now, "John Watson")


def row(view, stage):
    return next(item for item in view.rows if item.stage == stage)


def test_catalogue_rows_are_complete_and_ordered_by_time_then_rank():
    view = render(documents_at=at(-30))
    assert [item.seq for item in view.rows] == list(range(1, len(CATALOGUE) + 1))
    assert {item.stage for item in view.rows} == {label for label, _ in CATALOGUE}
    timed = [item.at for item in view.rows if item.at is not None]
    assert timed == sorted(timed)
    # Same-second records keep catalogue order: "Filed" precedes "Saved".
    same = [item.stage for item in view.rows if item.at == at(0)]
    assert same == ["Filed from Portal", "Saved to database, outbox queued"]


def test_step_and_since_filing_times_and_inferred_rows_have_no_step():
    view = render()
    bus = row(view, "Published to case-commands queue")
    assert (bus.step_seconds, bus.since_filing_seconds, bus.source) == (3.0, 3.0, "recorded")
    applied = row(view, "Workflow result applied to case")
    assert (applied.step_seconds, applied.since_filing_seconds) == (1.0, 8.0)
    picked = row(view, "Workflow picked up command")
    assert (picked.source, picked.at, picked.step_seconds) == ("inferred", None, None)
    # Inferred row sits between its neighbours.
    labels = [item.stage for item in view.rows]
    assert labels.index(picked.stage) == labels.index(bus.stage) + 1


def test_documents_uploaded_before_filing_are_kept_without_durations():
    view = render(documents_at=at(-30))
    documents = row(view, "Documents attached")
    assert documents.status == "completed" and documents.at == at(-30)
    assert (documents.step_seconds, documents.since_filing_seconds) == (None, None)
    assert view.total_seconds == 600


def test_other_records_older_than_the_filing_are_ignored():
    view = render(extraction_at=at(-5))
    assert row(view, "Document extraction recorded").status == "unknown"


def test_open_claim_reports_elapsed_so_far_and_waiting_examiner():
    view = render("NeedsExaminerReview", package_at=at(100))
    assert (view.finished, view.finish_basis, view.finished_at) == (False, None, None)
    assert view.total_seconds == 600
    assert view.phases.automated_seconds == 100
    assert view.phases.examiner_wait_seconds == 500
    assert view.phases.execution_seconds is None
    awaiting = row(view, "Awaiting examiner review")
    assert awaiting.status == "waiting"
    assert row(view, "Examiner decision").status == "not_yet"
    assert current_stage(view).stage == "Awaiting examiner review"


def test_released_claim_is_finished_at_the_simulator_receipt():
    view = render(
        "HoldReleased",
        package_at=at(100),
        events={
            ("case.progressed.v1", None): at(8),
            ("examiner.decision_recorded", None): at(400),
            ("execution.confirmed_simulated", None): at(470),
        },
    )
    assert (view.finished, view.finish_basis, view.finished_at) == (True, "hold_released", at(470))
    assert view.total_seconds == 470
    assert (
        view.phases.automated_seconds,
        view.phases.examiner_wait_seconds,
        view.phases.execution_seconds,
    ) == (100, 300, 70)
    assert row(view, "release_hold simulator receipt").status == "completed"
    assert current_stage(view).stage == "release_hold simulator receipt"


def test_released_claim_falls_back_to_the_confirmed_operation_time():
    view = render(
        "HoldReleased",
        package_at=at(100),
        confirmed_at=at(450),
        events={("examiner.decision_recorded", None): at(400)},
    )
    assert view.finished and view.finished_at == at(450)


def test_retained_hold_is_finished_at_the_decision_and_has_no_receipt():
    view = render(
        "Held",
        package_at=at(100),
        events={("examiner.decision_recorded", None): at(250)},
    )
    assert (view.finished, view.finish_basis, view.total_seconds) == (True, "hold_retained", 250)
    assert row(view, "release_hold simulator receipt").status == "not_applicable"
    assert view.phases.execution_seconds is None


@pytest.mark.parametrize(
    ("state", "events"),
    [
        ("Held", {}),
        ("HoldReleased", {"examiner.decision_recorded": at(400)}),
        ("ExecutionPending", {"examiner.decision_recorded": at(400)}),
        ("DecisionRecorded", {"examiner.decision_recorded": at(400)}),
    ],
)
def test_claim_is_not_finished_without_both_state_and_event(state, events):
    view = render(state, events={(code, None): when for code, when in events.items()})
    assert view.finished is False and view.total_seconds == 600


def test_execution_pending_is_in_progress():
    view = render(
        "ExecutionPending",
        package_at=at(100),
        events={
            ("examiner.decision_recorded", None): at(400),
            ("execution.reserved", None): at(410),
        },
    )
    receipt = row(view, "release_hold simulator receipt")
    assert (receipt.status, receipt.at) == ("in_progress", at(410))


def test_auto_release_marks_examiner_stages_not_applicable():
    view = render(
        "HoldReleased",
        events={
            ("policy.auto_release_authorized", None): at(90),
            ("execution.confirmed_simulated", None): at(95),
        },
    )
    assert view.finished and row(view, "Examiner decision").status == "not_applicable"


def test_agent_stages_reflect_queue_dispatch_start_tools_and_report():
    view = render(
        work={
            "fraud": work(
                status="started",
                published_at=at(18),
                accepted_at=at(21),
                started_at=at(22),
            ),
            "verification": work(status="queued", queued_at=at(30)),
        },
        tools={"fraud": [{"outcome": "completed", "at": at(30)}]},
        completions={"fraud": [{"outcome": "completed", "at": at(40)}]},
        identity_at=at(80),
    )
    assert row(view, "Fraud work queued").status == "completed"
    assert row(view, "Fraud agent accepted work").at == at(21)
    assert row(view, "Fraud tools called").status == "completed"
    assert row(view, "Fraud report recorded").at == at(40)
    assert row(view, "Verification agent invoked").status == "in_progress"
    assert row(view, "Identity proofing recorded").at == at(80)


@pytest.mark.parametrize("outcome", ["exception", "incomplete", "unavailable"])
def test_failed_fraud_tool_or_report_is_blocked_never_completed(outcome):
    view = render(
        work={"fraud": work(status="started", published_at=at(18), accepted_at=at(21))},
        tools={"fraud": [{"outcome": outcome, "at": at(30)}]},
        completions={"fraud": [{"outcome": outcome, "at": at(40)}]},
    )
    assert row(view, "Fraud tools called").status == "blocked"
    assert row(view, "Fraud report recorded").status == "blocked"
    assert current_stage(view).status == "blocked"


def test_blocked_work_row_blocks_the_first_unfinished_stage():
    view = render(work={"fraud": work(status="blocked", published_at=at(18))})
    assert row(view, "Fraud agent accepted work").status == "blocked"


def test_unavailable_release_evaluation_is_blocked():
    view = render(
        eligibility={"first_at": at(90), "latest_action": "release_eligibility_unavailable"}
    )
    assert row(view, "Release eligibility evaluated").status == "blocked"


def test_unpublished_outbox_is_in_progress_and_missing_source_is_unknown_or_not_yet():
    view = render(
        case_outbox={"published_at": None},
        exam_outbox={"created_at": at(0), "published_at": None},
        events={},
    )
    assert row(view, "Published to case-commands queue").status == "in_progress"
    assert row(view, "Examiner notification published").status == "in_progress"
    assert row(view, "Fraud work queued").status == "not_yet"
    gap = render(identity_at=at(80))
    assert row(gap, "Fraud work queued").status == "unknown"
    assert row(gap, "Examiner decision").status == "not_yet"


def test_view_never_carries_identifiers_or_free_text():
    body = json.dumps(
        render(
            work={"fraud": work(status="started", accepted_at=at(21))},
            tools={"fraud": [{"outcome": "secret-0.99", "at": at(30)}]},
        ).model_dump(mode="json")
    )
    assert "secret" not in body and "taxpayer" not in body and "case_id" not in body


@pytest.fixture
def enabled(database):
    database.settings.journey_dashboard_enabled = True
    database.settings.journey_personas = {TAXPAYER: "John Watson"}
    return database


@pytest.fixture
def d(enabled, principal, sample_quarantine, monkeypatch):
    return create_delivery(
        enabled,
        principal,
        sample_quarantine,
        monkeypatch,
        scenario="clean_eligible",
        simulation_enabled=True,
        clear_admissions=False,
    )


def test_service_scopes_to_the_assigned_examiner_and_fails_closed(d, database):
    journey = ClaimJourney(d.database)
    view = journey.get(EXAMINER_PRINCIPAL, d.case.claim_reference)
    assert view.filed_by == "John Watson" and view.rows[0].status == "completed"
    assert [item.claim_reference for item in journey.list_for(EXAMINER_PRINCIPAL)] == [
        d.case.claim_reference
    ]
    assert journey.list_for(EXAMINER_PRINCIPAL)[0].finished is False
    for stranger in (
        Principal(OTHER_EXAMINER, frozenset({"Examiner"})),
        Principal(OTHER_TAXPAYER, frozenset({"Examiner"})),
    ):
        with pytest.raises(Exception) as error:
            journey.get(stranger, d.case.claim_reference)
        assert (error.value.code, error.value.status) == ("case_not_found", 404)
        assert journey.list_for(stranger) == []
    for principal in (
        Principal(TAXPAYER, frozenset({"Taxpayer"})),
        Principal(EXAMINER, frozenset()),
    ):
        with pytest.raises(Exception) as error:
            journey.get(principal, d.case.claim_reference)
        assert (error.value.code, error.value.status) == ("role_not_permitted", 403)
    with pytest.raises(Exception) as error:
        journey.get(EXAMINER_PRINCIPAL, "fw-2026-abcdef12")
    assert error.value.status == 404
    database.settings.journey_dashboard_enabled = False
    with pytest.raises(Exception) as error:
        journey.list_for(EXAMINER_PRINCIPAL)
    assert error.value.status == 404


def test_unforgeable_events_from_the_wrong_actor_are_ignored(d):
    with d.database.transaction() as connection:
        connection.execute(
            "INSERT INTO case_events (event_id,case_id,record_version,code,actor_id,actor_kind,"
            "source_message_id,occurred_at) SELECT %s,case_id,record_version,"
            "'examiner.decision_recorded',%s,'taxpayer',%s,now() FROM cases WHERE case_id=%s",
            (uuid4(), uuid4(), uuid4(), d.case.case_id),
        )
        connection.execute("UPDATE cases SET state='Held' WHERE case_id=%s", (d.case.case_id,))
    view = ClaimJourney(d.database).get(EXAMINER_PRINCIPAL, d.case.claim_reference)
    assert view.finished is False


def test_examiner_journey_role_reads_only_the_granted_columns(d, enabled):
    role = f"test_examiner_journey_{uuid4().hex[:12]}"
    with enabled.transaction() as connection:
        connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        name = connection.execute("SELECT current_database() AS name").fetchone()["name"]
        grant_examiner_journey(connection, name, role)
        grant_examiner_journey(connection, name, role)
    restricted = RoleDatabase(enabled, role)
    detail = ClaimJourney(restricted).get(EXAMINER_PRINCIPAL, d.case.claim_reference)
    assert detail.rows[0].status == "completed"
    assert [
        item.claim_reference for item in ClaimJourney(restricted).list_for(EXAMINER_PRINCIPAL)
    ] == [d.case.claim_reference]
    for statement in (
        "SELECT kind,published_at FROM outbox",
        "SELECT status,confirmed_at FROM operations",
        "SELECT kind,recorded_at FROM verification_results",
        "SELECT action,outcome FROM release_eligibility_audit",
        "SELECT uploaded_at FROM uploaded_documents",
    ):
        with restricted.transaction() as connection:
            connection.execute(statement)
    for statement in (
        "SELECT payload FROM outbox",
        "SELECT last_error FROM outbox",
        "SELECT * FROM uploaded_documents",
        "SELECT taxpayer_id FROM uploaded_documents",
        "SELECT content_sha256 FROM uploaded_documents",
        "SELECT payload FROM verification_results",
        "SELECT * FROM verification_results",
        "SELECT reason_codes FROM release_eligibility_audit",
        "SELECT actor FROM release_eligibility_audit",
        "SELECT authorization_payload FROM operations",
        "UPDATE outbox SET kind=kind",
        "DELETE FROM verification_results",
        "UPDATE operations SET status=status",
        "SELECT * FROM cases",
        "SELECT actor_id FROM case_events",
    ):
        with pytest.raises(errors.InsufficientPrivilege):
            with restricted.transaction() as connection:
                connection.execute(statement)
