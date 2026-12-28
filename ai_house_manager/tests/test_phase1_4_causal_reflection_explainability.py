"""Phase 1.4 Tests — Reflection, 6-Source Causal Attribution, 5-Type Confounders & 0-LLM Explainability."""

from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionExecutionResult, ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.self_evaluation import (
    DECISION_TYPE_CONFOUNDERS,
    PROVENANCE_AI_SELF,
    PROVENANCE_EXTERNAL_INTEGRATION,
    PROVENANCE_HA_AUTOMATION,
    PROVENANCE_UNKNOWN,
    PROVENANCE_USER_MANUAL_CONFIRMED,
    PROVENANCE_USER_ORIGIN_UNVERIFIED,
    VALID_PROVENANCE_SOURCES,
    CausalOverrideAnalyzer,
    DecisionExplainer,
    SelfEvaluator,
    StateChangeSourceClassifier,
)
from house_manager.engines.supervisor import Supervisor


def _ict_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    try:
        tz: datetime.tzinfo = ZoneInfo("Asia/Ho_Chi_Minh")
    except ZoneInfoNotFoundError:
        tz = datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")
    return datetime.datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()


# ----------------------------------------------------------------------
# 1. Exact 6 Provenance Sources & Conflicting/Missing Fail-Safe
# ----------------------------------------------------------------------
def test_phase1_4_six_provenance_sources_and_conflict_fail_safe() -> None:
    assert len(VALID_PROVENANCE_SOURCES) == 6
    clf = StateChangeSourceClassifier(
        addon_user_id="uid_addon_hm",
        human_user_ids={"uid_nguyen", "uid_vo"},
        integration_user_ids={"uid_tuya_svc"},
    )

    # 1) ai_self: matches known AI context_id, parent_id, addon user_id, or in-flight flag
    c_ai_ctx = clf.classify(
        "light.khach",
        {"state": "off", "context": {"id": "ctx_ai_1", "parent_id": None, "user_id": "uid_other"}},
        known_ai_context_ids={"ctx_ai_1"},
    )
    assert c_ai_ctx.source == PROVENANCE_AI_SELF and not c_ai_ctx.conflict

    c_ai_uid = clf.classify(
        "light.khach",
        {"state": "off", "context": {"id": "ctx_x", "parent_id": None, "user_id": "uid_addon_hm"}},
    )
    assert c_ai_uid.source == PROVENANCE_AI_SELF

    c_ai_flt = clf.classify("light.khach", {"state": "off"}, is_ai_in_flight=True)
    assert c_ai_flt.source == PROVENANCE_AI_SELF

    # 2) user_manual_confirmed: verified UI channel + allowlisted human user_id + parent_id=None
    c_ui = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_u1", "parent_id": None, "user_id": "uid_nguyen"}},
        interaction_evidence={"channel": "lovelace_ui"},
    )
    assert c_ui.source == PROVENANCE_USER_MANUAL_CONFIRMED and c_ui.confidence >= 0.90

    # 2b) user_manual_confirmed: verified physical wall switch with physical_confirmed=True
    c_phys = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_p1", "parent_id": None, "user_id": None}},
        interaction_evidence={"channel": "wall_switch", "physical_confirmed": True},
    )
    assert c_phys.source == PROVENANCE_USER_MANUAL_CONFIRMED and c_phys.confidence >= 0.85

    # 3) user_origin_unverified: user_id != None, parent_id=None WITHOUT direct UI/physical proof!
    # CRITICAL V3.1.2 INVARIANT: user_id alone MUST NEVER classify as user_manual_confirmed!
    c_unver = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_u2", "parent_id": None, "user_id": "uid_nguyen"}},
    )
    assert c_unver.source == PROVENANCE_USER_ORIGIN_UNVERIFIED
    assert c_unver.source != PROVENANCE_USER_MANUAL_CONFIRMED

    # 3b) unlisted user_id even with UI channel -> downgraded to user_origin_unverified
    c_unlisted = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_u3", "parent_id": None, "user_id": "uid_unknown_guest"}},
        interaction_evidence={"channel": "mobile_app"},
    )
    assert c_unlisted.source == PROVENANCE_USER_ORIGIN_UNVERIFIED

    # 4) ha_automation: non-empty parent_id OR recent automation context OR automation_id
    c_auto = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_a2", "parent_id": "ctx_auto_root", "user_id": None}},
    )
    assert c_auto.source == PROVENANCE_HA_AUTOMATION

    c_auto_recent = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_auto_99", "parent_id": None, "user_id": None}},
        recent_automation_context_ids={"ctx_auto_99"},
    )
    assert c_auto_recent.source == PROVENANCE_HA_AUTOMATION

    # 5) external_integration: known integration service account OR integration_domain / hint
    c_ext_uid = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_e1", "parent_id": None, "user_id": "uid_tuya_svc"}},
    )
    assert c_ext_uid.source == PROVENANCE_EXTERNAL_INTEGRATION

    c_ext_dom = clf.classify(
        "climate.ac_nguyen",
        {"state": "cool", "context": {"id": "ctx_e2", "parent_id": None, "user_id": None}},
        interaction_evidence={"integration_domain": "tuya"},
    )
    assert c_ext_dom.source == PROVENANCE_EXTERNAL_INTEGRATION

    # 6) unknown: missing context, unconfirmed physical switch, or UI channel without user_id
    assert clf.classify("light.khach", {"state": "on"}).source == PROVENANCE_UNKNOWN
    assert (
        clf.classify(
            "light.khach",
            {"state": "on", "context": {"id": "ctx_p2", "parent_id": None, "user_id": None}},
            interaction_evidence={"channel": "wall_switch", "physical_confirmed": False},
        ).source
        == PROVENANCE_UNKNOWN
    )

    # 7) Conflicting provenance signals MUST fail safe to unknown (conflict=True), NEVER manual!
    c_conf_1 = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_c1", "parent_id": "ctx_auto_7", "user_id": "uid_nguyen"}},
        interaction_evidence={"channel": "lovelace_ui"},
    )
    assert c_conf_1.source == PROVENANCE_UNKNOWN and c_conf_1.conflict is True

    c_conf_2 = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_c2", "parent_id": None, "user_id": "uid_nguyen"}},
        interaction_evidence={"channel": "lovelace_ui", "integration_domain": "tuya"},
    )
    assert c_conf_2.source == PROVENANCE_UNKNOWN and c_conf_2.conflict is True

    c_conf_3 = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_c3", "parent_id": "ctx_auto_8", "user_id": "uid_tuya_svc"}},
    )
    assert c_conf_3.source == PROVENANCE_UNKNOWN and c_conf_3.conflict is True


# ----------------------------------------------------------------------
# 2. Five Decision-Type Specialized Confounders & Causal Eligibility
# ----------------------------------------------------------------------
def test_phase1_4_five_decision_type_confounders_isolated() -> None:
    assert set(DECISION_TYPE_CONFOUNDERS.keys()) == {
        "climate_adjust",
        "climate_off_empty_room",
        "lighting_or_fan_off",
        "cover_schedule",
        "energy_load_shed",
    }
    analyzer = CausalOverrideAnalyzer()
    clf = StateChangeSourceClassifier(human_user_ids={"uid_nguyen"})
    verified_manual = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_m1", "parent_id": None, "user_id": "uid_nguyen"}},
        interaction_evidence={"channel": "lovelace_ui"},
    )
    assert verified_manual.source == PROVENANCE_USER_MANUAL_CONFIRMED

    base_ts = 1_700_000_000.0
    ov_ts = base_ts + 120.0

    # Test every single confounder across all 5 decision types
    scenarios = [
        (
            "climate_adjust",
            "climate.ac_nguyen",
            "climate.set_temperature",
            "25.0°C",
            "27.0°C",
            "25.0°C",
            "rain_started",  # unrelated confounder must NOT block climate_adjust!
        ),
        (
            "climate_off_empty_room",
            "climate.ac_khach",
            "climate.turn_off",
            "cool",
            "off",
            "cool",
            "rain_started",
        ),
        (
            "lighting_or_fan_off",
            "light.khach",
            "light.turn_off",
            "on",
            "off",
            "on",
            "pv_surplus_or_drop",
        ),
        (
            "cover_schedule",
            "cover.rem_khach",
            "cover.close_cover",
            "open",
            "closed",
            "open",
            "sunset_or_ambient_dark",
        ),
        (
            "energy_load_shed",
            "switch.binh_nong_lanh",
            "switch.turn_off",
            "on",
            "off",
            "on",
            "projector_or_media_started",
        ),
    ]

    for dtype, eid, srv, before_st, ai_after, new_st, unrelated_conf in scenarios:
        eval_doc = {
            "evaluation_id": f"eval_{dtype}",
            "trace_id": f"trc_{dtype}",
            "action_id": f"act_{dtype}",
            "entity_id": eid,
            "action_service": srv,
            "decision_type": dtype,
            "command_origin": "ai_proactive",
            "verdict": "success",
            "verified": 1,
            "expected_state": ai_after,
            "ts": base_ts,
        }

        # Every specialized confounder for this decision_type blocks CONFIRMED_OPPOSITION
        for conf_key in DECISION_TYPE_CONFOUNDERS[dtype]:
            res_conf = analyzer.analyze_override(
                eval_doc,
                entity_id=eid,
                before_state=before_st,
                ai_after_state=ai_after,
                new_state=new_st,
                source_classification=verified_manual,
                confounder_signals={conf_key: True},
                override_ts=ov_ts,
            )
            assert res_conf.status == "CONFOUNDED_NO_LESSON", f"{dtype}/{conf_key} failed"
            assert res_conf.is_confirmed_opposition is False
            assert conf_key in res_conf.active_confounders

        # An unrelated confounder from another decision_type MUST NOT block this decision_type!
        res_clean = analyzer.analyze_override(
            eval_doc,
            entity_id=eid,
            before_state=before_st,
            ai_after_state=ai_after,
            new_state=new_st,
            source_classification=verified_manual,
            confounder_signals={unrelated_conf: True},
            override_ts=ov_ts,
        )
        assert res_clean.status == "CONFIRMED_OPPOSITION", f"{dtype} wrongly confounded by {unrelated_conf}"
        assert res_clean.is_confirmed_opposition is True
        assert res_clean.active_confounders == ()

    # Same-direction temperature change (AI raised 25->26, user raised 26->27) is NOT opposing!
    eval_ac = {
        "evaluation_id": "eval_ac_same",
        "trace_id": "trc_ac_same",
        "entity_id": "climate.ac_nguyen",
        "action_service": "climate.set_temperature",
        "decision_type": "climate_adjust",
        "command_origin": "ai_proactive",
        "verdict": "success",
        "verified": 1,
        "ts": base_ts,
    }
    res_same_dir = analyzer.analyze_override(
        eval_ac,
        entity_id="climate.ac_nguyen",
        before_state="25.0°C",
        ai_after_state="26.0°C",
        new_state="27.0°C",
        source_classification=verified_manual,
        override_ts=ov_ts,
    )
    assert res_same_dir.status == "NOT_OPPOSING"

    # Outside 30-min causal window (>1800s)
    res_late = analyzer.analyze_override(
        eval_ac,
        entity_id="climate.ac_nguyen",
        before_state="25.0°C",
        ai_after_state="27.0°C",
        new_state="25.0°C",
        source_classification=verified_manual,
        override_ts=base_ts + 1900.0,
    )
    assert res_late.status == "OUTSIDE_WINDOW"

    # Follow-up Chat directive is NOT an override
    res_chat = analyzer.analyze_override(
        eval_ac,
        entity_id="climate.ac_nguyen",
        before_state="25.0°C",
        ai_after_state="27.0°C",
        new_state="25.0°C",
        source_classification=verified_manual,
        is_chat_directive=True,
        override_ts=ov_ts,
    )
    assert res_chat.status == "CHAT_NEW_DIRECTIVE"

    # user_direct_ui initial command is NOT an AI autonomous decision -> NOT_ELIGIBLE
    res_ui_orig = analyzer.analyze_override(
        {**eval_ac, "command_origin": "user_direct_ui"},
        entity_id="climate.ac_nguyen",
        before_state="25.0°C",
        ai_after_state="27.0°C",
        new_state="25.0°C",
        source_classification=verified_manual,
        override_ts=ov_ts,
    )
    assert res_ui_orig.status == "NOT_ELIGIBLE"


# ----------------------------------------------------------------------
# 3. Multi-Day Causal Learning (3 Times / 2 Days) & 200-Confirmed Cap
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_4_multi_day_causal_learning_and_confirmed_cap(tmp_path: Path) -> None:
    mem = MemoryEngine(tmp_path / "causal_learning.db")
    await mem.initialize()
    try:
        clf = StateChangeSourceClassifier(human_user_ids={"uid_nguyen"})
        evl = SelfEvaluator(source_classifier=clf, causal_analyzer=CausalOverrideAnalyzer())

        async def _seed_success_eval(idx: int, ts_val: float) -> dict[str, Any]:
            ev_id = await mem.create_decision_evaluation(
                {
                    "evaluation_id": f"eval_ac_{idx}",
                    "trace_id": f"trc_ac_{idx}",
                    "action_id": f"act_ac_{idx}",
                    "entity_id": "climate.ac_nguyen",
                    "action_service": "climate.set_temperature",
                    "decision_type": "climate_adjust",
                    "command_origin": "ai_proactive",
                    "trigger_source": "home_manager",
                    "lifecycle_kind": "executed",
                    "expected_state": "27.0°C",
                    "rationale": "Tăng nhiệt độ tiết kiệm điện ban đêm",
                    "action_success": True,
                    "verified": True,
                    "verdict": "success",
                    "ts": ts_val,
                    "updated_at": ts_val,
                }
            )
            doc = await mem.get_decision_evaluation(ev_id)
            assert doc is not None
            return doc

        # Untrusted provenance (user_id != None without direct UI proof) -> 0 lessons!
        t_unver = _ict_epoch(2026, 12, 20, 22, 0)
        doc_u = await _seed_success_eval(0, t_unver)
        out_u = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=doc_u,
            entity_id="climate.ac_nguyen",
            new_state_obj={
                "state": "cool",
                "attributes": {"temperature": 25.0},
                "context": {"id": "ctx_unv", "parent_id": None, "user_id": "uid_nguyen"},
            },
            before_state="25.0°C",
            ai_after_state="27.0°C",
            override_ts=t_unver + 60.0,
        )
        assert out_u["source_classification"]["source"] == PROVENANCE_USER_ORIGIN_UNVERIFIED
        assert out_u["causal_result"]["status"] == "INSUFFICIENT_PROVENANCE"
        assert out_u["lesson_outcome"]["recorded"] is False
        assert await mem.export_reusable_lessons() == []
        # Verdict remains 'success' (never flipped on insufficient provenance)
        doc_u_after = await mem.get_decision_evaluation("eval_ac_0")
        assert doc_u_after is not None and doc_u_after["verdict"] == "success"
        assert doc_u_after["causal_override_status"] == "insufficient_provenance"

        # Confounded override (guest_present=True) -> 0 lessons & verdict stays 'success'!
        t_conf = _ict_epoch(2026, 12, 20, 22, 30)
        doc_c = await _seed_success_eval(1, t_conf)
        out_c = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=doc_c,
            entity_id="climate.ac_nguyen",
            new_state_obj={
                "state": "cool",
                "attributes": {"temperature": 25.0},
                "context": {"id": "ctx_cnf", "parent_id": None, "user_id": "uid_nguyen"},
            },
            interaction_evidence={"channel": "lovelace_ui"},
            before_state="25.0°C",
            ai_after_state="27.0°C",
            live_context={"inferred_context": {"guest_present": True}},
            override_ts=t_conf + 60.0,
        )
        assert out_c["causal_result"]["status"] == "CONFOUNDED_NO_LESSON"
        assert out_c["lesson_outcome"]["recorded"] is False
        assert await mem.export_reusable_lessons() == []
        doc_c_after = await mem.get_decision_evaluation("eval_ac_1")
        assert doc_c_after is not None and doc_c_after["verdict"] == "success"
        assert doc_c_after["causal_override_status"] == "confounded_no_lesson"

        # Now test strict 3-times / 2-distinct-logical-days threshold (including midnight same-night guard!):
        # Night 1: 23:10, 23:40, and 00:20 next calendar morning -> STILL ONLY 1 logical night!
        night1_times = [
            _ict_epoch(2026, 12, 21, 23, 10),
            _ict_epoch(2026, 12, 21, 23, 40),
            _ict_epoch(2026, 12, 22, 0, 20),  # 00:20 belongs to logical night 2026-12-21!
        ]
        for idx, t_n1 in enumerate(night1_times, start=10):
            d = await _seed_success_eval(idx, t_n1)
            res = await evl.apply_delayed_override_reflection(
                mem,
                evaluation_doc=d,
                entity_id="climate.ac_nguyen",
                new_state_obj={
                    "state": "cool",
                    "attributes": {"temperature": 25.0},
                    "context": {"id": f"ctx_n1_{idx}", "parent_id": None, "user_id": "uid_nguyen"},
                },
                interaction_evidence={"channel": "lovelace_ui"},
                before_state="25.0°C",
                ai_after_state="27.0°C",
                override_ts=t_n1 + 90.0,
            )
            assert res["causal_result"]["status"] == "CONFIRMED_OPPOSITION"
            # Even after 3 times on the SAME logical night, MUST stay 'candidate' (NOT confirmed)!
            assert res["lesson_outcome"]["promoted"] is False
            assert res["lesson_outcome"]["status"] == "candidate"
            assert res["lesson_outcome"]["distinct_days"] == 1
        # Confirmed usable lessons MUST STILL BE EMPTY!
        assert await mem.get_usable_lessons() == []

        # Night 2 (2026-12-22 22:15): 2nd distinct logical day (>= 3 occurrences & >= 2 days) -> PROMOTED!
        t_n2 = _ict_epoch(2026, 12, 22, 22, 15)
        d_n2 = await _seed_success_eval(20, t_n2)
        res_n2 = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=d_n2,
            entity_id="climate.ac_nguyen",
            new_state_obj={
                "state": "cool",
                "attributes": {"temperature": 25.0},
                "context": {"id": "ctx_n2_20", "parent_id": None, "user_id": "uid_nguyen"},
            },
            interaction_evidence={"channel": "lovelace_ui"},
            before_state="25.0°C",
            ai_after_state="27.0°C",
            override_ts=t_n2 + 90.0,
        )
        assert res_n2["causal_result"]["status"] == "CONFIRMED_OPPOSITION"
        assert res_n2["lesson_outcome"]["promoted"] is True
        assert res_n2["lesson_outcome"]["status"] == "confirmed"
        assert res_n2["lesson_outcome"]["distinct_days"] == 2
        usable = await mem.get_usable_lessons()
        assert len(usable) == 1
        assert usable[0]["status"] == "confirmed"
        assert usable[0]["entity_id"] == "climate.ac_nguyen"

        # Capacity preservation: when cap is full with confirmed lessons, a brand-new entity override
        # MUST NOT sacrifice existing confirmed lessons!
        t_cap = _ict_epoch(2026, 12, 23, 22, 0)
        d_cap = await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_cap_new",
                "trace_id": "trc_cap_new",
                "entity_id": "light.san_thuong",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "ai_proactive",
                "expected_state": "off",
                "rationale": "Tắt đèn sân thượng",
                "action_success": True,
                "verified": True,
                "verdict": "success",
                "ts": t_cap,
            }
        )
        doc_cap = await mem.get_decision_evaluation(d_cap)
        assert doc_cap is not None
        res_cap = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=doc_cap,
            entity_id="light.san_thuong",
            new_state_obj={
                "state": "on",
                "context": {"id": "ctx_cap", "parent_id": None, "user_id": "uid_nguyen"},
            },
            interaction_evidence={"channel": "lovelace_ui"},
            before_state="on",
            ai_after_state="off",
            override_ts=t_cap + 60.0,
            max_active_lessons=1,  # Ceiling of 1 already filled by confirmed climate.ac_nguyen lesson!
        )
        assert res_cap["lesson_outcome"]["rejected_capacity"] is True
        assert res_cap["lesson_outcome"]["capacity_warning"] is True
        usable_after = await mem.get_usable_lessons()
        assert len(usable_after) == 1 and usable_after[0]["entity_id"] == "climate.ac_nguyen"
    finally:
        await mem.close()


# ----------------------------------------------------------------------
# 4. SelfEvaluator Strict Verdicts & Protected Terminal Lifecycle
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_4_self_evaluator_verdicts_and_terminal_protection(tmp_path: Path) -> None:
    mem = MemoryEngine(tmp_path / "self_eval.db")
    await mem.initialize()
    try:
        evl = SelfEvaluator()

        # 1) HA accepted call_service (executed=True) but state did NOT verify (verified=False) -> unverified, NEVER success!
        r_unv = evl.evaluate_execution(
            ActionExecutionResult(
                allowed=True,
                executed=True,
                verified=False,
                policy_reason="OK",
                error="Trạng thái sau thực thi chưa khớp kỳ vọng",
                entity_id="light.khach",
                service="light.turn_off",
                before_state="on",
                after_state="on",
                timestamp=time.time(),
            ),
            expected_state="off",
        )
        assert r_unv.verdict == "unverified"
        assert r_unv.action_success is True and r_unv.verified is False
        assert r_unv.should_decide_differently is True

        # 2) Verified success
        r_ok = evl.evaluate_execution(
            {
                "allowed": True,
                "executed": True,
                "verified": True,
                "entity_id": "light.khach",
                "service": "light.turn_off",
                "before_state": "on",
                "after_state": "off",
            }
        )
        assert r_ok.verdict == "success" and r_ok.action_success is True and r_ok.verified is True

        # 3) Blocked safely
        r_blk = evl.evaluate_execution(
            {
                "allowed": False,
                "executed": False,
                "verified": False,
                "policy_reason": "Kill Switch đang BẬT",
                "entity_id": "light.khach",
                "service": "light.turn_off",
            }
        )
        assert r_blk.verdict == "blocked_safe" and r_blk.action_success is False and r_blk.verified is False

        # 4) HA call failed
        r_fail = evl.evaluate_execution(
            {
                "allowed": True,
                "executed": False,
                "verified": False,
                "error": "ConnectError",
                "entity_id": "light.khach",
                "service": "light.turn_off",
            }
        )
        assert r_fail.verdict == "failed" and r_fail.action_success is False

        # 5) interrupted_unknown -> strict NULL semantics & auto_retry_allowed=False!
        r_int = evl.evaluate_execution(
            {
                "allowed": True,
                "executed": None,
                "verified": None,
                "attempt_status": "interrupted_unknown",
                "entity_id": "switch.bom_nuoc",
                "service": "switch.turn_on",
            }
        )
        assert r_int.verdict == "interrupted_unknown"
        assert r_int.action_success is None and r_int.verified is None
        assert r_int.auto_retry_allowed is False

        # 6) Verdict lifecycle preservation & refusal to overwrite protected terminal evaluations
        now = time.time() - 120.0
        for vid, v_state, succ, ver in (
            ("eval_blk", "blocked_safe", False, False),
            ("eval_fail", "failed", False, False),
            ("eval_int", "interrupted_unknown", None, None),
            ("eval_unv", "unverified", True, False),
        ):
            await mem.create_decision_evaluation(
                {
                    "evaluation_id": vid,
                    "trace_id": f"trc_{vid}",
                    "entity_id": "light.khach",
                    "action_service": "light.turn_off",
                    "decision_type": "lighting_or_fan_off",
                    "command_origin": "ai_proactive",
                    "rationale": f"seed {v_state}",
                    "action_success": succ,
                    "verified": ver,
                    "verdict": v_state,
                    "ts": now,
                }
            )
            upd = await mem.update_evaluation_reflection(
                vid,
                new_verdict="overridden_by_user",
                causal_override_status="confirmed_opposition",
                note="should be rejected",
            )
            assert upd["updated"] is False and upd["protected_terminal"] is True
            row = await mem.get_decision_evaluation(vid)
            assert row is not None and row["verdict"] == v_state

        # 7) Valid lifecycle: in_progress -> success -> overridden_by_user keeps full history & action_success=1, verified=1
        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_life",
                "trace_id": "trc_life",
                "action_id": "act_life",
                "entity_id": "light.khach",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "ai_proactive",
                "expected_state": "off",
                "rationale": "Tắt đèn phòng khách trống",
                "action_success": None,
                "verified": None,
                "verdict": "in_progress",
                "ts": now,
            }
        )
        att = await mem.start_execution_attempt(
            evaluation_id="eval_life",
            trace_id="trc_life",
            action_id="act_life",
            service="light.turn_off",
            entity_id="light.khach",
            before_state="on",
            started_at=now,
        )
        await mem.finalize_execution_attempt(
            att["attempt_id"],
            attempt_status="verified_ok",
            executed=True,
            verified=True,
            after_state="off",
            ha_context_id="ctx_ai_life",
            finished_at=now + 1.0,
        )
        await mem.update_decision_evaluation_lifecycle(
            "eval_life",
            verdict="success",
            action_success=True,
            verified=True,
            latest_attempt_id=att["attempt_id"],
            note="Xác minh thành công",
            ts=now + 1.0,
        )
        doc_life = await mem.get_decision_evaluation("eval_life")
        assert doc_life is not None
        res_ov = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=doc_life,
            entity_id="light.khach",
            new_state_obj={"state": "on", "context": {"id": "ctx_usr_life", "parent_id": None, "user_id": "uid_nguyen"}},
            interaction_evidence={"channel": "lovelace_ui"},
            before_state="on",
            ai_after_state="off",
            override_ts=now + 60.0,
        )
        assert res_ov["causal_result"]["status"] == "CONFIRMED_OPPOSITION"
        after_life = await mem.get_decision_evaluation("eval_life")
        assert after_life is not None
        assert after_life["verdict"] == "overridden_by_user"
        assert after_life["action_success"] == 1 and after_life["verified"] == 1
        hist_verdicts = [h["verdict"] for h in after_life["verdict_history"]]
        assert hist_verdicts == ["in_progress", "success", "overridden_by_user"]

        # Finalized execution_attempts row MUST remain completely immutable!
        att_after = await mem.get_execution_attempt(att["attempt_id"])
        assert att_after is not None
        assert att_after["attempt_status"] == "verified_ok"
        assert att_after["executed"] == 1 and att_after["verified"] == 1

        # Duplicate reflection on already-overridden evaluation -> NOT_ELIGIBLE (no double-count)
        res_dup = await evl.apply_delayed_override_reflection(
            mem,
            evaluation_doc=after_life,
            entity_id="light.khach",
            new_state_obj={"state": "on", "context": {"id": "ctx_usr_dup", "parent_id": None, "user_id": "uid_nguyen"}},
            interaction_evidence={"channel": "lovelace_ui"},
            before_state="on",
            ai_after_state="off",
            override_ts=now + 90.0,
        )
        assert res_dup["causal_result"]["status"] == "NOT_ELIGIBLE"
    finally:
        await mem.close()


# ----------------------------------------------------------------------
# 5. DecisionExplainer — 0-LLM, Epistemic Separation & 15–90d Fallback
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_4_decision_explainer_0_llm_epistemic_and_retention_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hard-fail if ANY LLM method on AIBrain is accidentally invoked
    async def _forbid_llm(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("DecisionExplainer MUST be 0-LLM — AIBrain không được phép bị gọi!")

    monkeypatch.setattr(AIBrain, "chat", _forbid_llm, raising=False)
    monkeypatch.setattr(AIBrain, "generate", _forbid_llm, raising=False)

    mem = MemoryEngine(tmp_path / "explainer.db")
    await mem.initialize()
    try:
        explainer = DecisionExplainer(mem)
        now = time.time()

        # Case A: Full trace with explicit observed_facts, inferred_context & unknowns_and_gaps (blocked_safe)
        await mem.save_cognitive_trace(
            {
                "trace_id": "trc_blk_01",
                "ts": now,
                "trigger_source": "manager_cycle",
                "pipeline_profile": "DIAGNOSTIC_REASONING",
                "input_summary": "Đề xuất tắt điều hòa phòng khách lúc có khách",
                "complexity": "moderate",
                "risk_level": "medium",
                "confidence": 0.85,
                "outcome": "blocked_safe",
                "explanation": {
                    "observed_facts": ["climate.ac_khach=cool (26°C)", "binary_sensor.cd_khach=on"],
                    "inferred_context": ["guest_present=True (confidence=0.9, ttl=3600s)"],
                    "unknowns_and_gaps": ["outdoor_humidity=missing"],
                },
            }
        )
        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_blk_01",
                "trace_id": "trc_blk_01",
                "action_id": "act_blk_01",
                "entity_id": "climate.ac_khach",
                "action_service": "climate.turn_off",
                "decision_type": "climate_off_empty_room",
                "command_origin": "ai_proactive",
                "lifecycle_kind": "blocked_before_exec",
                "rationale": "Phòng khách đang có khách — ContextGuard từ chối tắt điều hòa",
                "action_success": False,
                "verified": False,
                "verdict": "blocked_safe",
                "compact_explanation": {
                    "observed_facts": ["climate.ac_khach=cool (26°C)"],
                    "inferred_context": ["guest_present=True"],
                    "unknowns_and_gaps": ["outdoor_humidity=missing"],
                },
                "ts": now,
            }
        )
        exp_blk = await explainer.explain_trace("trc_blk_01")
        assert exp_blk["found"] is True and exp_blk["llm_used"] is False
        assert exp_blk["explanation_source"] == "full_trace"
        assert exp_blk["verdict"] == "blocked_safe"
        assert exp_blk["policy_and_gate"]["blocked_or_not_executed"] is True
        assert "có khách" in (exp_blk["policy_and_gate"]["block_or_non_execution_reason"] or "")
        assert "climate.ac_khach=cool (26°C)" in exp_blk["epistemic_breakdown"]["observed_facts"]
        assert any("guest_present=True" in str(x) for x in exp_blk["epistemic_breakdown"]["inferred_context"])
        assert "outdoor_humidity=missing" in exp_blk["epistemic_breakdown"]["unknowns_and_gaps"]
        assert "CHẶN an toàn" in exp_blk["summary_vi"]

        # Case B: interrupted_unknown clearly explained in unknowns_and_gaps & summary_vi
        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_int_01",
                "trace_id": "trc_int_01",
                "action_id": "act_int_01",
                "entity_id": "switch.bom_nuoc",
                "action_service": "switch.turn_on",
                "decision_type": "general",
                "command_origin": "ai_proactive",
                "lifecycle_kind": "executed",
                "rationale": "Bơm nước bồn thấp",
                "action_success": None,
                "verified": None,
                "verdict": "interrupted_unknown",
                "ts": now,
            }
        )
        att_int = await mem.start_execution_attempt(
            evaluation_id="eval_int_01",
            trace_id="trc_int_01",
            action_id="act_int_01",
            service="switch.turn_on",
            entity_id="switch.bom_nuoc",
            before_state="off",
            started_at=now,
        )
        await mem.recover_interrupted_executions(now_ts=now + 5.0)
        exp_int = await explainer.explain_evaluation("eval_int_01")
        assert exp_int["found"] is True and exp_int["llm_used"] is False
        assert exp_int["verdict"] == "interrupted_unknown"
        assert any("executed=NULL, verified=NULL" in str(g) for g in exp_int["epistemic_breakdown"]["unknowns_and_gaps"])
        assert "KHÔNG tự chạy lại" in exp_int["summary_vi"]
        assert exp_int["execution_attempts"][0]["attempt_id"] == att_int["attempt_id"]
        assert exp_int["execution_attempts"][0]["executed"] is None

        # Case C: 15–90 day fallback after 14-day cognitive_traces TTL expiry!
        old_20d = now - (20 * 86400.0)
        await mem.save_cognitive_trace(
            {
                "trace_id": "trc_old_20d",
                "ts": old_20d,
                "trigger_source": "chat",
                "pipeline_profile": "CHAT_DIRECT_CONTROL",
                "input_summary": "Tắt đèn ban công",
                "complexity": "simple",
                "risk_level": "low",
                "confidence": 0.9,
                "outcome": "success",
            }
        )
        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_old_20d",
                "trace_id": "trc_old_20d",
                "action_id": "act_old_20d",
                "entity_id": "light.ban_cong",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "chat_ai_extracted",
                "rationale": "Chủ nhà yêu cầu tắt đèn ban công",
                "action_success": True,
                "verified": True,
                "verdict": "success",
                "compact_explanation": {
                    "observed_facts": ["light.ban_cong: on -> off"],
                    "inferred_context": ["household_mode=home"],
                },
                "ts": old_20d,
            }
        )
        # Run retention: cognitive_traces (>14d) pruned, decision_evaluations (20d < 90d) preserved!
        await mem.enforce_cognitive_retention(now_ts=now)
        assert await mem.get_cognitive_trace("trc_old_20d") is None
        exp_20d = await explainer.explain_trace("trc_old_20d")
        assert exp_20d["found"] is True and exp_20d["llm_used"] is False
        assert exp_20d["explanation_source"] == "compact_evaluation_fallback"
        assert exp_20d["retention_notice"] is not None
        assert exp_20d["retention_notice"]["table_name"] == "cognitive_traces"
        assert "light.ban_cong: on -> off" in exp_20d["epistemic_breakdown"]["observed_facts"]
        assert any("14 ngày" in str(g) for g in exp_20d["epistemic_breakdown"]["unknowns_and_gaps"])

        # Case D: Honest pruned_retention_record when evaluation itself was pruned early (emergency_disk_cap)
        assert mem._conn is not None
        await mem._conn.execute(
            "INSERT INTO storage_retention_events (ts, table_name, deleted_count, reason, oldest_remaining_ts) "
            "VALUES (?, 'decision_evaluations', 12, 'emergency_disk_cap', ?)",
            (now, now - 3600.0),
        )
        await mem._conn.commit()
        exp_pruned = await explainer.explain_evaluation("eval_pruned_missing")
        assert exp_pruned["found"] is False and exp_pruned["llm_used"] is False
        assert exp_pruned["explanation_source"] == "pruned_retention_record"
        assert exp_pruned["retention_notice"]["reason"] == "emergency_disk_cap"
        assert "không bịa lý do hồi cứu" in exp_pruned["epistemic_breakdown"]["unknowns_and_gaps"][0]
    finally:
        await mem.close()


# ----------------------------------------------------------------------
# 6. End-to-End Provenance Capture (HA REST -> Gateway -> EventEngine -> Supervisor -> Explainer)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_4_e2e_ha_context_capture_and_supervisor_reflection(tmp_path: Path) -> None:
    class _ProvenanceMockHA:
        def __init__(self) -> None:
            self.states: dict[str, dict[str, Any]] = {
                "light.khach": {
                    "entity_id": "light.khach",
                    "state": "on",
                    "attributes": {"friendly_name": "Đèn phòng khách"},
                    "context": {"id": "ctx_init", "parent_id": None, "user_id": None},
                },
                "person.nguyen": {
                    "entity_id": "person.nguyen",
                    "state": "not_home",
                    "attributes": {"friendly_name": "Nguyễn"},
                },
            }
            self.service_calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> list[dict[str, Any]]:
            self.service_calls.append((domain, service, dict(data)))
            eid = data.get("entity_id")
            if eid == "light.khach" and service == "turn_off":
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "off",
                    "attributes": {"friendly_name": "Đèn phòng khách"},
                    "context": {"id": "ctx_ai_live_001", "parent_id": None, "user_id": "uid_addon"},
                }
                return [dict(self.states[eid])]
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return dict(self.states.get(entity_id, {"entity_id": entity_id, "state": "unknown"}))

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    cfg = AppConfig()
    cfg.settings["provenance"] = {
        "addon_user_id": "uid_addon",
        "human_user_ids": ["uid_nguyen"],
        "integration_user_ids": ["uid_tuya"],
    }
    ha = _ProvenanceMockHA()
    ctx = ContextEngine(cfg.house_profile)
    ctx.load_all_states(list(ha.states.values()))
    pe = PolicyEngine(cfg.policies)
    ev = EventEngine(dedup_window_sec=0.0, batch_window_sec=10.0)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.01)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "e2e_p14.db")
    await mem.initialize()
    try:
        sup = Supervisor(cfg, ha, _DummyWS(), ev, ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
        sup._last_ha_sync_ok = True
        sup.set_mode("full_auto")
        ev.on_state_update(sup._on_state_changed)

        # 1) Execute AI light.turn_off strictly through SingleAutonomyGate
        dispatch_out = await sup.autonomy_gate.dispatch(
            [
                ProposedAction(
                    domain="light",
                    service="turn_off",
                    entity_id="light.khach",
                    reason="Tắt đèn phòng khách khi nhà trống",
                    manager="home_manager",
                    expected_state="off",
                )
            ],
            server_origin="ai_proactive",
            summary="Tắt đèn phòng khách",
            decision_type="lighting_or_fan_off",
        )
        res = dispatch_out["exec_results"][0]
        assert res.allowed and res.executed and res.verified
        assert res.ha_context_id == "ctx_ai_live_001"
        assert res.attempt_id is not None and res.evaluation_id is not None

        # Verify ha_context_id persisted onto execution_attempts AND cached on ActionGateway
        att_row = await mem.get_execution_attempt(res.attempt_id)
        assert att_row is not None and att_row["ha_context_id"] == "ctx_ai_live_001"
        assert gw.is_known_ai_context_id("ctx_ai_live_001") is True

        # Backdate evaluation & recent_ai_target by 10s so causal window (>2s) applies immediately
        assert mem._conn is not None
        t_exec = time.time() - 10.0
        await mem._conn.execute(
            "UPDATE decision_evaluations SET ts = ?, updated_at = ? WHERE evaluation_id = ?",
            (t_exec, t_exec, res.evaluation_id),
        )
        await mem._conn.commit()
        gw._recent_ai_targets["light.khach"]["ts"] = t_exec

        # 2) AI self-echo arrives via EventEngine -> classified ai_self -> 0 overrides, verdict stays success
        await ev.process_raw_event(
            {
                "event_type": "state_changed",
                "context": {"id": "ctx_ai_live_001", "parent_id": None, "user_id": "uid_addon"},
                "data": {
                    "entity_id": "light.khach",
                    "old_state": {"state": "on", "attributes": {}},
                    "new_state": {"state": "off", "attributes": {}},
                },
            }
        )
        ev_doc_1 = await mem.get_decision_evaluation(res.evaluation_id)
        assert ev_doc_1 is not None and ev_doc_1["verdict"] == "success"
        assert ev_doc_1["causal_override_status"] == "none"

        # 3) HA automation fires and turns light.khach ON -> classified ha_automation -> NOT CONFIRMED_OPPOSITION!
        await ev.process_raw_event(
            {"event_type": "automation_triggered", "context": {"id": "ctx_auto_77"}}
        )
        await ev.process_raw_event(
            {
                "event_type": "state_changed",
                "context": {"id": "ctx_auto_child", "parent_id": "ctx_auto_77", "user_id": None},
                "data": {
                    "entity_id": "light.khach",
                    "old_state": {"state": "off", "attributes": {}},
                    "new_state": {"state": "on", "attributes": {}},
                },
            }
        )
        ev_doc_2 = await mem.get_decision_evaluation(res.evaluation_id)
        assert ev_doc_2 is not None and ev_doc_2["verdict"] == "success"
        assert ev_doc_2["causal_override_status"] == "non_user_source"
        assert ev_doc_2["override_source"] == PROVENANCE_HA_AUTOMATION
        assert await mem.export_reusable_lessons() == []

        # 4) Unverified user_id change (no UI/physical channel) -> user_origin_unverified -> NOT CONFIRMED_OPPOSITION!
        await ev.process_raw_event(
            {
                "event_type": "state_changed",
                "context": {"id": "ctx_unv_88", "parent_id": None, "user_id": "uid_nguyen"},
                "data": {
                    "entity_id": "light.khach",
                    "old_state": {"state": "off", "attributes": {}},
                    "new_state": {"state": "on", "attributes": {}},
                },
            }
        )
        ev_doc_3 = await mem.get_decision_evaluation(res.evaluation_id)
        assert ev_doc_3 is not None and ev_doc_3["verdict"] == "success"
        assert ev_doc_3["causal_override_status"] == "insufficient_provenance"
        assert ev_doc_3["override_source"] == PROVENANCE_USER_ORIGIN_UNVERIFIED
        assert await mem.export_reusable_lessons() == []

        # 5) Verified manual homeowner UI interaction (zero confounders) -> CONFIRMED_OPPOSITION!
        await sup._on_state_changed(
            "light.khach",
            {
                "entity_id": "light.khach",
                "state": "on",
                "attributes": {"friendly_name": "Đèn phòng khách"},
                "context": {"id": "ctx_manual_99", "parent_id": None, "user_id": "uid_nguyen"},
                "_provenance_hint": {"channel": "lovelace_ui"},
            },
        )
        ev_doc_4 = await mem.get_decision_evaluation(res.evaluation_id)
        assert ev_doc_4 is not None
        assert ev_doc_4["verdict"] == "overridden_by_user"
        assert ev_doc_4["action_success"] == 1 and ev_doc_4["verified"] == 1
        assert ev_doc_4["causal_override_status"] == "confirmed_opposition"
        assert ev_doc_4["override_source"] == PROVENANCE_USER_MANUAL_CONFIRMED
        assert [h["verdict"] for h in ev_doc_4["verdict_history"]] == [
            "in_progress",
            "success",
            "overridden_by_user",
        ]
        # Single confirmed opposition stays 'candidate', NOT auto-promoted to 'confirmed'
        assert await mem.get_usable_lessons() == []

        # 6) 0-LLM DecisionExplainer reconstructs full lifecycle honestly
        exp = await sup.decision_explainer.explain_evaluation(res.evaluation_id)
        assert exp["found"] is True and exp["llm_used"] is False
        assert exp["verdict"] == "overridden_by_user"
        assert exp["causal_reflection"]["causal_override_status"] == "confirmed_opposition"
        assert exp["causal_reflection"]["override_source"] == PROVENANCE_USER_MANUAL_CONFIRMED
        assert exp["execution_attempts"][0]["ha_context_id"] == "ctx_ai_live_001"
        assert "overridden_by_user" in exp["summary_vi"]
    finally:
        await mem.close()


# ----------------------------------------------------------------------
# 7. Real Event/Context Confounder Detection & AST Safety/0-LLM Invariants
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_4_live_event_confounders_not_found_and_ast_safety_invariants(tmp_path: Path) -> None:
    import ast

    # A. AST proof: self_evaluation.py is strictly 0-LLM, cannot invoke HA/ActionGateway,
    #    cannot mutate policies/autonomy/Kill Switch, and has 0 Device Monitoring logic.
    se_path = Path(__file__).resolve().parents[1] / "src" / "house_manager" / "engines" / "self_evaluation.py"
    src_text = se_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text)

    imported_names: set[str] = set()
    called_attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported_names.add(mod)
            for alias in node.names:
                imported_names.add(f"{mod}.{alias.name}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                called_attrs.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                called_attrs.add(node.func.id)

    forbidden_imports = ("ai_brain", "model_router", "action_gateway", "autonomy_gate", "policy_engine")
    for fi in forbidden_imports:
        assert not any(fi in imp.lower() for imp in imported_names), f"Forbidden import {fi} in self_evaluation.py"

    forbidden_calls = {
        "call_service",
        "execute_plan",
        "execute_plan_paced",
        "rollback_entity",
        "rollback_plan",
        "set_kill_switch",
        "set_mode",
        "bind_single_gate",
    }
    assert called_attrs.isdisjoint(forbidden_calls), f"Forbidden calls found: {called_attrs & forbidden_calls}"
    assert "device_health" not in src_text.lower()
    assert "offline_monitor" not in src_text.lower()

    # B. Live event & situational context confounder detection (without manual confounder_signals)
    analyzer = CausalOverrideAnalyzer()
    clf = StateChangeSourceClassifier(human_user_ids={"uid_nguyen"})
    verified_manual = clf.classify(
        "light.khach",
        {"state": "on", "context": {"id": "ctx_m_live", "parent_id": None, "user_id": "uid_nguyen"}},
        interaction_evidence={"channel": "lovelace_ui"},
    )
    t0 = 1_700_000_000.0

    # 1) lighting_or_fan_off confounded by sun.sun -> below_horizon event
    res_sun = analyzer.analyze_override(
        {
            "evaluation_id": "ev_sun",
            "trace_id": "tr_sun",
            "entity_id": "light.khach",
            "action_service": "light.turn_off",
            "decision_type": "lighting_or_fan_off",
            "command_origin": "ai_proactive",
            "verdict": "success",
            "verified": 1,
            "expected_state": "off",
            "ts": t0,
        },
        entity_id="light.khach",
        ai_after_state="off",
        new_state="on",
        source_classification=verified_manual,
        recent_events=[{"timestamp": t0 + 30.0, "entity_id": "sun.sun", "domain": "sun", "new_state": "below_horizon"}],
        override_ts=t0 + 60.0,
    )
    assert res_sun.status == "CONFOUNDED_NO_LESSON"
    assert "sunset_or_ambient_dark" in res_sun.active_confounders

    # 2) cover_schedule confounded by weather.is_raining=True AND media_player playing
    res_rain = analyzer.analyze_override(
        {
            "evaluation_id": "ev_rain",
            "trace_id": "tr_rain",
            "entity_id": "cover.rem_khach",
            "action_service": "cover.open_cover",
            "decision_type": "cover_schedule",
            "command_origin": "ai_proactive",
            "verdict": "success",
            "verified": 1,
            "expected_state": "open",
            "ts": t0,
        },
        entity_id="cover.rem_khach",
        ai_after_state="open",
        new_state="closed",
        source_classification=verified_manual,
        live_context={"observed_facts": {"weather": {"is_raining": True}}},
        recent_events=[{"timestamp": t0 + 20.0, "entity_id": "media_player.tv_khach", "domain": "media_player", "new_state": "playing"}],
        override_ts=t0 + 60.0,
    )
    assert res_rain.status == "CONFOUNDED_NO_LESSON"
    assert "rain_started" in res_rain.active_confounders
    assert "projector_or_media_started" in res_rain.active_confounders

    # 3) climate_off_empty_room confounded by low presence_confidence (<0.6)
    res_pres = analyzer.analyze_override(
        {
            "evaluation_id": "ev_pres",
            "trace_id": "tr_pres",
            "entity_id": "climate.ac_nguyen",
            "action_service": "climate.turn_off",
            "decision_type": "climate_off_empty_room",
            "command_origin": "ai_proactive",
            "verdict": "success",
            "verified": 1,
            "expected_state": "off",
            "ts": t0,
        },
        entity_id="climate.ac_nguyen",
        ai_after_state="off",
        new_state="cool",
        source_classification=verified_manual,
        live_context={
            "inferred_context": {
                "room_situations": {
                    "nguyen": {"entities": ["climate.ac_nguyen"], "presence_confidence": 0.4}
                }
            }
        },
        override_ts=t0 + 60.0,
    )
    assert res_pres.status == "CONFOUNDED_NO_LESSON"
    assert "presence_sensor_unreliable" in res_pres.active_confounders

    # C. DecisionExplainer honest 'not_found', 'unverified', and 'pending_approval' explanations
    mem = MemoryEngine(tmp_path / "explainer_edges.db")
    await mem.initialize()
    try:
        explainer = DecisionExplainer(mem)
        nf = await explainer.explain_trace("trc_never_existed")
        assert nf["found"] is False and nf["llm_used"] is False
        assert nf["explanation_source"] == "not_found"

        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_unv_exp",
                "trace_id": "trc_unv_exp",
                "action_id": "act_unv_exp",
                "entity_id": "fan.khach",
                "action_service": "fan.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "ai_proactive",
                "rationale": "Tắt quạt phòng khách trống",
                "action_success": True,
                "verified": False,
                "verdict": "unverified",
                "ts": time.time(),
            }
        )
        eu = await explainer.explain_evaluation("eval_unv_exp")
        assert eu["found"] is True and eu["verdict"] == "unverified"
        assert eu["policy_and_gate"]["blocked_or_not_executed"] is True
        assert any("verified=0" in str(g) for g in eu["epistemic_breakdown"]["unknowns_and_gaps"])
        assert "CHƯA XÁC MINH" in eu["summary_vi"]

        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_pend_exp",
                "trace_id": "trc_pend_exp",
                "action_id": "act_pend_exp",
                "entity_id": "climate.ac_nguyen",
                "action_service": "climate.turn_off",
                "decision_type": "climate_off_empty_room",
                "command_origin": "ai_proactive",
                "lifecycle_kind": "pending_approval",
                "rationale": "Đề xuất tắt điều hòa cần chủ nhà xác nhận",
                "action_success": None,
                "verified": None,
                "verdict": "pending_approval",
                "ts": time.time(),
            }
        )
        ep = await explainer.explain_evaluation("eval_pend_exp")
        assert ep["found"] is True and ep["verdict"] == "pending_approval"
        assert "CHỜ DUYỆT" in ep["summary_vi"]
    finally:
        await mem.close()

