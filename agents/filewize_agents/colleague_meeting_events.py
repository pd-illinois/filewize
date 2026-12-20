from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from .contracts import Contract


class OccurrenceEvent(Contract):
    event_id: str = Field(min_length=1, max_length=256)
    meeting_id: str = Field(min_length=1, max_length=512)
    occurrence_id: str = Field(min_length=1, max_length=512)
    call_id: UUID
    kind: Literal["started", "ended", "transcript_ready"]
    occurred_at: AwareDatetime
