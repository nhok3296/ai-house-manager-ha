"""Slice 2.4B regression suite: MemoryLifecycleManager schedules, restart recovery, lock & shutdown drain."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path

import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ, open_governed_sqlite_connection
from house_manager.engines.supervisor import Supervisor
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor, _mk_state
from tests.test_v301_hardening import _DummyWS, _build_mock_ha

ADDON_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_24b_disabled_by_default_and_startup_delay_60s(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    assert (cfg.settings.get("memory_lifecycle") or {}).get("enabled") is False

    ha, _ = _build_mock_ha({})
    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(db_path=str(tmp_path / "lc_def.db"))
    await mem.initialize()
    try:
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
        assert sup.memory_lifecycle.enabled is False
        t0 = datetime.datetime(2026, 7, 10, 12, 0, 0, tzinfo=VN_TZ).timestamp()
        assert (await sup.memory_lifecycle.tick(now_ts=t0 + 120.0))["status"] == "disabled"

        # When enabled, respects 60s startup delay
        mgr = MemoryLifecycleManager(mem, enabled=True, started_at_ts=t0)
        assert (await mgr.tick(now_ts=t0 + 59.0))["status"] == "startup_delay"
        res_run = await mgr.tick(now_ts=t0 + 60.0)
        assert res_run["status"] == "ok" and res_run["rollup_ran"] is True and res_run["consolidation_ran"] is True
    finally:
        await sup.stop() if "sup" in locals() else None
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24b_schedules_order_restart_recovery_lock_and_busy_resilience(tmp_path: Path) -> None:
    db_path = tmp_path / "lc_full.db"
    mem = MemoryEngine(db_path=str(db_path))
    await mem.initialize()
    c2 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    try:
        conn = mem._conn
        assert conn is not None
        ingest = BehavioralIngestEngine(conn, mem._write_lock)

        # Seed: 2024-01 (expired at 2026-07), 2026-06 (past month to seal), 2026-07 (current month, stays open)
        for yr, mo in ((2024, 1), (2026, 6), (2026, 7)):
            ts = datetime.datetime(yr, mo, 5, 22, 0, 0, tzinfo=VN_TZ).timestamp()
            await ingest.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    ts=ts,
                    from_state="off",
                    to_state="26.0",
                    channel="ha_physical",
                    actor_id="wall_switch",
                    ha_context_id=f"lc_{yr}_{mo}",
                    season="summer_hot",
                )
            )

        t0 = datetime.datetime(2026, 7, 10, 12, 0, 0, tzinfo=VN_TZ).timestamp()
        mgr = MemoryLifecycleManager(mem, enabled=True, started_at_ts=t0 - 100.0)

        # Non-overlapping lock check
        async with mgr._lifecycle_lock:
            assert (await mgr.tick(now_ts=t0))["status"] == "skipped_locked"

        # First tick: runs rollup (6h) + seal (past months 2024-01 & 2026-06) + consolidation + purge (2024-01)
        r1 = await mgr.tick(now_ts=t0)
        assert r1["rollup_ran"] is True
        assert sorted(r1["sealed_months"]) == ["2024-01", "2026-06"]
        assert r1["consolidation_ran"] is True
        assert r1["purge_months"] == ["2024-01"]

        # Current month 2026-07 MUST remain 'open', 2026-06 'sealed', 2024-01 purged
        async with conn.execute("SELECT year_month, status FROM behavioral_rollup_months ORDER BY year_month ASC") as cur:
            wms = [(r[0], r[1]) for r in await cur.fetchall()]
        assert wms == [("2026-06", "sealed"), ("2026-07", "open")]

        # Simulate restart at t0 + 1h with a fresh MemoryLifecycleManager instance -> NO duplicate run!
        mgr_restarted = MemoryLifecycleManager(mem, enabled=True, started_at_ts=t0 + 3500.0)
        r_after_restart = await mgr_restarted.tick(now_ts=t0 + 3600.0)
        assert r_after_restart["rollup_ran"] is False
        assert r_after_restart["consolidation_ran"] is False

        # At t0 + 6h + 10s -> ONLY 6h rollup runs; 24h daily stays skipped
        r_6h = await mgr_restarted.tick(now_ts=t0 + 6 * 3600.0 + 10.0)
        assert r_6h["rollup_ran"] is True
        assert r_6h["consolidation_ran"] is False

        # At t0 + 24h + 10s with SQLITE_BUSY -> logs error cleanly without raising
        await c2.execute("BEGIN IMMEDIATE")
        r_busy = await mgr_restarted.tick(now_ts=t0 + 24 * 3600.0 + 10.0)
        assert r_busy["status"] == "ok"
        await c2.execute("ROLLBACK")
    finally:
        await c2.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24b_shutdown_drain_timeout_and_reject_post_stop_enqueue(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        await sup.context_engine.update_state("light.pk", _mk_state("light.pk", "off"))
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "on", user_id="owner_ha_1", ctx_id="drain_1", physical_confirmed=True),
        )
        # Graceful stop drains queued event cleanly without hanging or leaving orphan worker
        await sup.stop()
        assert sup._behavioral_ingest_queue.empty()
        if sup._behavioral_ingest_worker_task is not None:
            assert sup._behavioral_ingest_worker_task.done()

        # Enqueue after stop() is ignored (does not add items or spawn worker)
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "off", user_id="owner_ha_1", ctx_id="post_stop_1", physical_confirmed=True),
        )
        assert sup._behavioral_ingest_queue.empty()
    finally:
        await ha.close()
        await mem.close()
