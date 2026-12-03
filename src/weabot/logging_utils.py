"""Structured JSONL file logging and in-memory ring buffer for UI telemetry."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


class LogRingBuffer(logging.Handler):
    """Thread-safe bounded in-memory log buffer replacing SQLite log table churn."""

    def __init__(self, maxlen: int = 400):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "city": getattr(record, "city", ""),
                "message": record.getMessage(),
            }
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
                    "message": message,
                }
            )

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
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
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_RING_BUFFER = LogRingBuffer(maxlen=500)


def get_log_ring_buffer() -> LogRingBuffer:
    return _RING_BUFFER


def setup_logging(log_dir: Path, level: int = logging.INFO) -> LogRingBuffer:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicate handlers and close previous file descriptors on repeated setup calls
    for h in list(root.handlers):
        root.removeHandler(h)
        if h is not _RING_BUFFER:
            try:
                h.close()
            except Exception:
                pass

    console = logging.StreamHandler()
    console.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "weabot.jsonl",
        maxBytes=20 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonlFormatter())
    root.addHandler(file_handler)

    root.addHandler(_RING_BUFFER)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return _RING_BUFFER


def close_file_handlers() -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, RotatingFileHandler):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
