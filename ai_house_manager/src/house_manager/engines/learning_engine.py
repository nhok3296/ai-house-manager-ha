"""Learning Engine: multi-day habit distillation (Asia/Ho_Chi_Minh TZ), user habit CRUD & approval feedback."""

from __future__ import annotations

import datetime
import logging
import math
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

_NON_MANUAL_SOURCES: frozenset[str] = frozenset(
    {
        "ai",
        "ai_self",
        "automation",
        "ha_automation",
        "external_integration",
        "user_origin_unverified",
        "unknown",
        "fault",
        "system",
        "rollback",
    }
)
_NON_MANUAL_NOTE_MARKERS: tuple[str, ...] = (
    "automation",
    "tự động",
    "ai tự",
    "sự cố",
    "lỗi thiết bị",
    "fault",
    "rollback",
    "unavailable",
    "unknown",
    "mất kết nối",
)


def _get_tz(tz_name: str = "Asia/Ho_Chi_Minh") -> datetime.tzinfo:
    """Resolve explicit IANA timezone (default Asia/Ho_Chi_Minh), never relying on container TZ."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        # Fallback for minimal Windows environments without tzdata package (Vietnam is fixed UTC+7 year-round)
        if tz_name == "Asia/Ho_Chi_Minh":
            return datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")
        return datetime.timezone.utc


class LearningEngine:
    """Learns durable preferences & procedural rules ONLY from repeated multi-day manual user patterns
    (>= 3 consistent occurrences across >= 2 distinct logical days in Asia/Ho_Chi_Minh),
    strictly filtering out AI/automation/fault events, plus ApprovalQueue feedback and user habit CRUD."""

    def __init__(
        self,
        memory_engine: Any,
        *,
        min_occurrences: int = 3,
        min_distinct_days: int = 2,
        timezone_name: str = "Asia/Ho_Chi_Minh",
    ) -> None:
        self._memory = memory_engine
        self._min_occurrences = max(2, int(min_occurrences))
        self._min_distinct_days = max(2, int(min_distinct_days))
        self._timezone_name = str(timezone_name or "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
        self._tz = _get_tz(self._timezone_name)

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS feedback_stats (
                    topic_key TEXT NOT NULL,
                    entity_id TEXT NOT NULL DEFAULT '',
                    approved_count INTEGER NOT NULL DEFAULT 0,
                    rejected_count INTEGER NOT NULL DEFAULT 0,
                    last_feedback_at REAL NOT NULL,
                    PRIMARY KEY (topic_key, entity_id)
                );
                """
            )
            await conn.commit()

    async def record_approval_feedback(self, approval_item: dict[str, Any]) -> dict[str, Any]:
        """Learn from user approving or rejecting a pending proposal."""
        await self.initialize()
        status = str(approval_item.get("status") or "").lower()
        if status not in ("approved", "rejected"):
            return {"recorded": False}

        actions = approval_item.get("actions") or []
        first_act = actions[0] if actions and isinstance(actions[0], dict) else {}
        eid = str(first_act.get("entity_id") or "")
        topic_key = str(approval_item.get("risk_tier") or "proposal").lower()
        if first_act.get("service"):
            topic_key = f"{first_act.get('domain', '')}.{first_act.get('service', '')}".strip(".")

        is_approved = status == "approved"
        now = time.time()
        conn = getattr(self._memory, "_conn", None)
        if conn is not None:
            async with self._memory._write_lock:
                await conn.execute(
                    """
                    INSERT INTO feedback_stats (topic_key, entity_id, approved_count, rejected_count, last_feedback_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(topic_key, entity_id) DO UPDATE SET
                        approved_count = approved_count + ?,
                        rejected_count = rejected_count + ?,
                        last_feedback_at = excluded.last_feedback_at
                    """,
                    (
                        topic_key,
                        eid,
                        1 if is_approved else 0,
                        0 if is_approved else 1,
                        now,
                        1 if is_approved else 0,
                        0 if is_approved else 1,
                    ),
                )
                await conn.commit()

        # Mirror into Procedural Memory cleanly (auto-deactivates if rejected >= 3 times > approved)
        if hasattr(self._memory, "upsert_procedural"):
            await self._memory.upsert_procedural(
                pattern_key=f"feedback:{topic_key}:{eid or 'global'}",
                trigger_condition=str(approval_item.get("summary") or topic_key),
                recommended_action=f"{topic_key} ({eid or 'nhà'})",
                success_delta=1 if is_approved else 0,
                reject_delta=0 if is_approved else 1,
                now_ts=now,
            )

        return {"recorded": True, "topic_key": topic_key, "entity_id": eid, "approved": is_approved}

    async def is_suggestion_suppressed(self, topic_key: str, entity_id: str | None = None) -> bool:
        """Return True if the user repeatedly rejected suggestions for this (topic_key, entity_id)."""
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return False
        async with conn.execute(
            "SELECT approved_count, rejected_count FROM feedback_stats WHERE topic_key = ? AND entity_id = ?",
            (str(topic_key), str(entity_id or "")),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
        app_c = int(row["approved_count"])
        rej_c = int(row["rejected_count"])
        return rej_c >= 3 and rej_c > app_c

    @staticmethod
    def _is_manual_user_override(source: Any, note: Any) -> bool:
        src = str(source or "user_manual").strip().lower()
        if src in _NON_MANUAL_SOURCES:
            return False
        if src and src not in ("user_manual", "user_manual_confirmed", "manual", "user"):
            return False
        note_l = str(note or "").strip().lower()
        if note_l and any(marker in note_l for marker in _NON_MANUAL_NOTE_MARKERS):
            # Keep standard Vietnamese manual-override notes even if they mention "sau hành động của AI"
            if "chỉnh tay" not in note_l and "điều chỉnh thủ công" not in note_l:
                return False
        return True

    def _classify_timestamp_period_and_logical_day(self, ts_val: float) -> tuple[str, str]:
        """Convert epoch ts in explicit Asia/Ho_Chi_Minh TZ to (period, logical_day_str).

        For evening/night sessions (21:00–05:59), hours 00:00–05:59 belong to the PRIOR night's
        logical date so 23:30 on Day 1 and 00:30 on Day 2 (1 hour apart) are NOT falsely counted as 2 days.
        """
        dt = datetime.datetime.fromtimestamp(ts_val, tz=self._tz)
        if dt.hour >= 21 or dt.hour < 6:
            period = "evening"
            logical_dt = dt - datetime.timedelta(days=1) if dt.hour < 6 else dt
            return period, logical_dt.strftime("%Y-%m-%d")
        return "daytime", dt.strftime("%Y-%m-%d")

    async def distill_multi_day_habits(self, *, days: int = 30, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Promote recurring manual user overrides into semantic & procedural memory ONLY when
        observed >= min_occurrences (3) across >= min_distinct_days (2) distinct logical days in Asia/Ho_Chi_Minh.
        Single-day / midnight-spanning same-night / AI / automation / fault events are NEVER promoted."""
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return []
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - (max(1, days) * 86400.0)
        try:
            async with conn.execute(
                "SELECT ts, entity_id, user_state, note, source FROM user_overrides WHERE ts IS NOT NULL AND ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            async with conn.execute(
                "SELECT ts, entity_id, user_state, note FROM user_overrides WHERE ts IS NOT NULL AND ts >= ? ORDER BY ts ASC",
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()

        # Group by (entity_id, period, user_state) tracking total count AND distinct logical days
        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in rows:
            raw_ts = r["ts"]
            if raw_ts is None:
                continue
            try:
                ts_val = float(raw_ts)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(ts_val) or ts_val <= 0.0:
                continue

            eid = str(r["entity_id"] or "").strip()
            ust = str(r["user_state"] or "").strip()
            if not eid or not ust or ust.lower() in ("unknown", "unavailable", "none"):
                continue

            row_keys = r.keys() if hasattr(r, "keys") else ()
            src_val = r["source"] if "source" in row_keys else "user_manual"
            if not self._is_manual_user_override(src_val, r["note"]):
                continue

            period, logical_day = self._classify_timestamp_period_and_logical_day(ts_val)
            gkey = (eid, period, ust)
            info = groups.setdefault(gkey, {"count": 0, "days": set(), "last_ts": 0.0})
            info["count"] += 1
            info["days"].add(logical_day)
            info["last_ts"] = max(info["last_ts"], ts_val)

        existing_habits: dict[str, dict[str, Any]] = {}
        if hasattr(self._memory, "get_semantic_memories"):
            for h in await self._memory.get_semantic_memories(category="learned_habit", active_only=True, limit=200):
                k = str(h.get("mem_key") or "").strip().lower()
                if k:
                    existing_habits[k] = h

        promoted: list[dict[str, Any]] = []
        for (eid, period, ust), info in groups.items():
            cnt = int(info["count"])
            n_days = len(info["days"])
            if cnt < self._min_occurrences or n_days < self._min_distinct_days:
                continue

            period_vi = "buổi tối/ban đêm" if period == "evening" else "ban ngày"
            conf = min(0.95, round(0.6 + 0.08 * cnt, 2))
            summary = f"Thói quen lặp lại: thường đặt {eid} ở mức {ust} vào {period_vi} ({cnt} lần qua {n_days} ngày)"
            mem_key = f"habit:{eid}:{period}"
            existing = existing_habits.get(mem_key.lower())
            if existing is not None:
                ex_src = str(existing.get("source") or "").strip().lower()
                ex_meta = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
                if ex_src == "user_edited_habit" or bool(ex_meta.get("user_edited")):
                    # R2 in-place guard: never overwrite an owner-edited habit during multi-day distillation
                    continue
            if hasattr(self._memory, "upsert_semantic"):
                await self._memory.upsert_semantic(
                    key=mem_key,
                    category="learned_habit",
                    subject=eid,
                    content=summary,
                    confidence=conf,
                    source="multi_day_learning",
                    metadata={
                        "preferred_state": ust,
                        "period": period,
                        "count": cnt,
                        "distinct_days": n_days,
                        "timezone": self._timezone_name,
                    },
                    now_ts=now,
                )
            if hasattr(self._memory, "upsert_procedural"):
                await self._memory.upsert_procedural(
                    pattern_key=mem_key,
                    trigger_condition=f"Khi {eid} hoạt động vào {period_vi}",
                    recommended_action=f"Ưu tiên giữ mức {ust}",
                    confidence=conf,
                    metadata={"count": cnt, "distinct_days": n_days, "timezone": self._timezone_name},
                    now_ts=now,
                )
            promoted.append(
                {
                    "mem_key": mem_key,
                    "entity_id": eid,
                    "period": period,
                    "preferred_state": ust,
                    "count": cnt,
                    "distinct_days": n_days,
                    "confidence": conf,
                    "summary": summary,
                }
            )
        return promoted

    async def update_habit(
        self,
        mem_key: str,
        *,
        content: str | None = None,
        preferred_state: str | None = None,
        period: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Allow user to adjust a learned habit cleanly across semantic and procedural memory."""
        clean_key = str(mem_key or "").strip().lower()
        if not clean_key:
            return None
        habits = (
            await self._memory.get_semantic_memories(category="learned_habit", active_only=True, limit=100)
            if hasattr(self._memory, "get_semantic_memories")
            else []
        )
        existing = next((h for h in habits if str(h.get("mem_key") or "").lower() == clean_key), None)
        if existing is None:
            return None
        meta = dict(existing.get("metadata") or {})
        eff_state = str(preferred_state).strip() if preferred_state is not None and str(preferred_state).strip() else str(meta.get("preferred_state") or "")
        eff_period = str(period).strip().lower() if period is not None and str(period).strip() else str(meta.get("period") or "daytime")
        if eff_period not in ("daytime", "evening"):
            eff_period = "daytime"
        meta["preferred_state"] = eff_state
        meta["period"] = eff_period
        meta["user_edited"] = True
        period_vi = "buổi tối/ban đêm" if eff_period == "evening" else "ban ngày"
        eff_content = (
            str(content).strip()
            if content is not None and str(content).strip()
            else f"Thói quen đã điều chỉnh bởi chủ nhà: đặt {existing['subject']} ở mức {eff_state} vào {period_vi}"
        )
        ts = float(now_ts) if now_ts is not None else time.time()
        updated = await self._memory.upsert_semantic(
            key=clean_key,
            category="learned_habit",
            subject=str(existing["subject"]),
            content=eff_content,
            confidence=0.98,
            source="user_edited_habit",
            metadata=meta,
            now_ts=ts,
        )
        if hasattr(self._memory, "upsert_procedural"):
            await self._memory.upsert_procedural(
                pattern_key=clean_key,
                trigger_condition=f"Khi {existing['subject']} hoạt động vào {period_vi}",
                recommended_action=f"Ưu tiên giữ mức {eff_state or eff_content}",
                confidence=0.98,
                metadata=meta,
                now_ts=ts,
            )
        return updated

    async def delete_habit(self, mem_key: str) -> bool:
        """Allow user to remove/forget a learned habit from both semantic and procedural memory."""
        clean_key = str(mem_key or "").strip().lower()
        if not clean_key:
            return False
        sem_ok = await self._memory.forget_semantic(clean_key) if hasattr(self._memory, "forget_semantic") else False
        proc_ok = (
            await self._memory.deactivate_procedural(clean_key)
            if hasattr(self._memory, "deactivate_procedural")
            else False
        )
        return bool(sem_ok or proc_ok)

    async def get_summary(self) -> dict[str, Any]:
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        total_app = total_rej = 0
        suppressed: list[dict[str, Any]] = []
        if conn is not None:
            async with conn.execute("SELECT * FROM feedback_stats ORDER BY last_feedback_at DESC LIMIT 50") as cur:
                for r in await cur.fetchall():
                    ac = int(r["approved_count"])
                    rc = int(r["rejected_count"])
                    total_app += ac
                    total_rej += rc
                    if rc >= 3 and rc > ac:
                        suppressed.append({"topic_key": r["topic_key"], "entity_id": r["entity_id"], "rejected": rc, "approved": ac})
        total = total_app + total_rej
        return {
            "timezone": self._timezone_name,
            "min_occurrences": self._min_occurrences,
            "min_distinct_days": self._min_distinct_days,
            "approval_feedback": {
                "approved": total_app,
                "rejected": total_rej,
                "acceptance_rate_pct": round((total_app / total) * 100.0, 1) if total > 0 else None,
            },
            "suppressed_suggestions": suppressed,
            "learned_habits": (
                await self._memory.get_semantic_memories(category="learned_habit", active_only=True, limit=20)
                if hasattr(self._memory, "get_semantic_memories")
                else []
            ),
        }
