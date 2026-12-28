"""Slice 2.6C Tests — End-to-End Memory Lifecycle, Governance & Soak Verification."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.habit_consolidation import HabitConsolidationEngine
from house_manager.engines.memory_context_adapter import build_memory_context
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.memory_retriever import RetrievalContext, SelectiveMemoryRetriever
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, require_active_tx, run_tx_retry
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_26c_full_lifecycle_governance_e2e_and_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # Seed baseline habit + confirmed lesson + an interrupted_unknown attempt
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO semantic_memories (
                    mem_key, category, subject, content, source, provenance_source,
                    metadata_json, version, active, updated_at
                ) VALUES (
                    'habit:climate.ac_master:evening', 'learned_habit', 'climate.ac_master', '26°C',
                    'behavioral_distill', 'behavioral_distill',
                    '{"preferred_state":"26°C","period":"evening","day_type":"weekday"}',
                    1, 1, 1777600000.0
                )
                """
            )
            await tx_conn.execute(
                """
                INSERT INTO reusable_lessons (
                    lesson_id, lesson_key, domain, entity_id, decision_type,
                    context_signature, lesson_text, status, confirmation_source,
                    created_at, last_confirmed_at, updated_at
                ) VALUES (
                    'les_e2e', 'lk_e2e', 'climate', 'climate.ac_master', 'adjust_temp',
                    'evening', '26C confirmed', 'confirmed', 'explicit_user_confirm',
                    1777600000.0, 1777600000.0, 1777600000.0
                )
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)

        # 1. Trusted behavioral ingestion across 5 independent days in 2026-05 (evening, weekday, summer_hot)
        # 2026-05-04 (Mon), 05 (Tue), 06 (Wed), 07 (Thu), 08 (Fri) at 21:30 Asia/Ho_Chi_Minh
        ingest_eng = BehavioralIngestEngine(
            mem._conn,
            mem._write_lock,
            owner_ha_user_ids=frozenset({"owner_ha_1"}),
        )
        for day_num in (4, 5, 6, 7, 8):
            dt_ev = datetime.datetime(2026, 5, day_num, 21, 30, 0, tzinfo=LOGICAL_DAY_TZ)
            res = await ingest_eng.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    from_state="26°C",
                    to_state="25°C",
                    ts=dt_ev.timestamp(),
                    channel="ha_ui",
                    ha_context_id=f"ctx_may_{day_num}",
                    ha_user_id="owner_ha_1",
                    season="summer_hot",
                )
            )
            assert res["status"] == "ingested"

        # 2. Rollup 2026-05
        now_june = datetime.datetime(2026, 6, 2, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
        rollup_eng = BehavioralRollupEngine(mem._conn, mem._write_lock)
        r_roll = await rollup_eng.rebuild_open_month_rollup("2026-05", now_ts=now_june)
        assert r_roll["status"] == "rolled_up"

        # 3. Seal 2026-05 and verify checksum + sealed-month protection
        r_seal = await rollup_eng.seal_month("2026-05", now_ts=now_june)
        assert r_seal["status"] == "sealed"
        async with mem._conn.execute(
            "SELECT status, rollup_checksum FROM behavioral_rollup_months WHERE year_month='2026-05'"
        ) as cur:
            m_row = await cur.fetchone()
        assert m_row[0] == "sealed" and len(str(m_row[1])) > 0

        # Attempting to ingest into sealed month 2026-05 must quarantine, not mutate daily observations
        dt_sealed = datetime.datetime(2026, 5, 11, 21, 30, 0, tzinfo=LOGICAL_DAY_TZ)
        r_q = await ingest_eng.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                from_state="25°C",
                to_state="24°C",
                ts=dt_sealed.timestamp(),
                channel="ha_ui",
                ha_context_id="ctx_may_11_sealed",
                ha_user_id="owner_ha_1",
                season="summer_hot",
            )
        )
        assert r_q["status"] == "quarantined" and r_q["quarantined"] is True

        # 4 & 5. Habit consolidation -> creates pending_owner_review drift event, leaves confirmed lesson intact
        cons_eng = HabitConsolidationEngine(mem._conn, mem._write_lock)
        r_cons = await cons_eng.run_consolidation(now_ts=now_june, trigger_source="manual")
        assert r_cons["status"] == "consolidated"
        assert r_cons["drift_reviews_opened"] >= 1

        async with mem._conn.execute(
            "SELECT drift_id, status, observed_state FROM habit_drift_events WHERE entity_id='climate.ac_master'"
        ) as cur:
            dr_row = await cur.fetchone()
        assert dr_row is not None and dr_row[1] == "pending_owner_review" and dr_row[2] == "25°C"
        drift_id = str(dr_row[0])

        # 6. Resolve drift via Governance Write API (Human Admin)
        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        owner_hdr = {"Authorization": "Bearer owner-tok"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            r_dr = await client.post(
                f"/memory/drift-events/{drift_id}/resolve",
                json={"action": "accept", "reason": "e2e_accept"},
                headers=owner_hdr,
            )
            assert r_dr.status_code == 200 and r_dr.json()["status"] == "accepted"

            # 7. Create conflicting owner assertion -> logs open conflict -> resolve as resolved_merged
            r_ast = await client.post(
                "/memory/assertions",
                json={
                    "assertion_key": "ac_master_e2e",
                    "assertion_kind": "durable_preference",
                    "desired_value": "24°C",
                    "entity_id": "climate.ac_master",
                    "period": "evening",
                    "reason": "e2e_override",
                },
                headers=owner_hdr,
            )
            assert r_ast.status_code == 201

            r_cnfs = await client.get("/memory/conflicts?status=open", headers=owner_hdr)
            assert r_cnfs.status_code == 200 and r_cnfs.json()["total"] == 1
            cid = r_cnfs.json()["items"][0]["conflict_id"]

            r_res_c = await client.post(
                f"/memory/conflicts/{cid}/resolve",
                json={"resolution": "resolved_merged", "merged_value": "24.5°C", "resolution_note": "e2e_merge"},
                headers=owner_hdr,
            )
            assert r_res_c.status_code == 200 and r_res_c.json()["merged_value"] == "24.5°C"

        # 8 & 9. Retrieve via build_memory_context & SelectiveMemoryRetriever
        mc = await build_memory_context(
            mem._conn,
            entity_id="climate.ac_master",
            domain="climate",
            period="evening",
            day_type="weekday",
            season="summer_hot",
            now_ts=now_june,
        )
        assert len(mc["active_owner_assertions"]) >= 1
        assert mc["active_owner_assertions"][0]["value"] == "24°C"
        assert len(mc["verified_habits_and_lessons"]) >= 2
        assert mc["open_conflicts"] == []

        ret = SelectiveMemoryRetriever(mem._conn)
        ret_items = await ret.retrieve(
            RetrievalContext(entity_id="climate.ac_master", domain="climate", now_ts=now_june)
        )
        assert ret_items[0]["provenance_tier"] == 1

        # Confirmed lesson must remain untouched
        async with mem._conn.execute("SELECT status FROM reusable_lessons WHERE lesson_id='les_e2e'") as cur:
            assert (await cur.fetchone())[0] == "confirmed"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_26c_lifecycle_manager_soak_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        t0 = datetime.datetime(2026, 6, 1, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
        ml = MemoryLifecycleManager(
            mem,
            enabled=True,
            startup_delay_sec=60.0,
            rollup_interval_sec=6 * 3600.0,
            daily_interval_sec=24 * 3600.0,
            started_at_ts=t0,
        )

        # 1. Startup delay respected
        r_del = await ml.tick(now_ts=t0 + 10.0)
        assert r_del["status"] == "startup_delay"

        # 2. Soak: 10 ticks advancing by 6h each (covers repeated rollup + multiple daily cycles)
        for step in range(1, 11):
            ts_step = t0 + 120.0 + step * (6 * 3600.0)
            res = await ml.tick(now_ts=ts_step)
            assert res["status"] == "ok"
            assert ml.get_runtime_status()["last_tick_status"] == "success"

        # 3. Partial failure on purge -> partial_failed -> next tick retries & recovers
        ts_fail = t0 + 120.0 + 15 * (6 * 3600.0)
        with patch.object(BehavioralRollupEngine, "purge_expired_months", side_effect=RuntimeError("soak_purge_err")):
            r_pf = await ml.tick(now_ts=ts_fail)
        assert r_pf["status"] == "partial_failed"
        assert ml.get_runtime_status()["last_tick_status"] == "partial_failed"

        r_rec = await ml.tick(now_ts=ts_fail + 60.0)
        assert r_rec["status"] == "ok"
        assert ml.get_runtime_status()["last_tick_status"] == "success"

        # 4. Single-flight lock under concurrent ticks
        gate = asyncio.Event()
        orig_rebuild = BehavioralRollupEngine.rebuild_open_month_rollup

        async def _slow_rebuild(self_eng: Any, ym: str, *, now_ts: Any) -> dict[str, Any]:
            await gate.wait()
            return await orig_rebuild(self_eng, ym, now_ts=now_ts)

        ts_conc = ts_fail + 10 * 3600.0
        with patch.object(BehavioralRollupEngine, "rebuild_open_month_rollup", new=_slow_rebuild):
            t_a = asyncio.create_task(ml.tick(now_ts=ts_conc))
            await asyncio.sleep(0.05)
            r_b = await ml.tick(now_ts=ts_conc + 1.0)
            assert r_b["status"] == "skipped_locked"
            gate.set()
            r_a = await t_a
            assert r_a["status"] == "ok"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
