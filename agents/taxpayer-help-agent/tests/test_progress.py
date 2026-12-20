import json

import pytest

from agent.progress import progress_for, with_progress


@pytest.mark.parametrize(
    ("state", "label", "expected"),
    [
        (
            "Submitted",
            "Submitted",
            [
                "1. Submitted: current stage",
                "2. Under review: not reached",
                "3. Decision: not reached",
                "4. Processing: not reached",
            ],
        ),
        (
            "Assessing",
            "Under review",
            [
                "1. Submitted: completed",
                "2. Under review: current stage",
                "3. Decision: not reached",
                "4. Processing: not reached",
            ],
        ),
        (
            "ExecutionPending",
            "Processing",
            [
                "1. Submitted: completed",
                "2. Under review: completed",
                "3. Decision: completed",
                "4. Processing: current stage",
            ],
        ),
        (
            "HoldReleased",
            "Hold released",
            [
                "1. Submitted: completed",
                "2. Under review: completed",
                "3. Decision: completed",
                "4. Hold released: completed",
            ],
        ),
    ],
)
def test_tracker_matches_the_portal(state, label, expected):
    progress = progress_for(state)
    assert progress["status_label"] == label
    assert progress["your_filing_progress"] == expected


def test_verification_is_flagged_as_needing_attention():
    progress = progress_for("AwaitingTaxpayer")
    assert progress["status_label"] == "Action needed"
    assert progress["needs_attention"] is True
    assert progress["your_filing_progress"][1] == "2. Under review: current stage"


def test_unknown_state_is_left_without_a_tracker():
    claim = {"state": "SomethingNew", "claim_reference": "SYN-1"}
    assert progress_for("SomethingNew") is None
    assert with_progress(claim) == claim
    assert "progress" in with_progress({"state": "Submitted"})
    json.dumps(with_progress({"state": "Held"}))
