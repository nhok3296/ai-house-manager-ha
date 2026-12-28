"""Phase 3-5 Deep Behavioral Validation & Gap Closure E2E Tests.

Uses isolated tmp_path SQLite databases and mocked HA/LLM transports.
NEVER reads, writes, or migrates the Live DB and NEVER sends real HA commands.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import time
from pathlib import Path
from typing import Any

import pytest

from house_manager.api.cognitive_routes import AuthPrincipal
from house_manager.engines.conversation_task_tracker import ConversationTaskTracker, UNIFIED_PIPELINE_STAGES
from house_manager.engines.predictive_engine import PredictiveEngine
from house_manager.engines.self_evaluation import CausalOverrideAnalyzer
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor as _base_make_supervisor


class _MockHARest:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.states: dict[str, dict[str, Any]] = {
            "climate.living_room": {"entity_id": "climate.living_room", "state": "cool", "attributes": {"temperature": 25}},
        }

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((domain, service, dict(data)))
        eid = str(data.get("entity_id") or "")
        if eid and service == "turn_off":
            self.states[eid] = {"entity_id": eid, "state": "off", "attributes": {}}
        return {"ok": True}

    async def get_state(self, entity_id: str) -> dict[str, Any] | None:
        return self.states.get(entity_id)


async def _make_supervisor(tmp_path: Path, monkeypatch: Any, *, mode: str = "full_auto") -> tuple[Any, _MockHARest]:
    sup, mem, _ = await _base_make_supervisor(tmp_path, monkeypatch)
    await mem.initialize()
    await sup.learning_engine.initialize()
    await sup.predictive_engine.initialize()
    await sup.planning_engine.initialize()
    await sup.family_intelligence.initialize()
    await sup.task_tracker.initialize()
    ha_rest = _MockHARest()
    sup._runtime_mode = mode
    sup.ha_rest = ha_rest
    if hasattr(sup, "action_gateway"):
        sup.action_gateway._ha = ha_rest
    return sup, ha_rest


@pytest.mark.asyncio
async def test_solar_optimization_predict_plan_recalc_execute_and_observe(tmp_path: Path, monkeypatch: Any) -> None:
    sup, ha_rest = await _make_supervisor(tmp_path, monkeypatch, mode="full_auto")

    # Empty observability must report insufficient_data (never fake positive rates)
    empty_obs = await sup.observability_engine.compute_metrics(window_hours=24)
    assert empty_obs["status"] == "insufficient_data"
    assert empty_obs["cognitive"]["action_success_rate"] is None
    assert empty_obs["planning"]["completion_rate"] is None

    # Scenario: User asks to optimize solar + EV charging
    home_state = {
        "local_hour": 11,
        "energy": {
            "enabled": True,
            "pv_power_kw": 4.2,
            "pv_power_w": 4200.0,
            "load_power_kw": 1.1,
            "load_power_w": 1100.0,
            "battery_soc_pct": 82.0,
            "battery_flow": "discharging",
            "ev_connected": True,
            "ev_soc_pct": 40.0,
        },
        "anomalies": {
            "ac_in_empty_rooms": [
                {"entity_id": "climate.living_room", "name": "AC Phòng Khách", "room": "Phòng khách", "hvac_mode": "cool"}
            ]
        },
        "device_counts": {"climates": {"on_entities": [{"entity_id": "climate.living_room", "name": "AC Phòng Khách", "hvac_mode": "cool", "setpoint": 25}]}},
        "rooms": {},
        "data_freshness": {"ha_connected": True, "is_stale_snapshot": False},
    }
    sup.context_engine.update_house_profile(
        {"energy": {"enabled": True, "pv_power": "sensor.pv", "load_power": "sensor.load", "battery_soc": "sensor.soc"}}
    )
    sup.context_engine.load_all_states(
        [
            {"entity_id": "climate.living_room", "state": "cool", "attributes": {"temperature": 25}},
            {"entity_id": "sensor.pv", "state": "4200", "attributes": {"unit_of_measurement": "W"}},
            {"entity_id": "sensor.load", "state": "1100", "attributes": {"unit_of_measurement": "W"}},
            {"entity_id": "sensor.soc", "state": "82", "attributes": {"unit_of_measurement": "%"}},
        ]
    )
    sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]

    res = await sup.cognitive_orchestrator.process_request(
        "planning",
        {"goal": "Tối ưu sử dụng điện mặt trời và sạc EV", "home_state": home_state, "execute": True},
        owner_id="owner_alice",
    )
    assert res["structured_plan_id"]
    assert res["predictions"]["solar_production"]["epistemic_kind"] == "prediction"
    assert res["predictions"]["battery_soc"]["predicted_value"] is not None
    assert res["predictions"]["ev_charging_demand"]["predicted_value"] is not None
    # Governed execution: either executed immediately or queued for owner approval (never bypassed)
    if res.get("pending_approval"):
        app_res = await sup.approval_queue.approve(res["pending_approval"]["id"])
        assert app_res["ok"] is True
    assert len(ha_rest.calls) >= 1

    # Verify structured plan persisted with ownership & can be recalculated when conditions change
    plans = await sup.planning_engine.list_structured_plans(horizon="short_term")
    assert len(plans) >= 1
    assert plans[0]["owner_id"] == "owner_alice"

    recalc = await sup.planning_engine.recalculate_plan(
        res["structured_plan_id"],
        new_inputs={"pv_power_kw": 0.4, "load_power_kw": 2.5, "battery_soc_pct": 28.0},
        reason="cloud_cover_pv_drop",
        progress=0.5,
    )
    assert recalc["updated"] is True
    assert len(recalc["recalculation_history"]) >= 2

    # Verify observability reflects real trace, prediction, and plan counts
    obs = await sup.observability_engine.compute_metrics(window_hours=24)
    assert obs["status"] == "ok"
    assert obs["cognitive"]["trace_count"] >= 1
    assert obs["predictions"]["total"] >= 4
    assert obs["planning"]["structured_plan_count"] >= 1

    # Verify trace stages include RETRIEVE_MEMORY, PREDICT, PLAN, EVALUATE, REFLECT
    traces = await sup.memory_engine.list_cognitive_traces(limit=5)
    assert len(traces) >= 1
    tr_data = traces[0].get("trace") or {}
    stages = tr_data.get("stages") or []
    for st in ("OBSERVE", "RETRIEVE_MEMORY", "PREDICT", "PLAN", "EVALUATE", "REFLECT"):
        assert st in stages
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_predictive_insufficient_data_corrupt_inputs_and_restart_calibration(tmp_path: Path, monkeypatch: Any) -> None:
    sup, _ = await _make_supervisor(tmp_path, monkeypatch)
    pe = sup.predictive_engine

    # Missing inputs -> insufficient_data
    miss = await pe.generate_prediction("solar_production", inputs={"pv_power_w": 1500})
    assert miss["evaluation_status"] == "insufficient_data"
    assert miss["data_quality"] == "insufficient_data"
    assert miss["predicted_value"] is None
    assert miss["confidence"] == 0.0

    # Corrupt / non-numeric sensor string -> insufficient_data (never crashes)
    bad = await pe.generate_prediction("battery_soc", inputs={"battery_soc_pct": "unavailable", "load_power_w": 500})
    assert bad["evaluation_status"] == "insufficient_data"
    assert bad["predicted_value"] is None

    # Valid forecast + actuals -> calibration bias persists across restart
    ok_pred = await pe.generate_prediction("household_consumption", inputs={"load_power_w": 1000.0}, horizon_sec=3600.0)
    assert ok_pred["evaluation_status"] == "pending"
    act = await pe.record_actual(ok_pred["prediction_id"], actual_observed=1400.0)
    assert act["evaluated"] is True
    assert act["prediction_error"] == pytest.approx(400.0)
    bias_before = pe._calibration_bias.get("household_consumption", 0.0)
    assert bias_before > 0.0

    # Simulate restart with new PredictiveEngine on same DB
    pe2 = PredictiveEngine(sup.memory_engine)
    await pe2.initialize()
    assert pe2._calibration_bias.get("household_consumption", 0.0) == pytest.approx(bias_before)
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_proactive_dedup_and_rejection_suppression_no_infinite_repeat(tmp_path: Path, monkeypatch: Any) -> None:
    sup, _ = await _make_supervisor(tmp_path, monkeypatch)

    hs = {
        "local_hour": 13,
        "anomalies": {
            "ac_in_empty_rooms": [
                {"entity_id": "climate.guest", "name": "AC Khách", "room": "Phòng khách", "hvac_mode": "cool", "runtime_minutes": 35}
            ]
        },
        "energy": {},
        "presence": {},
        "device_counts": {},
        "data_freshness": {"ha_connected": True},
    }

    # First scan emits and records proposal
    r1 = await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=1000.0, allow_llm_reasoning=False)
    assert r1["handled_count"] == 1
    assert r1["suppressed_count"] == 0

    # Immediate second scan within cooldown must suppress via dedup
    r2 = await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=1060.0, allow_llm_reasoning=False)
    assert r2["handled_count"] == 0
    assert r2["suppressed_count"] == 1
    assert r2["suppressed"][0]["reason"] == "cooldown"

    # Simulate owner rejection via LearningEngine -> suppressed even after cooldown expires
    sup.learning_engine.is_suggestion_suppressed = lambda topic, eid=None: asyncio.sleep(0, result=True)  # type: ignore[method-assign]
    r3 = await sup.proactive_engine.scan_and_act(home_state=hs, now_ts=99999.0, allow_llm_reasoning=False)
    assert r3["handled_count"] == 0
    assert r3["suppressed"][0]["reason"] == "user_rejected_history"

    stats = sup.proactive_engine.get_proactive_stats()
    assert stats["total"] == 3
    assert stats["suppressed_count"] == 2
    assert stats["suppression_rate"] == pytest.approx(2 / 3, rel=1e-3)
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_family_isolation_ownership_recurrence_and_reminders(tmp_path: Path, monkeypatch: Any) -> None:
    sup, _ = await _make_supervisor(tmp_path, monkeypatch)
    fam = sup.family_intelligence

    alice = AuthPrincipal("alice", "admin", frozenset({"read", "write"}), "token", "human", human_verified=True, human_id="alice")
    bob = AuthPrincipal("bob", "member", frozenset({"read", "write"}), "token", "human", human_verified=True, human_id="bob")
    svc = AuthPrincipal("ha_svc", "service", frozenset({"read"}), "service_token", "service", service_verified=True, human_verified=False)

    p_alice = await fam.create_item(
        alice,
        visibility="personal",
        category="health_reminder",
        title="Uống vitamin buổi sáng",
        due_date="2026-12-28T08:00:00+00:00",
        reminder_at="2026-12-28T07:30:00+00:00",
        recurrence="daily",
    )
    shared = await fam.create_item(
        alice,
        visibility="shared_family",
        category="chore",
        title="Kiểm tra lọc gió điều hòa",
        assigned_to="bob",
        due_date="2026-12-29T09:00:00+00:00",
    )

    # Bob and Service Principal cannot see Alice's personal item
    bob_list = await fam.list_items(bob)
    assert all(i["item_id"] != p_alice["item_id"] for i in bob_list["items"])
    assert any(i["item_id"] == shared["item_id"] for i in bob_list["items"])

    svc_list = await fam.list_items(svc)
    assert all(i["visibility"] == "shared_family" for i in svc_list["items"])
    with pytest.raises(PermissionError):
        await fam.complete_item(bob, p_alice["item_id"])
    with pytest.raises(PermissionError):
        await fam.create_item(svc, visibility="shared_family", category="note", title="nope")

    # Due reminders isolation
    due_alice = await fam.list_due_reminders(alice, now_iso="2026-12-28T08:00:00+00:00")
    assert len(due_alice["items"]) == 1
    due_bob = await fam.list_due_reminders(bob, now_iso="2026-12-28T08:00:00+00:00")
    assert len(due_bob["items"]) == 0

    # Completing recurring task spawns next occurrence and preserves history
    comp = await fam.complete_item(alice, p_alice["item_id"], note="Đã uống")
    assert comp["status"] == "completed"
    assert comp["next_recurring_item_id"] is not None
    alice_items = await fam.list_items(alice, visibility="personal")
    assert len(alice_items["items"]) == 2
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_conversation_task_continuation_across_restart_and_single_override_safety(tmp_path: Path, monkeypatch: Any) -> None:
    sup, _ = await _make_supervisor(tmp_path, monkeypatch)

    tracker1 = ConversationTaskTracker(sup.memory_engine)
    await tracker1.initialize()
    tracker1.start_or_update_task(
        "sess_solar_1",
        intent="solar_ev_plan",
        known_slots={"ev_connected": True},
        missing_slots=["target_soc", "departure_time"],
        total_steps=2,
    )
    prompt = tracker1.build_clarification_prompt("sess_solar_1")
    assert prompt is not None and "target_soc" in prompt
    missing_part = prompt.split(":", 1)[1]
    assert "ev_connected" not in missing_part
    await tracker1.persist_task("sess_solar_1")

    # Simulate restart: new ConversationTaskTracker instance loads persisted task
    tracker2 = ConversationTaskTracker(sup.memory_engine)
    await tracker2.initialize()
    recovered = tracker2.get_task("sess_solar_1")
    assert recovered is not None
    assert recovered["known_slots"]["ev_connected"] is True
    assert recovered["status"] == "awaiting_clarification"

    # Follow-up turn provides missing slots and completes step
    tracker2.start_or_update_task("sess_solar_1", intent="solar_ev_plan", known_slots={"target_soc": 80, "departure_time": "07:00"})
    done = tracker2.record_step_outcome("sess_solar_1", step_ok=True, verified=False)
    assert done["status"] == "in_progress"
    done2 = tracker2.record_step_outcome("sess_solar_1", step_ok=True, verified=True)
    assert done2["status"] == "completed_verified"

    # Single override NEVER becomes a durable confirmed lesson
    from house_manager.engines.self_evaluation import PROVENANCE_USER_MANUAL_CONFIRMED, SourceClassification

    analyzer = CausalOverrideAnalyzer()
    single = analyzer.analyze_override(
        {"decision_type": "climate_adjust", "verdict": "success", "verified": True, "ts": 1000.0, "entity_id": "climate.living_room", "expected_state": "26", "command_origin": "ai_proactive"},
        entity_id="climate.living_room",
        new_state="24",
        before_state="26",
        ai_after_state="26",
        source_classification=SourceClassification(
            source=PROVENANCE_USER_MANUAL_CONFIRMED,
            confidence=0.95,
            evidence=("lovelace_ui", "user_id=u1"),
            user_id="u1",
            channel="lovelace_ui",
        ),
        override_ts=1120.0,
    )
    assert single.is_confirmed_opposition is True
    from house_manager.engines.self_evaluation import MIN_CAUSAL_DISTINCT_DAYS, MIN_CAUSAL_OCCURRENCES

    assert MIN_CAUSAL_OCCURRENCES >= 3
    assert MIN_CAUSAL_DISTINCT_DAYS >= 2
    await sup.memory_engine.close()
