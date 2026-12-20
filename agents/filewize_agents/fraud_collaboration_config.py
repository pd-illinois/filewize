"""Compatible configuration names for the Fraud collaboration boundary."""

import os

from .bindings import AgentFailure


def collaboration_setting(name: str, default: str | None = None) -> str | None:
    current = f"FILEWIZE_FRAUD_COLLABORATION_{name}"
    legacy = f"FILEWIZE_COLLEAGUE_{name}"
    new_value, old_value = os.environ.get(current), os.environ.get(legacy)
    if new_value is not None and old_value is not None and new_value != old_value:
        raise AgentFailure("fraud_collaboration_configuration_conflict")
    if new_value is not None:
        return new_value
    return old_value if old_value is not None else default


def required_collaboration_setting(name: str) -> str:
    value = collaboration_setting(name)
    if value is None:
        raise KeyError(f"FILEWIZE_FRAUD_COLLABORATION_{name}")
    return value
