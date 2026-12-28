"""Slice 2.4B — 0-LLM Memory Lifecycle Coordinator (Rollup, Seal, Consolidation & Purge)."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import uuid
from typing import Any

import aiosqlite

from house_manager.engines.behavioral_rollup import BehavioralRollupEngine, RollupSealError
from house_manager.engines.habit_consolidation import HabitConsolidationEngine
from house_manager.engines.sqlite_conn import (
    LOGICAL_DAY_TZ,
    compute_cutoff_ym_py,
    require_active_tx,
    run_tx_retry,
    validate_and_normalize_ts,
)

logger = logging.getLogger(__name__)

DEFAULT_STARTUP_DELAY_SEC: float = 60.0
DEFAULT_ROLLUP_INTERVAL_SEC: float = 6 * 3600.0
DEFAULT_DAILY_INTERVAL_SEC: float = 24 * 3600.0


class MemoryLifecycleManager:
    """Coordinates 0-LLM memory lifecycle jobs with DB-persisted schedules and non-overlapping lock."""

    def __init__(
        self,
        memory_engine: Any,
        *,
        enabled: bool = False,
        startup_delay_sec: float = DEFAULT_STARTUP_DELAY_SEC,
        rollup_interval_sec: float = DEFAULT_ROLLUP_INTERVAL_SEC,
        daily_interval_sec: float = DEFAULT_DAILY_INTERVAL_SEC,
        started_at_ts: float | None = None,
    ) -> None:
        self._memory = memory_engine
        self.enabled: bool = bool(enabled)
        self._startup_delay_sec: float = max(0.0, float(startup_delay_sec))
        self._rollup_interval_sec: float = max(1.0, float(rollup_interval_sec))
        self._daily_interval_sec: float = max(1.0, float(daily_interval_sec))
        self._started_at_ep: float = (
            float(started_at_ts)
            if started_at_ts is not None
            else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        )
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()

    async def _get_last_run_ts(self, conn: aiosqlite.Connection, trigger_source: str) -> float:
        async with conn.execute(
            """
            SELECT MAX(finished_at) FROM memory_consolidation_runs
            WHERE trigger_source = ? AND finished_at IS NOT NULL
            """,
            (trigger_source,),
        ) as cur:
            row = await cur.fetchone()
        return float(row[0]) if row is not None and row[0] is not None else 0.0

    async def _record_lifecycle_run(
        self,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        *,
        trigger_source: str,
        now_ep: float,
        months_recomputed: int = 0,
        months_sealed: int = 0,
        summary: dict[str, Any] | None = None,
    ) -> None:
        run_id = f"lrun_{uuid.uuid4().hex[:16]}"

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO memory_consolidation_runs (
                    run_id, started_at, finished_at, trigger_source,
                    months_recomputed, months_sealed, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    now_ep,
                    now_ep,
                    trigger_source,
                    months_recomputed,
                    months_sealed,
                    json.dumps(summary or {}, sort_keys=True, separators=(",", ":")),
                ),
            )
            return "commit", {"run_id": run_id}

        await run_tx_retry(conn, lock, _tx)

    async def _list_candidate_months_to_seal(self, conn: aiosqlite.Connection, current_ym: str) -> list[str]:
        async with conn.execute(
            """
            SELECT DISTINCT ym FROM (
                SELECT year_month AS ym FROM behavioral_rollup_months
                WHERE status = 'open' AND year_month < ?
                UNION
                SELECT substr(logical_day, 1, 7) AS ym FROM behavioral_daily_observations
                WHERE substr(logical_day, 1, 7) < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM behavioral_rollup_months m
                      WHERE m.year_month = substr(logical_day, 1, 7) AND m.status = 'sealed'
                  )
            ) ORDER BY ym ASC
            """,
            (current_ym, current_ym),
        ) as cur:
            return [str(r[0]) for r in await cur.fetchall() if r[0]]

    async def tick(self, *, now_ts: Any = None) -> dict[str, Any]:
        """Run due lifecycle jobs in strict order (Rollup -> Seal -> Consolidation -> Purge)."""
        if not self.enabled:
            return {"status": "disabled"}

        now_arg = now_ts if now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        now_ep, _ = validate_and_normalize_ts(now_arg, label="now_ts")

        if (now_ep - self._started_at_ep) < self._startup_delay_sec:
            return {"status": "startup_delay"}

        if self._lifecycle_lock.locked():
            return {"status": "skipped_locked"}

        async with self._lifecycle_lock:
            conn: aiosqlite.Connection | None = getattr(self._memory, "_conn", None)
            lock: asyncio.Lock | None = getattr(self._memory, "_write_lock", None)
            if conn is None or lock is None:
                return {"status": "memory_unavailable"}

            current_ld, _ = compute_cutoff_ym_py(now_ep, retention_months=0)
            current_ym = current_ld[:7]

            rollup_engine = BehavioralRollupEngine(conn, lock)
            consolidation_engine = HabitConsolidationEngine(conn, lock)

            report: dict[str, Any] = {
                "status": "ok",
                "current_logical_day": current_ld,
                "current_ym": current_ym,
                "rollup_ran": False,
                "sealed_months": [],
                "consolidation_ran": False,
                "purge_months": [],
                "quarantine_purged": 0,
                "errors": [],
            }

            # 1. Open-month rollup (every 6h, persisted in memory_consolidation_runs)
            last_rollup_ep = await self._get_last_run_ts(conn, "lifecycle_rollup")
            if (now_ep - last_rollup_ep) >= self._rollup_interval_sec:
                try:
                    res_r = await rollup_engine.rebuild_open_month_rollup(current_ym, now_ts=now_ep)
                    report["rollup_ran"] = res_r.get("status") == "rolled_up"
                    if report["rollup_ran"]:
                        await self._record_lifecycle_run(
                            conn,
                            lock,
                            trigger_source="lifecycle_rollup",
                            now_ep=now_ep,
                            months_recomputed=1,
                            summary={"year_month": current_ym, "daily_rows": res_r.get("source_daily_row_count", 0)},
                        )
                except Exception as exc:
                    logger.warning("Lifecycle open-month rollup failed safely: %s", exc)
                    report["errors"].append(f"rollup:{exc}")

            # 2. Daily Seal -> Consolidation -> Purge (every 24h, persisted in memory_consolidation_runs)
            last_daily_ep = await self._get_last_run_ts(conn, "lifecycle_daily")
            if (now_ep - last_daily_ep) >= self._daily_interval_sec:
                # 2a. Seal completed past months (< current_ym)
                sealed_list: list[str] = []
                try:
                    past_months = await self._list_candidate_months_to_seal(conn, current_ym)
                    for ym in past_months:
                        try:
                            s_res = await rollup_engine.seal_month(ym, now_ts=now_ep)
                            if s_res.get("status") == "sealed":
                                sealed_list.append(ym)
                        except RollupSealError as exc:
                            logger.warning("Lifecycle skipped sealing month %s: %s", ym, exc)
                            report["errors"].append(f"seal_{ym}:{exc}")
                        except Exception as exc:
                            logger.warning("Lifecycle seal error for %s: %s", ym, exc)
                            report["errors"].append(f"seal_{ym}:{exc}")
                    report["sealed_months"] = sealed_list
                except Exception as exc:
                    logger.warning("Lifecycle seal scan failed safely: %s", exc)
                    report["errors"].append(f"seal_scan:{exc}")

                # 2b. Habit consolidation (runs after rollup/seal; persists lifecycle_daily timestamp)
                try:
                    c_res = await consolidation_engine.run_consolidation(
                        now_ts=now_ep,
                        trigger_source="lifecycle_daily",
                    )
                    report["consolidation_ran"] = c_res.get("status") == "consolidated"
                except Exception as exc:
                    logger.warning("Lifecycle consolidation failed safely: %s", exc)
                    report["errors"].append(f"consolidation:{exc}")

                # 2c. Retention purge (16m sealed months + 90d quarantine)
                try:
                    p_res = await rollup_engine.purge_expired_months(now_ts=now_ep)
                    report["purge_months"] = list(p_res.get("purged_months") or [])
                except Exception as exc:
                    logger.warning("Lifecycle month purge failed safely: %s", exc)
                    report["errors"].append(f"purge_months:{exc}")

                try:
                    q_res = await rollup_engine.purge_expired_quarantine(now_ts=now_ep)
                    report["quarantine_purged"] = int(q_res.get("deleted_count") or 0)
                except Exception as exc:
                    logger.warning("Lifecycle quarantine purge failed safely: %s", exc)
                    report["errors"].append(f"purge_quarantine:{exc}")

            return report
