"""Tests for Stage 5: PlanningEngine, ProactiveEngine (0-LLM + direct Zalo), LearningEngine (multi-day anti-fluke), and A-08 dedup."""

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
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


@pytest.mark.asyncio
async def test_proactive_direct_zalo_when_llm_offline_planning_and_learning_anti_fluke(
    tmp_path: Path, monkeypatch
) -> None:
    zalo_messages: list[dict[str, Any]] = []
    ha_states: dict[str, dict[str, Any]] = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "climate.ac_nguyen": {
            "entity_id": "climate.ac_nguyen",
            "state": "cool",
            "last_changed": (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=60)).isoformat(),
            "attributes": {"friendly_name": "Điều hòa phòng Nguyễn", "temperature": 25.0, "current_temperature": 25.5},
        },
        "climate.ac_bome": {
            "entity_id": "climate.ac_bome",
            "state": "cool",
            "last_changed": (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=65)).isoformat(),
            "attributes": {"friendly_name": "Điều hòa phòng Bố Mẹ", "temperature": 24.0, "current_temperature": 30.0},
        },
        "binary_sensor.cua_so_bome": {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window", "friendly_name": "Cửa sổ Bố Mẹ"}},
        "sensor.inverter_pv_total_power": {
            "entity_id": "sensor.inverter_pv_total_power",
            "state": "600",
            "attributes": {"friendly_name": "Công suất PV", "unit_of_measurement": "W", "device_class": "power"},
        },
        "sensor.inverter_fault_code": {
            "entity_id": "sensor.inverter_fault_code",
            "state": "F24_INVERTER_OVERLOAD",
            "attributes": {"friendly_name": "Mã lỗi Inverter"},
        },
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "36", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "3.2", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "3.8", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
    }

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/services/zalo_bot/send_message":
            zalo_messages.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            eid = body.get("entity_id")
            if eid in ha_states and srv == "set_temperature":
                ha_states[eid]["attributes"]["temperature"] = body["temperature"]
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))

    cfg_dir = tmp_path / "cfg_s5"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = {
        "house": {
            "name": "Nhà mẫu",
            "members": {"person.nguyen": "Nguyễn"},
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "pv_peak_w": 8680,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "inverter_fault": "sensor.inverter_fault_code",
                },
            },
        },
        "rooms": {
            "phong_ngu_nguyen": {"name": "Phòng ngủ Nguyễn", "members": ["person.nguyen"], "climates": ["climate.ac_nguyen"]},
            "phong_ngu_bo_me": {"name": "Phòng ngủ Bố Mẹ", "climates": ["climate.ac_bome"], "sensors": ["binary_sensor.cua_so_bome"]},
        },
    }

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(ha_states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "s5.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=60)
    notifier.attach_context(ctx)

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    brain = AIBrain()

    # Simulate completely dead LLM!
    async def _dead_llm(*args, **kwargs):
        raise RuntimeError("All LLM providers offline")

    monkeypatch.setattr(brain, "_call_provider", _dead_llm)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    sup.set_mode("AUTO")

    try:
        # 1. ProactiveEngine detects REAL inverter fault + AC ineffective cooling w/ open window
        #    AND delivers direct Zalo alerts EVEN THOUGH LLM is 100% dead!
        scan = await sup.proactive_engine.scan_and_act()
        topics = {i["topic_key"] for i in scan["incidents"]}
        assert "proactive_inverter_fault" in topics
        assert "proactive_ac_ineffective" in topics
        assert len(zalo_messages) >= 2
        assert any("F24_INVERTER_OVERLOAD" in m.get("message", "") or "inverter" in m.get("message", "").lower() for m in zalo_messages)
        assert any("Cửa sổ Bố Mẹ" in m.get("message", "") for m in zalo_messages)

        # Second scan immediately after -> anti-spam cooldown suppresses duplicate alerts!
        zalo_before = len(zalo_messages)
        scan2 = await sup.proactive_engine.scan_and_act()
        assert scan2["handled_count"] == 0 and scan2["suppressed_count"] >= 2
        assert len(zalo_messages) == zalo_before

        # 2. PlanningEngine rainy-day energy optimization: proposes gentle +1°C adjustment on occupied AC via ApprovalQueue
        #    (NEVER turns off AC on people, NEVER touches Modbus!)
        plan = await sup.planning_engine.build_and_run_energy_optimization_plan()
        assert plan["status"] == "pending_approval"
        assert plan["approval_id"] is not None
        assert len(plan["actions"]) >= 1
        assert all(a["service"] != "climate.turn_off" for a in plan["actions"])
        assert ha_states["climate.ac_nguyen"]["attributes"]["temperature"] == 25.0  # unchanged until approved!

        # Approve plan -> executes & verifies!
        appr_res = await sup.approval_queue.approve(plan["approval_id"], mode=sup.current_mode)
        assert appr_res["ok"] is True
        assert ha_states["climate.ac_nguyen"]["attributes"]["temperature"] == 26.0

        # Rollback by plan_id restores 25.0°C!
        rb = await sup.planning_engine.rollback_plan(plan["plan_id"])
        assert rb["rolled_back_count"] >= 1
        assert ha_states["climate.ac_nguyen"]["attributes"]["temperature"] == 25.0

        # 3. LearningEngine anti-fluke rule:
        #    (a) 1-time override (or 3 overrides on ONLY 1 day) MUST NOT be promoted to permanent habit!
        now = time.time()
        await mem.log_user_override("climate.ac_nguyen", "27.0°C", "25.0°C", "1 lần nóng", ts=now - 60)
        promoted_fluke = await sup.learning_engine.distill_multi_day_habits(now_ts=now)
        assert promoted_fluke == []

        await mem.log_user_override("climate.ac_nguyen", "27.0°C", "25.0°C", "cùng ngày", ts=now - 120)
        await mem.log_user_override("climate.ac_nguyen", "27.0°C", "25.0°C", "cùng ngày", ts=now - 180)
        promoted_same_day = await sup.learning_engine.distill_multi_day_habits(now_ts=now)
        assert promoted_same_day == []

        #    (b) >= 3 occurrences across >= 2 distinct calendar days -> PROMOTED to semantic & procedural memory!
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "tối hôm kia", ts=now - (2 * 86400.0))
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "tối hôm qua", ts=now - (1 * 86400.0))
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "tối nay", ts=now - 30)
        promoted_real = await sup.learning_engine.distill_multi_day_habits(now_ts=now)
        assert len(promoted_real) == 1
        assert promoted_real[0]["preferred_state"] == "27.0°C"
        assert promoted_real[0]["distinct_days"] >= 2

        # 4. LearningEngine tracks approval acceptance & suppresses repeatedly rejected suggestions (3x rejected)
        for _ in range(3):
            it = await sup.approval_queue.enqueue(
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="ai_proactive")],
                command_origin="ai_proactive",
                risk_tier="SAFE_AUTO",
                summary="Đề xuất tắt đèn phòng khách",
            )
            await sup.approval_queue.reject(it["id"], reason="Đang đọc sách")
        assert await sup.learning_engine.is_suggestion_suppressed("light.turn_off", "light.pk") is True

        # 5. EventEngine drops unavailable/unknown noise while preserving real electrical danger & AC setpoint changes!
        ev_eng = EventEngine()
        ev_off = await ev_eng.process_raw_event(
            {
                "event_type": "state_changed",
                "data": {
                    "entity_id": "sensor.inverter_pv_total_power",
                    "old_state": {"state": "1200", "attributes": {}},
                    "new_state": {"state": "unavailable", "attributes": {"friendly_name": "PV"}},
                },
            }
        )
        assert ev_off is None
        ev_shed = await ev_eng.process_raw_event(
            {
                "event_type": "state_changed",
                "data": {
                    "entity_id": "input_boolean.offgrid_load_shed",
                    "old_state": {"state": "off", "attributes": {}},
                    "new_state": {"state": "on", "attributes": {"friendly_name": "Cắt tải mất điện lưới"}},
                },
            }
        )
        assert ev_shed is not None and ev_shed.severity == "critical"
        ev_sp = await ev_eng.process_raw_event(
            {
                "event_type": "state_changed",
                "data": {
                    "entity_id": "climate.ac_nguyen",
                    "old_state": {"state": "cool", "attributes": {"temperature": 26}},
                    "new_state": {"state": "cool", "attributes": {"temperature": 27}},
                },
            }
        )
        assert ev_sp is not None and ev_sp.severity == "normal" and len(ev_eng.get_recent_events()) >= 1
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
