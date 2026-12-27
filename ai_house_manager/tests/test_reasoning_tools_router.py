"""Tests for Stage 3 – Commit 3/4: HARestClient.get_history, ToolRegistry, ModelRouter, ReasoningEngine, and Chat pacing."""

from __future__ import annotations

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
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


@pytest.mark.asyncio
async def test_ha_rest_get_history_tool_registry_model_router_reasoning_and_chat_pacing(
    tmp_path: Path, monkeypatch
) -> None:
    ha_states: dict[str, dict[str, Any]] = {
        **{f"light.l{i}": {"entity_id": f"light.l{i}", "state": "on", "attributes": {"friendly_name": f"Đèn {i}"}} for i in range(1, 9)},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26, "current_temperature": 26.5}},
        "switch.ct_nuocnong": {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {"friendly_name": "Bình nước nóng"}},
        "sensor.ct_nuocnong_power": {"entity_id": "sensor.ct_nuocnong_power", "state": "2500", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "600", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "5.1", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "55", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "4.5", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
    }

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/api/history/period/"):
            return httpx.Response(
                200,
                json=[
                    [
                        {"entity_id": "sensor.inverter_battery", "state": "85", "last_changed": "2026-12-27T05:00:00+00:00"},
                        {"entity_id": "sensor.inverter_battery", "state": "70", "last_changed": "2026-12-27T06:00:00+00:00"},
                        {"entity_id": "sensor.inverter_battery", "state": "55", "last_changed": "2026-12-27T07:00:00+00:00"},
                    ],
                    [
                        {"entity_id": "sensor.inverter_pv_total_power", "state": "3500", "last_changed": "2026-12-27T05:00:00+00:00"},
                        {"entity_id": "sensor.inverter_pv_total_power", "state": "600", "last_changed": "2026-12-27T07:00:00+00:00"},
                    ],
                ],
            )
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            eid = json.loads(request.content.decode("utf-8") or "{}").get("entity_id")
            if eid in ha_states:
                ha_states[eid] = {**ha_states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))

    cfg_dir = tmp_path / "cfg_rtr"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = {
        "house": {
            "name": "Nhà mẫu",
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "pv_peak_w": 8680,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "water_heater_power": "sensor.ct_nuocnong_power",
                },
            },
            "routines_entities": {
                "monitored_appliances": [{"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"}]
            },
        },
        "rooms": {},
    }

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["global_rate_limit_per_min"] = 3
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies, rate_limit_window_sec=0.15)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(ha_states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "rtr.db")
    await mem.initialize()

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    brain = AIBrain(
        provider="ai_proxy_router",
        ai_proxy_base_url="http://proxy:1236/v1",
        ollama_base_url="http://ollama:11434",
        ollama_model="qwen2.5:7b",
    )
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    sup.set_mode("full_auto")

    try:
        # 1. ModelRouter chooses Ollama first for `fast`, and AI Proxy `auto-smart` first for `reasoning`!
        assert sup.model_router.resolve_route("fast")[0][0] == "ollama"
        assert sup.model_router.resolve_route("reasoning")[0] == ("ai_proxy_router", "auto-smart")

        # 2. ToolRegistry blocks unregistered arbitrary tool & executes governed get_energy_analysis with real History API!
        bad_tool = await sup.tool_registry.execute("ha_raw_modbus_write", {"register": 1})
        assert bad_tool["ok"] is False

        en_tool = await sup.tool_registry.execute("get_energy_analysis", {"hours_back": 2.0})
        assert en_tool["ok"] is True
        assert en_tool["data"]["history_trends"]["battery_soc"]["delta"] == -30.0
        assert len(en_tool["data"]["contributing_factors"]) >= 3

        # 3. ReasoningEngine runs bounded ReAct loop (Step 1: tool call -> Step 2: root-cause conclusion)
        call_idx = 0

        async def _fake_call_provider(provider, sys_p, usr_m):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return ('{"tool_call": {"name": "get_energy_analysis", "args": {"hours_back": 2}}}', "auto-smart")
            return (
                json.dumps(
                    {
                        "root_cause": "Pin giảm 30% trong 2 giờ do PV tụt xuống 0.6 kW trong khi tải cao 5.1 kW gồm điều hòa và bình nước nóng 2.5 kW.",
                        "analysis": "Tải vượt xa PV khiến pin phải xả 4.5 kW liên tục.",
                        "risk_level": "high",
                        "confidence": 0.92,
                        "evidence": ["SOC 85% -> 55%", "PV 0.6 kW", "Bình nước nóng 2500 W"],
                        "recommendations": ["Tắt bình nước nóng nếu đã đủ ấm hoặc nâng nhẹ điều hòa."],
                        "missing_data": [],
                        "actions": [],
                    },
                    ensure_ascii=False,
                ),
                "auto-smart",
            )

        monkeypatch.setattr(brain, "_call_provider", _fake_call_provider)
        rr = await sup.reasoning_engine.analyze("Tại sao pin giảm nhanh quá?", domain_hint="energy")
        assert rr.deterministic_fallback is False
        assert len(rr.tool_trace) == 1 and rr.tool_trace[0]["tool"] == "get_energy_analysis"
        assert rr.risk_level == "high"
        assert "0.6" in rr.root_cause and "5.1" in rr.root_cause
        assert sup.model_router.get_stats()["tiers"]["reasoning"]["calls"] == 2

        # 4. Deterministic fallback when LLM fails -> still diagnoses multi-factor drain accurately with 0 crash!
        async def _broken_provider(provider, sys_p, usr_m):
            raise RuntimeError("LLM offline")

        monkeypatch.setattr(brain, "_call_provider", _broken_provider)
        rr_fb = await sup.reasoning_engine.analyze("Tại sao pin giảm nhanh?", domain_hint="energy")
        assert rr_fb.deterministic_fallback is True
        assert len(rr_fb.evidence) >= 2 and "55" in rr_fb.root_cause

        # 5. Bulk chat "tắt hết" (>5 lights, exceeding rate_limit=3) uses execute_plan_paced and turns off ALL 8 lights!
        async def _bulk_chat(msg, hctx, history=None):
            return {
                "reply": "Dạ em đang tắt toàn bộ 8 bóng đèn ạ.",
                "actions": [
                    ProposedAction(domain="light", service="turn_off", entity_id=f"light.l{i}", manager="butler_chat")
                    for i in range(1, 9)
                ],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 10,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _bulk_chat)
        bulk_res = await sup.chat_with_butler("Tắt hết 8 đèn đi em")
        assert len(bulk_res["actions"]) == 8
        assert all(a["allowed"] and a["executed"] for a in bulk_res["actions"])
        assert all(ha_states[f"light.l{i}"]["state"] == "off" for i in range(1, 9))
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
