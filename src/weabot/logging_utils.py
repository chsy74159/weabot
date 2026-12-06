"""Structured JSONL file logging and in-memory ring buffer for UI telemetry."""

from __future__ import annotations

import copy
import json
import logging
import queue
import re
import threading
import time
from collections import deque
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from typing import Any

from .config import redact_url_credentials

_TICKET_RE = re.compile(r"(ticket=)([^&\s\"'\]\)]+)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s\"',;]+)")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_EXC_FORMATTER = logging.Formatter()


def redact_secrets(text: str) -> str:
    """Scrub WS tickets, Bearer tokens, 64-hex private keys, and URL userinfo credentials."""
    if not text:
        return text
    cleaned = _TICKET_RE.sub(r"\1***", text)
    cleaned = _BEARER_RE.sub(r"\1***", cleaned)
    cleaned = _HEX64_RE.sub("0x***", cleaned)
    return redact_url_credentials(cleaned)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that scrubs sensitive tokens/keys/credentials from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (redact_secrets(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        if isinstance(record.exc_text, str):
            record.exc_text = redact_secrets(record.exc_text)
        return True


class LogRingBuffer(logging.Handler):
    """Thread-safe bounded in-memory log buffer replacing SQLite log table churn."""

    def __init__(self, maxlen: int = 400):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry: dict[str, Any] = {
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "city": getattr(record, "city", ""),
                "message": record.getMessage(),
            }
            if record.exc_info:
                fmt = self.formatter or _EXC_FORMATTER
                entry["exc"] = redact_secrets(fmt.formatException(record.exc_info))
            elif isinstance(record.exc_text, str) and record.exc_text:
                entry["exc"] = redact_secrets(record.exc_text)
            with self._lock:
                self._entries.append(entry)
        except Exception:
            pass

    def add_event(self, level: str, message: str, city: str = "", logger_name: str = "Engine") -> None:
        with self._lock:
            self._entries.append(
                {
                    "ts": time.time(),
                    "level": level.upper(),
                    "logger": logger_name,
                    "city": city,
                    "message": redact_secrets(message),
                }
            )

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self._lock:
            items = list(self._entries)
        return list(reversed(items[-limit:]))


class JsonlFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "logger": record.name,
            "city": getattr(record, "city", ""),
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = redact_secrets(self.formatException(record.exc_info))
        elif isinstance(record.exc_text, str) and record.exc_text:
            payload["exc"] = redact_secrets(record.exc_text)
        return json.dumps(payload, ensure_ascii=False)


class _RedactingQueueHandler(QueueHandler):
    """Non-blocking QueueHandler that preserves message and redacted exc_text separately."""

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        copied = copy.copy(record)
        msg = copied.getMessage()
        copied.message = msg
        copied.msg = msg
        copied.args = None
        if copied.exc_info and not copied.exc_text:
            copied.exc_text = redact_secrets(_EXC_FORMATTER.formatException(copied.exc_info))
        elif isinstance(copied.exc_text, str):
            copied.exc_text = redact_secrets(copied.exc_text)
        copied.exc_info = None
        copied.stack_info = None
        return copied


_RING_BUFFER = LogRingBuffer(maxlen=500)
_LOG_LOCK = threading.Lock()
_QUEUE_LISTENER: QueueListener | None = None


def _stop_queue_listener_locked() -> None:
    global _QUEUE_LISTENER
    listener = _QUEUE_LISTENER
    _QUEUE_LISTENER = None
    if listener is None:
        return
    try:
        listener.stop()
    except Exception:
        pass
    for h in listener.handlers:
        try:
            h.close()
        except Exception:
            pass


def get_log_ring_buffer() -> LogRingBuffer:
    return _RING_BUFFER


def setup_logging(log_dir: Path, level: int = logging.INFO) -> LogRingBuffer:
    global _QUEUE_LISTENER
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)

    with _LOG_LOCK:
        _stop_queue_listener_locked()

        # Avoid duplicate handlers and close previous descriptors on repeated setup calls
        for h in list(root.handlers):
            root.removeHandler(h)
            if h is not _RING_BUFFER:
                try:
                    h.close()
                except Exception:
                    pass

        redaction_filter = SecretRedactionFilter()

        console = logging.StreamHandler()
        console.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )

        file_handler = RotatingFileHandler(
            log_dir / "weabot.jsonl",
            maxBytes=20 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(JsonlFormatter())

        log_queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        queue_handler = _RedactingQueueHandler(log_queue)
        queue_handler.addFilter(redaction_filter)
        root.addHandler(queue_handler)

        listener = QueueListener(log_queue, console, file_handler, respect_handler_level=False)
        listener.start()
        _QUEUE_LISTENER = listener

        for existing_f in list(_RING_BUFFER.filters):
            if isinstance(existing_f, SecretRedactionFilter):
                _RING_BUFFER.removeFilter(existing_f)
        _RING_BUFFER.addFilter(redaction_filter)
        root.addHandler(_RING_BUFFER)

        uvicorn_access = logging.getLogger("uvicorn.access")
        for existing_f in list(uvicorn_access.filters):
            if isinstance(existing_f, SecretRedactionFilter):
                uvicorn_access.removeFilter(existing_f)
        uvicorn_access.addFilter(redaction_filter)

        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    return _RING_BUFFER


def close_file_handlers() -> None:
    root = logging.getLogger()
    with _LOG_LOCK:
        for h in list(root.handlers):
            if isinstance(h, (RotatingFileHandler, QueueHandler)):
                root.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass
        _stop_queue_listener_locked()
