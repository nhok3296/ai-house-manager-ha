"""Slice 2.7D Tests — Controlled Activation Flow & Auto-Pause Circuit Breaker."""

from __future__ import annotations

import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor

ADDON_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_27d_controlled_activation_and_auto_pause_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Production config remains disabled by default
    raw = yaml.safe_load((ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert raw["memory_lifecycle"]["enabled"] is False
    assert raw["provenance"]["owner_ha_user_ids"] == []

    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Isolated activation flow: enabled=True + valid owner ID -> preflight ready
        sup.memory_lifecycle.enabled = True
        sup.config.settings["provenance"] = {"owner_ha_user_ids": ["owner_ha_1"]}
        assert sup.get_memory_lifecycle_preflight()["status"] == "ready"
        assert sup.get_production_readiness()["ready_for_activation"] is True

        t0 = datetime.datetime(2026, 6, 2, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
        ml = MemoryLifecycleManager(
            mem,
            enabled=True,
            startup_delay_sec=0.0,
            started_at_ts=t0,
            max_consecutive_failures=3,
        )

        # Successful tick resets consecutive_failures=0
        r_ok = await ml.tick(now_ts=t0 + 10.0)
        assert r_ok["status"] == "ok"
        assert ml.get_runtime_status()["consecutive_failures"] == 0
        assert ml.get_runtime_status()["auto_paused"] is False

        # 2. 3 consecutive failures trigger auto_paused=True
        with patch.object(
            BehavioralRollupEngine,
            "purge_expired_months",
            side_effect=RuntimeError("activation_guard_boom"),
        ):
            for idx in range(1, 4):
                r_fail = await ml.tick(now_ts=t0 + 100.0 + idx * 90_000.0)
                assert r_fail["status"] == "partial_failed"

        rt = ml.get_runtime_status()
        assert rt["consecutive_failures"] == 3
        assert rt["auto_paused"] is True
        assert rt["auto_pause_reason"] == "consecutive_failures:3"

        # Subsequent tick is immediately blocked by circuit breaker
        r_paused = await ml.tick(now_ts=t0 + 500_000.0)
        assert r_paused["status"] == "auto_paused"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
