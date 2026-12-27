"""Comprehensive unit & regression tests for Stage 3 – Commit 1 (HomeStateModel, /api/template, and hardening)."""

from __future__ import annotations

import asyncio
import datetime
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.home_state_model import HomeStateModel, select_telemetry_entities_for_template
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.main import create_app


def _sample_house_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà mẫu Đà Nẵng",
            "climate_region": "tropical_central",
            "members": {
                "person.nguyen": "Nguyễn",
                "person.thu": "Chị Thư",
                "person.thuan": "Mẹ Thuận",
                "person.uyen": "Chị Uyên",
            },
            "member_profiles": {
                "person.nguyen": {"name": "Nguyễn", "role": "Chủ nhà", "room": "phong_ngu_nguyen"},
                "person.thu": {"name": "Thư", "role": "Vợ chủ nhà", "room": "phong_ngu_nguyen"},
                "person.thuan": {"name": "Mẹ Thuận", "role": "Mẹ chủ nhà", "room": "phong_ngu_bo_me"},
                "person.uyen": {"name": "Chị Uyên", "role": "Chị chủ nhà", "room": "phong_ngu_uyen"},
            },
            "friendly_names": {
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "climate.ac_bome": "Điều hòa phòng Bố Mẹ",
                "climate.ac_uyen": "Điều hòa phòng Uyên",
                "climate.ac_duphong": "Điều hòa phòng Dự Phòng",
                "light.pk": "Đèn phòng khách",
                "light.den_cong": "Đèn cổng",
                "binary_sensor.cua_so_bome": "Cửa sổ phòng Bố Mẹ",
                "binary_sensor.cua_thoathiem": "Cửa thoát hiểm",
                "sensor.inverter_pv_total_power": "Công suất PV",
                "sensor.inverter_battery": "Pin lưu trữ",
                "switch.ct_nuocnong": "Bình nước nóng",
            },
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "pv_peak_w": 8680,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "grid_voltage": "sensor.inverter_grid_voltage",
                    "today_pv": "sensor.inverter_today_pv",
                    "today_load": "sensor.inverter_today_load",
                    "offgrid_shed": "input_boolean.offgrid_shed",
                    "water_heater_power": "sensor.ct_nuocnong_power",
                },
            },
            "doors": {
                "main_lock": "lock.main_door",
                "fridge_door": "binary_sensor.tu_lanh_door",
                "exterior_doors": {
                    "binary_sensor.cua_thoathiem": "Cửa thoát hiểm",
                    "binary_sensor.cua_so_bome": "Cửa sổ phòng Bố Mẹ",
                },
                "sheltered_doors": [],
                "exterior_security_lights": ["light.den_cong"],
            },
            "weather_and_rain": {"weather_entity": "weather.danang"},
            "routines_entities": {
                "monitored_appliances": [
                    {"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"},
                ]
            },
        },
        "rooms": {
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen", "person.thu"],
                "presence_sensors": ["binary_sensor.cd_wc_nguyen"],
                "climates": ["climate.ac_nguyen"],
                "lights": ["light.nguyen"],
            },
            "phong_ngu_bo_me": {
                "name": "Phòng ngủ Bố Mẹ",
                "members": ["person.thuan"],
                "presence_sensors": ["binary_sensor.cd_wc_bome"],
                "climates": ["climate.ac_bome"],
                "sensors": ["binary_sensor.cua_so_bome"],
            },
            "phong_ngu_uyen": {
                "name": "Phòng ngủ Uyên",
                "members": ["person.uyen"],
                "climates": ["climate.ac_uyen"],
            },
            "phong_ngu_du_phong": {
                "name": "Phòng ngủ Dự Phòng",
                "members": [],
                "climates": ["climate.ac_duphong"],
            },
            "bep": {
                "name": "Bếp",
                "lights": ["light.bep"],
                "sensors": ["binary_sensor.tu_lanh_door"],
            },
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk"],
                "sensors": ["binary_sensor.pk_person_occupancy"],
            },
        },
    }


def test_room_occupancy_never_infers_room_from_person_home_and_supports_esp32() -> None:
    """Regression #1: person.* == home is house-level ONLY; never marks bedroom occupied without room sensor/guest/ESP32."""
    hp = _sample_house_profile()
    now_dt = datetime.datetime(2026, 12, 27, 20, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))

    # 1. All 4 family members are home, ZERO room sensors active -> house has 4 people home,
    #    yet EVERY bedroom without active sensor/guest MUST report occupancy_status == "unknown"!
    states_all_home: dict[str, dict[str, Any]] = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "person.thu": {"entity_id": "person.thu", "state": "home", "attributes": {}},
        "person.thuan": {"entity_id": "person.thuan", "state": "home", "attributes": {}},
        "person.uyen": {"entity_id": "person.uyen", "state": "home", "attributes": {}},
        "binary_sensor.cd_wc_nguyen": {"entity_id": "binary_sensor.cd_wc_nguyen", "state": "off", "attributes": {"device_class": "presence"}},
        "binary_sensor.cd_wc_bome": {"entity_id": "binary_sensor.cd_wc_bome", "state": "off", "attributes": {"device_class": "presence"}},
        "binary_sensor.pk_person_occupancy": {"entity_id": "binary_sensor.pk_person_occupancy", "state": "on", "attributes": {"device_class": "occupancy"}},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26}},
    }
    hs = HomeStateModel.build(states_all_home, hp, now_dt=now_dt)
    assert hs["presence"]["people_home_count"] == 4
    assert hs["presence"]["family_home"] is True
    # Only Phòng khách has an active room-level sensor -> occupied (confirmed)
    assert hs["rooms"]["phong_khach"]["occupancy_status"] == "occupied"
    assert hs["rooms"]["phong_khach"]["occupancy_confidence"] == "confirmed"
    # Bedrooms have members home in zone.home, but NO room-level sensor active -> MUST be "unknown" (NOT occupied, NOT empty!)
    for rid in ("phong_ngu_nguyen", "phong_ngu_bo_me", "phong_ngu_uyen", "phong_ngu_du_phong", "bep"):
        assert hs["rooms"][rid]["occupancy_status"] == "unknown", f"{rid} falsely inferred occupancy!"
    assert hs["rooms"]["phong_ngu_nguyen"]["members_home"] == ["Nguyễn", "Chị Thư"]
    assert hs["rooms"]["phong_ngu_nguyen"]["all_owners_away"] is False
    # Never falsely triggers ac_in_empty_rooms while owner is home!
    assert hs["anomalies"]["ac_in_empty_rooms"] == []

    # 2. All owners of Phòng ngủ Nguyễn are away & sensors off & no guest -> empty (inferred_owners_away), AC flagged!
    states_away = dict(states_all_home)
    states_away["person.nguyen"] = {"entity_id": "person.nguyen", "state": "not_home", "attributes": {}}
    states_away["person.thu"] = {"entity_id": "person.thu", "state": "not_home", "attributes": {}}
    hs_away = HomeStateModel.build(states_away, hp, room_guests={"phong_ngu_nguyen": False}, now_dt=now_dt)
    assert hs_away["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "empty"
    assert hs_away["rooms"]["phong_ngu_nguyen"]["occupancy_confidence"] == "inferred_owners_away"
    assert hs_away["rooms"]["phong_ngu_nguyen"]["all_owners_away"] is True
    assert [a["entity_id"] for a in hs_away["anomalies"]["ac_in_empty_rooms"]] == ["climate.ac_nguyen"]

    # 3. Guest mode overrides empty -> occupied (guest_override), protects AC!
    hs_guest = HomeStateModel.build(states_away, hp, room_guests={"phong_ngu_nguyen": True}, now_dt=now_dt)
    assert hs_guest["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "occupied"
    assert hs_guest["rooms"]["phong_ngu_nguyen"]["occupancy_confidence"] == "guest_override"
    assert hs_guest["anomalies"]["ac_in_empty_rooms"] == []

    # 4. Presence sensor ON confirms occupied even when owners away
    states_pres = dict(states_away)
    states_pres["binary_sensor.cd_wc_nguyen"] = {"entity_id": "binary_sensor.cd_wc_nguyen", "state": "on", "attributes": {"device_class": "presence"}}
    hs_pres = HomeStateModel.build(states_pres, hp, now_dt=now_dt)
    assert hs_pres["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "occupied"
    assert hs_pres["rooms"]["phong_ngu_nguyen"]["occupancy_confidence"] == "confirmed"

    # 5. Future ESP32 / BLE room tracking (ESPresense / Bermuda style & per-room binary tracker)
    hp_esp32 = _sample_house_profile()
    hp_esp32["house"]["room_presence_trackers"] = {
        "person.thuan": "sensor.espresense_thuan",
    }
    hp_esp32["rooms"]["phong_ngu_nguyen"]["room_trackers"] = ["binary_sensor.esp32_phong_nguyen_ble"]
    states_esp32 = dict(states_all_home)
    states_esp32["binary_sensor.pk_person_occupancy"] = {"entity_id": "binary_sensor.pk_person_occupancy", "state": "off", "attributes": {"device_class": "occupancy"}}
    states_esp32["sensor.espresense_thuan"] = {"entity_id": "sensor.espresense_thuan", "state": "phong_khach", "attributes": {}}
    states_esp32["binary_sensor.esp32_phong_nguyen_ble"] = {"entity_id": "binary_sensor.esp32_phong_nguyen_ble", "state": "on", "attributes": {}}
    hs_esp = HomeStateModel.build(states_esp32, hp_esp32, now_dt=now_dt)
    assert hs_esp["rooms"]["phong_khach"]["occupancy_status"] == "occupied"
    assert hs_esp["rooms"]["phong_khach"]["room_tracker_occupants"][0]["person_entity_id"] == "person.thuan"
    assert hs_esp["rooms"]["phong_ngu_bo_me"]["occupancy_status"] == "unknown"  # Mẹ Thuận is tracked in Phòng khách, not bedroom!
    assert hs_esp["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "occupied"
    assert hs_esp["rooms"]["phong_ngu_nguyen"]["occupancy_confidence"] == "confirmed"


def test_exact_device_counts_managed_scope_group_dedup_and_consistency() -> None:
    """Regression #2: exclude groups, diagnostic/unmanaged entities, avoid double-counting, and guarantee exact totals."""
    hp = _sample_house_profile()
    # Add 28 managed lights to a room so we also prove zero [:25] truncation
    hp["rooms"]["hanh_lang"] = {
        "name": "Hành lang",
        "lights": [f"light.hl_{i}" for i in range(1, 29)],
    }
    hp["house"]["excluded_entities"] = ["light.hl_28"]
    now_dt = datetime.datetime(2026, 12, 27, 13, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)

    states: dict[str, dict[str, Any]] = {
        # Managed lights: 27 hl + pk + nguyen + den_cong = 30 ON, bep = 1 OFF, hl_28 excluded, plus 1 unavailable? Let's make hl_27 unavailable
        **{f"light.hl_{i}": {"entity_id": f"light.hl_{i}", "state": "on", "attributes": {}} for i in range(1, 27)},
        "light.hl_27": {"entity_id": "light.hl_27", "state": "unavailable", "attributes": {}},
        "light.hl_28": {"entity_id": "light.hl_28", "state": "on", "attributes": {}},  # explicitly excluded
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
        "light.nguyen": {"entity_id": "light.nguyen", "state": "on", "attributes": {}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "on", "attributes": {}},
        "light.bep": {"entity_id": "light.bep", "state": "off", "attributes": {}},
        # GROUP entity -> MUST be excluded from physical light count (no double counting!)
        "light.all_lights": {
            "entity_id": "light.all_lights",
            "state": "on",
            "attributes": {"friendly_name": "Tất cả đèn", "entity_id": ["light.pk", "light.bep"]},
        },
        # Diagnostic LED & unmanaged random light -> MUST NOT inflate managed lights count!
        "light.esphome_status_led": {
            "entity_id": "light.esphome_status_led",
            "state": "on",
            "attributes": {"entity_category": "diagnostic"},
        },
        "light.unmanaged_printer_led": {"entity_id": "light.unmanaged_printer_led", "state": "on", "attributes": {}},
        # 4 Managed ACs: 2 cool, 1 dry, 1 off + 1 unmanaged virtual climate + 1 climate group
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "last_changed": (now_utc - datetime.timedelta(minutes=40)).isoformat(), "attributes": {"temperature": 26, "current_temperature": 26.5}},
        "climate.ac_bome": {"entity_id": "climate.ac_bome", "state": "cool", "last_changed": (now_utc - datetime.timedelta(minutes=65)).isoformat(), "attributes": {"temperature": 24, "current_temperature": 30.0}},
        "climate.ac_uyen": {"entity_id": "climate.ac_uyen", "state": "dry", "last_changed": (now_utc - datetime.timedelta(minutes=40)).isoformat(), "attributes": {"temperature": 27, "current_temperature": 27.5}},
        "climate.ac_duphong": {"entity_id": "climate.ac_duphong", "state": "off", "attributes": {"temperature": 27}},
        "climate.virtual_thermostat": {"entity_id": "climate.virtual_thermostat", "state": "cool", "attributes": {}},
        "binary_sensor.cua_so_bome": {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window"}},
        # Monitored heavy switch ON
        "switch.ct_nuocnong": {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
    }

    hs = HomeStateModel.build(states, hp, now_dt=now_dt)
    dc = hs["device_counts"]

    # Group deduplication & managed scope enforcement
    assert "light.all_lights" in dc["excluded_groups"]
    assert "light.unmanaged_printer_led" in dc["unmanaged_entities"].get("lights", [])
    assert "climate.virtual_thermostat" in dc["unmanaged_entities"].get("climates", [])
    assert dc["scope_by_domain"]["light"] == "configured_scope"
    assert dc["scope_by_domain"]["climate"] == "configured_scope"

    # Exact managed counts: 26 hl + pk + nguyen + den_cong = 29 ON, 1 OFF (bep), 1 unavailable (hl_27) => total 31
    assert dc["lights"]["on"] == 29
    assert dc["lights"]["off"] == 1
    assert dc["lights"]["unavailable"] == 1
    assert dc["lights"]["total"] == 31
    assert dc["lights"]["total"] == dc["lights"]["on"] + dc["lights"]["off"] + dc["lights"]["unavailable"]

    assert dc["climates"]["on"] == 3
    assert dc["climates"]["off"] == 1
    assert dc["climates"]["unavailable"] == 0
    assert dc["climates"]["total"] == 4
    assert dc["climates"]["by_mode"] == {"cool": 2, "dry": 1}
    assert dc["total_active_devices"] == dc["lights"]["on"] + dc["fans"]["on"] + dc["climates"]["on"] + len(dc["monitored_switches_on"])
    assert dc["total_active_devices"] == 29 + 0 + 3 + 1

    # Ineffective cooling cross-referenced with open window in Bố Mẹ's room
    ineff = hs["anomalies"]["ac_ineffective_cooling"]
    assert len(ineff) == 1 and ineff[0]["entity_id"] == "climate.ac_bome"
    assert ineff[0]["delta_c"] == 6.0
    assert any(d["entity_id"] == "binary_sensor.cua_so_bome" for d in ineff[0]["open_doors_in_room"])

    # Generic house without rooms falls back cleanly to non-group, non-diagnostic physical devices
    hs_generic = HomeStateModel.build(
        {
            "light.a": {"entity_id": "light.a", "state": "on", "attributes": {}},
            "light.grp": {"entity_id": "light.grp", "state": "on", "attributes": {"entity_id": ["light.a"]}},
            "light.diag": {"entity_id": "light.diag", "state": "on", "attributes": {"entity_category": "diagnostic"}},
        },
        house_profile={},
        now_dt=now_dt,
    )
    assert hs_generic["device_counts"]["scope_by_domain"]["light"] == "all_physical_fallback"
    assert hs_generic["device_counts"]["lights"]["total"] == 1
    assert hs_generic["device_counts"]["lights"]["on"] == 1


def test_telemetry_health_ok_partial_failed_expired_and_no_stale_cache_retention() -> None:
    """Regression #3: distinguish ok/partial/failed/not_run/expired, wipe old last_reported on failure, never lie healthy."""
    hp = _sample_house_profile()
    day_dt = datetime.datetime(2026, 12, 27, 14, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    day_utc = day_dt.astimezone(datetime.timezone.utc)
    now_epoch = day_dt.timestamp()
    fresh_iso = (day_utc - datetime.timedelta(minutes=2)).isoformat()
    stale_iso = (day_utc - datetime.timedelta(minutes=40)).isoformat()

    states_list = [
        {"entity_id": "sensor.inverter_pv_total_power", "state": "1200", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.inverter_battery", "state": "65", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        {"entity_id": "sensor.outdoor_temp", "state": "28.5", "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"}},
        {"entity_id": "binary_sensor.cua_thoathiem", "state": "off", "last_changed": (day_utc - datetime.timedelta(hours=48)).isoformat(), "attributes": {"device_class": "door"}},
        {"entity_id": "input_button.thay_loi_loc", "state": "unknown", "last_changed": (day_utc - datetime.timedelta(hours=10)).isoformat(), "attributes": {}},
    ]
    ctx = ContextEngine(house_profile=hp)
    ctx.load_all_states(states_list)

    # 1. Before any refresh -> status == "not_run", conclusion == "unknown" (NEVER "healthy"!)
    hs_not_run = ctx.build_home_state(ha_connected=True, now_dt=day_dt)
    assert hs_not_run["device_health"]["stale_check_status"] == "not_run"
    assert hs_not_run["device_health"]["telemetry_health_conclusion"] == "unknown"
    assert len(hs_not_run["device_health"]["unchecked_telemetry_entities"]) == 3

    # 2. Full success (all 3 sensors fresh) -> status == "ok", conclusion == "healthy"
    req = ["sensor.inverter_pv_total_power", "sensor.inverter_battery", "sensor.outdoor_temp"]
    ctx.record_telemetry_refresh(
        requested_entities=req,
        live_last_reported={e: fresh_iso for e in req},
        ok=True,
        now_ts=now_epoch - 10.0,
    )
    hs_ok = ctx.build_home_state(ha_connected=True, now_dt=day_dt)
    assert hs_ok["device_health"]["stale_check_status"] == "ok"
    assert hs_ok["device_health"]["telemetry_health_conclusion"] == "healthy"
    assert hs_ok["device_health"]["unchecked_telemetry_entities"] == []

    # 3. Partial refresh (sensor.outdoor_temp returned None) -> status == "partial", conclusion == "degraded_partial"
    ctx.record_telemetry_refresh(
        requested_entities=req,
        live_last_reported={
            "sensor.inverter_pv_total_power": fresh_iso,
            "sensor.inverter_battery": fresh_iso,
            "sensor.outdoor_temp": None,
        },
        ok=True,
        now_ts=now_epoch - 5.0,
    )
    hs_partial = ctx.build_home_state(ha_connected=True, now_dt=day_dt)
    assert hs_partial["device_health"]["stale_check_status"] == "partial"
    assert hs_partial["device_health"]["telemetry_health_conclusion"] == "degraded_partial"
    assert hs_partial["device_health"]["unchecked_telemetry_entities"] == ["sensor.outdoor_temp"]

    # 4. Prior refresh had a stale timestamp, then next refresh FAILS -> old timestamps MUST BE WIPED!
    ctx.record_telemetry_refresh(
        requested_entities=req,
        live_last_reported={
            "sensor.inverter_pv_total_power": stale_iso,
            "sensor.inverter_battery": fresh_iso,
            "sensor.outdoor_temp": fresh_iso,
        },
        ok=True,
        now_ts=now_epoch - 5.0,
    )
    assert ctx.build_home_state(ha_connected=True, now_dt=day_dt)["device_health"]["stale_count"] == 1

    ctx.record_telemetry_refresh(
        requested_entities=req,
        live_last_reported=None,
        ok=False,
        error="HA 502 Bad Gateway",
        now_ts=now_epoch,
    )
    hs_failed = ctx.build_home_state(ha_connected=True, now_dt=day_dt)
    assert ctx._live_last_reported == {}  # old last_reported completely wiped!
    assert hs_failed["device_health"]["stale_check_status"] == "failed"
    assert hs_failed["device_health"]["stale_count"] == 0
    assert hs_failed["device_health"]["telemetry_health_conclusion"] == "unknown"
    assert "502" in (hs_failed["device_health"]["stale_check_error"] or "")

    # 4b. Expired telemetry check (> 600s old) -> status == "expired", conclusion == "unknown", old data ignored!
    ctx.record_telemetry_refresh(
        requested_entities=req,
        live_last_reported={e: fresh_iso for e in req},
        ok=True,
        now_ts=now_epoch - 700.0,
    )
    hs_expired = ctx.build_home_state(ha_connected=True, now_dt=day_dt)
    assert hs_expired["device_health"]["stale_check_status"] == "expired"
    assert hs_expired["device_health"]["telemetry_health_conclusion"] == "unknown"
    assert hs_expired["energy"]["prediction"]["reliable"] is False

    # 5. Nighttime PV = 0 W exemption still holds when refresh is ok, while stale battery is caught
    night_dt = datetime.datetime(2026, 12, 27, 22, 30, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    night_utc = night_dt.astimezone(datetime.timezone.utc)
    night_stale = (night_utc - datetime.timedelta(minutes=40)).isoformat()
    night_fresh = (night_utc - datetime.timedelta(minutes=2)).isoformat()
    hs_night = HomeStateModel.build(
        {
            "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "0", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "65", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        },
        hp,
        live_last_reported={"sensor.inverter_pv_total_power": night_stale, "sensor.inverter_battery": night_fresh},
        telemetry_check={"status": "ok", "checked_at": night_dt.timestamp(), "requested_entities": ["sensor.inverter_pv_total_power", "sensor.inverter_battery"]},
        now_dt=night_dt,
    )
    assert hs_night["device_health"]["stale_count"] == 0
    assert hs_night["device_health"]["telemetry_health_conclusion"] == "healthy"


def test_energy_prediction_freshness_rolling_avg_missing_negative_and_below_reserve() -> None:
    """Regression #4: verify freshness, rolling avg discharge power, missing/negative/below-reserve handling."""
    hp = _sample_house_profile()
    now_dt = datetime.datetime(2026, 12, 27, 15, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    now_epoch = now_dt.timestamp()
    fresh_iso = (now_utc - datetime.timedelta(minutes=1)).isoformat()
    stale_iso = (now_utc - datetime.timedelta(minutes=30)).isoformat()

    def _base_states(soc: Any = "58", bp_kw: Any = "4.5") -> dict[str, dict[str, Any]]:
        return {
            "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "500", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "5.0", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": str(soc), "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
            "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": str(bp_kw), "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        }

    ok_lr = {
        "sensor.inverter_pv_total_power": fresh_iso,
        "sensor.inverter_load_power": fresh_iso,
        "sensor.inverter_battery": fresh_iso,
        "sensor.inverter_battery_power": fresh_iso,
    }
    ok_tc = {"status": "ok", "checked_at": now_epoch - 5.0, "requested_entities": list(ok_lr.keys())}

    # 1. Rolling average discharge power smooths a momentary 4.5 kW kettle spike!
    #    Earlier charging (-1000 W) at -12m is ignored; contiguous discharge run: 1500, 1500, 1500, 4500 -> avg = 2250 W!
    bp_hist = [
        (now_epoch - 720.0, -1000.0),
        (now_epoch - 600.0, 1500.0),
        (now_epoch - 400.0, 1500.0),
        (now_epoch - 200.0, 1500.0),
        (now_epoch - 10.0, 4500.0),
    ]
    soc_hist = [(now_epoch - 3600.0, 73.0), (now_epoch - 30.0, 58.0)]
    hs_avg = HomeStateModel.build(
        _base_states(soc="58", bp_kw="4.5"),
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        soc_history=soc_hist,
        battery_power_history=bp_hist,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    pred = hs_avg["energy"]["prediction"]
    assert pred["reliable"] is True and pred["status"] == "ok"
    assert pred["power_source"] == "rolling_avg"
    assert pred["avg_discharge_power_w"] == 2250.0
    # Usable kWh = 16 * (58 - 15) / 100 = 6.88 kWh / 2.25 kW = 3.06h (NOT 1.53h from 4.5 kW spike!)
    assert hs_avg["energy"]["estimated_hours_to_reserve"] == pytest.approx(3.06, abs=0.05)
    assert hs_avg["energy"]["soc_rate_pct_per_hour"] == pytest.approx(-15.0, abs=0.2)

    # 2. Charging (negative battery power) -> not_discharging, estimated_hours = None
    hs_chg = HomeStateModel.build(
        _base_states(soc="58", bp_kw="-2.0"),
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_chg["energy"]["battery_flow"] == "charging"
    assert hs_chg["energy"]["estimated_hours_to_reserve"] is None
    assert hs_chg["energy"]["prediction"]["status"] == "not_discharging"

    # 3. SOC at or below reserve (12% <= 15%) while discharging -> 0.0h + explicit status at_or_below_reserve
    hs_low = HomeStateModel.build(
        _base_states(soc="12", bp_kw="2.0"),
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_low["energy"]["estimated_hours_to_reserve"] == 0.0
    assert hs_low["energy"]["prediction"]["status"] == "at_or_below_reserve"

    # 4. Invalid negative SOC (-5%) or missing battery_power -> unreliable, NO prediction!
    hs_neg = HomeStateModel.build(
        _base_states(soc="-5", bp_kw="2.0"),
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_neg["energy"]["estimated_hours_to_reserve"] is None
    assert hs_neg["energy"]["prediction"]["reliable"] is False

    states_missing = _base_states(soc="58", bp_kw="unavailable")
    hs_miss = HomeStateModel.build(
        states_missing,
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_miss["energy"]["estimated_hours_to_reserve"] is None
    assert hs_miss["energy"]["prediction"]["reliable"] is False

    # 5. Stale SOC/battery_power OR failed telemetry check OR HA disconnected -> NO prediction!
    stale_lr = dict(ok_lr)
    stale_lr["sensor.inverter_battery"] = stale_iso
    hs_stale = HomeStateModel.build(
        _base_states(soc="58", bp_kw="2.0"),
        hp,
        live_last_reported=stale_lr,
        telemetry_check=ok_tc,
        soc_history=soc_hist,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_stale["energy"]["estimated_hours_to_reserve"] is None
    assert hs_stale["energy"]["prediction"]["reliable"] is False
    assert hs_stale["energy"]["prediction"]["soc_fresh"] is False
    assert hs_stale["energy"]["soc_rate_pct_per_hour"] is None

    hs_disc = HomeStateModel.build(
        _base_states(soc="58", bp_kw="2.0"),
        hp,
        live_last_reported=ok_lr,
        telemetry_check=ok_tc,
        ha_connected=False,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )
    assert hs_disc["energy"]["estimated_hours_to_reserve"] is None
    assert hs_disc["energy"]["prediction"]["reliable"] is False


@pytest.mark.asyncio
async def test_ha_rest_render_template_fetch_last_reported_and_injection_guard() -> None:
    captured_templates: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/api/template"
        body = json.loads(request.content.decode("utf-8"))
        captured_templates.append(body["template"])
        return httpx.Response(
            200,
            text=json.dumps(
                {
                    "sensor.inverter_pv_total_power": "2026-12-27T07:00:00+00:00",
                    "sensor.inverter_battery": None,
                }
            ),
        )

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(
        base_url="http://ha.local:8123",
        headers=ha._headers(),
        transport=httpx.MockTransport(_handler),
    )
    try:
        res = await ha.fetch_last_reported(
            [
                "sensor.inverter_pv_total_power",
                "sensor.inverter_battery",
                "sensor.bad'}}{{1+1}}",  # injection attempt MUST be stripped!
                "not_an_entity",
            ]
        )
        assert res == {
            "sensor.inverter_pv_total_power": "2026-12-27T07:00:00+00:00",
            "sensor.inverter_battery": None,
        }
        assert len(captured_templates) == 1
        assert "1+1" not in captured_templates[0]
        assert "last_reported.isoformat()" in captured_templates[0]
    finally:
        await ha.close()

    # Transport / HTTP error MUST propagate so Supervisor records status="failed" and clears old cache!
    async def _fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    ha_err = HARestClient("http://ha.local:8123", "tok")
    ha_err._client = httpx.AsyncClient(
        base_url="http://ha.local:8123",
        headers=ha_err._headers(),
        transport=httpx.MockTransport(_fail_handler),
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await ha_err.fetch_last_reported(["sensor.inverter_pv_total_power"])
    finally:
        await ha_err.close()


@pytest.mark.asyncio
async def test_integration_chat_multi_action_auth_killswitch_ha_disconnect_and_ws_reconnect(
    tmp_path: Path, monkeypatch
) -> None:
    """Comprehensive integration test: security bucket isolation, real auth/Kill Switch,
    multi-action Chat (partial + all-blocked + HA error), and HA disconnect -> WS reconnect recovery."""
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["global_rate_limit_per_min"] = 2
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies, rate_limit_window_sec=5.0)
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_on", entity_id="light.a", manager="security_manager")) == "ai"
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_on", entity_id="light.a", manager="security_vision_deterrent")) == "security"
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_off", entity_id="light.a", manager="security_deterrent_auto_off")) == "security"

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    ha_online = True
    template_online = True
    ha_states = {
        "light.ai_1": {"entity_id": "light.ai_1", "state": "on", "attributes": {"friendly_name": "Đèn AI 1"}},
        "light.ai_2": {"entity_id": "light.ai_2", "state": "on", "attributes": {"friendly_name": "Đèn AI 2"}},
        "light.sec_llm": {"entity_id": "light.sec_llm", "state": "off", "attributes": {"friendly_name": "Đèn LLM"}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "off", "attributes": {"friendly_name": "Đèn cổng"}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "light.bep": {"entity_id": "light.bep", "state": "on", "attributes": {"friendly_name": "Đèn bếp"}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {"friendly_name": "Khóa cửa chính"}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "1200", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "60", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "1.6", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
    }

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if not ha_online:
            raise httpx.ConnectError("HA offline simulated")
        path = request.url.path
        if request.method == "GET" and path == "/api/states":
            return httpx.Response(200, json=list(ha_states.values()))
        if request.method == "POST" and path == "/api/template":
            if not template_online:
                return httpx.Response(502, text="Template unavailable")
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "sensor.inverter_pv_total_power": now_iso,
                        "sensor.inverter_battery": now_iso,
                        "sensor.inverter_battery_power": now_iso,
                    }
                ),
            )
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            payload = json.loads(request.content.decode("utf-8") or "{}")
            eid = payload.get("entity_id")
            if eid and eid in ha_states:
                ha_states[eid] = {**ha_states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(
        base_url="http://ha.local:8123",
        headers=ha._headers(),
        transport=httpx.MockTransport(_ha_handler),
    )

    cfg_dir = tmp_path / "cfg_s3c1"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HA_TOKEN", "live_test_token")
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _sample_house_profile()

    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "s3c1_int.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=False)
    notifier.attach_context(ctx)

    class _FakeWS:
        def __init__(self) -> None:
            self.connected = True
            self.reconnect_count = 0
            self.last_message_age_sec = 0.0
            self._on_reconnect: Any = None

        async def simulate_reconnect(self) -> None:
            self.connected = True
            self.reconnect_count += 1
            if self._on_reconnect is not None:
                await self._on_reconnect()

        def stop(self) -> None:
            pass

    ws = _FakeWS()
    brain = AIBrain()
    sup = Supervisor(cfg, ha, ws, EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    ws._on_reconnect = sup.sync_ha_states
    sup.set_mode("stage2_basic")

    try:
        # Initial sync succeeds + /api/template populates live_last_reported -> healthy!
        assert await sup.sync_ha_states() is True
        hs_init = sup.get_home_state()
        assert hs_init["data_freshness"]["ha_connected"] is True
        assert hs_init["device_health"]["stale_check_status"] == "ok"
        assert hs_init["device_health"]["telemetry_health_conclusion"] == "healthy"
        assert hs_init["energy"]["prediction"]["reliable"] is True

        # 1. Security bucket isolation: fill 'ai' bucket (2/2) -> security_manager (LLM) blocked,
        #    deterministic security_vision_deterrent & security_deterrent_auto_off succeed!
        r_fill = await gw.execute_plan(
            [
                ProposedAction(domain="light", service="turn_off", entity_id="light.ai_1", manager="home_manager"),
                ProposedAction(domain="light", service="turn_off", entity_id="light.ai_2", manager="home_manager"),
            ],
            mode="full_auto",
        )
        assert all(r.allowed and r.executed for r in r_fill)
        r_sec_llm = await gw.execute_plan(
            [ProposedAction(domain="light", service="turn_on", entity_id="light.sec_llm", manager="security_manager")],
            mode="full_auto",
        )
        assert r_sec_llm[0].allowed is False and "ai" in r_sec_llm[0].policy_reason.lower()
        r_det_on = await gw.execute_plan(
            [ProposedAction(domain="light", service="turn_on", entity_id="light.den_cong", manager="security_vision_deterrent")],
            mode="full_auto",
        )
        assert r_det_on[0].allowed and r_det_on[0].executed
        r_det_off = await gw.execute_plan(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.den_cong", manager="security_deterrent_auto_off")],
            mode="full_auto",
        )
        assert r_det_off[0].allowed and r_det_off[0].executed

        # 2. Real FastAPI API auth middleware + Kill Switch toggle
        monkeypatch.delenv("API_SECRET_TOKEN", raising=False)
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.99", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            assert (await lan_client.get("/home-state")).status_code == 403
            assert (await lan_client.post("/safety/kill-switch", json={"enabled": True})).status_code == 403

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ingress_client:
            assert (await ingress_client.post("/safety/kill-switch", json={"enabled": True, "reason": "Bảo trì"})).status_code == 200
            assert (await ingress_client.get("/home-state")).status_code == 200

        # 3. Chat multi-action ALL BLOCKED by Kill Switch -> honest refusal, never says "đã tắt"!
        async def _fake_chat_all_blocked(msg, hctx, history=None):
            return {
                "reply": "Dạ em đã tắt cả 2 đèn rồi ạ!",
                "actions": [
                    ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat"),
                    ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="butler_chat"),
                ],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 10,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat_all_blocked)
        res_all_blk = await sup.chat_with_butler("Tắt đèn phòng khách và đèn bếp")
        assert "đã tắt" not in res_all_blk["reply"].lower()
        assert "kill switch" in res_all_blk["reply"].lower()
        assert ha_states["light.pk"]["state"] == "on" and ha_states["light.bep"]["state"] == "on"

        # 4. Chat multi-action PARTIAL SUCCESS in AUTO mode (light.pk OK, lock.main_door blocked)
        await sup.set_kill_switch(False)
        sup.set_mode("full_auto")

        async def _fake_chat_partial(msg, hctx, history=None):
            return {
                "reply": "Dạ em đã tắt đèn và mở khóa cửa rồi ạ!",
                "actions": [
                    ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat"),
                    ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door", manager="butler_chat"),
                ],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 10,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat_partial)
        res_partial = await sup.chat_with_butler("Tắt đèn phòng khách và mở khóa cửa chính")
        assert ha_states["light.pk"]["state"] == "off" and ha_states["lock.main_door"]["state"] == "locked"
        assert "tắt đèn phòng khách" in res_partial["reply"].lower()
        assert "bị chặn" in res_partial["reply"].lower() and "khóa cửa chính" in res_partial["reply"].lower()

        # 5. Template refresh failure wipes old last_reported (never retains stale cache!)
        template_online = False
        await sup.refresh_telemetry_last_reported()
        hs_tpl_fail = sup.get_home_state()
        assert hs_tpl_fail["device_health"]["stale_check_status"] == "failed"
        assert hs_tpl_fail["device_health"]["telemetry_health_conclusion"] == "unknown"
        assert hs_tpl_fail["energy"]["prediction"]["reliable"] is False
        template_online = True

        # 6. HA disconnect -> Chat execution failure reported honestly + HomeState marks disconnected
        ha_online = False
        ws.connected = False

        async def _mock_get_client() -> httpx.AsyncClient:
            if ha._client is None or ha._client.is_closed:
                ha._client = httpx.AsyncClient(
                    base_url="http://ha.local:8123",
                    headers=ha._headers(),
                    transport=httpx.MockTransport(_ha_handler),
                )
            return ha._client

        monkeypatch.setattr(ha, "_get_client", _mock_get_client)
        assert await sup.sync_ha_states() is False
        hs_off = sup.get_home_state()
        assert hs_off["data_freshness"]["ha_connected"] is False
        assert hs_off["device_health"]["telemetry_health_conclusion"] == "unknown"
        assert hs_off["energy"]["prediction"]["reliable"] is False

        async def _fake_chat_fail_ha(msg, hctx, history=None):
            return {
                "reply": "Dạ em đã tắt đèn bếp rồi ạ!",
                "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 10,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat_fail_ha)
        res_ha_err = await sup.chat_with_butler("Tắt đèn bếp")
        assert "đã tắt" not in res_ha_err["reply"].lower()
        assert "thất bại" in res_ha_err["reply"].lower()

        # 7. HA comes back + WebSocket reconnect triggers sync_ha_states -> full recovery!
        ha_online = True
        await ws.simulate_reconnect()
        hs_rec = sup.get_home_state()
        assert hs_rec["data_freshness"]["ha_connected"] is True
        assert hs_rec["device_health"]["stale_check_status"] == "ok"
        assert hs_rec["device_health"]["telemetry_health_conclusion"] == "healthy"
        assert hs_rec["energy"]["prediction"]["reliable"] is True
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
