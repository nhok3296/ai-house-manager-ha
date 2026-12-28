"""Slice 2.7B Tests — Production Configuration Validation, Preflight Logging & Health Reporting."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from house_manager.engines.memory_lifecycle import (
    DEFAULT_DAILY_INTERVAL_SEC,
    DEFAULT_ROLLUP_INTERVAL_SEC,
    DEFAULT_STARTUP_DELAY_SEC,
)
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from tests.test_slice2_4a_physical_ingest_hook import _DummyWS, _make_supervisor


@pytest.mark.asyncio
async def test_27b_invalid_lifecycle_and_provenance_config_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # Invalid types/bounds on memory_lifecycle fall back safely (enabled=False)
        sup.config.settings["memory_lifecycle"] = {
            "enabled": "yes",  # non-bool -> fail closed False
            "startup_delay_sec": -10,
            "rollup_interval_sec": True,
            "daily_interval_sec": float("nan"),
        }
        sup.config.settings["provenance"] = {"owner_ha_user_ids": ["", "  ", 123, None]}
        gw2 = ActionGateway(ha, PolicyEngine(sup.config.policies), sup.context_engine)
        sup2 = Supervisor(
            sup.config,
            ha,
            _DummyWS(),
            sup.event_engine,
            sup.context_engine,
            sup.ai_brain,
            gw2,
            mem,
            None,
        )
        assert sup2.memory_lifecycle.enabled is False
        rt = sup2.memory_lifecycle.get_runtime_status()
        assert rt["startup_delay_sec"] == DEFAULT_STARTUP_DELAY_SEC
        assert rt["rollup_interval_sec"] == DEFAULT_ROLLUP_INTERVAL_SEC
        assert rt["daily_interval_sec"] == DEFAULT_DAILY_INTERVAL_SEC
        assert sup2.get_owner_ha_user_ids() == frozenset()

        # Health reporting includes non-DB memory_lifecycle summary without leaking IDs
        health = sup2.get_health()
        assert health["memory_lifecycle"]["enabled"] is False
        assert health["memory_lifecycle"]["owner_mapping_configured"] is False
        assert health["memory_lifecycle"]["preflight_status"] == "disabled"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_27b_startup_preflight_logs_warning_without_leaking_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.memory_lifecycle.enabled = True
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        with caplog.at_level(logging.WARNING):
            pf = sup.log_memory_lifecycle_preflight()
        assert pf["status"] == "warning_missing_owner_mapping"
        assert any("Memory lifecycle preflight" in r.message for r in caplog.records)
        h = sup.get_health()
        assert h["memory_lifecycle"]["enabled"] is True
        assert h["memory_lifecycle"]["preflight_status"] == "warning_missing_owner_mapping"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
