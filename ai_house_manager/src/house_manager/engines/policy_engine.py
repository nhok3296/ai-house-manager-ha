"""Policy & Safety Engine: mandatory gatekeeper between AI and Home Assistant."""

from __future__ import annotations

import fnmatch
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Hardcoded immutable safety floor — CANNOT be removed or weakened by policies.yaml or POST /setup/config
IMMUTABLE_FORBIDDEN_DOMAINS: frozenset[str] = frozenset(
    {
        "modbus",
        "lock",
        "alarm_control_panel",
        "homeassistant",
        "hassio",
        "supervisor",
        "automation",
        "python_script",
        "shell_command",
        "number",
        "select",
        "button",
        "input_boolean",
        "input_number",
        "update",
    }
)

IMMUTABLE_FORBIDDEN_SERVICES: frozenset[str] = frozenset(
    {
        "modbus.write_register",
        "modbus.write_coil",
        "lock.unlock",
        "lock.open",
        "alarm_control_panel.alarm_disarm",
        "automation.turn_off",
        "automation.reload",
        "homeassistant.restart",
        "homeassistant.stop",
        "homeassistant.reload_all",
    }
)

IMMUTABLE_PROTECTED_PATTERNS: tuple[str, ...] = (
    "*inverter*",
    "*modbus*",
    "*soc*",
    "*discharge*",
    "*charge_current*",
    "*giam_dong*",
    "*offgrid_load_shed*",
    "*camera*",
    "*frigate*",
    "*lock*",
    "automation.an_toan_*",
    "automation.giam_dong_*",
    "lock.*",
)

NOTIFICATION_ONLY_DOMAINS: frozenset[str] = frozenset({"notify", "zalo_bot", "tts"})

# Managers isolated from the autonomous AI rate-limit bucket so runaway AI loops
# (including LLM-driven security_manager) can NEVER starve deterministic security deterrent actions,
# direct user commands, or preset household rules.
SECURITY_RATE_LIMIT_MANAGERS: frozenset[str] = frozenset(
    {
        "security_vision_deterrent",
        "security_deterrent_auto_off",
    }
)
USER_RATE_LIMIT_MANAGERS: frozenset[str] = frozenset(
    {
        "api_gateway",
        "butler_chat",
        "user_direct_ui",
    }
)

_SOCKET_WORD_RE = re.compile(r"sockets?", re.IGNORECASE)


def matches_protected_pattern(entity_id: str, pattern: str) -> bool:
    """Match entity_id against a protection glob without false-blocking 'socket' plugs on '*soc*'."""
    eid_l = entity_id.lower()
    pat_l = pattern.lower()
    if pat_l == "*soc*":
        # Strip 'socket'/'sockets' before matching '*soc*' so smart plugs are allowed
        # while number.soc_limit, number.socmin, select.soc_mode, switch.soc_control remain blocked!
        eid_l = _SOCKET_WORD_RE.sub("", eid_l)
    return fnmatch.fnmatch(eid_l, pat_l)


# Server-stamped command origins — NEVER trusted from LLM output or client API payloads.
VALID_COMMAND_ORIGINS: frozenset[str] = frozenset(
    {"user_direct_ui", "user_preset_rule", "chat_ai_extracted", "ai_proactive"}
)

_AUTONOMY_TO_LEGACY_MODE: dict[str, str] = {
    "observe": "readonly",
    "readonly": "readonly",
    "suggest": "stage2_basic",
    "stage2_basic": "stage2_basic",
    "auto": "full_auto",
    "full_auto": "full_auto",
}

_LEGACY_TO_AUTONOMY_MODE: dict[str, str] = {
    "readonly": "OBSERVE",
    "observe": "OBSERVE",
    "stage2_basic": "SUGGEST",
    "suggest": "SUGGEST",
    "full_auto": "AUTO",
    "auto": "AUTO",
}


def normalize_autonomy_mode(mode: str) -> str:
    """Map legacy or canonical mode string to canonical 'OBSERVE' | 'SUGGEST' | 'AUTO'."""
    return _LEGACY_TO_AUTONOMY_MODE.get(str(mode or "").strip().lower(), "OBSERVE")


def to_legacy_policy_mode(mode: str) -> str:
    """Map canonical or legacy mode string to policies.yaml key ('readonly'|'stage2_basic'|'full_auto')."""
    return _AUTONOMY_TO_LEGACY_MODE.get(str(mode or "").strip().lower(), str(mode or "").strip().lower())


def infer_server_command_origin(manager: str) -> str:
    """Derive trusted server-side command_origin strictly from internal Python manager tag."""
    mgr = str(manager or "").strip().lower()
    if mgr in ("api_gateway", "user_direct_ui", "rollback"):
        return "user_direct_ui"
    if mgr in SECURITY_RATE_LIMIT_MANAGERS or mgr == "user_preset_rule" or (
        mgr.startswith("butler_") and mgr != "butler_chat"
    ):
        return "user_preset_rule"
    if mgr == "butler_chat":
        return "chat_ai_extracted"
    return "ai_proactive"


@dataclass
class ProposedAction:
    """An action proposed by an AI manager, rule, or user."""

    domain: str
    service: str
    entity_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    manager: str = "unknown"
    expected_state: str | None = None
    command_origin: str | None = None
    auto_confirm: bool = False

    @property
    def full_service(self) -> str:
        return f"{self.domain}.{self.service}"


@dataclass
class AutonomyDecision:
    """Outcome of the 3-mode × 4-risk × 4-origin autonomy matrix."""

    outcome: str  # execute | require_approval | deny
    autonomy_mode: str  # OBSERVE | SUGGEST | AUTO
    risk_tier: str  # SAFE_AUTO | COMFORT_CONDITIONAL | SENSITIVE_CONFIRM | FORBIDDEN
    command_origin: str
    reason: str


@dataclass
class PolicyDecision:
    """Result of policy validation."""

    allowed: bool
    reason: str
    action: ProposedAction
    rate_limit_reserved: bool = False


class PolicyEngine:
    """Validates every proposed action against safety invariants, mode permissions, and limits."""

    def __init__(
        self,
        policies: dict[str, Any],
        energy_limits: dict[str, Any] | None = None,
        rate_limit_window_sec: float = 60.0,
    ) -> None:
        self._policies = policies
        self._energy_limits = energy_limits or {}
        self._cooldowns: dict[tuple[str, str], float] = {}
        self._kill_switch_active: bool = False
        self._kill_switch_reason: str = ""
        self._kill_switch_updated_at: float = 0.0
        self._rate_limit_window_sec: float = max(0.05, float(rate_limit_window_sec))
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_buckets: dict[str, deque[float]] = {}

    def update_policies(self, policies: dict[str, Any]) -> None:
        self._policies = policies

    @property
    def kill_switch_active(self) -> bool:
        return self._kill_switch_active

    def set_kill_switch(self, enabled: bool, reason: str = "") -> dict[str, Any]:
        self._kill_switch_active = bool(enabled)
        self._kill_switch_reason = (reason or "").strip() if enabled else ""
        self._kill_switch_updated_at = time.time()
        logger.warning(
            "Emergency Kill Switch %s%s",
            "ACTIVATED" if self._kill_switch_active else "DEACTIVATED",
            f" ({self._kill_switch_reason})" if self._kill_switch_reason else "",
        )
        return self.get_kill_switch_state()

    def get_kill_switch_state(self) -> dict[str, Any]:
        return {
            "enabled": self._kill_switch_active,
            "reason": self._kill_switch_reason,
            "updated_at": self._kill_switch_updated_at,
        }

    def get_rate_limit_bucket(self, action: ProposedAction) -> str | None:
        """Map an action to an isolated rate-limit bucket so AI traffic never contends with
        security actions, direct user commands, or preset household rules."""
        domain = action.domain.strip().lower()
        if domain in NOTIFICATION_ONLY_DOMAINS:
            return None
        mgr = (action.manager or "").strip().lower()
        if mgr == "rollback":
            return None
        if mgr in SECURITY_RATE_LIMIT_MANAGERS:
            return "security"
        if mgr in USER_RATE_LIMIT_MANAGERS:
            return "user"
        if mgr.startswith("butler_") or mgr == "user_preset_rule":
            return "preset_rule"
        return "ai"

    def _get_bucket_deque_locked(self, bucket: str) -> deque[float]:
        dq = self._rate_limit_buckets.get(bucket)
        if dq is None:
            dq = deque()
            self._rate_limit_buckets[bucket] = dq
        return dq

    def _prune_bucket_locked(self, dq: deque[float], now: float) -> None:
        cutoff = now - self._rate_limit_window_sec
        while dq and dq[0] < cutoff:
            dq.popleft()

    def get_global_rate_limit(self) -> int:
        limits = self._policies.get("limits", {})
        try:
            return max(0, int(limits.get("global_rate_limit_per_min", 15)))
        except (TypeError, ValueError):
            return 15

    def get_rate_limit_for_bucket(self, bucket: str | None) -> int:
        if not bucket:
            return 0
        limits = self._policies.get("limits", {})
        bucket_key = f"{bucket}_rate_limit_per_min"
        if bucket_key in limits:
            try:
                return max(0, int(limits[bucket_key]))
            except (TypeError, ValueError):
                pass
        return self.get_global_rate_limit()

    def seconds_until_rate_limit_slot(
        self,
        action: ProposedAction | None = None,
        *,
        bucket: str | None = None,
    ) -> float:
        """Return seconds to wait until a rate-limit slot opens for the action's bucket (0.0 if available now)."""
        target_bucket = bucket if bucket is not None else (
            self.get_rate_limit_bucket(action) if action is not None else "ai"
        )
        if not target_bucket:
            return 0.0
        max_per_win = self.get_rate_limit_for_bucket(target_bucket)
        if max_per_win <= 0:
            return 0.0
        with self._rate_limit_lock:
            now = time.time()
            dq = self._get_bucket_deque_locked(target_bucket)
            self._prune_bucket_locked(dq, now)
            if len(dq) < max_per_win:
                return 0.0
            oldest = dq[0]
            return max(0.01, (oldest + self._rate_limit_window_sec) - now)

    def validate_plan(
        self,
        actions: list[ProposedAction],
        mode: str,
        context_snapshot: dict[str, Any] | None = None,
    ) -> list[PolicyDecision]:
        limits = self._policies.get("limits", {})
        max_actions = int(limits.get("max_actions_per_plan", 5))
        decisions: list[PolicyDecision] = []

        for idx, action in enumerate(actions):
            if idx >= max_actions:
                decisions.append(
                    PolicyDecision(
                        allowed=False,
                        reason=f"Vượt quá giới hạn số hành động trong 1 kế hoạch ({max_actions})",
                        action=action,
                    )
                )
                continue
            decisions.append(self.validate_action(action, mode=mode, context_snapshot=context_snapshot))
        return decisions

    def classify_action_risk(
        self,
        action: ProposedAction,
        context_snapshot: dict[str, Any] | None = None,
    ) -> str:
        """Classify an action into 4 strict risk tiers: FORBIDDEN, SENSITIVE_CONFIRM, COMFORT_CONDITIONAL, SAFE_AUTO."""
        domain = action.domain.strip().lower()
        service = action.service.strip().lower()
        full_service = f"{domain}.{service}"
        entity_id = (action.entity_id or "").strip()

        invariants = self._policies.get("safety_invariants", {})
        forbidden_domains = set(IMMUTABLE_FORBIDDEN_DOMAINS) | {
            str(d).lower() for d in invariants.get("forbidden_domains", [])
        }
        forbidden_services = set(IMMUTABLE_FORBIDDEN_SERVICES) | {
            str(s).lower() for s in invariants.get("forbidden_services", [])
        }
        protected_patterns = list(IMMUTABLE_PROTECTED_PATTERNS) + [
            str(p) for p in invariants.get("protected_entity_patterns", [])
            if str(p) not in IMMUTABLE_PROTECTED_PATTERNS
        ]

        if domain in forbidden_domains or full_service in forbidden_services:
            return "FORBIDDEN"
        if entity_id:
            for pat in protected_patterns:
                if matches_protected_pattern(entity_id, pat):
                    return "FORBIDDEN"

        if domain in NOTIFICATION_ONLY_DOMAINS:
            return "SAFE_AUTO"

        # Sensitive actions requiring confirmation (scripts, whitelisted switches, turning off AC while occupied/unknown)
        if domain in ("script", "switch") or bool((action.data or {}).get("_sensitive_confirm")):
            return "SENSITIVE_CONFIRM"
        if domain == "climate" and service == "turn_off":
            mgr = (action.manager or "").strip().lower()
            if mgr in ("butler_room_away", "butler_away", "butler_morning_ac"):
                return "COMFORT_CONDITIONAL"
            # If snapshot indicates this AC is in a confirmed empty room -> COMFORT_CONDITIONAL, else SENSITIVE_CONFIRM
            if context_snapshot:
                hs_anom = (context_snapshot.get("anomalies") or {}).get("ac_in_empty_rooms") or []
                if any(a.get("entity_id") == entity_id for a in hs_anom):
                    return "COMFORT_CONDITIONAL"
            return "SENSITIVE_CONFIRM"

        if domain == "cover":
            approved_curtains = {
                str(x).strip()
                for x in ((self._policies.get("approved_entities") or {}).get("curtains") or [])
                if str(x).strip()
            }
            if entity_id in approved_curtains:
                return "COMFORT_CONDITIONAL"
            safe_curtain_classes = {"curtain", "blind", "shade", "awning"}
            if context_snapshot:
                cdc = context_snapshot.get("cover_device_classes") or {}
                if isinstance(cdc, dict) and entity_id in cdc:
                    dc = str(cdc.get(entity_id) or "").strip().lower()
                    if dc in safe_curtain_classes:
                        return "COMFORT_CONDITIONAL"
                covers_list = (context_snapshot.get("devices") or {}).get("covers") or []
                for cov in covers_list:
                    if isinstance(cov, dict) and cov.get("entity_id") == entity_id:
                        dc = str(cov.get("device_class") or "").strip().lower()
                        if dc in safe_curtain_classes:
                            return "COMFORT_CONDITIONAL"
                        break
            return "SENSITIVE_CONFIRM"

        if domain == "vacuum" or (domain == "climate" and service == "set_hvac_mode"):
            return "COMFORT_CONDITIONAL"
        if domain == "light" and service == "turn_on" and (action.manager or "").strip().lower() == "security_vision_deterrent":
            return "COMFORT_CONDITIONAL"

        return "SAFE_AUTO"

    def evaluate_autonomy(
        self,
        action: ProposedAction,
        mode: str,
        context_snapshot: dict[str, Any] | None = None,
        *,
        server_origin: str | None = None,
        is_user_approved: bool = False,
    ) -> AutonomyDecision:
        """Evaluate the 3 modes × 4 risk tiers × 4 server-stamped command_origin matrix (including A3)."""
        auto_mode = normalize_autonomy_mode(mode)
        # Always trust server_origin parameter or internal manager tag; ignore untrusted origins
        origin = (
            server_origin
            if server_origin in VALID_COMMAND_ORIGINS
            else infer_server_command_origin(action.manager)
        )
        risk = self.classify_action_risk(action, context_snapshot=context_snapshot)
        domain = action.domain.strip().lower()

        if self._kill_switch_active and domain not in NOTIFICATION_ONLY_DOMAINS:
            return AutonomyDecision(
                outcome="deny",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason="Kill Switch khẩn cấp đang BẬT — toàn bộ điều khiển thiết bị đã bị đóng băng",
            )
        if risk == "FORBIDDEN":
            return AutonomyDecision(
                outcome="deny",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason=f"Hành động thuộc nhóm CẤM TUYỆT ĐỐI (FORBIDDEN): {action.full_service} ({action.entity_id})",
            )
        if domain in NOTIFICATION_ONLY_DOMAINS:
            return AutonomyDecision("execute", auto_mode, risk, origin, "Thông báo luôn được phép")

        if auto_mode == "OBSERVE":
            return AutonomyDecision(
                outcome="deny",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason="Chế độ Quan sát (OBSERVE) chỉ đọc và phân tích, không điều khiển thiết bị",
            )

        if is_user_approved:
            return AutonomyDecision(
                outcome="execute",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason="Đã được người dùng duyệt và vượt qua kiểm tra lại an toàn",
            )

        if auto_mode == "SUGGEST":
            # A1: direct UI & user preset rules (SAFE_AUTO & COMFORT_CONDITIONAL, incl. deterrent light & room/house away) run immediately
            if origin in ("user_direct_ui", "user_preset_rule") and risk in ("SAFE_AUTO", "COMFORT_CONDITIONAL"):
                return AutonomyDecision(
                    outcome="execute",
                    autonomy_mode=auto_mode,
                    risk_tier=risk,
                    command_origin=origin,
                    reason=f"Cho phép chạy ngay theo nhóm A1 ({origin} × {risk})",
                )
            # A2, A3, B1 (chat_ai_extracted), B2, B3 -> require approval in SUGGEST
            return AutonomyDecision(
                outcome="require_approval",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason=f"Chế độ Đề xuất (SUGGEST) yêu cầu xác nhận cho {origin} × {risk}",
            )

        # AUTO mode
        if risk == "SENSITIVE_CONFIRM":
            # A2 & A3: only run without prompt if explicit auto_confirm=True was configured by user; B3 (AI/chat) ALWAYS asks!
            if origin in ("user_direct_ui", "user_preset_rule") and bool(action.auto_confirm):
                return AutonomyDecision(
                    outcome="execute",
                    autonomy_mode=auto_mode,
                    risk_tier=risk,
                    command_origin=origin,
                    reason=f"Cho phép chạy theo cờ auto_confirm tường minh ({origin} × SENSITIVE_CONFIRM)",
                )
            return AutonomyDecision(
                outcome="require_approval",
                autonomy_mode=auto_mode,
                risk_tier=risk,
                command_origin=origin,
                reason=f"Hành động nhạy cảm ({origin} × SENSITIVE_CONFIRM) bắt buộc chờ duyệt",
            )

        return AutonomyDecision(
            outcome="execute",
            autonomy_mode=auto_mode,
            risk_tier=risk,
            command_origin=origin,
            reason=f"Chế độ Tự động (AUTO) cho phép thực thi ({origin} × {risk})",
        )

    def validate_action(
        self,
        action: ProposedAction,
        mode: str,
        context_snapshot: dict[str, Any] | None = None,
        *,
        reserve_rate_limit: bool = False,
        is_user_approved: bool = False,
    ) -> PolicyDecision:
        mode = to_legacy_policy_mode(mode)
        domain = action.domain.strip().lower()
        service = action.service.strip().lower()
        full_service = f"{domain}.{service}"
        entity_id = (action.entity_id or "").strip()

        # 0. Emergency Kill Switch (blocks ALL device controls; keeps notifications/alerts alive)
        if self._kill_switch_active and domain not in NOTIFICATION_ONLY_DOMAINS:
            reason_suffix = f" ({self._kill_switch_reason})" if self._kill_switch_reason else ""
            return PolicyDecision(
                False,
                f"Kill Switch khẩn cấp đang BẬT — toàn bộ điều khiển thiết bị đã bị đóng băng{reason_suffix}",
                action,
            )

        invariants = self._policies.get("safety_invariants", {})
        # Always union with immutable code-level safety invariants so config/API edits can NEVER weaken them
        forbidden_domains = set(IMMUTABLE_FORBIDDEN_DOMAINS) | {
            str(d).lower() for d in invariants.get("forbidden_domains", [])
        }
        forbidden_services = set(IMMUTABLE_FORBIDDEN_SERVICES) | {
            str(s).lower() for s in invariants.get("forbidden_services", [])
        }
        protected_patterns = list(IMMUTABLE_PROTECTED_PATTERNS) + [
            str(p) for p in invariants.get("protected_entity_patterns", [])
            if str(p) not in IMMUTABLE_PROTECTED_PATTERNS
        ]

        # 1. Hard safety invariants (cannot be bypassed in any mode)
        if domain in forbidden_domains:
            return PolicyDecision(False, f"Domain bị cấm tuyệt đối: {domain}", action)

        if full_service in forbidden_services:
            return PolicyDecision(False, f"Dịch vụ bị cấm tuyệt đối: {full_service}", action)

        if entity_id:
            for pattern in protected_patterns:
                if matches_protected_pattern(entity_id, pattern):
                    return PolicyDecision(
                        False,
                        f"Entity được bảo vệ an toàn ({pattern}): {entity_id}",
                        action,
                    )

        # 2. Mode permissions (when user explicitly approved a pending item in SUGGEST, allow full_auto domain set still gated by invariants)
        effective_mode = "full_auto" if (is_user_approved and mode == "stage2_basic") else mode
        mode_cfg = self._policies.get("modes", {}).get(effective_mode)
        if not mode_cfg:
            return PolicyDecision(False, f"Chế độ vận hành không hợp lệ: {mode}", action)

        if not mode_cfg.get("allow_control", False):
            return PolicyDecision(False, f"Chế độ '{mode}' chỉ cho phép đọc, cấm điều khiển", action)

        allowed_domains = {d.lower() for d in mode_cfg.get("allowed_domains", [])}
        allowed_services = {s.lower() for s in mode_cfg.get("allowed_services", [])}

        if domain not in allowed_domains:
            return PolicyDecision(False, f"Domain '{domain}' chưa được cấp quyền ở chế độ '{mode}'", action)

        if full_service not in allowed_services:
            return PolicyDecision(
                False,
                f"Dịch vụ '{full_service}' chưa được cấp quyền ở chế độ '{mode}'",
                action,
            )

        # 2b. Hard HA connectivity, entity-existence & online-state guard:
        #     NEVER execute device actions when HA is disconnected, entity cannot be verified in HA,
        #     or target entity is unavailable/unknown (prevents blind toggles on offline pumps/heaters/ACs).
        if context_snapshot and domain not in NOTIFICATION_ONLY_DOMAINS:
            fresh_meta = context_snapshot.get("data_freshness")
            if context_snapshot.get("ha_connected") is False or (
                isinstance(fresh_meta, dict) and fresh_meta.get("ha_connected") is False
            ):
                return PolicyDecision(
                    False,
                    "Từ chối điều khiển thiết bị — kết nối tới Home Assistant đang thất bại (mất kết nối)",
                    action,
                )
            if entity_id:
                known_ids = context_snapshot.get("known_entity_ids")
                require_verify = bool(context_snapshot.get("require_entity_verification", False))
                if isinstance(known_ids, (set, list, tuple)):
                    if require_verify and len(known_ids) == 0:
                        return PolicyDecision(
                            False,
                            f"Từ chối lệnh vì chưa đồng bộ danh sách thiết bị từ Home Assistant (không tồn tại trong bộ nhớ xác minh): {entity_id}",
                            action,
                        )
                    if len(known_ids) > 0 and entity_id not in known_ids:
                        return PolicyDecision(
                            False,
                            f"Từ chối lệnh vì thiết bị không tồn tại trên Home Assistant: {entity_id}",
                            action,
                        )
                target_obj = context_snapshot.get("target_entity_state")
                target_state: str | None = None
                if isinstance(target_obj, dict):
                    target_state = str(target_obj.get("state") or "").strip().lower()
                if target_state in ("unavailable", "unknown"):
                    return PolicyDecision(
                        False,
                        f"Từ chối điều khiển vì thiết bị {entity_id} đang ở trạng thái '{target_state}' (chưa xác minh online)",
                        action,
                    )
                # Heavy switches (water heater / pump) require verified current state before turn_off / turn_on
                if domain == "switch" and service in ("turn_off", "turn_on"):
                    if target_state is None and require_verify:
                        return PolicyDecision(
                            False,
                            f"Từ chối điều khiển công tắc {entity_id} vì chưa xác minh được trạng thái hiện tại trên HA",
                            action,
                        )
                    if service == "turn_off" and target_state == "off":
                        return PolicyDecision(
                            False,
                            f"Bỏ qua lệnh trùng: {entity_id} đã đang ở trạng thái 'off'",
                            action,
                        )
                    if service == "turn_on" and target_state == "on":
                        return PolicyDecision(
                            False,
                            f"Bỏ qua lệnh trùng: {entity_id} đã đang ở trạng thái 'on'",
                            action,
                        )

        # 2b-bis. Hard real-house safety: autonomous AI MUST NOT turn off AC in occupied or unknown-occupancy rooms
        #         unless explicitly approved by user or during off-grid emergency load shedding.
        if (
            domain == "climate"
            and service == "turn_off"
            and entity_id
            and not is_user_approved
            and context_snapshot is not None
        ):
            mgr_l = (action.manager or "").strip().lower()
            origin_eff = (
                action.command_origin
                if action.command_origin in VALID_COMMAND_ORIGINS
                else infer_server_command_origin(mgr_l)
            )
            if origin_eff == "ai_proactive":
                hs_rooms = context_snapshot.get("rooms")
                if isinstance(hs_rooms, dict) and hs_rooms:
                    ac_room_occ: str | None = None
                    for rinfo in hs_rooms.values():
                        if not isinstance(rinfo, dict):
                            continue
                        climates_act = rinfo.get("climates_active") or []
                        climates_all = rinfo.get("climates") or []
                        matched = any(
                            isinstance(c, dict) and c.get("entity_id") == entity_id
                            for c in (*climates_act, *climates_all)
                        )
                        if matched and "occupancy_status" in rinfo:
                            ac_room_occ = str(rinfo.get("occupancy_status") or "unknown").lower()
                            break
                    if ac_room_occ in ("occupied", "unknown") and not self._is_offgrid_emergency(context_snapshot):
                        return PolicyDecision(
                            False,
                            f"Từ chối tự tắt điều hòa {entity_id} vì phòng đang ở trạng thái '{ac_room_occ}' (chưa xác nhận trống)",
                            action,
                        )

        # 2c. Manager-specific household comfort & energy load-shedding safety guards
        mgr = (action.manager or "").strip().lower()
        if mgr == "energy_manager":
            if domain == "light":
                return PolicyDecision(
                    False,
                    "Từ chối tắt đèn sinh hoạt: EnergyManager không được phép tắt đèn trong nhà",
                    action,
                )
            if service == "turn_off" and domain in ("climate", "fan", "switch") and context_snapshot is not None:
                if not self._is_energy_shed_allowed(context_snapshot):
                    return PolicyDecision(
                        False,
                        "Từ chối cắt tải từ EnergyManager vì đang có điện lưới ổn định và pin còn trên ngưỡng cảnh báo",
                        action,
                    )

        if mgr == "home_manager":
            if domain in ("climate", "fan") and service == "turn_on":
                return PolicyDecision(
                    False,
                    f"Từ chối tự bật {domain} đang tắt từ HomeManager: {entity_id}",
                    action,
                )
            if domain == "light" and service == "turn_off" and context_snapshot is not None:
                if self._is_family_home(context_snapshot):
                    return PolicyDecision(
                        False,
                        f"Từ chối tắt đèn sinh hoạt khi đang có người ở nhà: {entity_id}",
                        action,
                    )
            if domain == "climate" and service in ("set_temperature", "set_hvac_mode", "turn_off") and context_snapshot and entity_id:
                cur_ac_state = self._get_climate_state(entity_id, context_snapshot)
                if cur_ac_state in ("off", "unavailable", "unknown"):
                    return PolicyDecision(
                        False,
                        f"Từ chối chỉnh điều hòa vì {entity_id} đang tắt ({cur_ac_state})",
                        action,
                    )

        if mgr == "environment_manager":
            if domain == "cover":
                return PolicyDecision(
                    False,
                    "Từ chối điều khiển rèm từ EnvironmentManager (lịch rèm do tiện ích Quản gia đảm nhiệm)",
                    action,
                )
            if domain in ("climate", "fan") and service == "turn_on":
                return PolicyDecision(
                    False,
                    f"Từ chối tự bật {domain} đang tắt từ EnvironmentManager: {entity_id}",
                    action,
                )
            if domain == "climate" and service == "set_hvac_mode" and context_snapshot and entity_id:
                cur_ac_state = self._get_climate_state(entity_id, context_snapshot)
                if cur_ac_state in ("off", "unavailable", "unknown"):
                    return PolicyDecision(
                        False,
                        f"Từ chối đổi chế độ điều hòa từ EnvironmentManager vì {entity_id} đang tắt ({cur_ac_state})",
                        action,
                    )

        # 3. Whitelist check for switch / script / notify
        approved = self._policies.get("approved_entities", {})
        if domain == "switch":
            approved_switches = set(approved.get("switches", []))
            if entity_id not in approved_switches:
                return PolicyDecision(False, f"Switch '{entity_id}' chưa nằm trong danh sách phê duyệt", action)
        if domain == "script":
            approved_scripts = set(approved.get("scripts", []))
            if entity_id not in approved_scripts:
                return PolicyDecision(False, f"Script '{entity_id}' chưa nằm trong danh sách phê duyệt", action)
        if domain == "notify" and service == "send_message" and not entity_id:
            return PolicyDecision(
                False,
                "notify.send_message thiếu entity_id (hãy dùng zalo_bot.send_message)",
                action,
            )

        # 3a. Hard power-state guard BEFORE idempotency: never adjust setpoint/speed on OFF or unknown AC/fan
        if context_snapshot and entity_id:
            if domain == "climate" and service in ("set_temperature", "set_hvac_mode"):
                units = (context_snapshot.get("climate_details") or {}).get("units") or []
                cur_unit = next((u for u in units if u.get("entity_id") == entity_id), None)
                if cur_unit is None and len(units) > 0:
                    return PolicyDecision(
                        False,
                        f"Từ chối lệnh vì điều hòa không tồn tại trong hệ thống: {entity_id}",
                        action,
                    )
                if cur_unit and service == "set_temperature" and str(cur_unit.get("hvac_mode", "")).lower() in ("off", "unavailable", "unknown"):
                    return PolicyDecision(
                        False,
                        f"Từ chối chỉnh nhiệt độ vì điều hòa {entity_id} đang tắt ({cur_unit.get('hvac_mode')})",
                        action,
                    )
            if domain == "fan" and service == "set_percentage":
                fans = context_snapshot.get("fan_details") or []
                cur_fan = next((f for f in fans if f.get("entity_id") == entity_id), None)
                if cur_fan is None and len(fans) > 0:
                    return PolicyDecision(
                        False,
                        f"Từ chối lệnh vì quạt không tồn tại trong hệ thống: {entity_id}",
                        action,
                    )
                if cur_fan and str(cur_fan.get("state", "")).lower() != "on":
                    return PolicyDecision(
                        False,
                        f"Từ chối chỉnh tốc độ vì quạt {entity_id} đang tắt ({cur_fan.get('state')})",
                        action,
                    )

        # 3b. Idempotency / No-op guard: skip redundant actions when entity is already in desired state
        if context_snapshot and entity_id:
            noop_reason = self._check_already_in_desired_state(action, context_snapshot)
            if noop_reason:
                return PolicyDecision(False, noop_reason, action)

        # 4. Device parameter limits
        limits = self._policies.get("limits", {})
        if domain == "climate":
            climate_lim = limits.get("climate", {})
            if context_snapshot and service in ("set_temperature", "set_hvac_mode") and entity_id:
                protected_acs = set(context_snapshot.get("climate_user_override_protected") or [])
                if entity_id in protected_acs:
                    return PolicyDecision(
                        False,
                        f"Tôn trọng chỉnh tay của người dùng trên {entity_id}, tạm không thay đổi điều hòa",
                        action,
                    )
            if "temperature" in action.data:
                try:
                    temp = float(action.data["temperature"])
                except (TypeError, ValueError):
                    return PolicyDecision(False, "Nhiệt độ điều hòa không hợp lệ", action)
                # Auto-snap temperature to the AC's real hardware temp_step (0.5 vs 1.0)
                if context_snapshot and entity_id:
                    units = (context_snapshot.get("climate_details") or {}).get("units") or []
                    cur_unit = next((u for u in units if u.get("entity_id") == entity_id), None)
                    if cur_unit and cur_unit.get("temp_step"):
                        try:
                            step = float(cur_unit["temp_step"])
                            if step > 0:
                                temp = round(round(temp / step) * step, 1)
                                action.data["temperature"] = temp
                        except (TypeError, ValueError):
                            pass
                min_t = float(climate_lim.get("min_temp_c", 23))
                max_t = float(climate_lim.get("max_temp_c", 30))
                if not (min_t <= temp <= max_t):
                    return PolicyDecision(
                        False,
                        f"Nhiệt độ {temp}°C ngoài giới hạn an toàn [{min_t}, {max_t}]",
                        action,
                    )
                # Prevent jarring temperature jumps (> max_step_change_c in a single adjustment) and post-snap no-ops
                if context_snapshot and entity_id:
                    max_step = float(climate_lim.get("max_step_change_c", 1.5))
                    units = (context_snapshot.get("climate_details") or {}).get("units") or []
                    cur_unit = next((u for u in units if u.get("entity_id") == entity_id), None)
                    if cur_unit and cur_unit.get("setpoint") is not None:
                        try:
                            cur_sp = float(cur_unit["setpoint"])
                            if abs(temp - cur_sp) < 0.1:
                                return PolicyDecision(
                                    False,
                                    f"Bỏ qua lệnh trùng sau khi làm tròn bước nhiệt: {entity_id} đã ở {cur_sp}°C",
                                    action,
                                )
                            if abs(temp - cur_sp) > max_step:
                                return PolicyDecision(
                                    False,
                                    f"Bước chỉnh nhiệt độ quá lớn ({cur_sp}°C → {temp}°C, tối đa ±{max_step}°C/lần)",
                                    action,
                                )
                        except (TypeError, ValueError):
                            pass
            if "hvac_mode" in action.data:
                allowed_modes = set(climate_lim.get("allowed_hvac_modes", ["off", "cool", "dry", "fan_only"]))
                if action.data["hvac_mode"] not in allowed_modes:
                    return PolicyDecision(False, f"HVAC mode không hợp lệ: {action.data['hvac_mode']}", action)

        if domain == "fan":
            fan_lim = limits.get("fan", {})
            if context_snapshot and service == "set_percentage" and entity_id:
                protected_fans = set(context_snapshot.get("fan_user_override_protected") or [])
                if entity_id in protected_fans:
                    return PolicyDecision(
                        False,
                        f"Tôn trọng chỉnh tay tốc độ quạt của người dùng trên {entity_id}",
                        action,
                    )
            if "percentage" in action.data:
                try:
                    pct = int(action.data["percentage"])
                except (TypeError, ValueError):
                    return PolicyDecision(False, "Tốc độ quạt không hợp lệ", action)
                if not (int(fan_lim.get("min_percentage", 0)) <= pct <= int(fan_lim.get("max_percentage", 100))):
                    return PolicyDecision(False, f"Tốc độ quạt {pct}% ngoài giới hạn [0, 100]", action)
                if context_snapshot and entity_id:
                    max_step_pct = int(fan_lim.get("max_step_change_pct", 35))
                    fans = context_snapshot.get("fan_details") or []
                    cur_fan = next((f for f in fans if f.get("entity_id") == entity_id), None)
                    if cur_fan and cur_fan.get("state") == "on" and cur_fan.get("percentage") is not None:
                        try:
                            cur_pct = float(cur_fan["percentage"])
                            if abs(pct - cur_pct) > max_step_pct:
                                return PolicyDecision(
                                    False,
                                    f"Bước chỉnh tốc độ quạt quá lớn ({int(cur_pct)}% → {pct}%, tối đa ±{max_step_pct}%/lần)",
                                    action,
                                )
                        except (TypeError, ValueError):
                            pass

        # 5. Energy & Off-grid protection when turning ON heavy loads (including climate.set_hvac_mode cool/dry)
        is_heavy_turn_on = (service == "turn_on" and domain in ("climate", "switch")) or (
            domain == "climate"
            and service == "set_hvac_mode"
            and str(action.data.get("hvac_mode", "")).lower() in ("cool", "dry", "heat_cool", "heat")
        )
        if context_snapshot and is_heavy_turn_on:
            if self._is_energy_stressed(context_snapshot):
                return PolicyDecision(
                    False,
                    "Từ chối bật tải lớn vì hệ thống năng lượng đang thiếu hụt hoặc off-grid",
                    action,
                )

        # 6. Anti-repeat cooldown (longer cooldown for climate.set_temperature & fan.set_percentage)
        cooldown_sec = float(limits.get("action_cooldown_sec", 120))
        if domain == "climate" and service == "set_temperature":
            cooldown_sec = float(limits.get("climate", {}).get("temp_adjust_cooldown_sec", 600))
        elif domain == "fan" and service == "set_percentage":
            cooldown_sec = float(limits.get("fan", {}).get("speed_adjust_cooldown_sec", 300))
        if entity_id:
            key = (entity_id, full_service)
            last_ts = self._cooldowns.get(key)
            if last_ts is not None and (time.time() - last_ts) < cooldown_sec:
                remaining = int(cooldown_sec - (time.time() - last_ts))
                return PolicyDecision(
                    False,
                    f"Chống lặp hành động: {entity_id} đang trong thời gian chờ ({remaining}s)",
                    action,
                )

        # 6b. Per-bucket rate limiter with atomic admission reservation (so concurrent in-flight calls
        # cannot bypass the limit, and AI loops NEVER starve security/user/preset_rule actions)
        bucket = self.get_rate_limit_bucket(action)
        max_per_min = self.get_rate_limit_for_bucket(bucket) if bucket else 0
        rate_limit_reserved = False
        if bucket and max_per_min > 0:
            with self._rate_limit_lock:
                now_rl = time.time()
                dq = self._get_bucket_deque_locked(bucket)
                self._prune_bucket_locked(dq, now_rl)
                if len(dq) >= max_per_min:
                    oldest = dq[0]
                    wait_s = int(max(1, round((oldest + self._rate_limit_window_sec) - now_rl)))
                    return PolicyDecision(
                        False,
                        f"Vượt giới hạn tốc độ nhóm '{bucket}' ({max_per_min} lệnh/phút, thử lại sau ~{wait_s}s)",
                        action,
                    )
                if reserve_rate_limit:
                    dq.append(now_rl)
                    rate_limit_reserved = True

        return PolicyDecision(True, "Hợp lệ theo PolicyEngine", action, rate_limit_reserved=rate_limit_reserved)

    def mark_executed(
        self,
        action: ProposedAction,
        *,
        rate_limit_already_reserved: bool = False,
    ) -> None:
        now = time.time()
        if action.entity_id:
            self._cooldowns[(action.entity_id, action.full_service)] = now
        if not rate_limit_already_reserved:
            bucket = self.get_rate_limit_bucket(action)
            if bucket:
                with self._rate_limit_lock:
                    dq = self._get_bucket_deque_locked(bucket)
                    self._prune_bucket_locked(dq, now)
                    dq.append(now)

    def clear_cooldown(self, entity_id: str) -> None:
        keys = [k for k in self._cooldowns if k[0] == entity_id]
        for k in keys:
            self._cooldowns.pop(k, None)

    def _check_already_in_desired_state(
        self,
        action: ProposedAction,
        snapshot: dict[str, Any],
    ) -> str | None:
        """Prevent redundant no-op calls like turn_on when already on or close_cover when already closed."""
        eid = action.entity_id
        if not eid:
            return None
        domain = action.domain.lower()
        service = action.service.lower()

        cur_state: str | None = None
        devices = snapshot.get("devices") or {}
        for group_key in ("lights", "fans", "climates", "covers"):
            for item in devices.get(group_key) or []:
                if item.get("entity_id") == eid:
                    cur_state = str(item.get("state", "")).lower()
                    break
            if cur_state is not None:
                break

        if cur_state is None:
            for item in snapshot.get("active_devices") or []:
                if item.get("entity_id") == eid:
                    cur_state = str(item.get("state", "")).lower()
                    break

        if cur_state is not None:
            if service == "turn_on" and (
                cur_state == "on"
                or (domain == "climate" and cur_state not in ("off", "unavailable", "unknown", ""))
            ):
                return f"Bỏ qua lệnh trùng: {eid} đã đang ở trạng thái '{cur_state}'"
            if service == "turn_off" and cur_state == "off":
                return f"Bỏ qua lệnh trùng: {eid} đã đang ở trạng thái 'off'"
            if service == "open_cover" and cur_state in ("open", "opening"):
                return f"Bỏ qua lệnh trùng: {eid} đã đang mở ('{cur_state}')"
            if service == "close_cover" and cur_state in ("closed", "closing"):
                return f"Bỏ qua lệnh trùng: {eid} đã đang đóng ('{cur_state}')"
            if domain == "climate" and service == "set_hvac_mode" and "hvac_mode" in action.data:
                target_mode = str(action.data["hvac_mode"]).strip().lower()
                if cur_state == target_mode:
                    return f"Bỏ qua lệnh trùng: {eid} đã đang ở chế độ '{cur_state}'"

        if domain == "climate" and service == "set_temperature" and "temperature" in action.data:
            units = (snapshot.get("climate_details") or {}).get("units") or []
            cur_unit = next((u for u in units if u.get("entity_id") == eid), None)
            if cur_unit and cur_unit.get("setpoint") is not None:
                try:
                    if abs(float(cur_unit["setpoint"]) - float(action.data["temperature"])) < 0.1:
                        return f"Bỏ qua lệnh trùng: {eid} đã ở mức {cur_unit['setpoint']}°C"
                except (TypeError, ValueError):
                    pass

        if domain == "fan" and service == "set_percentage" and "percentage" in action.data:
            fans = snapshot.get("fan_details") or []
            cur_fan = next((f for f in fans if f.get("entity_id") == eid), None)
            if cur_fan and cur_fan.get("state") == "on" and cur_fan.get("percentage") is not None:
                try:
                    if abs(float(cur_fan["percentage"]) - float(action.data["percentage"])) <= 8.0:
                        return f"Bỏ qua lệnh trùng: {eid} đã ở tốc độ ~{int(float(cur_fan['percentage']))}%"
                except (TypeError, ValueError):
                    pass

        return None

    @staticmethod
    def _is_family_home(snapshot: dict[str, Any]) -> bool:
        return any(
            str(p.get("entity_id", "")).startswith("person.") and str(p.get("state", "")).lower() == "home"
            for p in (snapshot.get("presence") or [])
        )

    @staticmethod
    def _get_climate_state(entity_id: str, snapshot: dict[str, Any]) -> str | None:
        units = (snapshot.get("climate_details") or {}).get("units") or []
        for u in units:
            if u.get("entity_id") == entity_id:
                return str(u.get("hvac_mode", "")).lower() or None
        for item in (snapshot.get("devices") or {}).get("climates") or []:
            if item.get("entity_id") == entity_id:
                return str(item.get("state", "")).lower() or None
        return None

    @staticmethod
    def _is_offgrid_emergency(snapshot: dict[str, Any]) -> bool:
        en = snapshot.get("energy")
        if isinstance(en, dict) and en.get("offgrid_shed"):
            return True
        es = snapshot.get("energy_summary") or {}
        if str((es.get("offgrid_shed") or {}).get("state", "")).lower() == "on":
            return True
        for item in snapshot.get("energy", []) if isinstance(snapshot.get("energy"), list) else []:
            if "offgrid_load_shed" in str(item.get("entity_id", "")).lower() and str(item.get("state", "")).lower() == "on":
                return True
        return False

    def _is_energy_shed_allowed(self, snapshot: dict[str, Any]) -> bool:
        """Allow EnergyManager load-shedding ONLY during off-grid outage or low battery SOC <= low_soc_warning_pct."""
        low_soc_warn = float(self._energy_limits.get("low_soc_warning_pct", 25))
        es = snapshot.get("energy_summary") or {}
        if es:
            offgrid_st = str((es.get("offgrid_shed") or {}).get("state", "")).lower()
            if offgrid_st == "on":
                return True
            soc_state = (es.get("battery_soc") or {}).get("state")
            if soc_state not in (None, "unknown", "unavailable", ""):
                try:
                    return float(soc_state) <= low_soc_warn
                except (TypeError, ValueError):
                    pass

        non_ess_keywords = ("phone", "iphone", "android", "watch", "door", "cua_", "contact", "lock", "vacuum", "robot", "remote")
        for item in snapshot.get("energy", []):
            eid = str(item.get("entity_id", "")).lower()
            state = item.get("state")
            if "offgrid_load_shed" in eid and str(state).lower() == "on":
                return True
            if any(k in eid for k in non_ess_keywords):
                continue
            if ("soc" in eid or eid == "sensor.inverter_battery") and state not in (None, "unknown", "unavailable", ""):
                try:
                    return float(state) <= low_soc_warn
                except (TypeError, ValueError):
                    pass
        return False

    def _is_energy_stressed(self, snapshot: dict[str, Any]) -> bool:
        min_safe_soc = float(self._energy_limits.get("min_safe_soc_pct", 15))
        # 1. Prefer authoritative configured energy_summary from house_profile
        es = snapshot.get("energy_summary") or {}
        if es:
            offgrid_st = str((es.get("offgrid_shed") or {}).get("state", "")).lower()
            if offgrid_st == "on":
                return True
            soc_state = (es.get("battery_soc") or {}).get("state")
            if soc_state not in (None, "unknown", "unavailable", ""):
                try:
                    return float(soc_state) <= min_safe_soc
                except (TypeError, ValueError):
                    pass

        # 2. Fallback scan (e.g., unit tests or unconfigured energy_summary), ignoring non-ESS device batteries
        non_ess_keywords = ("phone", "iphone", "android", "watch", "door", "cua_", "contact", "lock", "vacuum", "robot", "remote")
        for item in snapshot.get("energy", []):
            eid = str(item.get("entity_id", "")).lower()
            state = item.get("state")
            if "offgrid_load_shed" in eid and state == "on":
                return True
            if any(k in eid for k in non_ess_keywords):
                continue
            if ("soc" in eid or eid == "sensor.inverter_battery") and state not in (None, "unknown", "unavailable"):
                try:
                    if float(state) <= min_safe_soc:
                        return True
                except (TypeError, ValueError):
                    pass
        return False
