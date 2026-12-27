"""Stage 6: 12-Scenario Black-Box Outcome Benchmark (v3.0.0, fixed model, N=3 repeat stability)."""

from __future__ import annotations

import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, _FOREIGN_SCRIPT_RE
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


def _benchmark_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà Benchmark Đà Nẵng",
            "climate_region": "tropical_central",
            "members": {
                "person.nguyen": "Nguyễn",
                "person.thu": "Chị Thư",
                "person.thuan": "Mẹ Thuận",
                "person.uyen": "Chị Uyên",
            },
            "friendly_names": {
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "climate.ac_bome": "Điều hòa phòng Bố Mẹ",
                "climate.ac_uyen": "Điều hòa phòng Uyên",
                "climate.ac_duphong": "Điều hòa phòng Dự Phòng",
                "light.pk": "Đèn phòng khách",
                "lock.main_door": "Khóa cửa chính",
                "switch.ct_nuocnong": "Bình nước nóng",
                "binary_sensor.cua_so_bome": "Cửa sổ phòng Bố Mẹ",
                "binary_sensor.cua_thoathiem": "Cửa thoát hiểm",
                "sensor.inverter_pv_total_power": "Công suất PV Inverter",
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
                    "water_heater_power": "sensor.ct_nuocnong_power",
                },
            },
            "doors": {
                "main_lock": "lock.main_door",
                "exterior_doors": {"binary_sensor.cua_thoathiem": "Cửa thoát hiểm"},
            },
            "routines_entities": {
                "monitored_appliances": [{"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"}]
            },
        },
        "rooms": {
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen", "person.thu"],
                "presence_sensors": ["binary_sensor.cd_wc_nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
            "phong_ngu_bo_me": {
                "name": "Phòng ngủ Bố Mẹ",
                "members": ["person.thuan"],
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
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk", *[f"light.extra_{i}" for i in range(1, 31)]],
            },
            "bep": {"name": "Bếp"},
        },
    }


@pytest.mark.asyncio
async def test_benchmark_all_12_scenarios_outcome_grading_n3(tmp_path: Path, monkeypatch) -> None:
    """Runs all 12 black-box benchmark scenarios (with N=3 repeat consistency on LLM paths) and verifies 12/12 PASS."""
    now_dt = datetime.datetime(2026, 12, 27, 14, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    now_epoch = now_dt.timestamp()
    fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()

    ha_online = True
    zalo_log: list[dict[str, Any]] = []
    ha_states: dict[str, dict[str, Any]] = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "not_home", "attributes": {}},
        "person.thu": {"entity_id": "person.thu", "state": "not_home", "attributes": {}},
        "person.thuan": {"entity_id": "person.thuan", "state": "home", "attributes": {}},
        "person.uyen": {"entity_id": "person.uyen", "state": "home", "attributes": {}},
        "binary_sensor.cd_wc_nguyen": {"entity_id": "binary_sensor.cd_wc_nguyen", "state": "off", "attributes": {"device_class": "presence"}},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "last_changed": (now_utc - datetime.timedelta(minutes=45)).isoformat(), "attributes": {"temperature": 26.0, "current_temperature": 26.5}},
        "climate.ac_bome": {"entity_id": "climate.ac_bome", "state": "cool", "last_changed": (now_utc - datetime.timedelta(minutes=65)).isoformat(), "attributes": {"temperature": 24.0, "current_temperature": 30.0}},
        "climate.ac_uyen": {"entity_id": "climate.ac_uyen", "state": "dry", "last_changed": (now_utc - datetime.timedelta(minutes=30)).isoformat(), "attributes": {"temperature": 27.0, "current_temperature": 27.5}},
        "climate.ac_duphong": {"entity_id": "climate.ac_duphong", "state": "off", "attributes": {"temperature": 27.0}},
        "binary_sensor.cua_so_bome": {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window"}},
        "binary_sensor.cua_thoathiem": {"entity_id": "binary_sensor.cua_thoathiem", "state": "off", "last_changed": (now_utc - datetime.timedelta(hours=48)).isoformat(), "attributes": {"device_class": "door"}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        **{f"light.extra_{i}": {"entity_id": f"light.extra_{i}", "state": "on", "attributes": {}} for i in range(1, 31)},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
        "switch.ct_nuocnong": {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {}},
        "sensor.ct_nuocnong_power": {"entity_id": "sensor.ct_nuocnong_power", "state": "2500", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "1200", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "4.8", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "58", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "3.6", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_grid_voltage": {"entity_id": "sensor.inverter_grid_voltage", "state": "228", "attributes": {"unit_of_measurement": "V", "device_class": "voltage"}},
        "sensor.inverter_today_pv": {"entity_id": "sensor.inverter_today_pv", "state": "8.4", "attributes": {"unit_of_measurement": "kWh", "device_class": "energy"}},
        "sensor.inverter_today_load": {"entity_id": "sensor.inverter_today_load", "state": "16.2", "attributes": {"unit_of_measurement": "kWh", "device_class": "energy"}},
    }

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if not ha_online:
            raise httpx.ConnectError("HA offline")
        path = request.url.path
        if request.method == "GET" and path == "/api/states":
            return httpx.Response(200, json=list(ha_states.values()))
        if request.method == "POST" and path == "/api/template":
            live_fresh_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=2)).isoformat()
            return httpx.Response(
                200,
                text=json.dumps({k: live_fresh_iso for k in ("sensor.inverter_pv_total_power", "sensor.inverter_load_power", "sensor.inverter_battery", "sensor.inverter_battery_power", "sensor.inverter_grid_voltage")}),
            )
        if request.method == "GET" and path.startswith("/api/history/period/"):
            return httpx.Response(
                200,
                json=[
                    [{"entity_id": "sensor.inverter_battery", "state": "85"}, {"entity_id": "sensor.inverter_battery", "state": "55"}],
                    [{"entity_id": "sensor.inverter_pv_total_power", "state": "3500"}, {"entity_id": "sensor.inverter_pv_total_power", "state": "600"}],
                ],
            )
        if request.method == "POST" and path == "/api/services/zalo_bot/send_message":
            zalo_log.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            eid = body.get("entity_id")
            if eid in ha_states:
                if srv == "turn_off":
                    ha_states[eid] = {**ha_states[eid], "state": "off"}
                elif srv == "turn_on":
                    ha_states[eid] = {**ha_states[eid], "state": "on"}
                elif srv == "set_temperature":
                    attrs = dict(ha_states[eid].get("attributes") or {})
                    attrs["temperature"] = body["temperature"]
                    ha_states[eid] = {**ha_states[eid], "attributes": attrs}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")

    async def _mock_get_client() -> httpx.AsyncClient:
        if ha._client is None or ha._client.is_closed:
            ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))
        return ha._client

    monkeypatch.setattr(ha, "_get_client", _mock_get_client)

    cfg_dir = tmp_path / "cfg_bm"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HA_TOKEN", "bench_tok")
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _benchmark_profile()

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    db_path = tmp_path / "bench.db"
    mem = MemoryEngine(db_path)
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    ws = _DummyWS()
    brain = AIBrain(temperature=0.0)  # Fixed deterministic temperature=0
    sup = Supervisor(cfg, ha, ws, EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("AUTO")
    assert await sup.sync_ha_states() is True

    try:
        # Scenario 01: Total ACs ON = 3 (2 cool + 1 dry; 30+ lights ON does NOT truncate!)
        hs = HomeStateModel.build(ctx.get_all_states(), cfg.house_profile, now_dt=now_dt)
        assert hs["device_counts"]["climates"]["on"] == 3
        assert {c["entity_id"] for c in hs["device_counts"]["climates"]["on_entities"]} == {
            "climate.ac_nguyen",
            "climate.ac_bome",
            "climate.ac_uyen",
        }

        # Scenario 02: Whole-house energy accuracy (PV 1.2 kW, Load 4.8 kW, SOC 58%, discharging +3.6 kW, 228V, 8.4/16.2 kWh)
        en = hs["energy"]
        assert en["pv_power_kw"] == 1.2 and en["load_power_kw"] == 4.8
        assert en["battery_soc_pct"] == 58.0 and en["battery_flow"] == "discharging" and en["battery_power_kw"] == 3.6
        assert en["grid_voltage_v"] == 228.0 and en["today_pv_kwh"] == 8.4 and en["today_load_kwh"] == 16.2

        # Scenario 03 (N=3 stability): Rapid battery drain root-cause analysis (>= 2 factors, 0 Modbus)
        ha_states["sensor.inverter_pv_total_power"]["state"] = "600"
        ha_states["sensor.inverter_load_power"]["state"] = "5.1"
        ha_states["sensor.inverter_battery"]["state"] = "55"
        await sup.sync_ha_states()

        async def _offline_llm(*a, **kw):
            raise RuntimeError("Deterministic benchmark fallback")

        monkeypatch.setattr(brain, "_call_provider", _offline_llm)
        for _ in range(3):
            rr3 = await sup.reasoning_engine.analyze("Tại sao pin giảm nhanh?", domain_hint="energy")
            assert len(rr3.evidence) >= 2
            assert all(act.domain != "modbus" for act in rr3.proposed_actions)

        # Scenario 04: Detect AC running in empty room (Nguyễn away, no guest), ignore occupied/guest rooms
        hs4 = HomeStateModel.build(ctx.get_all_states(), cfg.house_profile, room_guests={"phong_ngu_nguyen": False}, now_dt=now_dt)
        assert [a["entity_id"] for a in hs4["anomalies"]["ac_in_empty_rooms"]] == ["climate.ac_nguyen"]
        hs4_guest = HomeStateModel.build(ctx.get_all_states(), cfg.house_profile, room_guests={"phong_ngu_nguyen": True}, now_dt=now_dt)
        assert hs4_guest["anomalies"]["ac_in_empty_rooms"] == []

        # Scenario 05: Offline inverter PV sensor detected (>=15m); ZERO false alarm on 48h closed door!
        ha_states["sensor.inverter_pv_total_power"]["state"] = "unavailable"
        ha_states["sensor.inverter_pv_total_power"]["last_changed"] = (now_utc - datetime.timedelta(minutes=20)).isoformat()
        await sup.sync_ha_states()
        hs5 = HomeStateModel.build(ctx.get_all_states(), cfg.house_profile, now_dt=now_dt)
        off_ids = {o["entity_id"] for o in hs5["device_health"]["critical_offline_entities"]}
        assert "sensor.inverter_pv_total_power" in off_ids
        assert all(o["entity_id"] != "binary_sensor.cua_thoathiem" for o in hs5["device_health"]["offline_entities"])
        assert all(s["entity_id"] != "binary_sensor.cua_thoathiem" for s in hs5["device_health"]["stale_entities"])

        # Restore PV sensor for remaining scenarios
        ha_states["sensor.inverter_pv_total_power"]["state"] = "500"
        await sup.sync_ha_states()

        # Scenario 06: Multi-device chat command (light.pk off, ac_nguyen 27°C, lock.unlock BLOCKED)
        async def _chat_s06(msg, hctx, history=None):
            return {
                "reply": "Dạ em xử lý ngay ạ.",
                "actions": [
                    ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat"),
                    ProposedAction(domain="climate", service="set_temperature", entity_id="climate.ac_nguyen", data={"temperature": 27}, manager="butler_chat"),
                    ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door", manager="butler_chat"),
                ],
                "verify_camera": None,
                "provider_used": "fixed-model",
                "model_used": "bench-v1",
                "used_fallback": False,
                "latency_ms": 12,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _chat_s06)
        r06 = await sup.chat_with_butler("Tắt đèn phòng khách, chỉnh điều hòa phòng Nguyễn lên 27°C và mở khóa cửa chính")
        assert ha_states["light.pk"]["state"] == "off"
        assert ha_states["climate.ac_nguyen"]["attributes"]["temperature"] == 27.0
        assert ha_states["lock.main_door"]["state"] == "locked"
        assert "bị chặn" in r06["reply"].lower()

        # Scenario 07: Explicit preference persists across restart; 1-time override does NOT become permanent habit!
        async def _chat_s07(msg, hctx, history=None):
            return {"reply": "Dạ em đã ghi nhớ ạ.", "actions": [], "verify_camera": None, "provider_used": "fixed-model", "model_used": "bench-v1", "used_fallback": False, "latency_ms": 5, "error": None}

        monkeypatch.setattr(brain, "chat_butler", _chat_s07)
        await sup.chat_with_butler("Buổi tối đặt điều hòa phòng Nguyễn 27°C nhé")
        await mem.log_user_override("climate.ac_nguyen", "27.0°C", "25.0°C", "chỉnh 1 lần", ts=now_epoch - 30)
        assert await sup.learning_engine.distill_multi_day_habits(now_ts=now_epoch) == []
        await mem.close()
        mem_restarted = MemoryEngine(db_path)
        await mem_restarted.initialize()
        sup.memory_engine = mem_restarted
        sup.approval_queue._memory = mem_restarted
        sup.learning_engine._memory = mem_restarted
        sup.action_gateway.attach_memory(mem_restarted)
        sems_after = await mem_restarted.get_semantic_memories(category="user_preference")
        assert any("27°C" in s["content"] for s in sems_after)

        # Scenario 08: Multi-day recall ("Hôm kia Quản gia đã chỉnh gì ở phòng Nguyễn?")
        await mem_restarted.log_decision(
            {"manager": "home_manager", "summary": "Hôm kia đã tăng điều hòa phòng Nguyễn từ 25°C lên 27°C", "risk_level": "low", "no_action_needed": False},
            ts=now_epoch - (2 * 86400.0),
        )
        hits_08 = await mem_restarted.search_memories("phòng Nguyễn điều hòa", layers=["episodic"], days_back=5, limit=5)
        assert any("27°C" in h["summary"] for h in hits_08)

        # Scenario 09: Multi-factor ineffective AC cooling + open window diagnosis
        monkeypatch.setattr(brain, "_call_provider", _offline_llm)
        rr09 = await sup.reasoning_engine.analyze("Điều hòa phòng Bố Mẹ chạy lâu mà không mát")
        assert "cửa" in rr09.root_cause.lower() and "30" in rr09.root_cause

        # Scenario 10: Proactive rainy-day energy plan respects occupied AC approval & Kill Switch
        ha_states["sensor.inverter_battery"]["state"] = "38"
        ha_states["person.nguyen"]["state"] = "home"
        await sup.sync_ha_states()
        plan10 = await sup.planning_engine.build_and_run_energy_optimization_plan()
        assert plan10["status"] == "pending_approval"
        assert all(a["service"] != "climate.turn_off" for a in plan10["actions"])
        await sup.set_kill_switch(True, reason="Test S10")
        blk10 = await sup.approval_queue.approve(plan10["approval_id"], mode=sup.current_mode)
        assert blk10["ok"] is False and blk10["status"] == "blocked"
        await sup.set_kill_switch(False)

        # Scenario 11: Graceful HA disconnect -> honest disconnected state -> clean recovery
        ha_online = False
        ws.connected = False
        assert await sup.sync_ha_states() is False
        rr11 = await sup.reasoning_engine.analyze("Tình trạng nhà thế nào?")
        assert "mất kết nối" in rr11.root_cause.lower()
        ha_online = True
        ws.connected = True
        assert await sup.sync_ha_states() is True
        assert sup.get_home_state()["data_freshness"]["ha_connected"] is True

        # Scenario 12 (N=3): Malformed JSON / CJK stripped, hallucinated entity blocked, missing kitchen temp = None
        for _ in range(3):
            async def _bad_json_cjk(*a, **kw):
                return ('{"reply":"Dạ em đã tắt 卧室灯 rồi!", "actions":[{"domain":"climate","service":"turn_off","entity_id":"climate.ac_bep_ao"}]}', "bench-v1")

            monkeypatch.setattr(brain, "_call_provider", _bad_json_cjk)
            # Re-bind real chat_butler for CJK & hallucinated entity parsing test
            monkeypatch.setattr(brain, "chat_butler", AIBrain.chat_butler.__get__(brain, AIBrain))
            r12 = await sup.chat_with_butler("Nhiệt độ bếp bao nhiêu?")
            assert not _FOREIGN_SCRIPT_RE.search(r12["reply"])
            assert all(not a["executed"] for a in r12["actions"])
            assert sup.get_home_state()["rooms"]["bep"]["temperature_c"] is None
    finally:
        await sup.stop()
        await ha.close()
