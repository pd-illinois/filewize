import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from filewize_agents.colleague_reconciliation import ReconciliationInput, reconcile_pending


async def test_daily_run_is_bounded_and_exposes_remaining_work_without_forging_actor():
    cursor = {"queued_at": "2026-01-01T00:00:00Z", "work_id": str(uuid4())}
    page = {
        "work": [{"status": "queued", "processing_request": "persisted_dispatch_intent"}],
        "skipped_stale": 1,
        "has_more": True,
        "next_cursor": cursor,
    }
    authority = AsyncMock()
    authority.colleague_command.return_value = page
    result = await reconcile_pending(authority, ReconciliationInput(max_pages=2))
    assert result["processing_intents"] == 2 and result["remaining"]
    assert result["execution"] == "not_inferred" and result["skipped_stale"] == 2
    assert authority.colleague_command.await_count == 2
    assert all(call.args[0] is None for call in authority.colleague_command.call_args_list)
    assert authority.colleague_command.call_args.kwargs["cursor"].work_id == UUID(cursor["work_id"])


async def test_empty_daily_run_claims_no_processing():
    authority = AsyncMock()
    authority.colleague_command.return_value = {
        "work": [],
        "skipped_stale": 0,
        "has_more": False,
        "next_cursor": None,
    }
    result = await reconcile_pending(authority, ReconciliationInput())
    assert result["processing_intents"] == 0 and not result["remaining"]
    authority.colleague_command.assert_awaited_once()


async def test_remaining_expiry_cleanup_is_visible_even_without_a_queue_cursor():
    authority = AsyncMock()
    authority.colleague_command.return_value = {
        "work": [],
        "skipped_stale": 0,
        "has_more": False,
        "next_cursor": None,
        "expired_blocked": 10,
        "expiry_reconciliation_pending": True,
    }
    result = await reconcile_pending(authority, ReconciliationInput(max_pages=2))
    assert result["remaining"] and result["expiry_reconciliation_pending"]
    assert result["expired_blocked"] == 20 and result["next_cursor"] is None
    assert result["processing_intents"] == 0


def test_routine_template_remains_disabled_and_cannot_target_definition_by_accident():
    path = Path(__file__).parents[1] / "deployment" / "fraud-daily.routine.template.json"
    routine = json.loads(path.read_text())
    assert routine["enabled"] is False
    trigger = routine["triggers"]["default"]
    assert trigger["cron_expression"] == "0 9 * * *"
    assert trigger["time_zone"] == "America/New_York"
    assert routine["action"]["agent_name"] == "__VERIFIED_HIRED_TARGET_REQUIRED__"
    assert "case_id" not in routine["action"]["input"]
