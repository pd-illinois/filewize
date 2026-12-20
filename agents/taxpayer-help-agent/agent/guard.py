"""Deterministic pre-model input guard."""

import re

# Nine digits, optionally grouped 3-2-4 with hyphens or spaces, as in an SSN/ITIN.
_TAX_ID = re.compile(r"(?<!\d)\d{3}[-\s]?\d{2}[-\s]?\d{4}(?!\d)")

SENSITIVE_ID_REPLY = (
    "Please don't share a Social Security number or taxpayer ID in chat. "
    "I can answer general Pennsylvania tax questions without it. For questions about "
    "your own filing, use the secure taxpayer portal."
)


def contains_tax_identifier(message: str) -> bool:
    """True when the text looks like an SSN/ITIN; such messages never reach the model."""
    return _TAX_ID.search(message) is not None
