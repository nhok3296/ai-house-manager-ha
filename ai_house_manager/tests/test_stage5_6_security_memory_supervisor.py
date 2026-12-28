"""Stage 5-6 tests: SecurityManager, EnvironmentManager, MemoryEngine SQLite, and FastAPI /health."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from house_manager.config import load_yaml
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.main import create_app
from house_manager.managers.environment_manager import EnvironmentManager
from house_manager.managers.security_manager import SecurityManager


def test_security_manager_cannot_unlock_door() -> None:
    sm = SecurityManager()
    snapshot = {
        "security": [{"entity_id": "camera.truoc_cong", "state": "recording"}],
        "presence": [],
        "devices": {"lights": [{"entity_id": "light.den_cong", "state": "off"}]},
    }
    sliced = sm.slice_context(snapshot, [])
    assert "security" in sliced

    plan = AIBrain._parse_plan(
        "security_manager",
        '{"summary":"Mở cửa","no_action_needed":false,"actions":[{"domain":"lock","service":"unlock","entity_id":"lock.cua_chinh"}]}',
    )
    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    decisions = pe.validate_plan(plan.actions, mode="full_auto")
    assert not decisions[0].allowed


def test_environment_manager_slice() -> None:
    env_m = EnvironmentManager()
    snapshot = {
        "environment": [{"entity_id": "sensor.cb_mua_rainwater", "state": "on"}],
        "devices": {"covers": [{"entity_id": "cover.rem_phong_khach", "state": "open"}], "climates": []},
    }
    sliced = env_m.slice_context(snapshot, [])
    assert len(sliced["environment"]) == 1
    assert len(sliced["covers"]) == 1


@pytest.mark.asyncio
async def test_memory_engine_sqlite_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "test_memory.db"
    mem = MemoryEngine(db_file)
    await mem.initialize()
    try:
        await mem.log_event(
            {
                "timestamp": 1234.0,
                "entity_id": "light.test",
                "domain": "light",
                "old_state": "off",
                "new_state": "on",
                "severity": "normal",
                "category": "home",
            }
        )
        await mem.log_decision({"manager": "home_manager", "summary": "OK", "risk_level": "low", "no_action_needed": True})
        await mem.log_action(
            {
                "timestamp": 1235.0,
                "manager": "home_manager",
                "entity_id": "light.test",
                "service": "light.turn_on",
                "allowed": True,
                "executed": True,
                "verified": True,
                "policy_reason": "Hợp lệ",
                "before_state": "off",
                "after_state": "on",
                "error": None,
            }
        )
        await mem.log_anomaly("supervisor", "medium", "Test anomaly", {"code": 1})

        decisions = await mem.get_recent_decisions()
        actions = await mem.get_recent_actions()
        anomalies = await mem.get_recent_anomalies()
        assert len(decisions) == 1
        assert len(actions) == 1
        assert len(anomalies) == 1
    finally:
        await mem.close()


def test_fastapi_health_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "health_test.db"))
    app = create_app()
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert "mode" in data
        assert "ai_provider" in data
        assert "entity_count" in data


def test_real_house_protected_entities_blocked() -> None:
    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    from house_manager.engines.policy_engine import ProposedAction

    blocked_cases = [
        ProposedAction(domain="switch", service="turn_off", entity_id="switch.inverter_grid_charge"),
        ProposedAction(domain="number", service="set_value", entity_id="number.inverter_discharge_current_limit", data={"value": 5000}),
        ProposedAction(domain="switch", service="turn_off", entity_id="switch.main_door_automatic_lock"),
        ProposedAction(domain="switch", service="turn_off", entity_id="switch.camera_server_yard_review_alerts"),
        ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door"),
    ]
    for act in blocked_cases:
        dec = pe.validate_action(act, mode="full_auto")
        assert not dec.allowed, f"Should have blocked {act.full_service} on {act.entity_id}"


def test_ai_brain_splits_comma_separated_entity_ids() -> None:
    raw = '{"summary":"Test","no_action_needed":false,"actions":[{"domain":"light","service":"turn_off","entity_id":"light.a, light.b"}]}'
    plan = AIBrain._parse_plan("home_manager", raw)
    assert len(plan.actions) == 2
    assert [a.entity_id for a in plan.actions] == ["light.a", "light.b"]


@pytest.mark.asyncio
async def test_action_gateway_rollback_and_override_memory(tmp_path: Path) -> None:
    from house_manager.engines.action_gateway import ActionGateway
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import ProposedAction

    class MockHA:
        def __init__(self) -> None:
            self.state = "off"

        async def call_service(self, domain, service, service_data=None):
            self.state = "on" if service == "turn_on" else "off"
            return []

        async def get_state(self, entity_id):
            return {"entity_id": entity_id, "state": self.state, "attributes": {}}

    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states([{"entity_id": "light.den_downlight_phong_ngu_nguyen", "state": "off", "attributes": {}}])
    mem = MemoryEngine(tmp_path / "ov.db")
    await mem.initialize()
    try:
        from tests.helpers_gate import bind_test_gate, gate_execute

        gw = ActionGateway(MockHA(), pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)
        gw.attach_memory(mem)
        gate = bind_test_gate(gw)

        res = await gate_execute(
            gate,
            [ProposedAction(domain="light", service="turn_on", entity_id="light.den_downlight_phong_ngu_nguyen", manager="api_gateway")],
            mode="stage2_basic",
            server_origin="user_direct_ui",
        )
        assert res[0].verified and res[0].after_state == "on"

        rb = await gate.execute_rollback(entity_id="light.den_downlight_phong_ngu_nguyen", mode="stage2_basic")
        assert rb is not None and not isinstance(rb, list) and rb.verified and rb.after_state == "off"

        await mem.log_user_override("light.den_downlight_phong_ngu_nguyen", "on", "off", "test")
        overrides = await mem.get_recent_overrides()
        assert len(overrides) == 1
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_zalo_notifier_reports_actions_and_deduplicates() -> None:
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.notifier import ZaloNotifier

    sent_calls: list[tuple[str, str, dict]] = []

    class MockHA:
        async def call_service(self, domain, service, service_data=None):
            sent_calls.append((domain, service, service_data or {}))
            return []

    ctx = ContextEngine(
        house_profile={
            "house": {
                "friendly_names": {"light.master_bedroom_ceiling": "Đèn trần phòng ngủ chính"},
            }
        }
    )
    notifier = ZaloNotifier(MockHA(), enabled=True, dedup_sec=60.0)
    notifier.attach_context(ctx)
    ok1 = await notifier.report_action(
        {
            "allowed": True,
            "executed": True,
            "verified": True,
            "manager": "home_manager",
            "entity_id": "light.master_bedroom_ceiling",
            "service": "light.turn_off",
            "before_state": "on",
            "after_state": "off",
            "reason": "Phòng trống",
        }
    )
    assert ok1 is True
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == "zalo_bot"
    assert sent_calls[0][1] == "send_message"
    msg_text = sent_calls[0][2]["message"]
    assert "Đèn trần phòng ngủ chính" in msg_text
    assert "light.master_bedroom_ceiling" not in msg_text
    assert "home_manager" not in msg_text
    assert "turn_off" not in msg_text

    # Blocked dangerous action should also alert Zalo
    ok2 = await notifier.report_action(
        {
            "allowed": False,
            "executed": False,
            "verified": False,
            "manager": "energy_manager",
            "entity_id": None,
            "service": "modbus.write_register",
            "policy_reason": "Domain bị cấm tuyệt đối: modbus",
        }
    )
    assert ok2 is True
    assert len(sent_calls) == 2

    # Same dangerous alert immediately should be deduplicated
    ok3 = await notifier.report_action(
        {
            "allowed": False,
            "executed": False,
            "verified": False,
            "manager": "energy_manager",
            "entity_id": None,
            "service": "modbus.write_register",
            "policy_reason": "Domain bị cấm tuyệt đối: modbus",
        }
    )
    assert ok3 is False
    assert len(sent_calls) == 2


@pytest.mark.asyncio
async def test_smart_climate_policy_and_setpoint_verification() -> None:
    from house_manager.engines.action_gateway import ActionGateway
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import ProposedAction

    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    settings = load_yaml(Path(__file__).resolve().parents[1] / "config" / "settings.yaml")
    assert settings["notifications"]["notify_on_startup"] is False

    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {
                "entity_id": "climate.gssmartac_cdb4",
                "state": "cool",
                "attributes": {
                    "friendly_name": "Điều hòa phòng ngủ chính",
                    "current_temperature": 26.5,
                    "temperature": 27.0,
                    "target_temp_step": 0.5,
                },
            }
        ]
    )
    snap = ctx.build_snapshot()

    # 1. Jump > 1.5°C (27.0 -> 29.0) must be blocked
    d_jump = pe.validate_action(
        ProposedAction(
            domain="climate",
            service="set_temperature",
            entity_id="climate.gssmartac_cdb4",
            data={"temperature": 29.0},
        ),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not d_jump.allowed

    # 2. Protected user override must block AI temperature change
    snap_ov = dict(snap)
    snap_ov["climate_user_override_protected"] = ["climate.gssmartac_cdb4"]
    d_ov = pe.validate_action(
        ProposedAction(
            domain="climate",
            service="set_temperature",
            entity_id="climate.gssmartac_cdb4",
            data={"temperature": 27.5},
        ),
        mode="full_auto",
        context_snapshot=snap_ov,
    )
    assert not d_ov.allowed

    # 3. Smooth +0.5°C (27.0 -> 27.5) allowed and verified via attributes.temperature
    class MockACHA:
        def __init__(self) -> None:
            self.temp = 27.0

        async def call_service(self, domain, service, service_data=None):
            if service == "set_temperature" and service_data:
                self.temp = float(service_data["temperature"])
            return []

        async def get_state(self, entity_id):
            return {
                "entity_id": entity_id,
                "state": "cool",
                "attributes": {"temperature": self.temp, "current_temperature": 26.5},
            }

    from tests.helpers_gate import bind_test_gate, gate_execute

    gw = ActionGateway(MockACHA(), pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)
    gate = bind_test_gate(gw)
    res = await gate_execute(
        gate,
        [
            ProposedAction(
                domain="climate",
                service="set_temperature",
                entity_id="climate.gssmartac_cdb4",
                data={"temperature": 27.5},
                reason="Phòng đã mát ban đêm, tăng nhẹ +0.5°C",
                manager="api_gateway",
            )
        ],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert res[0].allowed and res[0].executed and res[0].verified
    assert res[0].before_state == "27.0°C"
    assert res[0].after_state == "27.5°C"

    # 4. AC that is OFF must NEVER allow set_temperature; fan that is OFF must NEVER allow set_percentage
    ctx_off = ContextEngine()
    ctx_off.load_all_states(
        [
            {
                "entity_id": "climate.gssmartac_ce8c",
                "state": "off",
                "attributes": {"current_temperature": 25.5, "temperature": 28.0, "target_temp_step": 1.0},
            },
            {
                "entity_id": "fan.phongduphong_fan",
                "state": "off",
                "attributes": {"percentage": 0.0, "percentage_step": 16.6667},
            },
        ]
    )
    snap_off = ctx_off.build_snapshot()
    d_ac_off = pe.validate_action(
        ProposedAction(domain="climate", service="set_temperature", entity_id="climate.gssmartac_ce8c", data={"temperature": 28.5}),
        mode="full_auto",
        context_snapshot=snap_off,
    )
    assert not d_ac_off.allowed
    assert "đang tắt" in d_ac_off.reason

    d_fan_off = pe.validate_action(
        ProposedAction(domain="fan", service="set_percentage", entity_id="fan.phongduphong_fan", data={"percentage": 50}),
        mode="full_auto",
        context_snapshot=snap_off,
    )
    assert not d_fan_off.allowed
    assert "đang tắt" in d_fan_off.reason


@pytest.mark.asyncio
async def test_smart_fan_small_vs_large_profile_policy_and_verification() -> None:
    from house_manager.engines.action_gateway import ActionGateway
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import ProposedAction

    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    profile = {
        "house": {"name": "Test Home"},
        "rooms": {},
        "fan_profiles": {
            "fan.guest_room_fan": {
                "size": "small",
                "max_levels": 6,
                "linked_climate": "climate.guest_ac",
            },
            "fan.master_room_fan": {
                "size": "large",
                "max_levels": 6,
                "linked_climate": "climate.master_ac",
            },
        },
    }

    ctx = ContextEngine(house_profile=profile)
    ctx.load_all_states(
        [
            {
                "entity_id": "fan.guest_room_fan",
                "state": "on",
                "attributes": {
                    "friendly_name": "Quạt phòng Dự Phòng",
                    "percentage": 33.0,
                    "percentage_step": 16.666666666666668,
                },
            },
            {
                "entity_id": "fan.master_room_fan",
                "state": "on",
                "attributes": {
                    "friendly_name": "Quạt phòng Chính",
                    "percentage": 16.0,
                    "percentage_step": 16.666666666666668,
                },
            },
            {
                "entity_id": "climate.guest_ac",
                "state": "cool",
                "attributes": {"current_temperature": 27.5, "temperature": 27.0},
            },
        ]
    )
    snap = ctx.build_snapshot()
    fans_by_id = {f["entity_id"]: f for f in snap["fan_details"]}
    assert fans_by_id["fan.guest_room_fan"]["size"] == "small"
    assert fans_by_id["fan.guest_room_fan"]["linked_climate"] == "climate.guest_ac"
    assert fans_by_id["fan.guest_room_fan"]["linked_room_temp"] == 27.5
    assert fans_by_id["fan.master_room_fan"]["size"] == "large"

    pe = PolicyEngine(policies)
    # 1. Jump > 35% (33 -> 83) blocked
    d_jump = pe.validate_action(
        ProposedAction(domain="fan", service="set_percentage", entity_id="fan.guest_room_fan", data={"percentage": 83}),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not d_jump.allowed

    # 2. Protected user override blocked
    snap_ov = dict(snap)
    snap_ov["fan_user_override_protected"] = ["fan.guest_room_fan"]
    d_ov = pe.validate_action(
        ProposedAction(domain="fan", service="set_percentage", entity_id="fan.guest_room_fan", data={"percentage": 50}),
        mode="full_auto",
        context_snapshot=snap_ov,
    )
    assert not d_ov.allowed

    # 3. Smooth +1 level (33 -> 50) allowed & verified
    class MockFanHA:
        def __init__(self) -> None:
            self.pct = 33.0

        async def call_service(self, domain, service, service_data=None):
            if service == "set_percentage" and service_data:
                self.pct = float(service_data["percentage"])
            return []

        async def get_state(self, entity_id):
            return {
                "entity_id": entity_id,
                "state": "on",
                "attributes": {"percentage": self.pct, "percentage_step": 16.666666666666668},
            }

    from tests.helpers_gate import bind_test_gate, gate_execute

    gw = ActionGateway(MockFanHA(), pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)
    gate = bind_test_gate(gw)
    res = await gate_execute(
        gate,
        [
            ProposedAction(
                domain="fan",
                service="set_percentage",
                entity_id="fan.guest_room_fan",
                data={"percentage": 50},
                reason="Quạt nhỏ phòng dự phòng tăng lên mức 3",
                manager="api_gateway",
            )
        ],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert res[0].allowed and res[0].executed and res[0].verified
    assert res[0].before_state == "mức 2 (33%)"
    assert res[0].after_state == "mức 3 (50%)"


def test_danang_season_detection_and_bidirectional_policy() -> None:
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import ProposedAction

    assert ContextEngine.detect_danang_season(6)["code"] == "summer_hot"
    assert ContextEngine.detect_danang_season(10)["code"] == "rainy_humid"
    assert ContextEngine.detect_danang_season(12)["code"] == "cool_winter"

    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {
                "entity_id": "climate.gssmartac_cdb4",
                "state": "cool",
                "attributes": {"current_temperature": 29.0, "temperature": 27.5, "target_temp_step": 0.5},
            },
            {
                "entity_id": "fan.phongduphong_fan",
                "state": "on",
                "attributes": {"percentage": 50.0, "percentage_step": 16.6667},
            },
        ]
    )
    snap = ctx.build_snapshot()
    # Both lowering AC setpoint (more cooling) and raising fan speed are allowed smoothly
    d_cool = pe.validate_action(
        ProposedAction(domain="climate", service="set_temperature", entity_id="climate.gssmartac_cdb4", data={"temperature": 26.5}),
        mode="full_auto",
        context_snapshot=snap,
    )
    d_fan_up = pe.validate_action(
        ProposedAction(domain="fan", service="set_percentage", entity_id="fan.phongduphong_fan", data={"percentage": 83}),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert d_cool.allowed
    assert d_fan_up.allowed


def test_overnight_fixes_noop_guard_and_llm_normalization() -> None:
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import ProposedAction

    # 1. LLM double domain prefix & notify.send_message without entity_id auto-normalization
    raw = (
        '{"summary":"An ninh","no_action_needed":false,"actions":['
        '{"domain":"cover","service":"cover.close_cover","entity_id":"cover.living_curtain","reason":"Đóng rèm"},'
        '{"domain":"notify","service":"send_message","entity_id":null,"reason":"Phát hiện người trước cổng"}'
        ']}'
    )
    plan = AIBrain._parse_plan("security_manager", raw)
    assert len(plan.actions) == 2
    assert plan.actions[0].domain == "cover" and plan.actions[0].service == "close_cover"
    assert plan.actions[1].domain == "zalo_bot" and plan.actions[1].service == "send_message"
    assert plan.actions[1].data.get("message") == "Phát hiện người trước cổng"

    # 2. PolicyEngine blocks no-op (light on->on, cover closed->closed) and notify without entity_id
    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "light.den_cong", "state": "on", "attributes": {}},
            {"entity_id": "cover.living_curtain", "state": "closed", "attributes": {}},
        ]
    )
    snap = ctx.build_snapshot()

    d_light_noop = pe.validate_action(
        ProposedAction(domain="light", service="turn_on", entity_id="light.den_cong"),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not d_light_noop.allowed
    assert "Bỏ qua lệnh trùng" in d_light_noop.reason

    d_cover_noop = pe.validate_action(
        ProposedAction(domain="cover", service="close_cover", entity_id="cover.living_curtain"),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not d_cover_noop.allowed

    d_notify_bad = pe.validate_action(
        ProposedAction(domain="notify", service="send_message", entity_id=None),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not d_notify_bad.allowed

    d_zalo_ok = pe.validate_action(
        ProposedAction(
            domain="zalo_bot",
            service="send_message",
            entity_id=None,
            data={"title": "Cảnh báo", "message": "Test"},
        ),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert d_zalo_ok.allowed


@pytest.mark.asyncio
async def test_event_engine_audit_fixes_false_critical_flapping_and_categories() -> None:
    from house_manager.engines.event_engine import EventEngine

    ev = EventEngine(dedup_window_sec=1.0, batch_window_sec=0.05)

    # 1. Motorcycle occupancy off must NOT be critical
    e_moto = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "binary_sensor.camera_server_san_xe_motorcycle_occupancy",
                "old_state": {"state": "on", "attributes": {}},
                "new_state": {"state": "off", "attributes": {}},
            },
        }
    )
    assert e_moto is not None and e_moto.severity == "normal" and e_moto.category == "security"

    # 2. Actual camera server ping offline MUST be critical
    e_srv = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "binary_sensor.camera_server_10_10_10_2",
                "old_state": {"state": "on", "attributes": {}},
                "new_state": {"state": "off", "attributes": {}},
            },
        }
    )
    assert e_srv is not None and e_srv.severity == "critical"

    # 3. Static number.inverter_*_soc=10 must NOT be critical
    e_num = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "number.inverter_discharge_end_soc_off_grid",
                "old_state": {"state": "15", "attributes": {}},
                "new_state": {"state": "10", "attributes": {}},
            },
        }
    )
    assert e_num is not None and e_num.severity == "normal"

    # 4. Transient unavailable -> on on rain API must be dropped as noise
    e_unavail = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "binary_sensor.danang_rain_data_available",
                "old_state": {"state": "unavailable", "attributes": {}},
                "new_state": {"state": "on", "attributes": {}},
            },
        }
    )
    assert e_unavail is None

    # 5. person.uyen flapping twice queues only 1 wakeup and has category="home"
    q_before = ev.stats["important_queued"]
    e_p1 = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "person.uyen",
                "old_state": {"state": "home", "attributes": {}},
                "new_state": {"state": "not_home", "attributes": {}},
            },
        }
    )
    e_p2 = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "person.uyen",
                "old_state": {"state": "not_home", "attributes": {}},
                "new_state": {"state": "home", "attributes": {}},
            },
        }
    )
    assert e_p1 is not None and e_p1.category == "home"
    assert e_p2 is not None
    assert ev.stats["important_queued"] == q_before + 1

    # 6. FP1 presence sensor belongs to home
    e_fp1 = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "binary_sensor.cd_wcnguyen_presence",
                "old_state": {"state": "off", "attributes": {}},
                "new_state": {"state": "on", "attributes": {}},
            },
        }
    )
    assert e_fp1 is not None and e_fp1.category == "home"


def test_script_service_normalization_and_fan_script_blocked() -> None:
    from house_manager.engines.context_engine import ContextEngine

    raw = '{"summary":"Bật quạt","no_action_needed":false,"actions":[{"domain":"script","service":"fan_phongbome_on","entity_id":null}]}'
    plan = AIBrain._parse_plan("home_manager", raw)
    assert len(plan.actions) == 1
    assert plan.actions[0].domain == "script"
    assert plan.actions[0].service == "turn_on"
    assert plan.actions[0].entity_id == "script.fan_phongbome_on"

    # Helper template fan scripts must be blocked by PolicyEngine (use fan.* instead)
    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    dec = pe.validate_action(plan.actions[0], mode="full_auto")
    assert not dec.allowed

    # Config/diagnostic switches must not clutter active_devices
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "switch.frigate_pre_release", "state": "on", "attributes": {}},
            {"entity_id": "switch.ct_nuocnong", "state": "on", "attributes": {}},
            {"entity_id": "fan.phongnguyen_fan", "state": "on", "attributes": {}},
        ]
    )
    active_ids = [d["entity_id"] for d in ctx.build_snapshot()["active_devices"]]
    assert "switch.frigate_pre_release" not in active_ids
    assert "switch.ct_nuocnong" in active_ids
    assert "fan.phongnguyen_fan" in active_ids


@pytest.mark.asyncio
async def test_camera_vision_filters_false_alarms_and_alerts_real_intruder() -> None:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 30, 30)).save(buf, format="JPEG")
    dummy_jpg = buf.getvalue()

    # 1. Fail-closed when no vision model available (never false-alarm!)
    brain_no_vis = AIBrain(provider="ollama", fallback_provider="", ollama_vision_model="")
    r_none = await brain_no_vis.verify_camera_images(
        "truoc_cong", [dummy_jpg], "Trước cổng", "02:00", 2, []
    )
    assert r_none.verified is False
    assert r_none.should_alert() is False

    # 2. False alarm (shadow / passerby) -> should_alert == False
    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_vision_model="test/vision",
        ollama_vision_model="qwen2.5vl:7b",
    )

    async def fake_false_alarm(provider, sys_p, u_txt, imgs):
        return (
            '{"has_real_person": false, "suspicious": false, "confidence": 0.92, '
            '"activity": "Bóng cây rung trên nền sân", "reason": "Báo giả do bóng cây"}',
            "test/vision",
        )

    brain._call_vision_provider = fake_false_alarm  # type: ignore[method-assign]
    r_false = await brain.verify_camera_images("truoc_cong", [dummy_jpg], "Trước cổng", "02:00", 2, [])
    assert r_false.verified is True
    assert r_false.should_alert() is False

    # 3. Real suspicious person -> should_alert == True
    async def fake_real_intruder(provider, sys_p, u_txt, imgs):
        return (
            '{"has_real_person": true, "suspicious": true, "confidence": 0.89, '
            '"activity": "Người lạ đứng sát cổng dùng đèn pin soi khóa", "reason": "Hành vi khả nghi lúc 2h sáng"}',
            "test/vision",
        )

    brain._call_vision_provider = fake_real_intruder  # type: ignore[method-assign]
    r_real = await brain.verify_camera_images("truoc_cong", [dummy_jpg], "Trước cổng", "02:00", 2, [])
    assert r_real.verified is True
    assert r_real.should_alert(min_confidence=0.72) is True
    assert r_real.provider_used == "9router"


@pytest.mark.asyncio
async def test_audit_fixes_rooms_override_race_policy_fridge_and_battery_units(tmp_path: Path) -> None:
    from house_manager.config import AppConfig
    from house_manager.engines.action_gateway import ActionGateway
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.event_engine import EventEngine
    from house_manager.engines.memory_engine import MemoryEngine
    from house_manager.engines.notifier import FRIENDLY_OVERRIDES
    from house_manager.engines.policy_engine import ProposedAction
    from house_manager.engines.supervisor import Supervisor

    cfg_dir = Path(__file__).resolve().parents[1] / "config"
    hp_template = load_yaml(cfg_dir / "house_profile.yaml")
    policies = load_yaml(cfg_dir / "policies.yaml")

    # 1. Public template must be clean multi-home with no personal rooms hardcoded
    assert hp_template.get("rooms") == {}
    assert hp_template.get("fan_profiles") == {}

    hp = {
        "house": {
            "name": "Test Smart Home",
            "energy_system": {
                "key_entities": {
                    "battery_power": "sensor.inverter_battery_power",
                    "pv_total_power": "sensor.inverter_pv_total_power",
                }
            },
            "doors": {"fridge_door": "binary_sensor.tu_lanh_door"},
        },
        "rooms": {
            "phong_khach": {"name": "Phòng khách", "lights": ["light.den_downlight"]},
            "bep": {"name": "Bếp", "sensors": ["binary_sensor.tu_lanh_door"]},
        },
        "fan_profiles": {},
    }

    # 2. ContextEngine: battery_power kW -> W normalization + fridge door excluded from security
    ctx = ContextEngine(house_profile=hp)
    ctx.load_all_states(
        [
            {"entity_id": "sensor.inverter_battery_power", "state": "-0.897", "attributes": {"unit_of_measurement": "kW"}},
            {"entity_id": "sensor.inverter_pv_total_power", "state": "1204", "attributes": {"unit_of_measurement": "W"}},
            {"entity_id": "binary_sensor.tu_lanh_door", "state": "on", "attributes": {"device_class": "door"}},
            {"entity_id": "climate.room_ac", "state": "off", "attributes": {"temperature": 28.5, "target_temp_step": 1.0}},
            {"entity_id": "fan.living_fan", "state": "on", "attributes": {"percentage": 33}},
            {"entity_id": "light.den_downlight", "state": "off", "attributes": {}},
        ]
    )
    snap = ctx.build_snapshot()
    bpw = snap["energy_summary"]["battery_power_w"]
    assert bpw["state"] == -897.0 and bpw["unit"] == "W" and bpw["flow"] == "charging"
    assert all(s["entity_id"] != "binary_sensor.tu_lanh_door" for s in snap["security"])
    assert "phong_khach" in snap["rooms"] and "bep" in snap["rooms"]

    # 3. PolicyEngine: OFF AC guard runs BEFORE idempotency even if target temp matches stale setpoint
    pe = PolicyEngine(policies)
    dec_off = pe.validate_action(
        ProposedAction(
            domain="climate",
            service="set_temperature",
            entity_id="climate.room_ac",
            data={"temperature": 28.5},
        ),
        mode="full_auto",
        context_snapshot=snap,
    )
    assert not dec_off.allowed
    assert "đang tắt" in dec_off.reason

    # 4. EventEngine: fridge door -> home/normal, pump -> environment, charger timer -> home
    ev = EventEngine()
    e_fridge = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "binary_sensor.tu_lanh_door",
                "old_state": {"state": "off", "attributes": {"device_class": "door"}},
                "new_state": {"state": "on", "attributes": {"device_class": "door"}},
            },
        }
    )
    assert e_fridge is not None and e_fridge.category == "home" and e_fridge.severity == "normal"

    e_pump = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "switch.bom_nuoc",
                "old_state": {"state": "off", "attributes": {}},
                "new_state": {"state": "on", "attributes": {}},
            },
        }
    )
    assert e_pump is not None and e_pump.category == "environment"

    e_chg = await ev.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "switch.o_cam_sac",
                "old_state": {"state": "off", "attributes": {}},
                "new_state": {"state": "on", "attributes": {}},
            },
        }
    )
    assert e_chg is not None and e_chg.category == "home"

    # 5. In-flight AI echo and fan turn-off (33% -> 0%) must NOT log false user_override
    mem = MemoryEngine(tmp_path / "override_test.db")
    await mem.initialize()
    try:
        class _DummyHA:
            async def call_service(self, domain, service, data):
                return []

            async def get_state(self, entity_id):
                return {"entity_id": entity_id, "state": "cool", "attributes": {"temperature": 27.0}}

        class _DummyWS:
            connected = True
            reconnect_count = 0
            last_message_age_sec = 0.0
            _on_reconnect = None

            def stop(self):
                pass

        gw = ActionGateway(_DummyHA(), pe, ctx)  # type: ignore[arg-type]
        sup = Supervisor(AppConfig(), _DummyHA(), _DummyWS(), ev, ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]

        # Simulate in-flight AI temperature change arriving via WS before verify completes
        ctx.load_all_states(
            [
                {"entity_id": "climate.dieu_hoa", "state": "cool", "attributes": {"temperature": 26.0}},
                {"entity_id": "fan.phongbome_fan", "state": "on", "attributes": {"percentage": 33}},
            ]
        )
        gw._recent_ai_targets["climate.dieu_hoa"] = {
            "before": "26.0°C",
            "after": "26.0°C",
            "domain": "climate",
            "ts": 0.0,
            "in_flight": True,
        }
        await sup._on_state_changed(
            "climate.dieu_hoa",
            {"entity_id": "climate.dieu_hoa", "state": "cool", "attributes": {"temperature": 27.0}},
        )
        assert "climate.dieu_hoa" not in sup._climate_user_override_ts

        # Simulate fan turning OFF (percentage 33 -> 0) -> must NOT be logged as manual speed override
        await sup._on_state_changed(
            "fan.phongbome_fan",
            {"entity_id": "fan.phongbome_fan", "state": "off", "attributes": {"percentage": 0}},
        )
        assert "fan.phongbome_fan" not in sup._fan_user_override_ts
    finally:
        await mem.close()
