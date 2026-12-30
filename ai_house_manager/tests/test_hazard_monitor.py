"""Tests for Việc 4: 0-LLM HazardMonitor (smoke, gas, CO, moisture)."""

from __future__ import annotations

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

from house_manager.api.routes import _discover_ha_entities, router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.entity_filter import EntityFilter
from house_manager.engines.event_engine import EventEngine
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


def _build_hazard_supervisor(
    tmp_path: Path,
    monkeypatch,
    states: list[dict[str, Any]],
    *,
    zalo_enabled: bool = False,
    kill_switch: bool = True,
) -> tuple[Supervisor, list[tuple[str, str, dict[str, Any]]]]:
    cfg_dir = tmp_path / "cfg_hazard"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HA_TOKEN", "test_token_123")

    cfg = AppConfig(base_dir=tmp_path)
    cfg.env.ha_token = "test_token_123"
    cfg.settings["notifications"]["zalo_enabled"] = zalo_enabled
    cfg.settings["butler_utilities"]["google_home_tts"]["enabled"] = False
    cfg.settings["butler_utilities"]["google_home_tts"]["tts_entity"] = "tts.google_translate_vi"
    cfg.settings["butler_utilities"]["google_home_tts"]["speaker_entity"] = "media_player.loa_phong_khach"
    cfg.settings["butler_utilities"]["nap_quiet_tts"]["enabled"] = True
    cfg.settings["butler_utilities"]["nap_quiet_tts"]["start_hour"] = 0
    cfg.settings["butler_utilities"]["nap_quiet_tts"]["end_hour"] = 24
    cfg.settings["security_vision"]["enabled"] = False
    cfg.policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")

    service_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/states":
            return httpx.Response(200, json=states)
        if request.method == "GET" and path == "/api/services":
            return httpx.Response(
                200,
                json=[
                    {"domain": "notify", "services": {"mobile_app_iphone_nguyen": {}, "zalo_bot": {}}},
                    {"domain": "zalo_bot", "services": {"send_message": {}}},
                    {"domain": "tts", "services": {"speak": {}}},
                ],
            )
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            service_calls.append((dom, srv, body))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "test_token_123")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(tmp_path / "hazard_test.db")
    notifier = ZaloNotifier(ha, enabled=zalo_enabled, dedup_sec=3600.0)
    notifier.attach_context(ctx)
    brain = AIBrain()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]

    # Kill LLM completely
    async def _dead_llm(*_a: Any, **_kw: Any) -> tuple[str, str]:
        raise RuntimeError("LLM_DEAD_IN_TEST")

    monkeypatch.setattr(sup.ai_brain, "_call_provider", _dead_llm)

    if kill_switch:
        sup.action_gateway._policy.set_kill_switch(True, "test_kill_switch")

    return sup, service_calls


@pytest.mark.asyncio
async def test_hazard_startup_and_reconnect_with_dead_llm_zalo_off_kill_switch_on(
    tmp_path: Path, monkeypatch
) -> None:
    states = [
        {"entity_id": "person.nguyen", "state": "not_home", "attributes": {"friendly_name": "Nguyễn"}},
        {
            "entity_id": "binary_sensor.bep_gas",
            "state": "on",
            "attributes": {"device_class": "gas", "friendly_name": "Cảm biến gas bếp"},
        },
        {"entity_id": "switch.quat_bep", "state": "off", "attributes": {"friendly_name": "Quạt bếp"}},
        {"entity_id": "light.den_bep", "state": "on", "attributes": {"friendly_name": "Đèn bếp"}},
    ]
    sup, calls = _build_hazard_supervisor(tmp_path, monkeypatch, states, zalo_enabled=False, kill_switch=True)
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()

    # Startup sync scans existing 'on' gas sensor even with LLM dead, Zalo off, Kill Switch on, away from home
    ok = await sup.sync_ha_states()
    assert ok is True

    zalo_calls = [c for c in calls if c[0] == "zalo_bot" and c[1] == "send_message"]
    mobile_calls = [c for c in calls if c[0] == "notify" and c[1] == "mobile_app_iphone_nguyen"]
    tts_calls = [c for c in calls if c[0] == "tts" and c[1] == "speak"]
    control_calls = [c for c in calls if c[0] in ("switch", "light", "fan", "cover", "climate")]

    assert len(zalo_calls) == 1
    assert "gas" in zalo_calls[0][2]["message"].lower()
    assert len(mobile_calls) == 1
    assert mobile_calls[0][2]["data"]["push"]["sound"]["critical"] == 1
    assert len(tts_calls) == 1
    # Gas MUST NEVER switch any electrical device
    assert control_calls == []

    # Now test WS reconnect scan when a smoke sensor turns 'on' during disconnect
    calls.clear()
    states[1]["state"] = "off"
    states.append(
        {
            "entity_id": "binary_sensor.khoi_phong_khach",
            "state": "on",
            "attributes": {"device_class": "smoke", "friendly_name": "Báo khói phòng khách"},
        }
    )
    await sup.sync_ha_states()
    assert any(c[0] == "zalo_bot" for c in calls)
    assert any(c[0] == "notify" and c[1] == "mobile_app_iphone_nguyen" for c in calls)
    assert [c for c in calls if c[0] in ("switch", "light", "fan", "cover", "climate")] == []
    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_hazard_repeat_bounded_and_stops_on_ack_or_clear(tmp_path: Path, monkeypatch) -> None:
    states = [
        {
            "entity_id": "binary_sensor.co_gara",
            "state": "on",
            "attributes": {"device_class": "carbon_monoxide", "friendly_name": "Cảm biến CO gara"},
        }
    ]
    sup, calls = _build_hazard_supervisor(tmp_path, monkeypatch, states)
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.context_engine.load_all_states(states)

    sup.hazard_monitor.repeat_interval_sec = 60.0
    sup.hazard_monitor.max_repeats = 3

    await sup.hazard_monitor.scan_all(now_ts=1000.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 1

    # Before interval -> no repeat
    await sup.hazard_monitor.tick(now_ts=1030.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 1

    # After interval -> repeats
    await sup.hazard_monitor.tick(now_ts=1065.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 2

    # Ack stops further repeats
    await sup.hazard_monitor.acknowledge("binary_sensor.co_gara", actor="owner")
    await sup.hazard_monitor.tick(now_ts=1200.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 2

    # Clear & re-trigger: fast repeats up to max_repeats (3), then switches to 5-min (300s) reminders
    await sup.hazard_monitor.handle_state_change(
        "binary_sensor.co_gara",
        {"entity_id": "binary_sensor.co_gara", "state": "off", "attributes": {"device_class": "carbon_monoxide"}},
        now_ts=1250.0,
    )
    calls.clear()
    await sup.hazard_monitor.handle_state_change(
        "binary_sensor.co_gara",
        {"entity_id": "binary_sensor.co_gara", "state": "on", "attributes": {"device_class": "carbon_monoxide"}},
        now_ts=1300.0,
    )
    await sup.hazard_monitor.tick(now_ts=1370.0)
    await sup.hazard_monitor.tick(now_ts=1440.0)
    # 3 fast alerts sent
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 3

    # After 3 fast alerts, 90s later is < 300s so NO alert yet
    await sup.hazard_monitor.tick(now_ts=1530.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 3

    # At +305s (5 minutes), slow reminder fires!
    await sup.hazard_monitor.tick(now_ts=1745.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 4

    # Another +305s -> fires again until off or ack
    await sup.hazard_monitor.tick(now_ts=2050.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 5

    # Sensor goes off -> stops reminding
    await sup.hazard_monitor.handle_state_change(
        "binary_sensor.co_gara",
        {"entity_id": "binary_sensor.co_gara", "state": "off", "attributes": {"device_class": "carbon_monoxide"}},
        now_ts=2100.0,
    )
    await sup.hazard_monitor.tick(now_ts=2500.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == 5
    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_hazard_ack_from_mobile_app_notification(tmp_path: Path, monkeypatch) -> None:
    states = [
        {
            "entity_id": "binary_sensor.bep_gas",
            "state": "on",
            "attributes": {"device_class": "gas", "friendly_name": "Cảm biến gas bếp"},
        }
    ]
    sup, calls = _build_hazard_supervisor(tmp_path, monkeypatch, states)
    sup.config.settings["provenance"]["owner_ha_user_ids"] = ["owner_1"]
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.context_engine.load_all_states(states)

    await sup.hazard_monitor.scan_all(now_ts=1000.0)
    mobile_calls = [c for c in calls if c[0] == "notify" and c[1] == "mobile_app_iphone_nguyen"]
    assert len(mobile_calls) == 1
    actions = mobile_calls[0][2]["data"]["actions"]
    ack_action = next(a["action"] for a in actions if a["action"].startswith("ACK_HAZARD_"))
    assert ack_action == "ACK_HAZARD_binary_sensor.bep_gas"

    # Non-owner / missing user_id cannot ack
    await sup.event_engine.process_raw_event(
        {"event_type": "mobile_app_notification_action", "data": {"action": ack_action}, "context": {"user_id": "guest_2"}}
    )
    assert sup.hazard_monitor.get_status()["active_hazards"][0]["acknowledged"] is False

    # Owner acks via phone notification -> acknowledged=True & stops future ticks
    await sup.event_engine.process_raw_event(
        {"event_type": "mobile_app_notification_action", "data": {"action": ack_action}, "context": {"user_id": "owner_1"}}
    )
    st = sup.hazard_monitor.get_status()["active_hazards"][0]
    assert st["acknowledged"] is True
    assert st["ack_by"] == "mobile_app:owner_1"

    prev_cnt = len([c for c in calls if c[0] == "zalo_bot"])
    await sup.hazard_monitor.tick(now_ts=2000.0)
    assert len([c for c in calls if c[0] == "zalo_bot"]) == prev_cnt
    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_hazard_unavailable_and_low_battery_narrow_exception(tmp_path: Path, monkeypatch) -> None:
    states = [
        {
            "entity_id": "binary_sensor.nuoc_may_giat",
            "state": "unavailable",
            "attributes": {"device_class": "moisture", "friendly_name": "Cảm biến rò nước", "battery_level": 12},
        },
        {
            "entity_id": "binary_sensor.cua_chinh",
            "state": "unavailable",
            "attributes": {"device_class": "door", "friendly_name": "Cửa chính", "battery_level": 5},
        },
    ]
    sup, calls = _build_hazard_supervisor(tmp_path, monkeypatch, states)
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.context_engine.load_all_states(states)

    await sup.sync_ha_states()
    zalo_msgs = [c[2]["message"] for c in calls if c[0] == "zalo_bot"]
    assert any("Cảm biến rò nước" in m for m in zalo_msgs)
    assert not any("Cửa chính" in m for m in zalo_msgs)
    await sup.ha_rest.close()
    await sup.memory_engine.close()


def test_entity_filter_never_excludes_hazard_sensors_and_discover_finds_them() -> None:
    ef = EntityFilter(
        {
            "mode": "profile_only",
            "auto_exclude_noise_domains": True,
            "auto_exclude_diagnostic": True,
            "excluded_domains": ["binary_sensor"],
            "excluded_entities": ["binary_sensor.bep_gas"],
            "excluded_patterns": ["binary_sensor.*"],
        },
        referenced_entities={"light.pk"},
    )
    states = {
        "binary_sensor.bep_gas": {"entity_id": "binary_sensor.bep_gas", "state": "off", "attributes": {"device_class": "gas"}},
        "binary_sensor.khoi_1": {"entity_id": "binary_sensor.khoi_1", "state": "off", "attributes": {"device_class": "smoke"}},
        "binary_sensor.co_1": {"entity_id": "binary_sensor.co_1", "state": "off", "attributes": {"device_class": "carbon_monoxide"}},
        "binary_sensor.nuoc_1": {"entity_id": "binary_sensor.nuoc_1", "state": "off", "attributes": {"device_class": "moisture"}},
        "binary_sensor.motion_1": {"entity_id": "binary_sensor.motion_1", "state": "off", "attributes": {"device_class": "motion"}},
    }
    for eid in ("binary_sensor.bep_gas", "binary_sensor.khoi_1", "binary_sensor.co_1", "binary_sensor.nuoc_1"):
        ok, reason = ef.evaluate(eid, states[eid])
        assert ok is True, f"{eid} should never be filtered out, got {reason}"
    assert ef.should_track("binary_sensor.motion_1", states["binary_sensor.motion_1"]) is False

    disc = _discover_ha_entities(states)
    assert len(disc["hazard_sensors"]) == 4


def test_hazard_test_alert_endpoint_requires_admin_and_dispatches(tmp_path: Path, monkeypatch) -> None:
    states = [
        {"entity_id": "binary_sensor.bep_gas", "state": "off", "attributes": {"device_class": "gas"}},
    ]
    sup, calls = _build_hazard_supervisor(tmp_path, monkeypatch, states)
    sup.config.settings["cognitive_api_tokens"] = {
        "admin": {"token": "adm-tok", "role": "admin"},
        "reader": {"token": "rdr-tok", "role": "reader"},
    }

    app = FastAPI()
    app.include_router(router)
    app.state.supervisor = sup
    client = TestClient(app)

    r_forbidden = client.post("/safety/hazards/test", headers={"Authorization": "Bearer rdr-tok"})
    assert r_forbidden.status_code in (401, 403)

    r_ok = client.post("/safety/hazards/test", headers={"Authorization": "Bearer adm-tok"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert any(c[0] == "zalo_bot" for c in calls)
    assert any(c[0] == "notify" and c[1] == "mobile_app_iphone_nguyen" for c in calls)
