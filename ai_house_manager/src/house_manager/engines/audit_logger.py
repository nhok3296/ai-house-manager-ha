"""Structured JSONL Audit Logger with rotation, fallback, correlation_id, and diagnostic bundle."""

from __future__ import annotations

import contextvars
import json
import logging
import time
import traceback
import uuid
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from house_manager.api.cognitive_routes import redact_sensitive_payload

logger = logging.getLogger(__name__)

_CORRELATION_ID_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("hm_correlation_id", default="")


def get_correlation_id() -> str:
    val = _CORRELATION_ID_VAR.get()
    return val if val else ""


def set_correlation_id(correlation_id: str | None = None) -> contextvars.Token[str]:
    cid = (correlation_id or "").strip() or f"cor_{uuid.uuid4().hex[:12]}"
    return _CORRELATION_ID_VAR.set(cid)


def reset_correlation_id(token: contextvars.Token[str]) -> None:
    _CORRELATION_ID_VAR.reset(token)


class StructuredAuditLogger:
    """Persists redacted structured JSONL audit records with rotation and disk fallback."""

    def __init__(self, log_dir: Path, *, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.log_dir / "house_manager_events.jsonl"
        self.fallback_file = self.log_dir / "house_manager_fallback.jsonl"
        self._handler: RotatingFileHandler | None = RotatingFileHandler(
            self.log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            errors="replace",
        )

    def close(self) -> None:
        if self._handler is not None:
            try:
                self._handler.close()
            except Exception:
                pass

    def emit(
        self,
        *,
        event_type: str,
        engine: str,
        stage: str,
        correlation_id: str | None = None,
        trace_id: str | None = None,
        principal: str | None = None,
        trigger_source: str | None = None,
        context_refs: list[str] | None = None,
        memory_refs: list[str] | None = None,
        prediction_refs: list[str] | None = None,
        plan_id: str | None = None,
        policy_decision: dict[str, Any] | str | None = None,
        action: dict[str, Any] | None = None,
        ha_result: dict[str, Any] | str | None = None,
        verification_status: str | None = None,
        latency_ms: int | float | None = None,
        retry_count: int = 0,
        timeout: bool = False,
        exception: BaseException | str | None = None,
        llm: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> bool:
        """Write one redacted JSONL audit record. Returns False if both primary and fallback fail."""
        cid = (correlation_id or "").strip() or get_correlation_id() or f"cor_{uuid.uuid4().hex[:12]}"
        exc_payload: dict[str, Any] | None = None
        if isinstance(exception, BaseException):
            tb_str = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__))
            exc_payload = redact_sensitive_payload(
                {"type": type(exception).__name__, "message": str(exception), "traceback": tb_str[-2000:]}
            )
        elif exception:
            exc_payload = redact_sensitive_payload({"type": "Error", "message": str(exception)})

        record = redact_sensitive_payload(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "ts": round(time.time(), 4),
                "event_type": event_type,
                "correlation_id": cid,
                "trace_id": trace_id or "",
                "principal": principal or "system",
                "trigger_source": trigger_source or "",
                "engine": engine,
                "stage": stage,
                "context_refs": list(context_refs or []),
                "memory_refs": list(memory_refs or []),
                "prediction_refs": list(prediction_refs or []),
                "plan_id": plan_id,
                "policy_decision": policy_decision,
                "action": action,
                "ha_result": ha_result,
                "verification_status": verification_status,
                "latency_ms": latency_ms,
                "retry_count": int(retry_count or 0),
                "timeout": bool(timeout),
                "exception": exc_payload,
                "llm": llm,
                "extra": extra,
            }
        )
        line = json.dumps(record, ensure_ascii=False, default=str)
        try:
            if self._handler is not None:
                rec = logging.LogRecord("house_manager.audit", logging.INFO, "", 0, line, (), None)
                self._handler.emit(rec)
                return True
        except Exception as primary_err:
            logger.error("Primary JSONL audit logger failed: %s", primary_err)

        try:
            with self.fallback_file.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(line + "\n")
            return True
        except Exception as fb_err:
            logger.error("Fallback JSONL audit logger failed: %s", fb_err)
            return False

    def query_by_correlation(self, correlation_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        """Search primary, rotated, and fallback JSONL files for `correlation_id`."""
        cid = (correlation_id or "").strip()
        if not cid:
            return []
        candidates = [self.log_file] + [
            self.log_dir / f"{self.log_file.name}.{i}" for i in range(1, 6)
        ] + [self.fallback_file]
        results: list[dict[str, Any]] = []
        for fpath in candidates:
            if not fpath.exists():
                continue
            try:
                with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        raw = raw.strip()
                        if not raw or cid not in raw:
                            continue
                        try:
                            obj = json.loads(raw)
                        except ValueError:
                            continue
                        if obj.get("correlation_id") == cid:
                            results.append(redact_sensitive_payload(obj))
                            if len(results) >= limit:
                                return results
            except Exception:
                continue
        results.sort(key=lambda x: float(x.get("ts") or 0.0))
        return results
