import json
import logging
import logging.config
import math
import os
import re
from functools import wraps
from typing import Any

_EMAIL_NOTIFICATION_TEMPLATES = {
    "agent_email_notification_received role=%s": ("agent_email_notification_received", 1),
    "agent_email_notification_rejected role=%s reason=%s sender_shape=%s failed=%s activity=%s": (
        "agent_email_notification_rejected",
        5,
    ),
}
_EMAIL_NOTIFICATION_FIELD_PATTERNS = (
    ("agent_role", re.compile(r"[A-Za-z]{1,30}")),
    ("reason", re.compile(r"[a-z_]{1,40}")),
    ("sender_shape", re.compile(r"[a-z]{1,10}")),
    ("failed_checks", re.compile(r"[a-z_,]{1,200}")),
    ("activity_shape", re.compile(r"[A-Za-z0-9_.:,|-]{1,120}")),
)


def _email_notification_fields(record: logging.LogRecord) -> dict[str, str]:
    """Codes only: fixed templates with arguments that match narrow code patterns."""
    template = _EMAIL_NOTIFICATION_TEMPLATES.get(record.msg)
    if template is None or not isinstance(record.args, tuple) or len(record.args) != template[1]:
        return {}
    fields = {"event": template[0]}
    for (name, pattern), value in zip(
        _EMAIL_NOTIFICATION_FIELD_PATTERNS, record.args, strict=False
    ):
        if isinstance(value, str) and pattern.fullmatch(value):
            fields[name] = value
    return fields


_DISPATCH_NOTIFY_HOOK_TEMPLATE = "dispatch_notify_hook outcome=%s"
_AGENT_RUN_FAILED_TEMPLATE = "agent_run_failed code=%s"
_DISPATCH_NOTIFY_SELFTEST_TEMPLATE = "dispatch_notify_selftest stage=%s outcome=%s"
_DISPATCH_NOTIFY_OUTCOME = re.compile(r"[a-z0-9_]{1,80}")
_DISPATCH_NOTIFY_STAGE = re.compile(r"[a-z0-9_]{1,16}")


def _dispatch_notify_fields(record: logging.LogRecord) -> dict[str, str]:
    """Notifier outcomes are built only from booleans and error class names, never messages."""
    args = record.args
    if not isinstance(args, tuple) or not all(isinstance(value, str) for value in args):
        return {}
    if (
        record.msg == _DISPATCH_NOTIFY_HOOK_TEMPLATE
        and len(args) == 1
        and _DISPATCH_NOTIFY_OUTCOME.fullmatch(args[0])
    ):
        return {"event": "dispatch_notify_hook", "outcome": args[0]}
    if (
        record.msg == _AGENT_RUN_FAILED_TEMPLATE
        and len(args) == 1
        and _DISPATCH_NOTIFY_OUTCOME.fullmatch(args[0])
    ):
        return {"event": "agent_run_failed", "code": args[0]}
    if (
        record.msg == _DISPATCH_NOTIFY_SELFTEST_TEMPLATE
        and len(args) == 2
        and _DISPATCH_NOTIFY_STAGE.fullmatch(args[0])
        and _DISPATCH_NOTIFY_OUTCOME.fullmatch(args[1])
    ):
        return {"event": "dispatch_notify_selftest", "stage": args[0], "outcome": args[1]}
    return {}


_TOKEN = r"[A-Za-z0-9_.-]{1,80}"
_CODE = r"[a-z0-9_.-]{1,80}(:[A-Z0-9_]{1,80})?|none|not_applicable"
_FAILURE_TEMPLATES = {
    "background_invocation_rejected role=%s code=%s status=%d elapsed_ms=%d": (
        ("role", r"[A-Za-z]{1,30}"),
        ("code", _CODE),
        ("status", r"\d{3}"),
        ("elapsed_ms", r"\d{1,9}"),
    ),
    "background_invocation_failed role=%s invocation_id=%s exception=%s code=%s "
    "cause=%s elapsed_ms=%d": (
        ("role", r"[A-Za-z]{1,30}"),
        ("invocation_id", r"[0-9a-fA-F-]{1,64}|unknown"),
        ("exception", _TOKEN),
        ("code", _CODE),
        ("cause", _TOKEN),
        ("elapsed_ms", r"\d{1,9}"),
    ),
    "authority_exchange_failed role=%s operation=%s exception=%s": (
        ("role", r"[A-Za-z]{1,30}"),
        ("operation", _TOKEN),
        ("exception", _TOKEN),
    ),
    "authority_exchange_cause role=%s operation=%s transport=%s chain=%s hint=%s detail=%s": (
        ("role", r"[A-Za-z]{1,30}"),
        ("operation", _TOKEN),
        ("transport", r"[a-z]{1,16}"),
        ("chain", r"[A-Za-z0-9_>]{1,400}"),
        ("hint", r"[a-z_,]{1,200}"),
        ("detail", r"[A-Za-z0-9_=,.>-]{1,400}"),
    ),
    "authority_tls_probe role=%s host=%s stage=%s outcome=%s exception=%s detail=%s issuer=%s": (
        ("role", r"[A-Za-z]{1,30}"),
        ("host", r"[a-z0-9.-]{1,120}"),
        ("stage", r"dns|tcp|tls|ok"),
        ("outcome", r"ok|fail"),
        ("exception", r"[A-Za-z0-9_]{1,60}|ok"),
        ("detail", r"[A-Za-z0-9_=,.-]{1,200}"),
        ("issuer", r"[A-Za-z0-9 _.-]{1,60}"),
    ),
    "authority_dispatch_failed role=%s exception=%s code=%s": (
        ("role", r"[A-Za-z]{1,30}"),
        ("exception", _TOKEN),
        ("code", _CODE),
    ),
}


def _failure_fields(record: logging.LogRecord) -> dict[str, str]:
    """Failure logs: fixed templates whose arguments are class names, codes, ids and timing."""
    template = _FAILURE_TEMPLATES.get(record.msg)
    args = record.args
    if template is None or not isinstance(args, tuple) or len(args) != len(template):
        return {}
    fields = {"event": record.msg.split(" ", 1)[0]}
    for (name, pattern), value in zip(template, args, strict=True):
        text = str(value)
        if not re.fullmatch(pattern, text):
            return {}
        fields[name] = text
    return fields


class ContentSafeFormatter(logging.Formatter):
    """Emit allowlisted metadata, never SDK messages, arguments, extras or tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        sanitized = getattr(record, "filewize_safe_message", None)
        if isinstance(sanitized, str):
            return sanitized
        fields: dict[str, str | int | float] = {
            "event": "sdk_diagnostic",
            "severity": record.levelname,
            "component": record.name,
            "source_line": record.lineno,
        }
        if record.exc_info and record.exc_info[0]:
            fields["error_type"] = record.exc_info[0].__name__
        if record.name == "filewize_agents" and record.msg in (
            "agent_turn_failed",
            "unsupported_activity",
        ):
            fields["event"] = record.msg
        if record.name == "filewize_agents.email_notifications":
            fields.update(_email_notification_fields(record))
        if record.name == "filewize_agents":
            fields.update(_dispatch_notify_fields(record))
            fields.update(_failure_fields(record))
        # These are the pinned host's templates, not formatted or user-controlled text.
        if record.name == "azure.ai.agentserver" and isinstance(record.args, tuple):
            status = duration = None
            if record.msg == "Inbound %s %s started%s":
                fields["event"] = "http_request_started"
            elif (
                record.msg
                in (
                    "Inbound %s %s completed with status %d in %.1fms%s",
                    "Inbound %s %s completed with status %s in %.1fms%s",
                )
                and len(record.args) == 5
            ):
                fields["event"] = "http_request_completed"
                status, duration = record.args[2:4]
            elif (
                record.msg == "Inbound %s %s failed with status 500 in %.1fms%s"
                and len(record.args) == 4
            ):
                fields["event"] = "http_request_failed"
                status, duration = 500, record.args[2]
            if type(status) is int and 100 <= status <= 599:
                fields["http_status"] = status
            if (
                isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and math.isfinite(duration)
                and duration >= 0
            ):
                fields["duration_ms"] = round(duration, 3)
        return json.dumps(fields, allow_nan=False)


def _install_safe_records() -> None:
    base_factory = logging.getLogRecordFactory()
    if getattr(base_factory, "filewize_content_safe", False):
        return
    formatter = ContentSafeFormatter()

    @wraps(base_factory)
    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = base_factory(*args, **kwargs)
        message = formatter.format(record)
        record.msg = message
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.filewize_safe_message = message
        return record

    # Hypercorn installs another console handler later, outside the host constructor.
    # Sanitize before handlers so its default formatter cannot re-expose exceptions.
    factory.__dict__["filewize_content_safe"] = True
    logging.setLogRecordFactory(factory)


def configure_diagnostics() -> None:
    # These are read by the installed SDKs. None can undo pre-start instrumentation.
    os.environ["OTEL_SDK_DISABLED"] = "true"
    os.environ["AZURE_TRACING_ENABLED"] = "false"
    os.environ["AZURE_AI_PROJECTS_CONSOLE_LOGGING"] = "false"
    os.environ["FOUNDRY_AGENT365_TRACING_ENABLED"] = "false"
    os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] = "false"
    _install_safe_records()
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"safe": {"()": ContentSafeFormatter}},
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "level": "INFO",
                    "formatter": "safe",
                    "stream": "ext://sys.stderr",
                }
            },
            "root": {"level": "INFO", "handlers": ["console"]},
            "loggers": {
                name: {"level": "INFO", "handlers": [], "propagate": True}
                for name in (
                    "azure",
                    "filewize_agents",
                    "httpcore",
                    "httpcore2",
                    "httpx",
                    "httpx2",
                    "hypercorn",
                    "microsoft",
                    "microsoft_agents",
                    "msal",
                    "openai",
                )
            },
        }
    )
