"""Slice 2.6A Tests — Provenance Owner Mapping & Startup Preflight."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from house_manager.engines.behavioral_ingest import (
    BehavioralEvent,
    BehavioralIngestEngine,
    ProvenanceRejectedError,
)
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor

ADDON_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_26a_default_config_and_provenance_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_settings = yaml.safe_load((ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert raw_settings["memory_lifecycle"]["enabled"] is False
    assert raw_settings["provenance"]["owner_ha_user_ids"] == []

    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Missing provenance key -> safe empty frozenset
        sup.config.settings["provenance"] = None
        assert sup.get_owner_ha_user_ids() == frozenset()

        # Non-list provenance -> safe empty frozenset (never treats bare string as char set)
        sup.config.settings["provenance"] = {"owner_ha_user_ids": "user_abc"}
        assert sup.get_owner_ha_user_ids() == frozenset()

        # 2. Empty owner list rejects ha_ui both with and without ha_user_id (no ID leaked in error)
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        eng_empty = BehavioralIngestEngine(
            mem._conn,
            mem._write_lock,
            owner_ha_user_ids=sup.get_owner_ha_user_ids(),
        )
        with pytest.raises(ProvenanceRejectedError) as exc_with_uid:
            await eng_empty.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    from_state="26°C",
                    to_state="25°C",
                    ts=1_780_000_000.0,
                    channel="ha_ui",
                    ha_context_id="ctx_0",
                    ha_user_id="ha_user_any",
                    season="summer_hot",
                )
            )
        assert "ha_user_any" not in str(exc_with_uid.value)

        with pytest.raises(ProvenanceRejectedError):
            await eng_empty.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    from_state="26°C",
                    to_state="25°C",
                    ts=1_780_000_005.0,
                    channel="ha_ui",
                    ha_context_id="ctx_0b",
                    ha_user_id=None,
                    season="summer_hot",
                )
            )

        # 3 & 4. Configured owner ID accepted via ha_ui; non-owner rejected
        sup.config.settings["provenance"] = {"owner_ha_user_ids": ["ha_owner_secret_id_1"]}
        assert sup.get_owner_ha_user_ids() == frozenset({"ha_owner_secret_id_1"})
        eng_ok = BehavioralIngestEngine(
            mem._conn,
            mem._write_lock,
            owner_ha_user_ids=sup.get_owner_ha_user_ids(),
        )
        with pytest.raises(ProvenanceRejectedError) as exc_non_owner:
            await eng_ok.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    from_state="26°C",
                    to_state="25°C",
                    ts=1_780_000_010.0,
                    channel="ha_ui",
                    ha_context_id="ctx_1",
                    ha_user_id="other_guest_id",
                    season="summer_hot",
                )
            )
        assert "other_guest_id" not in str(exc_non_owner.value)

        res_owner = await eng_ok.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                from_state="26°C",
                to_state="25°C",
                ts=1_780_000_020.0,
                channel="ha_ui",
                ha_context_id="ctx_2",
                ha_user_id="ha_owner_secret_id_1",
                season="summer_hot",
            )
        )
        assert res_owner["status"] == "ingested"

        # 5. Other provenance channel (ha_physical) remains unchanged
        res_phys = await eng_ok.ingest_event(
            BehavioralEvent(
                entity_id="light.living",
                domain="light",
                from_state="off",
                to_state="on",
                ts=1_780_000_030.0,
                channel="ha_physical",
                actor_id="wall_switch_1",
                ha_context_id="ctx_3",
                season="summer_hot",
            )
        )
        assert res_phys["status"] == "ingested"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_26a_preflight_status_api_warnings_and_no_id_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Disabled lifecycle preserves disabled status
        sup.memory_lifecycle.enabled = False
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        assert sup.get_memory_lifecycle_preflight()["status"] == "disabled"

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            r_dis = await client.get("/memory/lifecycle/status")
            assert r_dis.status_code == 200
            assert r_dis.json()["preflight"]["status"] == "disabled"
            assert r_dis.json()["runtime"]["enabled"] is False

            # 2. Lifecycle enabled + empty owner list -> warning_missing_owner_mapping
            sup.memory_lifecycle.enabled = True
            sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
            r_warn = await client.get(
                "/memory/lifecycle/status?owner_ha_user_ids=spoof_owner",
                headers={"X-User-Id": "spoof_owner", "X-Owner-Ha-User-Id": "spoof_owner"},
            )
            assert r_warn.status_code == 200
            pf_warn = r_warn.json()["preflight"]
            assert pf_warn["status"] == "warning_missing_owner_mapping"
            assert pf_warn["owner_mapping_configured"] is False
            assert pf_warn["owner_count"] == 0
            assert "user_manual_confirmed" in pf_warn["warning"]

            # 3. Lifecycle enabled + valid owner ID -> ready, and actual ID NEVER leaked
            secret_uid = "ha_owner_private_uuid_98765"
            sup.config.settings["provenance"] = {"owner_ha_user_ids": [secret_uid]}
            r_ready = await client.get("/memory/lifecycle/status")
            assert r_ready.status_code == 200
            assert secret_uid not in r_ready.text
            pf_ready = r_ready.json()["preflight"]
            assert pf_ready["status"] == "ready"
            assert pf_ready["owner_mapping_configured"] is True
            assert pf_ready["owner_count"] == 1
            assert pf_ready["warning"] is None
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_26a_ingress_strict_remote_user_id_and_no_spoof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Việc 2: Chỉ tin X-Remote-User-Id từ 172.30.32.2; bỏ X-Hass-User-ID, X-Ingress-Path & bootstrap rỗng."""
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    cfg_dir = Path(sup.config.config_dir)
    if not (cfg_dir / "settings.yaml").exists():
        (cfg_dir / "settings.yaml").write_text(
            (ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    sup.config.settings["provenance"] = {"trust_ingress_user_header": True, "owner_ha_user_ids": []}
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
    app = create_app()
    app.state.supervisor = sup
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # 1. Service principal without user header -> read_only & 403 on write
            r_svc = await client.get("/memory/governance/capabilities")
            assert r_svc.status_code == 200
            assert r_svc.json()["can_write"] is False
            assert (await client.post("/memory/lifecycle/toggle", json={"enabled": True})).status_code == 403

            # 2. X-Ingress-Path alone or empty owner_ha_user_ids -> MUST NOT elevate to owner!
            r_ing = await client.get(
                "/memory/governance/capabilities",
                headers={"X-Ingress-Path": "/api/hassio_ingress/test_tok"},
            )
            assert r_ing.status_code == 200
            assert r_ing.json()["can_write"] is False
            assert (
                await client.post(
                    "/memory/lifecycle/toggle",
                    json={"enabled": True},
                    headers={"X-Ingress-Path": "/api/hassio_ingress/test_tok"},
                )
            ).status_code == 403

            r_empty = await client.get(
                "/memory/governance/capabilities",
                headers={"X-Remote-User-Id": "ha_admin_1"},
            )
            assert r_empty.status_code == 200
            assert r_empty.json()["can_write"] is False
            assert (
                await client.post(
                    "/memory/lifecycle/toggle",
                    json={"enabled": True},
                    headers={"X-Remote-User-Id": "ha_admin_1"},
                )
            ).status_code == 403

            # 3. Register owner_ha_user_ids, then test spoofed X-Hass-User-ID -> MUST be ignored / 403!
            sup.config.settings["provenance"]["owner_ha_user_ids"] = ["ha_admin_1"]
            r_spoof = await client.get(
                "/memory/governance/capabilities",
                headers={"X-Hass-User-ID": "ha_admin_1"},
            )
            assert r_spoof.status_code == 200
            assert r_spoof.json()["can_write"] is False
            assert (
                await client.post(
                    "/memory/lifecycle/toggle",
                    json={"enabled": True},
                    headers={"X-Hass-User-ID": "ha_admin_1"},
                )
            ).status_code == 403

            # 4. Real X-Remote-User-Id matching owner_ha_user_ids from 172.30.32.2 -> owner can_write=True
            admin_hdr = {"X-Remote-User-Id": "ha_admin_1"}
            r_cap = await client.get("/memory/governance/capabilities", headers=admin_hdr)
            assert r_cap.status_code == 200
            assert r_cap.json()["can_write"] is True
            assert r_cap.json()["mode"] == "human_admin"

            r_on = await client.post("/memory/lifecycle/toggle", json={"enabled": True, "persist": True}, headers=admin_hdr)
            assert r_on.status_code == 200
            assert r_on.json()["enabled"] is True
            assert sup.memory_lifecycle.enabled is True
            saved_yaml = yaml.safe_load((cfg_dir / "settings.yaml").read_text(encoding="utf-8"))
            assert saved_yaml["memory_lifecycle"]["enabled"] is True

            # 5. Another unverified user via X-Remote-User-Id -> read_only
            r_other = await client.get("/memory/governance/capabilities", headers={"X-Remote-User-Id": "other_user_2"})
            assert r_other.status_code == 200
            assert r_other.json()["can_write"] is False

        # 6. OWNER_HA_USER_IDS env var (from add-on options.json) merges into AppConfig.settings
        from house_manager.config import AppConfig

        monkeypatch.setenv("OWNER_HA_USER_IDS", '["addon_owner_99"]')
        loaded_cfg = AppConfig()
        assert "addon_owner_99" in loaded_cfg.settings["provenance"]["owner_ha_user_ids"]
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_26a_prune_old_records_does_not_leak_in_transaction_into_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        deleted = await mem.prune_old_records()
        assert deleted == 0
        await sup.approval_queue.recover_interrupted()
        await sup.approval_queue.expire_stale()
        await mem.mark_stale_lessons()
        assert mem._conn is not None
        assert mem._conn.in_transaction is False

        sup.memory_lifecycle.enabled = True
        report = await sup.memory_lifecycle.tick(now_ts=_time.time() + 120.0)
        assert report["status"] == "ok"
        assert report["errors"] == []
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
