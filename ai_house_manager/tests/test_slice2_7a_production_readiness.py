"""Slice 2.7A Tests — Production Readiness Survey & Blockers."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor

ADDON_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_27a_production_readiness_blockers_and_no_id_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = yaml.safe_load((ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert raw["memory_lifecycle"]["enabled"] is False
    assert raw["provenance"]["owner_ha_user_ids"] == []

    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Default production-like config (empty owner_ha_user_ids) -> missing_owner_ha_user_ids & memory_lifecycle_disabled
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        r0 = sup.get_production_readiness()
        assert r0["trusted_ha_user_source"] == "ha_websocket_context.user_id"
        assert r0["owner_mapping_configured"] is False
        assert r0["owner_count"] == 0
        assert r0["memory_lifecycle_enabled"] is False
        assert r0["ingest_queue_maxsize"] == 128
        assert "missing_owner_ha_user_ids" in r0["blockers"]
        assert "memory_lifecycle_disabled" in r0["blockers"]
        assert r0["ready_for_activation"] is False

        # 2. Configured owner ID -> ready_for_activation=True, never leaks ID
        secret_id = "ha_owner_uuid_private_27a"
        sup.config.settings["provenance"] = {"owner_ha_user_ids": [secret_id]}
        r1 = sup.get_production_readiness()
        assert r1["owner_mapping_configured"] is True
        assert r1["owner_count"] == 1
        assert r1["ready_for_activation"] is True
        assert "missing_owner_ha_user_ids" not in r1["blockers"]
        assert secret_id not in str(r1)
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
