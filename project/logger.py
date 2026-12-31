"""Structured, secret-redacting rotating logger for Jarvis."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent
LOGS_DIR = PROJECT_DIR / "logs"
LOG_FILE_PATH = LOGS_DIR / "jarvis.log"

DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
DEFAULT_BACKUP_COUNT = 3

_ENV_SECRET_MARKERS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Google / Gemini API keys (AIza...)
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    # OpenAI / Anthropic / similar sk-... keys
    re.compile(r"\bsk-[0-9A-Za-z\-_]{16,}\b"),
    # GitHub personal access / fine-grained tokens
    re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,})\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b"),
    # JWTs
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Credentialed database / broker URLs
    re.compile(
        r"(?i)\b((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)s?://)"
        r"[^:\s/]+:[^@\s/]+(?=@)"
    ),
    # Bearer / Basic Authorization headers
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"',;]+"),
    re.compile(r"(?i)(bearer\s+)[0-9A-Za-z\-._~+/]+=*"),
    # Generic key=value / key: value secrets
    re.compile(
        r"(?i)((?:gemini_api_key|google_api_key|api[_-]?key|access[_-]?token|"
        r"auth[_-]?token|secret|password|passwd|client[_-]?secret)"
        r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&}]+)"
    ),
)

_handler_lock = threading.Lock()


def _collect_env_secret_values() -> list[str]:
    """Collects non-empty secret env var values (>= 8 chars) for exact scrubbing."""
    values: list[str] = []
    for name, val in os.environ.items():
        if not val or len(val) < 8:
            continue
        upper = name.upper()
        if any(marker in upper for marker in _ENV_SECRET_MARKERS):
            values.append(val)
    # Longest first so partial overlaps are redacted cleanly.
    values.sort(key=len, reverse=True)
    return values


def redact_secrets(text: str) -> str:
    """Redacts known API key formats, key=value secrets, and secret env values."""
    if not text:
        return ""

    sanitized = str(text)

    for secret_val in _collect_env_secret_values():
        if secret_val in sanitized:
            sanitized = sanitized.replace(secret_val, "[REDACTED]")

    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        elif pattern.groups == 1:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)

    return sanitized


def _redact_obj(value: Any) -> Any:
    """Recursively redacts secrets inside JSON-serializable structures."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if any(marker in key_str.upper() for marker in _ENV_SECRET_MARKERS):
                clean[key_str] = "[REDACTED]"
            else:
                clean[key_str] = _redact_obj(v)
        return clean
    if isinstance(value, (list, tuple)):
        return [_redact_obj(item) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_secrets(str(value))


class _StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line UTF-8 JSON with secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
        event_name = getattr(record, "jarvis_event", None)
        tier = getattr(record, "jarvis_tier", None)
        ok = getattr(record, "jarvis_ok", None)
        detail = getattr(record, "jarvis_detail", None)
        extra_data = getattr(record, "jarvis_extra", None)

        payload: dict[str, Any] = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
        }

        if event_name is not None:
            payload["event"] = redact_secrets(str(event_name))
        if tier is not None:
            payload["tier"] = redact_secrets(str(tier))
        if ok is not None:
            payload["ok"] = bool(ok)

        message = redact_secrets(record.getMessage())
        if detail is not None:
            payload["detail"] = redact_secrets(str(detail))
        elif message:
            payload["message"] = message

        if isinstance(extra_data, Mapping) and extra_data:
            payload["extra"] = _redact_obj(extra_data)

        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False)


def _has_file_handler(logger: logging.Logger, target_path: Path) -> bool:
    resolved = target_path.resolve()
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler):
            try:
                if Path(handler.baseFilename).resolve() == resolved:
                    return True
            except OSError:
                continue
    return False


def get_logger(
    name: str = "jarvis",
    *,
    log_path: Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    level: int = logging.INFO,
) -> logging.Logger:
    """Returns a configured logger writing rotating UTF-8 JSONL to logs/jarvis.log."""
    target = (log_path or LOG_FILE_PATH).resolve()
    logger = logging.getLogger(name)

    with _handler_lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        logger.setLevel(level)
        logger.propagate = False

        if not _has_file_handler(logger, target):
            handler = RotatingFileHandler(
                filename=str(target),
                maxBytes=int(max_bytes),
                backupCount=int(backup_count),
                encoding="utf-8",
            )
            handler.setLevel(level)
            handler.setFormatter(_StructuredJsonFormatter())
            logger.addHandler(handler)

    return logger


def log_event(
    event: str,
    tier: str | None = None,
    detail: str = "",
    ok: bool = True,
    *,
    logger_name: str = "jarvis",
    level: int | None = None,
    extra: Mapping[str, Any] | None = None,
    log_path: Path | None = None,
) -> None:
    """Writes a structured event record to logs/jarvis.log with secret redaction."""
    logger = get_logger(logger_name, log_path=log_path)
    tier_value = str(getattr(tier, "value", tier)) if tier is not None else None
    record_level = level if level is not None else (logging.INFO if ok else logging.WARNING)

    logger.log(
        record_level,
        redact_secrets(event),
        extra={
            "jarvis_event": event,
            "jarvis_tier": tier_value,
            "jarvis_ok": bool(ok),
            "jarvis_detail": detail,
            "jarvis_extra": dict(extra) if extra else None,
        },
    )


def remove_file_quietly(path: Path) -> None:
    """Deletes a temporary file if it exists, ignoring OS errors."""
    try:
        if path.exists():
            os.remove(path)
    except OSError:
        pass
