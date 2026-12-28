"""Phase F — Natural Multi-Step Interaction & Conversation Task Tracker."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

UNIFIED_PIPELINE_STAGES: tuple[str, ...] = (
    "OBSERVE",
    "UNDERSTAND",
    "RETRIEVE_MEMORY",
    "REASON",
    "PREDICT",
    "PLAN",
    "DECIDE",
    "ACT",
    "VERIFY",
    "EVALUATE",
    "REFLECT",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ConversationTaskTracker:
    """Tracks multi-step conversation tasks, known context slots, clarification state,
    continuation, and honest completion/failure verification per session.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}

    def start_or_update_task(
        self,
        session_id: str,
        *,
        intent: str,
        known_slots: dict[str, Any] | None = None,
        missing_slots: list[str] | None = None,
        total_steps: int = 1,
    ) -> dict[str, Any]:
        sid = str(session_id or "default").strip() or "default"
        existing = self._sessions.get(sid)
        if existing and existing.get("status") in ("awaiting_clarification", "in_progress"):
            slots = dict(existing.get("known_slots") or {})
            if known_slots:
                slots.update({k: v for k, v in known_slots.items() if v is not None})
            # Remove any newly satisfied slots from missing_slots
            remaining_missing = [
                s for s in (missing_slots if missing_slots is not None else existing.get("missing_slots") or [])
                if s not in slots
            ]
            existing["known_slots"] = slots
            existing["missing_slots"] = remaining_missing
            existing["status"] = "awaiting_clarification" if remaining_missing else "in_progress"
            existing["updated_at"] = _utc_now()
            return dict(existing)

        slots = {k: v for k, v in dict(known_slots or {}).items() if v is not None}
        rem_missing = [s for s in list(missing_slots or []) if s not in slots]
        task = {
            "task_id": f"ctask_{uuid.uuid4().hex[:10]}",
            "session_id": sid,
            "intent": str(intent or "general"),
            "known_slots": slots,
            "missing_slots": rem_missing,
            "total_steps": max(1, int(total_steps)),
            "completed_steps": 0,
            "status": "awaiting_clarification" if rem_missing else "in_progress",
            "verified_completion": False,
            "failure_reason": None,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        self._sessions[sid] = task
        return dict(task)

    def build_clarification_prompt(self, session_id: str) -> str | None:
        """Ask ONLY for genuinely missing slots; never re-ask already known slots."""
        task = self._sessions.get(str(session_id or "default").strip() or "default")
        if not task or not task.get("missing_slots"):
            return None
        missing = list(task["missing_slots"])
        known = dict(task.get("known_slots") or {})
        known_summary = ", ".join(f"{k}={v}" for k, v in known.items())
        if known_summary:
            return f"Đã ghi nhận ({known_summary}). Bạn cho biết thêm: {', '.join(missing)}?"
        return f"Bạn vui lòng cho biết thêm thông tin còn thiếu: {', '.join(missing)}?"

    def record_step_outcome(
        self,
        session_id: str,
        *,
        step_ok: bool,
        verified: bool = False,
        failure_reason: str | None = None,
        insufficient_data: bool = False,
    ) -> dict[str, Any]:
        sid = str(session_id or "default").strip() or "default"
        task = self._sessions.get(sid)
        if not task:
            task = self.start_or_update_task(sid, intent="ad_hoc")
            self._sessions[sid] = task

        if insufficient_data:
            task["status"] = "insufficient_data"
            task["verified_completion"] = False
            task["failure_reason"] = failure_reason or "insufficient_data"
            task["updated_at"] = _utc_now()
            return dict(task)

        if not step_ok:
            task["status"] = "failed"
            task["verified_completion"] = False
            task["failure_reason"] = failure_reason or "step_execution_failed"
            task["updated_at"] = _utc_now()
            return dict(task)

        task["completed_steps"] = min(task["total_steps"], int(task.get("completed_steps", 0)) + 1)
        if task["completed_steps"] >= task["total_steps"]:
            if verified:
                task["status"] = "completed_verified"
                task["verified_completion"] = True
            else:
                task["status"] = "completed_unverified"
                task["verified_completion"] = False
        else:
            task["status"] = "in_progress"
        task["updated_at"] = _utc_now()
        return dict(task)

    def get_task(self, session_id: str) -> dict[str, Any] | None:
        task = self._sessions.get(str(session_id or "default").strip() or "default")
        return dict(task) if task else None
