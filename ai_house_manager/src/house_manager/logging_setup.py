"""Structured logging configuration with rotating file handler."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


class SafeStreamHandler(logging.StreamHandler):
    """Console handler safe on Windows cp1252 and PyInstaller --windowed (where stderr may be None)."""

    def emit(self, record: logging.LogRecord) -> None:
        stream = self.stream
        if stream is None or getattr(stream, "closed", False):
            return
        try:
            msg = self.format(record)
            try:
                stream.write(msg + self.terminator)
            except UnicodeEncodeError:
                enc = getattr(stream, "encoding", None) or "utf-8"
                safe_msg = (msg + self.terminator).encode(enc, errors="replace").decode(enc, errors="replace")
                stream.write(safe_msg)
            self.flush()
        except Exception:
            # Never let a broken/missing console stream crash business logic or asyncio tasks
            pass


def setup_logging(log_dir: Path, level: str = "INFO") -> None:
    """Configure root logger for console (when available) and rotating UTF-8 file output."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "house_manager.log"

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(numeric_level)
    root.handlers.clear()

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
        errors="replace",
    )
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    # Only attach console handler when a real writable stderr exists (PyInstaller --windowed sets stderr=None)
    if sys.stderr is not None and hasattr(sys.stderr, "write"):
        if hasattr(sys.stderr, "reconfigure"):
            try:
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        console_handler = SafeStreamHandler(sys.stderr)
        console_handler.setLevel(numeric_level)
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    # Reduce noisy third-party loggers (and stop GUI polling from flooding house_manager.log)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
