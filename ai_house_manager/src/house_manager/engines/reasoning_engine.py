"""Reasoning Engine: bounded multi-step ReAct analysis over ToolRegistry & ModelRouter."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from house_manager.engines.ai_brain import AIBrain, _FOREIGN_SCRIPT_RE
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.model_router import ModelRouter
from house_manager.engines.policy_engine import ProposedAction
from house_manager.engines.tool_registry import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass
class ReasoningResult:
    """Structured root-cause analysis and action proposals produced by ReasoningEngine."""

    question: str
    root_cause: str
    analysis: str
    risk_level: str = "low"
    confidence: float = 0.7
    evidence: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    proposed_actions: list[ProposedAction] = field(default_factory=list)
    rejected_unsafe_actions: list[dict[str, Any]] = field(default_factory=list)
    missing_data: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarifying_question: str = ""
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    tier_used: str = "reasoning"
    provider_used: str = ""
    model_used: str = ""
    used_fallback: bool = False
    deterministic_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "root_cause": self.root_cause,
            "analysis": self.analysis,
            "risk_level": self.risk_level,
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "recommendations": list(self.recommendations),
            "proposed_actions": [
                {
                    "domain": a.domain,
                    "service": a.full_service,
                    "entity_id": a.entity_id,
                    "data": dict(a.data or {}),
                    "reason": a.reason,
                    "manager": a.manager,
                    "expected_state": a.expected_state,
                }
                for a in self.proposed_actions
            ],
            "rejected_unsafe_actions": list(self.rejected_unsafe_actions),
            "missing_data": list(self.missing_data),
            "needs_clarification": self.needs_clarification,
            "clarifying_question": self.clarifying_question,
            "tool_trace": list(self.tool_trace),
            "tier_used": self.tier_used,
            "provider_used": self.provider_used,
            "model_used": self.model_used,
            "used_fallback": self.used_fallback,
            "deterministic_fallback": self.deterministic_fallback,
        }


class ReasoningEngine:
    """Multi-factor diagnostic & reasoning engine using bounded ReAct (<= 3 tool steps)."""

    def __init__(
        self,
        tool_registry: ToolRegistry,
        model_router: ModelRouter,
        *,
        max_steps: int = 3,
    ) -> None:
        self._tools = tool_registry
        self._router = model_router
        self._max_steps = max(1, min(int(max_steps), 4))

    def _detect_ambiguous_request(self, question: str, home_ctx: dict[str, Any]) -> str | None:
        """Detect underspecified/ambiguous control requests that MUST ask for clarification instead of guessing."""
        q_l = " ".join((question or "").strip().lower().split())
        if not q_l:
            return "Gia đình muốn em kiểm tra hoặc hỗ trợ thiết bị/khu vực cụ thể nào ạ?"

        # 1. Vague deictic control request without naming a target ("tắt cái đó", "bật nó đi", "chỉnh giúp tôi")
        vague_phrases = (
            "cái đó",
            "cái kia",
            "cái này",
            "thiết bị đó",
            "chỗ đó",
            "phòng đó",
            "tắt nó",
            "bật nó",
            "chỉnh nó",
            "tắt giúp",
            "bật giúp",
            "xử lý đi",
            "làm mát đi",
            "tối ưu đi",
        )
        action_verbs = ("tắt", "bật", "chỉnh", "mở", "đóng", "tăng", "giảm", "xử lý")
        has_action_verb = any(v in q_l for v in action_verbs)
        is_all_scope = any(k in q_l for k in ("tất cả", "toàn bộ", "hết ", "cả nhà"))

        rooms_map = (home_ctx.get("room_temperatures_c") or {})
        room_names = [str(rn).strip().lower() for rn in rooms_map.keys() if str(rn).strip()]
        mentions_room = any(rn in q_l for rn in room_names) or any(
            short in q_l
            for rn in room_names
            for short in (rn.replace("phòng ngủ ", "").replace("phòng ", "").strip(),)
            if len(short) >= 2
        )

        if has_action_verb and not is_all_scope and not mentions_room:
            if any(vp in q_l for vp in vague_phrases) and not any(
                k in q_l for k in ("điều hòa", "máy lạnh", "quạt", "đèn", "rèm", "robot", "bình nước nóng", "máy bơm")
            ):
                return (
                    "Yêu cầu của gia đình chưa nêu rõ tên thiết bị và phòng cụ thể — "
                    "gia đình vui lòng cho em biết muốn điều khiển thiết bị nào ở phòng nào ạ?"
                )
            ec = home_ctx.get("exact_counts") or {}
            if any(k in q_l for k in ("điều hòa", "máy lạnh")) and int(ec.get("climates_total", 0)) > 1:
                active_acs = [str(c.get("name") or c.get("entity_id")) for c in (ec.get("active_climates") or [])]
                ac_hint = f" (đang bật: {', '.join(active_acs)})" if active_acs else ""
                return (
                    f"Nhà mình có nhiều điều hòa{ac_hint} và yêu cầu chưa chỉ rõ phòng cụ thể — "
                    f"gia đình muốn em điều chỉnh máy điều hòa ở phòng nào và nhiệt độ bao nhiêu độ ạ?"
                )
            if "đèn" in q_l and int(ec.get("lights_total", 0)) > 1:
                return (
                    "Nhà mình có nhiều đèn ở các phòng khác nhau — "
                    "gia đình muốn bật/tắt đèn ở phòng hoặc khu vực nào ạ?"
                )
        return None

    def _sanitize_proposed_actions(
        self,
        actions: list[ProposedAction],
        home_ctx: dict[str, Any],
    ) -> tuple[list[ProposedAction], list[dict[str, Any]]]:
        """Filter LLM-proposed actions against PolicyEngine invariants & known HA entities before returning."""
        sup = getattr(self._tools, "_sup", None)
        policy = getattr(getattr(sup, "action_gateway", None), "_policy", None)
        ctx_eng = getattr(sup, "context_engine", None)
        known_states = ctx_eng.get_all_states() if ctx_eng is not None and hasattr(ctx_eng, "get_all_states") else {}
        full_hs = sup.get_home_state() if sup is not None and hasattr(sup, "get_home_state") else home_ctx

        safe: list[ProposedAction] = []
        rejected: list[dict[str, Any]] = []
        for act in actions:
            act.command_origin = "ai_proactive"
            act.auto_confirm = False
            act.data = {k: v for k, v in dict(act.data or {}).items() if not str(k).startswith("_")}

            if policy is not None:
                risk = policy.classify_action_risk(act, context_snapshot=full_hs)
                if risk == "FORBIDDEN":
                    rejected.append(
                        {
                            "service": act.full_service,
                            "entity_id": act.entity_id,
                            "reason": "Bị chặn bởi rào an toàn bất biến (FORBIDDEN)",
                        }
                    )
                    continue
                if act.entity_id and known_states and act.domain not in ("notify", "zalo_bot", "tts"):
                    if act.entity_id not in known_states:
                        rejected.append(
                            {
                                "service": act.full_service,
                                "entity_id": act.entity_id,
                                "reason": f"Thiết bị không tồn tại trên Home Assistant: {act.entity_id}",
                            }
                        )
                        continue
                    cur_st = str((known_states.get(act.entity_id) or {}).get("state") or "").lower()
                    if cur_st in ("unavailable", "unknown"):
                        rejected.append(
                            {
                                "service": act.full_service,
                                "entity_id": act.entity_id,
                                "reason": f"Thiết bị đang ở trạng thái '{cur_st}', không được phép điều khiển",
                            }
                        )
                        continue
            safe.append(act)
        return safe, rejected

    @staticmethod
    def _collect_telemetry_gaps(home_ctx: dict[str, Any], observations: list[dict[str, Any]]) -> list[str]:
        gaps: list[str] = []
        fresh = home_ctx.get("data_freshness") or {}
        if fresh.get("ha_connected") is False:
            gaps.append("Mất kết nối tới Home Assistant")
        if fresh.get("is_stale_snapshot"):
            gaps.append("Dữ liệu snapshot toàn nhà đang cũ (stale)")
        for obs in observations:
            res = obs.get("result")
            if isinstance(res, str) and ("error" in res.lower() or "không" in res.lower() or "failed" in res.lower()):
                gaps.append(f"Tool '{obs.get('tool')}' trả về lỗi/thiếu dữ liệu: {res[:120]}")
            elif isinstance(res, dict):
                ht = res.get("history_trends")
                if isinstance(ht, dict) and ht.get("history_error"):
                    gaps.append(f"Thiếu dữ liệu lịch sử HA: {ht['history_error']}")
                if res.get("exists") is False:
                    gaps.append(f"Entity không tồn tại: {res.get('entity_id')}")
        # Deduplicate preserving order
        seen: set[str] = set()
        out: list[str] = []
        for g in gaps:
            if g not in seen:
                seen.add(g)
                out.append(g)
        return out

    async def analyze(
        self,
        question: str,
        *,
        domain_hint: str = "general",
        tier: str = "reasoning",
        extra_context: dict[str, Any] | None = None,
        situational_context: dict[str, Any] | None = None,
    ) -> ReasoningResult:
        """Analyze a multi-factor household question or anomaly using ReAct tool calls."""
        base_state_res = await self._tools.execute("get_home_state", {})
        home_ctx = base_state_res.get("data") if base_state_res.get("ok") else {}
        tool_trace: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []

        # Deterministic ambiguity guard: ask clarifying question instead of guessing target room/device
        clarify_q = self._detect_ambiguous_request(question, home_ctx)
        if clarify_q:
            return ReasoningResult(
                question=question,
                root_cause="Yêu cầu chưa đủ cụ thể về thiết bị hoặc phòng cần tác động.",
                analysis=clarify_q,
                risk_level="low",
                confidence=0.95,
                evidence=["ambiguous_request_detected"],
                recommendations=[clarify_q],
                proposed_actions=[],
                missing_data=["target_device_or_room"],
                needs_clarification=True,
                clarifying_question=clarify_q,
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        sys_prompt = (
            "Bạn là Bộ máy Suy luận (Reasoning Engine) của Quản gia AI Home Assistant.\n"
            "NHIỆM VỤ: Phân tích đa yếu tố, tìm NGUYÊN NHÂN GỐC RỄ (không chỉ mô tả lại hiện tượng), "
            "đánh giá rủi ro và đề xuất phương án an toàn.\n"
            "QUY TẮC TUYỆT ĐỐI:\n"
            "1) Viết 100% tiếng Việt (KHÔNG chữ Hán).\n"
            "2) CHỈ dùng số liệu thực tế từ `home_state` và `observations`. Nếu thiếu dữ liệu/cảm biến offline/stale, "
            "ghi rõ vào `missing_data`, hạ thấp `confidence` và TUYỆT ĐỐI KHÔNG bịa hay đề xuất hành động liều lĩnh.\n"
            "3) TUYỆT ĐỐI KHÔNG đề xuất hành động trên modbus, lock, automation, inverter, SOC, camera; "
            "KHÔNG tự tắt điều hòa ở phòng có người hoặc phòng `occupancy_status == 'unknown'`; "
            "KHÔNG suy luận người đang ở phòng cụ thể chỉ vì `person.* == home`.\n"
            "4) Nếu yêu cầu mơ hồ hoặc thiếu thông tin quyết định, đặt `needs_clarification=true`, điền `clarifying_question` và để `actions: []`.\n"
            "5) Nếu cần thêm dữ liệu lịch sử hoặc bộ nhớ, trả JSON gọi 1 tool hợp lệ:\n"
            '   {"tool_call": {"name": "<tool_name>", "args": {...}}}\n'
            "6) Khi đã đủ dữ kiện để kết luận, trả JSON kết quả cuối:\n"
            '   {"root_cause": str, "analysis": str, "risk_level": "low|medium|high|critical", '
            '"confidence": 0.0..1.0, "evidence": [str], "recommendations": [str], '
            '"missing_data": [str], "needs_clarification": bool, "clarifying_question": str, '
            '"actions": [{"domain": str, "service": str, "entity_id": str, "data": object, "reason": str}]}\n'
            "7) Với `memory_provenance`: ưu tiên `active_owner_assertions` > `verified_habits_and_lessons` > `behavioral_clean_evidence` > `legacy_memories`; "
            "KHÔNG nâng hạng `legacy_memories` hoặc `behavioral_clean_evidence` thành xác nhận của chủ nhà; "
            "KHÔNG dùng `stale_memories` như sự thật hiện hành; khi có `open_conflicts`, giữ cả hai phía và không tự giải quyết."
        )

        from house_manager.engines.memory_context_adapter import (
            build_memory_context,
            derive_vn_context_dims,
            summarize_memory_context_provenance,
        )

        raw_mem_ctx = (extra_context or {}).get("memory_context") if isinstance(extra_context, dict) else None
        if raw_mem_ctx is None:
            try:
                sup_ref = getattr(self._tools, "_sup", None)
                mem_eng = getattr(sup_ref, "memory_engine", None)
                mem_conn = getattr(mem_eng, "_conn", None)
                if mem_conn is not None:
                    per_now, dt_now = derive_vn_context_dims()
                    raw_mem_ctx = await build_memory_context(
                        mem_conn,
                        query=question,
                        period=per_now,
                        day_type=dt_now,
                    )
            except Exception:
                raw_mem_ctx = None
        try:
            prov_view = summarize_memory_context_provenance(raw_mem_ctx)
        except Exception:
            prov_view = summarize_memory_context_provenance(None)

        epistemic_extra: dict[str, Any] = {}
        if isinstance(situational_context, dict):
            from house_manager.engines.context_model import unfreeze_for_json

            inf_c = unfreeze_for_json(situational_context.get("inferred_context") or {})
            pred_c = unfreeze_for_json(situational_context.get("predictions") or {})
            epistemic_extra = {
                "inferred_context": {
                    "fact_type": "inferred_context",
                    "household_mode": inf_c.get("household_mode") if isinstance(inf_c, dict) else None,
                    "sleeping_state": inf_c.get("sleeping_state") if isinstance(inf_c, dict) else None,
                    "guest_present": inf_c.get("guest_present") if isinstance(inf_c, dict) else None,
                },
                "predictions": {"fact_type": "prediction", "items": pred_c if isinstance(pred_c, dict) else {}},
            }

        last_meta: dict[str, Any] = {}
        for step in range(self._max_steps + 1):
            can_call_tool = step < self._max_steps
            payload = {
                "question": question,
                "domain_hint": domain_hint,
                "home_state": home_ctx,
                "epistemic_context": epistemic_extra,
                "memory_provenance": prov_view,
                "extra_context": extra_context or {},
                "available_tools": self._tools.list_specs() if can_call_tool else [],
                "observations": observations,
                "instruction": (
                    "Có thể gọi thêm tối đa 1 tool nếu thiếu dữ kiện, hoặc trả JSON kết luận cuối."
                    if can_call_tool
                    else "Đã hết lượt gọi tool — BẮT BUỘC trả JSON kết luận cuối ngay bây giờ."
                ),
            }
            resp = await self._router.complete_json(
                tier=tier,
                system_prompt=sys_prompt,
                user_payload=json.dumps(payload, ensure_ascii=False),
            )
            last_meta = resp
            if not resp.get("ok"):
                break

            parsed = AIBrain._try_parse_json_object(str(resp.get("raw") or ""))
            if not isinstance(parsed, dict):
                break

            tool_call = parsed.get("tool_call")
            if can_call_tool and isinstance(tool_call, dict) and tool_call.get("name"):
                t_name = str(tool_call["name"]).strip()
                t_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
                t_out = await self._tools.execute(t_name, t_args)
                trace_entry = {
                    "step": step + 1,
                    "tool": t_name,
                    "args": t_args,
                    "ok": bool(t_out.get("ok")),
                    "latency_ms": t_out.get("latency_ms", 0),
                    "error": t_out.get("error"),
                }
                tool_trace.append(trace_entry)
                observations.append({"tool": t_name, "result": t_out.get("data") if t_out.get("ok") else t_out.get("error")})
                continue

            # Final structured answer
            root_cause = str(parsed.get("root_cause") or "").strip()
            analysis = str(parsed.get("analysis") or "").strip()
            if (not root_cause and not analysis) or _FOREIGN_SCRIPT_RE.search(root_cause + " " + analysis):
                break

            plan = AIBrain._parse_plan(
                "ai_proactive",
                json.dumps({"summary": analysis or root_cause, "actions": parsed.get("actions") or []}, ensure_ascii=False),
            )
            safe_actions, rejected_actions = self._sanitize_proposed_actions(plan.actions, home_ctx)
            auto_gaps = self._collect_telemetry_gaps(home_ctx, observations)
            llm_missing = [str(x) for x in (parsed.get("missing_data") or []) if str(x).strip()]
            combined_missing = list(dict.fromkeys([*llm_missing, *auto_gaps]))

            risk = str(parsed.get("risk_level") or "low").lower()
            if risk not in ("low", "medium", "high", "critical"):
                risk = "low"
            try:
                conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.75))))
            except (TypeError, ValueError):
                conf = 0.75
            if auto_gaps:
                conf = min(conf, 0.55)
            needs_clarify = bool(parsed.get("needs_clarification", False))
            clarifying_q = str(parsed.get("clarifying_question") or "").strip()

            return ReasoningResult(
                question=question,
                root_cause=root_cause or analysis,
                analysis=analysis or root_cause,
                risk_level=risk,
                confidence=conf,
                evidence=[str(x) for x in (parsed.get("evidence") or []) if str(x).strip()],
                recommendations=[str(x) for x in (parsed.get("recommendations") or []) if str(x).strip()],
                proposed_actions=safe_actions,
                rejected_unsafe_actions=rejected_actions,
                missing_data=combined_missing,
                needs_clarification=needs_clarify,
                clarifying_question=clarifying_q,
                tool_trace=tool_trace,
                tier_used=str(resp.get("tier") or tier),
                provider_used=str(resp.get("provider_used") or ""),
                model_used=str(resp.get("model_used") or ""),
                used_fallback=bool(resp.get("used_fallback", False)),
                deterministic_fallback=False,
            )

        # Deterministic zero-hallucination fallback when LLM is offline or returned invalid output
        return await self._deterministic_fallback_analysis(
            question,
            domain_hint=domain_hint,
            home_ctx=home_ctx,
            observations=observations,
            tool_trace=tool_trace,
            last_error=str(last_meta.get("error") or ""),
            memory_provenance=prov_view,
        )

    async def _deterministic_fallback_analysis(
        self,
        question: str,
        *,
        domain_hint: str,
        home_ctx: dict[str, Any],
        observations: list[dict[str, Any]],
        tool_trace: list[dict[str, Any]],
        last_error: str,
        memory_provenance: dict[str, Any] | None = None,
    ) -> ReasoningResult:
        """Synthesize an honest, factual Vietnamese diagnosis purely from Python tools when LLM is unavailable."""
        q_l = question.lower()
        evidence: list[str] = []
        recommendations: list[str] = []
        missing_data: list[str] = self._collect_telemetry_gaps(home_ctx, observations)
        risk = "low"
        if isinstance(memory_provenance, dict):
            for cf in memory_provenance.get("open_conflicts") or []:
                evidence.append(
                    f"unresolved_memory_conflict:{cf.get('entity_id')}:{cf.get('left_value')}vs{cf.get('right_value')}"
                )
                recommendations.append(
                    f"Còn xung đột chưa giải quyết cho {cf.get('entity_id')}: "
                    f"{cf.get('left_value')} ({cf.get('left_provenance')}) vs {cf.get('right_value')} ({cf.get('right_provenance')}) — cần chủ nhà xác nhận."
                )
            for st_m in memory_provenance.get("stale_memories") or []:
                evidence.append(f"stale_memory_excluded:{st_m.get('memory_id')}")

        fresh = home_ctx.get("data_freshness") or {}
        if fresh.get("ha_connected") is False:
            return ReasoningResult(
                question=question,
                root_cause="Đang mất kết nối tới Home Assistant nên không thể xác minh trạng thái thời gian thực.",
                analysis="Hệ thống tạm không nhận được dữ liệu live từ Home Assistant; từ chối kết luận và điều khiển cho đến khi kết nối phục hồi.",
                risk_level="high",
                confidence=1.0,
                evidence=["ha_connected=False"],
                recommendations=["Kiểm tra kết nối mạng/Supervisor giữa Add-on và Home Assistant Core."],
                missing_data=list(dict.fromkeys(["live_ha_states", *missing_data])),
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        pres = home_ctx.get("presence") or {}
        ec = home_ctx.get("exact_counts") or {}
        en_ctx = home_ctx.get("energy") or {}
        anom = home_ctx.get("anomalies") or {}

        # Presence / room occupancy question: NEVER infer specific room from person.* == home!
        if any(k in q_l for k in ("ở phòng nào", "phòng nào có người", "ai đang ở", "trong phòng", "có ai trong")):
            home_ppl = pres.get("people_home") or []
            occ_rooms = pres.get("occupied_rooms") or []
            unk_rooms = pres.get("unknown_occupancy_rooms") or []
            ev_list = [
                f"people_home_count={pres.get('people_home_count', 0)}",
                f"occupied_rooms={len(occ_rooms)}",
                f"unknown_occupancy_rooms={len(unk_rooms)}",
            ]
            if home_ppl and not occ_rooms and unk_rooms:
                root = (
                    f"Hiện có {len(home_ppl)} thành viên ở nhà ({', '.join(home_ppl)}), "
                    f"nhưng chưa có cảm biến hiện diện cấp phòng nên không thể xác định chính xác ai đang ở phòng nào "
                    f"({len(unk_rooms)} phòng ở trạng thái chưa rõ)."
                )
                return ReasoningResult(
                    question=question,
                    root_cause=root,
                    analysis=root,
                    risk_level="low",
                    confidence=0.85,
                    evidence=ev_list,
                    recommendations=["Không tự động tắt điều hòa/đèn ở các phòng chưa xác định rõ trạng thái trống."],
                    missing_data=list(dict.fromkeys(["room_level_presence_sensors", *missing_data])),
                    tool_trace=tool_trace,
                    deterministic_fallback=True,
                )

        # Energy domain analysis (handles low battery + rising PV, low PV + high load, missing/stale sensors)
        if domain_hint == "energy" or any(k in q_l for k in ("pin", "điện", "soc", "pv", "xả", "tải")):
            en_res = await self._tools.execute("get_energy_analysis", {"hours_back": 2.0})
            tool_trace.append({"step": len(tool_trace) + 1, "tool": "get_energy_analysis", "args": {"hours_back": 2.0}, "ok": bool(en_res.get("ok")), "latency_ms": en_res.get("latency_ms", 0)})
            en_data = en_res.get("data") or {}
            en = en_data.get("energy") or en_ctx
            pred = en.get("prediction") or {}
            factors = list(en_data.get("contributing_factors") or [])
            evidence.extend(factors)

            ht = en_data.get("history_trends") or {}
            if isinstance(ht, dict) and ht.get("history_error"):
                missing_data.append(f"Thiếu dữ liệu lịch sử HA: {ht['history_error']}")

            soc = en.get("battery_soc_pct")
            pv_kw = en.get("pv_power_kw")
            load_kw = en.get("load_power_kw")
            flow = en.get("battery_flow")

            if soc is None or pv_kw is None or load_kw is None:
                missing_fields = [name for name, val in (("battery_soc", soc), ("pv_power", pv_kw), ("load_power", load_kw)) if val is None]
                missing_data.extend(missing_fields)
            if not pred.get("soc_fresh", True) or not pred.get("battery_power_fresh", True):
                missing_data.append("energy_telemetry_unreliable")
                root = "Dữ liệu cảm biến điện năng (SOC/công suất) đang thiếu hoặc không đủ mới — chưa đủ tin cậy để kết luận hay cắt tải tự động."
                return ReasoningResult(
                    question=question,
                    root_cause=root,
                    analysis=root,
                    risk_level="medium",
                    confidence=0.45,
                    evidence=evidence or ["unreliable_energy_telemetry"],
                    recommendations=["Chưa thực hiện cắt tải tự động khi dữ liệu SOC/công suất chưa hợp lệ."],
                    missing_data=list(dict.fromkeys(missing_data)),
                    tool_trace=tool_trace,
                    deterministic_fallback=True,
                )

            # Case A: Low battery BUT PV is actively rising / charging the battery -> recovery, do NOT panic-shed!
            pv_trend_delta = (ht.get("pv_total_power") or {}).get("delta") if isinstance(ht, dict) else None
            if soc is not None and soc <= 35.0 and (flow == "charging" or (pv_trend_delta is not None and pv_trend_delta > 300.0 and pv_kw is not None and load_kw is not None and pv_kw >= load_kw)):
                root = (
                    f"Pin đang ở mức thấp ({soc}%) nhưng công suất điện mặt trời PV ({pv_kw} kW) đang tăng "
                    f"và sạc bù vào pin (tải {load_kw} kW, dòng pin {en.get('battery_power_kw')} kW) — hệ thống đang hồi phục ổn định."
                )
                evidence.append("battery_recovering_via_rising_pv")
                recommendations.append("Chưa cần cắt tải đột ngột; tiếp tục theo dõi đến khi pin vượt ngưỡng an toàn và hạn chế bật thêm tải nặng cùng lúc.")
                return ReasoningResult(
                    question=question,
                    root_cause=root,
                    analysis=root,
                    risk_level="low",
                    confidence=0.88,
                    evidence=evidence,
                    recommendations=recommendations,
                    missing_data=list(dict.fromkeys(missing_data)),
                    tool_trace=tool_trace,
                    deterministic_fallback=True,
                )

            if soc is not None and soc <= 30:
                risk = "high"
            elif flow == "discharging" and (load_kw or 0) >= 3.0:
                risk = "medium"
            if en.get("heavy_loads_active"):
                recommendations.append("Cân nhắc giảm bớt tải lớn (tăng nhẹ nhiệt độ điều hòa hoặc tắt phòng trống) để bảo toàn pin; giữ nguyên hệ thống bảo vệ inverter trên Home Assistant.")
            root = "; ".join(factors[:4]) if factors else "Hệ thống điện đang vận hành trong ngưỡng bình thường."
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=f"Phân tích dữ liệu thực tế: {root}",
                risk_level=risk,
                confidence=0.55 if missing_data else 0.85,
                evidence=evidence,
                recommendations=recommendations,
                missing_data=list(dict.fromkeys(missing_data)),
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        # Multi-issue / cross-anomaly aggregation (handles concurrent multi-events honestly!)
        findings: list[tuple[str, str]] = []
        if en_ctx.get("inverter_fault"):
            findings.append(("critical", f"Inverter báo mã lỗi thực tế: {en_ctx.get('inverter_fault')}"))
        if en_ctx.get("offgrid_shed"):
            findings.append(("high", "Hệ thống đang chạy ở chế độ mất điện lưới (off-grid)"))

        for item in anom.get("ac_ineffective_cooling") or []:
            doors = [d.get("name") for d in (item.get("open_doors_in_room") or [])]
            door_note = f" và phát hiện cửa đang mở ({', '.join(doors)}) gây thất thoát nhiệt" if doors else ""
            findings.append(
                (
                    "medium",
                    f"{item.get('name')} chạy làm lạnh {item.get('runtime_minutes')} phút ở {item.get('setpoint')}°C "
                    f"nhưng phòng vẫn {item.get('current_temp')}°C{door_note}",
                )
            )

        for item in anom.get("ac_in_empty_rooms") or []:
            findings.append(("medium", f"{item.get('name')} đang bật ở phòng trống ({item.get('room')})"))

        # Check ACs running in unknown-occupancy rooms (never assume empty!)
        unk_room_names = set(pres.get("unknown_occupancy_rooms") or [])
        ac_in_unknown = [
            c for c in (ec.get("active_climates") or [])
            if c.get("room") in unk_room_names
        ]
        if ac_in_unknown and any(k in q_l for k in ("điều hòa", "máy lạnh", "phòng", "tắt", "bất thường")):
            ac_names = ", ".join(str(c.get("name") or c.get("entity_id")) for c in ac_in_unknown)
            findings.append(
                (
                    "low",
                    f"{ac_names} đang chạy ở phòng chưa xác định được có người hay trống (thiếu cảm biến phòng) — "
                    f"không tự động tắt để tránh làm phiền sinh hoạt",
                )
            )
            missing_data.append("room_occupancy_unverified")

        if findings:
            sev_rank = {"low": 1, "medium": 2, "high": 3, "critical": 4}
            top_risk = max((f[0] for f in findings), key=lambda s: sev_rank.get(s, 1))
            msgs = [f[1] for f in findings]
            root = "; ".join(msgs) + "."
            recommendations.append("Kiểm tra và xử lý các cảnh báo theo thứ tự ưu tiên từ cao xuống thấp; xác minh trực tiếp nếu cảm biến thiếu hoặc mất kết nối.")
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=root,
                risk_level=top_risk,
                confidence=0.55 if missing_data else 0.88,
                evidence=msgs,
                recommendations=recommendations,
                missing_data=list(dict.fromkeys(missing_data)),
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        if missing_data:
            root = "Chưa đủ dữ liệu cảm biến tin cậy để kết luận trạng thái bình thường."
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=f"{root} Thiếu/chưa kiểm tra được: {', '.join(missing_data[:4])}.",
                risk_level="low",
                confidence=0.4,
                evidence=missing_data[:4],
                recommendations=["Kiểm tra cảm biến hoặc bổ sung dữ liệu trước khi thực hiện hành động tự động."],
                missing_data=list(dict.fromkeys(missing_data)),
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        return ReasoningResult(
            question=question,
            root_cause="Chưa phát hiện bất thường nghiêm trọng từ dữ liệu hiện có.",
            analysis=f"Đã kiểm tra trạng thái thực tế của ngôi nhà (AI tạm dùng phân tích cục bộ{f': {last_error}' if last_error else ''}).",
            risk_level="low",
            confidence=0.6,
            evidence=[f"active_devices={(home_ctx.get('exact_counts') or {}).get('total_active_devices', 0)}", *evidence],
            recommendations=recommendations,
            missing_data=list(dict.fromkeys(missing_data)),
            tool_trace=tool_trace,
            deterministic_fallback=True,
        )
