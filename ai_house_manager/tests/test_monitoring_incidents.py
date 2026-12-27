"""Comprehensive Regression Tests for Monitoring & Alert Management Refactor (v3.1.0).

Covers all 8 mandatory scenarios:
1. Sensor `unknown` while integration is still healthy (never_had_data vs unknown, informational, 0 Zalo spam)
2. Sensor `unavailable` due to genuine disconnect (critical security vs configurable warning)
3. Event-driven & load-dependent sensors with unchanged values (0 false stale alarms; constant value != offline)
4. Integration disconnect causing multiple entities `unavailable` (grouped into 1 integration incident & 1 alert)
5. Device recovery (closes incident, records started_at/resolved_at/duration_sec, sends strictly 1 recovery notice)
6. Repeated consecutive scans create 0 duplicate notifications + 6h cooldown & escalation on persistence/upgrade
7. Home Assistant / Add-on restart does NOT recreate or re-spam existing open incidents
8. Multiple simultaneous alerts grouped accurately by integration/area + Admin /monitoring/* API & UI hooks
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.api.routes import router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _generic_monitoring_profile() -> dict[str, Any]:
    """Generic multi-home test profile (zero house-specific hardcoding)."""
    return {
        "house": {
            "name": "Generic Test Home",
            "energy_system": {
                "enabled": True,
                "battery_kwh": 10.0,
                "key_entities": {
                    "pv_total_power": "sensor.solar_pv_power",
                    "load_power": "sensor.solar_load_power",
                    "battery_soc": "sensor.solar_battery_soc",
                    "battery_power": "sensor.solar_battery_power",
                    "water_heater_power": "sensor.heater_plug_power",
                },
            },
            "doors": {
                "main_lock": "lock.front_door",
                "exterior_doors": {"binary_sensor.back_door": "Cửa sau"},
            },
        },
        "rooms": {
            "living": {
                "name": "Phòng khách",
                "lights": ["light.living_main"],
                "climates": ["climate.living_ac"],
            }
        },
    }


def _build_env(
    tmp_path: Path,
    monkeypatch,
    db_name: str = "mon.db",
) -> tuple[Supervisor, HARestClient, MemoryEngine, list[dict[str, Any]]]:
    zalo_log: list[dict[str, Any]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/services/zalo_bot/send_message":
            zalo_log.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    cfg_dir = tmp_path / "cfg_mon"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _generic_monitoring_profile()

    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml"))
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(tmp_path / db_name)
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=5.0)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.incident_manager._config["monitoring_mode"] = "full"
    sup._last_ha_sync_ok = True
    return sup, ha, mem, zalo_log


@pytest.mark.asyncio
async def test_1_unknown_never_had_data_disabled_nonexistent_not_treated_as_disconnect(
    tmp_path: Path, monkeypatch
) -> None:
    """Scenario 1: `unknown` sensor on a healthy integration, `never_had_data`, `disabled`, and `nonexistent`
    are accurately distinguished and NEVER generate critical offline Zalo spam."""
    sup, ha, mem, zalo_log = _build_env(tmp_path, monkeypatch, "s1.db")
    await mem.initialize()
    await sup.incident_manager.initialize()
    try:
        now_dt = datetime.datetime(2026, 12, 27, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        now_utc = now_dt.astimezone(datetime.timezone.utc)
        old_iso = (now_utc - datetime.timedelta(hours=4)).isoformat()

        # Previously saw valid state for sensor.solar_optional_register; NEVER saw valid state for sensor.solar_pv3_power
        sup.context_engine._ever_valid_entities.add("sensor.solar_optional_register")
        sup.context_engine.update_entity_metadata(
            {
                "sensor.solar_pv_power": {"config_entry_id": "ce_solar", "integration": "solarman"},
                "sensor.solar_pv3_power": {"config_entry_id": "ce_solar", "integration": "solarman"},
                "sensor.solar_optional_register": {"config_entry_id": "ce_solar", "integration": "solarman"},
            }
        )
        sup.context_engine.load_all_states(
            [
                {"entity_id": "sensor.solar_pv_power", "state": "2400", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
                {"entity_id": "sensor.solar_pv3_power", "state": "unknown", "last_changed": old_iso, "last_updated": old_iso, "attributes": {"friendly_name": "PV String 3"}},
                {"entity_id": "sensor.solar_optional_register", "state": "unknown", "last_changed": old_iso, "attributes": {"friendly_name": "Thanh ghi phụ"}},
                {"entity_id": "sensor.disabled_sensor", "state": "unavailable", "last_changed": old_iso, "attributes": {"disabled": True, "friendly_name": "Cảm biến tắt"}},
                {"entity_id": "sensor.diag_rssi", "state": "unavailable", "last_changed": old_iso, "attributes": {"entity_category": "diagnostic"}},
            ]
        )

        hs = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=now_dt,
        )
        dh = hs["device_health"]

        # `unknown` MUST NEVER be placed in offline_entities or critical_offline_entities!
        assert dh["offline_count"] == 0
        assert dh["critical_offline_count"] == 0

        # Distinguish `never_had_data` vs `unknown` & confirm integration is healthy!
        unk_by_id = {u["entity_id"]: u for u in dh["unknown_entities"]}
        assert unk_by_id["sensor.solar_pv3_power"]["state_class"] == "never_had_data"
        assert unk_by_id["sensor.solar_pv3_power"]["integration_healthy"] is True
        assert unk_by_id["sensor.solar_pv3_power"]["severity"] == "informational"
        assert unk_by_id["sensor.solar_optional_register"]["state_class"] == "unknown"
        assert unk_by_id["sensor.solar_optional_register"]["integration_healthy"] is True

        # Disabled & diagnostic entities appear in excluded_entities with explicit reason
        excl_by_id = {e["entity_id"]: e for e in dh["excluded_entities"]}
        assert excl_by_id["sensor.disabled_sensor"]["category"] == "disabled"
        assert excl_by_id["sensor.diag_rssi"]["category"] == "diagnostic_or_config"

        # Configured entities missing from HA states (e.g. lock.front_door) appear in nonexistent_entities (informational)
        nonex_ids = {n["entity_id"] for n in dh["nonexistent_entities"]}
        assert "lock.front_door" in nonex_ids

        # Scan records informational incident in SQLite/UI ONLY -> ZERO Zalo spam!
        await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=now_dt.timestamp(), allow_llm_reasoning=False)
        assert len(zalo_log) == 0
        open_incs = await sup.incident_manager.list_incidents(status="open")
        assert len(open_incs) >= 1 and all(i["severity"] == "informational" for i in open_incs)
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_2_and_3_unavailable_vs_event_driven_load_dependent_and_constant_value_telemetry(
    tmp_path: Path, monkeypatch
) -> None:
    """Scenarios 2 & 3:
    - Security `lock.front_door` `unavailable` -> critical; non-security sensor `unavailable` -> warning.
    - Event-driven (`binary_sensor.back_door`, `total_increasing` sensor) & load-dependent (`sensor.heater_plug_power=0W`,
      `sensor.washing_plug_current=0A`) unchanged for 6h -> ZERO stale alerts!
    - Periodic telemetry whose `last_updated` refreshed recently even with constant value -> ZERO stale alert!
    - Periodic telemetry genuinely stale (>15m across all timestamps) -> Warning alert (NOT critical).
    """
    sup, ha, mem, zalo_log = _build_env(tmp_path, monkeypatch, "s23.db")
    await mem.initialize()
    await sup.incident_manager.initialize()
    try:
        now_dt = datetime.datetime(2026, 12, 27, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        now_utc = now_dt.astimezone(datetime.timezone.utc)
        now_epoch = now_dt.timestamp()
        fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()
        stale_40m = (now_utc - datetime.timedelta(minutes=40)).isoformat()
        old_6h = (now_utc - datetime.timedelta(hours=6)).isoformat()

        sup.context_engine.load_all_states(
            [
                # True critical security disconnect
                {"entity_id": "lock.front_door", "state": "unavailable", "last_changed": stale_40m, "attributes": {"friendly_name": "Khóa cửa chính"}},
                # Event-driven door & cumulative energy sensor unchanged 6h -> NEVER stale
                {"entity_id": "binary_sensor.back_door", "state": "off", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"device_class": "door"}},
                {"entity_id": "sensor.daily_solar_energy", "state": "12.4", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"device_class": "energy", "state_class": "total_increasing"}},
                # Load-dependent appliance power/current sitting at 0W / 0A for 6h -> NEVER stale!
                {"entity_id": "sensor.heater_plug_power", "state": "0", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"device_class": "power", "unit_of_measurement": "W", "friendly_name": "Công suất bình nóng lạnh"}},
                {"entity_id": "sensor.washing_plug_current", "state": "0.0", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"device_class": "current", "unit_of_measurement": "A"}},
                # Periodic telemetry with constant value (last_changed 6h ago) BUT `last_updated` refreshed 2m ago -> NOT stale!
                {"entity_id": "sensor.solar_pv_power", "state": "1200", "last_changed": old_6h, "last_updated": fresh_iso, "attributes": {"device_class": "power", "unit_of_measurement": "W"}},
                # Periodic telemetry genuinely stale (>15m across all timestamps) -> Warning stale!
                {"entity_id": "sensor.solar_load_power", "state": "1500", "last_changed": stale_40m, "last_updated": stale_40m, "attributes": {"device_class": "power", "unit_of_measurement": "W", "friendly_name": "Tải toàn nhà"}},
                # Environment temp sensor (120m threshold): 40m old -> STILL HEALTHY (not subject to 15m blanket rule!)
                {"entity_id": "sensor.room_temp", "state": "26.5", "last_changed": stale_40m, "last_updated": stale_40m, "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"}},
            ]
        )
        sup.context_engine.record_telemetry_refresh(
            requested_entities=["sensor.solar_pv_power", "sensor.solar_load_power", "sensor.room_temp"],
            live_last_reported={
                "sensor.solar_pv_power": stale_40m,  # even if template lagged, last_updated is 2m ago -> healthy!
                "sensor.solar_load_power": stale_40m,
                "sensor.room_temp": stale_40m,  # 40m < 120m environment threshold -> healthy!
            },
            ok=True,
            now_ts=now_epoch - 5.0,
        )

        hs = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=now_dt,
        )
        dh = hs["device_health"]

        # 1. Critical security disconnect caught
        assert [o["entity_id"] for o in dh["critical_offline_entities"]] == ["lock.front_door"]
        assert dh["critical_offline_entities"][0]["severity"] == "critical"

        # 2. ONLY sensor.solar_load_power is stale (warning); heater_plug_power, washing_plug_current,
        #    room_temp (40m < 120m), solar_pv_power (fresh last_updated), and event sensors are NOT stale!
        assert [s["entity_id"] for s in dh["stale_entities"]] == ["sensor.solar_load_power"]
        assert dh["stale_entities"][0]["severity"] == "warning"
        assert dh["stale_entities"][0]["sensor_profile"] == "periodic_telemetry"

        # 3. Load-dependent & event sensors appear cleanly in excluded_entities with clear reasons
        excl_map = {e["entity_id"]: e for e in dh["excluded_entities"]}
        assert excl_map["sensor.heater_plug_power"]["category"] == "load_dependent"
        assert excl_map["sensor.washing_plug_current"]["category"] == "load_dependent"
        assert excl_map["sensor.daily_solar_energy"]["category"] == "event_driven"

        # Scan notifies once for lock (critical) and once for stale load_power (warning)
        scan = await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=now_epoch, allow_llm_reasoning=False)
        assert scan["notifications_sent"] == 2
        assert len(zalo_log) == 2

        # If `/api/template` stale check temporarily fails on the next cycle, the open `stale_telemetry`
        # incident MUST stay open (ZERO false recovery alert, ZERO re-open flapping!)
        sup.context_engine.record_telemetry_refresh(
            requested_entities=["sensor.solar_pv_power", "sensor.solar_load_power", "sensor.room_temp"],
            live_last_reported={},
            ok=False,
            error="HTTP 502 temporary timeout",
            now_ts=now_epoch + 300.0,
        )
        hs_fail = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=now_dt + datetime.timedelta(minutes=5),
        )
        assert hs_fail["device_health"]["stale_check_status"] == "failed"
        scan_fail = await sup.proactive_engine.scan_and_act(
            home_state=hs_fail,
            now_ts=now_epoch + 300.0,
            allow_llm_reasoning=False,
        )
        assert scan_fail["resolved_count"] == 0
        assert scan_fail["notifications_sent"] == 0
        assert len(zalo_log) == 2
        open_types = [i["incident_type"] for i in await sup.incident_manager.list_incidents(status="open")]
        assert "stale_telemetry" in open_types
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_4_5_6_7_8_integration_grouping_recovery_no_repeat_escalation_restart_and_admin_api(
    tmp_path: Path, monkeypatch
) -> None:
    """Scenarios 4, 5, 6, 7 & 8:
    - Scenario 4 & 8: Two integrations drop (ZHA: 3 entities, Frigate: 2 entities) -> grouped into 2 incidents (NOT 5!).
    - Scenario 6: 8 consecutive scan cycles over 4 hours -> ZERO duplicate alerts; after 6h -> 1 escalation!
    - Scenario 7: Full HA / Add-on restart (re-instantiating MemoryEngine & Supervisor from same SQLite DB)
      does NOT recreate incidents and sends ZERO duplicate notifications!
    - Scenario 5: Integration recovers -> closes incident, records started_at/resolved_at/duration_sec,
      sends STRICTLY 1 recovery notification (and 0 on subsequent scans)!
    - Admin API `/monitoring/*`: mute entity, change stale threshold, change severity, inspect excluded list!
    """
    db_file = "s45678.db"
    sup, ha, mem, zalo_log = _build_env(tmp_path, monkeypatch, db_file)
    await mem.initialize()
    await sup.incident_manager.initialize()

    base_dt = datetime.datetime(2026, 12, 27, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    base_utc = base_dt.astimezone(datetime.timezone.utc)
    base_epoch = base_dt.timestamp()
    down_since = (base_utc - datetime.timedelta(minutes=25)).isoformat()

    meta_map = {
        "binary_sensor.zha_door_1": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 1"},
        "binary_sensor.zha_door_2": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 1"},
        "sensor.zha_temp_1": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 1"},
        "camera.frigate_gate": {"config_entry_id": "ce_frigate", "integration": "frigate", "area": "Cổng"},
        "binary_sensor.frigate_gate_person": {"config_entry_id": "ce_frigate", "integration": "frigate", "area": "Cổng"},
    }
    down_states = [
        {"entity_id": eid, "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": eid}}
        for eid in meta_map
    ]

    try:
        sup.context_engine.update_entity_metadata(meta_map)
        sup.context_engine.load_all_states(down_states)
        hs0 = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=base_dt,
        )

        # Scenario 4 & 8: 5 entities across 2 integrations -> strictly 2 grouped incidents & 2 Zalo alerts!
        scan1 = await sup.proactive_engine.scan_and_act(home_state=hs0, now_ts=base_epoch, allow_llm_reasoning=False)
        assert scan1["notifications_sent"] == 2
        assert len(zalo_log) == 2
        open_incs = await sup.incident_manager.list_incidents(status="open")
        assert len(open_incs) == 2
        assert all(i["incident_type"] == "integration_disconnected" for i in open_incs)
        assert sorted(len(i["entity_ids"]) for i in open_incs) == [2, 3]

        # Scenario 6: 8 consecutive scans over 4 hours -> ZERO new incidents & ZERO duplicate notifications!
        for step_min in (10, 30, 60, 90, 120, 150, 200, 240):
            dt_i = base_dt + datetime.timedelta(minutes=step_min)
            hs_i = sup.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup.incident_manager.config,
                now_dt=dt_i,
            )
            sc_i = await sup.proactive_engine.scan_and_act(
                home_state=hs_i,
                now_ts=dt_i.timestamp(),
                allow_llm_reasoning=False,
            )
            assert sc_i["notifications_sent"] == 0
            assert sc_i["handled_count"] == 0
        assert len(zalo_log) == 2
        assert len(await sup.incident_manager.list_incidents(status="open")) == 2

        # Scenario 7: Simulate HA + Add-on FULL RESTART while incidents remain open!
        await sup.stop()
        await mem.close()
        await ha.close()

        sup2, ha2, mem2, zalo_log2 = _build_env(tmp_path, monkeypatch, db_file)
        await mem2.initialize()
        await sup2.incident_manager.initialize()
        try:
            sup2.context_engine.update_entity_metadata(meta_map)
            sup2.context_engine.load_all_states(down_states)
            after_restart_dt = base_dt + datetime.timedelta(hours=5)
            hs_r = sup2.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup2.incident_manager.config,
                now_dt=after_restart_dt,
            )
            sc_restart = await sup2.proactive_engine.scan_and_act(
                home_state=hs_r,
                now_ts=after_restart_dt.timestamp(),
                allow_llm_reasoning=False,
            )
            # ZERO duplicate notifications and ZERO duplicate incidents after restart!
            assert sc_restart["notifications_sent"] == 0
            assert len(zalo_log2) == 0
            assert len(await sup2.incident_manager.list_incidents(status="open")) == 2

            # Scenario 6b: Escalation after >= 6 hours persistence -> sends 1 escalation per open incident!
            after_6h_dt = base_dt + datetime.timedelta(hours=6, minutes=5)
            hs_6h = sup2.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup2.incident_manager.config,
                now_dt=after_6h_dt,
            )
            sc_esc = await sup2.proactive_engine.scan_and_act(
                home_state=hs_6h,
                now_ts=after_6h_dt.timestamp(),
                allow_llm_reasoning=False,
            )
            assert sc_esc["notifications_sent"] == 2
            assert len(zalo_log2) == 2
            assert all(i["escalation_level"] == 1 for i in await sup2.incident_manager.list_incidents(status="open"))

            # Scenario 5: Both integrations RECOVER -> closes both incidents, records duration, sends 1 recovery notice each!
            rec_dt = base_dt + datetime.timedelta(hours=6, minutes=30)
            recovered_states = [
                {"entity_id": eid, "state": "off" if eid.startswith("binary_sensor.") else ("26.0" if eid.startswith("sensor.") else "idle"), "attributes": {"friendly_name": eid}}
                for eid in meta_map
            ]
            sup2.context_engine.load_all_states(recovered_states)
            hs_rec = sup2.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup2.incident_manager.config,
                now_dt=rec_dt,
            )
            zalo_before_rec = len(zalo_log2)
            sc_rec = await sup2.proactive_engine.scan_and_act(
                home_state=hs_rec,
                now_ts=rec_dt.timestamp(),
                allow_llm_reasoning=False,
            )
            assert sc_rec["resolved_count"] == 2
            assert len(zalo_log2) == zalo_before_rec + 2
            assert all("phục hồi" in m.get("message", "").lower() for m in zalo_log2[zalo_before_rec:])
            assert len(await sup2.incident_manager.list_incidents(status="open")) == 0
            resolved_hist = await sup2.incident_manager.list_incidents(status="resolved")
            assert len(resolved_hist) == 2
            assert all(r["resolved_at"] is not None and r["duration_sec"] >= 6 * 3600 and r["recovery_notified"] is True for r in resolved_hist)

            # Next scan after recovery -> ZERO extra recovery notifications!
            sc_after_rec = await sup2.proactive_engine.scan_and_act(
                home_state=hs_rec,
                now_ts=(rec_dt + datetime.timedelta(minutes=5)).timestamp(),
                allow_llm_reasoning=False,
            )
            assert sc_after_rec["notifications_sent"] == 0
            assert len(zalo_log2) == zalo_before_rec + 2

            # Admin API verification: mute entity, customize stale threshold & severity, inspect excluded list
            app = FastAPI()
            app.include_router(router)
            app.state.supervisor = sup2
            with TestClient(app) as client:
                r_ov = client.get("/monitoring/overview")
                assert r_ov.status_code == 200
                assert len(r_ov.json()["recovery_history"]) == 2

                # Mute entity + verify appears in excluded_entities with exact reason
                r_mute = client.post(
                    "/monitoring/entity",
                    json={
                        "entity_id": "sensor.zha_temp_1",
                        "muted": True,
                        "mute_reason": "Cảm biến đang tháo pin bảo trì",
                        "severity": "informational",
                        "stale_threshold_min": 240,
                    },
                )
                assert r_mute.status_code == 200
                excl_after = {e["entity_id"]: e for e in r_mute.json()["overview"]["excluded_entities"]}
                assert excl_after["sensor.zha_temp_1"]["category"] == "muted"
                assert "tháo pin" in excl_after["sensor.zha_temp_1"]["reason"]

                # Update global monitoring config (cooldown + thresholds + domain severity)
                r_cfg = client.post(
                    "/monitoring/config",
                    json={
                        "default_cooldown_sec": 28800,
                        "telemetry_thresholds_min": {"periodic_telemetry": 30, "environment": 180},
                        "domain_severity": {"camera": "critical"},
                    },
                )
                assert r_cfg.status_code == 200
                assert r_cfg.json()["config"]["default_cooldown_sec"] == 28800
                assert r_cfg.json()["config"]["telemetry_thresholds_min"]["periodic_telemetry"] == 30
                assert r_cfg.json()["config"]["domain_severity"]["camera"] == "critical"

                # Reset entity override
                r_del = client.delete("/monitoring/entity/sensor.zha_temp_1")
                assert r_del.status_code == 200
                assert "sensor.zha_temp_1" not in r_del.json()["config"]["muted_entities"]
        finally:
            await sup2.stop()
            await mem2.close()
            await ha2.close()
    finally:
        await mem.close()
        await ha.close()


def test_monitoring_admin_ui_elements_present_in_index_html() -> None:
    """Verify v3.2.0 cleaned up bloated monitoring cards from History tab and exposed clean Zigbee-only selector in Settings."""
    html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
    for removed in (
        'id="monitoring-incidents-card"',
        'id="monitoring-rules-card"',
        'id="monitoring-history-card"',
        'id="monitoring-excluded-card"',
        'id="monitoring-decisions-card"',
    ):
        assert removed not in html, f"Bloated monitoring UI card should be removed: {removed}"
    for marker in (
        'id="app-build-badge"',
        'id="sel-monitoring-mode"',
        'id="zigbee-mon-status"',
        'value="zigbee_only"',
        "/monitoring/config",
    ):
        assert marker in html, f"Missing clean Settings UI element/hook: {marker}"
