"""Unit tests for Stage 3 Commit 1: HomeStateModel, /api/template last_reported, and pre-Stage 3 fixes."""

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


def test_home_state_model_counts_energy_anomalies_and_room_temps() -> None:
    hp = _sample_house_profile()
    now_dt = datetime.datetime(2026, 12, 27, 13, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    t_45m_ago = (now_utc - datetime.timedelta(minutes=45)).isoformat()
    t_65m_ago = (now_utc - datetime.timedelta(minutes=65)).isoformat()

    states: dict[str, dict[str, Any]] = {
        # Presence: Nguyễn & Thư away, Mẹ Thuận & Uyên home
        "person.nguyen": {"entity_id": "person.nguyen", "state": "not_home", "attributes": {}},
        "person.thu": {"entity_id": "person.thu", "state": "not_home", "attributes": {}},
        "person.thuan": {"entity_id": "person.thuan", "state": "home", "attributes": {}},
        "person.uyen": {"entity_id": "person.uyen", "state": "home", "attributes": {}},
        "binary_sensor.cd_wc_nguyen": {"entity_id": "binary_sensor.cd_wc_nguyen", "state": "off", "attributes": {"device_class": "presence"}},
        "binary_sensor.cd_wc_bome": {"entity_id": "binary_sensor.cd_wc_bome", "state": "off", "attributes": {"device_class": "presence"}},
        "binary_sensor.pk_person_occupancy": {"entity_id": "binary_sensor.pk_person_occupancy", "state": "off", "attributes": {"device_class": "occupancy"}},
        # 4 ACs: 2 cool + 1 dry + 1 off
        "climate.ac_nguyen": {
            "entity_id": "climate.ac_nguyen",
            "state": "cool",
            "last_changed": t_45m_ago,
            "attributes": {"temperature": 26, "current_temperature": 26.5},
        },
        "climate.ac_bome": {
            "entity_id": "climate.ac_bome",
            "state": "cool",
            "last_changed": t_65m_ago,
            "attributes": {"temperature": 24, "current_temperature": 30.0},
        },
        "climate.ac_uyen": {
            "entity_id": "climate.ac_uyen",
            "state": "dry",
            "last_changed": t_45m_ago,
            "attributes": {"temperature": 27, "current_temperature": 27.5},
        },
        "climate.ac_duphong": {
            "entity_id": "climate.ac_duphong",
            "state": "off",
            "attributes": {"temperature": 27, "current_temperature": 29.0},
        },
        # Open window in Bố Mẹ's room -> ineffective cooling cross-reference!
        "binary_sensor.cua_so_bome": {
            "entity_id": "binary_sensor.cua_so_bome",
            "state": "on",
            "attributes": {"device_class": "window"},
        },
        "binary_sensor.cua_thoathiem": {
            "entity_id": "binary_sensor.cua_thoathiem",
            "state": "off",
            "attributes": {"device_class": "door"},
        },
        # 30 lights ON (proves zero [:25] truncation!)
        **{
            f"light.bulk_{i}": {"entity_id": f"light.bulk_{i}", "state": "on", "attributes": {"friendly_name": f"Đèn {i}"}}
            for i in range(1, 29)
        },
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
        "light.nguyen": {"entity_id": "light.nguyen", "state": "on", "attributes": {}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "on", "attributes": {}},
        "light.bep": {"entity_id": "light.bep", "state": "off", "attributes": {}},
        # Monitored heavy switch ON
        "switch.ct_nuocnong": {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {}},
        "sensor.ct_nuocnong_power": {"entity_id": "sensor.ct_nuocnong_power", "state": "2450", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        # Energy metrics (mixed W/kW & Wh/kWh to verify normalization)
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "1200", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "4.8", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "58", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "3.6", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_grid_voltage": {"entity_id": "sensor.inverter_grid_voltage", "state": "228.4", "attributes": {"unit_of_measurement": "V", "device_class": "voltage"}},
        "sensor.inverter_today_pv": {"entity_id": "sensor.inverter_today_pv", "state": "8400", "attributes": {"unit_of_measurement": "Wh", "device_class": "energy"}},
        "sensor.inverter_today_load": {"entity_id": "sensor.inverter_today_load", "state": "16.2", "attributes": {"unit_of_measurement": "kWh", "device_class": "energy"}},
        "input_boolean.offgrid_shed": {"entity_id": "input_boolean.offgrid_shed", "state": "off", "attributes": {}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
    }

    now_epoch = now_dt.timestamp()
    soc_hist = [(now_epoch - 3600.0, 73.0), (now_epoch, 58.0)]  # -15 %/hour drain

    hs = HomeStateModel.build(
        states,
        hp,
        room_guests={"phong_ngu_nguyen": False},
        soc_history=soc_hist,
        ha_connected=True,
        last_sync_ts=now_epoch - 10.0,
        now_dt=now_dt,
    )

    # 1. Exact counts (NO truncation even with 31 lights + 3 ACs + 1 heater = 35 active devices!)
    assert hs["device_counts"]["climates"]["total"] == 4
    assert hs["device_counts"]["climates"]["on"] == 3
    assert hs["device_counts"]["climates"]["by_mode"] == {"cool": 2, "dry": 1}
    assert hs["device_counts"]["lights"]["on"] == 31
    assert hs["device_counts"]["total_active_devices"] == 35

    # 2. Presence & room occupancy
    assert hs["presence"]["people_home_count"] == 2
    assert hs["presence"]["people_away_count"] == 2
    assert hs["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "empty"
    assert hs["rooms"]["phong_ngu_bo_me"]["occupancy_status"] == "occupied"
    assert hs["rooms"]["phong_khach"]["occupancy_status"] == "empty"
    assert hs["rooms"]["bep"]["occupancy_status"] == "unknown"  # honest: no members & no presence sensor
    assert hs["rooms"]["bep"]["temperature_c"] is None  # honest: no temp sensor in kitchen!
    assert hs["rooms"]["phong_ngu_nguyen"]["temperature_c"] == 26.5

    # 3. AC in empty room + guest_mode protection
    assert [a["entity_id"] for a in hs["anomalies"]["ac_in_empty_rooms"]] == ["climate.ac_nguyen"]
    hs_guest = HomeStateModel.build(states, hp, room_guests={"phong_ngu_nguyen": True}, now_dt=now_dt)
    assert hs_guest["anomalies"]["ac_in_empty_rooms"] == []
    assert hs_guest["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "occupied"

    # 4. Ineffective cooling cross-referenced with open window in Phòng ngủ Bố Mẹ
    ineff = hs["anomalies"]["ac_ineffective_cooling"]
    assert len(ineff) == 1 and ineff[0]["entity_id"] == "climate.ac_bome"
    assert ineff[0]["delta_c"] == 6.0
    assert any(d["entity_id"] == "binary_sensor.cua_so_bome" for d in ineff[0]["open_doors_in_room"])

    # 5. Normalized energy model (W/kW, Wh/kWh, discharging, -15%/h, hours to 15% reserve)
    en = hs["energy"]
    assert en["pv_power_w"] == 1200.0 and en["pv_power_kw"] == 1.2
    assert en["load_power_w"] == 4800.0 and en["load_power_kw"] == 4.8
    assert en["battery_power_w"] == 3600.0 and en["battery_flow"] == "discharging"
    assert en["today_pv_kwh"] == 8.4 and en["today_load_kwh"] == 16.2
    assert en["soc_rate_pct_per_hour"] == -15.0
    # Usable kWh = 16 * (58 - 15) / 100 = 6.88 kWh; at 3.6 kW -> 1.91h
    assert en["estimated_hours_to_reserve"] == pytest.approx(1.91, abs=0.05)
    assert any(h["entity_id"] == "switch.ct_nuocnong" and h.get("power_w") == 2450.0 for h in en["heavy_loads_active"])

    # 6. Compact LLM context preserves exact counts and null kitchen temp
    llm_ctx = HomeStateModel.to_llm_context(hs)
    assert llm_ctx["exact_counts"]["climates_on"] == 3
    assert llm_ctx["exact_counts"]["lights_on"] == 31
    assert llm_ctx["room_temperatures_c"]["Bếp"] is None


def test_home_state_model_offline_and_template_stale_rules() -> None:
    hp = _sample_house_profile()
    day_dt = datetime.datetime(2026, 12, 27, 14, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    day_utc = day_dt.astimezone(datetime.timezone.utc)
    night_dt = datetime.datetime(2026, 12, 27, 22, 30, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    night_utc = night_dt.astimezone(datetime.timezone.utc)

    states: dict[str, dict[str, Any]] = {
        # Critical inverter sensor unavailable 25m -> offline!
        "sensor.inverter_load_power": {
            "entity_id": "sensor.inverter_load_power",
            "state": "unavailable",
            "last_changed": (day_utc - datetime.timedelta(minutes=25)).isoformat(),
            "attributes": {"device_class": "power"},
        },
        # Stateless input_button & tts unknown for 10 hours -> MUST NOT be flagged offline!
        "input_button.thay_loi_loc": {
            "entity_id": "input_button.thay_loi_loc",
            "state": "unknown",
            "last_changed": (day_utc - datetime.timedelta(hours=10)).isoformat(),
            "attributes": {},
        },
        "tts.google_vi": {
            "entity_id": "tts.google_vi",
            "state": "unknown",
            "last_changed": (day_utc - datetime.timedelta(hours=10)).isoformat(),
            "attributes": {},
        },
        # Door contact off for 48 hours -> MUST NEVER be flagged stale or offline!
        "binary_sensor.cua_thoathiem": {
            "entity_id": "binary_sensor.cua_thoathiem",
            "state": "off",
            "last_changed": (day_utc - datetime.timedelta(hours=48)).isoformat(),
            "last_reported": (day_utc - datetime.timedelta(hours=48)).isoformat(),
            "attributes": {"device_class": "door"},
        },
        # Continuous telemetry PV sensor (0 W) and Battery SOC
        "sensor.inverter_pv_total_power": {
            "entity_id": "sensor.inverter_pv_total_power",
            "state": "0",
            "last_reported": (day_utc - datetime.timedelta(minutes=40)).isoformat(),
            "attributes": {"unit_of_measurement": "W", "device_class": "power"},
        },
        "sensor.inverter_battery": {
            "entity_id": "sensor.inverter_battery",
            "state": "65",
            "last_reported": (day_utc - datetime.timedelta(minutes=40)).isoformat(),
            "attributes": {"unit_of_measurement": "%", "device_class": "battery"},
        },
        # Environment sensor (120m threshold)
        "sensor.outdoor_temp": {
            "entity_id": "sensor.outdoor_temp",
            "state": "28.5",
            "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"},
        },
    }

    # 1. Without /api/template live_last_reported -> stale_check_active=False, ZERO stale false alarms (HA #181392 guard!)
    hs_no_tpl = HomeStateModel.build(states, hp, live_last_reported={}, now_dt=day_dt)
    assert hs_no_tpl["device_health"]["offline_count"] == 1
    assert hs_no_tpl["device_health"]["critical_offline_count"] == 1
    assert hs_no_tpl["device_health"]["critical_offline_entities"][0]["entity_id"] == "sensor.inverter_load_power"
    assert hs_no_tpl["device_health"]["stale_check_active"] is False
    assert hs_no_tpl["device_health"]["stale_count"] == 0

    # 2. With /api/template live_last_reported during DAYTIME:
    #    - PV (40m > 15m) & Battery (40m > 15m) flagged stale
    #    - outdoor_temp (60m < 120m) NOT stale; door contact (48h) NEVER stale!
    live_lr_day = {
        "binary_sensor.cua_thoathiem": (day_utc - datetime.timedelta(hours=48)).isoformat(),
        "sensor.inverter_pv_total_power": (day_utc - datetime.timedelta(minutes=40)).isoformat(),
        "sensor.inverter_battery": (day_utc - datetime.timedelta(minutes=40)).isoformat(),
        "sensor.outdoor_temp": (day_utc - datetime.timedelta(minutes=60)).isoformat(),
    }
    hs_day = HomeStateModel.build(states, hp, live_last_reported=live_lr_day, now_dt=day_dt)
    stale_ids_day = {s["entity_id"] for s in hs_day["device_health"]["stale_entities"]}
    assert stale_ids_day == {"sensor.inverter_pv_total_power", "sensor.inverter_battery"}

    # 3. During NIGHTTIME (22:30): PV = 0 W is EXEMPT, while Battery (40m) and outdoor_temp (150m > 120m) ARE flagged stale!
    live_lr_night = {
        "sensor.inverter_pv_total_power": (night_utc - datetime.timedelta(minutes=40)).isoformat(),
        "sensor.inverter_battery": (night_utc - datetime.timedelta(minutes=40)).isoformat(),
        "sensor.outdoor_temp": (night_utc - datetime.timedelta(minutes=150)).isoformat(),
    }
    hs_night = HomeStateModel.build(states, hp, live_last_reported=live_lr_night, now_dt=night_dt)
    stale_ids_night = {s["entity_id"] for s in hs_night["device_health"]["stale_entities"]}
    assert stale_ids_night == {"sensor.inverter_battery", "sensor.outdoor_temp"}

    # 4. Template entity selector picks ONLY continuous telemetry & environment sensors (never binary_sensor doors!)
    selected = select_telemetry_entities_for_template(states, hp)
    assert "sensor.inverter_pv_total_power" in selected
    assert "sensor.inverter_battery" in selected
    assert "sensor.outdoor_temp" in selected
    assert "binary_sensor.cua_thoathiem" not in selected
    assert "input_button.thay_loi_loc" not in selected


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
                    "sensor.inverter_battery": "2026-12-27T07:01:00+00:00",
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
            "sensor.inverter_battery": "2026-12-27T07:01:00+00:00",
        }
        assert len(captured_templates) == 1
        assert "1+1" not in captured_templates[0]
        assert "last_reported.isoformat()" in captured_templates[0]
    finally:
        await ha.close()


@pytest.mark.asyncio
async def test_stage3_commit1_small_fixes_honest_chat_reply_security_bucket_and_home_state_api(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. Small Fix #2: LLM-driven security_manager shares 'ai' bucket; deterministic security deterrent has its OWN bucket!
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["global_rate_limit_per_min"] = 2
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies, rate_limit_window_sec=5.0)
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_on", entity_id="light.a", manager="security_manager")) == "ai"
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_on", entity_id="light.a", manager="security_vision_deterrent")) == "security"
    assert pe.get_rate_limit_bucket(ProposedAction(domain="light", service="turn_off", entity_id="light.a", manager="security_deterrent_auto_off")) == "security"

    ha_states = {
        "light.ai_1": {"entity_id": "light.ai_1", "state": "on", "attributes": {"friendly_name": "Đèn AI 1"}},
        "light.ai_2": {"entity_id": "light.ai_2", "state": "on", "attributes": {"friendly_name": "Đèn AI 2"}},
        "light.sec_llm": {"entity_id": "light.sec_llm", "state": "off", "attributes": {"friendly_name": "Đèn LLM"}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "off", "attributes": {"friendly_name": "Đèn cổng"}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {"friendly_name": "Khóa cửa chính"}},
    }

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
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
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _sample_house_profile()

    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(ha_states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "s3c1.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=False)
    notifier.attach_context(ctx)

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    brain = AIBrain()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("stage2_basic")
    sup._last_ha_sync_ok = True

    try:
        # Fill 'ai' bucket (2/2) with home_manager -> security_manager (LLM) MUST be blocked,
        # while security_vision_deterrent & security_deterrent_auto_off MUST succeed!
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

        # 2. Small Fix #1: Chat reconciles reply when Kill Switch blocks command (NEVER says "đã tắt"!)
        await sup.set_kill_switch(True, reason="Bảo trì điện")

        captured_house_ctx: dict[str, Any] = {}

        async def _fake_chat_ks(msg, hctx, history=None):
            captured_house_ctx.clear()
            captured_house_ctx.update(hctx)
            return {
                "reply": "Dạ em đã tắt Đèn phòng khách rồi ạ!",
                "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 15,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat_ks)
        chat_blocked = await sup.chat_with_butler("Tắt đèn phòng khách")
        assert "home_state" in captured_house_ctx
        assert "exact_counts" in captured_house_ctx["home_state"]
        assert "đã tắt" not in chat_blocked["reply"].lower()
        assert "kill switch" in chat_blocked["reply"].lower()
        assert ha_states["light.pk"]["state"] == "on"

        # 3. Partial block in Chat: light.pk succeeds, lock.main_door blocked -> honest mixed reply!
        await sup.set_kill_switch(False)

        async def _fake_chat_mixed(msg, hctx, history=None):
            return {
                "reply": "Dạ em đã tắt đèn và mở khóa cửa chính rồi ạ!",
                "actions": [
                    ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat"),
                    ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door", manager="butler_chat"),
                ],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 15,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat_mixed)
        chat_mixed = await sup.chat_with_butler("Tắt đèn phòng khách và mở khóa cửa chính")
        assert ha_states["light.pk"]["state"] == "off"
        assert ha_states["lock.main_door"]["state"] == "locked"
        assert "đã thực hiện được" in chat_mixed["reply"].lower()
        assert "bị chặn" in chat_mixed["reply"].lower()
        assert "khóa cửa chính" in chat_mixed["reply"].lower()

        # 4. GET /home-state works via real FastAPI middleware
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ingress_client:
            r_hs = await ingress_client.get("/home-state")
            assert r_hs.status_code == 200
            body = r_hs.json()
            assert body["device_counts"]["lights"]["total"] >= 4
            assert body["data_freshness"]["ha_connected"] is True
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
