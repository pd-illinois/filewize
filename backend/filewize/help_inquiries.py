"""Read-only list of taxpayer Help inquiries for the examiner who currently owns the claim.

Inquiries are opened by the Help exchange (`help_service`) and audited there. This module only
reads. It exposes no taxpayer identity or free text: a category, a status, a time and the claim.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from filewize.auth import Principal
from filewize.contracts import Contract
from filewize.errors import CaseError

MAX_INQUIRIES = 100


class HelpInquiry(Contract):
    inquiry_id: UUID
    case_id: UUID
    claim_reference: str
    category: Literal["claim_status", "verification_help", "other"]
    status: Literal["open", "closed"]
    created_at: datetime


class HelpInquiries:
    def __init__(self, database):
        self.database = database

    def list_for(self, principal: Principal) -> list[HelpInquiry]:
        if "Examiner" not in principal.roles:
            raise CaseError("examiner_role_required", 403)
        # Scope by the case's current owner, so a reassigned claim's inquiry follows the claim.
        with self.database.transaction() as connection:
            rows = connection.execute(
                "SELECT i.inquiry_id,i.case_id,c.claim_reference,i.category,i.status,i.created_at "
                "FROM taxpayer_inquiries i JOIN cases c ON c.case_id=i.case_id "
                "WHERE c.examiner_id=%s "
                "ORDER BY (i.status='open') DESC, i.created_at DESC LIMIT %s",
                (principal.subject, MAX_INQUIRIES),
            ).fetchall()
        return [HelpInquiry(**row) for row in rows]
