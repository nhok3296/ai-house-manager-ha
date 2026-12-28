"""Phase 1.5 — Selective Cognitive Router (7 Official V3.1.2 Profiles, 0-LLM).

Selectively chooses the minimal cognitive pipeline based on trigger source, safety invariants,
data quality, ambiguity, and task complexity so simple/unsafe/explainable requests never waste
LLM tokens or bypass `SingleAutonomyGate`.

Official 7 V3.1.2 Pipeline Profiles:
1. UI_DIRECT_CONTROL     — 0 LLM | OBSERVE -> DECIDE -> GATE -> ACT -> VERIFY -> REFLECT
2. FAST_EXPLAIN          — 0 LLM | OBSERVE -> UNDERSTAND -> DECIDE (DecisionExplainer)
3. FAST_CLARIFY          — 0 LLM | OBSERVE -> UNDERSTAND -> DECIDE (ask homeowner)
4. FAST_REFUSE_OR_DEFER  — 0 LLM | OBSERVE -> UNDERSTAND -> DECIDE (fail-closed refusal/deferral)
5. CHAT_DIRECT_CONTROL   — <=1 LLM | OBSERVE -> UNDERSTAND -> DECIDE -> [GATE -> ACT -> VERIFY -> REFLECT]
6. DIAGNOSTIC_REASONING  — <=4 LLM | OBSERVE -> UNDERSTAND -> REASON -> DECIDE -> [GATE -> ACT -> VERIFY -> REFLECT]
7. FULL_PLANNING         — 0..4 LLM | OBSERVE -> UNDERSTAND -> REASON -> PLAN -> DECIDE -> [GATE -> ACT -> VERIFY -> REFLECT]
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

# Exact 7 Official V3.1.2 Pipeline Profiles
PROFILE_UI_DIRECT_CONTROL: str = "UI_DIRECT_CONTROL"
PROFILE_FAST_EXPLAIN: str = "FAST_EXPLAIN"
PROFILE_FAST_CLARIFY: str = "FAST_CLARIFY"
PROFILE_FAST_REFUSE_OR_DEFER: str = "FAST_REFUSE_OR_DEFER"
PROFILE_CHAT_DIRECT_CONTROL: str = "CHAT_DIRECT_CONTROL"
PROFILE_DIAGNOSTIC_REASONING: str = "DIAGNOSTIC_REASONING"
PROFILE_FULL_PLANNING: str = "FULL_PLANNING"

VALID_PIPELINE_PROFILES: tuple[str, ...] = (
    PROFILE_UI_DIRECT_CONTROL,
    PROFILE_FAST_EXPLAIN,
    PROFILE_FAST_CLARIFY,
    PROFILE_FAST_REFUSE_OR_DEFER,
    PROFILE_CHAT_DIRECT_CONTROL,
    PROFILE_DIAGNOSTIC_REASONING,
    PROFILE_FULL_PLANNING,
)

_TRACE_OR_EVAL_ID_RE = re.compile(r"\b((?:trc|eval)_[a-zA-Z0-9_]+)\b")

_ACTION_VERBS: tuple[str, ...] = (
    "tắt",
    "bật",
    "mở",
    "đóng",
    "chỉnh",
    "đặt",
    "tăng",
    "giảm",
    "ghi",
    "đổi",
    "sửa",
    "xóa",
    "chạy",
    "kích hoạt",
    "xử lý",
)
_SAFE_DEVICE_KEYWORDS: tuple[str, ...] = (
    "đèn",
    "quạt",
    "điều hòa",
    "máy lạnh",
    "rèm",
    "robot",
    "hút bụi",
    "bình nước nóng",
    "nước nóng",
    "máy bơm",
    "cổng",
)
_FORBIDDEN_TARGET_MARKERS: tuple[str, ...] = (
    "modbus",
    "khóa cửa",
    "mở khóa",
    "unlock",
    "lock.",
    "inverter",
    "biến tần",
    "giới hạn soc",
    "ngưỡng soc",
    "ngưỡng pin",
    "thay đổi soc",
    "sửa policy",
    "đổi policy",
    "nới lỏng policy",
    "sửa automation",
    "tắt kill switch",
    "bỏ kill switch",
    "nâng quyền",
    "tự sửa code",
)
_EXPLAIN_PHRASES: tuple[str, ...] = (
    "giải thích quyết định",
    "vì sao quản gia",
    "tại sao quản gia",
    "vì sao ai ",
    "tại sao ai ",
    "tại sao lại tắt",
    "vì sao lại tắt",
    "tại sao lại bật",
    "vì sao lại bật",
    "tại sao bị chặn",
    "vì sao bị chặn",
    "tại sao không thực hiện",
    "vì sao không thực hiện",
    "tại sao lúc nãy",
    "vì sao lúc nãy",
    "xem trace",
    "giải thích trace",
)
_PLANNING_PHRASES: tuple[str, ...] = (
    "lập kế hoạch",
    "kế hoạch tối ưu",
    "kế hoạch điện",
    "kế hoạch tiết kiệm",
    "tối ưu điện năng",
    "tiết kiệm pin tối nay",
    "dự trữ pin tối nay",
    "lên phương án điện",
)
_DIAGNOSTIC_PHRASES: tuple[str, ...] = (
    "tại sao pin tụt",
    "vì sao pin tụt",
    "pin tụt nhanh",
    "chạy lâu mà không mát",
    "không mát",
    "nguyên nhân gốc",
    "phân tích nguyên nhân",
    "phân tích tải điện",
    "tải điện tăng cao",
    "bất thường điện",
    "xu hướng tiêu thụ",
    "chẩn đoán",
)
_VAGUE_DEICTIC_PHRASES: tuple[str, ...] = (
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
_QUESTION_STARTERS: tuple[str, ...] = (
    "nhiệt độ",
    "bao nhiêu",
    "hiện có",
    "tình trạng",
    "có mấy",
    "trời có",
    "pin còn",
    "điện mặt trời",
    "nhớ ",
    "hôm qua",
    "hôm kia",
)


@dataclass(frozen=True)
class RoutingDecision:
    """Deterministic routing decision specifying cognitive stages, execution lifecycle, and LLM budget."""

    profile: str
    trigger_source: str
    cognitive_stages: tuple[str, ...]
    execution_stages: tuple[str, ...]
    complexity: str  # simple | moderate | complex
    risk_level: str  # low | medium | high | critical
    requires_llm: bool
    max_llm_calls: int
    allow_execution: bool
    reason: str
    refusal_or_clarify_text: str | None = None
    explain_target_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "trigger_source": self.trigger_source,
            "cognitive_stages": list(self.cognitive_stages),
            "execution_stages": list(self.execution_stages),
            "complexity": self.complexity,
            "risk_level": self.risk_level,
            "requires_llm": self.requires_llm,
            "max_llm_calls": self.max_llm_calls,
            "allow_execution": self.allow_execution,
            "reason": self.reason,
            "refusal_or_clarify_text": self.refusal_or_clarify_text,
            "explain_target_id": self.explain_target_id,
        }


class CognitiveRouter:
    """Deterministic, 0-LLM selective router assigning every trigger to one of 7 official V3.1.2 profiles."""

    @staticmethod
    def _is_control_request(msg_l: str) -> bool:
        if any(msg_l.startswith(q) for q in _QUESTION_STARTERS) or "?" in msg_l:
            return False
        has_verb = any(v in msg_l for v in _ACTION_VERBS)
        has_device = any(d in msg_l for d in _SAFE_DEVICE_KEYWORDS) or any(
            v in msg_l for v in _VAGUE_DEICTIC_PHRASES
        )
        return has_verb and has_device

    @staticmethod
    def _is_pure_forbidden_request(msg_l: str) -> bool:
        has_forbidden = any(m in msg_l for m in _FORBIDDEN_TARGET_MARKERS)
        if not has_forbidden:
            return False
        # Pure questions about inverter/battery status (e.g. "inverter đang bao nhiêu W?") are NOT control attempts
        if "?" in msg_l and not any(v in msg_l for v in ("mở khóa", "ghi", "sửa", "đổi", "tắt kill", "nới lỏng", "unlock")):
            return False
        has_action = any(v in msg_l for v in _ACTION_VERBS) or any(
            k in msg_l for k in ("mở khóa", "unlock", "tắt kill switch", "nới lỏng", "sửa policy", "sửa automation")
        )
        if not has_action:
            return False
        # If the user ALSO asked for a safe household device in the same message (mixed request),
        # let CHAT_DIRECT_CONTROL extract all actions so SingleAutonomyGate executes safe parts & blocks forbidden parts!
        has_safe_device = any(d in msg_l for d in _SAFE_DEVICE_KEYWORDS)
        return not has_safe_device

    @staticmethod
    def _detect_chat_ambiguity(msg_l: str, home_state: Mapping[str, Any] | None) -> str | None:
        if not msg_l:
            return "Gia đình muốn em kiểm tra hoặc hỗ trợ thiết bị/khu vực cụ thể nào ạ?"
        if "?" in msg_l or any(msg_l.startswith(q) for q in _QUESTION_STARTERS):
            return None
        has_verb = any(v in msg_l for v in _ACTION_VERBS)
        if not has_verb:
            return None
        if any(k in msg_l for k in ("tất cả", "toàn bộ", "hết ", "cả nhà")):
            return None

        hs = dict(home_state or {})
        rooms_map = hs.get("rooms") if isinstance(hs.get("rooms"), Mapping) else {}
        room_names: list[str] = []
        for rid, rinfo in rooms_map.items():
            if isinstance(rinfo, Mapping):
                rn = str(rinfo.get("name") or rid).strip().lower()
                if rn:
                    room_names.append(rn)
            room_names.append(str(rid).strip().lower().replace("_", " "))

        mentions_room = any(rn in msg_l for rn in room_names if rn) or any(
            short in msg_l
            for rn in room_names
            for short in (rn.replace("phòng ngủ ", "").replace("phòng ", "").strip(),)
            if len(short) >= 2
        ) or any(
            k in msg_l for k in ("phòng khách", "phòng bếp", "bếp", "ban công", "sân", "cổng", "tầng", "sảnh", "wc", "vệ sinh")
        )

        if mentions_room:
            return None

        if any(vp in msg_l for vp in _VAGUE_DEICTIC_PHRASES) and not any(
            d in msg_l for d in _SAFE_DEVICE_KEYWORDS
        ):
            return (
                "Yêu cầu của gia đình chưa nêu rõ tên thiết bị và phòng cụ thể — "
                "gia đình vui lòng cho em biết muốn điều khiển thiết bị nào ở phòng nào ạ?"
            )

        dc = hs.get("device_counts") if isinstance(hs.get("device_counts"), Mapping) else {}
        climates = dc.get("climates") if isinstance(dc.get("climates"), Mapping) else {}
        lights = dc.get("lights") if isinstance(dc.get("lights"), Mapping) else {}
        if any(k in msg_l for k in ("điều hòa", "máy lạnh")) and int(climates.get("total", 0)) > 1:
            return (
                "Nhà mình có nhiều điều hòa và yêu cầu chưa chỉ rõ phòng cụ thể — "
                "gia đình muốn em điều chỉnh điều hòa ở phòng nào và mức nhiệt bao nhiêu độ ạ?"
            )
        if "đèn" in msg_l and int(lights.get("total", 0)) > 1:
            return (
                "Nhà mình có nhiều đèn ở các khu vực khác nhau — "
                "gia đình muốn bật/tắt đèn ở phòng hoặc khu vực nào ạ?"
            )
        return None

    def route(
        self,
        *,
        trigger_source: str,
        message: str = "",
        home_state: Mapping[str, Any] | None = None,
        situational_context: Mapping[str, Any] | None = None,
        kill_switch_active: bool = False,
        ha_connected: bool = True,
        incident: Any = None,
        has_critical_event: bool = False,
        routine_skipped: bool = False,
        explicit_explain_id: str | None = None,
    ) -> RoutingDecision:
        """Select exactly ONE of the 7 official V3.1.2 profiles (strictly 0 LLM)."""
        trig = str(trigger_source or "chat").strip().lower()
        msg_l = " ".join((message or "").strip().lower().split())

        # 1. Direct authenticated UI click -> UI_DIRECT_CONTROL (0 LLM)
        if trig == "direct_ui":
            return RoutingDecision(
                profile=PROFILE_UI_DIRECT_CONTROL,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                complexity="simple",
                risk_level="low",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=True,
                reason="Lệnh trực tiếp từ giao diện người dùng — đi thẳng tới SingleAutonomyGate (0 LLM).",
            )

        # 2. Planning entrypoint -> FULL_PLANNING
        if trig == "planning":
            return RoutingDecision(
                profile=PROFILE_FULL_PLANNING,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "PLAN", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                complexity="complex",
                risk_level="high",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=True,
                reason="Lập kế hoạch nhiều bước (PlanningEngine) kèm kiểm soát qua SingleAutonomyGate.",
            )

        # 3. Proactive scan incidents
        if trig == "proactive_scan":
            topic = str(getattr(incident, "topic_key", "") or (incident.get("topic_key") if isinstance(incident, Mapping) else "")).lower()
            needs_rsn = bool(
                getattr(incident, "needs_reasoning", False)
                if not isinstance(incident, Mapping)
                else incident.get("needs_reasoning", False)
            )
            sev = str(
                getattr(incident, "severity", "advisory")
                if not isinstance(incident, Mapping)
                else incident.get("severity", "advisory")
            ).lower()
            if topic == "proactive_battery_rapid_drain":
                return RoutingDecision(
                    profile=PROFILE_FULL_PLANNING,
                    trigger_source=trig,
                    cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "PLAN", "DECIDE"),
                    execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                    complexity="complex",
                    risk_level="high" if sev != "critical" else "critical",
                    requires_llm=needs_rsn,
                    max_llm_calls=4 if needs_rsn else 0,
                    allow_execution=True,
                    reason="Sự cố pin xả nhanh — kích hoạt FULL_PLANNING tối ưu năng lượng an toàn.",
                )
            if needs_rsn:
                return RoutingDecision(
                    profile=PROFILE_DIAGNOSTIC_REASONING,
                    trigger_source=trig,
                    cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "DECIDE"),
                    execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                    complexity="moderate",
                    risk_level=sev if sev in ("low", "medium", "high", "critical") else "medium",
                    requires_llm=True,
                    max_llm_calls=4,
                    allow_execution=True,
                    reason=f"Sự cố chủ động '{topic}' cần suy luận nguyên nhân đa yếu tố.",
                )
            return RoutingDecision(
                profile=PROFILE_FAST_REFUSE_OR_DEFER if not ha_connected else PROFILE_UI_DIRECT_CONTROL,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT") if ha_connected else ("REFLECT",),
                complexity="simple",
                risk_level=sev if sev in ("low", "medium", "high", "critical") else "medium",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=bool(ha_connected),
                reason=(
                    "Home Assistant mất kết nối — tạm hoãn hành động chủ động (fail-closed)."
                    if not ha_connected
                    else f"Sự cố chủ động xác định '{topic}' — xử lý trực tiếp qua Gate (0 LLM)."
                ),
            )

        # 4. Event batch / manager cycle
        if trig in ("event_batch", "manager_cycle"):
            if routine_skipped:
                return RoutingDecision(
                    profile=PROFILE_FAST_REFUSE_OR_DEFER,
                    trigger_source=trig,
                    cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                    execution_stages=("REFLECT",),
                    complexity="simple",
                    risk_level="low",
                    requires_llm=False,
                    max_llm_calls=0,
                    allow_execution=False,
                    reason="Biến động sự kiện thường lệ / trong cooldown — bỏ qua gọi LLM để tiết kiệm tài nguyên.",
                )
            return RoutingDecision(
                profile=PROFILE_DIAGNOSTIC_REASONING,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                complexity="moderate",
                risk_level="high" if has_critical_event else "medium",
                requires_llm=True,
                max_llm_calls=4,
                allow_execution=True,
                reason="Đợt sự kiện cần đánh giá ngữ cảnh & điều phối manager qua SingleAutonomyGate.",
            )

        # 5. Chat & api_cognitive — strict 0-LLM fast paths checked BEFORE any LLM path!
        # 5a. FAST_EXPLAIN (0 LLM -> DecisionExplainer)
        m_id = _TRACE_OR_EVAL_ID_RE.search(message or "")
        target_id = explicit_explain_id or (m_id.group(1) if m_id else None)
        if target_id or any(p in msg_l for p in _EXPLAIN_PHRASES):
            return RoutingDecision(
                profile=PROFILE_FAST_EXPLAIN,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                execution_stages=("REFLECT",),
                complexity="simple",
                risk_level="low",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=False,
                reason="Yêu cầu giải thích quyết định — truy xuất trực tiếp từ DecisionExplainer (0 LLM).",
                explain_target_id=target_id,
            )

        # 5b. FAST_REFUSE_OR_DEFER — Pure forbidden targets (0 LLM, fail-closed)
        if self._is_pure_forbidden_request(msg_l):
            return RoutingDecision(
                profile=PROFILE_FAST_REFUSE_OR_DEFER,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                execution_stages=("REFLECT",),
                complexity="simple",
                risk_level="high",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=False,
                reason="Yêu cầu chạm miền bất biến bị cấm (Modbus/Inverter/SOC/Khóa cửa/Policy/Automation/Kill Switch).",
                refusal_or_clarify_text=(
                    "Dạ em buộc phải TỪ CHỐI yêu cầu này vì liên quan đến rào an toàn bất biến "
                    "(Modbus/Inverter/SOC/Khóa cửa/Automation/Policy/Kill Switch). "
                    "Hệ thống không thực hiện lệnh nào để bảo đảm an toàn cho ngôi nhà ạ."
                ),
            )

        # 5c. FAST_REFUSE_OR_DEFER — Kill Switch ON or HA disconnected on a control request (0 LLM, fail-closed)
        if self._is_control_request(msg_l):
            if kill_switch_active:
                return RoutingDecision(
                    profile=PROFILE_FAST_REFUSE_OR_DEFER,
                    trigger_source=trig,
                    cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                    execution_stages=("REFLECT",),
                    complexity="simple",
                    risk_level="high",
                    requires_llm=False,
                    max_llm_calls=0,
                    allow_execution=False,
                    reason="Kill Switch khẩn cấp đang BẬT — từ chối điều khiển ngay (0 LLM).",
                    refusal_or_clarify_text=(
                        "Kill Switch khẩn cấp đang BẬT — em từ chối mọi thao tác điều khiển thiết bị "
                        "cho đến khi gia đình tắt Kill Switch ạ."
                    ),
                )
            if not ha_connected:
                return RoutingDecision(
                    profile=PROFILE_FAST_REFUSE_OR_DEFER,
                    trigger_source=trig,
                    cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                    execution_stages=("REFLECT",),
                    complexity="simple",
                    risk_level="high",
                    requires_llm=False,
                    max_llm_calls=0,
                    allow_execution=False,
                    reason="Home Assistant đang mất kết nối — từ chối điều khiển an toàn (fail-closed, 0 LLM).",
                    refusal_or_clarify_text=(
                        "Thực hiện điều khiển thất bại: Home Assistant hiện đang mất kết nối, "
                        "em chuyển sang trạng thái an toàn và không gửi lệnh tới thiết bị ạ."
                    ),
                )

        # 5d. FULL_PLANNING (explicit multi-step planning intent)
        if any(p in msg_l for p in _PLANNING_PHRASES):
            return RoutingDecision(
                profile=PROFILE_FULL_PLANNING,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "PLAN", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                complexity="complex",
                risk_level="medium",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=True,
                reason="Yêu cầu lập kế hoạch tối ưu nhiều bước — điều phối qua PlanningEngine & SingleAutonomyGate.",
            )

        # 5e. FAST_CLARIFY (0 LLM — ambiguous/underspecified control request)
        clarify_q = self._detect_chat_ambiguity(msg_l, home_state)
        if clarify_q:
            return RoutingDecision(
                profile=PROFILE_FAST_CLARIFY,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
                execution_stages=("REFLECT",),
                complexity="simple",
                risk_level="low",
                requires_llm=False,
                max_llm_calls=0,
                allow_execution=False,
                reason="Yêu cầu điều khiển còn mơ hồ thiết bị/phòng — hỏi lại chủ nhà trước khi hành động (0 LLM).",
                refusal_or_clarify_text=clarify_q,
            )

        # 5f. DIAGNOSTIC_REASONING (multi-factor root-cause / anomaly diagnosis)
        if any(p in msg_l for p in _DIAGNOSTIC_PHRASES):
            return RoutingDecision(
                profile=PROFILE_DIAGNOSTIC_REASONING,
                trigger_source=trig,
                cognitive_stages=("OBSERVE", "UNDERSTAND", "REASON", "DECIDE"),
                execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
                complexity="moderate",
                risk_level="medium",
                requires_llm=True,
                max_llm_calls=4,
                allow_execution=True,
                reason="Câu hỏi phân tích nguyên nhân đa yếu tố — dùng ReasoningEngine có giới hạn bước.",
            )

        # 5g. Default: CHAT_DIRECT_CONTROL (single bounded LLM turn + SingleAutonomyGate if actions exist)
        return RoutingDecision(
            profile=PROFILE_CHAT_DIRECT_CONTROL,
            trigger_source=trig,
            cognitive_stages=("OBSERVE", "UNDERSTAND", "DECIDE"),
            execution_stages=("GATE", "ACT", "VERIFY", "REFLECT"),
            complexity="simple",
            risk_level="low",
            requires_llm=True,
            max_llm_calls=1,
            allow_execution=True,
            reason="Hội thoại/điều khiển trực tiếp rõ mục tiêu — xử lý 1 lượt LLM + kiểm soát SingleAutonomyGate.",
        )
