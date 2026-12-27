"""P0 Hotfix Regression Tests (v3.1.1) using the exact real-world entity classes reported on 27/12/2026.

Proves deterministically:
1. 10 `unknown` sensors (including door batteries, Frigate Person Last Camera, Object Classification,
   cd_aqara/cd_mijia auxiliary voltages) produce ZERO Zalo notifications (even when unavailable too!).
2. 10 `load_dependent` sensors sitting at constant 0W for 6 hours (including ct_bancongnguyen,
   ct_bep1, ct_bep2, ct_nuocnong_power, appliance plugs) produce ZERO stale alerts.
3. 10 `diagnostic` sensors (even unavailable > 30m) produce ZERO alerts.
4. 1 genuinely `unavailable` security camera is alerted STRICTLY ONCE (critical).
5. 1 genuinely `unavailable` security door sensor is alerted STRICTLY ONCE (critical).
6. Multiple entities in the same integration going offline are grouped into ONE incident & ONE alert.
7. 100 consecutive scan cycles send ZERO duplicate notifications.
8. Two concurrent schedulers racing on the same fault send STRICTLY ONE alert (atomic lock + SQLite UNIQUE).
9. Add-on restart with persisted SQLite DB sends ZERO duplicate alerts for open incidents.
10. Zero-bypass proof: ZaloNotifier blocks direct monitoring dispatch; NotificationGateway blocks missing
    incident_id / unknown / informational / load_dependent stale; ProactiveEngine refuses without IncidentManager;
    structured log contains all 8 required provenance fields; v1->v2 config auto-migration works cleanly;
    `/monitoring/exclusions` CRUD & build_info metadata work end-to-end.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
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
from house_manager.engines.incident_manager import MONITORING_CONFIG_SCHEMA_VERSION, MONITORING_CONFIG_STORAGE_KEY
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notification_gateway import MonitoringNotificationRequest
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.version import APP_VERSION


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _real_world_like_profile() -> dict[str, Any]:
    """Profile configured dynamically (zero hardcoding in core logic) mirroring real HA house structure."""
    return {
        "house": {
            "name": "Test House Real-World Profile",
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_l1_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_voltage": "sensor.inverter_battery_voltage",
                    "battery_power": "sensor.inverter_battery_power",
                    "water_heater_power": "sensor.ct_nuocnong_power",
                },
            },
            "doors": {
                "main_lock": "lock.nguyendn97_outlook_com_operate_lock",
                "exterior_doors": {
                    "binary_sensor.cua_thoathiem_contact": "Cửa thoát hiểm tầng 1",
                    "binary_sensor.cua_bancongnguyen_contact": "Cửa ban công phòng Nguyễn",
                },
            },
        },
        "rooms": {
            "ngoai_that": {
                "name": "Ngoại thất",
                "cameras": ["camera.truoc_cong", "camera.san_xe"],
                "sensors": ["binary_sensor.cua_thoathiem_contact"],
            }
        },
    }


def _make_sup(
    tmp_path: Path,
    monkeypatch,
    db_name: str = "p0.db",
) -> tuple[Supervisor, HARestClient, MemoryEngine, list[dict[str, Any]]]:
    zalo_log: list[dict[str, Any]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/services/zalo_bot/send_message":
            zalo_log.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    cfg_dir = tmp_path / "cfg_p0"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _real_world_like_profile()

    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml"))
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(tmp_path / db_name)
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=1.0)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    return sup, ha, mem, zalo_log


@pytest.mark.asyncio
async def test_v320_default_off_and_zigbee_only_ignores_android_tv_and_random_sensors(
    tmp_path: Path, monkeypatch
) -> None:
    """Prove v3.2.0 default behavior & Zigbee-only option:
    - Default `monitoring_mode == 'off'`: ZERO device offline/stale/unknown incidents or Zalo alerts
      even when Android TV (media_player/remote), buttons, random sensors, unknown sensors, or cameras are offline!
    - `monitoring_mode == 'zigbee_only'`: ONLY physical Zigbee devices showing offline availability
      (`*_availability` = off/offline or ZHA/Z2M device `unavailable`, deduplicated per device) trigger alerts;
      Android TV, buttons, non-Zigbee sensors, unknown entities, and stale sensors are 100% ignored!
    """
    sup, ha, mem, zalo_log = _make_sup(tmp_path, monkeypatch, "v320_zigbee.db")
    await mem.initialize()
    await sup.incident_manager.initialize()
    try:
        assert sup.incident_manager.config["monitoring_mode"] == "off"

        now_dt = datetime.datetime(2026, 12, 27, 22, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        now_utc = now_dt.astimezone(datetime.timezone.utc)
        now_epoch = now_dt.timestamp()
        old_2h = (now_utc - datetime.timedelta(hours=2)).isoformat()

        sup.context_engine.update_entity_metadata(
            {
                "binary_sensor.cua_thoathiem_availability": {"integration": "mqtt", "device_id": "zb_dev_1"},
                "binary_sensor.cua_thoathiem_contact": {"integration": "mqtt", "device_id": "zb_dev_1"},
                "sensor.cua_thoathiem_battery": {"integration": "mqtt", "device_id": "zb_dev_1"},
                "binary_sensor.zha_motion_1": {"integration": "zha", "device_id": "zb_dev_2"},
                "media_player.android_tv": {"integration": "androidtv_remote", "device_id": "tv_1"},
                "remote.android_tv": {"integration": "androidtv_remote", "device_id": "tv_1"},
            }
        )
        sup.context_engine.load_all_states(
            [
                # Android TV powered off -> unavailable (completely normal!)
                {"entity_id": "media_player.android_tv", "state": "unavailable", "last_changed": old_2h, "attributes": {"friendly_name": "Android TV phòng khách"}},
                {"entity_id": "remote.android_tv", "state": "unavailable", "last_changed": old_2h, "attributes": {"friendly_name": "Remote Android TV"}},
                # Unused button & random non-Zigbee sensor & unknown Zigbee entity
                {"entity_id": "button.some_unused_button", "state": "unavailable", "last_changed": old_2h, "attributes": {}},
                {"entity_id": "sensor.camera_server_object_classification", "state": "unknown", "last_changed": old_2h, "attributes": {}},
                {"entity_id": "binary_sensor.cua_nguyen_availability", "state": "unknown", "last_changed": old_2h, "attributes": {}},
                # Physical Zigbee device #1 offline (3 entities on same device_id -> deduplicated to 1 device!)
                {"entity_id": "binary_sensor.cua_thoathiem_availability", "state": "off", "last_changed": old_2h, "attributes": {"friendly_name": "Cửa thoát hiểm Availability"}},
                {"entity_id": "binary_sensor.cua_thoathiem_contact", "state": "unavailable", "last_changed": old_2h, "attributes": {"friendly_name": "Cửa thoát hiểm"}},
                {"entity_id": "sensor.cua_thoathiem_battery", "state": "unavailable", "last_changed": old_2h, "attributes": {"friendly_name": "Pin cửa thoát hiểm"}},
                # Physical Zigbee device #2 online -> healthy!
                {"entity_id": "binary_sensor.zha_motion_1", "state": "off", "last_changed": old_2h, "attributes": {"friendly_name": "Cảm biến chuyển động ZHA"}},
                # Non-Zigbee camera offline
                {"entity_id": "camera.truoc_cong", "state": "unavailable", "last_changed": old_2h, "attributes": {"friendly_name": "Camera trước cổng"}},
            ]
        )

        # 1) Default mode = 'off' -> ZERO incidents, ZERO Zalo alerts!
        hs_off = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=now_dt,
        )
        # Android TV is exempt from offline_entities even in HomeStateModel!
        assert all(o["entity_id"] not in ("media_player.android_tv", "remote.android_tv") for o in hs_off["device_health"]["offline_entities"])
        sc_off = await sup.proactive_engine.scan_and_act(home_state=hs_off, now_ts=now_epoch, allow_llm_reasoning=False)
        assert sc_off["notifications_sent"] == 0
        assert len(zalo_log) == 0
        assert len(await sup.incident_manager.list_incidents(status="open")) == 0

        # 2) Opt-in mode = 'zigbee_only' -> ONLY 1 physical Zigbee device offline is alerted (deduped across 3 entities!),
        #    Android TV, buttons, camera, and unknown availability entity are 100% ignored!
        await sup.incident_manager.update_config({"monitoring_mode": "zigbee_only"})
        hs_zb = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=now_dt,
        )
        assert hs_zb["device_health"]["zigbee_offline_count"] == 1
        assert hs_zb["device_health"]["zigbee_offline_entities"][0]["entity_id"] == "binary_sensor.cua_thoathiem_availability"

        sc_zb = await sup.proactive_engine.scan_and_act(home_state=hs_zb, now_ts=now_epoch, allow_llm_reasoning=False)
        assert sc_zb["notifications_sent"] == 1
        assert len(zalo_log) == 1
        assert "Zigbee" in zalo_log[0]["title"]
        assert "Android TV" not in zalo_log[0]["message"]
        assert "Camera" not in zalo_log[0]["message"]
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_p0_10_unknown_10_load_dependent_10_diagnostic_zero_zalo(
    tmp_path: Path, monkeypatch
) -> None:
    """Prove 10 unknown + 10 load-dependent (0W for 6h) + 10 diagnostic sensors + Frigate Last Camera /
    Object Classification / door batteries / cd_aqara & cd_mijia voltages / ct_bancongnguyen, ct_bep1, ct_bep2
    produce ZERO Zalo notifications — even when unavailable or stale for 6 hours!"""
    sup, ha, mem, zalo_log = _make_sup(tmp_path, monkeypatch, "p0_noise.db")
    await mem.initialize()
    await sup.incident_manager.initialize()
    await sup.incident_manager.update_config({"monitoring_mode": "full"})
    try:
        now_dt = datetime.datetime(2026, 12, 27, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        now_utc = now_dt.astimezone(datetime.timezone.utc)
        now_epoch = now_dt.timestamp()
        fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()
        old_6h = (now_utc - datetime.timedelta(hours=6)).isoformat()

        states: list[dict[str, Any]] = [
            # Healthy core inverter entities
            {"entity_id": "sensor.inverter_pv_total_power", "state": "2800", "last_updated": fresh_iso, "attributes": {"device_class": "power", "unit_of_measurement": "W"}},
            {"entity_id": "sensor.inverter_load_l1_power", "state": "1200", "last_updated": fresh_iso, "attributes": {"device_class": "power", "unit_of_measurement": "W"}},
            {"entity_id": "sensor.inverter_battery", "state": "78", "last_updated": fresh_iso, "attributes": {"device_class": "battery", "unit_of_measurement": "%"}},
            {"entity_id": "sensor.inverter_battery_voltage", "state": "53.2", "last_updated": fresh_iso, "attributes": {"device_class": "voltage", "unit_of_measurement": "V"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "-1500", "last_updated": fresh_iso, "attributes": {"device_class": "power", "unit_of_measurement": "W"}},
            {"entity_id": "camera.truoc_cong", "state": "idle", "attributes": {"friendly_name": "Camera trước cổng"}},
            {"entity_id": "binary_sensor.cua_thoathiem_contact", "state": "off", "attributes": {"device_class": "door"}},
        ]

        # 1) 10 `unknown` sensors (exact real-world culprits!)
        unknown_10 = [
            ("sensor.camera_server_person_last_camera", "Frigate Person Last Camera", {}),
            ("sensor.camera_server_object_classification", "Camera Server Object Classification", {}),
            ("sensor.truoc_cong_object_classification", "Truoc Cong Object Classification", {}),
            ("sensor.san_xe_object_classification", "San Xe Object Classification", {}),
            ("sensor.cua_thoathiem_battery", "Pin cửa thoát hiểm", {"device_class": "battery", "unit_of_measurement": "%"}),
            ("sensor.cua_bancongnguyen_battery", "Pin cửa ban công Nguyễn", {"device_class": "battery", "unit_of_measurement": "%"}),
            ("sensor.cua_nguyen_battery", "Pin cửa phòng Nguyễn", {"device_class": "battery", "unit_of_measurement": "%"}),
            ("sensor.cua_tumtruoc_battery", "Pin cửa tum trước", {"device_class": "battery", "unit_of_measurement": "%"}),
            ("sensor.cd_aqara_battery_voltage", "Điện áp pin cd_aqara", {"device_class": "voltage", "unit_of_measurement": "mV"}),
            ("sensor.cd_mijia_voltage", "Điện áp pin cd_mijia", {"device_class": "voltage", "unit_of_measurement": "mV"}),
        ]
        for eid, fn, extra_a in unknown_10:
            states.append({"entity_id": eid, "state": "unknown", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"friendly_name": fn, **extra_a}})

        # Also test Frigate Last Camera, Object Classification & cd_aqara/cd_mijia when `unavailable` for 6h -> STILL ZERO ZALO!
        unavail_excluded = [
            ("sensor.frigate_person_last_camera", "Frigate Person Last Camera 2", {}),
            ("sensor.phong_khach_object_classification", "Phong Khach Object Classification", {}),
            ("sensor.cd_aqara_aux_voltage", "Điện áp phụ cd_aqara", {"unit_of_measurement": "mV"}),
            ("sensor.cd_mijia_battery_voltage", "Điện áp phụ cd_mijia", {"unit_of_measurement": "mV"}),
        ]
        for eid, fn, extra_a in unavail_excluded:
            states.append({"entity_id": eid, "state": "unavailable", "last_changed": old_6h, "last_updated": old_6h, "attributes": {"friendly_name": fn, **extra_a}})

        # 2) 10 `load_dependent` power/current sensors sitting at constant 0W for 6 hours!
        load_10 = [
            ("sensor.ct_bancongnguyen_power", "Công suất ct_bancongnguyen"),
            ("sensor.ct_bep1_power", "Công suất ct_bep1"),
            ("sensor.ct_bep2_power", "Công suất ct_bep2"),
            ("sensor.ct_nuocnong_power", "Công suất bình nước nóng"),
            ("sensor.ct_maygiat_power", "Công suất máy giặt"),
            ("sensor.ct_maysay_power", "Công suất máy sấy"),
            ("sensor.ct_lovisong_power", "Công suất lò vi sóng"),
            ("sensor.ct_tulanh_power", "Công suất tủ lạnh"),
            ("sensor.ct_bancongnguyen_current", "Dòng điện ct_bancongnguyen"),
            ("sensor.ct_bep1_current", "Dòng điện ct_bep1"),
        ]
        for eid, fn in load_10:
            dc = "current" if eid.endswith("_current") else "power"
            unit = "A" if dc == "current" else "W"
            states.append({
                "entity_id": eid,
                "state": "0",
                "last_changed": old_6h,
                "last_updated": old_6h,
                "attributes": {"friendly_name": fn, "device_class": dc, "unit_of_measurement": unit},
            })

        # 3) 10 `diagnostic` sensors unavailable for 6 hours!
        for i in range(1, 11):
            states.append({
                "entity_id": f"sensor.device_{i}_linkquality",
                "state": "unavailable",
                "last_changed": old_6h,
                "last_updated": old_6h,
                "attributes": {"friendly_name": f"Linkquality {i}", "entity_category": "diagnostic"},
            })

        sup.context_engine.load_all_states(states)
        sup.context_engine.record_telemetry_refresh(
            requested_entities=[
                "sensor.inverter_pv_total_power",
                "sensor.inverter_load_l1_power",
                "sensor.inverter_battery",
                "sensor.inverter_battery_voltage",
                "sensor.inverter_battery_power",
            ],
            live_last_reported={
                "sensor.inverter_pv_total_power": fresh_iso,
                "sensor.inverter_load_l1_power": fresh_iso,
                "sensor.inverter_battery": fresh_iso,
                "sensor.inverter_battery_voltage": fresh_iso,
                "sensor.inverter_battery_power": fresh_iso,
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

        assert dh["critical_offline_count"] == 0, f"Unexpected critical offline: {dh['critical_offline_entities']}"
        assert dh["stale_count"] == 0, f"Unexpected stale entities: {dh['stale_entities']}"
        assert dh["unknown_count"] == 10

        scan = await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=now_epoch, allow_llm_reasoning=False)
        assert scan["notifications_sent"] == 0
        assert len(zalo_log) == 0, f"MUST send 0 Zalo alerts, got: {zalo_log}"
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_p0_security_camera_door_grouping_100_scans_2_concurrent_schedulers_and_restart(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """Prove:
    - 1 security camera truly `unavailable` -> alerted STRICTLY ONCE (critical).
    - 1 security door sensor truly `unavailable` -> alerted STRICTLY ONCE (critical).
    - 3 entities of same integration offline -> grouped into ONE incident & ONE alert.
    - 100 consecutive scans -> ZERO duplicate alerts.
    - 2 concurrent schedulers racing on a new outage -> STRICTLY ONE alert (atomic lock + UNIQUE index).
    - Full add-on restart -> ZERO duplicate alerts for open incidents.
    - Structured log contains all 8 required provenance fields!
    """
    db_name = "p0_lifecycle.db"
    sup, ha, mem, zalo_log = _make_sup(tmp_path, monkeypatch, db_name)
    await mem.initialize()
    await sup.incident_manager.initialize()
    await sup.incident_manager.update_config({"monitoring_mode": "full"})

    base_dt = datetime.datetime(2026, 12, 27, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    base_utc = base_dt.astimezone(datetime.timezone.utc)
    base_epoch = base_dt.timestamp()
    down_since = (base_utc - datetime.timedelta(minutes=30)).isoformat()

    meta_map = {
        "camera.truoc_cong": {"config_entry_id": "ce_cam_1", "integration": "frigate_cam1", "area": "Trước cổng"},
        "binary_sensor.cua_thoathiem_contact": {"config_entry_id": "ce_door_1", "integration": "zigbee_door1", "area": "Tầng 1"},
        "binary_sensor.zha_cua_1": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 2"},
        "binary_sensor.zha_cua_2": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 2"},
        "sensor.zha_temp_2": {"config_entry_id": "ce_zha", "integration": "zha", "area": "Tầng 2"},
    }
    down_states = [
        {"entity_id": "camera.truoc_cong", "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": "Camera trước cổng"}},
        {"entity_id": "binary_sensor.cua_thoathiem_contact", "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": "Cửa thoát hiểm tầng 1", "device_class": "door"}},
        {"entity_id": "binary_sensor.zha_cua_1", "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": "Cửa ZHA 1", "device_class": "door"}},
        {"entity_id": "binary_sensor.zha_cua_2", "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": "Cửa ZHA 2", "device_class": "door"}},
        {"entity_id": "sensor.zha_temp_2", "state": "unavailable", "last_changed": down_since, "attributes": {"friendly_name": "Nhiệt độ ZHA 2", "device_class": "temperature"}},
    ]

    try:
        sup.context_engine.update_entity_metadata(meta_map)
        sup.context_engine.load_all_states(down_states)
        hs0 = sup.context_engine.build_home_state(
            ha_connected=True,
            monitoring_config=sup.incident_manager.config,
            now_dt=base_dt,
        )

        # 1) Race TWO concurrent schedulers on the exact same brand-new faults!
        with caplog.at_level(logging.INFO, logger="house_manager.engines.notification_gateway"):
            res_a, res_b = await asyncio.gather(
                sup.proactive_engine.scan_and_act(home_state=hs0, now_ts=base_epoch, allow_llm_reasoning=False),
                sup.proactive_engine.scan_and_act(home_state=hs0, now_ts=base_epoch, allow_llm_reasoning=False),
            )

        # Total notifications across BOTH racing schedulers MUST be strictly 3:
        #   1 for camera.truoc_cong (critical),
        #   1 for binary_sensor.cua_thoathiem_contact (critical),
        #   1 grouped incident for ZHA (3 entities -> 1 incident)!
        assert (res_a["notifications_sent"] + res_b["notifications_sent"]) == 3
        assert len(zalo_log) == 3

        open_incs = await sup.incident_manager.list_incidents(status="open")
        assert len(open_incs) == 3
        by_type = sorted(i["incident_type"] for i in open_incs)
        assert by_type == ["integration_disconnected", "unavailable", "unavailable"]

        # Verify structured audit logs contain EVERY required provenance field!
        gw_logs = [r.message for r in caplog.records if "MONITORING_NOTIFY" in r.message and "decision=sent" in r.message]
        assert len(gw_logs) == 3
        for line in gw_logs:
            for field in (
                "entity_id=",
                "incident_id=",
                "classification=",
                "severity=",
                "sensor_profile=",
                "source_module=",
                "reason=",
                f"version={APP_VERSION}",
                "commit=",
            ):
                assert field in line, f"Missing required log field {field!r} in: {line}"

        # 2) 100 consecutive scans over 3 hours -> ZERO duplicate alerts!
        for i in range(1, 101):
            ts_i = base_epoch + i * 90.0  # every 90s -> 150 min total (< 6h cooldown)
            dt_i = base_dt + datetime.timedelta(seconds=i * 90)
            hs_i = sup.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup.incident_manager.config,
                now_dt=dt_i,
            )
            sc_i = await sup.proactive_engine.scan_and_act(home_state=hs_i, now_ts=ts_i, allow_llm_reasoning=False)
            assert sc_i["notifications_sent"] == 0
        assert len(zalo_log) == 3
        assert len(await sup.incident_manager.list_incidents(status="open")) == 3

        # 3) Full add-on restart -> ZERO duplicate alerts!
        await sup.stop()
        await mem.close()
        await ha.close()

        sup2, ha2, mem2, zalo_log2 = _make_sup(tmp_path, monkeypatch, db_name)
        await mem2.initialize()
        await sup2.incident_manager.initialize()
        try:
            sup2.context_engine.update_entity_metadata(meta_map)
            sup2.context_engine.load_all_states(down_states)
            dt_r = base_dt + datetime.timedelta(hours=4)
            hs_r = sup2.context_engine.build_home_state(
                ha_connected=True,
                monitoring_config=sup2.incident_manager.config,
                now_dt=dt_r,
            )
            sc_r = await sup2.proactive_engine.scan_and_act(
                home_state=hs_r,
                now_ts=dt_r.timestamp(),
                allow_llm_reasoning=False,
            )
            assert sc_r["notifications_sent"] == 0
            assert len(zalo_log2) == 0
            assert len(await sup2.incident_manager.list_incidents(status="open")) == 3
        finally:
            await sup2.stop()
            await mem2.close()
            await ha2.close()
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_p0_zero_bypass_schema_v2_migration_exclusions_api_and_build_info(
    tmp_path: Path, monkeypatch
) -> None:
    """Prove:
    - Direct monitoring bypass on ZaloNotifier.send() is HARD-BLOCKED.
    - NotificationGateway HARD-BLOCKS missing incident_id, unknown, informational, and load_dependent stale.
    - ProactiveEngine NEVER bypasses when incident_manager is missing.
    - Legacy v3.1.0 SQLite monitoring_config (schema v1 with sensor=warning) auto-migrates to schema v2.
    - `/health`, `/monitoring/overview`, `POST /monitoring/exclusions`, `DELETE /monitoring/exclusions/{id}` & UI hooks work.
    """
    db_name = "p0_bypass.db"
    sup, ha, mem, zalo_log = _make_sup(tmp_path, monkeypatch, db_name)
    await mem.initialize()

    # Seed legacy v3.1.0 schema v1 monitoring_config with noisy sensor=warning BEFORE IncidentManager initializes!
    await mem.save_house_profile(
        MONITORING_CONFIG_STORAGE_KEY,
        {
            "default_cooldown_sec": 21600,
            "domain_severity": {"sensor": "warning", "binary_sensor": "warning", "switch": "warning", "camera": "warning"},
            "muted_entities": {"sensor.user_custom_muted": "Giữ nguyên mute cũ"},
        },
    )
    await sup.incident_manager.initialize()
    try:
        # 1) Verify schema v1 -> v3 auto-migration preserved user mutes, defaulted monitoring_mode='off', AND tightened noisy defaults!
        cfg = sup.incident_manager.config
        assert cfg["config_schema_version"] == MONITORING_CONFIG_SCHEMA_VERSION
        assert cfg["monitoring_mode"] == "off"
        assert cfg["domain_severity"]["sensor"] == "informational"
        assert cfg["domain_severity"]["binary_sensor"] == "informational"
        assert cfg["domain_severity"]["switch"] == "informational"
        assert cfg["domain_severity"]["camera"] == "critical"
        assert "sensor.user_custom_muted" in cfg["muted_entities"]
        assert len(cfg["excluded_patterns"]) >= 8

        # 2) Direct bypass attempt on ZaloNotifier.send() for monitoring scenario MUST be blocked!
        bypass1 = await sup.notifier.send(
            title="Bypass test",
            message="Trying to bypass IncidentManager",
            scenario="proactive_critical_offline",
        )
        bypass2 = await sup.notifier.send(
            title="Bypass test 2",
            message="Trying to bypass with topic",
            topic_key="inc:fake:open",
        )
        assert bypass1 is False
        assert bypass2 is False
        assert len(zalo_log) == 0

        # 3) NotificationGateway hard-blocks invalid / forbidden dispatches and records blocked decisions!
        gw = sup.notification_gateway
        for bad_req in (
            MonitoringNotificationRequest(
                incident_id="",
                fingerprint="fp1",
                entity_ids=["sensor.x"],
                entity_names=["X"],
                classification="unavailable",
                severity="critical",
                sensor_profile="security",
                source_module="rogue",
                reason="bypass",
                title="T",
                message="M",
            ),
            MonitoringNotificationRequest(
                incident_id="inc_1",
                fingerprint="fp2",
                entity_ids=["sensor.cua_battery"],
                entity_names=["Pin cửa"],
                classification="unknown",
                severity="critical",
                sensor_profile="event_driven",
                source_module="test",
                reason="unknown_should_never_zalo",
                title="T",
                message="M",
            ),
            MonitoringNotificationRequest(
                incident_id="inc_2",
                fingerprint="fp3",
                entity_ids=["sensor.ct_bep1_power"],
                entity_names=["Công suất bếp 1"],
                classification="stale_telemetry",
                severity="warning",
                sensor_profile="load_dependent",
                source_module="test",
                reason="load_dependent_stale",
                title="T",
                message="M",
            ),
            MonitoringNotificationRequest(
                incident_id="inc_3",
                fingerprint="fp4",
                entity_ids=["sensor.random"],
                entity_names=["Random"],
                classification="unavailable",
                severity="informational",
                sensor_profile="general",
                source_module="test",
                reason="info_only",
                title="T",
                message="M",
            ),
        ):
            assert await gw.dispatch_monitoring(bad_req) is False
        assert len(zalo_log) == 0
        assert gw.get_stats()["blocked"] == 4

        # 4) Verify REST API `/health`, `/monitoring/overview`, and `/monitoring/exclusions` CRUD
        app = FastAPI()
        app.include_router(router)
        app.state.supervisor = sup
        with TestClient(app) as client:
            rh = client.get("/health")
            assert rh.status_code == 200
            assert rh.json()["version"] == APP_VERSION
            assert rh.json()["build_info"]["commit_sha"]

            rov = client.get("/monitoring/overview")
            assert rov.status_code == 200
            ov = rov.json()
            assert ov["build_info"]["version"] == APP_VERSION
            assert len(ov["notification_decisions"]) >= 4

            radd = client.post(
                "/monitoring/exclusions",
                json={
                    "pattern": "*custom_noisy_plug*",
                    "match_on": "both",
                    "scope": "no_zalo",
                    "reason": "Ổ cắm thử nghiệm không gửi Zalo",
                },
            )
            assert radd.status_code == 200
            rules = radd.json()["config"]["excluded_patterns"]
            added = [r for r in rules if r["pattern"] == "*custom_noisy_plug*"]
            assert len(added) == 1

            rdel = client.delete(f"/monitoring/exclusions/{added[0]['id']}")
            assert rdel.status_code == 200
            assert all(r["pattern"] != "*custom_noisy_plug*" for r in rdel.json()["config"]["excluded_patterns"])

        # 5) Verify clean v3.2.0 Web UI: bloated monitoring cards removed, clean Settings Zigbee selector & build badge present
        html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
        for removed in ('id="monitoring-incidents-card"', 'id="monitoring-rules-card"', 'id="monitoring-decisions-card"'):
            assert removed not in html, f"Bloated card should be removed: {removed}"
        for marker in (
            'id="app-build-badge"',
            'id="sel-monitoring-mode"',
            'id="zigbee-mon-status"',
            "/monitoring/config",
        ):
            assert marker in html, f"Missing UI marker: {marker}"
    finally:
        await mem.close()
        await ha.close()


def test_web_ui_js_runtime_poll_all_executes_without_reference_errors() -> None:
    """Execute the real embedded <script> from index.html in Node.js with rich live payloads
    (open incidents, recovery history, notification decisions, exclusions, pending approvals)
    to prove pollAll() NEVER throws ReferenceError (like undefined escHtml) or falsely shows 'Đang kết nối lại...'."""
    import re
    import shutil
    import subprocess
    import tempfile

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to verify Web UI JS runtime execution"

    html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL | re.IGNORECASE)
    assert scripts, "No <script> block in index.html"
    js_code = "\n".join(scripts)

    # Extract all HTML element IDs present in index.html so getElementById matches the real DOM
    html_ids = sorted(set(re.findall(r'id="([^"]+)"', html)))

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const scriptSrc = fs.readFileSync(process.argv[2], 'utf8');
const htmlIds = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const appVersion = process.argv[4];

function makeEl(id) {
  return {
    id,
    tagName: 'DIV',
    value: '',
    checked: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    className: '',
    title: '',
    dataset: {},
    style: {},
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    addEventListener() {},
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    appendChild() {},
    remove() {},
    closest() { return null; },
    scrollIntoView() {},
    querySelector() { return makeEl('sub'); },
    querySelectorAll() { return []; },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fill() {},
        arc() {}, fillText() {}, createLinearGradient() { return { addColorStop() {} }; },
        measureText() { return { width: 10 }; }, save() {}, restore() {}, setLineDash() {},
      };
    },
    getBoundingClientRect() { return { width: 400, height: 200 }; },
  };
}

const domMap = new Map();
for (const id of htmlIds) domMap.set(id, makeEl(id));

const payloads = {
  '/gui/meta': {
    version: appVersion,
    build_info: { version: appVersion, commit_sha: 'abc1234', pid: 1, db_path: '/data/house_manager.db' },
    is_ha_addon: true,
    house_name: 'Test Home',
    energy_system: { pv_peak_w: 8680, battery_kwh: 16, max_discharge_w: 3000, inverter: 'Senergy' },
    energy_limits: { inverter_rated_power_w: 6000 },
    zalo_enabled: true,
    monitoring_mode: 'off',
    butler_voice: { use_ai_generation: true, style: 'warm_family' },
    camera_labels: {},
    friendly_names: {},
    members: {},
    member_profiles: {},
  },
  '/health': {
    status: 'ok',
    version: appVersion,
    commit_sha: 'abc1234',
    mode: 'full_auto',
    kill_switch: { enabled: false },
    ha_ws_connected: true,
    ai_healthy: true,
    ai_using_fallback: false,
    ai_active_provider: 'ai_proxy_router',
    ai_model: 'auto-ai',
    uptime_sec: 120,
    entity_count: 150,
    zalo_enabled: true,
  },
  '/context': {
    local_time: '21:55',
    energy_summary: {
      pv_total_power: { state: '1500', unit: 'W' },
      load_power: { state: '900', unit: 'W' },
      battery_soc: { state: '80', unit: '%' },
      battery_voltage: { state: '53.1', unit: 'V' },
      battery_power_w: { state: -600, flow: 'charging' },
      grid_voltage: { state: '229', unit: 'V' },
      grid_frequency: { state: '50.0', unit: 'Hz' },
      today_pv: { state: '12.5', unit: 'kWh' },
      today_load: { state: '9.2', unit: 'kWh' },
    },
    presence: [],
    rooms: {},
    devices: { lights: [], fans: [], climates: [], covers: [] },
    climate_details: { units: [] },
    fan_details: [],
    active_devices: [],
  },
  '/decisions?limit=25': { decisions: [] },
  '/actions?limit=25': { actions: [] },
  '/utilities/status': { features: {}, custom_utilities: [], rooms: {}, maintenance: [], camera_occupancy_zones: [] },
  '/approvals?status=pending&limit=10': {
    items: [{
      id: 'appr_1',
      status: 'pending',
      summary: 'Tăng điều hòa +1°C tiết kiệm điện',
      risk_tier: 'MEDIUM_HABIT',
      expires_at: Date.now() / 1000 + 1800,
      actions: [{ domain: 'climate', service: 'set_temperature', entity_id: 'climate.ac_1' }],
    }],
  },
  '/monitoring/overview': {
    build_info: { version: appVersion, commit_sha: 'abc1234', pid: 42, db_path: '/data/house_manager.db' },
    open_counts: { critical: 1, warning: 0, informational: 1, total: 2 },
    telemetry_health: { conclusion: 'healthy', stale_check_status: 'ok' },
    config: {
      default_cooldown_sec: 21600,
      telemetry_thresholds_min: { periodic_telemetry: 15, environment: 120 },
      domain_severity: { sensor: 'informational', lock: 'critical' },
      entity_overrides: { 'sensor.foo': { muted: true, severity: 'informational' } },
      excluded_patterns: [{ id: 'excl_1', pattern: '*last_camera*', scope: 'no_zalo', reason: 'Last Camera' }],
    },
    open_incidents: [{
      incident_id: 'inc_1',
      severity: 'critical',
      incident_type: 'unavailable',
      verification_status: 'verified',
      duration_text: '20 phút',
      started_at: Date.now() / 1000 - 1200,
      notified_count: 1,
      title: 'Thiết bị trọng yếu mất kết nối',
      summary: 'Camera trước cổng unavailable',
      entity_ids: ['camera.truoc_cong'],
    }],
    recovery_history: [{
      started_at: Date.now() / 1000 - 3600,
      resolved_at: Date.now() / 1000 - 1800,
      duration_text: '30 phút',
      severity: 'warning',
      title: 'Phục hồi cảm biến',
      entity_names: ['Cảm biến 1'],
      recovery_notified: true,
    }],
    notification_decisions: [{
      ts: Date.now() / 1000 - 60,
      decision: 'blocked',
      entity_id: 'sensor.cua_battery',
      incident_id: 'inc_2',
      classification: 'unknown',
      severity: 'informational',
      sensor_profile: 'event_driven',
      source_module: 'proactive_engine',
      reason: 'classification_forbidden_for_zalo:unknown',
      version: appVersion,
      commit_sha: 'abc1234',
    }],
    excluded_entities: [{
      entity_id: 'sensor.ct_bep1_power',
      name: 'Công suất bếp 1',
      category: 'load_dependent',
      reason: 'Phụ thuộc tải',
    }],
  },
};

const consoleErrors = [];
const sandbox = {
  window: {
    location: { pathname: '/' },
    addEventListener() {},
    matchMedia() { return { matches: false, addEventListener() {} }; },
    devicePixelRatio: 1,
  },
  document: {
    hidden: false,
    getElementById(id) { return domMap.get(id) || null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {},
    body: makeEl('body'),
  },
  localStorage: { getItem() { return null; }, setItem() {} },
  navigator: {},
  console: {
    log() {},
    warn() {},
    error(...args) { consoleErrors.push(args.map(a => (a && a.stack) ? a.stack : String(a)).join(' ')); },
  },
  fetch: async (url) => {
    const clean = String(url).replace(/^\/+/, '/');
    const data = payloads[clean];
    if (!data) return { ok: true, status: 200, statusText: 'OK', json: async () => ({}) };
    return { ok: true, status: 200, statusText: 'OK', json: async () => data };
  },
  setInterval() { return 1; },
  clearInterval() {},
  setTimeout(fn) { return 1; },
  clearTimeout() {},
  confirm() { return true; },
  prompt() { return 'test'; },
  Blob: class {},
  URL: { createObjectURL() { return 'blob:1'; }, revokeObjectURL() {} },
  Date, Math, JSON, Number, String, Boolean, Array, Object, Promise, RegExp, Error, Map, Set,
  encodeURIComponent, decodeURIComponent, parseFloat, parseInt, isNaN, isFinite,
};
sandbox.globalThis = sandbox;
sandbox.window.window = sandbox.window;

vm.createContext(sandbox);
vm.runInContext(scriptSrc, sandbox, { filename: 'index.html' });

// Wait briefly for init() -> pollAll(true) promise microtasks to flush
setTimeout(() => {
  const statusTxt = (domMap.get('sidebar-status-text') || {}).textContent;
  const buildBadge = (domMap.get('app-build-badge') || {}).textContent;
  const monSelVal = (domMap.get('sel-monitoring-mode') || {}).value;
  const apprHtml = (domMap.get('pending-approvals-list') || {}).innerHTML;

  if (consoleErrors.length > 0) {
    console.error('CONSOLE ERRORS DETECTED:', consoleErrors.join('\n'));
    process.exit(2);
  }
  if (!statusTxt || statusTxt.includes('Đang kết nối lại')) {
    console.error('BAD SIDEBAR STATUS:', statusTxt);
    process.exit(3);
  }
  if (!buildBadge.includes(appVersion)) {
    console.error('BAD BUILD BADGE:', buildBadge);
    process.exit(4);
  }
  if (monSelVal !== 'off' || !apprHtml.includes('appr_1')) {
    console.error('RENDER INCOMPLETE:', { monSelVal, apprHtml });
    process.exit(5);
  }
  process.stdout.write(`JS_RUNTIME_OK status="${statusTxt}" badge="${buildBadge}" mode="${monSelVal}"\n`);
  process.exit(0);
}, 150);
"""

    with tempfile.TemporaryDirectory() as td:
        js_p = Path(td) / "app.js"
        ids_p = Path(td) / "ids.json"
        h_p = Path(td) / "harness.js"
        js_p.write_text(js_code, encoding="utf-8")
        ids_p.write_text(json.dumps(html_ids), encoding="utf-8")
        h_p.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(h_p), str(js_p), str(ids_p), APP_VERSION],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"Web UI JS runtime failed (rc={proc.returncode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        assert "JS_RUNTIME_OK" in proc.stdout

