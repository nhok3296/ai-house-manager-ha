"""Slice 2.3B regression suite: AIBrain, ReasoningEngine & PlanningEngine provenance awareness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.memory_context_adapter import summarize_memory_context_provenance
from house_manager.engines.planning_engine import PlanningEngine
from house_manager.engines.reasoning_engine import ReasoningEngine


def _sample_memory_context() -> dict[str, Any]:
    return {
        "active_owner_assertions": [
            {
                "memory_id": "oas:1",
                "entity_id": "climate.ac_master",
                "value": "27.0",
                "provenance_source": "manual_owner_api",
                "freshness": "active_durable",
                "provenance_tier": 1,
            },
            {
                "memory_id": "oas:exp",
                "entity_id": "climate.ac_master",
                "value": "21.0",
                "status": "expired",
                "freshness": "expired",
                "provenance_tier": 1,
            },
        ],
        "verified_habits_and_lessons": [
            {
                "memory_id": "sem:habit:climate.ac_master:evening",
                "entity_id": "climate.ac_master",
                "value": "26.5",
                "provenance_source": "user_edited_habit",
                "freshness": "owner_verified",
                "provenance_tier": 2,
            },
            {
                "memory_id": "lsn:stale_1",
                "entity_id": "climate.ac_master",
                "value": "Old stale",
                "freshness": "stale_review",
                "is_stale": True,
                "provenance_tier": 2,
            },
        ],
        "behavioral_clean_evidence": [
            {
                "memory_id": "agg:1",
                "entity_id": "climate.ac_living",
                "value": "25.0",
                "provenance_source": "user_manual_confirmed",
                "freshness": "clean_vote",
                "provenance_tier": 3,
            }
        ],
        "legacy_memories": [
            {
                "memory_id": "sem:legacy_1",
                "entity_id": "climate.ac_living",
                "value": "Legacy 24.0 Bearer supersecret999",
                "provenance_source": None,
                "freshness": "legacy_unverified",
                "provenance_tier": 4,
            }
        ],
        "open_conflicts": [
            {
                "conflict_id": "cnf_1",
                "entity_id": "climate.ac_master",
                "left_value": "26.5",
                "left_provenance": "user_edited_habit",
                "right_value": "27.0",
                "right_provenance": "manual_owner_api",
                "status": "open",
            }
        ],
    }


def test_23b_provenance_classifier_separates_tiers_stale_conflicts_and_inactive() -> None:
    view = summarize_memory_context_provenance(_sample_memory_context())
    assert [x["value"] for x in view["active_owner_assertions"]] == ["27.0"]
    assert [x["value"] for x in view["verified_habits_and_lessons"]] == ["26.5"]
    assert [x["value"] for x in view["behavioral_clean_evidence"]] == ["25.0"]
    assert view["behavioral_clean_evidence"][0]["is_owner_preference"] is False
    assert [x["memory_id"] for x in view["stale_memories"]] == ["lsn:stale_1"]
    assert view["stale_memories"][0]["stale_do_not_treat_as_current_fact"] is True
    assert len(view["legacy_memories"]) == 1 and view["legacy_memories"][0]["unverified_legacy"] is True
    assert "supersecret999" not in str(view["legacy_memories"])
    assert len(view["open_conflicts"]) == 1 and view["open_conflicts"][0]["unresolved"] is True
    assert view["protected_entities"] == ["climate.ac_master"]
    assert view["conflicted_entities"] == ["climate.ac_master"]

    # Missing/corrupt memory_context fails safely
    empty_view = summarize_memory_context_provenance(None)
    assert empty_view["active_owner_assertions"] == []
    assert empty_view["open_conflicts"] == []


@pytest.mark.asyncio
async def test_23b_ai_brain_receives_structured_memory_provenance() -> None:
    brain = AIBrain()
    captured: dict[str, Any] = {}

    async def _fake_call(provider: str, sys_p: str, usr_p: str):
        captured["sys_prompt"] = sys_p
        captured["payload"] = json.loads(usr_p)
        return ('{"reply":"Dạ em đã kiểm tra ạ.","actions":[],"verify_camera":null}', "test-model")

    brain._call_provider = _fake_call  # type: ignore[method-assign]
    res = await brain.chat_butler(
        "Điều hòa phòng ngủ đang đặt sao em?",
        {"memory_context": _sample_memory_context()},
    )
    assert res["error"] is None
    assert "memory_provenance" in captured["payload"]
    mp = captured["payload"]["memory_provenance"]
    assert mp["active_owner_assertions"][0]["value"] == "27.0"
    assert mp["stale_memories"][0]["stale_do_not_treat_as_current_fact"] is True
    assert mp["open_conflicts"][0]["unresolved"] is True
    assert "active_owner_assertions" in captured["sys_prompt"]
    assert "open_conflicts" in captured["sys_prompt"]


@pytest.mark.asyncio
async def test_23b_reasoning_engine_provenance_and_fallback_conflict_preservation() -> None:
    class _StubTools:
        _sup = None

        async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": True,
                "data": {
                    "data_freshness": {"ha_connected": True, "is_stale_snapshot": False},
                    "presence": {},
                    "exact_counts": {},
                    "energy": {},
                    "anomalies": {},
                },
            }

        def list_specs(self) -> list[dict[str, Any]]:
            return []

    captured_req: dict[str, Any] = {}

    class _FakeRouter:
        async def complete_json(self, **kwargs):
            captured_req["system_prompt"] = kwargs.get("system_prompt", "")
            captured_req["payload"] = json.loads(kwargs.get("user_payload", "{}"))
            return {"ok": False, "error": "offline", "parsed": None}

    re_eng = ReasoningEngine(_StubTools(), _FakeRouter(), max_steps=1)  # type: ignore[arg-type]
    res = await re_eng.analyze(
        "Tại sao điều hòa phòng ngủ đang đặt 27 độ?",
        extra_context={"memory_context": _sample_memory_context()},
    )
    assert "memory_provenance" in captured_req["payload"]
    assert captured_req["payload"]["memory_provenance"]["active_owner_assertions"][0]["value"] == "27.0"
    assert "open_conflicts" in captured_req["system_prompt"]
    assert res.deterministic_fallback is True
    assert any("unresolved_memory_conflict:climate.ac_master:26.5vs27.0" in e for e in res.evidence)
    assert any("stale_memory_excluded:lsn:stale_1" in e for e in res.evidence)
    assert any("26.5" in rec and "27.0" in rec for rec in res.recommendations)


@pytest.mark.asyncio
async def test_23b_planning_engine_protects_owner_asserted_ac_and_handles_missing_memory() -> None:
    class _StubMem:
        _conn = None

    class _StubSup:
        memory_engine = _StubMem()

        def get_home_state(self) -> dict[str, Any]:
            return {}

    pe = PlanningEngine(_StubSup())
    hs = {
        "data_freshness": {"ha_connected": True, "is_stale_snapshot": False},
        "energy": {"pv_power_kw": 0.5, "load_power_kw": 2.0, "battery_soc_pct": 30.0, "battery_flow": "discharging", "prediction": {"soc_fresh": True}},
        "anomalies": {"ac_in_empty_rooms": []},
        "device_counts": {
            "climates": {
                "on_entities": [
                    {"entity_id": "climate.ac_master", "name": "AC Master", "hvac_mode": "cool", "setpoint": 26.0, "room_id": "master"},
                    {"entity_id": "climate.ac_living", "name": "AC Living", "hvac_mode": "cool", "setpoint": 25.0, "room_id": "living"},
                ]
            }
        },
        "rooms": {"master": {"occupancy_status": "occupied"}, "living": {"occupancy_status": "occupied"}},
        "memory_context": _sample_memory_context(),
    }

    plan = await pe.build_and_run_energy_optimization_plan(home_state=hs, execute=False, record_trace=False)
    # climate.ac_master has active owner_assertion / open_conflict -> protected from auto setpoint bump;
    # climate.ac_living has only behavioral/legacy -> eligible for safe 1C eco bump.
    act_eids = [a.entity_id for a in plan["actions"]]
    assert "climate.ac_master" not in act_eids
    assert act_eids == ["climate.ac_living"]
    assert any(s.get("step") == 3.2 for s in plan["steps"])

    # Missing memory_context does NOT break planning or weaken safety
    hs_no_mem = {k: v for k, v in hs.items() if k != "memory_context"}
    plan2 = await pe.build_and_run_energy_optimization_plan(home_state=hs_no_mem, execute=False, record_trace=False)
    assert len(plan2["actions"]) == 2
