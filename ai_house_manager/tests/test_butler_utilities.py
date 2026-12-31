"""Tests for all 14 Multi-Home Butler Utilities + empty generic home safety."""

from __future__ import annotations

import copy
import datetime
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor


class FakeHA:
    def __init__(self, states: dict[str, dict[str, Any]]) -> None:
        self.states = states
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call_service(self, domain: str, service: str, service_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        data = dict(service_data or {})
        self.calls.append((domain, service, data))
        eid = data.get("entity_id")
        if isinstance(eid, str) and eid in self.states:
            if service == "turn_off":
                self.states[eid]["state"] = "off"
            elif service == "turn_on":
                self.states[eid]["state"] = "on"
            elif service == "open_cover":
                self.states[eid]["state"] = "open"
            elif service == "close_cover":
                self.states[eid]["state"] = "closed"
            elif service == "start" and domain == "vacuum":
                self.states[eid]["state"] = "cleaning"
            elif service == "return_to_base" and domain == "vacuum":
                self.states[eid]["state"] = "returning"
            elif service == "press" and domain == "input_button":
                self.states[eid]["state"] = "2026-12-25T10:00:00+00:00"
        return []

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        return dict(self.states[entity_id])


class DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _sample_house_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà mẫu Thông minh",
            "location": "Việt Nam",
            "climate_region": "tropical_central",
            "members": {
                "person.owner": "Chủ nhà",
                "person.partner": "Vợ",
                "person.parent": "Mẹ",
                "person.sibling": "Chị",
            },
            "member_profiles": {
                "person.owner": {"name": "Chủ nhà", "role": "Chủ nhà", "room": "phong_ngu_master"},
                "person.partner": {"name": "Vợ", "role": "Vợ", "room": "phong_ngu_master"},
                "person.parent": {"name": "Mẹ", "role": "Mẹ", "room": "phong_ngu_bo_me"},
                "person.sibling": {"name": "Chị", "role": "Chị", "room": "phong_ngu_2"},
            },
            "friendly_names": {
                "light.master_ceiling": "Đèn trần phòng ngủ chính",
                "fan.master_fan": "Quạt phòng ngủ chính",
                "climate.master_ac": "Điều hòa phòng ngủ chính",
                "light.bedroom2_ceiling": "Đèn trần phòng ngủ 2",
                "climate.bedroom2_ac": "Điều hòa phòng ngủ 2",
                "light.living_ceiling": "Đèn phòng khách",
                "light.gate_light": "Đèn cổng",
                "fan.living_fan": "Quạt phòng khách",
            },
            "energy_system": {
                "enabled": True,
                "inverter": "Hybrid 6kW",
                "battery_kwh": 16.0,
                "max_discharge_w": 3000,
                "ev": "EV Sample",
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_l1_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "today_pv": "sensor.inverter_today_production",
                    "today_load": "sensor.inverter_today_load_consumption",
                    "offgrid_shed": "input_boolean.inverter_offgrid_load_shed",
                },
            },
            "doors": {
                "main_lock": "lock.main_door",
                "fridge_door": "binary_sensor.fridge_door",
                "exterior_doors": {
                    "binary_sensor.back_exit_door": "Cửa thoát hiểm tầng 1",
                    "binary_sensor.balcony_door": "Cửa ban công tầng 2",
                    "binary_sensor.floor2_window": "Cửa sổ tầng 2",
                    "binary_sensor.rooftop_front_door": "Cửa tum trước",
                    "binary_sensor.rooftop_back_door": "Cửa tum sau",
                    "binary_sensor.rooftop_front_window": "Cửa sổ tum trước",
                    "binary_sensor.rooftop_back_window": "Cửa sổ tum sau",
                },
                "sheltered_doors": [
                    "binary_sensor.rooftop_front_door",
                    "binary_sensor.rooftop_back_door",
                    "binary_sensor.rooftop_front_window",
                    "binary_sensor.rooftop_back_window",
                ],
                "exterior_security_lights": ["light.gate_light"],
            },
            "weather_and_rain": {
                "weather_entity": "weather.home_city",
                "rain_sensor": "sensor.local_rainwater",
                "heavy_rain_sensor": "binary_sensor.city_heavy_rain",
                "rain_intensity_sensor": "sensor.city_rain_intensity",
                "rain_1h_sensor": "sensor.city_rain_1h",
            },
            "routines_entities": {
                "calendar_holiday": "calendar.holidays",
                "curtains": [
                    {
                        "entity_id": "cover.master_curtain",
                        "name": "Rèm phòng chính",
                        "projector_entity": "media_player.master_projector",
                        "room_id": "phong_ngu_master",
                        "open_morning": "08:00",
                        "close_noon": "12:00",
                        "open_afternoon": "16:00",
                        "close_evening": "18:00",
                    }
                ],
                "morning_ac_entities": ["climate.master_ac", "climate.bedroom2_ac", "climate.guest_ac"],
                "robot_vacuum": "vacuum.home_robot",
                "medicine_reminders": [
                    {
                        "time": "07:10",
                        "person_entity": "person.parent",
                        "tts_message": "Đến giờ uống thuốc rồi ạ!",
                        "zalo_title": "💊 Nhắc uống thuốc",
                        "zalo_message": "Dạ đã đến 07:10 mà em thấy Mẹ không ở nhà nên em nhắn nhắc uống thuốc đúng giờ ạ!",
                    }
                ],
                "monitored_appliances": [
                    {
                        "key": "pump_on",
                        "entity_id": "switch.water_pump",
                        "name": "máy bơm nước tầng tum",
                        "title": "💧 Máy bơm nước đã bật",
                        "auto_off_minutes": 60,
                    },
                    {
                        "key": "heater_on",
                        "entity_id": "switch.water_heater",
                        "name": "bình nước nóng",
                        "title": "🔥 Bình nước nóng đã bật",
                        "auto_off_minutes": 50,
                    },
                ],
                "maintenance_items": [
                    {
                        "key": "water_filter_kitchen",
                        "entity_id": "input_button.filter_kitchen_reset",
                        "name": "Lõi lọc nước bếp",
                        "interval_days": 270,
                        "button_label": "Đã thay lõi hôm nay",
                    },
                    {
                        "key": "water_filter_tank",
                        "entity_id": "input_button.filter_tank_reset",
                        "name": "Lõi lọc bể tầng tum",
                        "interval_days": 730,
                        "button_label": "Đã thay lõi bể hôm nay",
                    },
                    {
                        "key": "ev_full_charge",
                        "entity_id": "input_button.ev_full_charge_reset",
                        "name": "Sạc 100% cân bằng pin xe điện",
                        "interval_days": 21,
                        "button_label": "Ghi nhận đã sạc 100%",
                    },
                ],
            },
        },
        "rooms": {
            "phong_ngu_master": {
                "name": "Phòng ngủ Chính",
                "guest_supported": True,
                "auto_away": True,
                "members": ["person.owner", "person.partner"],
                "presence_sensors": ["binary_sensor.master_wc_presence"],
                "lights": ["light.master_ceiling"],
                "fans": ["fan.master_fan"],
                "climates": ["climate.master_ac"],
            },
            "phong_ngu_bo_me": {
                "name": "Phòng ngủ Bố Mẹ",
                "guest_supported": True,
                "auto_away": True,
                "members": ["person.parent"],
                "presence_sensors": ["binary_sensor.parent_wc_presence"],
                "lights": ["light.parent_ceiling"],
            },
            "phong_ngu_2": {
                "name": "Phòng ngủ 2",
                "guest_supported": True,
                "auto_away": True,
                "members": ["person.sibling"],
                "presence_sensors": ["binary_sensor.bedroom2_wc_presence"],
                "lights": ["light.bedroom2_ceiling"],
                "fans": ["fan.bedroom2_fan"],
                "climates": ["climate.bedroom2_ac"],
                "switches": ["switch.bedroom2_charger"],
            },
            "phong_ngu_du_phong": {
                "name": "Phòng ngủ Dự Phòng",
                "guest_supported": True,
                "auto_away": False,
                "members": [],
                "lights": ["light.guest_ceiling"],
                "climates": ["climate.guest_ac"],
            },
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.living_ceiling"],
                "fans": ["fan.living_fan"],
            },
            "ngoai_that": {
                "name": "Ngoại thất",
                "lights": ["light.gate_light"],
            },
        },
        "fan_profiles": {},
    }


async def _make_supervisor(
    tmp_path: Path,
    states_list: list[dict[str, Any]],
    *,
    use_empty_template: bool = False,
) -> tuple[Supervisor, FakeHA]:
    cfg = AppConfig()
    cfg.settings = copy.deepcopy(load_yaml(Path(__file__).resolve().parents[1] / "config" / "settings.yaml"))
    cfg.policies = copy.deepcopy(load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml"))
    if use_empty_template:
        cfg.house_profile = copy.deepcopy(load_yaml(Path(__file__).resolve().parents[1] / "config" / "house_profile.yaml"))
    else:
        cfg.house_profile = _sample_house_profile()
        cfg.settings["butler_utilities"]["google_home_tts"]["tts_entity"] = "tts.google_vi"
        cfg.settings["butler_utilities"]["google_home_tts"]["speaker_entity"] = "media_player.living_speaker"

    states_map = {s["entity_id"]: s for s in states_list}
    ha = FakeHA(states_map)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(states_list)
    pe = PolicyEngine(cfg.policies, energy_limits=cfg.settings.get("energy_limits"))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "util_test.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0.0)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    gw.attach_memory(mem)
    gw.attach_notifier(notifier)
    sup = Supervisor(cfg, ha, DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")
    return sup, ha


def _base_states() -> list[dict[str, Any]]:
    return [
        {"entity_id": "person.owner", "state": "home", "attributes": {"friendly_name": "Chủ nhà"}},
        {"entity_id": "person.partner", "state": "home", "attributes": {"friendly_name": "Vợ"}},
        {"entity_id": "person.parent", "state": "not_home", "attributes": {"friendly_name": "Mẹ"}},
        {"entity_id": "person.sibling", "state": "not_home", "attributes": {"friendly_name": "Chị"}},
        {"entity_id": "binary_sensor.fridge_door", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.back_exit_door", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.balcony_door", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.floor2_window", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.rooftop_front_door", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.rooftop_back_door", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.rooftop_front_window", "state": "off", "attributes": {}},
        {"entity_id": "binary_sensor.rooftop_back_window", "state": "off", "attributes": {}},
        {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
        {"entity_id": "sensor.local_rainwater", "state": "none", "attributes": {}},
        {"entity_id": "binary_sensor.city_heavy_rain", "state": "off", "attributes": {}},
        {"entity_id": "sensor.city_rain_intensity", "state": "Không mưa", "attributes": {}},
        {"entity_id": "sensor.city_rain_1h", "state": "0.0", "attributes": {"unit_of_measurement": "mm"}},
        {"entity_id": "weather.home_city", "state": "cloudy", "attributes": {"wind_speed": 7.2}},
        {"entity_id": "input_boolean.inverter_offgrid_load_shed", "state": "off", "attributes": {}},
        {"entity_id": "sensor.inverter_pv_total_power", "state": "4200", "attributes": {"unit_of_measurement": "W"}},
        {"entity_id": "sensor.inverter_load_l1_power", "state": "500", "attributes": {"unit_of_measurement": "W"}},
        {"entity_id": "sensor.inverter_battery", "state": "90", "attributes": {"unit_of_measurement": "%"}},
        {"entity_id": "sensor.inverter_battery_power", "state": "-1.5", "attributes": {"unit_of_measurement": "kW"}},
        {"entity_id": "sensor.inverter_today_production", "state": "18500", "attributes": {"unit_of_measurement": "Wh"}},
        {"entity_id": "sensor.inverter_today_load_consumption", "state": "11200", "attributes": {"unit_of_measurement": "Wh"}},
        {"entity_id": "input_button.filter_kitchen_reset", "state": "2026-03-01T10:00:00+00:00", "attributes": {}},
        {"entity_id": "input_button.filter_tank_reset", "state": "2026-11-20T10:00:00+00:00", "attributes": {}},
        {"entity_id": "input_button.ev_full_charge_reset", "state": "2026-11-25T10:00:00+00:00", "attributes": {}},
        {"entity_id": "light.living_ceiling", "state": "on", "attributes": {}},
        {"entity_id": "light.gate_light", "state": "on", "attributes": {}},
        {"entity_id": "fan.living_fan", "state": "on", "attributes": {"percentage": 33}},
    ]


@pytest.mark.asyncio
async def test_empty_generic_home_runs_tick_cleanly(tmp_path: Path) -> None:
    """A brand-new home with default empty house_profile.yaml must run tick() cleanly with zero errors."""
    sup, ha = await _make_supervisor(tmp_path, [], use_empty_template=True)
    try:
        res = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 17, 16), now_ts=1000.0)
        assert isinstance(res, dict)
        st = sup.utilities.get_status()
        assert st["rooms_status"] == []
        assert st["maintenance"] == []
        assert len(ha.calls) == 0
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_fridge_door_rain_doors_bedtime_and_offgrid_tts(tmp_path: Path) -> None:
    sup, ha = await _make_supervisor(tmp_path, _base_states())
    try:
        dt_day = datetime.datetime(2026, 12, 25, 14, 0)
        # 1. Fridge door open > 120s -> triggers Zalo + TTS
        await sup.context_engine.update_state("binary_sensor.fridge_door", {"entity_id": "binary_sensor.fridge_door", "state": "on", "attributes": {}})
        t0 = 1000.0
        res1 = await sup.utilities.tick(now_dt=dt_day, now_ts=t0)
        assert "fridge_door_alert" not in res1
        res2 = await sup.utilities.tick(now_dt=dt_day, now_ts=t0 + 130.0)
        assert res2.get("fridge_door_alert") is True
        assert any(d == "zalo_bot" and "tủ lạnh" in str(p.get("message", "")).lower() for d, _, p in ha.calls)
        assert any(d == "tts" and s == "speak" and p.get("entity_id") == "tts.google_vi" for d, s, p in ha.calls)

        # 2. Light rain + open sheltered door ONLY (Cửa tum sau) -> NO alert!
        ha.calls.clear()
        await sup.context_engine.update_state("binary_sensor.fridge_door", {"entity_id": "binary_sensor.fridge_door", "state": "off", "attributes": {}})
        await sup.context_engine.update_state("sensor.local_rainwater", {"entity_id": "sensor.local_rainwater", "state": "raining", "attributes": {}})
        await sup.context_engine.update_state("binary_sensor.rooftop_back_door", {"entity_id": "binary_sensor.rooftop_back_door", "state": "on", "attributes": {}})
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=t0 + 200.0)
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=t0 + 400.0)

        # 2b. Exposed door open during confirmed light rain -> alerts ONCE naming ONLY exposed door
        await sup.context_engine.update_state("binary_sensor.balcony_door", {"entity_id": "binary_sensor.balcony_door", "state": "on", "attributes": {}})
        res_rain = await sup.utilities.tick(now_dt=dt_day, now_ts=t0 + 410.0)
        assert res_rain.get("rain_doors_alert") is True
        rain_msgs = [str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot"]
        assert any("Cửa ban công tầng 2" in m and "Cửa tum sau" not in m for m in rain_msgs)

        # 3. Off-grid transition off -> on speaks urgent TTS
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        await sup.context_engine.update_state("input_boolean.inverter_offgrid_load_shed", {"entity_id": "input_boolean.inverter_offgrid_load_shed", "state": "on", "attributes": {}})
        res_offgrid = await sup.utilities.tick(now_dt=dt_day, now_ts=t0 + 450.0)
        assert res_offgrid.get("offgrid_tts_alert") is True
        assert any(d == "tts" and "mất điện lưới" in str(p.get("message", "")).lower() for d, _, p in ha.calls)

        # 4. Bedtime 22:30 check audits ALL 7 doors including sheltered door + unlocked main lock
        ha.calls.clear()
        await sup.context_engine.update_state("lock.main_door", {"entity_id": "lock.main_door", "state": "unlocked", "attributes": {}})
        res_bed = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 22, 32), now_ts=t0 + 500.0)
        assert res_bed.get("bedtime_doors_alert") is True
        bed_msgs = [str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot"]
        assert any("Khóa cửa chính đang MỞ" in m and "Cửa tum sau" in m for m in bed_msgs)
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_daily_briefing_maintenance_solar_surplus_and_away_mode(tmp_path: Path) -> None:
    sup, ha = await _make_supervisor(tmp_path, _base_states())
    try:
        await sup.context_engine.update_state("sensor.inverter_pv_total_power", {"entity_id": "sensor.inverter_pv_total_power", "state": "800", "attributes": {"unit_of_measurement": "W"}})
        dt_morn = datetime.datetime(2026, 12, 25, 9, 15)
        res_m = await sup.utilities.tick(now_dt=dt_morn, now_ts=1000.0)
        assert res_m.get("maintenance_alert") is True
        assert any("Lõi lọc nước bếp" in str(p.get("message", "")) and "pin xe điện" in str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot")

        st_after = await sup.utilities.mark_maintenance_done("ev_full_charge")
        assert any(d == "input_button" and s == "press" and p.get("entity_id") == "input_button.ev_full_charge_reset" for d, s, p in ha.calls)
        ev_m = next(m for m in st_after["maintenance"] if m["key"] == "ev_full_charge")
        assert ev_m["last_date"] == "2026-12-25" and ev_m["is_due"] is False

        ha.calls.clear()
        await sup.context_engine.update_state("sensor.inverter_pv_total_power", {"entity_id": "sensor.inverter_pv_total_power", "state": "4200", "attributes": {"unit_of_measurement": "W"}})
        dt_noon = datetime.datetime(2026, 12, 25, 11, 0)
        assert "solar_surplus_alert" not in await sup.utilities.tick(now_dt=dt_noon, now_ts=2000.0)
        res_sol = await sup.utilities.tick(now_dt=dt_noon, now_ts=2310.0)
        assert res_sol.get("solar_surplus_alert") is True
        assert any("EV Sample" in str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot")
        assert "solar_surplus_alert" not in await sup.utilities.tick(now_dt=dt_noon, now_ts=2700.0)

        ha.calls.clear()
        res_s = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 17, 16), now_ts=2800.0)
        assert res_s.get("solar_summary_sent") is True
        assert any("18.50 kWh" in str(p.get("message", "")) and "11.20 kWh" in str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot")

        ha.calls.clear()
        res_b = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 21, 31), now_ts=3000.0)
        assert res_b.get("daily_briefing_sent") is True
        briefing_msgs = [str(p.get("message", "")) for d, _, p in ha.calls if d == "zalo_bot"]
        assert any("90%" in m and "An ninh" in m and "Mặt trời thu được" not in m for m in briefing_msgs)

        ha.calls.clear()
        for pid in ("person.owner", "person.partner", "person.parent", "person.sibling"):
            await sup.context_engine.update_state(pid, {"entity_id": pid, "state": "not_home", "attributes": {}})
        await sup.utilities.tick(now_dt=dt_noon, now_ts=4000.0)
        assert sup.utilities.away_mode_active is False
        res_away = await sup.utilities.tick(now_dt=dt_noon, now_ts=4950.0)
        assert sup.utilities.away_mode_active is True
        turned_off = (res_away.get("away_mode") or {}).get("turned_off", [])
        assert "light.living_ceiling" in turned_off
        assert "fan.living_fan" in turned_off
        assert "light.gate_light" not in turned_off
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_rain_tiered_sheltered_doors_debounce_escalation_and_persistence(tmp_path: Path) -> None:
    sup, ha = await _make_supervisor(tmp_path, _base_states())
    dt_day = datetime.datetime(2026, 12, 25, 10, 30)
    try:
        await sup.context_engine.update_state("sensor.inverter_pv_total_power", {"entity_id": "sensor.inverter_pv_total_power", "state": "400", "attributes": {"unit_of_measurement": "W"}})
        for eid in (
            "binary_sensor.rooftop_back_door",
            "binary_sensor.rooftop_back_window",
            "binary_sensor.rooftop_front_door",
            "binary_sensor.rooftop_front_window",
        ):
            await sup.context_engine.update_state(eid, {"entity_id": eid, "state": "on", "attributes": {}})

        await sup.context_engine.update_state("sensor.local_rainwater", {"entity_id": "sensor.local_rainwater", "state": "raining", "attributes": {}})
        await sup.context_engine.update_state("sensor.city_rain_intensity", {"entity_id": "sensor.city_rain_intensity", "state": "Mưa vừa", "attributes": {}})
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=1000.0)
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=1500.0)
        assert len(ha.calls) == 0

        await sup.context_engine.update_state("sensor.local_rainwater", {"entity_id": "sensor.local_rainwater", "state": "none", "attributes": {}})
        await sup.context_engine.update_state("sensor.city_rain_intensity", {"entity_id": "sensor.city_rain_intensity", "state": "Không mưa", "attributes": {}})
        await sup.utilities.tick(now_dt=dt_day, now_ts=2000.0)

        await sup.context_engine.update_state("binary_sensor.balcony_door", {"entity_id": "binary_sensor.balcony_door", "state": "on", "attributes": {}})
        await sup.context_engine.update_state("sensor.local_rainwater", {"entity_id": "sensor.local_rainwater", "state": "raining", "attributes": {}})

        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=2100.0)
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=2200.0)
        res_conf = await sup.utilities.tick(now_dt=dt_day, now_ts=2260.0)
        assert res_conf.get("rain_doors_alert") is True
        zalo_calls = [p for d, _, p in ha.calls if d == "zalo_bot"]
        tts_calls = [p for d, _, p in ha.calls if d == "tts"]
        assert len(zalo_calls) == 1
        assert "Cửa ban công tầng 2" in str(zalo_calls[0].get("message", ""))
        assert "Cửa tum sau" not in str(zalo_calls[0].get("message", ""))
        assert len(tts_calls) == 1

        ha.calls.clear()
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=4060.0)
        assert len(ha.calls) == 0

        await sup.context_engine.update_state("binary_sensor.floor2_window", {"entity_id": "binary_sensor.floor2_window", "state": "on", "attributes": {}})
        res_new = await sup.utilities.tick(now_dt=dt_day, now_ts=4120.0)
        assert res_new.get("rain_doors_alert") is True
        assert "Cửa sổ tầng 2" in str([p for d, _, p in ha.calls if d == "zalo_bot"][0].get("message", ""))

        ha.calls.clear()
        await sup.context_engine.update_state(
            "weather.home_city",
            {"entity_id": "weather.home_city", "state": "rainy", "attributes": {"wind_speed": 26.0}},
        )
        res_heavy = await sup.utilities.tick(now_dt=dt_day, now_ts=4200.0)
        assert res_heavy.get("rain_doors_alert") is True
        heavy_msg = str([p for d, _, p in ha.calls if d == "zalo_bot"][0].get("message", ""))
        assert "Cửa tum sau" in heavy_msg and "Cửa tum trước" in heavy_msg

        ha.calls.clear()
        sup.utilities = ButlerUtilitiesEngine(sup, cfg=sup.config.settings.get("butler_utilities"))
        await sup.utilities.load_persisted_state(now_ts=4260.0)
        assert "rain_doors_alert" not in await sup.utilities.tick(now_dt=dt_day, now_ts=4260.0)
        assert len(ha.calls) == 0

        await sup.context_engine.update_state("sensor.local_rainwater", {"entity_id": "sensor.local_rainwater", "state": "none", "attributes": {}})
        await sup.context_engine.update_state(
            "weather.home_city",
            {"entity_id": "weather.home_city", "state": "cloudy", "attributes": {"wind_speed": 6.0}},
        )
        await sup.utilities.tick(now_dt=dt_day, now_ts=5000.0)
        await sup.utilities.tick(now_dt=dt_day, now_ts=5650.0)

        await sup.context_engine.update_state("binary_sensor.city_heavy_rain", {"entity_id": "binary_sensor.city_heavy_rain", "state": "on", "attributes": {}})
        res_next = await sup.utilities.tick(now_dt=dt_day, now_ts=6000.0)
        assert res_next.get("rain_doors_alert") is True
        assert "Cửa tum sau" in str(ha.calls[0][2].get("message", ""))
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_per_room_away_auto_off_and_per_room_guest_protection(tmp_path: Path) -> None:
    states = _base_states() + [
        {"entity_id": "light.master_ceiling", "state": "on", "attributes": {}},
        {"entity_id": "fan.master_fan", "state": "on", "attributes": {"percentage": 33}},
        {"entity_id": "climate.master_ac", "state": "cool", "attributes": {"temperature": 26}},
        {"entity_id": "binary_sensor.master_wc_presence", "state": "off", "attributes": {}},
        {"entity_id": "light.bedroom2_ceiling", "state": "on", "attributes": {}},
        {"entity_id": "fan.bedroom2_fan", "state": "on", "attributes": {"percentage": 33}},
        {"entity_id": "switch.bedroom2_charger", "state": "on", "attributes": {}},
        {"entity_id": "binary_sensor.bedroom2_wc_presence", "state": "off", "attributes": {}},
        {"entity_id": "light.parent_ceiling", "state": "on", "attributes": {}},
        {"entity_id": "binary_sensor.parent_wc_presence", "state": "off", "attributes": {}},
        {"entity_id": "light.guest_ceiling", "state": "on", "attributes": {}},
        {"entity_id": "climate.guest_ac", "state": "cool", "attributes": {"temperature": 26}},
    ]
    sup, ha = await _make_supervisor(tmp_path, states)
    dt_day = datetime.datetime(2026, 12, 25, 16, 0)
    try:
        await sup.context_engine.update_state("sensor.inverter_pv_total_power", {"entity_id": "sensor.inverter_pv_total_power", "state": "300", "attributes": {"unit_of_measurement": "W"}})
        await sup.context_engine.update_state("person.owner", {"entity_id": "person.owner", "state": "not_home", "attributes": {}})
        await sup.context_engine.update_state("person.partner", {"entity_id": "person.partner", "state": "not_home", "attributes": {}})
        await sup.context_engine.update_state("person.parent", {"entity_id": "person.parent", "state": "home", "attributes": {}})
        await sup.context_engine.update_state("person.sibling", {"entity_id": "person.sibling", "state": "not_home", "attributes": {}})

        await sup.utilities.set_room_guest("phong_ngu_2", True)
        await sup.utilities.set_room_guest("phong_ngu_du_phong", True)

        assert "room_away" not in await sup.utilities.tick(now_dt=dt_day, now_ts=1000.0)

        res1 = await sup.utilities.tick(now_dt=dt_day, now_ts=1960.0)
        turned_master = (res1.get("room_away") or {}).get("phong_ngu_master", [])
        assert "light.master_ceiling" in turned_master
        assert "fan.master_fan" in turned_master
        assert "climate.master_ac" in turned_master
        assert "phong_ngu_2" not in (res1.get("room_away") or {})
        assert "phong_ngu_bo_me" not in (res1.get("room_away") or {})
        assert ha.states["light.bedroom2_ceiling"]["state"] == "on"
        assert ha.states["switch.bedroom2_charger"]["state"] == "on"
        assert ha.states["light.parent_ceiling"]["state"] == "on"
        assert ha.states["light.guest_ceiling"]["state"] == "on"

        sup.utilities = ButlerUtilitiesEngine(sup, cfg=sup.config.settings.get("butler_utilities"))
        await sup.utilities.load_persisted_state(now_ts=2000.0)
        assert sup.utilities.get_status()["room_guests"]["phong_ngu_2"] is True
        assert sup.utilities.get_status()["room_guests"]["phong_ngu_du_phong"] is True
        assert sup.utilities.get_status()["room_guests"]["phong_ngu_master"] is False

        ha.calls.clear()
        await sup.context_engine.update_state("person.parent", {"entity_id": "person.parent", "state": "not_home", "attributes": {}})
        await sup.utilities.tick(now_dt=dt_day, now_ts=3000.0)
        res_all_away = await sup.utilities.tick(now_dt=dt_day, now_ts=3960.0)
        away_info = res_all_away.get("away_mode") or {}
        assert "light.living_ceiling" in away_info.get("turned_off", [])
        assert "light.bedroom2_ceiling" not in away_info.get("turned_off", [])
        assert "light.guest_ceiling" not in away_info.get("turned_off", [])
        assert "climate.guest_ac" not in away_info.get("turned_off", [])
        assert "Phòng ngủ 2" in away_info.get("guest_rooms", [])
        assert "Phòng ngủ Dự Phòng" in away_info.get("guest_rooms", [])
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_battery_alerts_full_low_critical_evening_and_persistence(tmp_path: Path) -> None:
    sup, ha = await _make_supervisor(tmp_path, _base_states())
    try:
        sup.utilities.set_feature_enabled("solar_surplus", False)
        sup.utilities.set_feature_enabled("solar_summary", False)
        dt_noon = datetime.datetime(2026, 12, 25, 12, 0)

        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "100", "attributes": {"unit_of_measurement": "%"}})
        res_full = await sup.utilities.tick(now_dt=dt_noon, now_ts=1000.0)
        assert "full" in (res_full.get("battery_alerts") or [])

        ha.calls.clear()
        sup.utilities = ButlerUtilitiesEngine(sup, cfg=sup.config.settings.get("butler_utilities"))
        sup.utilities.set_feature_enabled("solar_surplus", False)
        sup.utilities.set_feature_enabled("solar_summary", False)
        await sup.utilities.load_persisted_state(now_ts=1100.0)
        assert "battery_alerts" not in await sup.utilities.tick(now_dt=dt_noon, now_ts=1100.0)

        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "93", "attributes": {"unit_of_measurement": "%"}})
        await sup.utilities.tick(now_dt=dt_noon, now_ts=1200.0)
        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "100", "attributes": {"unit_of_measurement": "%"}})
        assert "full" in ((await sup.utilities.tick(now_dt=dt_noon, now_ts=1300.0)).get("battery_alerts") or [])

        ha.calls.clear()
        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "52", "attributes": {"unit_of_measurement": "%"}})
        assert "battery_alerts" not in await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 17, 5), now_ts=2000.0)

        res_19 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 19, 5), now_ts=2100.0)
        assert "evening_insufficient" in (res_19.get("battery_alerts") or [])
        assert any(d == "tts" and "không đủ dùng cho buổi tối" in str(p.get("message", "")).lower() for d, _, p in ha.calls)

        ha.calls.clear()
        assert "battery_alerts" not in await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 19, 15), now_ts=2200.0)

        ha.calls.clear()
        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "20", "attributes": {"unit_of_measurement": "%"}})
        assert "low" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 20, 0), now_ts=3000.0)).get("battery_alerts") or [])

        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "14", "attributes": {"unit_of_measurement": "%"}})
        assert "critical" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 20, 30), now_ts=3100.0)).get("battery_alerts") or [])
        assert any(d == "tts" and "14 phần trăm" in str(p.get("message", "")).lower() for d, _, p in ha.calls)

        ha.calls.clear()
        await sup.context_engine.update_state("sensor.inverter_battery", {"entity_id": "sensor.inverter_battery", "state": "42", "attributes": {"unit_of_measurement": "%"}})
        res_drop = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 26, 20, 15), now_ts=4000.0)
        assert "evening_insufficient" in (res_drop.get("battery_alerts") or [])
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_migrated_ha_routines_curtain_morning_ac_weather_holiday_medicine_robot_pump(tmp_path: Path) -> None:
    states = _base_states() + [
        {"entity_id": "cover.master_curtain", "state": "closed", "attributes": {"device_class": "curtain"}},
        {"entity_id": "media_player.master_projector", "state": "off", "attributes": {}},
        {"entity_id": "media_player.living_speaker", "state": "idle", "attributes": {}},
        {"entity_id": "climate.master_ac", "state": "cool", "attributes": {"temperature": 26}},
        {"entity_id": "climate.bedroom2_ac", "state": "cool", "attributes": {"temperature": 26}},
        {
            "entity_id": "weather.home_city",
            "state": "cloudy",
            "attributes": {
                "temperature": 24.5,
                "today_temperature": 27.0,
                "tonight_temperature": 21.0,
                "humidity": 82,
                "condition_text": "Nhiều mây",
            },
        },
        {
            "entity_id": "calendar.holidays",
            "state": "off",
            "attributes": {"start_time": "2026-12-26 00:00:00", "message": "Rằm tháng 11"},
        },
        {"entity_id": "vacuum.home_robot", "state": "docked", "attributes": {}},
        {"entity_id": "switch.water_pump", "state": "off", "attributes": {}},
        {"entity_id": "switch.water_heater", "state": "off", "attributes": {}},
    ]
    sup, ha = await _make_supervisor(tmp_path, states)
    try:
        sup.utilities.set_feature_enabled("solar_surplus", False)
        sup.utilities.set_feature_enabled("maintenance_reminders", False)
        sup.utilities.set_feature_enabled("battery_alerts", False)

        # 1. 06:00 Morning AC off: Bedroom 2 has guest -> keep Bedroom 2 AC ON, turn off Master AC
        await sup.utilities.set_room_guest("phong_ngu_2", True)
        res_6 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 6, 1), now_ts=1000.0)
        assert "climate.master_ac" in (res_6.get("morning_ac_off") or [])
        assert "climate.bedroom2_ac" not in (res_6.get("morning_ac_off") or [])
        assert ha.states["climate.bedroom2_ac"]["state"] == "cool"

        # 2. 06:20 Morning weather briefing -> TTS
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        res_w = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 6, 21), now_ts=1100.0)
        assert "morning_weather" in (res_w.get("morning_routines") or [])
        assert any(d == "tts" and "Chào buổi sáng" in str(p.get("message", "")) for d, _, p in ha.calls)

        # 3. 06:50 Holiday reminder -> Zalo + TTS
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        res_h = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 6, 51), now_ts=1200.0)
        assert "holiday_reminder" in (res_h.get("morning_routines") or [])
        assert any(d == "zalo_bot" and "Rằm tháng 11" in str(p.get("message", "")) for d, _, p in ha.calls)

        # 4. 07:10 Medicine reminder: parent is not_home -> Zalo
        ha.calls.clear()
        res_m = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 7, 11), now_ts=1300.0)
        assert "medicine_zalo" in (res_m.get("morning_routines") or [])
        assert any(d == "zalo_bot" and "uống thuốc" in str(p.get("message", "")).lower() for d, _, p in ha.calls)

        # 5. 08:00 curtain opens, 12:00 closes, 16:00 skipped while projector playing
        ha.calls.clear()
        res_c1 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 8, 1), now_ts=1400.0)
        assert res_c1.get("smart_curtain") == "open_morning"
        assert ha.states["cover.master_curtain"]["state"] == "open"

        res_c2 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 12, 1), now_ts=1500.0)
        assert res_c2.get("smart_curtain") == "close_noon"
        assert ha.states["cover.master_curtain"]["state"] == "closed"

        await sup.context_engine.update_state("media_player.master_projector", {"entity_id": "media_player.master_projector", "state": "playing", "attributes": {}})
        assert "smart_curtain" not in await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 16, 1), now_ts=1600.0)
        assert ha.states["cover.master_curtain"]["state"] == "closed"

        # 6. Robot vacuum lifecycle
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        assert "robot_warn" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 16, 16), now_ts=1700.0)).get("robot_vacuum") or [])

        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        assert "robot_started" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 16, 21), now_ts=1800.0)).get("robot_vacuum") or [])
        assert ha.states["vacuum.home_robot"]["state"] == "cleaning"

        await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 16, 30), now_ts=1850.0)
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        await sup.context_engine.update_state("vacuum.home_robot", {"entity_id": "vacuum.home_robot", "state": "returning", "attributes": {}})
        assert "robot_finished" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 16, 45), now_ts=1900.0)).get("robot_vacuum") or [])

        await sup.context_engine.update_state("vacuum.home_robot", {"entity_id": "vacuum.home_robot", "state": "idle", "attributes": {}})
        assert "robot_returned_idle" in ((await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 19, 1), now_ts=2000.0)).get("robot_vacuum") or [])

        # 7. Monitored appliances ON notifications
        ha.calls.clear()
        await sup.context_engine.update_state("switch.water_pump", {"entity_id": "switch.water_pump", "state": "on", "attributes": {}})
        await sup.context_engine.update_state("switch.water_heater", {"entity_id": "switch.water_heater", "state": "on", "attributes": {}})
        res_ph = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 19, 10), now_ts=2100.0)
        assert "pump_on" in (res_ph.get("pump_heater_notify") or [])
        assert "heater_on" in (res_ph.get("pump_heater_notify") or [])
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_camera_occupancy_rechecks_after_context_protection_block(tmp_path: Path) -> None:
    states = _base_states() + [
        {"entity_id": "light.den_downlight_san_xe", "state": "on", "attributes": {"friendly_name": "Đèn trần sân xe"}},
        {"entity_id": "binary_sensor.san_xe_person_occupancy", "state": "off", "attributes": {"device_class": "occupancy"}},
        {"entity_id": "camera.san_xe", "state": "idle", "attributes": {"friendly_name": "Camera sân xe"}},
    ]
    sup, ha = await _make_supervisor(tmp_path, states)
    try:
        sup.config.house_profile.setdefault("rooms", {})["san_xe"] = {
            "name": "Ngoại thất & Sân xe",
            "lights": ["light.den_downlight_san_xe"],
            "sensors": ["binary_sensor.san_xe_person_occupancy"],
        }
        sup.context_engine.load_all_states(states)
        sup.utilities._cfg["camera_occupancy_auto_off"] = {
            "enabled": True,
            "recheck_if_occupied_minutes": 5,
            "zones": [
                {
                    "id": "san_xe",
                    "name": "Sân xe",
                    "enabled": True,
                    "camera_entity": "camera.san_xe",
                    "target_entities": ["light.den_downlight_san_xe"],
                    "occupancy_sensors": ["binary_sensor.san_xe_person_occupancy"],
                    "confirm_empty_minutes": 8,
                    "vision_verify": False,
                }
            ],
        }
        # Simulate recent occupancy -> off (509s ago) so ContextModel blocks turn_off at 8m mark
        import time as _time
        now_real = _time.time()
        sup.context_model.observe_state_change(
            "binary_sensor.san_xe_person_occupancy",
            {"entity_id": "binary_sensor.san_xe_person_occupancy", "state": "on", "attributes": {"device_class": "occupancy"}},
            {"entity_id": "binary_sensor.san_xe_person_occupancy", "state": "off", "attributes": {"device_class": "occupancy"}},
            now_ts=now_real - 509.0,
        )

        # First tick starts empty timer at t=1000, second tick at t=1490 (>8m) triggers turn_off -> blocked by context protection
        await sup.utilities._check_camera_occupancy_auto_off(now_ts=1000.0)
        await sup.utilities._check_camera_occupancy_auto_off(now_ts=1490.0)
        assert ha.states["light.den_downlight_san_xe"]["state"] == "on"
        assert sup.utilities._cam_occ_handled.get("san_xe") is False

        # Before recheck_sec (300s) -> still not rechecked
        await sup.utilities._check_camera_occupancy_auto_off(now_ts=1600.0)
        assert ha.states["light.den_downlight_san_xe"]["state"] == "on"

        # Clear/expire the recent-occupancy assertion (person did not return) and tick after 300s -> turns off!
        sup.context_model.remove_assertion("room_recently_occupied:san_xe")
        await sup.utilities._check_camera_occupancy_auto_off(now_ts=1800.0)
        assert ha.states["light.den_downlight_san_xe"]["state"] == "off"
    finally:
        await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_medicine_reminder_passes_target_person_to_ai_voice_and_enforces_guardrail(tmp_path: Path) -> None:
    import datetime as _dt
    from house_manager.engines.butler_voice import ButlerVoiceEngine

    states = _base_states() + [
        {"entity_id": "person.thuan", "state": "not_home", "attributes": {"friendly_name": "Mẹ Thuận"}},
        {"entity_id": "person.uyen", "state": "home", "attributes": {"friendly_name": "Chị Uyên"}},
        {"entity_id": "person.thu", "state": "home", "attributes": {"friendly_name": "Chị Thư"}},
    ]
    sup, ha = await _make_supervisor(tmp_path, states)
    try:
        sup.config.house_profile.setdefault("house", {})["members"] = {
            "person.thuan": "Mẹ Thuận",
            "person.uyen": "Chị Uyên",
            "person.thu": "Chị Thư",
        }
        sup.config.house_profile["house"].setdefault("routines_entities", {})["medicine_reminders"] = [
            {
                "time": "07:10",
                "person_entity": "person.thuan",
                "tts_message": "Uống thuốc đi mẹ êiii",
                "zalo_title": "💊 Nhắc Mẹ uống thuốc",
                "zalo_message": "Dạ đã đến 07:10 mà em thấy Mẹ không ở nhà nên em nhắn qua Zalo nhắc Mẹ uống thuốc đúng giờ ạ!",
            }
        ]
        sup.context_engine.load_all_states(states)

        seen_prompts: list[str] = []

        class _FakeBrain:
            has_healthy_provider = True

            async def generate_text(self, sys_p: str, user_p: str, **_kw):
                seen_prompts.append(user_p)
                # Simulate AI obeying target_person and varying naturally
                return "Dạ Mẹ ơi, đã 07:10 rồi ạ — Mẹ nhớ uống thuốc đúng giờ nhé!", "mock"

        sup.voice_engine._ai_brain = _FakeBrain()  # type: ignore[assignment]
        sup.voice_engine.enabled = True
        sup.voice_engine.use_ai_generation = True

        res = await sup.utilities.tick(now_dt=_dt.datetime(2026, 12, 31, 7, 10), now_ts=1000.0)
        assert "medicine_zalo" in (res.get("morning_routines") or [])
        assert len(seen_prompts) == 1
        assert "Người nhận nhắc nhở: Mẹ Thuận" in seen_prompts[0]
        zalo_calls = [c for c in ha.calls if c[0] == "zalo_bot" and c[1] == "send_message"]
        assert len(zalo_calls) == 1
        msg = zalo_calls[0][2]["message"]
        assert "Mẹ" in msg
        assert "Uyên" not in msg and "Thư" not in msg
    finally:
        await sup.memory_engine.close()
