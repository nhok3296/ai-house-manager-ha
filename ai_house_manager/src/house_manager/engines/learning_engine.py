"""Learning Engine: multi-day habit distillation & approval/rejection feedback without memorizing 1-off flukes."""

from __future__ import annotations

import datetime
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


class LearningEngine:
    """Learns durable preferences & procedural rules ONLY from repeated multi-day patterns
    (>= 3 consistent occurrences across >= 2 distinct calendar days), plus ApprovalQueue feedback."""

    def __init__(
        self,
        memory_engine: Any,
        *,
        min_occurrences: int = 3,
        min_distinct_days: int = 2,
    ) -> None:
        self._memory = memory_engine
        self._min_occurrences = max(2, int(min_occurrences))
        self._min_distinct_days = max(2, int(min_distinct_days))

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

    async def distill_multi_day_habits(self, *, days: int = 30, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Promote recurring manual user overrides into semantic & procedural memory ONLY when
        observed >= min_occurrences (3) across >= min_distinct_days (2) distinct calendar days.
        Single-day / 1-off manual adjustments are NEVER promoted to permanent rules."""
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return []
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - (max(1, days) * 86400.0)
        async with conn.execute(
            "SELECT ts, entity_id, user_state, note FROM user_overrides WHERE ts >= ? ORDER BY ts ASC",
            (cutoff,),
        ) as cur:
            rows = await cur.fetchall()

        # Group by (entity_id, period, user_state) tracking total count AND distinct calendar days
        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in rows:
            eid = str(r["entity_id"] or "").strip()
            ust = str(r["user_state"] or "").strip()
            if not eid or not ust or ust.lower() in ("unknown", "unavailable", "none"):
                continue
            dt = datetime.datetime.fromtimestamp(float(r["ts"]))
            day_str = dt.strftime("%Y-%m-%d")
            period = "evening" if (dt.hour >= 21 or dt.hour < 6) else "daytime"
            gkey = (eid, period, ust)
            info = groups.setdefault(gkey, {"count": 0, "days": set(), "last_ts": 0.0})
            info["count"] += 1
            info["days"].add(day_str)
            info["last_ts"] = max(info["last_ts"], float(r["ts"]))

        promoted: list[dict[str, Any]] = []
        for (eid, period, ust), info in groups.items():
            cnt = int(info["count"])
            n_days = len(info["days"])
            if cnt < self._min_occurrences or n_days < self._min_distinct_days:
                continue

            period_vi = "buổi tối/ban đêm" if period == "evening" else "ban ngày"
            conf = min(0.95, round(0.6 + 0.08 * cnt, 2))
            summary = f"Thói quen lặp lại: thường đặt {eid} ở mức {ust} vào {period_vi} ({cnt} lần qua {n_days} ngày)"
            if hasattr(self._memory, "upsert_semantic"):
                await self._memory.upsert_semantic(
                    key=f"habit:{eid}:{period}",
                    category="learned_habit",
                    subject=eid,
                    content=summary,
                    confidence=conf,
                    source="multi_day_learning",
                    metadata={"preferred_state": ust, "period": period, "count": cnt, "distinct_days": n_days},
                    now_ts=now,
                )
            if hasattr(self._memory, "upsert_procedural"):
                await self._memory.upsert_procedural(
                    pattern_key=f"habit:{eid}:{period}",
                    trigger_condition=f"Khi {eid} hoạt động vào {period_vi}",
                    recommended_action=f"Ưu tiên giữ mức {ust}",
                    confidence=conf,
                    metadata={"count": cnt, "distinct_days": n_days},
                    now_ts=now,
                )
            promoted.append(
                {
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
