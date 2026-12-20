"""Deterministic filing-progress tracker shown to taxpayers.

Mirrors the portal's "Your filing progress" tracker (apps/portal/src/FilingProgress.tsx) so the
portal, portal chat and Teams describe a claim identically. The mapping is code, not model
output; it reads only the taxpayer-safe `state` already returned by the backend.
"""

from typing import Any

# state -> (status label, index of the current stage, needs attention)
_STATES: dict[str, tuple[str, int, bool]] = {
    "Submitted": ("Submitted", 0, False),
    "Assessing": ("Under review", 1, False),
    "AwaitingTaxpayer": ("Action needed", 1, True),
    "NeedsExaminerReview": ("Examiner review", 1, False),
    "DecisionRecorded": ("Decision recorded", 2, False),
    "ExecutionPending": ("Processing", 3, False),
    "HoldReleased": ("Hold released", 3, False),
    "Held": ("On hold", 2, True),
}


def progress_for(state: str) -> dict[str, Any] | None:
    """Return the four-stage tracker for a known case state, or None for an unknown one."""
    known = _STATES.get(state)
    if known is None:
        return None
    label, current, attention = known
    names = [
        "Submitted",
        "Under review",
        "Decision",
        "Hold released" if state == "HoldReleased" else "Processing",
    ]
    stages = []
    for index, name in enumerate(names):
        if state == "HoldReleased" or index < current:
            position = "completed"
        elif index == current:
            position = "current stage"
        else:
            position = "not reached"
        stages.append(f"{index + 1}. {name}: {position}")
    return {
        "status_label": label,
        "needs_attention": attention,
        "your_filing_progress": stages,
    }


def with_progress(claim: dict[str, Any]) -> dict[str, Any]:
    progress = progress_for(str(claim.get("state", "")))
    return claim if progress is None else {**claim, "progress": progress}
