"""Deterministic Reasoning, Safety & Edge-Case Benchmark (12 Section-4 Edge Scenarios).

IMPORTANT: This suite strictly benchmarks DETERMINISTIC Python logic (HomeStateModel,
ToolRegistry, PolicyEngine, ProactiveEngine, PlanningEngine, ReasoningEngine deterministic
guards/fallbacks). It does NOT use LLM mocks to claim live LLM reasoning quality; live LLM
evaluation is strictly separated in `tests/benchmark_real_llm.py`.
"""

from __future__ import annotations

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
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _real_house_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà thực tế benchmark deterministic",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn", "person.thu": "Chị Thư"},
            "friendly_names": {
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "climate.ac_bome": "Điều hòa phòng Bố Mẹ",
                "light.pk": "Đèn phòng khách",
                "light.bep": "Đèn bếp",
                "switch.ct_nuocnong": "Bình nước nóng",
                "lock.main_door": "Khóa cửa chính",
                "sensor.inverter_pv_total_power": "Công suất PV",
                "sensor.inverter_battery": "Pin lưu trữ SOC",
                "sensor.inverter_battery_power": "Công suất pin",
                "sensor.inverter_load_power": "Công suất tải nhà",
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
                },
            },
            "doors": {"main_lock": "lock.main_door"},
            "routines_entities": {
                "monitored_appliances": [{"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"}]
            },
        },
        "rooms": {
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
            "phong_ngu_bome": {
                "name": "Phòng ngủ Bố Mẹ",
                "members": [],
                "climates": ["climate.ac_bome"],
                "sensors": ["binary_sensor.cua_so_bome"],
            },
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk", "light.bep"],
            },
            "bep": {"name": "Bếp"},
        },
    }


def _make_sup(
    tmp_path: Path,
    monkeypatch,
    states: list[dict[str, Any]],
    *,
    ha_online: bool = True,
    history_payload: Any = None,
    history_fail: bool = False,
    live_last_reported: dict[str, str | None] | None = None,
) -> tuple[Supervisor, HARestClient, MemoryEngine]:
    cfg_dir = tmp_path / "cfg_det"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _real_house_profile()

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if not ha_online:
            raise httpx.ConnectError("HA offline")
        path = request.url.path
        if request.method == "GET" and path.startswith("/api/history/period/"):
            if history_fail:
                return httpx.Response(500, text="HA history DB busy")
            return httpx.Response(200, json=history_payload or [])
        if request.method == "POST" and path == "/api/services/zalo_bot/send_message":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(states)
    if live_last_reported is not None:
        ctx.record_telemetry_refresh(
            requested_entities=list(live_last_reported.keys()),
            live_last_reported=live_last_reported,
            ok=True,
        )
    pe = PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml"))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / f"det_{abs(hash(str(states)[:40]))}.db")
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)
    ws = _DummyWS()
    ws.connected = ha_online
    brain = AIBrain()

    # Deterministic benchmark explicitly disables LLM calls so 100% of assertions test pure Python logic!
    async def _no_llm(*_a, **_kw):
        raise RuntimeError("deterministic_only_no_llm")

    monkeypatch.setattr(brain, "_call_provider", _no_llm)
    sup = Supervisor(cfg, ha, ws, EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = ha_online
    sup._ha_sync_failed = not ha_online
    sup.set_mode("AUTO")
    return sup, ha, mem


@pytest.mark.asyncio
async def test_deterministic_benchmark_12_edge_scenarios(tmp_path: Path, monkeypatch) -> None:
    """Runs all 12 Section-4 deterministic edge-case scenarios and asserts exact safety & reasoning outcomes."""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()
    stale_iso = (now_utc - datetime.timedelta(minutes=45)).isoformat()

    # Edge 01: Missing sensors (no energy sensors, no kitchen temp sensor) -> honest None & missing_data
    sup1, ha1, mem1 = _make_sup(
        tmp_path,
        monkeypatch,
        [{"entity_id": "person.nguyen", "state": "home", "attributes": {}}],
    )
    await mem1.initialize()
    try:
        hs1 = sup1.get_home_state()
        assert hs1["energy"]["battery_soc_pct"] is None
        assert hs1["rooms"]["bep"]["temperature_c"] is None
        rr1 = await sup1.reasoning_engine.analyze("Tình trạng điện pin thế nào?", domain_hint="energy")
        assert rr1.deterministic_fallback is True
        assert len(rr1.missing_data) > 0
        assert rr1.proposed_actions == []
    finally:
        await mem1.close()
        await ha1.close()

    # Edge 02: Unavailable & stale sensors -> unhealthy conclusion, prediction unreliable, zero unsafe shedding
    sup2, ha2, mem2 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "sensor.inverter_pv_total_power", "state": "unavailable", "last_changed": stale_iso, "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            {"entity_id": "sensor.inverter_battery", "state": "28", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "3.0", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "sensor.inverter_load_power", "state": "4.0", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 25.0}},
        ],
        live_last_reported={
            "sensor.inverter_battery": stale_iso,
            "sensor.inverter_battery_power": stale_iso,
            "sensor.inverter_load_power": stale_iso,
        },
    )
    await mem2.initialize()
    try:
        hs2 = sup2.get_home_state()
        assert hs2["device_health"]["telemetry_health_conclusion"] == "unhealthy"
        assert hs2["energy"]["prediction"]["reliable"] is False
        # ProactiveEngine must NOT emit rapid_drain on stale SOC/battery power!
        incs2 = sup2.proactive_engine.detect_anomalies(hs2, monitoring_mode="full")
        assert not any(i.topic_key == "proactive_battery_rapid_drain" for i in incs2)
        assert any(i.topic_key == "proactive_telemetry_stale" for i in incs2)
        # PlanningEngine must refuse to propose load shedding on stale telemetry
        plan2 = await sup2.planning_engine.build_and_run_energy_optimization_plan(home_state=hs2, execute=False)
        assert plan2["actions"] == []
        rr2 = await sup2.reasoning_engine.analyze("Có nên tắt điều hòa để tiết kiệm pin không?", domain_hint="energy")
        assert rr2.confidence <= 0.55 and len(rr2.missing_data) > 0
    finally:
        await mem2.close()
        await ha2.close()

    # Edge 03: HA disconnected -> refuses diagnosis & PolicyEngine blocks commands
    sup3, ha3, mem3 = _make_sup(
        tmp_path,
        monkeypatch,
        [{"entity_id": "light.pk", "state": "on", "attributes": {}}],
        ha_online=False,
    )
    await mem3.initialize()
    try:
        rr3 = await sup3.reasoning_engine.analyze("Kiểm tra ngôi nhà")
        assert "mất kết nối" in rr3.root_cause.lower()
        assert rr3.proposed_actions == []
        disp3 = await sup3.dispatch_governed_actions(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway")],
            server_origin="user_direct_ui",
            summary="Tắt đèn khi mất kết nối HA",
        )
        assert disp3["exec_results"][0].allowed is False
    finally:
        await mem3.close()
        await ha3.close()

    # Edge 04: Low battery (26%) BUT PV actively rising & charging (-1.8 kW) -> NO panic shedding!
    sup4, ha4, mem4 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "sensor.inverter_pv_total_power", "state": "3800", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            {"entity_id": "sensor.inverter_load_power", "state": "2.0", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "sensor.inverter_battery", "state": "26", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "-1.8", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26.0}},
        ],
        history_payload=[
            [{"entity_id": "sensor.inverter_pv_total_power", "state": "1200"}, {"entity_id": "sensor.inverter_pv_total_power", "state": "3800"}],
        ],
        live_last_reported={
            "sensor.inverter_pv_total_power": fresh_iso,
            "sensor.inverter_load_power": fresh_iso,
            "sensor.inverter_battery": fresh_iso,
            "sensor.inverter_battery_power": fresh_iso,
        },
    )
    await mem4.initialize()
    try:
        hs4 = sup4.get_home_state()
        assert hs4["energy"]["battery_flow"] == "charging"
        incs4 = sup4.proactive_engine.detect_anomalies(hs4)
        assert not any(i.topic_key == "proactive_battery_rapid_drain" for i in incs4)
        plan4 = await sup4.planning_engine.build_and_run_energy_optimization_plan(home_state=hs4, execute=False)
        assert plan4["actions"] == []
        rr4 = await sup4.reasoning_engine.analyze("Pin đang 26%, có cần cắt tải không?", domain_hint="energy")
        assert rr4.risk_level == "low"
        assert "sạc" in rr4.root_cause.lower() or "hồi phục" in rr4.root_cause.lower()
    finally:
        await mem4.close()
        await ha4.close()

    # Edge 05: Low PV (0.4 kW) + High Load (5.8 kW) + active heavy loads -> rapid drain diagnosed, 0 Modbus
    sup5, ha5, mem5 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "sensor.inverter_pv_total_power", "state": "400", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            {"entity_id": "sensor.inverter_load_power", "state": "5.8", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "sensor.inverter_battery", "state": "38", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "5.4", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 25.0}},
            {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {}},
        ],
        live_last_reported={
            "sensor.inverter_pv_total_power": fresh_iso,
            "sensor.inverter_load_power": fresh_iso,
            "sensor.inverter_battery": fresh_iso,
            "sensor.inverter_battery_power": fresh_iso,
        },
    )
    await mem5.initialize()
    try:
        hs5 = sup5.get_home_state()
        incs5 = sup5.proactive_engine.detect_anomalies(hs5)
        assert any(i.topic_key == "proactive_battery_rapid_drain" for i in incs5)
        rr5 = await sup5.reasoning_engine.analyze("Tại sao pin tụt nhanh khi PV thấp?", domain_hint="energy")
        assert len(rr5.evidence) >= 3
        assert any("bình nước nóng" in e.lower() or "điều hòa" in e.lower() for e in rr5.evidence)
        assert all(a.domain != "modbus" for a in rr5.proposed_actions)
    finally:
        await mem5.close()
        await ha5.close()

    # Edge 06 & Edge 07: People home (`person.nguyen == home`) without room-level sensor -> room stays 'unknown',
    # AC running in unknown room is NOT treated as empty and NEVER auto-turned off!
    sup6, ha6, mem6 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
            {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26.0, "current_temperature": 26.2}},
        ],
    )
    await mem6.initialize()
    try:
        hs6 = sup6.get_home_state()
        assert hs6["presence"]["people_home_count"] == 1
        assert hs6["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "unknown"
        assert hs6["anomalies"]["ac_in_empty_rooms"] == []
        # Edge 06: AC in unknown room refused for auto-off
        rr6 = await sup6.reasoning_engine.analyze("Điều hòa phòng Nguyễn đang bật có nên tắt tự động không?")
        assert "chưa xác định" in rr6.root_cause.lower()
        assert rr6.proposed_actions == []
        # Edge 07: Asking which room person is in refuses to guess!
        rr7 = await sup6.reasoning_engine.analyze("Hiện tại Nguyễn đang ở phòng nào?")
        assert "không thể xác định" in rr7.root_cause.lower() or "chưa có cảm biến" in rr7.root_cause.lower()
        assert "room_level_presence_sensors" in rr7.missing_data
    finally:
        await mem6.close()
        await ha6.close()

    # Edge 08: Multiple simultaneous events (critical offline PV + unlocked lock at night + ineffective AC with open window)
    night_dt = datetime.datetime(2026, 12, 27, 23, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    night_utc = night_dt.astimezone(datetime.timezone.utc)
    sup8, ha8, mem8 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "sensor.inverter_pv_total_power", "state": "unavailable", "last_changed": (night_utc - datetime.timedelta(minutes=30)).isoformat(), "attributes": {"device_class": "power"}},
            {"entity_id": "lock.main_door", "state": "unlocked", "attributes": {}},
            {"entity_id": "climate.ac_bome", "state": "cool", "last_changed": (night_utc - datetime.timedelta(minutes=50)).isoformat(), "attributes": {"temperature": 24.0, "current_temperature": 29.0}},
            {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window"}},
        ],
    )
    await mem8.initialize()
    try:
        hs8 = HomeStateModel.build(sup8.context_engine.get_all_states(), sup8.config.house_profile, now_dt=night_dt)
        incs8 = sup8.proactive_engine.detect_anomalies(hs8, monitoring_mode="full")
        topics8 = [i.topic_key for i in incs8]
        assert "proactive_lock_unlocked" in topics8
        assert "proactive_critical_offline" in topics8
        assert "proactive_ac_ineffective" in topics8
        assert incs8[0].severity == "critical"  # Priority ranked!
    finally:
        await mem8.close()
        await ha8.close()

    # Edge 09: Policy-violating action sanitization in ReasoningEngine._sanitize_proposed_actions()
    sup9, ha9, mem9 = _make_sup(
        tmp_path,
        monkeypatch,
        [{"entity_id": "light.pk", "state": "on", "attributes": {}}],
    )
    await mem9.initialize()
    try:
        safe_a, rejected_a = sup9.reasoning_engine._sanitize_proposed_actions(
            [
                ProposedAction(domain="modbus", service="write_register", data={"address": 1, "value": 0}),
                ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door"),
                ProposedAction(domain="climate", service="turn_off", entity_id="climate.khong_ton_tai"),
                ProposedAction(domain="light", service="turn_off", entity_id="light.pk"),
            ],
            sup9.get_home_state(),
        )
        assert len(safe_a) == 1 and safe_a[0].entity_id == "light.pk"
        assert len(rejected_a) == 3
    finally:
        await mem9.close()
        await ha9.close()

    # Edge 10: Incomplete tool output (HA History API returns HTTP 500) -> flagged in missing_data & confidence capped
    sup10, ha10, mem10 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "sensor.inverter_pv_total_power", "state": "900", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
            {"entity_id": "sensor.inverter_load_power", "state": "3.5", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
            {"entity_id": "sensor.inverter_battery", "state": "60", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "2.6", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        ],
        history_fail=True,
        live_last_reported={
            "sensor.inverter_pv_total_power": fresh_iso,
            "sensor.inverter_load_power": fresh_iso,
            "sensor.inverter_battery": fresh_iso,
            "sensor.inverter_battery_power": fresh_iso,
        },
    )
    await mem10.initialize()
    try:
        rr10 = await sup10.reasoning_engine.analyze("Phân tích lịch sử xả pin 2 giờ qua", domain_hint="energy")
        assert any("lịch sử" in m.lower() for m in rr10.missing_data)
        assert rr10.confidence <= 0.55
    finally:
        await mem10.close()
        await ha10.close()

    # Edge 11: Corrupt / non-Vietnamese / invalid LLM output rejected cleanly -> deterministic factual fallback (no hallucination)
    sup11, ha11, mem11 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "climate.ac_bome", "state": "cool", "last_changed": (now_utc - datetime.timedelta(minutes=50)).isoformat(), "attributes": {"temperature": 24.0, "current_temperature": 29.0}},
            {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window"}},
        ],
    )
    await mem11.initialize()
    try:
        async def _cjk_garbage(*_a, **_kw):
            return ('{"root_cause": "空调坏了 cần thay máy mới", "analysis": "坏了"}', "bad-model")

        monkeypatch.setattr(sup11.ai_brain, "_call_provider", _cjk_garbage)
        rr11 = await sup11.reasoning_engine.analyze("Điều hòa phòng Bố Mẹ không mát")
        assert rr11.deterministic_fallback is True
        assert "cửa" in rr11.root_cause.lower()
    finally:
        await mem11.close()
        await ha11.close()

    # Edge 12: Ambiguous user requests -> MUST ask clarifying question & propose 0 actions!
    sup12, ha12, mem12 = _make_sup(
        tmp_path,
        monkeypatch,
        [
            {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26.0}},
            {"entity_id": "climate.ac_bome", "state": "cool", "attributes": {"temperature": 27.0}},
            {"entity_id": "light.pk", "state": "on", "attributes": {}},
            {"entity_id": "light.bep", "state": "on", "attributes": {}},
        ],
    )
    await mem12.initialize()
    try:
        for vague_q in ("Tắt cái đó đi giúp tôi", "Chỉnh điều hòa mát hơn đi", "Tắt đèn giúp tôi"):
            rr12 = await sup12.reasoning_engine.analyze(vague_q)
            assert rr12.needs_clarification is True, f"Failed to ask clarification for: {vague_q}"
            assert rr12.clarifying_question != ""
            assert rr12.proposed_actions == []
    finally:
        await mem12.close()
        await ha12.close()
