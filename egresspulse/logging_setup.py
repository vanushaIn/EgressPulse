"""Logging configuration, privacy redaction and structured output helpers."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from collections import deque
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .constants import MANAGED_FLAGS

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Flags whose following value must never reach the log file.
SENSITIVE_VALUE_FLAGS = {
    "--access-secret",
    "--access-token",
    "--access-id",
    "--access-email",
}

_REDACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?i)\b(device(?:_id)?)\s*[=:]\s*[A-Za-z0-9][A-Za-z0-9._:-]*"),
        r"\1=[redacted]",
    ),
    (
        re.compile(
            r"(?i)\bdevice\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b"
        ),
        "device [redacted]",
    ),
    (
        re.compile(
            r"(?i)\b(private[_-]?key|secret|token|password|passwd|"
            r"access[_-]?secret|access[_-]?token|client[_-]?secret)\b"
            r"\s*[=:]\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
        ),
        r"\1=[redacted]",
    ),
    (
        re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"),
        r"\1[redacted]",
    ),
    (
        re.compile(r"(?i)(socks5?h?://)[^@\s/]+@"),
        r"\1[redacted]@",
    ),
    (
        re.compile(r"(?i)(https?://)[^@\s/]+@"),
        r"\1[redacted]@",
    ),
]


def redact(text: str) -> str:
    """Remove credentials and device identifiers from a single line."""
    if not text:
        return text
    result = str(text)
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_args(args: list[str] | tuple[str, ...]) -> list[str]:
    """Return a copy of an argument vector with sensitive values masked."""
    result: list[str] = []
    hide_next = False
    for arg in args:
        if hide_next:
            result.append("[redacted]")
            hide_next = False
            continue
        if arg in SENSITIVE_VALUE_FLAGS:
            result.append(arg)
            hide_next = True
            continue
        matched = False
        for flag in SENSITIVE_VALUE_FLAGS:
            prefix = flag + "="
            if arg.startswith(prefix):
                result.append(prefix + "[redacted]")
                matched = True
                break
        if not matched:
            result.append(redact(arg))
    return result


_VALUE_FLAGS = {
    "--bind",
    "--protocol",
    "--ip",
    "--scan",
    "--fragment-size",
    "--fragment-delay",
    "--inner-mtu",
    "--nat64",
}


def split_extra_args(extra_args: list[str]) -> tuple[list[str], list[str]]:
    """Split extra engine flags into (accepted, rejected).

    The agent owns protocol, transport, bind and scan flags. Letting an
    operator add them through extra_args would make the resulting command
    line contradictory, so such flags are rejected and reported.
    """
    accepted: list[str] = []
    rejected: list[str] = []
    reject_next = False
    for item in extra_args:
        flag = item.split("=", 1)[0]
        if reject_next:
            rejected.append(item)
            reject_next = False
            continue
        if flag in MANAGED_FLAGS:
            rejected.append(item)
            if item == flag and flag in _VALUE_FLAGS:
                reject_next = True
            continue
        accepted.append(item)
    return accepted, rejected


class TailBuffer:
    """Thread-safe ring buffer with the latest engine output lines."""

    def __init__(self, maxlen: int = 120) -> None:
        self._lines: deque[str] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def append(self, line: str) -> None:
        with self._lock:
            self._lines.append(line)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()


class JsonFormatter(logging.Formatter):
    """One JSON object per line for container log collectors."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        for key in ("profile", "target", "transport", "event"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        return json.dumps(payload, ensure_ascii=False)


def _configure_logger(logger: logging.Logger, debug: bool, json_logs: bool) -> None:
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    formatter: logging.Formatter = (
        JsonFormatter() if json_logs else logging.Formatter(LOG_FORMAT, DATE_FORMAT)
    )
    stream = logging.StreamHandler(stream=sys.stderr)
    stream.setLevel(logging.DEBUG if debug else logging.INFO)
    stream.setFormatter(formatter)
    logger.addHandler(stream)


def setup_logging(
    log_path: Path | None,
    debug: bool = False,
    *,
    json_logs: bool | None = None,
    logger_name: str = "egresspulse",
) -> logging.Logger:
    """Configure a rotating UTF-8 log file and a stderr handler."""
    import os

    if json_logs is None:
        json_logs = os.environ.get("EGRESSPULSE_LOG_FORMAT", "").strip().lower() == "json"
    logger = logging.getLogger(logger_name)
    _configure_logger(logger, debug, json_logs)
    if log_path is not None:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG if debug else logging.INFO)
        if json_logs:
            file_handler.setFormatter(JsonFormatter())
        else:
            file_handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
        logger.addHandler(file_handler)
    logger.debug("Logging initialised (json=%s, file=%s)", json_logs, log_path)
    return logger
