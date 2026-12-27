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
    missing_data: list[str] = field(default_factory=list)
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
            "missing_data": list(self.missing_data),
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

    async def analyze(
        self,
        question: str,
        *,
        domain_hint: str = "general",
        tier: str = "reasoning",
        extra_context: dict[str, Any] | None = None,
    ) -> ReasoningResult:
        """Analyze a multi-factor household question or anomaly using ReAct tool calls."""
        base_state_res = await self._tools.execute("get_home_state", {})
        home_ctx = base_state_res.get("data") if base_state_res.get("ok") else {}
        tool_trace: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []

        sys_prompt = (
            "Bạn là Bộ máy Suy luận (Reasoning Engine) của Quản gia AI Home Assistant.\n"
            "NHIỆM VỤ: Phân tích đa yếu tố, tìm NGUYÊN NHÂN GỐC RỄ (không chỉ mô tả lại hiện tượng), "
            "đánh giá rủi ro và đề xuất phương án an toàn.\n"
            "QUY TẮC TUYỆT ĐỐI:\n"
            "1) Viết 100% tiếng Việt (KHÔNG chữ Hán).\n"
            "2) CHỈ dùng số liệu thực tế từ `home_state` và `observations`. Nếu thiếu dữ liệu/cảm biến offline, ghi rõ vào `missing_data`, TUYỆT ĐỐI KHÔNG bịa.\n"
            "3) TUYỆT ĐỐI KHÔNG đề xuất hành động trên modbus, lock, automation, inverter, SOC, camera.\n"
            "4) Nếu cần thêm dữ liệu lịch sử hoặc bộ nhớ, trả JSON gọi 1 tool hợp lệ:\n"
            '   {"tool_call": {"name": "<tool_name>", "args": {...}}}\n'
            "5) Khi đã đủ dữ kiện để kết luận, trả JSON kết quả cuối:\n"
            '   {"root_cause": str, "analysis": str, "risk_level": "low|medium|high|critical", '
            '"confidence": 0.0..1.0, "evidence": [str], "recommendations": [str], '
            '"missing_data": [str], "actions": [{"domain": str, "service": str, "entity_id": str, "data": object, "reason": str}]}'
        )

        last_meta: dict[str, Any] = {}
        for step in range(self._max_steps + 1):
            can_call_tool = step < self._max_steps
            payload = {
                "question": question,
                "domain_hint": domain_hint,
                "home_state": home_ctx,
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
            risk = str(parsed.get("risk_level") or "low").lower()
            if risk not in ("low", "medium", "high", "critical"):
                risk = "low"
            try:
                conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.75))))
            except (TypeError, ValueError):
                conf = 0.75

            return ReasoningResult(
                question=question,
                root_cause=root_cause or analysis,
                analysis=analysis or root_cause,
                risk_level=risk,
                confidence=conf,
                evidence=[str(x) for x in (parsed.get("evidence") or []) if str(x).strip()],
                recommendations=[str(x) for x in (parsed.get("recommendations") or []) if str(x).strip()],
                proposed_actions=plan.actions,
                missing_data=[str(x) for x in (parsed.get("missing_data") or []) if str(x).strip()],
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
            tool_trace=tool_trace,
            last_error=str(last_meta.get("error") or ""),
        )

    async def _deterministic_fallback_analysis(
        self,
        question: str,
        *,
        domain_hint: str,
        home_ctx: dict[str, Any],
        tool_trace: list[dict[str, Any]],
        last_error: str,
    ) -> ReasoningResult:
        """Synthesize an honest, factual Vietnamese diagnosis purely from Python tools when LLM is unavailable."""
        q_l = question.lower()
        evidence: list[str] = []
        recommendations: list[str] = []
        missing_data: list[str] = []
        risk = "low"

        fresh = home_ctx.get("data_freshness") or {}
        if fresh.get("ha_connected") is False:
            return ReasoningResult(
                question=question,
                root_cause="Đang mất kết nối tới Home Assistant nên không thể xác minh trạng thái thời gian thực.",
                analysis="Hệ thống tạm không nhận được dữ liệu live từ Home Assistant; sẽ tự đồng bộ lại khi kết nối phục hồi.",
                risk_level="high",
                confidence=1.0,
                evidence=["ha_connected=False"],
                recommendations=["Kiểm tra kết nối mạng/Supervisor giữa Add-on và Home Assistant Core."],
                missing_data=["live_ha_states"],
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        if domain_hint == "energy" or any(k in q_l for k in ("pin", "điện", "soc", "pv", "xả", "tải")):
            en_res = await self._tools.execute("get_energy_analysis", {"hours_back": 2.0})
            tool_trace.append({"step": len(tool_trace) + 1, "tool": "get_energy_analysis", "args": {"hours_back": 2.0}, "ok": bool(en_res.get("ok")), "latency_ms": en_res.get("latency_ms", 0)})
            en_data = en_res.get("data") or {}
            en = en_data.get("energy") or {}
            factors = en_data.get("contributing_factors") or []
            evidence.extend(factors)
            soc = en.get("battery_soc_pct")
            if soc is not None and soc <= 30:
                risk = "high"
            elif en.get("battery_flow") == "discharging" and (en.get("load_power_kw") or 0) >= 3.0:
                risk = "medium"
            if en.get("heavy_loads_active"):
                recommendations.append("Cân nhắc giảm bớt tải lớn (tăng nhẹ nhiệt độ điều hòa hoặc tắt bình nước nóng/phòng trống) để bảo toàn pin; giữ nguyên hệ thống bảo vệ inverter trên Home Assistant.")
            root = "; ".join(factors[:3]) if factors else "Hệ thống điện đang vận hành trong ngưỡng bình thường."
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=f"Phân tích dữ liệu thực tế: {root}",
                risk_level=risk,
                confidence=0.85,
                evidence=evidence,
                recommendations=recommendations,
                missing_data=missing_data,
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        anom = home_ctx.get("anomalies") or {}
        dh = home_ctx.get("device_health") or {}
        ineff = anom.get("ac_ineffective_cooling") or []
        if ineff:
            item = ineff[0]
            doors = [d.get("name") for d in (item.get("open_doors_in_room") or [])]
            door_note = f" và phát hiện cửa đang mở ({', '.join(doors)}) gây thất thoát nhiệt" if doors else ""
            root = (
                f"{item.get('name')} chạy làm lạnh {item.get('runtime_minutes')} phút ở {item.get('setpoint')}°C "
                f"nhưng phòng vẫn {item.get('current_temp')}°C{door_note}."
            )
            evidence.append(root)
            recommendations.append("Đóng kín cửa/cửa sổ trong phòng và kiểm tra lưới lọc hoặc chế độ làm lạnh của điều hòa.")
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=root,
                risk_level="medium",
                confidence=0.9,
                evidence=evidence,
                recommendations=recommendations,
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        if (dh.get("critical_offline_entities") or []) or (dh.get("stale_entities") or []):
            off_names = [o.get("name") for o in (dh.get("critical_offline_entities") or [])]
            stale_names = [s.get("name") for s in (dh.get("stale_entities") or [])]
            parts = []
            if off_names:
                parts.append(f"thiết bị trọng yếu mất kết nối: {', '.join(off_names)}")
            if stale_names:
                parts.append(f"cảm biến telemetry đứng số lâu: {', '.join(stale_names)}")
            root = "Phát hiện " + "; ".join(parts) + "."
            return ReasoningResult(
                question=question,
                root_cause=root,
                analysis=root,
                risk_level="high" if off_names else "medium",
                confidence=0.9,
                evidence=parts,
                recommendations=["Kiểm tra kết nối thiết bị/tích hợp tương ứng trên Home Assistant."],
                tool_trace=tool_trace,
                deterministic_fallback=True,
            )

        return ReasoningResult(
            question=question,
            root_cause="Chưa phát hiện bất thường nghiêm trọng từ dữ liệu hiện có.",
            analysis=f"Đã kiểm tra trạng thái thực tế của ngôi nhà (AI tạm dùng phân tích cục bộ{f': {last_error}' if last_error else ''}).",
            risk_level="low",
            confidence=0.6,
            evidence=[f"active_devices={(home_ctx.get('exact_counts') or {}).get('total_active_devices', 0)}"],
            missing_data=missing_data,
            tool_trace=tool_trace,
            deterministic_fallback=True,
        )
