"""Slice 2.2D — 0-LLM Habit Drift Detection, Protected Baseline Preservation & Consolidation."""

from __future__ import annotations

import asyncio
import datetime
import json
import uuid
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import AuthPrincipal
from house_manager.engines.owner_assertions import verify_owner_assertion_principal
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, require_active_tx, run_tx_retry, validate_and_normalize_ts
from house_manager.engines.stage2_schema import gc_fts5_orphans

DEFAULT_MIN_DRIFT_DAYS: int = 3
DEFAULT_MIN_DOMINANCE_RATIO: float = 0.60
DEFAULT_DISMISS_COOLDOWN_SEC: float = 14 * 86400.0


class HabitConsolidationEngine:
    """0-LLM Habit Drift Detection & Memory Consolidation Engine (Slice 2.2D)."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        *,
        min_drift_days: int = DEFAULT_MIN_DRIFT_DAYS,
        min_dominance_ratio: float = DEFAULT_MIN_DOMINANCE_RATIO,
    ) -> None:
        self._conn = conn
        self._lock = lock
        self._min_drift_days = max(2, int(min_drift_days))
        self._min_dominance_ratio = float(min_dominance_ratio)

    async def run_consolidation(
        self,
        *,
        now_ts: Any,
        trigger_source: str = "scheduled_consolidation",
    ) -> dict[str, Any]:
        """Run 0-LLM consolidation: expire temp assertions, FTS5 GC, drift detection & audit run."""
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")
        run_id = f"crun_{uuid.uuid4().hex[:16]}"

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)

            # 1. Expire temporary owner assertions
            cur_exp = await tx_conn.execute(
                """
                UPDATE owner_assertions
                SET status = 'expired', updated_at = ?
                WHERE assertion_kind = 'temporary_preference' AND status = 'active' AND expires_at <= ?
                """,
                (now_ep, now_ep),
            )
            temp_expired = int(cur_exp.rowcount or 0)

            # 2. Clean FTS5 orphans
            fts_cleaned = await gc_fts5_orphans(tx_conn)

            # 3. Quantitative drift detection from behavioral_seasonal_aggregates (clean_vote days only)
            async with tx_conn.execute(
                """
                SELECT entity_id, domain, period, day_type, season, state_value,
                       SUM(independent_days_count) AS days_cnt,
                       MIN(first_logical_day) AS first_day,
                       MAX(last_logical_day) AS last_day
                FROM behavioral_seasonal_aggregates
                WHERE provenance_source = 'user_manual_confirmed'
                GROUP BY entity_id, domain, period, day_type, season, state_value
                """
            ) as cur:
                agg_rows = [dict(r) for r in await cur.fetchall()]

            by_ctx: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
            for r in agg_rows:
                ctx = (str(r["entity_id"]), str(r["domain"]), str(r["period"]), str(r["day_type"]), str(r["season"]))
                by_ctx.setdefault(ctx, []).append(r)

            drift_candidates = 0
            drift_reviews = 0
            for (eid, dom, per, dt, sea), rows in by_ctx.items():
                total_days = sum(int(x["days_cnt"] or 0) for x in rows)
                if total_days < self._min_drift_days:
                    continue
                rows_sorted = sorted(rows, key=lambda x: int(x["days_cnt"] or 0), reverse=True)
                top = rows_sorted[0]
                top_days = int(top["days_cnt"] or 0)
                obs_state = str(top["state_value"]).strip()
                ratio = float(top_days) / float(total_days)
                if top_days < self._min_drift_days or ratio < self._min_dominance_ratio:
                    continue

                # Find current active habit baseline in semantic_memories
                mem_key = f"habit:{eid}:{per}"
                async with tx_conn.execute(
                    "SELECT mem_key, source, metadata_json, version, provenance_source FROM semantic_memories WHERE mem_key = ? AND active = 1",
                    (mem_key,),
                ) as cur:
                    sem_row = await cur.fetchone()
                if sem_row is None:
                    continue

                try:
                    meta = json.loads(sem_row["metadata_json"] or "{}")
                except Exception:
                    meta = {}
                base_state = str(meta.get("preferred_state") or "").strip()
                if not base_state or base_state == obs_state:
                    continue

                first_d = datetime.date.fromisoformat(str(top["first_day"]))
                last_d = datetime.date.fromisoformat(str(top["last_day"]))
                span_days = max(1, (last_d - first_d).days + 1)

                drift_key = f"{eid}:{per}:{dt}:{sea}:{obs_state}"
                # Respect active dismiss cooldown
                async with tx_conn.execute(
                    """
                    SELECT dismissed_cooldown_until FROM habit_drift_events
                    WHERE drift_key = ? AND status = 'dismissed'
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (drift_key,),
                ) as cur:
                    dis_row = await cur.fetchone()
                if dis_row is not None and dis_row["dismissed_cooldown_until"] is not None:
                    if float(dis_row["dismissed_cooldown_until"]) > now_ep:
                        continue

                drift_status = "pending_owner_review"
                drift_id = f"drf_{uuid.uuid4().hex[:16]}"
                evidence = [{"first_day": str(top["first_day"]), "last_day": str(top["last_day"]), "days": top_days, "total_days": total_days}]
                await tx_conn.execute(
                    """
                    INSERT INTO habit_drift_events (
                        drift_id, drift_key, entity_id, domain, period, day_type, season,
                        baseline_ref_type, baseline_ref_id, baseline_provenance,
                        baseline_state, observed_state, status,
                        independent_days, sustained_span_days, dominance_ratio, consistency_score,
                        recent_baseline_days_7d, confidence, evidence_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'semantic_habit', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(drift_key) WHERE status IN ('candidate', 'pending_owner_review', 'auto_marked_stale')
                    DO UPDATE SET
                        independent_days = excluded.independent_days,
                        sustained_span_days = excluded.sustained_span_days,
                        dominance_ratio = excluded.dominance_ratio,
                        consistency_score = excluded.consistency_score,
                        confidence = excluded.confidence,
                        evidence_json = excluded.evidence_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        drift_id,
                        drift_key,
                        eid,
                        dom,
                        per,
                        dt,
                        sea,
                        mem_key,
                        sem_row["provenance_source"] or sem_row["source"],
                        base_state,
                        obs_state,
                        drift_status,
                        top_days,
                        span_days,
                        round(ratio, 4),
                        round(ratio, 4),
                        round(min(0.99, 0.5 + 0.4 * ratio), 4),
                        json.dumps(evidence, separators=(",", ":")),
                        now_ep,
                        now_ep,
                    ),
                )
                drift_candidates += 1
                drift_reviews += 1

            # 4. Record consolidation run (NEVER modifies legacy provenance_source IS NULL or confirmed lessons)
            summary = {
                "temporary_assertions_expired": temp_expired,
                "fts_orphans_cleaned": fts_cleaned,
                "drift_candidates": drift_candidates,
                "drift_reviews_opened": drift_reviews,
            }
            await tx_conn.execute(
                """
                INSERT INTO memory_consolidation_runs (
                    run_id, started_at, finished_at, trigger_source,
                    temporary_assertions_expired, drift_candidates, drift_reviews_opened,
                    fts_orphans_cleaned, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    now_ep,
                    now_ep,
                    trigger_source,
                    temp_expired,
                    drift_candidates,
                    drift_reviews,
                    fts_cleaned,
                    json.dumps(summary, sort_keys=True, separators=(",", ":")),
                ),
            )
            return "commit", {"status": "consolidated", "run_id": run_id, **summary}

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "consolidation_failed", "error_code": str(res.get("error_code") or res["outcome"])}

    async def resolve_drift_event(
        self,
        drift_id: str,
        *,
        action: str,
        caller_principal: AuthPrincipal | None,
        now_ts: Any,
        reason: str = "",
        cooldown_sec: float = DEFAULT_DISMISS_COOLDOWN_SEC,
    ) -> dict[str, Any]:
        """Accept or dismiss a habit drift event; requires live Human Principal with SCOPE_LESSONS_ADMIN."""
        act = (action or "").strip().lower()
        if act not in ("accept", "dismiss"):
            raise ValueError(f"invalid_drift_action:{action!r}")

        # Live authorization check at mutation time (never relies solely on stored DB assertions)
        resolved_by, _ = verify_owner_assertion_principal(caller_principal, assertion_kind="habit_edit")
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                "SELECT * FROM habit_drift_events WHERE drift_id = ?",
                (drift_id,),
            ) as cur:
                dr = await cur.fetchone()
            if dr is None:
                return "commit", {"status": "not_found", "drift_id": drift_id, "resolved": False}
            if str(dr["status"]) not in ("candidate", "pending_owner_review", "auto_marked_stale"):
                return "commit", {"status": "already_resolved", "drift_id": drift_id, "resolved": False}

            if act == "dismiss":
                await tx_conn.execute(
                    """
                    UPDATE habit_drift_events
                    SET status = 'dismissed',
                        dismissed_cooldown_until = ?,
                        resolution_by = ?,
                        resolution_reason = ?,
                        resolved_at = ?,
                        updated_at = ?
                    WHERE drift_id = ?
                    """,
                    (now_ep + float(cooldown_sec), resolved_by, reason, now_ep, now_ep, drift_id),
                )
                return "commit", {"status": "dismissed", "drift_id": drift_id, "resolved": True}

            # act == "accept": update target semantic habit explicitly authorized by Human Principal
            ref_id = str(dr["baseline_ref_id"])
            obs_state = str(dr["observed_state"])
            async with tx_conn.execute(
                "SELECT metadata_json, version FROM semantic_memories WHERE mem_key = ?",
                (ref_id,),
            ) as cur:
                sem = await cur.fetchone()
            if sem is not None:
                try:
                    meta = json.loads(sem["metadata_json"] or "{}")
                except Exception:
                    meta = {}
                meta["preferred_state"] = obs_state
                meta["user_edited"] = True
                new_ver = int(sem["version"] or 1) + 1
                await tx_conn.execute(
                    """
                    UPDATE semantic_memories
                    SET source = 'user_edited_habit',
                        provenance_source = 'manual_owner_api',
                        metadata_json = ?,
                        version = ?,
                        last_verified_at = ?,
                        updated_at = ?
                    WHERE mem_key = ?
                    """,
                    (json.dumps(meta, ensure_ascii=False), new_ver, now_ep, now_ep, ref_id),
                )

            await tx_conn.execute(
                """
                UPDATE habit_drift_events
                SET status = 'accepted',
                    resolution_by = ?,
                    resolution_reason = ?,
                    resolved_at = ?,
                    updated_at = ?
                WHERE drift_id = ?
                """,
                (resolved_by, reason, now_ep, now_ep, drift_id),
            )
            return "commit", {"status": "accepted", "drift_id": drift_id, "resolved": True, "new_state": obs_state}

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "resolve_failed", "resolved": False, "error_code": str(res.get("error_code") or res["outcome"])}
