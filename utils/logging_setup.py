"""Secret-safe logging configuration for the worker and dashboard."""

from __future__ import annotations

import logging
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable


_SECRET_PATTERNS = (
    re.compile(r"(gsk_[A-Za-z0-9_\-]{10,})"),
    re.compile(r"(ya29\.[A-Za-z0-9_\-\.]+)"),
    re.compile(r"(Bearer\s+[A-Za-z0-9_\-\.]+)", re.IGNORECASE),
    re.compile(r'("?(?:access_token|refresh_token|client_secret|api_key)"?\s*[:=]\s*"?)([^"\s,}]+)', re.IGNORECASE),
)


class SecretRedactingFilter(logging.Filter):
    """Scrubs known secret patterns and configured secret literals from log records."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        super().__init__()
        self._secret_values = tuple(v for v in secret_values if v and len(v) >= 6)

    def redact(self, text: str) -> str:
        result = text
        for secret in self._secret_values:
            result = result.replace(secret, "[REDACTED]")
        for idx, pattern in enumerate(_SECRET_PATTERNS):
            if idx == 3:
                result = pattern.sub(r"\1[REDACTED]", result)
            else:
                result = pattern.sub("[REDACTED]", result)
        return result

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self.redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self.redact(a) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


def configure_logging(
    log_path: Path,
    log_level: str = "INFO",
    secret_values: Iterable[str] = (),
) -> logging.Logger:
    """Configure application logging to rotating file and console with redaction."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, log_level.upper(), logging.INFO)

    logger = logging.getLogger("job_tracker")
    logger.setLevel(level)
    logger.propagate = False

    # Replace existing handlers so repeated calls (e.g., tests or CLI) stay clean.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    formatter.converter = time.gmtime
    redactor = SecretRedactingFilter(secret_values=secret_values)

    file_handler = RotatingFileHandler(
        filename=log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger
