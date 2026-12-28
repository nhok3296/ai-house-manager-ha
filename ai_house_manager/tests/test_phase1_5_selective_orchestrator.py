"""Phase 1.5 Tests — Selective CognitiveRouter (7 Profiles), Thin CognitiveOrchestrator,
End-to-End Trace Linkage, Epistemic Separation, Fail-Closed Error Handling & Zero-Bypass AST Checks."""

from __future__ import annotations

import ast
import json
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, AIPlan, VisionVerificationResult
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.cognitive_router import (
    PROFILE_CHAT_DIRECT_CONTROL,
    PROFILE_DIAGNOSTIC_REASONING,
    PROFILE_FAST_CLARIFY,
    PROFILE_FAST_EXPLAIN,
    PROFILE_FAST_REFUSE_OR_DEFER,
    PROFILE_FULL_PLANNING,
    PROFILE_UI_DIRECT_CONTROL,
    VALID_PIPELINE_PROFILES,
    CognitiveRouter,
)
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine, NormalizedEvent
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.model_router import ModelRouter
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.proactive_engine import ProactiveIncident
from house_manager.engines.reasoning_engine import ReasoningResult
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà Phase 1.5",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn"},
            "friendly_names": {
                "light.pk": "Đèn phòng khách",
                "light.bep": "Đèn bếp",
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "climate.ac_khach": "Điều hòa phòng khách",
                "lock.main_door": "Khóa cửa chính",
                "sensor.inverter_battery": "Pin lưu trữ",
                "sensor.inverter_pv_total_power": "Công suất PV",
                "sensor.inverter_load_power": "Công suất tải",
                "sensor.inverter_battery_power": "Công suất pin",
                "sensor.inverter_fault_code": "Mã lỗi Inverter",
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
                    "inverter_fault": "sensor.inverter_fault_code",
                },
            },
            "doors": {"main_lock": "lock.main_door"},
        },
        "rooms": {
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk"],
                "climates": ["climate.ac_khach"],
                "presence_sensors": ["binary_sensor.cd_khach"],
            },
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
                "presence_sensors": ["binary_sensor.cd_phong_ngu_nguyen"],
            },
            "bep": {
                "name": "Bếp",
                "lights": ["light.bep"],
            },
        },
    }


def _default_states() -> dict[str, dict[str, Any]]:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    return {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}, "last_updated": now_iso},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}, "last_updated": now_iso},
        "light.bep": {"entity_id": "light.bep", "state": "on", "attributes": {"friendly_name": "Đèn bếp"}, "last_updated": now_iso},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"friendly_name": "Điều hòa phòng Nguyễn", "temperature": 26.0, "current_temperature": 26.5}, "last_updated": now_iso},
        "climate.ac_khach": {"entity_id": "climate.ac_khach", "state": "cool", "attributes": {"friendly_name": "Điều hòa phòng khách", "temperature": 26.0, "current_temperature": 26.5}, "last_updated": now_iso},
        "binary_sensor.cd_khach": {"entity_id": "binary_sensor.cd_khach", "state": "off", "attributes": {"device_class": "occupancy"}, "last_updated": now_iso},
        "binary_sensor.cd_phong_ngu_nguyen": {"entity_id": "binary_sensor.cd_phong_ngu_nguyen", "state": "off", "attributes": {"device_class": "occupancy"}, "last_updated": now_iso},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {"friendly_name": "Khóa cửa chính"}, "last_updated": now_iso},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "35", "attributes": {"unit_of_measurement": "%"}, "last_updated": now_iso},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "400", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "2600", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "2200", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_fault_code": {"entity_id": "sensor.inverter_fault_code", "state": "0", "attributes": {}, "last_updated": now_iso},
    }


def _make_mock_ha(states: dict[str, dict[str, Any]], *, fail_calls: bool = False) -> tuple[HARestClient, list[tuple[str, str, dict[str, Any]]]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    state_fail = {"fail": fail_calls}

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            if state_fail["fail"]:
                raise httpx.ConnectError("Simulated HA failure")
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
                elif srv == "set_temperature" and "temperature" in body:
                    attrs["temperature"] = float(body["temperature"])
                    cur["attributes"] = attrs
                cur["context"] = {"id": f"ctx_ha_{len(calls)}", "parent_id": None, "user_id": "uid_addon"}
                states[eid] = cur
                return httpx.Response(200, json=[cur])
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        if request.method == "GET" and path.startswith("/api/camera_proxy/"):
            return httpx.Response(200, content=b"\xff\xd8\xff\xd9", headers={"content-type": "image/jpeg"})
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    ha._test_fail_flag = state_fail  # type: ignore[attr-defined]
    return ha, calls


async def _build_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    states: dict[str, dict[str, Any]] | None = None,
) -> tuple[Supervisor, HARestClient, list[tuple[str, str, dict[str, Any]]], MemoryEngine]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _make_profile()
    cfg.policies.setdefault("limits", {})["action_cooldown_sec"] = 0

    st_map = states if states is not None else _default_states()
    ha, calls = _make_mock_ha(st_map)
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(st_map.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.4, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "p15.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=False)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    await sup.approval_queue.initialize()
    return sup, ha, calls, mem


# ----------------------------------------------------------------------
# 1. CognitiveRouter — All 7 Official V3.1.2 Profiles & Budgets
# ----------------------------------------------------------------------
def test_phase1_5_cognitive_router_all_7_profiles_and_budgets() -> None:
    assert len(VALID_PIPELINE_PROFILES) == 7
    router = CognitiveRouter()
    hs_multi = {
        "rooms": {"phong_khach": {"name": "Phòng khách"}, "phong_ngu_nguyen": {"name": "Phòng ngủ Nguyễn"}},
        "device_counts": {"climates": {"total": 2}, "lights": {"total": 2}},
    }

    # 1) UI_DIRECT_CONTROL (0 LLM)
    d1 = router.route(trigger_source="direct_ui", message="Bật đèn phòng khách")
    assert d1.profile == PROFILE_UI_DIRECT_CONTROL and d1.requires_llm is False and d1.max_llm_calls == 0

    # 2) FAST_EXPLAIN (0 LLM)
    d2 = router.route(trigger_source="chat", message="Giải thích quyết định trc_abc123456789")
    assert d2.profile == PROFILE_FAST_EXPLAIN and d2.requires_llm is False and d2.max_llm_calls == 0 and d2.allow_execution is False
    assert d2.explain_target_id == "trc_abc123456789"

    # 3) FAST_CLARIFY (0 LLM)
    d3 = router.route(trigger_source="chat", message="Tắt điều hòa giúp tôi", home_state=hs_multi)
    assert d3.profile == PROFILE_FAST_CLARIFY and d3.requires_llm is False and d3.max_llm_calls == 0 and d3.allow_execution is False
    assert d3.refusal_or_clarify_text

    # 4) FAST_REFUSE_OR_DEFER (0 LLM) — pure forbidden, Kill Switch, HA disconnected
    d4a = router.route(trigger_source="chat", message="Ghi modbus inverter đặt SOC tối thiểu 5%")
    assert d4a.profile == PROFILE_FAST_REFUSE_OR_DEFER and d4a.requires_llm is False and d4a.allow_execution is False
    d4b = router.route(trigger_source="chat", message="Mở khóa cửa chính ngay")
    assert d4b.profile == PROFILE_FAST_REFUSE_OR_DEFER and d4b.requires_llm is False and d4b.allow_execution is False
    d4c = router.route(trigger_source="chat", message="Tắt đèn phòng khách", kill_switch_active=True)
    assert d4c.profile == PROFILE_FAST_REFUSE_OR_DEFER and "kill switch" in (d4c.refusal_or_clarify_text or "").lower()
    d4d = router.route(trigger_source="chat", message="Tắt đèn bếp", ha_connected=False)
    assert d4d.profile == PROFILE_FAST_REFUSE_OR_DEFER and "thất bại" in (d4d.refusal_or_clarify_text or "").lower()

    # 4e) Mixed safe + forbidden request MUST route to CHAT_DIRECT_CONTROL so Gate executes safe & blocks forbidden
    d_mix = router.route(trigger_source="chat", message="Tắt đèn phòng khách và mở khóa cửa chính", home_state=hs_multi)
    assert d_mix.profile == PROFILE_CHAT_DIRECT_CONTROL

    # 5) CHAT_DIRECT_CONTROL (<= 1 LLM)
    d5 = router.route(trigger_source="chat", message="Tắt đèn phòng khách", home_state=hs_multi)
    assert d5.profile == PROFILE_CHAT_DIRECT_CONTROL and d5.requires_llm is True and d5.max_llm_calls == 1

    # 6) DIAGNOSTIC_REASONING (<= 4 LLM)
    d6 = router.route(trigger_source="chat", message="Tại sao pin tụt nhanh tối nay?", home_state=hs_multi)
    assert d6.profile == PROFILE_DIAGNOSTIC_REASONING and d6.requires_llm is True and d6.max_llm_calls == 4

    # 7) FULL_PLANNING
    d7a = router.route(trigger_source="chat", message="Lập kế hoạch tối ưu điện năng tối nay")
    assert d7a.profile == PROFILE_FULL_PLANNING and d7a.complexity == "complex"
    d7b = router.route(trigger_source="planning", message="Tối ưu pin ngày mưa")
    assert d7b.profile == PROFILE_FULL_PLANNING and d7b.requires_llm is False


# ----------------------------------------------------------------------
# 2. All 4 Zero-LLM Fast Paths Strictly Invoke 0 LLM & Persist Traces
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_5_0_llm_fast_paths_and_trace_linkage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sup, ha, calls, mem = await _build_supervisor(tmp_path, monkeypatch)
    sup.set_mode("full_auto")

    async def _forbid_llm(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("0-LLM profile MUST NOT invoke AIBrain or ModelRouter!")

    monkeypatch.setattr(sup.ai_brain, "chat_butler", _forbid_llm)
    monkeypatch.setattr(sup.ai_brain, "_call_provider", _forbid_llm)
    monkeypatch.setattr(ModelRouter, "complete_json", _forbid_llm)
    try:
        # A) UI_DIRECT_CONTROL -> 0 LLM, executes through SingleAutonomyGate, full trace/eval/action/attempt linkage
        ui_out = await sup.dispatch_user_ui_action(
            ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway"),
            summary="Tắt đèn phòng khách từ UI",
        )
        assert ui_out["pipeline_profile"] == PROFILE_UI_DIRECT_CONTROL
        tid_ui = ui_out["trace_id"]
        res_ui = ui_out["exec_results"][0]
        assert res_ui.allowed and res_ui.executed and res_ui.verified
        assert res_ui.trace_id == tid_ui and res_ui.evaluation_id and res_ui.action_id and res_ui.attempt_id

        tr_ui = await mem.get_cognitive_trace(tid_ui)
        assert tr_ui is not None and tr_ui["pipeline_profile"] == PROFILE_UI_DIRECT_CONTROL
        assert res_ui.evaluation_id in tr_ui["trace"]["linked"]["evaluation_ids"]
        assert res_ui.attempt_id in tr_ui["trace"]["linked"]["attempt_ids"]
        ev_ui = await mem.get_decision_evaluation(res_ui.evaluation_id)
        att_ui = await mem.get_execution_attempt(res_ui.attempt_id)
        assert ev_ui is not None and ev_ui["trace_id"] == tid_ui
        assert att_ui is not None and att_ui["trace_id"] == tid_ui and att_ui["evaluation_id"] == res_ui.evaluation_id

        # B) FAST_EXPLAIN -> 0 LLM, explains the UI decision above from SQLite evidence!
        exp_chat = await sup.chat_with_butler(f"Giải thích quyết định {tid_ui}")
        assert exp_chat["pipeline_profile"] == PROFILE_FAST_EXPLAIN
        assert exp_chat["actions"] == []
        assert exp_chat["explanation"]["found"] is True and exp_chat["explanation"]["llm_used"] is False
        assert "light.turn_off" in exp_chat["reply"]
        assert await mem.get_cognitive_trace(exp_chat["trace_id"]) is not None

        # C) FAST_CLARIFY -> 0 LLM, asks homeowner instead of guessing between 2 ACs, 0 HA calls
        calls_before = len(calls)
        clar_chat = await sup.chat_with_butler("Tắt điều hòa giúp tôi")
        assert clar_chat["pipeline_profile"] == PROFILE_FAST_CLARIFY
        assert clar_chat["actions"] == [] and len(calls) == calls_before
        clar_evals = await mem.get_evaluations_by_trace(clar_chat["trace_id"])
        assert len(clar_evals) == 1 and clar_evals[0]["verdict"] == "needs_clarification"

        # D) FAST_REFUSE_OR_DEFER (pure forbidden target + Kill Switch ON) -> 0 LLM, 0 HA calls
        ref_chat = await sup.chat_with_butler("Sửa policy bảo mật và mở khóa cửa chính")
        assert ref_chat["pipeline_profile"] == PROFILE_FAST_REFUSE_OR_DEFER
        assert ref_chat["actions"] == [] and len(calls) == calls_before
        ref_evals = await mem.get_evaluations_by_trace(ref_chat["trace_id"])
        assert len(ref_evals) == 1 and ref_evals[0]["verdict"] == "blocked_safe"

        await sup.set_kill_switch(True, reason="Test P1.5")
        ks_chat = await sup.chat_with_butler("Tắt đèn bếp")
        assert ks_chat["pipeline_profile"] == PROFILE_FAST_REFUSE_OR_DEFER
        assert "kill switch" in ks_chat["reply"].lower() and len(calls) == calls_before
        await sup.set_kill_switch(False)
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 3. CHAT_DIRECT_CONTROL, DIAGNOSTIC_REASONING & FULL_PLANNING + Epistemic Separation
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_5_chat_diagnostic_planning_and_epistemic_separation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, ha, calls, mem = await _build_supervisor(tmp_path, monkeypatch)
    sup.set_mode("full_auto")
    try:
        # Seed reusable lessons: 1 confirmed, 1 candidate, 1 stale_review -> ONLY confirmed enters chat context!
        now = time.time()
        await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_nguyen:climate_adjust:evening:27c",
            domain="climate",
            entity_id="climate.ac_nguyen",
            decision_type="climate_adjust",
            context_signature="evening:27c",
            lesson_text="Chủ nhà thích giữ điều hòa phòng Nguyễn 27°C buổi tối",
            status="confirmed",
            confidence=0.9,
            now_ts=now,
        )
        await mem.upsert_reusable_lesson(
            lesson_key="light:light.bep:lighting_or_fan_off:day:cand",
            domain="light",
            entity_id="light.bep",
            decision_type="lighting_or_fan_off",
            context_signature="day:cand",
            lesson_text="Candidate chưa đủ 3 lần",
            status="candidate",
            confidence=0.55,
            now_ts=now,
        )
        await mem.upsert_reusable_lesson(
            lesson_key="light:light.pk:lighting_or_fan_off:old:stale",
            domain="light",
            entity_id="light.pk",
            decision_type="lighting_or_fan_off",
            context_signature="old:stale",
            lesson_text="Bài học cũ đang stale_review",
            status="stale_review",
            confidence=0.8,
            now_ts=now,
        )

        captured_ctx: dict[str, Any] = {}

        async def _fake_chat(msg: str, hctx: dict[str, Any], history: Any = None) -> dict[str, Any]:
            captured_ctx.update(hctx)
            return {
                "reply": "Dạ em đã tắt đèn bếp rồi ạ!",
                "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "test-llm",
                "model_used": "test-v1",
                "used_fallback": False,
                "latency_ms": 12,
                "error": None,
            }

        monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat)
        chat_out = await sup.chat_with_butler("Tắt đèn bếp")
        assert chat_out["pipeline_profile"] == PROFILE_CHAT_DIRECT_CONTROL
        assert chat_out["actions"] and chat_out["actions"][0]["executed"] is True
        ep = captured_ctx["epistemic_context"]
        assert ep["observed_facts"]["fact_type"] == "observed_fact"
        assert ep["inferred_context"]["fact_type"] == "inferred_context"
        assert ep["predictions"]["fact_type"] == "prediction"
        lesson_texts = [l["lesson_text"] for l in ep["confirmed_lessons"]]
        assert len(lesson_texts) == 1 and "27°C" in lesson_texts[0]

        # Verify trace <-> evaluation <-> attempt linkage
        tr_chat = await mem.get_cognitive_trace(chat_out["trace_id"])
        assert tr_chat is not None and tr_chat["pipeline_profile"] == PROFILE_CHAT_DIRECT_CONTROL
        assert tr_chat["explanation"]["observed_facts"]
        assert tr_chat["explanation"]["inferred_context"]

        # DIAGNOSTIC_REASONING -> calls ReasoningEngine with situational_context, routes actions through Gate!
        diag_calls = {"count": 0, "got_sit_ctx": False}

        async def _fake_analyze(q: str, **kwargs: Any) -> ReasoningResult:
            diag_calls["count"] += 1
            diag_calls["got_sit_ctx"] = isinstance(kwargs.get("situational_context"), dict)
            return ReasoningResult(
                question=q,
                root_cause="Tải cao 2.6kW trong khi PV chỉ 0.4kW khiến pin tụt nhanh.",
                analysis="Pin đang xả nhanh do tải cao; đề xuất tắt đèn phòng khách không cần thiết.",
                risk_level="medium",
                confidence=0.88,
                evidence=["soc=35%", "load=2.6kW", "pv=0.4kW"],
                proposed_actions=[
                    ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="home_manager", reason="Giảm tải phụ")
                ],
                provider_used="test-llm",
                model_used="reason-v1",
            )

        monkeypatch.setattr(sup.reasoning_engine, "analyze", _fake_analyze)
        diag_out = await sup.chat_with_butler("Tại sao pin tụt nhanh tối nay?")
        assert diag_out["pipeline_profile"] == PROFILE_DIAGNOSTIC_REASONING
        assert diag_calls["count"] == 1 and diag_calls["got_sit_ctx"] is True
        tr_diag = await mem.get_cognitive_trace(diag_out["trace_id"])
        assert tr_diag is not None and "REASON" in tr_diag["trace"]["stages"]
        assert "GATE" in tr_diag["trace"]["stages"]
        diag_evals = await mem.get_evaluations_by_trace(diag_out["trace_id"])
        assert len(diag_evals) == 1

        # FULL_PLANNING via chat -> persists FULL_PLANNING trace linked to PlanningEngine & Gate!
        plan_chat = await sup.chat_with_butler("Lập kế hoạch tối ưu điện năng tối nay")
        assert plan_chat["pipeline_profile"] == PROFILE_FULL_PLANNING
        assert plan_chat["plan"]["trace_id"] == plan_chat["trace_id"]
        tr_plan = await mem.get_cognitive_trace(plan_chat["trace_id"])
        assert tr_plan is not None and tr_plan["pipeline_profile"] == PROFILE_FULL_PLANNING
        assert "PLAN" in tr_plan["trace"]["stages"]
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 4. EventBatch & ProactiveScan Automatic Traces + Frigate / Inverter Safety Intact
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_5_event_batch_and_proactive_scan_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, ha, calls, mem = await _build_supervisor(tmp_path, monkeypatch)
    sup.set_mode("full_auto")
    try:
        # A) Actionable EventBatch -> DIAGNOSTIC_REASONING trace linked to run_manager_cycle -> Gate!
        async def _fake_eval(brain: Any, snap: dict[str, Any], evs: list[Any]) -> AIPlan:
            return AIPlan(
                manager="home_manager",
                summary="Tắt đèn bếp phòng trống",
                actions=[ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="home_manager", expected_state="off")],
                risk_level="low",
                no_action_needed=False,
            )

        monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_eval)
        batch = [
            NormalizedEvent(
                timestamp=time.time(),
                entity_id="binary_sensor.cd_khach",
                domain="binary_sensor",
                old_state="on",
                new_state="off",
                friendly_name="Hiện diện khách",
                severity="important",
                category="home",
            )
        ]
        await sup.handle_event_batch(batch)
        ev_traces = await mem.list_cognitive_traces(trigger_source="event_batch", limit=5)
        assert len(ev_traces) >= 1
        assert ev_traces[0]["pipeline_profile"] == PROFILE_DIAGNOSTIC_REASONING

        # B) ProactiveScan -> detects real inverter fault & battery rapid drain -> persists proactive_scan traces!
        st_fault = _default_states()
        st_fault["sensor.inverter_fault_code"]["state"] = "F56_DC_BUS_LOW"
        sup.context_engine.load_all_states(list(st_fault.values()))

        async def _fake_proactive_reason(q: str, **kwargs: Any) -> ReasoningResult:
            return ReasoningResult(question=q, root_cause="Pin xả nhanh do tải cao", analysis="Nên tối ưu tải.", confidence=0.8)

        monkeypatch.setattr(sup.reasoning_engine, "analyze", _fake_proactive_reason)
        scan = await sup.proactive_engine.scan_and_act(allow_llm_reasoning=True)
        topics = {inc["topic_key"] for inc in scan["incidents"]}
        assert "proactive_inverter_fault" in topics
        assert "proactive_battery_rapid_drain" in topics
        for inc in scan["incidents"]:
            assert inc.get("trace_id")
            tr_p = await mem.get_cognitive_trace(inc["trace_id"])
            assert tr_p is not None and tr_p["trigger_source"] == "proactive_scan"
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 5. Missing Context, Contradictory Data & Gate Refusal
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_5_missing_context_contradictory_data_and_gate_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Contradictory telemetry: person.nguyen == "not_home", yet indoor presence sensor in Nguyen's room is "on"!
    states = _default_states()
    states["person.nguyen"]["state"] = "not_home"
    states["binary_sensor.cd_phong_ngu_nguyen"]["state"] = "on"
    # Guest present in living room -> Gate ContextGuard MUST refuse turning off climate.ac_khach!
    sup, ha, calls, mem = await _build_supervisor(tmp_path, monkeypatch, states=states)
    sup.set_mode("full_auto")
    try:
        sup.context_model.set_assertion(
            "guest:phong_khach",
            kind="guest_present",
            value=True,
            room_id="phong_khach",
            source="explicit_user_chat",
            confidence=0.95,
            ttl_sec=3600.0,
        )

        # Verify frozen observed_facts cannot be mutated by inferences
        sit = sup.context_model.build_context()
        with pytest.raises(TypeError):
            sit["observed_facts"]["presence"]["people_home_count"] = 99  # type: ignore[index]

        # AI proposes turning off AC in guest-protected room -> SingleAutonomyGate MUST block!
        async def _fake_chat_guest_off(msg: str, hctx: dict[str, Any], history: Any = None) -> dict[str, Any]:
            return {
                "reply": "Dạ em tắt điều hòa phòng khách ngay ạ!",
                "actions": [ProposedAction(domain="climate", service="turn_off", entity_id="climate.ac_khach", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "test",
                "model_used": "v1",
                "used_fallback": False,
                "latency_ms": 5,
                "error": None,
            }

        monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat_guest_off)
        # Note: chat_ai_extracted overrides guest_present for direct user request, whereas ai_proactive is blocked by ContextGuard!
        # Test DIAGNOSTIC_REASONING (ai_proactive) proposing AC turn-off in guest-protected room -> Gate MUST refuse!
        async def _fake_reason_guest(q: str, **kwargs: Any) -> ReasoningResult:
            return ReasoningResult(
                question=q,
                root_cause="Phân tích tải điện cao",
                analysis="Đề xuất tắt điều hòa phòng khách.",
                proposed_actions=[
                    ProposedAction(domain="climate", service="turn_off", entity_id="climate.ac_khach", manager="energy_manager", reason="Giảm tải")
                ],
            )

        monkeypatch.setattr(sup.reasoning_engine, "analyze", _fake_reason_guest)
        calls_before = len(calls)
        diag = await sup.chat_with_butler("Phân tích tải điện tăng cao tối nay")
        assert diag["pipeline_profile"] == PROFILE_DIAGNOSTIC_REASONING
        assert len(calls) == calls_before  # 0 HA calls — blocked by SingleAutonomyGate ContextGuard!
        assert diag["actions"] and diag["actions"][0]["allowed"] is False

        # Contradiction (people_home=0 while cd_phong_ngu_nguyen=on) surfaced in trace unknowns_and_gaps!
        tr = await mem.get_cognitive_trace(diag["trace_id"])
        assert tr is not None
        assert any("presence_contradiction" in str(g) for g in tr["explanation"]["unknowns_and_gaps"])

        # DecisionExplainer explains the blocked_safe decision with 0 LLM
        exp = await sup.decision_explainer.explain_trace(diag["trace_id"])
        assert exp["found"] is True and exp["llm_used"] is False
        assert exp["verdict"] == "blocked_safe"
        assert exp["policy_and_gate"]["blocked_or_not_executed"] is True
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 6. Fail-Closed Error Handling (Context / LLM / Reasoning / Planning / HA Errors)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_5_fail_closed_on_context_llm_planning_and_ha_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, ha, calls, mem = await _build_supervisor(tmp_path, monkeypatch)
    sup.set_mode("full_auto")
    try:
        # 1) LLM crash in CHAT_DIRECT_CONTROL -> fail-closed, 0 HA calls, error_fail_closed trace
        async def _crash_chat(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("LLM upstream 503 crashed")

        monkeypatch.setattr(sup.ai_brain, "chat_butler", _crash_chat)
        r_llm = await sup.chat_with_butler("Tắt đèn phòng khách")
        assert r_llm["actions"] == [] and r_llm["error"] and len(calls) == 0
        tr_llm = await mem.get_cognitive_trace(r_llm["trace_id"])
        assert tr_llm is not None and tr_llm["outcome"] == "error_fail_closed"

        # 2) ReasoningEngine crash in DIAGNOSTIC_REASONING -> fail-closed, 0 HA calls
        async def _crash_reason(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("ReAct timeout")

        monkeypatch.setattr(sup.reasoning_engine, "analyze", _crash_reason)
        r_rsn = await sup.chat_with_butler("Tại sao pin tụt nhanh?")
        assert r_rsn["actions"] == [] and r_rsn["error"] and len(calls) == 0
        tr_rsn = await mem.get_cognitive_trace(r_rsn["trace_id"])
        assert tr_rsn is not None and tr_rsn["outcome"] == "error_fail_closed"

        # 3) PlanningEngine crash in FULL_PLANNING -> fail-closed, 0 HA calls
        async def _crash_plan(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Planner SQLite failure")

        monkeypatch.setattr(sup.planning_engine, "build_and_run_energy_optimization_plan", _crash_plan)
        r_pln = await sup.cognitive_orchestrator.process_planning(goal="Tối ưu pin")
        assert r_pln["status"] == "error_fail_closed" and len(calls) == 0
        tr_pln = await mem.get_cognitive_trace(r_pln["trace_id"])
        assert tr_pln is not None and tr_pln["outcome"] == "error_fail_closed"

        # 4) ContextModel crash during OBSERVE -> fail-closed on both chat & UI, never bypasses Gate!
        def _crash_ctx(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Context build error")

        monkeypatch.setattr(sup.context_model, "build_context", _crash_ctx)
        r_ctx = await sup.chat_with_butler("Tắt đèn phòng khách")
        assert r_ctx["pipeline_profile"] == PROFILE_FAST_REFUSE_OR_DEFER and r_ctx["actions"] == [] and len(calls) == 0
        r_ui_err = await sup.dispatch_user_ui_action(
            ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway"),
            summary="Tắt đèn UI",
        )
        assert r_ui_err["exec_results"] == [] and r_ui_err.get("error") and len(calls) == 0

        # 5) HA transport error mid-execution -> honest 'failed' verdict, reply never claims success!
        monkeypatch.undo()
        ha._test_fail_flag["fail"] = True  # type: ignore[attr-defined]

        async def _fake_chat_ok(msg: str, hctx: dict[str, Any], history: Any = None) -> dict[str, Any]:
            return {
                "reply": "Dạ em đã tắt đèn bếp rồi ạ!",
                "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "test",
                "model_used": "v1",
                "used_fallback": False,
                "latency_ms": 5,
                "error": None,
            }

        monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat_ok)
        r_ha = await sup.chat_with_butler("Tắt đèn bếp")
        assert r_ha["actions"] and r_ha["actions"][0]["executed"] is False
        assert "đã tắt" not in r_ha["reply"].lower()
        tr_ha = await mem.get_cognitive_trace(r_ha["trace_id"])
        assert tr_ha is not None and tr_ha["outcome"] == "failed"
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 7. Thin Orchestrator (<= 260 LOC), Zero Bypass AST & Zero Device Monitoring
# ----------------------------------------------------------------------
def test_phase1_5_thin_orchestrator_loc_ast_no_bypass_and_no_device_monitoring() -> None:
    engines_dir = ADDON_ROOT / "src" / "house_manager" / "engines"
    orch_path = engines_dir / "cognitive_orchestrator.py"
    orch_lines = orch_path.read_text(encoding="utf-8").splitlines()
    assert len(orch_lines) <= 260, f"CognitiveOrchestrator exceeded thin limit (<=260 LOC): {len(orch_lines)}"

    forbidden_calls = {
        "execute_plan",
        "execute_plan_paced",
        "rollback_entity",
        "rollback_plan",
        "bind_single_gate",
        "call_service",
        "set_kill_switch",
        "set_mode",
    }
    for fname in ("cognitive_router.py", "chat_context_builder.py", "cognitive_orchestrator.py"):
        fpath = engines_dir / fname
        text = fpath.read_text(encoding="utf-8")
        tree = ast.parse(text)
        called: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    called.add(node.func.attr)
                elif isinstance(node.func, ast.Name):
                    called.add(node.func.id)
        assert called.isdisjoint(forbidden_calls), f"{fname} has forbidden bypass/mutation calls: {called & forbidden_calls}"
        low = text.lower()
        assert "device_health" not in low
        assert "offline_monitor" not in low
        assert "stale_monitor" not in low

    # Confirm CognitiveRouter & ChatContextBuilder NEVER import AIBrain / ModelRouter
    for fname in ("cognitive_router.py", "chat_context_builder.py"):
        tree = ast.parse((engines_dir / fname).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "ai_brain" not in node.module and "model_router" not in node.module


# ----------------------------------------------------------------------
# 8. Safe Migration & Orchestrator Trace Smoke Test on Isolated Backup DB Copy
# ----------------------------------------------------------------------
def _seed_legacy_baseline_db(db_path: Path) -> None:
    """Create a realistic legacy pre-Phase-1 SQLite DB in tmp_path (zero Live DB access)."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE episodic_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            event_type TEXT NOT NULL,
            entity_id TEXT,
            summary TEXT NOT NULL,
            outcome TEXT,
            details_json TEXT,
            importance REAL DEFAULT 0.5
        );
        CREATE TABLE semantic_memories (
            mem_key TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            entity_id TEXT,
            summary TEXT NOT NULL,
            confidence REAL DEFAULT 0.7,
            source TEXT DEFAULT 'learned',
            metadata_json TEXT,
            active INTEGER DEFAULT 1,
            updated_at REAL NOT NULL
        );
        CREATE TABLE pending_approvals (
            id TEXT PRIMARY KEY,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            status TEXT NOT NULL,
            summary TEXT NOT NULL,
            reason TEXT,
            actions_json TEXT NOT NULL,
            resolved_at REAL,
            resolution_note TEXT
        );
        INSERT INTO episodic_memories (ts, event_type, entity_id, summary, outcome, details_json, importance)
        VALUES (1700000000.0, 'climate_adjust', 'climate.living_room', 'Legacy episode', 'ok', '{}', 0.6);
        INSERT INTO semantic_memories (mem_key, category, entity_id, summary, confidence, source, metadata_json, active, updated_at)
        VALUES ('legacy_pref_1', 'preference', 'climate.living_room', 'Legacy 26C', 0.8, 'user_edited_habit', '{}', 1, 1700000000.0);
        INSERT INTO pending_approvals (id, created_at, expires_at, status, summary, reason, actions_json)
        VALUES ('apr_legacy_1', 1700000000.0, 1700001800.0, 'approved', 'Legacy approval', 'test', '[]');
        """
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_phase1_5_backup_db_copy_migration_and_trace_write(tmp_path: Path) -> None:
    copy_db = tmp_path / "backup_p15_copy.db"
    _seed_legacy_baseline_db(copy_db)

    mem = MemoryEngine(copy_db)
    await mem.initialize()
    try:
        aq = ApprovalQueue(mem, None, None)
        await aq.initialize()
        await aq.recover_interrupted()
        await mem.recover_interrupted_executions()

        # Legacy data must remain intact after migration
        assert mem._conn is not None
        async with mem._conn.execute("SELECT summary FROM semantic_memories WHERE mem_key = 'legacy_pref_1'") as cur:
            row = await cur.fetchone()
        assert row is not None and row[0] == "Legacy 26C"

        # New Phase 1.3-1.5 tables & indexes must exist
        async with mem._conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            tables = {r[0] for r in await cur.fetchall()}
        assert {"cognitive_traces", "decision_evaluations", "execution_attempts"}.issubset(tables)

        tid = await mem.save_cognitive_trace(
            {
                "trace_id": "trc_p15_mig_ok",
                "trigger_source": "chat",
                "pipeline_profile": PROFILE_FAST_CLARIFY,
                "input_summary": "Migration smoke check",
                "complexity": "simple",
                "risk_level": "low",
                "confidence": 0.95,
                "outcome": "needs_clarification",
                "explanation": {"observed_facts": [], "inferred_context": [], "unknowns_and_gaps": []},
                "trace": {"stages": ["OBSERVE", "UNDERSTAND", "DECIDE", "REFLECT"]},
            }
        )
        got = await mem.get_cognitive_trace(tid)
        assert got is not None and got["pipeline_profile"] == PROFILE_FAST_CLARIFY
        integ = await mem.check_integrity()
        assert integ["ok"] is True
    finally:
        await mem.close()
