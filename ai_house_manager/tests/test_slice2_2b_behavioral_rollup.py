"""Slice 2.2B regression suite: seasonal rollup, checksum verification, month seal & atomic retention purge."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
from pathlib import Path

import pytest

from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import (
    BehavioralRollupEngine,
    RollupSealError,
)
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ


@pytest.mark.asyncio
async def test_22b_open_rollup_seal_preconditions_and_idempotency(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "rollup22b.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        ingest = BehavioralIngestEngine(conn, lock)
        rollup = BehavioralRollupEngine(conn, lock)

        # Seed 2 clean days ('26.0') and 1 confounded day ('24.0') in 2026-06
        for day, state, conf in ((10, "26.0", "false"), (11, "26.0", "false"), (12, "24.0", "true")):
            ts = datetime.datetime(2026, 6, day, 22, 0, 0, tzinfo=VN_TZ).timestamp()
            await ingest.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    ts=ts,
                    from_state="off",
                    to_state=state,
                    channel="ha_physical",
                    actor_id="wall_switch",
                    ha_context_id=f"c_{day}",
                    season="summer_hot",
                    confounder_status=conf,
                )
            )

        now_june = datetime.datetime(2026, 6, 20, 12, 0, 0, tzinfo=VN_TZ).timestamp()
        r_up = await rollup.rebuild_open_month_rollup("2026-06", now_ts=now_june)
        assert r_up["status"] == "rolled_up"
        assert r_up["source_daily_row_count"] == 3
        assert r_up["total_clean_votes_verified"] == 2

        # Verify seasonal aggregates only count clean_vote days (2 days for '26.0', 0 for confounded '24.0')
        async with conn.execute(
            "SELECT state_value, independent_days_count FROM behavioral_seasonal_aggregates WHERE year_month = '2026-06'"
        ) as cur:
            aggs = [(r[0], int(r[1])) for r in await cur.fetchall()]
        assert aggs == [("26.0", 2)]

        # Cannot seal current month (2026-06 when now is 2026-06-20)
        with pytest.raises(RollupSealError):
            await rollup.seal_month("2026-06", now_ts=now_june)

        # In 2026-07, checksum mismatch aborts seal and preserves raw rows
        now_july = datetime.datetime(2026, 7, 2, 10, 0, 0, tzinfo=VN_TZ).timestamp()
        with pytest.raises(RollupSealError):
            await rollup.seal_month("2026-06", now_ts=now_july, expected_source_checksum="bad_checksum")
        async with conn.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 3

        # Valid seal succeeds, prunes raw rows, and is idempotent
        r_seal = await rollup.seal_month("2026-06", now_ts=now_july)
        assert r_seal["status"] == "sealed"
        async with conn.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 0
        r_seal_2 = await rollup.seal_month("2026-06", now_ts=now_july)
        assert r_seal_2["status"] == "already_sealed"

        # Rebuild on sealed month is rejected cleanly
        r_immut = await rollup.rebuild_open_month_rollup("2026-06", now_ts=now_july)
        assert r_immut["status"] == "sealed_immutable"
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22b_seal_blocked_by_active_mismatch_audit(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "seal_mm.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        ingest = BehavioralIngestEngine(conn, lock)
        rollup = BehavioralRollupEngine(conn, lock)

        t1 = datetime.datetime(2026, 5, 10, 21, 0, 0, tzinfo=VN_TZ).timestamp()
        t2 = datetime.datetime(2026, 5, 10, 21, 10, 0, tzinfo=VN_TZ).timestamp()
        await ingest.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=t1,
                from_state="off",
                to_state="cool",
                channel="ha_physical",
                actor_id="wall_switch",
                ha_context_id="m1",
                season="summer_hot",
            )
        )
        await ingest.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=t2,
                from_state="heat",
                to_state="26.0",
                channel="ha_physical",
                actor_id="wall_switch",
                ha_context_id="m2",
                season="summer_hot",
            )
        )

        now_june = datetime.datetime(2026, 6, 5, 10, 0, 0, tzinfo=VN_TZ).timestamp()
        with pytest.raises(RollupSealError):
            await rollup.seal_month("2026-05", now_ts=now_june)
        # Raw rows preserved after failed seal
        async with conn.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 1
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22b_purge_retention_atomicity_and_quarantine_90d(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "purge22b.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        ingest = BehavioralIngestEngine(conn, lock)
        rollup = BehavioralRollupEngine(conn, lock)

        # Seed and seal 2024-01 & 2025-01 (expired at 2026-06: cutoff=2025-02), and 2025-02 & 2025-05 (in retention)
        for yr, mo in ((2024, 1), (2025, 1), (2025, 2), (2025, 5)):
            ts = datetime.datetime(yr, mo, 15, 22, 0, 0, tzinfo=VN_TZ).timestamp()
            await ingest.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    ts=ts,
                    from_state="off",
                    to_state="26.0",
                    channel="ha_physical",
                    actor_id="wall_switch",
                    ha_context_id=f"p_{yr}_{mo}",
                    season="summer_hot",
                )
            )
            seal_ts = datetime.datetime(yr, mo + 1, 5, 10, 0, 0, tzinfo=VN_TZ).timestamp()
            assert (await rollup.seal_month(f"{yr:04d}-{mo:02d}", now_ts=seal_ts))["status"] == "sealed"

        now_2026_06 = datetime.datetime(2026, 6, 10, 12, 0, 0, tzinfo=VN_TZ).timestamp()

        # Simulate mid-purge failure at step 2 (DELETE context_stats) -> step 1 (aggregates) MUST rollback!
        await conn.execute(
            """
            CREATE TRIGGER _test_fail_ctx_del BEFORE DELETE ON behavioral_seasonal_context_stats
            BEGIN SELECT RAISE(ABORT, 'simulated_step2_purge_failure'); END;
            """
        )
        await conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await rollup.purge_expired_months(now_ts=now_2026_06)
        await conn.execute("DROP TRIGGER _test_fail_ctx_del")
        await conn.commit()
        async with conn.execute("SELECT COUNT(*) FROM behavioral_seasonal_aggregates WHERE year_month = '2024-01'") as cur:
            assert int((await cur.fetchone())[0]) == 1

        # Simulate mid-purge failure at step 4 (DELETE watermark) -> entire purge MUST rollback atomically!
        await conn.execute(
            """
            CREATE TRIGGER _test_fail_wm_del BEFORE DELETE ON behavioral_rollup_months
            BEGIN SELECT RAISE(ABORT, 'simulated_mid_purge_failure'); END;
            """
        )
        await conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await rollup.purge_expired_months(now_ts=now_2026_06)
        await conn.execute("DROP TRIGGER _test_fail_wm_del")
        await conn.commit()

        # Seasonal aggregates for 2024-01 MUST still exist after rollback (no partial purge!)
        async with conn.execute("SELECT COUNT(*) FROM behavioral_seasonal_aggregates WHERE year_month = '2024-01'") as cur:
            assert int((await cur.fetchone())[0]) == 1

        # Real purge removes ONLY 2024-01 & 2025-01 (< cutoff 2025-02), keeping 2025-02 & 2025-05 intact with 0 orphans
        res_p = await rollup.purge_expired_months(now_ts=now_2026_06)
        assert res_p["status"] == "purged"
        assert res_p["cutoff_ym"] == "2025-02"
        assert res_p["purged_months"] == ["2024-01", "2025-01"]

        for tbl in ("behavioral_rollup_months", "behavioral_seasonal_context_stats", "behavioral_seasonal_aggregates"):
            async with conn.execute(f"SELECT year_month FROM {tbl} ORDER BY year_month ASC") as cur:
                yms = [r[0] for r in await cur.fetchall()]
            assert yms == ["2025-02", "2025-05"]

        for raw_tbl in ("behavioral_daily_observations", "behavioral_session_transitions", "behavioral_chain_mismatch_audit"):
            async with conn.execute(f"SELECT COUNT(*) FROM {raw_tbl}") as cur:
                assert int((await cur.fetchone())[0]) == 0

        # Quarantine 90-day purge keeps rows at <= 90d boundary and deletes > 90d rows
        await conn.execute(
            """
            INSERT INTO behavioral_sealed_quarantine (
                quarantine_id, dedup_event_key, entity_id, domain, derived_logical_day, year_month,
                event_ts, provenance_source, reason, recorded_at
            ) VALUES
                ('q_old', 'k_old', 'climate.a', 'climate', '2024-01-01', '2024-01', 1704067200.0, 'user_manual_confirmed', 'rejected_sealed_month', ?),
                ('q_edge', 'k_edge', 'climate.a', 'climate', '2026-03-12', '2026-03', 1773273600.0, 'user_manual_confirmed', 'rejected_sealed_month', ?),
                ('q_new', 'k_new', 'climate.a', 'climate', '2026-06-01', '2026-06', 1780272000.0, 'user_manual_confirmed', 'rejected_sealed_month', ?)
            """,
            (now_2026_06 - 90 * 86400.0 - 1.0, now_2026_06 - 90 * 86400.0, now_2026_06 - 10 * 86400.0),
        )
        await conn.commit()
        q_res = await rollup.purge_expired_quarantine(now_ts=now_2026_06)
        assert q_res["deleted_count"] == 1
        async with conn.execute("SELECT quarantine_id FROM behavioral_sealed_quarantine ORDER BY quarantine_id ASC") as cur:
            assert [r[0] for r in await cur.fetchall()] == ["q_edge", "q_new"]
    finally:
        await mem.close()
