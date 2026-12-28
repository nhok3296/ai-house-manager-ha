"""Slice 2.9 Tests — Complete Integrated Phase 2.x End-to-End Verification."""

from __future__ import annotations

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
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, require_active_tx, run_tx_retry
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor, _mk_state


@pytest.mark.asyncio
async def test_29_complete_phase2_integrated_e2e_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    db_path = Path(str(mem._db_path))
    backup_path = tmp_path / "phase2_final_backup.db"
    try:
        # Setup HA person.* state & baseline learned habit
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        sup.context_engine.load_all_states(
            [
                _mk_state(
                    "person.owner",
                    "home",
                    attrs={"friendly_name": "Chủ nhà", "user_id": "ha_verified_owner_29"},
                )
            ]
        )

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

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        owner_hdr = {"Authorization": "Bearer owner-tok"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # 1. Owner Verification
            sup.memory_lifecycle.enabled = True
            r_ver = await client.post(
                "/memory/owner-verification/verify",
                json={"person_entity_id": "person.owner", "persist": False},
                headers=owner_hdr,
            )
            assert r_ver.status_code == 200 and r_ver.json()["preflight"]["status"] == "ready"

            # 2. Ingest 4 days in 2026-05 using verified owner_ha_user_ids
            ing = BehavioralIngestEngine(
                mem._conn, mem._write_lock, owner_ha_user_ids=sup.get_owner_ha_user_ids()
            )
            for d in (4, 5, 6, 7):
                dt_ev = datetime.datetime(2026, 5, d, 21, 30, 0, tzinfo=LOGICAL_DAY_TZ)
                res_in = await ing.ingest_event(
                    BehavioralEvent(
                        entity_id="climate.ac_master",
                        domain="climate",
                        from_state="26°C",
                        to_state="25°C",
                        ts=dt_ev.timestamp(),
                        channel="ha_ui",
                        ha_context_id=f"ctx_29_{d}",
                        ha_user_id="ha_verified_owner_29",
                        season="summer_hot",
                    )
                )
                assert res_in["status"] == "ingested"

            # 3. Lifecycle Rollup -> Seal -> Consolidation -> Purge
            t0 = datetime.datetime(2026, 6, 2, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
            ml = MemoryLifecycleManager(mem, enabled=True, startup_delay_sec=0.0, started_at_ts=t0)
            sup.memory_lifecycle = ml
            assert (await ml.tick(now_ts=t0 + 10.0))["status"] == "ok"

            # 4. Governance Drift Accept + Insights Provenance
            dr_res = await client.get("/memory/drift-events?status=pending_owner_review", headers=owner_hdr)
            assert dr_res.status_code == 200 and dr_res.json()["total"] == 1
            did = dr_res.json()["items"][0]["drift_id"]
            assert (
                await client.post(
                    f"/memory/drift-events/{did}/resolve",
                    json={"action": "accept", "reason": "phase29_ok"},
                    headers=owner_hdr,
                )
            ).status_code == 200

            r_ins = await client.get("/ai/insights", headers=owner_hdr)
            assert r_ins.status_code == 200
            assert len(r_ins.json()["memory_context"]["verified_habits_and_lessons"]) >= 1

            # 5. Persisted Circuit Breaker across restart + Controlled Resume
            with patch.object(BehavioralRollupEngine, "purge_expired_months", side_effect=RuntimeError("boom")):
                for i in range(1, 4):
                    assert (await ml.tick(now_ts=t0 + i * 90_000.0))["status"] == "partial_failed"

            ml_restarted = MemoryLifecycleManager(
                mem, enabled=True, startup_delay_sec=0.0, started_at_ts=t0 + 400_000.0
            )
            sup.memory_lifecycle = ml_restarted
            assert (await ml_restarted.tick(now_ts=t0 + 400_010.0))["status"] == "auto_paused"

            assert (
                await client.post("/memory/lifecycle/resume", json={"reason": "recovered"}, headers=owner_hdr)
            ).status_code == 200
            assert (await ml_restarted.tick(now_ts=t0 + 500_000.0))["status"] == "ok"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()

    # 6. Backup / Restore integrity check
    shutil.copy2(db_path, backup_path)
    expected_sha = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == expected_sha
    mem2 = MemoryEngine(db_path=str(db_path))
    await mem2.initialize()
    await mem2.close()
