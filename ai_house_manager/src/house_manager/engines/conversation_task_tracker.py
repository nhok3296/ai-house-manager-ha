"""Phase F — Natural Multi-Step Interaction & Conversation Task Tracker."""

from __future__ import annotations

import asyncio
import json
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

    def __init__(self, memory_engine: Any = None) -> None:
        self._memory = memory_engine
        self._sessions: dict[str, dict[str, Any]] = {}

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        lock = getattr(self._memory, "_write_lock", None)
        if conn is None or lock is None:
            return
        async with lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversation_tasks (
                    session_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    known_slots_json TEXT NOT NULL DEFAULT '{}',
                    missing_slots_json TEXT NOT NULL DEFAULT '[]',
                    total_steps INTEGER NOT NULL DEFAULT 1,
                    completed_steps INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    verified_completion INTEGER NOT NULL DEFAULT 0,
                    failure_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            await conn.commit()
        await self.load_tasks()

    async def load_tasks(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        try:
            async with conn.execute("SELECT * FROM conversation_tasks") as cur:
                rows = await cur.fetchall()
        except Exception:
            return
        for r in rows:
            d = dict(r)
            self._sessions[d["session_id"]] = {
                "task_id": d["task_id"],
                "session_id": d["session_id"],
                "intent": d["intent"],
                "known_slots": json.loads(d["known_slots_json"] or "{}"),
                "missing_slots": json.loads(d["missing_slots_json"] or "[]"),
                "total_steps": int(d["total_steps"] or 1),
                "completed_steps": int(d["completed_steps"] or 0),
                "status": d["status"],
                "verified_completion": bool(d["verified_completion"]),
                "failure_reason": d["failure_reason"],
                "created_at": d["created_at"],
                "updated_at": d["updated_at"],
            }

    async def persist_task(self, session_id: str) -> None:
        sid = str(session_id or "default").strip() or "default"
        task = self._sessions.get(sid)
        conn = getattr(self._memory, "_conn", None)
        lock = getattr(self._memory, "_write_lock", None)
        if task is None or conn is None or lock is None:
            return
        async with lock:
            await conn.execute(
                """
                INSERT INTO conversation_tasks (
                    session_id, task_id, intent, known_slots_json, missing_slots_json,
                    total_steps, completed_steps, status, verified_completion,
                    failure_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    task_id=excluded.task_id,
                    intent=excluded.intent,
                    known_slots_json=excluded.known_slots_json,
                    missing_slots_json=excluded.missing_slots_json,
                    total_steps=excluded.total_steps,
                    completed_steps=excluded.completed_steps,
                    status=excluded.status,
                    verified_completion=excluded.verified_completion,
                    failure_reason=excluded.failure_reason,
                    updated_at=excluded.updated_at
                """,
                (
                    task["session_id"],
                    task["task_id"],
                    task["intent"],
                    json.dumps(task.get("known_slots") or {}, ensure_ascii=False),
                    json.dumps(task.get("missing_slots") or [], ensure_ascii=False),
                    int(task.get("total_steps") or 1),
                    int(task.get("completed_steps") or 0),
                    task["status"],
                    1 if task.get("verified_completion") else 0,
                    task.get("failure_reason"),
                    task["created_at"],
                    task["updated_at"],
                ),
            )
            await conn.commit()

    def _schedule_persist(self, sid: str) -> None:
        if getattr(self._memory, "_conn", None) is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.persist_task(sid))
        except RuntimeError:
            pass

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
            self._schedule_persist(sid)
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
        self._schedule_persist(sid)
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
            self._schedule_persist(sid)
            return dict(task)

        if not step_ok:
            task["status"] = "failed"
            task["verified_completion"] = False
            task["failure_reason"] = failure_reason or "step_execution_failed"
            task["updated_at"] = _utc_now()
            self._schedule_persist(sid)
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
        self._schedule_persist(sid)
        return dict(task)

    def get_task(self, session_id: str) -> dict[str, Any] | None:
        task = self._sessions.get(str(session_id or "default").strip() or "default")
        return dict(task) if task else None
