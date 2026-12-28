"""Phase 1.5/1.6 — Thin Cognitive Orchestrator (V3.1.2, <= 260 LOC).

Coordinates the unified selective pipeline:
  OBSERVE -> UNDERSTAND -> [REASON] -> [PLAN] -> DECIDE -> [SingleAutonomyGate -> ACT -> VERIFY] -> REFLECT
"""

from __future__ import annotations

import logging, time, uuid
from typing import Any

from house_manager.engines.chat_context_builder import ChatContextBuilder
from house_manager.engines.cognitive_router import (
    PROFILE_DIAGNOSTIC_REASONING, PROFILE_FAST_CLARIFY, PROFILE_FAST_EXPLAIN,
    PROFILE_FAST_REFUSE_OR_DEFER, PROFILE_FULL_PLANNING, CognitiveRouter, RoutingDecision,
)
from house_manager.engines.context_model import DataQualityEvaluator, DataQualityReport
from house_manager.engines.conversation_task_tracker import UNIFIED_PIPELINE_STAGES
from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)


class CognitiveOrchestrator:
    """Thin selective pipeline orchestrator unifying Observe..Reflect across all AI House Manager flows."""

    def describe_unified_pipeline(self) -> dict[str, Any]:
        return {"stages": list(UNIFIED_PIPELINE_STAGES), "selective_routing": True, "fail_closed": True, "single_autonomy_gate": True}
    def __init__(self, supervisor: Any, router: CognitiveRouter | None = None, ctx_builder: ChatContextBuilder | None = None) -> None:
        self._sup = supervisor
        self._router = router or getattr(supervisor, "cognitive_router", None) or CognitiveRouter()
        self._ctx_builder = ctx_builder or getattr(supervisor, "chat_context_builder", None) or ChatContextBuilder(supervisor)
    def _observe(self, home_state: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any] | None, DataQualityReport, bool]:
        sup = self._sup
        hs = sup.autonomy_gate._live_home_state(home_state)
        sit_ctx = sup.context_model.build_context(home_state=hs) if hasattr(sup, "context_model") else None
        return hs, sit_ctx, DataQualityEvaluator.evaluate(hs, sup.context_engine.build_snapshot()), sup.autonomy_gate._is_ha_transport_connected()
    def _reflect_exec(self, exec_results: list[Any], trace_id: str, rationale: str) -> list[dict[str, Any]]:
        evl = getattr(self._sup, "self_evaluator", None)
        return [evl.evaluate_execution(r, trace_id=trace_id, rationale=rationale).to_dict() for r in exec_results] if evl is not None else []

    def _chat_resp(self, reply: str, *, trace_id: str, profile: str, t0: float, pref: Any = None, actions: list[dict[str, Any]] | None = None, pending: Any = None, vision: Any = None, provider: str = "", model: str = "", error: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"reply": reply, "actions": actions or [], "pending_approval": pending, "vision": vision, "captured_preference": pref, "provider_used": provider, "model_used": model, "latency_ms": max(0, int((time.time() - t0) * 1000)), "mode": self._sup.current_mode, "autonomy_mode": self._sup.autonomy_mode, "error": error, "trace_id": trace_id, "pipeline_profile": profile}
        return {**out, **extra} if extra else out

    async def _save_trace(self, *, trace_id: str, t0: float, routing: RoutingDecision, input_summary: str, outcome: str, confidence: float, sit_ctx: dict[str, Any] | None, dq: DataQualityReport | None, stages_run: list[str], exec_results: list[Any] | None = None, extra_observed: list[str] | None = None, extra_unknowns: list[str] | None = None, non_exec_verdict: tuple[str, str, str] | None = None, owner_id: str | None = None) -> str | None:
        mem, eff_owner = getattr(self._sup, "memory_engine", None), str(owner_id or "system_owner").strip() or "system_owner"
        expl = ChatContextBuilder.build_trace_explanation(routing_dict=routing.to_dict(), situational_context=sit_ctx, data_quality=dq, extra_observed=extra_observed, extra_unknowns=extra_unknowns)
        expl["owner_id"] = eff_owner
        res_list = exec_results or []
        _g = lambda item, k: item.get(k) if isinstance(item, dict) else getattr(item, k, None)
        linked = {"evaluation_ids": [_g(r, "evaluation_id") for r in res_list if _g(r, "evaluation_id")], "action_ids": [_g(r, "action_id") for r in res_list if _g(r, "action_id")], "attempt_ids": [_g(r, "attempt_id") for r in res_list if _g(r, "attempt_id")]}
        eval_id: str | None = None
        if mem is not None and non_exec_verdict and hasattr(mem, "create_decision_evaluation"):
            v_val, dt_val, rat_val = non_exec_verdict
            eval_id = await mem.create_decision_evaluation({"trace_id": trace_id, "decision_type": dt_val, "command_origin": "chat_ai_extracted" if routing.trigger_source == "chat" else "ai_proactive", "trigger_source": routing.trigger_source, "lifecycle_kind": "blocked_before_exec" if v_val == "blocked_safe" else "advisory", "rationale": rat_val, "sufficient_evidence": v_val != "needs_clarification", "confidence": confidence, "action_success": False if v_val == "blocked_safe" else None, "verified": False if v_val == "blocked_safe" else None, "verdict": v_val, "compact_explanation": expl})
            linked["evaluation_ids"].append(eval_id)
        if mem is not None and hasattr(mem, "tag_trace_owner"): await mem.tag_trace_owner(trace_id, eff_owner)
        if hasattr(self._sup, "audit_logger"): self._sup.audit_logger.emit(event_type="cognitive_trace", engine="CognitiveOrchestrator", stage=",".join(stages_run), trace_id=trace_id, principal=eff_owner, trigger_source=routing.trigger_source, context_refs=list(extra_observed or []), verification_status=outcome.upper(), latency_ms=max(0, int((time.time() - t0) * 1000)), extra={"profile": routing.profile, "linked": linked})
        if mem is not None and hasattr(mem, "save_cognitive_trace"):
            await mem.save_cognitive_trace({"trace_id": trace_id, "trigger_source": routing.trigger_source, "pipeline_profile": routing.profile, "input_summary": input_summary[:500], "complexity": routing.complexity, "risk_level": routing.risk_level, "confidence": confidence, "outcome": outcome, "estimated_tokens": 0, "total_latency_ms": max(0, int((time.time() - t0) * 1000)), "explanation": expl, "trace": {"trace_id": trace_id, "owner_id": eff_owner, "stages": stages_run, "routing": routing.to_dict(), "linked": linked}})
        return eval_id

    async def process_chat(self, message: str, history: list[dict[str, str]] | None = None, *, session_id: str = "default", trigger_source: str = "chat", owner_id: str | None = None) -> dict[str, Any]:
        sup, msg_clean, t0, trace_id = self._sup, (message or "").strip(), time.time(), f"trc_{uuid.uuid4().hex[:12]}"
        if not msg_clean:
            raise ValueError("Tin nhắn không được để trống")
        eff_hist = history
        if eff_hist is None and hasattr(sup.memory_engine, "get_chat_history"):
            try:
                eff_hist = [{"role": m["role"], "content": m["content"]} for m in await sup.memory_engine.get_chat_history(session_id=session_id, limit=8)]
            except Exception:
                eff_hist = []
        if hasattr(sup.memory_engine, "log_chat_message"):
            await sup.memory_engine.log_chat_message("user", msg_clean, session_id=session_id)
        pref = await sup._capture_explicit_chat_preference(msg_clean)
        from house_manager.engines.chat_assertion_bridge import run_chat_bridge_for_supervisor
        assertion_bridge = await run_chat_bridge_for_supervisor(sup, msg_clean)
        try:
            if hasattr(sup, "context_model") and hasattr(sup.context_model, "capture_chat_context_assertions"):
                sup.context_model.capture_chat_context_assertions(msg_clean)
            hs, sit_ctx, dq, ha_conn = self._observe()
            routing = self._router.route(trigger_source=trigger_source, message=msg_clean, home_state=hs, situational_context=sit_ctx, kill_switch_active=sup.kill_switch_active, ha_connected=ha_conn)
        except Exception as exc:
            logger.error("CognitiveOrchestrator fail-closed during OBSERVE/ROUTE: %s", exc)
            fb = RoutingDecision(PROFILE_FAST_REFUSE_OR_DEFER, trigger_source, ("OBSERVE", "DECIDE"), ("REFLECT",), "simple", "high", False, 0, False, f"Fail-closed: {exc}")
            reply = "Hệ thống gặp lỗi khi đánh giá ngữ cảnh nên đã dừng an toàn và không thực hiện lệnh điều khiển nào ạ."
            await self._save_trace(trace_id=trace_id, t0=t0, routing=fb, input_summary=msg_clean, outcome="error_fail_closed", confidence=0.0, sit_ctx=None, dq=None, stages_run=["OBSERVE", "REFLECT"], extra_unknowns=[str(exc)], non_exec_verdict=("blocked_safe", "safety_refusal", str(exc)), owner_id=owner_id)
            return self._chat_resp(reply, trace_id=trace_id, profile=fb.profile, t0=t0, pref=pref, error=str(exc), extra={"assertion_bridge": assertion_bridge})

        stages = ["OBSERVE", "UNDERSTAND"]
        if routing.profile == PROFILE_FAST_EXPLAIN:
            tid = routing.explain_target_id
            exp = await sup.decision_explainer.explain_evaluation(tid) if (tid and tid.startswith("eval_")) else (await sup.decision_explainer.explain_trace(tid) if tid else None)
            if exp is None and hasattr(sup.memory_engine, "list_decision_evaluations"):
                latest = await sup.memory_engine.list_decision_evaluations(limit=1)
                exp = await sup.decision_explainer.explain_evaluation(latest[0]["evaluation_id"]) if latest else {"found": False, "summary_vi": "Chưa có quyết định nào được lưu gần đây để giải thích."}
            reply = str((exp or {}).get("summary_vi") or "Không tìm thấy bản ghi quyết định để giải thích.")
            await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome="explained_0_llm", confidence=0.95, sit_ctx=sit_ctx, dq=dq, stages_run=[*stages, "DECIDE", "REFLECT"], non_exec_verdict=("advisory", "advisory", reply), owner_id=owner_id)
            if hasattr(sup.memory_engine, "log_chat_message"):
                await sup.memory_engine.log_chat_message("assistant", reply, session_id=session_id, metadata={"trace_id": trace_id, "pipeline_profile": routing.profile})
            return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, extra={"explanation": exp})

        if routing.profile in (PROFILE_FAST_CLARIFY, PROFILE_FAST_REFUSE_OR_DEFER):
            reply, is_ref = str(routing.refusal_or_clarify_text or routing.reason), routing.profile == PROFILE_FAST_REFUSE_OR_DEFER
            if hasattr(sup, "task_tracker"): sup.task_tracker.start_or_update_task(session_id, intent=routing.profile, missing_slots=[] if is_ref else ["clarification"])
            await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome="blocked_safe" if is_ref else "needs_clarification", confidence=0.95, sit_ctx=sit_ctx, dq=dq, stages_run=[*stages, "DECIDE", "REFLECT"], non_exec_verdict=("blocked_safe" if is_ref else "needs_clarification", "safety_refusal" if is_ref else "clarify", routing.reason), owner_id=owner_id)
            if hasattr(sup.memory_engine, "log_chat_message"):
                await sup.memory_engine.log_chat_message("assistant", reply, session_id=session_id, metadata={"trace_id": trace_id, "pipeline_profile": routing.profile})
            return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref)

        if routing.profile == PROFILE_FULL_PLANNING:
            plan_out = await self.process_planning(goal=msg_clean, home_state=hs, execute=True, trace_id=trace_id, routing_override=routing, owner_id=owner_id)
            if hasattr(sup, "task_tracker"): sup.task_tracker.start_or_update_task(session_id, intent=routing.profile, known_slots={"goal": msg_clean[:80]}); sup.task_tracker.record_step_outcome(session_id, step_ok=plan_out.get("status") != "error_fail_closed", verified=plan_out.get("status") == "completed", insufficient_data=plan_out.get("status") == "insufficient_data")
            reply = f"Đã lập kế hoạch '{plan_out.get('goal')}' ({len(plan_out.get('actions') or [])} bước đề xuất) → trạng thái: {plan_out.get('status')}."
            if hasattr(sup.memory_engine, "log_chat_message"):
                await sup.memory_engine.log_chat_message("assistant", reply, session_id=session_id, actions=plan_out.get("results") or [], metadata={"trace_id": trace_id, "pipeline_profile": routing.profile})
            return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, actions=plan_out.get("results") or [], pending=plan_out.get("pending_approval"), extra={"plan": plan_out})

        if routing.profile == PROFILE_DIAGNOSTIC_REASONING:
            stages.append("REASON")
            try:
                rr = await sup.reasoning_engine.analyze(msg_clean, situational_context=sit_ctx)
            except Exception as exc:
                logger.error("ReasoningEngine fail-closed error: %s", exc)
                reply = f"Quá trình phân tích gặp lỗi ({exc}); hệ thống dừng an toàn và không thực hiện hành động điều khiển nào ạ."
                await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome="error_fail_closed", confidence=0.0, sit_ctx=sit_ctx, dq=dq, stages_run=[*stages, "REFLECT"], extra_unknowns=[str(exc)], non_exec_verdict=("blocked_safe", "safety_refusal", str(exc)), owner_id=owner_id)
                return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, error=str(exc))
            stages.append("DECIDE")
            exec_res, pending = [], None
            if rr.proposed_actions and not rr.needs_clarification:
                stages.extend(["GATE", "ACT", "VERIFY"])
                disp = await sup.dispatch_governed_actions(rr.proposed_actions, server_origin="ai_proactive", origin_grant=sup._ai_origin_grant, summary=f"Suy luận: {msg_clean[:80]}", reason=rr.root_cause, trace_id=trace_id, home_state=hs)
                exec_res, pending = disp["exec_results"], disp["pending_approval"]
            stages.extend(["EVALUATE", "REFLECT"])
            self._reflect_exec(exec_res, trace_id, rr.root_cause)
            reply = rr.clarifying_question if rr.needs_clarification else (rr.analysis or rr.root_cause)
            non_exec = ("needs_clarification", "clarify", reply) if rr.needs_clarification else (("advisory", "advisory", rr.root_cause) if not exec_res and pending is None else None)
            await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome="needs_clarification" if rr.needs_clarification else ("pending_approval" if pending else ("executed" if exec_res else "advisory")), confidence=rr.confidence, sit_ctx=sit_ctx, dq=dq, stages_run=stages, exec_results=exec_res, extra_observed=rr.evidence[:6], extra_unknowns=rr.missing_data[:6], non_exec_verdict=non_exec, owner_id=owner_id)
            if hasattr(sup.memory_engine, "log_chat_message"):
                await sup.memory_engine.log_chat_message("assistant", reply, session_id=session_id, actions=[r.to_dict() for r in exec_res], metadata={"trace_id": trace_id, "pipeline_profile": routing.profile})
            return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, actions=[r.to_dict() for r in exec_res], pending=pending, provider=rr.provider_used, model=rr.model_used, extra={"reasoning": rr.to_dict()})

        try:
            house_ctx = await self._ctx_builder.build_chat_context(msg_clean, home_state=hs, situational_context=sit_ctx, data_quality=dq)
            stages.append("RETRIEVE_MEMORY")
            res = await sup.ai_brain.chat_butler(msg_clean, house_ctx, history=eff_hist)
        except Exception as exc:
            logger.error("CHAT_DIRECT_CONTROL fail-closed error: %s", exc)
            reply = f"Lỗi xử lý hội thoại AI ({exc}); hệ thống dừng an toàn và không gửi lệnh điều khiển thiết bị ạ."
            await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome="error_fail_closed", confidence=0.0, sit_ctx=sit_ctx, dq=dq, stages_run=[*stages, "REFLECT"], extra_unknowns=[str(exc)], non_exec_verdict=("blocked_safe", "safety_refusal", str(exc)), owner_id=owner_id)
            return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, error=str(exc))

        stages.append("DECIDE")
        exec_res, pending_approval, raw_actions = [], None, res.get("actions") or []
        if raw_actions:
            stages.extend(["GATE", "ACT", "VERIFY"])
            chat_meta = {"provider": str(res.get("provider_used") or ""), "model": str(res.get("model_used") or ""), "used_fallback": bool(res.get("used_fallback", False))}
            disp = await sup.dispatch_governed_actions(ChatContextBuilder.sanitize_chat_actions(raw_actions), server_origin="chat_ai_extracted", origin_grant=sup._chat_origin_grant, summary=f"Lệnh từ Chat: {msg_clean[:100]}", reason="Lệnh được AI trích xuất từ cuộc hội thoại Chat", trace_id=trace_id, ai_meta=chat_meta, home_state=hs)
            exec_res, pending_approval = disp["exec_results"], disp["pending_approval"]
        reply, vision_out, exec_dicts = await self._ctx_builder.finalize_chat_turn(msg_clean=msg_clean, session_id=session_id, reply=str(res.get("reply") or ""), house_ctx=house_ctx, llm_res=res, raw_actions=raw_actions, exec_res=exec_res, pending_approval=pending_approval, captured_pref=pref, trace_id=trace_id, profile=routing.profile)
        stages.extend(["EVALUATE", "REFLECT"])
        refs = self._reflect_exec(exec_res, trace_id, msg_clean)
        outcome = "error" if res.get("error") else ("pending_approval" if pending_approval else (refs[0]["verdict"] if refs else "advisory"))
        if hasattr(sup, "task_tracker"): sup.task_tracker.record_step_outcome(session_id, step_ok=not bool(res.get("error")), verified=bool(exec_res and all(getattr(r, "verified", False) for r in exec_res)), failure_reason=str(res.get("error")) if res.get("error") else None)
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=msg_clean, outcome=outcome, confidence=0.85 if not res.get("error") else 0.25, sit_ctx=sit_ctx, dq=dq, stages_run=stages, exec_results=exec_res, extra_unknowns=[str(res["error"])] if res.get("error") else None, non_exec_verdict=("advisory", "advisory", reply[:200]) if not exec_res and pending_approval is None else None, owner_id=owner_id)
        return self._chat_resp(reply, trace_id=trace_id, profile=routing.profile, t0=t0, pref=pref, actions=exec_dicts, pending=pending_approval, vision=vision_out, provider=str(res.get("provider_used") or ""), model=str(res.get("model_used") or ""), error=res.get("error"))

    async def process_direct_ui(self, action: ProposedAction, *, summary: str, reason: str = "", mode: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
        t0, trace_id = time.time(), f"trc_{uuid.uuid4().hex[:12]}"
        try:
            hs, sit_ctx, dq, ha_conn = self._observe()
            routing = self._router.route(trigger_source="direct_ui", message=summary, home_state=hs, situational_context=sit_ctx, kill_switch_active=self._sup.kill_switch_active, ha_connected=ha_conn)
        except Exception as exc:
            logger.error("process_direct_ui fail-closed error: %s", exc)
            fb = RoutingDecision(PROFILE_FAST_REFUSE_OR_DEFER, "direct_ui", ("OBSERVE", "DECIDE"), ("REFLECT",), "simple", "high", False, 0, False, f"Fail-closed: {exc}")
            await self._save_trace(trace_id=trace_id, t0=t0, routing=fb, input_summary=summary, outcome="error_fail_closed", confidence=0.0, sit_ctx=None, dq=None, stages_run=["OBSERVE", "REFLECT"], extra_unknowns=[str(exc)], non_exec_verdict=("blocked_safe", "safety_refusal", str(exc)), owner_id=owner_id)
            return {"trace_id": trace_id, "exec_results": [], "pending_approval": None, "pipeline_profile": fb.profile, "error": str(exc)}
        sanitized = ProposedAction(domain=action.domain, service=action.service, entity_id=action.entity_id, data={k: v for k, v in dict(action.data or {}).items() if not str(k).startswith("_")}, reason=action.reason or reason, manager="api_gateway", expected_state=action.expected_state, command_origin="user_direct_ui", auto_confirm=False)
        disp = await self._sup.autonomy_gate.dispatch([sanitized], server_origin="user_direct_ui", origin_grant=self._sup._ui_origin_grant, summary=summary, reason=reason or sanitized.reason, trace_id=trace_id, home_state=hs, mode=mode if mode is not None else self._sup.current_mode)
        refs = self._reflect_exec(disp["exec_results"], trace_id, summary)
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=summary, outcome=refs[0]["verdict"] if refs else ("pending_approval" if disp.get("pending_approval") else "completed"), confidence=0.95, sit_ctx=sit_ctx, dq=dq, stages_run=["OBSERVE", "DECIDE", "GATE", "ACT", "VERIFY", "REFLECT"], exec_results=disp["exec_results"], owner_id=owner_id)
        return {**disp, "pipeline_profile": routing.profile}

    async def process_event_batch(self, batch: list[Any], *, run_managers_cb: Any) -> dict[str, Any]:
        t0, trace_id = time.time(), f"trc_{uuid.uuid4().hex[:12]}"
        hs, sit_ctx, dq, ha_conn = self._observe()
        has_crit = any(getattr(ev, "severity", "") == "critical" for ev in batch)
        summary = ", ".join(f"{getattr(ev, 'entity_id', '')}:{getattr(ev, 'new_state', '')}" for ev in batch[:5]) or "event_batch"
        run_meta = await run_managers_cb(trace_id)
        routing = self._router.route(trigger_source="event_batch", message=summary, home_state=hs, situational_context=sit_ctx, kill_switch_active=self._sup.kill_switch_active, ha_connected=ha_conn, has_critical_event=has_crit, routine_skipped=bool((run_meta or {}).get("all_skipped", False)))
        exec_res = (run_meta or {}).get("exec_results") or []
        self._reflect_exec(exec_res, trace_id, summary)
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=f"EventBatch({len(batch)}): {summary}", outcome=str((run_meta or {}).get("outcome") or "completed"), confidence=0.85, sit_ctx=sit_ctx, dq=dq, stages_run=list(routing.cognitive_stages) + ["REFLECT"], exec_results=exec_res)
        return {"trace_id": trace_id, "pipeline_profile": routing.profile, "meta": run_meta}

    async def record_manager_cycle_trace(self, *, trace_id: str, manager_name: str, summary: str, outcome: str, exec_results: list[Any] | None = None, error: str | None = None) -> None:
        t0, (hs, sit_ctx, dq, ha_conn) = time.time(), self._observe()
        routing = self._router.route(trigger_source="manager_cycle", message=f"{manager_name}: {summary}", home_state=hs, situational_context=sit_ctx, kill_switch_active=self._sup.kill_switch_active, ha_connected=ha_conn)
        self._reflect_exec(exec_results or [], trace_id, summary)
        non_exec = ("advisory", "advisory", summary or f"{manager_name}:{outcome}") if not exec_results and outcome != "pending_approval" else None
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=f"ManagerCycle[{manager_name}]: {summary}"[:500], outcome=outcome, confidence=0.25 if error else 0.85, sit_ctx=sit_ctx, dq=dq, stages_run=["OBSERVE", "UNDERSTAND", "REASON", "DECIDE", *(["GATE", "ACT", "VERIFY"] if exec_results else []), "REFLECT"], exec_results=exec_results, extra_unknowns=[error] if error else None, non_exec_verdict=non_exec)

    async def process_proactive_incident(self, incident: Any, *, home_state: dict[str, Any] | None = None, allow_llm_reasoning: bool = True) -> dict[str, Any]:
        sup, t0, trace_id = self._sup, time.time(), f"trc_{uuid.uuid4().hex[:12]}"
        hs, sit_ctx, dq, ha_conn = self._observe(home_state)
        routing = self._router.route(trigger_source="proactive_scan", message=incident.summary, home_state=hs, situational_context=sit_ctx, kill_switch_active=sup.kill_switch_active, ha_connected=ha_conn, incident=incident)
        stages, reasoning_dict, plan_dict, exec_res, pending = ["OBSERVE", "UNDERSTAND"], None, None, [], None
        if routing.requires_llm and allow_llm_reasoning and hasattr(sup, "reasoning_engine"):
            stages.append("REASON")
            try:
                rr = await sup.reasoning_engine.analyze(incident.summary, domain_hint="energy" if any(k in incident.topic_key for k in ("battery", "pv", "load")) else "general", extra_context=incident.metadata, situational_context=sit_ctx)
                reasoning_dict = rr.to_dict()
            except Exception as exc:
                logger.debug("Proactive ReasoningEngine fail-closed (%s): %s", incident.topic_key, exc)
        if routing.profile == PROFILE_FULL_PLANNING and hasattr(sup, "planning_engine"):
            stages.extend(["PLAN", "DECIDE", "GATE", "ACT", "VERIFY"])
            plan_dict = await sup.planning_engine.build_and_run_energy_optimization_plan(goal=f"Tối ưu điện năng: {incident.title}", home_state=hs, execute=True, trace_id=trace_id, record_trace=False)
            pending = plan_dict.get("pending_approval")
        elif incident.suggested_actions and routing.allow_execution:
            stages.extend(["DECIDE", "GATE", "ACT", "VERIFY"])
            disp = await sup.dispatch_governed_actions(incident.suggested_actions, server_origin="ai_proactive", origin_grant=sup._ai_origin_grant, summary=incident.title, reason=incident.summary, trace_id=trace_id, home_state=hs)
            exec_res, pending = disp["exec_results"], disp["pending_approval"]
        stages.extend(["EVALUATE", "REFLECT"])
        refs = self._reflect_exec(exec_res, trace_id, incident.summary)
        outcome = plan_dict.get("status") if isinstance(plan_dict, dict) else ("pending_approval" if pending else (refs[0]["verdict"] if refs else ("deferred_disconnected" if not routing.allow_execution else "advisory")))
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=f"Proactive[{incident.topic_key}]: {incident.title}", outcome=str(outcome), confidence=0.85, sit_ctx=sit_ctx, dq=dq, stages_run=stages, exec_results=exec_res or (plan_dict.get("results") if isinstance(plan_dict, dict) else None), non_exec_verdict=("advisory", "advisory", incident.summary) if not exec_res and pending is None and plan_dict is None else None)
        return {"trace_id": trace_id, "pipeline_profile": routing.profile, "reasoning": reasoning_dict, "plan": plan_dict, "execution": [r.to_dict() for r in exec_res], "pending_approval": pending}

    async def record_planning_trace(self, *, trace_id: str, goal: str, status: str, home_state: dict[str, Any] | None = None, exec_results: list[Any] | None = None, owner_id: str | None = None) -> None:
        t0 = time.time()
        hs, sit_ctx, dq, ha_conn = self._observe(home_state)
        routing = self._router.route(trigger_source="planning", message=goal, home_state=hs, situational_context=sit_ctx, kill_switch_active=self._sup.kill_switch_active, ha_connected=ha_conn)
        await self._save_trace(trace_id=trace_id, t0=t0, routing=routing, input_summary=f"Plan: {goal}", outcome=str(status or "completed"), confidence=0.85 if dq.ha_connected else 0.3, sit_ctx=sit_ctx, dq=dq, stages_run=["OBSERVE", "UNDERSTAND", "PLAN", "DECIDE", "GATE", "ACT", "VERIFY", "REFLECT"], exec_results=exec_results, owner_id=owner_id)

    async def process_planning(self, *, goal: str, home_state: dict[str, Any] | None = None, execute: bool = True, trace_id: str | None = None, routing_override: RoutingDecision | None = None, owner_id: str | None = None) -> dict[str, Any]:
        sup, t0, eff_tid = self._sup, time.time(), trace_id or f"trc_{uuid.uuid4().hex[:12]}"
        try:
            hs, sit_ctx, dq, ha_conn = self._observe(home_state)
            routing = routing_override or self._router.route(trigger_source="planning", message=goal, home_state=hs, situational_context=sit_ctx, kill_switch_active=sup.kill_switch_active, ha_connected=ha_conn)
            plan_doc = await sup.planning_engine.build_and_run_energy_optimization_plan(goal=goal, home_state=hs, execute=execute, trace_id=eff_tid, record_trace=False, owner_id=owner_id)
        except Exception as exc:
            logger.error("process_planning fail-closed error: %s", exc)
            fb = routing_override or RoutingDecision(PROFILE_FAST_REFUSE_OR_DEFER, "planning", ("OBSERVE", "PLAN", "DECIDE"), ("REFLECT",), "complex", "high", False, 0, False, f"Fail-closed: {exc}")
            await self._save_trace(trace_id=eff_tid, t0=t0, routing=fb, input_summary=f"Plan: {goal}", outcome="error_fail_closed", confidence=0.0, sit_ctx=None, dq=None, stages_run=["OBSERVE", "PLAN", "REFLECT"], extra_unknowns=[str(exc)], non_exec_verdict=("blocked_safe", "safety_refusal", str(exc)), owner_id=owner_id)
            return {"plan_id": None, "trace_id": eff_tid, "pipeline_profile": fb.profile, "goal": goal, "status": "error_fail_closed", "steps": [], "actions": [], "results": [], "pending_approval": None, "error": str(exc)}
        await self._save_trace(trace_id=eff_tid, t0=t0, routing=routing, input_summary=f"Plan: {goal}", outcome=str(plan_doc.get("status") or "completed"), confidence=0.85 if dq.ha_connected else 0.3, sit_ctx=sit_ctx, dq=dq, stages_run=list(UNIFIED_PIPELINE_STAGES), exec_results=plan_doc.get("results") or [], owner_id=owner_id)
        plan_doc["trace_id"], plan_doc["pipeline_profile"] = eff_tid, routing.profile
        return plan_doc

    async def process_request(self, trigger_source: str, payload: dict[str, Any], *, owner_id: str | None = None) -> dict[str, Any]:
        """Unified entrypoint for /cognitive/process & tests (NEVER bypasses SingleAutonomyGate)."""
        trig = str(trigger_source or "chat").strip().lower()
        if trig in ("chat", "api_cognitive"):
            return await self.process_chat(str(payload.get("message") or ""), history=payload.get("history"), session_id=str(payload.get("session_id") or "default"), trigger_source=trig, owner_id=owner_id)
        if trig == "planning":
            return await self.process_planning(goal=str(payload.get("goal") or "Tối ưu điện năng"), home_state=payload.get("home_state"), execute=bool(payload.get("execute", True)), owner_id=owner_id)
        if trig == "direct_ui" and isinstance(payload.get("action"), ProposedAction):
            return await self.process_direct_ui(payload["action"], summary=str(payload.get("summary") or "UI control"), reason=str(payload.get("reason") or ""), mode=payload.get("mode"), owner_id=owner_id)
        raise ValueError(f"trigger_source không được hỗ trợ: {trigger_source!r}")
