"""Slice 2.2B — 0-LLM Seasonal Rollup, Checksum Verification, Month Seal & Atomic Retention Purge."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

import aiosqlite

from house_manager.engines.sqlite_conn import (
    SEASONAL_RETENTION_MONTHS,
    compute_cutoff_ym_py,
    require_active_tx,
    run_tx_retry,
    validate_and_normalize_ts,
)
from house_manager.engines.stage2_schema import (
    CURRENT_CANONICALIZER_VERSION,
    CURRENT_ROLLUP_SCHEMA_VERSION,
    compute_month_rollup_checksum,
    compute_source_daily_checksum,
    verify_checksum_digest,
)

QUARANTINE_RETENTION_DAYS: int = 90
_YM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class RollupSealError(RuntimeError):
    """Raised when sealing a month violates preconditions or checksum verification."""


class RollupPurgeError(RuntimeError):
    """Raised when purge retention rules or atomicity preconditions are violated."""


def _validate_year_month(year_month: str) -> str:
    ym = (year_month or "").strip()
    if not _YM_RE.match(ym):
        raise ValueError(f"invalid_year_month:{year_month!r}")
    return ym


def _key_hash(*parts: str) -> str:
    raw = "|".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


async def _rebuild_seasonal_tables_in_tx(
    tx_conn: aiosqlite.Connection,
    year_month: str,
    now_ep: float,
) -> tuple[int, int]:
    """Recompute seasonal context_stats and state_aggregates for an open month inside active tx."""
    require_active_tx(tx_conn)
    async with tx_conn.execute(
        """
        SELECT daily_obs_id, entity_id, domain, period, day_type, season, logical_day,
               provenance_source, session_final_state, raw_event_count, day_category, independent_day_vote
        FROM behavioral_daily_observations
        WHERE substr(logical_day, 1, 7) = ?
        ORDER BY logical_day ASC, daily_obs_id ASC
        """,
        (year_month,),
    ) as cur:
        daily_rows = [dict(r) for r in await cur.fetchall()]

    ctx_groups: dict[tuple[str, ...], dict[str, Any]] = {}
    agg_groups: dict[tuple[str, ...], dict[str, Any]] = {}
    total_clean_votes = 0

    for row in daily_rows:
        eid = str(row["entity_id"])
        dom = str(row["domain"])
        per = str(row["period"])
        dt = str(row["day_type"])
        sea = str(row["season"])
        prov = str(row["provenance_source"])
        ld = str(row["logical_day"])
        cat = str(row["day_category"])
        vote = int(row["independent_day_vote"])

        ckey = (eid, dom, per, dt, sea, prov)
        cg = ctx_groups.setdefault(
            ckey,
            {
                "total_observed_days": 0,
                "confounded_days": 0,
                "unknown_confounder_days": 0,
                "invalid_season_days": 0,
                "unstable_days": 0,
                "unsettled_days": 0,
                "total_clean_vote_days": 0,
                "total_active_days": 0,
                "first_logical_day": ld,
                "last_logical_day": ld,
            },
        )
        cg["total_observed_days"] += 1
        if cat == "confounded":
            cg["confounded_days"] += 1
        elif cat == "unknown_confounder":
            cg["unknown_confounder_days"] += 1
        elif cat == "invalid_season":
            cg["invalid_season_days"] += 1
        elif cat == "unstable":
            cg["unstable_days"] += 1
            cg["total_active_days"] += 1
        elif cat == "unsettled":
            cg["unsettled_days"] += 1
        elif cat == "clean_vote":
            cg["total_clean_vote_days"] += 1
            cg["total_active_days"] += 1
        cg["first_logical_day"] = min(cg["first_logical_day"], ld)
        cg["last_logical_day"] = max(cg["last_logical_day"], ld)

        if cat == "clean_vote" and vote == 1 and per in ("daytime", "evening"):
            total_clean_votes += 1
            st_val = str(row["session_final_state"] or "").strip()
            if st_val:
                akey = (eid, dom, per, dt, sea, st_val, prov)
                ag = agg_groups.setdefault(
                    akey,
                    {
                        "independent_days_count": 0,
                        "raw_events_count": 0,
                        "first_logical_day": ld,
                        "last_logical_day": ld,
                    },
                )
                ag["independent_days_count"] += 1
                ag["raw_events_count"] += int(row["raw_event_count"] or 0)
                ag["first_logical_day"] = min(ag["first_logical_day"], ld)
                ag["last_logical_day"] = max(ag["last_logical_day"], ld)

    await tx_conn.execute("DELETE FROM behavioral_seasonal_aggregates WHERE year_month = ?", (year_month,))
    await tx_conn.execute("DELETE FROM behavioral_seasonal_context_stats WHERE year_month = ?", (year_month,))

    for (eid, dom, per, dt, sea, prov), cg in ctx_groups.items():
        ctx_agg_key = f"ctx_{_key_hash(eid, dom, per, dt, sea, year_month, prov)}"
        await tx_conn.execute(
            """
            INSERT INTO behavioral_seasonal_context_stats (
                ctx_agg_key, entity_id, domain, period, day_type, season, year_month, provenance_source,
                total_observed_days, confounded_days, unknown_confounder_days, invalid_season_days,
                unstable_days, unsettled_days, total_clean_vote_days, total_active_days,
                first_logical_day, last_logical_day, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ctx_agg_key,
                eid,
                dom,
                per,
                dt,
                sea,
                year_month,
                prov,
                cg["total_observed_days"],
                cg["confounded_days"],
                cg["unknown_confounder_days"],
                cg["invalid_season_days"],
                cg["unstable_days"],
                cg["unsettled_days"],
                cg["total_clean_vote_days"],
                cg["total_active_days"],
                cg["first_logical_day"],
                cg["last_logical_day"],
                now_ep,
            ),
        )

    for (eid, dom, per, dt, sea, st_val, prov), ag in agg_groups.items():
        agg_key = f"agg_{_key_hash(eid, dom, per, dt, sea, year_month, st_val, prov)}"
        await tx_conn.execute(
            """
            INSERT INTO behavioral_seasonal_aggregates (
                agg_key, entity_id, domain, period, day_type, season, year_month, state_value,
                provenance_source, independent_days_count, raw_events_count,
                first_logical_day, last_logical_day, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                agg_key,
                eid,
                dom,
                per,
                dt,
                sea,
                year_month,
                st_val,
                prov,
                ag["independent_days_count"],
                ag["raw_events_count"],
                ag["first_logical_day"],
                ag["last_logical_day"],
                now_ep,
            ),
        )

    return len(daily_rows), total_clean_votes


class BehavioralRollupEngine:
    """0-LLM Seasonal Rollup, Seal & Atomic Retention Purge Engine (Slice 2.2B)."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        *,
        schema_version: str = CURRENT_ROLLUP_SCHEMA_VERSION,
        canonicalizer_version: str = CURRENT_CANONICALIZER_VERSION,
    ) -> None:
        self._conn = conn
        self._lock = lock
        self._schema_version = schema_version
        self._canonicalizer_version = canonicalizer_version

    async def rebuild_open_month_rollup(self, year_month: str, *, now_ts: Any) -> dict[str, Any]:
        """Recompute seasonal rollups and checksums for an open month inside an atomic transaction."""
        ym = _validate_year_month(year_month)
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                "SELECT status FROM behavioral_rollup_months WHERE year_month = ?",
                (ym,),
            ) as cur:
                wm = await cur.fetchone()
            if wm is not None and str(wm["status"]) == "sealed":
                return "rollback", {"status": "sealed_immutable", "year_month": ym}

            daily_count, clean_votes = await _rebuild_seasonal_tables_in_tx(tx_conn, ym, now_ep)
            src_cs = await compute_source_daily_checksum(tx_conn, ym)
            rol_cs = await compute_month_rollup_checksum(
                tx_conn,
                ym,
                schema_ver=self._schema_version,
                canon_ver=self._canonicalizer_version,
            )

            await tx_conn.execute(
                """
                INSERT INTO behavioral_rollup_months (
                    year_month, status, dirty, dirty_reason, dirty_since_at,
                    schema_version, canonicalizer_version,
                    source_daily_row_count, total_clean_votes_verified,
                    source_daily_checksum, rollup_checksum, last_rollup_at, sealed_at
                ) VALUES (?, 'open', 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(year_month) DO UPDATE SET
                    dirty = 0,
                    dirty_reason = NULL,
                    dirty_since_at = NULL,
                    schema_version = excluded.schema_version,
                    canonicalizer_version = excluded.canonicalizer_version,
                    source_daily_row_count = excluded.source_daily_row_count,
                    total_clean_votes_verified = excluded.total_clean_votes_verified,
                    source_daily_checksum = excluded.source_daily_checksum,
                    rollup_checksum = excluded.rollup_checksum,
                    last_rollup_at = excluded.last_rollup_at
                """,
                (
                    ym,
                    self._schema_version,
                    self._canonicalizer_version,
                    daily_count,
                    clean_votes,
                    src_cs,
                    rol_cs,
                    now_ep,
                ),
            )
            return "commit", {
                "status": "rolled_up",
                "year_month": ym,
                "source_daily_row_count": daily_count,
                "total_clean_votes_verified": clean_votes,
                "source_daily_checksum": src_cs,
                "rollup_checksum": rol_cs,
            }

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        if res["outcome"] == "rolled_back":
            return dict(res.get("payload") or {"status": "rolled_back", "year_month": ym})
        return {"status": "rollup_failed", "year_month": ym, "error_code": str(res.get("error_code") or res["outcome"])}

    async def seal_month(
        self,
        year_month: str,
        *,
        now_ts: Any,
        expected_source_checksum: str | None = None,
    ) -> dict[str, Any]:
        """Atomically verify checksums, prune raw daily/transition/audit rows, and seal the month."""
        ym = _validate_year_month(year_month)
        now_ep, dt_vn = validate_and_normalize_ts(now_ts, label="now_ts")
        cur_ld, _ = compute_cutoff_ym_py(now_ep, retention_months=0)
        cur_ym = cur_ld[:7]
        if ym >= cur_ym:
            raise RollupSealError(f"cannot_seal_current_or_future_month:{ym}>={cur_ym}")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                "SELECT status, source_daily_checksum, rollup_checksum FROM behavioral_rollup_months WHERE year_month = ?",
                (ym,),
            ) as cur:
                wm = await cur.fetchone()
            if wm is not None and str(wm["status"]) == "sealed":
                return "commit", {
                    "status": "already_sealed",
                    "year_month": ym,
                    "source_daily_checksum": str(wm["source_daily_checksum"]),
                    "rollup_checksum": str(wm["rollup_checksum"]),
                }

            async with tx_conn.execute(
                """
                SELECT COUNT(*) FROM behavioral_chain_mismatch_audit a
                JOIN behavioral_daily_observations d ON d.daily_obs_id = a.daily_obs_id
                WHERE substr(d.logical_day, 1, 7) = ? AND a.still_active = 1
                """,
                (ym,),
            ) as cur:
                active_mm = int((await cur.fetchone())[0])
            if active_mm > 0:
                raise RollupSealError(f"active_chain_mismatch_blocks_seal:{ym}:count={active_mm}")

            daily_count, clean_votes = await _rebuild_seasonal_tables_in_tx(tx_conn, ym, now_ep)
            src_cs = await compute_source_daily_checksum(tx_conn, ym)
            if expected_source_checksum is not None and not verify_checksum_digest(expected_source_checksum, src_cs):
                raise RollupSealError(f"source_checksum_mismatch_before_seal:{ym}")

            rol_cs = await compute_month_rollup_checksum(
                tx_conn,
                ym,
                schema_ver=self._schema_version,
                canon_ver=self._canonicalizer_version,
            )

            await tx_conn.execute(
                """
                INSERT INTO behavioral_rollup_months (
                    year_month, status, dirty, dirty_reason, dirty_since_at,
                    schema_version, canonicalizer_version,
                    source_daily_row_count, total_clean_votes_verified,
                    source_daily_checksum, rollup_checksum, last_rollup_at, sealed_at
                ) VALUES (?, 'open', 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(year_month) DO UPDATE SET
                    dirty = 0,
                    dirty_reason = NULL,
                    dirty_since_at = NULL,
                    schema_version = excluded.schema_version,
                    canonicalizer_version = excluded.canonicalizer_version,
                    source_daily_row_count = excluded.source_daily_row_count,
                    total_clean_votes_verified = excluded.total_clean_votes_verified,
                    source_daily_checksum = excluded.source_daily_checksum,
                    rollup_checksum = excluded.rollup_checksum,
                    last_rollup_at = excluded.last_rollup_at
                """,
                (
                    ym,
                    self._schema_version,
                    self._canonicalizer_version,
                    daily_count,
                    clean_votes,
                    src_cs,
                    rol_cs,
                    now_ep,
                ),
            )

            # Prune raw daily/transitions/audit for this month before flipping status to 'sealed'
            await tx_conn.execute("DELETE FROM behavioral_daily_observations WHERE substr(logical_day, 1, 7) = ?", (ym,))
            await tx_conn.execute(
                """
                UPDATE behavioral_rollup_months
                SET status = 'sealed', sealed_at = ?
                WHERE year_month = ?
                """,
                (now_ep, ym),
            )
            return "commit", {
                "status": "sealed",
                "year_month": ym,
                "source_daily_row_count": daily_count,
                "total_clean_votes_verified": clean_votes,
                "source_daily_checksum": src_cs,
                "rollup_checksum": rol_cs,
            }

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "seal_failed", "year_month": ym, "error_code": str(res.get("error_code") or res["outcome"])}

    async def purge_expired_months(
        self,
        *,
        now_ts: Any,
        retention_months: int = SEASONAL_RETENTION_MONTHS,
    ) -> dict[str, Any]:
        """Atomically purge all sealed months strictly older than the 16-month cutoff (children before parent)."""
        if int(retention_months) < 1:
            raise RollupPurgeError("retention_months_must_be_positive")
        _, cutoff_ym = compute_cutoff_ym_py(now_ts, retention_months=int(retention_months))

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                """
                SELECT year_month FROM behavioral_rollup_months
                WHERE status = 'sealed' AND year_month < ?
                ORDER BY year_month ASC
                """,
                (cutoff_ym,),
            ) as cur:
                expired_months = [str(r["year_month"]) for r in await cur.fetchall()]

            purged: list[str] = []
            for ym in expired_months:
                await tx_conn.execute("DELETE FROM behavioral_seasonal_aggregates WHERE year_month = ?", (ym,))
                await tx_conn.execute("DELETE FROM behavioral_seasonal_context_stats WHERE year_month = ?", (ym,))
                await tx_conn.execute("DELETE FROM behavioral_daily_observations WHERE substr(logical_day, 1, 7) = ?", (ym,))
                await tx_conn.execute("DELETE FROM behavioral_rollup_months WHERE year_month = ?", (ym,))
                purged.append(ym)

            return "commit", {
                "status": "purged",
                "cutoff_ym": cutoff_ym,
                "purged_months": purged,
                "purged_count": len(purged),
            }

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "purge_failed", "cutoff_ym": cutoff_ym, "error_code": str(res.get("error_code") or res["outcome"])}

    async def purge_expired_quarantine(
        self,
        *,
        now_ts: Any,
        retention_days: int = QUARANTINE_RETENTION_DAYS,
    ) -> dict[str, Any]:
        """Atomically purge sealed-quarantine rows older than 90 days."""
        if int(retention_days) < 1:
            raise RollupPurgeError("retention_days_must_be_positive")
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")
        cutoff_ep = now_ep - float(retention_days) * 86400.0

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            cur = await tx_conn.execute(
                "DELETE FROM behavioral_sealed_quarantine WHERE recorded_at < ?",
                (cutoff_ep,),
            )
            return "commit", {"status": "quarantine_purged", "deleted_count": int(cur.rowcount or 0)}

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "quarantine_purge_failed", "error_code": str(res.get("error_code") or res["outcome"])}
