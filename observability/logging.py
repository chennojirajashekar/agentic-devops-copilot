"""
Structured logging, secret redaction, and request/incident correlation ID tracking.
"""
import json
import logging
import os
import re
import sys
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Optional

_CORRELATION_ID: ContextVar[str] = ContextVar("correlation_id", default="-")

_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\b(sk-[A-Za-z0-9\-_]{16,})\b"), "[REDACTED_API_KEY]"),
    (
        re.compile(
            r"((?:api[_-]?key|password|passwd|secret|token|client_secret|authorization|"
            r"sharedaccesskey|accountkey|x-webhook-secret|x-approval-token|sig)"
            r"\s*[:=]\s*['\"]?)([^'\"\s;,&]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(InstrumentationKey=)[^;\s]+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)


def redact_sensitive(text: str) -> str:
    """Mask common tokens, passwords, and API keys before emitting logs."""
    result = text or ""
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def get_correlation_id() -> str:
    return _CORRELATION_ID.get()


def set_correlation_id(value: Optional[str] = None) -> Token:
    cid = (value or "").strip() or uuid.uuid4().hex
    # Keep correlation IDs safe and bounded for headers/logs
    cid = re.sub(r"[^a-zA-Z0-9._-]", "", cid)[:64] or uuid.uuid4().hex
    return _CORRELATION_ID.set(cid)


def reset_correlation_id(token: Token) -> None:
    _CORRELATION_ID.reset(token)


class CorrelationIdFilter(logging.Filter):
    """Injects correlation_id and redacts secrets in log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = get_correlation_id()
        if isinstance(record.msg, str):
            try:
                formatted = record.getMessage()
            except Exception:
                formatted = record.msg
            record.msg = redact_sensitive(formatted)
            record.args = ()
        return True


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON for log aggregation systems."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive(record.getMessage()),
            "correlation_id": getattr(record, "correlation_id", get_correlation_id()),
        }
        if record.exc_info:
            payload["exception"] = redact_sensitive(self.formatException(record.exc_info))
        return json.dumps(payload)


def configure_logging(
    verbose: bool = False,
    json_logs: Optional[bool] = None,
    log_file: Optional[str] = None,
) -> None:
    """Configure root logging with correlation IDs, redaction, and optional JSON format."""
    if json_logs is None:
        json_logs = os.environ.get("LOG_FORMAT", "text").lower() == "json"

    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)

    if root.handlers:
        for handler in root.handlers:
            if not any(isinstance(f, CorrelationIdFilter) for f in handler.filters):
                handler.addFilter(CorrelationIdFilter())
        return

    formatter: logging.Formatter
    if json_logs:
        formatter = StructuredJsonFormatter()
    else:
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] [cid=%(correlation_id)s] %(name)s: %(message)s"
        )

    corr_filter = CorrelationIdFilter()
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(corr_filter)
    root.addHandler(stream_handler)

    if log_file:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(corr_filter)
        root.addHandler(file_handler)
