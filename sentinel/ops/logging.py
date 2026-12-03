"""Structured JSON logging with strict PII and credential redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "password",
        "odoo_password",
        "postgres_password",
        "secret",
        "signing_secret",
        "approval_signing_secret",
        "api_key",
        "llm_api_key",
        "api_token",
        "approval_api_token",
        "token",
        "approval_token",
        "authorization",
        "prompt",
        "raw_prompt",
        "system_prompt",
        "user_prompt",
        "raw_payload",
        "token_mapping",
        "token_to_raw",
        "email",
        "phone",
        "vat",
        "iban",
        "bank_account",
        "partner_name",
    }
)

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{6,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SIGNED_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\b")
_IBAN_LIKE_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}\b", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|secret|api_key|token|authorization)\s*[:=]\s*[^\s,;\"']+"
)


def redact_string(text: str) -> str:
    """Scrub secrets, emails, IBANs, Bearer tokens, and signed tokens from log strings."""
    cleaned = _BEARER_RE.sub(f"Bearer {REDACTED}", text)
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", cleaned)
    cleaned = _SIGNED_TOKEN_RE.sub(REDACTED, cleaned)
    cleaned = _EMAIL_RE.sub(REDACTED, cleaned)
    cleaned = _IBAN_LIKE_RE.sub(REDACTED, cleaned)
    return cleaned


def sanitize_log_value(value: Any, *, key_name: str | None = None) -> Any:
    """Recursively redact sensitive keys and pattern matches from structured log fields."""
    if key_name is not None and key_name.strip().lower() in _SENSITIVE_FIELD_NAMES:
        return REDACTED
    if isinstance(value, dict):
        return {
            str(k): sanitize_log_value(v, key_name=str(k))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_log_value(item, key_name=key_name) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_string(str(value))


class JsonRedactingFormatter(logging.Formatter):
    """Formats LogRecords as single-line redacted JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat()
        payload: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload["fields"] = sanitize_log_value(extra_fields)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception_type"] = record.exc_info[0].__name__
        return json.dumps(payload, sort_keys=True)


def configure_json_logging(level: str = "INFO") -> logging.Logger:
    """Configure root/sentinel logging with the structured JSON redacting formatter."""
    root = logging.getLogger("sentinel")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    handler = logging.StreamHandler()
    handler.setFormatter(JsonRedactingFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root.propagate = False
    return root


def log_event(
    logger: logging.Logger,
    level: int,
    message: str,
    **fields: Any,
) -> None:
    """Emit a structured log record with automatically redacted fields."""
    logger.log(level, message, extra={"fields": fields})
