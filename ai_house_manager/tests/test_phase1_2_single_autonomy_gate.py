"""Phase 1.2 — Execution Safety Test Suite (V3.1.2).

Verifies all mandatory Phase 1.2 invariants:
1. ActionGateway one-shot capability identity binding & fail-closed behavior (zero fallback).
2. Rejection of missing token, forged token, spoofed Gate class/module, foreign Gate instance,
   aliases, wrappers, paced execution, and rollback bypasses (0 HA calls).
3. Static AST security scan proving ZERO unauthorized ActionGateway execution or bind calls
   across `src/house_manager/**`, and ZERO Phase 1.3 table references in Phase 1.2 ApprovalQueue.
4. Runtime proof that ALL 9 previously-bypassed production flows (SecurityVision deterrent +
   auto-off, ButlerUtilities 7 routines) traverse SingleAutonomyGate.
5. ApprovalQueue immutable payload + SHA-256 verification (tamper detection, expected_payload_hash,
   and ignoring tampered legacy `actions_json`).
6. ApprovalQueue live Gate re-validation at approval time (Kill Switch, OBSERVE mode,
   live context drift: guest arrived / room became occupied, HA disconnect).
7. Legacy v3.5.0 `pending_approvals` migration on a `tmp_path` DB copy with real legacy rows:
   zero fake hashes, legacy pending->expired / processing->failed, historical audit preserved.
8. Phase 1.2 `recover_interrupted()` operates STRICTLY on `pending_approvals` ONLY and is idempotent.
9. Governed rollback through SingleAutonomyGate (Kill Switch, OBSERVE, blind-rollback refusal,
   expiry refusal, and verified restoration).
"""

from __future__ import annotations

import ast
import copy
import datetime
import hashlib
import inspect
import json
import pickle
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ADDON_ROOT / "src" / "house_manager"
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import (
    ActionGateway,
    GateBypassError,
    GateExecutionToken,
    _GateExecutionToken,
)
from house_manager.engines.ai_brain import AIBrain, VisionVerificationResult
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.autonomy_gate import (
    OriginGrant,
    OriginSpoofingError,
    SingleAutonomyGate,
)
from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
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


def _make_mock_ha(states: dict[str, dict[str, Any]]) -> tuple[HARestClient, list[tuple[str, str, dict[str, Any]]]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            calls.append((dom, srv, dict(body)))
            eid = body.get("entity_id")
            if eid and eid in states:
                cur = dict(states[eid])
                attrs = dict(cur.get("attributes") or {})
                if srv == "turn_on":
                    cur["state"] = "on"
                elif srv == "turn_off":
                    cur["state"] = "off"
                elif srv == "open_cover":
                    cur["state"] = "open"
                elif srv == "close_cover":
                    cur["state"] = "closed"
                elif srv == "start":
                    cur["state"] = "cleaning"
                elif srv == "return_to_base":
                    cur["state"] = "returning"
                elif srv == "set_temperature" and "temperature" in body:
                    attrs["temperature"] = float(body["temperature"])
                    cur["attributes"] = attrs
                states[eid] = cur
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        if request.method == "GET" and path.startswith("/api/camera_proxy/"):
            return httpx.Response(200, content=b"\xff\xd8\xff\xd9", headers={"content-type": "image/jpeg"})
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    return ha, calls


def _build_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    states: dict[str, dict[str, Any]],
    *,
    house_profile: dict[str, Any] | None = None,
    utilities_cfg: dict[str, Any] | None = None,
) -> tuple[Supervisor, HARestClient, list[tuple[str, str, dict[str, Any]]], MemoryEngine]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    if house_profile is not None:
        cfg.house_profile = house_profile
    if utilities_cfg is not None:
        cfg.settings["butler_utilities"] = utilities_cfg
    cfg.policies.setdefault("limits", {})["action_cooldown_sec"] = 0

    ha, calls = _make_mock_ha(states)
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.4, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "p12.db")
    notifier = ZaloNotifier(ha, enabled=False)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    return sup, ha, calls, mem


# =====================================================================
# 1. Capability Identity Binding, Token Forgery & Fail-Closed Tests
# =====================================================================
@pytest.mark.asyncio
async def test_action_gateway_capability_identity_binding_and_fail_closed(tmp_path: Path) -> None:
    states = {"light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}}}
    ha, calls = _make_mock_ha(states)
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(list(states.values()))
    act = ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway")

    try:
        # 1a. Unbound ActionGateway fails closed on ALL 4 execution/rollback methods (0 HA calls)
        gw_unbound = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
        assert gw_unbound.is_gate_bound is False

        with pytest.raises(GateBypassError):
            await gw_unbound.execute_plan([act], mode="full_auto")
        with pytest.raises(GateBypassError):
            await gw_unbound.execute_plan_paced([act], mode="full_auto")
        with pytest.raises(GateBypassError):
            await gw_unbound.rollback_entity("light.pk", mode="full_auto")
        with pytest.raises(GateBypassError):
            await gw_unbound.rollback_plan("plan_1", mode="full_auto")
        assert len(calls) == 0

        # 1b. Failed gate binding (returns None or raises) keeps ActionGateway fail-closed
        with pytest.raises(RuntimeError):
            gw_unbound.bind_single_gate(lambda _tok: None)
        assert gw_unbound.is_gate_bound is False
        with pytest.raises(GateBypassError):
            await gw_unbound.execute_plan([act], mode="full_auto")
        assert len(calls) == 0

        # 1c. Token cannot be forged externally, cannot be copied/pickled, and redacts repr/str
        with pytest.raises(TypeError):
            GateExecutionToken()
        with pytest.raises(TypeError):
            _GateExecutionToken(object())
        with pytest.raises(TypeError):
            SingleAutonomyGate(None, gw_unbound, _token=object())  # type: ignore[arg-type]

        # 1d. Bind once succeeds; binding a second time raises RuntimeError
        gate = SingleAutonomyGate.bind_to_gateway(None, gw_unbound)
        assert gw_unbound.is_gate_bound is True
        with pytest.raises(RuntimeError):
            SingleAutonomyGate.bind_to_gateway(None, gw_unbound)
        with pytest.raises(RuntimeError):
            gw_unbound.bind_single_gate(lambda _tok: object())

        # Token redaction & non-serializability / non-copyability
        tok = gate._token
        assert "[REDACTED]" in repr(tok)
        assert "[REDACTED]" in str(tok)
        assert "[REDACTED]" not in repr(gate) or "SingleAutonomyGate" in repr(gate)
        assert "_token" not in json.dumps(gate.get_stats())
        with pytest.raises(TypeError):
            copy.copy(tok)
        with pytest.raises(TypeError):
            copy.deepcopy(tok)
        with pytest.raises(TypeError):
            pickle.dumps(tok)

        # 1e. Missing token, forged object token, spoofed Gate class+module, foreign Gate, alias, wrapper -> ALL BLOCKED!
        SpoofedGate = type(
            "SingleAutonomyGate",
            (),
            {"__module__": "house_manager.engines.autonomy_gate"},
        )
        spoof_instance = SpoofedGate()

        gw_other = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
        foreign_gate = SingleAutonomyGate.bind_to_gateway(None, gw_other)

        for bad_tok, bad_gate in (
            (None, None),
            (object(), gate),
            (tok, None),
            (tok, spoof_instance),  # Right token but SPOOFED Gate with identical class name & module!
            (foreign_gate._token, foreign_gate),  # Real Gate bound to a DIFFERENT gateway!
            (foreign_gate._token, gate),
        ):
            with pytest.raises(GateBypassError):
                await gw_unbound.execute_plan([act], mode="full_auto", _gate_token=bad_tok, _caller_gate=bad_gate)
            with pytest.raises(GateBypassError):
                await gw_unbound.execute_plan_paced([act], mode="full_auto", _gate_token=bad_tok, _caller_gate=bad_gate)
            with pytest.raises(GateBypassError):
                await gw_unbound.rollback_entity("light.pk", mode="full_auto", _gate_token=bad_tok, _caller_gate=bad_gate)
            with pytest.raises(GateBypassError):
                await gw_unbound.rollback_plan("p1", mode="full_auto", _gate_token=bad_tok, _caller_gate=bad_gate)

        # Alias & wrapper bypass attempts
        exec_alias = gw_unbound.execute_plan
        paced_alias = gw_unbound.execute_plan_paced

        async def _wrapper_bypass() -> Any:
            return await paced_alias([act], mode="full_auto")

        with pytest.raises(GateBypassError):
            await exec_alias([act], mode="full_auto")
        with pytest.raises(GateBypassError):
            await _wrapper_bypass()
        assert len(calls) == 0

        # 1f. ApprovalQueue fails closed when ActionGateway is unbound (0 HA calls)
        gw_no_gate = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
        mem = MemoryEngine(tmp_path / "unbound_aq.db")
        await mem.initialize()
        try:
            aq = ApprovalQueue(mem, gw_no_gate, ctx)
            item = await aq.enqueue(
                [act],
                command_origin="user_direct_ui",
                risk_tier="SAFE_AUTO",
                summary="Thử duyệt khi Gate chưa bind",
            )
            res = await aq.approve(item["id"], mode="full_auto")
            assert res["ok"] is False
            assert res["status"] == "blocked"
            assert res["resolution_code"] == "blocked_live_gate"
            assert len(calls) == 0
        finally:
            await mem.close()
    finally:
        await ha.close()


# =====================================================================
# 2. Static AST Security Scan Across Entire `src/house_manager/`
# =====================================================================
def test_ast_no_unauthorized_action_gateway_calls_or_phase1_3_leaks() -> None:
    """AST scan proves zero direct execute_plan/rollback/bind_single_gate bypasses across src/."""
    protected_methods = {"execute_plan", "execute_plan_paced", "rollback_entity", "rollback_plan"}
    violations: list[str] = []

    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT).as_posix()
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            attr_name: str | None = None
            target_hint = ""
            if isinstance(func, ast.Attribute):
                attr_name = func.attr
                target_hint = ast.unparse(func.value)
            elif isinstance(func, ast.Name):
                attr_name = func.id

            if attr_name == "bind_single_gate" and rel != "engines/autonomy_gate.py":
                violations.append(f"{rel}:{node.lineno} unauthorized call to bind_single_gate")
            if attr_name == "bind_to_gateway" and rel != "engines/supervisor.py":
                violations.append(f"{rel}:{node.lineno} unauthorized call to bind_to_gateway")
            if attr_name == "issue_origin_grants" and rel != "engines/supervisor.py":
                violations.append(f"{rel}:{node.lineno} unauthorized call to issue_origin_grants")
            if attr_name in protected_methods:
                # PlanningEngine.rollback_plan is an orchestration facade delegating to autonomy_gate.execute_rollback
                if attr_name == "rollback_plan" and rel == "api/routes.py" and "planning_engine" in target_hint:
                    continue
                if rel not in ("engines/action_gateway.py", "engines/autonomy_gate.py"):
                    violations.append(f"{rel}:{node.lineno} unauthorized call to {target_hint}.{attr_name}()")

    assert violations == [], f"Unauthorized ActionGateway/bind calls detected:\n" + "\n".join(violations)

    # Extra anti-spoofing AST/source checks: untrusted/AI modules must NEVER reference elevated origins/grants
    for rel_mod in (
        "engines/proactive_engine.py",
        "engines/planning_engine.py",
        "api/routes.py",
        "managers/home_manager.py",
        "managers/energy_manager.py",
        "managers/security_manager.py",
        "managers/environment_manager.py",
    ):
        src_text = (SRC_ROOT / rel_mod).read_text(encoding="utf-8")
        for forbidden_tok in ("user_preset_rule", "_preset_origin_grant", "_ui_origin_grant", "issue_origin_grants"):
            assert forbidden_tok not in src_text, f"{rel_mod} must not reference '{forbidden_tok}'"

    # Extra boundary checks on approval_queue.py & butler_utilities.py
    aq_src = (SRC_ROOT / "engines" / "approval_queue.py").read_text(encoding="utf-8")
    for forbidden in ("execute_plan", "execute_plan_paced", "rollback_entity", "_gate_token", "execution_attempts", "decision_evaluations"):
        assert forbidden not in aq_src, f"approval_queue.py must not reference '{forbidden}' in Phase 1.2"

    util_src = (SRC_ROOT / "engines" / "butler_utilities.py").read_text(encoding="utf-8")
    for forbidden in ("action_gateway.execute_plan", "action_gateway.execute_plan_paced", "action_gateway.rollback"):
        assert forbidden not in util_src, f"butler_utilities.py must not bypass Gate via '{forbidden}'"


# =====================================================================
# 3. Runtime Proof: ALL 9 Closed Production Bypasses Route Through Gate
# =====================================================================
@pytest.mark.asyncio
async def test_all_9_production_flows_route_through_single_autonomy_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves at runtime that all 9 formerly-direct ActionGateway call sites increment SingleAutonomyGate stats
    and are immediately halted when Kill Switch is active."""
    states: dict[str, dict[str, Any]] = {
        "person.owner": {"entity_id": "person.owner", "state": "home", "attributes": {}},
        "person.partner": {"entity_id": "person.partner", "state": "home", "attributes": {}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "off", "attributes": {}},
        "light.master_ceiling": {"entity_id": "light.master_ceiling", "state": "on", "attributes": {}},
        "light.living_ceiling": {"entity_id": "light.living_ceiling", "state": "on", "attributes": {}},
        "light.garage_light": {"entity_id": "light.garage_light", "state": "on", "attributes": {}},
        "climate.master_ac": {"entity_id": "climate.master_ac", "state": "cool", "attributes": {"temperature": 26.0, "current_temperature": 26.5}},
        "cover.rem_pk": {"entity_id": "cover.rem_pk", "state": "closed", "attributes": {"current_position": 0, "device_class": "curtain"}},
        "vacuum.home_robot": {"entity_id": "vacuum.home_robot", "state": "docked", "attributes": {}},
        "binary_sensor.master_wc_presence": {"entity_id": "binary_sensor.master_wc_presence", "state": "off", "attributes": {}},
        "camera.truoc_cong": {"entity_id": "camera.truoc_cong", "state": "idle", "attributes": {}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
    }
    house_profile = {
        "house": {
            "name": "Test House",
            "members": {"person.owner": "Chủ nhà", "person.partner": "Bạn đời"},
            "doors_and_security": {
                "main_lock": "lock.main_door",
                "exterior_security_lights": ["light.den_cong"],
            },
        },
        "rooms": {
            "phong_ngu_master": {
                "name": "Phòng Master",
                "members": ["person.owner"],
                "lights": ["light.master_ceiling"],
                "climates": ["climate.master_ac"],
                "presence_sensors": ["binary_sensor.master_wc_presence"],
            },
            "phong_khach": {
                "name": "Phòng Khách",
                "lights": ["light.living_ceiling"],
                "covers": ["cover.rem_pk"],
            },
            "san_xe": {
                "name": "Sân xe",
                "lights": ["light.garage_light"],
            },
        },
    }
    utilities_cfg = {
        "room_away": {"enabled": True, "auto_off": True, "delay_minutes": 15, "allow_climate": False},
        "away_mode": {"enabled": True, "auto_turn_off_indoor": True, "delay_minutes": 15, "allow_climate": False},
        "smart_curtain": {"enabled": True, "open_morning": "07:00"},
        "morning_ac_off": {"enabled": True, "time": "06:00"},
        "robot_vacuum": {"enabled": True, "start_time": "16:20", "return_idle_time": "19:00"},
    }
    house_profile["house"]["routines_entities"] = {
        "curtains": [{"entity_id": "cover.rem_pk", "open_morning": "07:00"}],
        "morning_ac_entities": ["climate.master_ac"],
        "robot_vacuum": "vacuum.home_robot",
    }

    sup, ha, calls, mem = _build_supervisor(
        tmp_path, monkeypatch, states, house_profile=house_profile, utilities_cfg=utilities_cfg
    )
    await mem.initialize()
    sup.set_mode("full_auto")
    sup.config.settings["security_vision"] = {
        "camera_map": {
            "truoc_cong": {
                "camera": "camera.truoc_cong",
                "label": "Trước cổng",
                "deterrent_light": "light.den_cong",
            }
        }
    }

    try:
        # Flow 1: SecurityVision deterrent light ON (supervisor.py)
        orig_snap = sup.context_engine.build_snapshot
        monkeypatch.setattr(sup.context_engine, "build_snapshot", lambda: {**orig_snap(), "local_hour": 23})

        async def _fake_vision(**_kw: Any) -> VisionVerificationResult:
            return VisionVerificationResult(
                camera_key="truoc_cong",
                verified=True,
                has_real_person=True,
                suspicious=True,
                confidence=0.95,
                activity="Người lạ",
                reason="Khả nghi ban đêm",
            )

        monkeypatch.setattr(sup.ai_brain, "verify_camera_images", _fake_vision)
        await sup.verify_camera_security("truoc_cong", trigger_alert=True)
        assert states["light.den_cong"]["state"] == "on"
        monkeypatch.setattr(sup.context_engine, "build_snapshot", orig_snap)
        # Cancel scheduled 5m auto-off task and invoke worker directly with delay=0
        for t in list(sup._security_auto_off_tasks.values()):
            t.cancel()
        sup._security_auto_off_tasks.clear()

        # Flow 2: Security deterrent auto-off worker (supervisor.py)
        await sup._security_auto_off_worker("light.den_cong", delay_sec=0.0)
        assert states["light.den_cong"]["state"] == "off"

        # Flow 3: ButlerUtilities _check_room_away
        await sup.context_engine.update_state("person.owner", {"entity_id": "person.owner", "state": "not_home", "attributes": {}})
        await sup.utilities._check_room_away(1000.0, datetime.datetime(2026, 12, 28, 10, 0))
        res_room = await sup.utilities._check_room_away(2000.0, datetime.datetime(2026, 12, 28, 10, 16))
        assert "light.master_ceiling" in (res_room.get("phong_ngu_master") or [])

        # Flow 4: ButlerUtilities _turn_off_zone_targets (camera_occupancy_auto_off)
        turned_cam = await sup.utilities._turn_off_zone_targets(
            {"id": "san_xe", "name": "Sân xe"},
            ["light.garage_light"],
            now_dt=datetime.datetime(2026, 12, 28, 11, 0),
            mins=10,
        )
        assert "light.garage_light" in turned_cam

        # Flow 5: ButlerUtilities _check_away_mode
        await sup.context_engine.update_state("person.partner", {"entity_id": "person.partner", "state": "not_home", "attributes": {}})
        await sup.utilities._check_away_mode(3000.0, sup.context_engine.build_snapshot())
        res_away = await sup.utilities._check_away_mode(4000.0, sup.context_engine.build_snapshot())
        assert res_away is not None and "light.living_ceiling" in res_away["turned_off"]

        # Flow 6: ButlerUtilities _check_smart_curtain
        slot = await sup.utilities._check_smart_curtain(datetime.datetime(2026, 12, 28, 7, 1))
        assert slot == "open_morning" and states["cover.rem_pk"]["state"] == "open"

        # Flow 7: ButlerUtilities _check_morning_ac_off
        states["climate.master_ac"]["state"] = "cool"
        await sup.context_engine.update_state("climate.master_ac", states["climate.master_ac"])
        off_acs = await sup.utilities._check_morning_ac_off(datetime.datetime(2026, 12, 28, 6, 1))
        assert "climate.master_ac" in off_acs

        # Flow 8: ButlerUtilities _check_robot_vacuum (start)
        fired_start = await sup.utilities._check_robot_vacuum(datetime.datetime(2026, 12, 28, 16, 21))
        assert "robot_started" in fired_start and states["vacuum.home_robot"]["state"] == "cleaning"

        # Flow 9: ButlerUtilities _check_robot_vacuum (return_to_base when idle)
        await sup.context_engine.update_state("vacuum.home_robot", {"entity_id": "vacuum.home_robot", "state": "idle", "attributes": {}})
        states["vacuum.home_robot"]["state"] = "idle"
        fired_ret = await sup.utilities._check_robot_vacuum(datetime.datetime(2026, 12, 28, 19, 1))
        assert "robot_returned_idle" in fired_ret and states["vacuum.home_robot"]["state"] == "returning"

        # Verify SingleAutonomyGate recorded EVERY SINGLE ONE of the 9 flows!
        stats = sup.autonomy_gate.get_stats()
        by_mgr = stats["by_manager"]
        assert by_mgr.get("security_vision_deterrent", 0) >= 1
        assert by_mgr.get("security_deterrent_auto_off", 0) >= 1
        assert by_mgr.get("butler_room_away", 0) >= 1
        assert by_mgr.get("butler_camera_occupancy", 0) >= 1
        assert by_mgr.get("butler_away", 0) >= 1
        assert by_mgr.get("butler_curtain", 0) >= 1
        assert by_mgr.get("butler_morning_ac", 0) >= 1
        assert by_mgr.get("butler_robot", 0) >= 2
        assert stats["counts"]["dispatch_calls"] >= 9
        assert stats["by_origin"].get("user_preset_rule", 0) >= 9

        # Bonus: Kill Switch ON immediately blocks any of these utility flows with 0 HA calls!
        await sup.set_kill_switch(True, reason="Test freeze")
        calls_before = len(calls)
        states["light.garage_light"]["state"] = "on"
        await sup.context_engine.update_state("light.garage_light", states["light.garage_light"])
        blocked_cam = await sup.utilities._turn_off_zone_targets(
            {"id": "san_xe", "name": "Sân xe"},
            ["light.garage_light"],
            now_dt=datetime.datetime(2026, 12, 28, 20, 0),
            mins=10,
        )
        assert blocked_cam == []
        assert len(calls) == calls_before
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


# =====================================================================
# 4. ApprovalQueue Immutable Payload, SHA-256 Tampering & Live Gate Re-Check
# =====================================================================
@pytest.mark.asyncio
async def test_approval_immutable_payload_hash_tampering_and_live_gate_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states: dict[str, dict[str, Any]] = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "binary_sensor.pk_presence": {"entity_id": "binary_sensor.pk_presence", "state": "off", "attributes": {}},
        "climate.ac_nguyen": {
            "entity_id": "climate.ac_nguyen",
            "state": "cool",
            "attributes": {"temperature": 25.0, "current_temperature": 25.5},
        },
        "climate.ac_pk": {
            "entity_id": "climate.ac_pk",
            "state": "cool",
            "attributes": {"temperature": 26.0, "current_temperature": 26.5},
        },
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
    }
    house_profile = {
        "house": {"name": "Test", "members": {"person.nguyen": "Nguyễn"}},
        "rooms": {
            "phong_khach": {
                "name": "Phòng Khách",
                "climates": ["climate.ac_pk"],
                "lights": ["light.pk"],
                "presence_sensors": ["binary_sensor.pk_presence"],
            },
            "phong_ngu_nguyen": {
                "name": "Phòng Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
        },
    }
    sup, ha, calls, mem = _build_supervisor(tmp_path, monkeypatch, states, house_profile=house_profile)
    await mem.initialize()
    sup.set_mode("SUGGEST")

    try:
        # 4a. execute_approved() signature strictly forbids passing replacement actions
        sig = inspect.signature(sup.autonomy_gate.execute_approved)
        assert "actions" not in sig.parameters
        assert list(sig.parameters.keys()) == ["approval_record", "mode", "resolved_by"]

        # 4b. Enqueue AC set_temperature=26°C, then tamper approved_payload_json to 18°C -> BLOCKED (0 HA calls!)
        item_tamper = await sup.approval_queue.enqueue(
            [
                ProposedAction(
                    domain="climate",
                    service="set_temperature",
                    entity_id="climate.ac_nguyen",
                    data={"temperature": 26.0},
                    manager="butler_chat",
                )
            ],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Đặt điều hòa Nguyễn 26°C",
        )
        assert item_tamper["payload_hash"] and len(item_tamper["payload_hash"]) == 64

        assert mem._conn is not None
        async with mem._write_lock:
            await mem._conn.execute(
                """
                UPDATE pending_approvals
                SET approved_payload_json = REPLACE(approved_payload_json, '26.0', '18.0')
                WHERE id = ?
                """,
                (item_tamper["id"],),
            )
            await mem._conn.commit()

        res_tamper = await sup.approval_queue.approve(item_tamper["id"], mode="stage2_basic")
        assert res_tamper["ok"] is False
        assert res_tamper["status"] == "blocked"
        assert res_tamper["resolution_code"] == "blocked_hash_mismatch"
        assert len(calls) == 0
        assert states["climate.ac_nguyen"]["attributes"]["temperature"] == 25.0

        # 4c. Mismatched expected_payload_hash passed by caller -> BLOCKED (0 HA calls!)
        item_mismatch = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn khách",
        )
        res_mm = await sup.approval_queue.approve(
            item_mismatch["id"],
            mode="stage2_basic",
            expected_payload_hash="0" * 64,
        )
        assert res_mm["ok"] is False
        assert res_mm["status"] == "blocked"
        assert res_mm["resolution_code"] == "blocked_hash_mismatch"
        assert len(calls) == 0

        # 4d. Tampering legacy `actions_json` column does NOT alter execution (Gate reads ONLY verified `approved_payload_json`)
        item_immut = await sup.approval_queue.enqueue(
            [
                ProposedAction(
                    domain="climate",
                    service="set_temperature",
                    entity_id="climate.ac_nguyen",
                    data={"temperature": 26.0},
                    manager="butler_chat",
                )
            ],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Đặt điều hòa Nguyễn 26°C",
        )
        async with mem._write_lock:
            await mem._conn.execute(
                "UPDATE pending_approvals SET actions_json = REPLACE(actions_json, '26.0', '18.0') WHERE id = ?",
                (item_immut["id"],),
            )
            await mem._conn.commit()
        res_ok = await sup.approval_queue.approve(
            item_immut["id"],
            mode="stage2_basic",
            resolved_by="owner_ui",
            expected_payload_hash=item_immut["payload_hash"],
        )
        assert res_ok["ok"] is True and res_ok["status"] == "approved"
        assert res_ok["resolution_code"] == "approved_ok"
        assert states["climate.ac_nguyen"]["attributes"]["temperature"] == 26.0  # Executed exact approved value!
        rec = res_ok["item"]["approval_record"]
        assert rec["approval_id"] == item_immut["id"]
        assert rec["approved_by"] == "owner_ui"
        assert rec["verified_payload_hash"] == item_immut["payload_hash"]

        # 4e. Live Context Drift at approval time: guest arrives in living room after enqueue -> BLOCKED!
        calls.clear()
        item_guest = await sup.approval_queue.enqueue(
            [ProposedAction(domain="climate", service="turn_off", entity_id="climate.ac_pk", manager="ai_proactive")],
            command_origin="ai_proactive",
            risk_tier="SENSITIVE_CONFIRM",
            summary="Tắt điều hòa phòng khách trống",
        )
        sup.context_model.set_assertion(
            "guest_phong_khach",
            kind="guest_present",
            value=True,
            room_id="phong_khach",
            source="explicit_user_chat",
            confidence=0.95,
            ttl_sec=3600,
        )
        res_guest = await sup.approval_queue.approve(item_guest["id"], mode="stage2_basic")
        assert res_guest["ok"] is False
        assert res_guest["status"] == "blocked"
        assert res_guest["resolution_code"] == "blocked_live_gate"
        assert "khách" in res_guest["note"].lower()
        assert len(calls) == 0
        sup.context_model.remove_assertion("guest_phong_khach")

        # 4f. Live Context Drift: room becomes OCCUPIED after enqueue -> BLOCKED!
        item_occ = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="ai_proactive")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn phòng khách đang trống",
        )
        states["binary_sensor.pk_presence"]["state"] = "on"
        await sup.context_engine.update_state("binary_sensor.pk_presence", states["binary_sensor.pk_presence"])
        res_occ = await sup.approval_queue.approve(item_occ["id"], mode="stage2_basic")
        assert res_occ["ok"] is False
        assert res_occ["status"] == "blocked"
        assert res_occ["resolution_code"] == "blocked_live_gate"
        assert "có người" in res_occ["note"].lower()
        assert len(calls) == 0

        # 4g. Live HA disconnect after enqueue -> BLOCKED at approval time (0 HA calls!)
        item_disc = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn khách lúc mất HA",
        )
        sup._ha_sync_failed = True
        res_disc = await sup.approval_queue.approve(item_disc["id"], mode="stage2_basic")
        assert res_disc["ok"] is False
        assert res_disc["status"] == "blocked"
        assert res_disc["resolution_code"] == "blocked_live_gate"
        assert len(calls) == 0
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


# =====================================================================
# 5. Legacy v3.5.0 DB Copy Migration & Phase 1.2 Idempotent Recovery
# =====================================================================
@pytest.mark.asyncio
async def test_legacy_v350_pending_approvals_migration_and_idempotent_recovery(tmp_path: Path) -> None:
    """Runs migration on an isolated v3.5.0 DB copy in tmp_path containing real legacy rows:
    - Zero SQLite errors when adding nullable columns to non-empty table.
    - Legacy pending -> expired (legacy_missing_hash), legacy processing -> failed (legacy_missing_hash).
    - ZERO synthetic hashes generated; historical approved/rejected rows preserved untouched.
    - Phase 1.2 recover_interrupted() touches ONLY `pending_approvals` and is 100% idempotent.
    """
    db_copy = tmp_path / "v350_copy.db"
    now = time.time()

    # Seed exact v3.5.0 pending_approvals schema (without Phase 1.2 columns!) + real legacy rows
    raw_conn = sqlite3.connect(db_copy)
    try:
        raw_conn.executescript(
            """
            CREATE TABLE pending_approvals (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL,
                command_origin TEXT NOT NULL,
                risk_tier TEXT NOT NULL,
                summary TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                actions_json TEXT NOT NULL,
                plan_id TEXT,
                ai_meta_json TEXT,
                started_at REAL,
                resolved_at REAL,
                resolved_by TEXT,
                resolution_note TEXT,
                execution_json TEXT
            );
            """
        )
        act_json = json.dumps(
            [{"domain": "light", "service": "turn_off", "entity_id": "light.pk", "data": {}, "reason": "Old", "manager": "butler_chat"}]
        )
        raw_conn.execute(
            """
            INSERT INTO pending_approvals
            (id, created_at, expires_at, status, command_origin, risk_tier, summary, reason, actions_json)
            VALUES (?, ?, ?, 'pending', 'chat_ai_extracted', 'SAFE_AUTO', 'Legacy pending row', '', ?)
            """,
            ("apr_legacy_pending", now - 60, now + 1800, act_json),
        )
        raw_conn.execute(
            """
            INSERT INTO pending_approvals
            (id, created_at, expires_at, status, command_origin, risk_tier, summary, reason, actions_json, started_at)
            VALUES (?, ?, ?, 'processing', 'chat_ai_extracted', 'SAFE_AUTO', 'Legacy processing row', '', ?, ?)
            """,
            ("apr_legacy_proc", now - 120, now + 1800, act_json, now - 30),
        )
        raw_conn.execute(
            """
            INSERT INTO pending_approvals
            (id, created_at, expires_at, status, command_origin, risk_tier, summary, reason, actions_json, resolved_at, resolved_by, resolution_note, execution_json)
            VALUES (?, ?, ?, 'approved', 'chat_ai_extracted', 'SAFE_AUTO', 'Legacy historical approved', '', ?, ?, 'web_ui', 'Đã duyệt', '[]')
            """,
            ("apr_legacy_approved", now - 3600, now - 1800, act_json, now - 3500),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    states = {"light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}}}
    ha, calls = _make_mock_ha(states)
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.4, verify_poll_interval_sec=0.02)
    gate = SingleAutonomyGate.bind_to_gateway(None, gw)

    mem = MemoryEngine(db_copy)
    await mem.initialize()
    aq = ApprovalQueue(mem, gw, ctx, autonomy_gate=gate)

    try:
        # 5a. Migration succeeds cleanly with existing rows (and ApprovalQueue stays scoped to pending_approvals)
        await aq.initialize()
        assert mem._conn is not None
        async with mem._conn.execute("PRAGMA table_info(pending_approvals)") as cur:
            pa_cols = {row["name"] for row in await cur.fetchall()}
        assert {"approved_payload_json", "payload_hash", "approval_record_json", "context_digest_json", "resolution_code"}.issubset(pa_cols)

        # 5b. Legacy pending row invalidated (NEVER forged hash, NEVER executable!)
        leg_p = await aq.get_item("apr_legacy_pending")
        assert leg_p is not None
        assert leg_p["status"] == "expired"
        assert leg_p["resolution_code"] == "legacy_missing_hash"
        assert leg_p.get("payload_hash") is None
        assert leg_p.get("approved_payload_json") is None
        try_approve_leg = await aq.approve("apr_legacy_pending", mode="stage2_basic")
        assert try_approve_leg["ok"] is False and try_approve_leg["status"] == "expired"
        assert len(calls) == 0

        # 5c. Legacy processing row transitioned to failed (legacy_missing_hash), zero fake hash
        leg_pr = await aq.get_item("apr_legacy_proc")
        assert leg_pr is not None
        assert leg_pr["status"] == "failed"
        assert leg_pr["resolution_code"] == "legacy_missing_hash"
        assert leg_pr.get("payload_hash") is None

        # 5d. Historical approved row preserved intact for audit
        leg_ok = await aq.get_item("apr_legacy_approved")
        assert leg_ok is not None
        assert leg_ok["status"] == "approved"
        assert leg_ok.get("payload_hash") is None

        # 5e. New Phase 1.2 row stuck in 'processing' recovers cleanly & idempotently
        fresh = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Phase 1.2 row crashed mid-flight",
        )
        assert fresh["payload_hash"] == hashlib.sha256(
            (await aq.get_item(fresh["id"]))["approved_payload_json"].encode("utf-8")  # type: ignore[index]
        ).hexdigest()

        async with mem._write_lock:
            await mem._conn.execute(
                "UPDATE pending_approvals SET status = 'processing', started_at = ? WHERE id = ?",
                (time.time() - 5.0, fresh["id"]),
            )
            await mem._conn.commit()

        rec_count_1 = await aq.recover_interrupted(now_ts=now + 10.0)
        assert rec_count_1 == 1
        assert len(calls) == 0  # NEVER auto-retried!
        rec_row_1 = await aq.get_item(fresh["id"])
        assert rec_row_1 is not None
        assert rec_row_1["status"] == "failed"
        assert rec_row_1["resolution_code"] == "interrupted_unknown"
        resolved_at_1 = rec_row_1["resolved_at"]

        # Running recover_interrupted() repeatedly is strictly idempotent (0 updates, 0 HA calls)
        rec_count_2 = await aq.recover_interrupted(now_ts=now + 50.0)
        rec_count_3 = await aq.recover_interrupted(now_ts=now + 90.0)
        assert rec_count_2 == 0 and rec_count_3 == 0
        rec_row_2 = await aq.get_item(fresh["id"])
        assert rec_row_2 is not None and rec_row_2["resolved_at"] == resolved_at_1
        assert len(calls) == 0

        # Trying to approve the recovered row is refused cleanly
        refused = await aq.approve(fresh["id"], mode="stage2_basic")
        assert refused["ok"] is False and refused["status"] == "failed"
        assert len(calls) == 0
    finally:
        await mem.close()
        await ha.close()


# =====================================================================
# 6. Governed Rollback Through SingleAutonomyGate
# =====================================================================
@pytest.mark.asyncio
async def test_governed_rollback_checks_kill_switch_observe_live_state_and_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = {"light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}}}
    sup, ha, calls, mem = _build_supervisor(tmp_path, monkeypatch, states)
    await mem.initialize()
    sup.set_mode("full_auto")

    try:
        # Execute an initial action via SingleAutonomyGate (authenticated UI path): light.pk on -> off
        out = await sup.dispatch_user_ui_action(
            ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway"),
            summary="Tắt đèn khách",
        )
        assert out["exec_results"][0].verified is True
        assert states["light.pk"]["state"] == "off"

        # 6a. Kill Switch ON blocks rollback (0 HA calls) and preserves snapshot
        await sup.set_kill_switch(True, reason="Khẩn cấp")
        calls_before = len(calls)
        rb_ks = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="full_auto")
        assert rb_ks is not None and not isinstance(rb_ks, list)
        assert rb_ks.allowed is False and "kill switch" in rb_ks.policy_reason.lower()
        assert len(calls) == calls_before
        await sup.set_kill_switch(False)

        # 6b. OBSERVE mode blocks rollback (0 HA calls) and preserves snapshot
        rb_obs = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="readonly")
        assert rb_obs is not None and not isinstance(rb_obs, list)
        assert rb_obs.allowed is False and "observe" in rb_obs.policy_reason.lower()
        assert len(calls) == calls_before

        # 6c. Blind rollback protection: user manually turned light.pk back ON -> REFUSE rollback!
        states["light.pk"]["state"] = "on"
        await sup.context_engine.update_state("light.pk", states["light.pk"])
        rb_blind = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="full_auto")
        assert rb_blind is not None and not isinstance(rb_blind, list)
        assert rb_blind.allowed is False and "rollback mù" in rb_blind.policy_reason.lower()
        assert len(calls) == calls_before

        # 6d. Restore live state back to 'off' -> expired rollback (>60m) refused
        states["light.pk"]["state"] = "off"
        await sup.context_engine.update_state("light.pk", states["light.pk"])
        sup.action_gateway._recent_ai_targets["light.pk"]["ts"] = time.time() - 7200.0
        rb_exp = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="full_auto", max_age_sec=3600.0)
        assert rb_exp is not None and not isinstance(rb_exp, list)
        assert rb_exp.allowed is False and "quá hạn" in rb_exp.policy_reason.lower()
        assert len(calls) == calls_before

        # 6e. Fresh rollback when state still matches after_state ('off') succeeds & restores 'on'!
        sup.action_gateway._recent_ai_targets["light.pk"]["ts"] = time.time()
        rb_ok = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="full_auto")
        assert rb_ok is not None and not isinstance(rb_ok, list)
        assert rb_ok.allowed is True and rb_ok.executed is True and rb_ok.verified is True
        assert states["light.pk"]["state"] == "on"
        assert sup.autonomy_gate.get_stats()["counts"]["rollback_calls"] == 5
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


# =====================================================================
# 7. Point A — Rollback Strictly Requires verified_ok Execution Record
# =====================================================================
@pytest.mark.asyncio
async def test_rollback_requires_verified_ok_execution_record_all_4_cases_and_manual_override_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicitly tests all 4 required execution-record rollback cases + newer manual override guard:
    1. No execution record -> returns None (0 HA calls).
    2. verified=NULL (in-flight RAM AND persisted SQLite NULL row) -> BLOCKED (0 HA calls).
    3. verified=0 (real unverified execution, both RAM & SQLite after restart) -> BLOCKED (0 HA calls).
    4. verified=1 but > 60 minutes old (both RAM & persisted SQLite) -> BLOCKED (0 HA calls).
    5. verified=1 <= 60 min BUT newer user manual override recorded -> BLOCKED (0 HA calls).
    6. ONLY verified=1 <= 60 min + live state unchanged + no newer manual override succeeds!
    """
    states: dict[str, dict[str, Any]] = {
        "light.never_run": {"entity_id": "light.never_run", "state": "off", "attributes": {}},
        "light.null_ram": {"entity_id": "light.null_ram", "state": "off", "attributes": {}},
        "light.null_db": {"entity_id": "light.null_db", "state": "off", "attributes": {}},
        "light.unverified": {"entity_id": "light.unverified", "state": "on", "attributes": {}},
        "light.expired_db": {"entity_id": "light.expired_db", "state": "off", "attributes": {}},
        "light.manual_ov": {"entity_id": "light.manual_ov", "state": "off", "attributes": {}},
        "light.valid_ok": {"entity_id": "light.valid_ok", "state": "on", "attributes": {}},
    }

    # Custom mock HA where `light.unverified` ignores turn_off (stays 'on' so verify_entity_state -> verified=False)
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            calls.append((dom, srv, dict(body)))
            eid = body.get("entity_id")
            if eid and eid in states and eid != "light.unverified":
                states[eid] = {**states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))

    cfg_dir = tmp_path / "cfg_rb_ver"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.policies.setdefault("limits", {})["action_cooldown_sec"] = 0

    ctx = ContextEngine(house_profile={})
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx, verify_timeout_sec=0.12, verify_poll_interval_sec=0.02)
    db_path = tmp_path / "rb_verify.db"
    mem = MemoryEngine(db_path)
    await mem.initialize()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    sup.set_mode("full_auto")

    try:
        # Case 1: No execution record at all -> None, 0 HA calls
        rb_none = await sup.autonomy_gate.execute_rollback(entity_id="light.never_run", mode="full_auto")
        assert rb_none is None
        assert len(calls) == 0

        # Case 2a: verified=NULL in RAM (in-flight / interrupted_unknown) -> BLOCKED, 0 HA calls
        sup.action_gateway._recent_ai_targets["light.null_ram"] = {
            "before": "on",
            "after": "off",
            "domain": "light",
            "ts": time.time(),
            "in_flight": False,
            "executed": None,
            "verified": None,
        }
        rb_null_ram = await sup.autonomy_gate.execute_rollback(entity_id="light.null_ram", mode="full_auto")
        assert rb_null_ram is not None and not isinstance(rb_null_ram, list)
        assert rb_null_ram.allowed is False and rb_null_ram.executed is False
        assert "verified=null" in rb_null_ram.policy_reason.lower()
        assert len(calls) == 0

        # Case 2b: verified=NULL persisted in SQLite (e.g., legacy v3.5.0 snapshot row) -> BLOCKED, 0 HA calls
        await mem.save_rollback_snapshot(
            entity_id="light.null_db",
            domain="light",
            service="light.turn_off",
            before_state="on",
            after_state="off",
            executed=None,
            verified=None,
        )
        rb_null_db = await sup.autonomy_gate.execute_rollback(entity_id="light.null_db", mode="full_auto")
        assert rb_null_db is not None and not isinstance(rb_null_db, list)
        assert rb_null_db.allowed is False and rb_null_db.executed is False
        assert "verified=null" in rb_null_db.policy_reason.lower()
        assert len(calls) == 0

        # Case 3: Real unverified execution (verified=0) -> BLOCKED in RAM AND after restart from SQLite!
        unver_out = await sup.dispatch_user_ui_action(
            ProposedAction(domain="light", service="turn_off", entity_id="light.unverified", manager="api_gateway"),
            summary="Tắt đèn không phản hồi",
        )
        assert unver_out["exec_results"][0].executed is True
        assert unver_out["exec_results"][0].verified is False
        calls_before = len(calls)

        rb_unver_ram = await sup.autonomy_gate.execute_rollback(entity_id="light.unverified", mode="full_auto")
        assert rb_unver_ram is not None and not isinstance(rb_unver_ram, list)
        assert rb_unver_ram.allowed is False and rb_unver_ram.executed is False
        assert "verified=0" in rb_unver_ram.policy_reason.lower() or "chưa được xác minh" in rb_unver_ram.policy_reason.lower()
        assert len(calls) == calls_before

        # Clear RAM target to simulate restart -> SQLite persisted verified=0 MUST still block rollback!
        sup.action_gateway._recent_ai_targets.pop("light.unverified", None)
        rb_unver_db = await sup.autonomy_gate.execute_rollback(entity_id="light.unverified", mode="full_auto")
        assert rb_unver_db is not None and not isinstance(rb_unver_db, list)
        assert rb_unver_db.allowed is False and rb_unver_db.executed is False
        assert "chưa được xác minh" in rb_unver_db.policy_reason.lower()
        assert len(calls) == calls_before

        # Case 4: verified=1 in SQLite BUT older than 60 minutes -> BLOCKED with explicit expiry reason!
        await mem.save_rollback_snapshot(
            entity_id="light.expired_db",
            domain="light",
            service="light.turn_off",
            before_state="on",
            after_state="off",
            ts=time.time() - 3700.0,  # > 60 minutes ago
            executed=True,
            verified=True,
        )
        rb_exp_db = await sup.autonomy_gate.execute_rollback(entity_id="light.expired_db", mode="full_auto")
        assert rb_exp_db is not None and not isinstance(rb_exp_db, list)
        assert rb_exp_db.allowed is False and rb_exp_db.executed is False
        assert "quá hạn" in rb_exp_db.policy_reason.lower()
        assert len(calls) == calls_before

        # Case 5: verified=1 within 60 min BUT newer manual user override recorded -> BLOCKED!
        exec_ts = time.time() - 120.0
        await mem.save_rollback_snapshot(
            entity_id="light.manual_ov",
            domain="light",
            service="light.turn_off",
            before_state="on",
            after_state="off",
            ts=exec_ts,
            executed=True,
            verified=True,
        )
        await mem.log_user_override("light.manual_ov", "off", "on", "user flipped", ts=exec_ts + 30.0)
        rb_manual_ov = await sup.autonomy_gate.execute_rollback(entity_id="light.manual_ov", mode="full_auto")
        assert rb_manual_ov is not None and not isinstance(rb_manual_ov, list)
        assert rb_manual_ov.allowed is False and rb_manual_ov.executed is False
        assert "thủ công mới hơn" in rb_manual_ov.policy_reason.lower()
        assert len(calls) == calls_before

        # Case 6: ONLY valid verified_ok record (<=60m, live state matches, no newer manual override) succeeds!
        ok_out = await sup.dispatch_user_ui_action(
            ProposedAction(domain="light", service="turn_off", entity_id="light.valid_ok", manager="api_gateway"),
            summary="Tắt đèn hợp lệ",
        )
        assert ok_out["exec_results"][0].verified is True
        assert states["light.valid_ok"]["state"] == "off"

        rb_ok = await sup.autonomy_gate.execute_rollback(entity_id="light.valid_ok", mode="full_auto")
        assert rb_ok is not None and not isinstance(rb_ok, list)
        assert rb_ok.allowed is True and rb_ok.executed is True and rb_ok.verified is True
        assert states["light.valid_ok"]["state"] == "on"
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


# =====================================================================
# 8. Point B — Anti-Spoofing server_origin Enforcement
# =====================================================================
@pytest.mark.asyncio
async def test_server_origin_anti_spoofing_blocks_unauthorized_privilege_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves NO unauthorized caller, AI engine, rogue module, forged grant, or external API
    can spoof `server_origin='user_preset_rule'`, `'user_direct_ui'`, or `'chat_ai_extracted'`
    to bypass autonomy/approval permissions."""
    from house_manager.main import create_app

    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn khách"}},
        "switch.bom_nuoc": {"entity_id": "switch.bom_nuoc", "state": "on", "attributes": {}},
    }
    sup, ha, calls, mem = _build_supervisor(tmp_path, monkeypatch, states)
    await mem.initialize()
    sup.set_mode("SUGGEST")  # In SUGGEST: ai_proactive -> ApprovalQueue; user_preset_rule SAFE_AUTO -> immediate!

    try:
        # 8a. Plain string spoofing without OriginGrant -> ALWAYS OriginSpoofingError (0 HA calls!)
        for spoofed_origin in ("user_preset_rule", "user_direct_ui", "chat_ai_extracted", "root_admin"):
            with pytest.raises(OriginSpoofingError):
                await sup.dispatch_governed_actions(
                    [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")],
                    server_origin=spoofed_origin,
                    summary="Caller giả mạo server_origin",
                )
            with pytest.raises(OriginSpoofingError):
                await sup.autonomy_gate.dispatch(
                    [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway")],
                    server_origin=spoofed_origin,
                    summary="Direct gate spoof",
                )
        assert len(calls) == 0

        # 8b. PlanningEngine attempting to escalate via server_origin="user_preset_rule" -> BLOCKED!
        with pytest.raises(OriginSpoofingError):
            await sup.planning_engine.execute_multi_step_plan(
                goal="Kế hoạch giả mạo quyền preset",
                steps=[{"step": 1, "name": "Spoof", "status": "pending"}],
                actions=[ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")],
                server_origin="user_preset_rule",
            )
        assert len(calls) == 0

        # 8c. Forged OriginGrant, copy/pickle attempts, second issue_origin_grants(), spoofed class, foreign Gate grant -> BLOCKED!
        with pytest.raises(TypeError):
            OriginGrant()
        with pytest.raises(TypeError):
            OriginGrant(object(), gate=sup.autonomy_gate, origin="user_preset_rule")
        with pytest.raises(RuntimeError):
            sup.autonomy_gate.issue_origin_grants()

        assert "[REDACTED]" in repr(sup._preset_origin_grant)
        assert "[REDACTED]" in str(sup._preset_origin_grant)
        with pytest.raises(TypeError):
            copy.copy(sup._preset_origin_grant)
        with pytest.raises(TypeError):
            copy.deepcopy(sup._preset_origin_grant)
        with pytest.raises(TypeError):
            pickle.dumps(sup._preset_origin_grant)

        SpoofedGrant = type(
            "OriginGrant",
            (),
            {
                "__module__": "house_manager.engines.autonomy_gate",
                "_gate_ref": sup.autonomy_gate,
                "_origin": "user_preset_rule",
                "_allowed_managers": frozenset({"butler_away"}),
            },
        )
        with pytest.raises(OriginSpoofingError):
            await sup.autonomy_gate.dispatch(
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")],
                server_origin="user_preset_rule",
                origin_grant=SpoofedGrant(),  # type: ignore[arg-type]
                summary="Spoofed OriginGrant class",
            )

        gw_other = ActionGateway(ha, PolicyEngine(sup.config.policies), sup.context_engine)
        other_gate = SingleAutonomyGate.bind_to_gateway(None, gw_other)
        foreign_grants = other_gate.issue_origin_grants()
        with pytest.raises(OriginSpoofingError):
            await sup.autonomy_gate.dispatch(
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")],
                server_origin="user_preset_rule",
                origin_grant=foreign_grants["user_preset_rule"],
                summary="Foreign Gate OriginGrant",
            )
        assert len(calls) == 0

        # 8d. Privilege escalation using lower grant (chat_grant claiming user_preset_rule / user_direct_ui) -> BLOCKED!
        with pytest.raises(OriginSpoofingError):
            await sup.autonomy_gate.dispatch(
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
                server_origin="user_preset_rule",
                origin_grant=sup._chat_origin_grant,
                summary="Escalating chat grant to preset",
            )
        with pytest.raises(OriginSpoofingError):
            await sup.autonomy_gate.dispatch(
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway")],
                server_origin="user_direct_ui",
                origin_grant=sup._preset_origin_grant,
                summary="Escalating preset grant to UI",
            )
        assert len(calls) == 0

        # 8e. Manager smuggling: passing AI manager under real preset_grant or ui_grant -> BLOCKED!
        for bad_mgr in ("home_manager", "energy_manager", "security_manager", "ai_proactive", "unknown", "butler_chat"):
            with pytest.raises(OriginSpoofingError):
                await sup.autonomy_gate.dispatch(
                    [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager=bad_mgr)],
                    server_origin="user_preset_rule",
                    origin_grant=sup._preset_origin_grant,
                    summary=f"Smuggling {bad_mgr} via preset_grant",
                )
            with pytest.raises(OriginSpoofingError):
                await sup.autonomy_gate.dispatch(
                    [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager=bad_mgr)],
                    server_origin="user_direct_ui",
                    origin_grant=sup._ui_origin_grant,
                    summary=f"Smuggling {bad_mgr} via ui_grant",
                )
        assert len(calls) == 0

        # 8f. Rogue ButlerUtilitiesEngine instance (not bound as sup.utilities) rejected by identity check!
        rogue_utils = ButlerUtilitiesEngine(sup, cfg={})
        with pytest.raises(OriginSpoofingError):
            await sup._dispatch_preset_from_utilities(
                rogue_utils,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")],
                summary="Rogue utilities instance",
            )
        assert len(calls) == 0

        # 8g. Unprivileged caller using default ai_proactive in SUGGEST mode CANNOT bypass ApprovalQueue!
        ai_out = await sup.dispatch_governed_actions(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="home_manager")],
            server_origin="ai_proactive",
            summary="AI đề xuất tắt đèn",
        )
        assert ai_out["pending_approval"] is not None
        assert ai_out["exec_results"] == []
        assert len(calls) == 0

        # 8h. HTTP POST /actions/execute: LAN unauthenticated -> 401/403; Ingress without owner -> 403;
        #     authenticated owner cannot spoof auto_confirm on SENSITIVE_CONFIRM switch (must still enter ApprovalQueue!)
        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok-gate")
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.99", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            r_lan = await lan_client.post(
                "/actions/execute",
                json={"domain": "light", "service": "turn_off", "entity_id": "light.pk"},
            )
            assert r_lan.status_code in (401, 403)
            assert len(calls) == 0

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ingress_client:
            r_sens = await ingress_client.post(
                "/actions/execute",
                json={
                    "domain": "switch",
                    "service": "turn_off",
                    "entity_id": "switch.bom_nuoc",
                    "data": {"_auto_confirm": True, "_origin": "user_preset_rule"},
                },
                headers={"Authorization": "Bearer owner-tok-gate"},
            )
            assert r_sens.status_code == 200
            body = r_sens.json()
            assert body["pending_approval"] is not None  # SENSITIVE_CONFIRM still requires approval in SUGGEST!
            assert len(calls) == 0

        assert sup.autonomy_gate.get_stats()["counts"]["blocked_origin_spoofing"] >= 15
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
