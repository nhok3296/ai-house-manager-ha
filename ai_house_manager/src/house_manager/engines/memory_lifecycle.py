"""Slice 2.4B — 0-LLM Memory Lifecycle Coordinator (Rollup, Seal, Consolidation & Purge)."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import uuid
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import AuthPrincipal
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine, RollupSealError
from house_manager.engines.habit_consolidation import HabitConsolidationEngine
from house_manager.engines.owner_assertions import verify_owner_assertion_principal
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
        max_consecutive_failures: int = 3,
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
        self._last_tick_at: float | None = None
        self._last_success_at: float | None = None
        self._last_tick_status: str = "never_run"
        self._last_tick_errors: list[str] = []
        self._max_consecutive_failures: int = max(1, int(max_consecutive_failures))
        self._consecutive_failures: int = 0
        self._auto_paused: bool = False
        self._auto_pause_reason: str | None = None

    def _record_runtime_state(self, status: str, *, at_ep: float | None = None, errors: list[str] | None = None) -> None:
        ts_val = (
            float(at_ep)
            if at_ep is not None
            else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        )
        self._last_tick_at = ts_val
        self._last_tick_status = str(status)
        self._last_tick_errors = [str(e)[:256] for e in (errors or [])[:10]]
        if self._last_tick_status == "success":
            self._last_success_at = ts_val
            self._consecutive_failures = 0
        elif self._last_tick_status in ("partial_failed", "failed"):
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._max_consecutive_failures:
                self._auto_paused = True
                self._auto_pause_reason = f"consecutive_failures:{self._consecutive_failures}"
                logger.error(
                    "MemoryLifecycleManager auto-paused after %d consecutive failures.",
                    self._consecutive_failures,
                )

    async def _finalize_tick_failure(
        self,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        *,
        status: str,
        now_ep: float,
        errors: list[str],
    ) -> None:
        self._record_runtime_state(status, at_ep=now_ep, errors=errors)
        if self._auto_paused:
            try:
                await self._record_lifecycle_run(
                    conn,
                    lock,
                    trigger_source="lifecycle_auto_paused",
                    now_ep=now_ep,
                    summary={"reason": self._auto_pause_reason},
                )
            except Exception as exc:
                logger.warning("Failed to persist lifecycle_auto_paused state: %s", exc)

    async def sync_persisted_pause_state(self, conn: aiosqlite.Connection) -> tuple[bool, str | None]:
        """Load persisted auto_paused state from memory_consolidation_runs (0 schema changes)."""
        async with conn.execute(
            """
            SELECT trigger_source, summary_json
            FROM memory_consolidation_runs
            WHERE trigger_source IN ('lifecycle_auto_paused', 'lifecycle_resumed')
            ORDER BY started_at DESC, rowid DESC
            LIMIT 1
            """
        ) as cur:
            row = await cur.fetchone()
        if row is not None and str(row[0]) == "lifecycle_auto_paused":
            reason = "persisted_auto_paused"
            try:
                parsed = json.loads(str(row[1] or "{}"))
                if isinstance(parsed, dict) and parsed.get("reason"):
                    reason = str(parsed["reason"])[:128]
            except Exception:
                pass
            self._auto_paused = True
            self._auto_pause_reason = reason
            return True, reason
        return False, None

    async def resume_lifecycle(
        self,
        *,
        caller_principal: AuthPrincipal | None,
        now_ts: Any,
        reason: str = "",
    ) -> dict[str, Any]:
        """Human-Admin-only controlled resume after auto_paused state."""
        resumed_by, _ = verify_owner_assertion_principal(caller_principal, assertion_kind="habit_edit")
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        if self._lifecycle_lock.locked():
            return {"status": "skipped_locked", "resumed": False}

        async with self._lifecycle_lock:
            conn: aiosqlite.Connection | None = getattr(self._memory, "_conn", None)
            lock: asyncio.Lock | None = getattr(self._memory, "_write_lock", None)
            if conn is None or lock is None:
                return {"status": "memory_unavailable", "resumed": False}

            await self.sync_persisted_pause_state(conn)
            if not self._auto_paused:
                return {"status": "not_paused", "resumed": False}

            await self._record_lifecycle_run(
                conn,
                lock,
                trigger_source="lifecycle_resumed",
                now_ep=now_ep,
                summary={"reason": (reason or "").strip()[:200], "resumed_by": resumed_by},
            )
            self._auto_paused = False
            self._auto_pause_reason = None
            self._consecutive_failures = 0
            self._last_tick_status = "resumed"
            self._last_tick_errors = []
            return {
                "status": "resumed",
                "resumed": True,
                "resumed_by": resumed_by,
                "resumed_at": now_ep,
            }

    def get_runtime_status(self) -> dict[str, Any]:
        """Return process-local runtime state of MemoryLifecycleManager (read-only)."""
        return {
            "enabled": self.enabled,
            "startup_delay_sec": self._startup_delay_sec,
            "rollup_interval_sec": self._rollup_interval_sec,
            "daily_interval_sec": self._daily_interval_sec,
            "started_at_ep": self._started_at_ep,
            "lock_held": self._lifecycle_lock.locked(),
            "last_tick_at": self._last_tick_at,
            "last_success_at": self._last_success_at,
            "last_tick_status": self._last_tick_status,
            "last_tick_errors": list(self._last_tick_errors),
            "consecutive_failures": self._consecutive_failures,
            "auto_paused": self._auto_paused,
            "auto_pause_reason": self._auto_pause_reason,
        }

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
            self._record_runtime_state("disabled")
            return {"status": "disabled"}

        if self._auto_paused:
            self._record_runtime_state("auto_paused")
            return {"status": "auto_paused", "reason": self._auto_pause_reason}

        now_arg = now_ts if now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        now_ep, _ = validate_and_normalize_ts(now_arg, label="now_ts")

        if (now_ep - self._started_at_ep) < self._startup_delay_sec:
            self._record_runtime_state("startup_delay", at_ep=now_ep)
            return {"status": "startup_delay"}

        if self._lifecycle_lock.locked():
            self._record_runtime_state("skipped_locked", at_ep=now_ep)
            return {"status": "skipped_locked"}

        async with self._lifecycle_lock:
            conn: aiosqlite.Connection | None = getattr(self._memory, "_conn", None)
            lock: asyncio.Lock | None = getattr(self._memory, "_write_lock", None)
            if conn is None or lock is None:
                self._record_runtime_state("memory_unavailable", at_ep=now_ep)
                return {"status": "memory_unavailable"}

            await self.sync_persisted_pause_state(conn)
            if self._auto_paused:
                self._record_runtime_state("auto_paused", at_ep=now_ep)
                return {"status": "auto_paused", "reason": self._auto_pause_reason}

            current_ld, _ = compute_cutoff_ym_py(now_ep, retention_months=0)
            current_ym = current_ld[:7]

            try:
                rollup_engine = BehavioralRollupEngine(conn, lock)
                consolidation_engine = HabitConsolidationEngine(conn, lock)
            except Exception as exc:
                self._record_runtime_state("failed", at_ep=now_ep, errors=[str(exc)])
                raise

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

            # 2. Daily Seal -> Consolidation -> Purge (every 24h, fail-fast & per-step resumable)
            last_daily_ep = await self._get_last_run_ts(conn, "lifecycle_daily")
            if (now_ep - last_daily_ep) >= self._daily_interval_sec:
                # 2a. Seal completed past months (< current_ym)
                seal_ok = True
                sealed_list: list[str] = []
                last_seal_ep = await self._get_last_run_ts(conn, "lifecycle_seal")
                try:
                    past_months = await self._list_candidate_months_to_seal(conn, current_ym)
                    if (now_ep - last_seal_ep) >= self._daily_interval_sec or past_months:
                        for ym in past_months:
                            try:
                                s_res = await rollup_engine.seal_month(ym, now_ts=now_ep)
                                st = s_res.get("status")
                                if st in ("sealed", "already_sealed"):
                                    if st == "sealed":
                                        sealed_list.append(ym)
                                else:
                                    seal_ok = False
                                    report["errors"].append(f"seal_{ym}:{s_res.get('error_code', st)}")
                            except RollupSealError as exc:
                                seal_ok = False
                                logger.warning("Lifecycle seal blocked for month %s: %s", ym, exc)
                                report["errors"].append(f"seal_{ym}:{exc}")
                            except Exception as exc:
                                seal_ok = False
                                logger.warning("Lifecycle seal error for %s: %s", ym, exc)
                                report["errors"].append(f"seal_{ym}:{exc}")
                        if seal_ok:
                            await self._record_lifecycle_run(
                                conn,
                                lock,
                                trigger_source="lifecycle_seal",
                                now_ep=now_ep,
                                months_sealed=len(sealed_list),
                                summary={"sealed_months": sealed_list},
                            )
                    report["sealed_months"] = sealed_list
                except Exception as exc:
                    seal_ok = False
                    logger.warning("Lifecycle seal scan failed safely: %s", exc)
                    report["errors"].append(f"seal_scan:{exc}")

                if not seal_ok:
                    report["status"] = "partial_failed"
                    await self._finalize_tick_failure(
                        conn, lock, status="partial_failed", now_ep=now_ep, errors=report["errors"]
                    )
                    return report

                # 2b. Habit consolidation (skipped if already completed in this daily window)
                cons_ok = True
                last_cons_ep = await self._get_last_run_ts(conn, "lifecycle_consolidation")
                if (now_ep - last_cons_ep) >= self._daily_interval_sec:
                    try:
                        c_res = await consolidation_engine.run_consolidation(
                            now_ts=now_ep,
                            trigger_source="lifecycle_consolidation",
                        )
                        if c_res.get("status") == "consolidated":
                            report["consolidation_ran"] = True
                        else:
                            cons_ok = False
                            report["errors"].append(f"consolidation:{c_res.get('error_code', c_res.get('status'))}")
                    except Exception as exc:
                        cons_ok = False
                        logger.warning("Lifecycle consolidation failed safely: %s", exc)
                        report["errors"].append(f"consolidation:{exc}")
                else:
                    report["consolidation_ran"] = False

                if not cons_ok:
                    report["status"] = "partial_failed"
                    await self._finalize_tick_failure(
                        conn, lock, status="partial_failed", now_ep=now_ep, errors=report["errors"]
                    )
                    return report

                # 2c. Retention purge (16m sealed months + 90d quarantine)
                purge_ok = True
                try:
                    p_res = await rollup_engine.purge_expired_months(now_ts=now_ep)
                    if p_res.get("status") == "purged":
                        report["purge_months"] = list(p_res.get("purged_months") or [])
                    else:
                        purge_ok = False
                        report["errors"].append(f"purge_months:{p_res.get('error_code', p_res.get('status'))}")
                except Exception as exc:
                    purge_ok = False
                    logger.warning("Lifecycle month purge failed safely: %s", exc)
                    report["errors"].append(f"purge_months:{exc}")

                if purge_ok:
                    try:
                        q_res = await rollup_engine.purge_expired_quarantine(now_ts=now_ep)
                        if q_res.get("status") == "quarantine_purged":
                            report["quarantine_purged"] = int(q_res.get("deleted_count") or 0)
                        else:
                            purge_ok = False
                            report["errors"].append(
                                f"purge_quarantine:{q_res.get('error_code', q_res.get('status'))}"
                            )
                    except Exception as exc:
                        purge_ok = False
                        logger.warning("Lifecycle quarantine purge failed safely: %s", exc)
                        report["errors"].append(f"purge_quarantine:{exc}")

                if not purge_ok:
                    report["status"] = "partial_failed"
                    await self._finalize_tick_failure(
                        conn, lock, status="partial_failed", now_ep=now_ep, errors=report["errors"]
                    )
                    return report

                await self._record_lifecycle_run(
                    conn,
                    lock,
                    trigger_source="lifecycle_purge",
                    now_ep=now_ep,
                    summary={
                        "purge_months": report["purge_months"],
                        "quarantine_purged": report["quarantine_purged"],
                    },
                )
                # Only mark lifecycle_daily complete after Seal + Consolidation + Purge ALL succeeded
                await self._record_lifecycle_run(
                    conn,
                    lock,
                    trigger_source="lifecycle_daily",
                    now_ep=now_ep,
                    months_sealed=len(sealed_list),
                    summary={
                        "sealed_months": sealed_list,
                        "purge_months": report["purge_months"],
                        "quarantine_purged": report["quarantine_purged"],
                    },
                )

            if report["errors"] and report["status"] == "ok":
                report["status"] = "partial_failed"
            runtime_status = "success" if report["status"] == "ok" else str(report["status"])
            self._record_runtime_state(
                runtime_status,
                at_ep=now_ep,
                errors=report["errors"],
            )
            if self._auto_paused:
                try:
                    await self._record_lifecycle_run(
                        conn,
                        lock,
                        trigger_source="lifecycle_auto_paused",
                        now_ep=now_ep,
                        summary={"reason": self._auto_pause_reason},
                    )
                except Exception as exc:
                    logger.warning("Failed to persist lifecycle_auto_paused state: %s", exc)
            return report
