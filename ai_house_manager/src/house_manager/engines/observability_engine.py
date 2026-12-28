"""Phase G — Self-Observability Engine (Real Metrics Only, Never Fake Defaults)."""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


class SelfObservabilityEngine:
    """Computes real, time-windowed observability metrics across cognition, execution,
    predictions, planning, proactive decisions, LLM routing, and memory lifecycle.

    Strict honesty rule:
    - Never fabricates default positive rates when sample count is 0.
    - Returns `None` and `status='insufficient_data'` for empty metric windows.
    """

    def __init__(self, supervisor: Any) -> None:
        self._sup = supervisor

    async def compute_metrics(self, *, window_hours: int = 24) -> dict[str, Any]:
        hours = max(1, min(int(window_hours or 24), 720))
        since_ts = time.time() - hours * 3600.0
        mem = getattr(self._sup, "memory_engine", None)
        conn = getattr(mem, "_conn", None) if mem is not None else None

        trace_count = 0
        eval_total = 0
        action_success_count = 0
        action_verified_count = 0
        plan_total = 0
        plan_completed = 0

        if conn is not None:
            try:
                async with conn.execute(
                    "SELECT COUNT(*) FROM cognitive_traces WHERE created_at >= ?",
                    (since_ts,),
                ) as cur:
                    row = await cur.fetchone()
                    trace_count = int(row[0]) if row else 0
            except Exception:
                trace_count = 0

            try:
                async with conn.execute(
                    """
                    SELECT COUNT(*),
                           SUM(CASE WHEN action_success = 1 THEN 1 ELSE 0 END),
                           SUM(CASE WHEN verified = 1 THEN 1 ELSE 0 END)
                    FROM decision_evaluations
                    WHERE created_at >= ? AND action_success IS NOT NULL
                    """,
                    (since_ts,),
                ) as cur:
                    row = await cur.fetchone()
                    if row:
                        eval_total = int(row[0] or 0)
                        action_success_count = int(row[1] or 0)
                        action_verified_count = int(row[2] or 0)
            except Exception:
                eval_total = 0

            try:
                async with conn.execute(
                    """
                    SELECT COUNT(*),
                           SUM(CASE WHEN status IN ('completed', 'done', 'completed_verified') THEN 1 ELSE 0 END)
                    FROM structured_plans
                    WHERE updated_at >= ?
                    """,
                    (since_ts,),
                ) as cur:
                    row = await cur.fetchone()
                    if row:
                        plan_total = int(row[0] or 0)
                        plan_completed = int(row[1] or 0)
            except Exception:
                plan_total = 0

        pred_metrics: dict[str, Any] = {"status": "insufficient_data", "sample_count": 0}
        pred_eng = getattr(self._sup, "predictive_engine", None)
        if pred_eng is not None and hasattr(pred_eng, "get_accuracy_metrics"):
            try:
                pred_metrics = await pred_eng.get_accuracy_metrics()
            except Exception as exc:
                logger.debug("predictive_engine metrics unavailable: %s", exc)

        proactive_stats: dict[str, Any] = {"status": "insufficient_data"}
        pro_eng = getattr(self._sup, "proactive_engine", None)
        if pro_eng is not None and hasattr(pro_eng, "get_proactive_stats"):
            try:
                proactive_stats = pro_eng.get_proactive_stats()
            except Exception as exc:
                logger.debug("proactive_engine metrics unavailable: %s", exc)

        lifecycle_status: dict[str, Any] | None = None
        ml_mgr = getattr(self._sup, "memory_lifecycle", None)
        if ml_mgr is not None and hasattr(ml_mgr, "get_status"):
            try:
                lifecycle_status = ml_mgr.get_status()
            except Exception:
                lifecycle_status = None

        action_success_rate = (round(action_success_count / eval_total, 4) if eval_total > 0 else None)
        action_verified_rate = (round(action_verified_count / eval_total, 4) if eval_total > 0 else None)
        plan_completion_rate = (round(plan_completed / plan_total, 4) if plan_total > 0 else None)

        has_any_data = (
            trace_count > 0
            or eval_total > 0
            or plan_total > 0
            or int(pred_metrics.get("sample_count") or 0) > 0
        )

        return {
            "window_hours": hours,
            "status": "ok" if has_any_data else "insufficient_data",
            "cognitive": {
                "trace_count": trace_count,
                "evaluated_action_count": eval_total,
                "action_success_rate": action_success_rate,
                "action_verified_rate": action_verified_rate,
            },
            "planning": {
                "structured_plan_count": plan_total,
                "completed_count": plan_completed,
                "completion_rate": plan_completion_rate,
            },
            "predictions": pred_metrics,
            "proactive": proactive_stats,
            "memory_lifecycle": {
                "enabled": bool(lifecycle_status.get("enabled")) if isinstance(lifecycle_status, dict) else False,
                "last_tick_status": lifecycle_status.get("last_tick_status") if isinstance(lifecycle_status, dict) else "unknown",
            },
        }
