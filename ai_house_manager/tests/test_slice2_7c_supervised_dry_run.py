"""Slice 2.7C Tests — Supervised Lifecycle Dry Run, Restart Recovery, Queue Overflow & Backup/Restore."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.memory_context_adapter import build_memory_context
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, require_active_tx, run_tx_retry
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor, _mk_state


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.asyncio
async def test_27c_supervised_dry_run_restart_partial_failure_and_backup_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    db_path = Path(str(mem._db_path))
    backup_path = tmp_path / "dryrun_backup.db"
    try:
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
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)

        # 1. Ingest 4 days in 2026-05
        ingest_eng = BehavioralIngestEngine(
            mem._conn, mem._write_lock, owner_ha_user_ids=frozenset({"owner_ha_1"})
        )
        for day_num in (4, 5, 6, 7):
            dt_ev = datetime.datetime(2026, 5, day_num, 21, 30, 0, tzinfo=LOGICAL_DAY_TZ)
            r_in = await ingest_eng.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    from_state="26°C",
                    to_state="25°C",
                    ts=dt_ev.timestamp(),
                    channel="ha_ui",
                    ha_context_id=f"ctx_27c_{day_num}",
                    ha_user_id="owner_ha_1",
                    season="summer_hot",
                )
            )
            assert r_in["status"] == "ingested"

        # 2. Lifecycle tick 1 with partial failure on purge -> lifecycle_daily NOT recorded
        t0 = datetime.datetime(2026, 6, 2, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
        ml1 = MemoryLifecycleManager(mem, enabled=True, startup_delay_sec=0.0, started_at_ts=t0)
        with patch.object(BehavioralRollupEngine, "purge_expired_months", side_effect=RuntimeError("dryrun_purge_err")):
            r_fail = await ml1.tick(now_ts=t0 + 10.0)
        assert r_fail["status"] == "partial_failed"

        # 3. Simulated process restart: new MemoryLifecycleManager on same DB resumes & completes daily
        ml2 = MemoryLifecycleManager(mem, enabled=True, startup_delay_sec=0.0, started_at_ts=t0 + 20.0)
        r_ok = await ml2.tick(now_ts=t0 + 30.0)
        assert r_ok["status"] == "ok"
        assert ml2.get_runtime_status()["last_tick_status"] == "success"

        # 4. Governance accept drift via API + retrieval
        async with mem._conn.execute(
            "SELECT drift_id FROM habit_drift_events WHERE entity_id='climate.ac_master' AND status='pending_owner_review'"
        ) as cur:
            row_dr = await cur.fetchone()
        assert row_dr is not None
        drift_id = str(row_dr[0])

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            r_acc = await client.post(
                f"/memory/drift-events/{drift_id}/resolve",
                json={"action": "accept", "reason": "dryrun_accept"},
                headers={"Authorization": "Bearer owner-tok"},
            )
            assert r_acc.status_code == 200 and r_acc.json()["status"] == "accepted"

        mc = await build_memory_context(
            mem._conn, entity_id="climate.ac_master", domain="climate", period="evening", now_ts=t0 + 40.0
        )
        assert len(mc["verified_habits_and_lessons"]) >= 1
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()

    # 5. Isolated Backup & Restore verification
    shutil.copy2(db_path, backup_path)
    backup_hash = _sha256(backup_path)
    db_path.write_bytes(b"corrupted-placeholder")
    assert _sha256(db_path) != backup_hash
    shutil.copy2(backup_path, db_path)
    assert _sha256(db_path) == backup_hash

    mem_restored = MemoryEngine(db_path=str(db_path))
    await mem_restored.initialize()
    try:
        mc_restored = await build_memory_context(
            mem_restored._conn, entity_id="climate.ac_master", domain="climate", period="evening"
        )
        assert len(mc_restored["verified_habits_and_lessons"]) >= 1
    finally:
        await mem_restored.close()


@pytest.mark.asyncio
async def test_27c_queue_overflow_drop_accounting_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.config.settings["provenance"] = {"owner_ha_user_ids": ["owner_ha_1"]}
        # Prevent worker auto-spawn to deterministically saturate maxsize=128 queue
        sup._behavioral_ingest_worker_task = asyncio.create_task(asyncio.sleep(10.0))

        for i in range(133):
            sup._enqueue_behavioral_ingest(
                entity_id="light.living",
                prev_obj=_mk_state("light.living", "off", ctx_id=f"c_{i}"),
                state_obj=_mk_state("light.living", "on", ctx_id=f"c_{i}", user_id="owner_ha_1"),
                src_cls=type("S", (), {"source": "user_manual_confirmed"})(),
                ctx_meta={"user_id": "owner_ha_1", "parent_id": None, "id": f"c_{i}"},
                strictly_in_flight=False,
            )

        assert sup._behavioral_ingest_queue.qsize() == 128
        assert sup._behavioral_ingest_dropped == 5

        # Cancel dummy worker & verify clean shutdown
        sup._behavioral_ingest_worker_task.cancel()
        await asyncio.gather(sup._behavioral_ingest_worker_task, return_exceptions=True)
        sup._behavioral_ingest_worker_task = None
        while not sup._behavioral_ingest_queue.empty():
            sup._behavioral_ingest_queue.get_nowait()
            sup._behavioral_ingest_queue.task_done()
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
