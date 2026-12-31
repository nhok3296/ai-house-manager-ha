"""Phase 1.1 — Situational Context Model & Action-Demand Data Quality Evaluator.

Strict architectural guarantees (V3.1.2):
1. Epistemic separation:
   - `observed_facts` is deeply frozen (read-only) from HomeStateModel; no inference or
     prediction can ever overwrite observed facts.
   - `inferred_context` entries carry explicit `confidence`, `effective_confidence`,
     `evidence`, `source`, `ttl_sec`, and `expires_at` with automatic expiration.
   - `predictions` entries carry `fact_type="prediction"`, `confidence`, `reliable`,
     `inputs`, `horizon_sec`, and `expires_at`.
2. Uncertainty-first `sleeping` heuristic:
   - Insufficient presence/activity evidence yields `sleeping_state="unknown"` (NEVER guesses True).
   - Explicit user sleep assertions are NOT cancelled by 1-2 brief midnight lights (22:00-05:30).
   - Inferred sleep requires late night (>=23:00 or <05:30), 0 indoor lights, no playing common-area
     media player, no recent common-area activity, and trustworthy presence provenance.
3. Action-Demand `DataQualityEvaluator` (ZERO device monitoring):
   - Evaluated strictly on-demand for the exact data needed by a specific decision/action.
   - Missing energy/weather sensors NEVER block unrelated light/climate/security actions.
   - Zero polling, zero scheduler, zero `device_health`, zero offline/unknown/stale alerts.
"""

from __future__ import annotations

import datetime
import logging
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from house_manager.engines.home_state_model import HomeStateModel, _parse_iso_utc
from house_manager.engines.policy_engine import (
    NOTIFICATION_ONLY_DOMAINS,
    ProposedAction,
    infer_server_command_origin,
)

logger = logging.getLogger(__name__)

VALID_FACT_TYPES: frozenset[str] = frozenset({"observed_fact", "inferred_context", "prediction"})
ALLOWED_USER_API_ASSERTION_KINDS: frozenset[str] = frozenset(
    {"guest_present", "drying_laundry", "sleeping", "quiet_mode"}
)
_RAIN_WEATHER_STATES: frozenset[str] = frozenset({"rainy", "pouring", "lightning-rainy", "hail"})
_UNSTABLE_RAIN_STATES: frozenset[str] = frozenset({"cloudy", "lightning", "windy", "windy-variant"})
_COMMON_ROOM_TOKENS: tuple[str, ...] = ("khach", "living", "bep", "kitchen", "sanh", "phong_an")


def deep_freeze(obj: Any) -> Any:
    """Recursively freeze dicts -> MappingProxyType and lists -> tuple so observed_facts cannot be mutated."""
    if isinstance(obj, Mapping):
        return MappingProxyType({k: deep_freeze(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(deep_freeze(v) for v in obj)
    if isinstance(obj, set):
        return frozenset(deep_freeze(v) for v in obj)
    return obj


def unfreeze_for_json(obj: Any) -> Any:
    """Convert frozen MappingProxyType / tuple / frozenset structures back into plain JSON-serializable types."""
    if isinstance(obj, Mapping):
        return {k: unfreeze_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [unfreeze_for_json(v) for v in obj]
    if isinstance(obj, (frozenset, set)):
        return sorted(unfreeze_for_json(v) for v in obj)
    return obj


@dataclass
class ContextAssertion:
    """A time-bounded contextual inference or user-stated assumption that expires automatically."""

    key: str
    kind: str  # guest_present | drying_laundry | sleeping | quiet_mode | room_recently_occupied | member_recently_departed
    value: Any
    fact_type: str  # inferred_context | prediction
    confidence: float
    source: str  # explicit_user_chat | user_api | presence_transition | state_transition | inferred_heuristic
    created_at: float
    ttl_sec: float
    expires_at: float
    room_id: str | None = None
    entity_id: str | None = None
    evidence: list[str] = field(default_factory=list)
    note: str = ""

    def is_expired(self, now_ts: float) -> bool:
        return now_ts >= self.expires_at

    def remaining_sec(self, now_ts: float) -> float:
        return max(0.0, self.expires_at - now_ts)

    def effective_confidence(self, now_ts: float) -> float:
        """Confidence holds steady for first 75% of TTL, decays smoothly to 0.6x over last 25%, and drops to 0.0 on expiry."""
        if self.is_expired(now_ts):
            return 0.0
        base = max(0.0, min(1.0, float(self.confidence)))
        if self.ttl_sec <= 0:
            return round(base, 3)
        rem_ratio = self.remaining_sec(now_ts) / self.ttl_sec
        if rem_ratio >= 0.25:
            return round(base, 3)
        factor = 0.6 + 0.4 * (rem_ratio / 0.25)
        return round(base * factor, 3)

    def to_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        now = float(now_ts) if now_ts is not None else time.time()
        return {
            "key": self.key,
            "kind": self.kind,
            "value": self.value,
            "fact_type": self.fact_type,
            "confidence": round(self.confidence, 3),
            "effective_confidence": self.effective_confidence(now),
            "source": self.source,
            "room_id": self.room_id,
            "entity_id": self.entity_id,
            "created_at": self.created_at,
            "ttl_sec": self.ttl_sec,
            "expires_at": self.expires_at,
            "remaining_sec": int(round(self.remaining_sec(now))),
            "evidence": list(self.evidence),
            "note": self.note,
        }


@dataclass(frozen=True)
class DomainQuality:
    """On-demand quality assessment for a single operational domain (never emits monitoring alerts)."""

    domain: str
    score: float
    grade: str  # high | medium | low | insufficient
    usable_for_auto: bool
    freshness_ok: bool
    gaps: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "score": round(self.score, 3),
            "grade": self.grade,
            "usable_for_auto": self.usable_for_auto,
            "freshness_ok": self.freshness_ok,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True)
class DataQualityReport:
    """Structured Transport + Per-Domain data quality report (informational overall score is NEVER a global kill switch)."""

    ha_connected: bool
    snapshot_fresh: bool
    snapshot_age_sec: float | None
    domains: dict[str, DomainQuality]
    informational_overall_score: float
    informational_grade: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "transport": {
                "ha_connected": self.ha_connected,
                "snapshot_fresh": self.snapshot_fresh,
                "snapshot_age_sec": self.snapshot_age_sec,
            },
            "ha_connected": self.ha_connected,
            "snapshot_fresh": self.snapshot_fresh,
            "snapshot_age_sec": self.snapshot_age_sec,
            "domains": {k: v.to_dict() for k, v in self.domains.items()},
            "informational_overall_score": round(self.informational_overall_score, 3),
            "informational_grade": self.informational_grade,
        }


@dataclass(frozen=True)
class ActionQualityVerdict:
    """Result of Action-Demand data quality evaluation for one concrete ProposedAction."""

    allowed: bool
    required_domains: tuple[str, ...]
    effective_confidence: float
    reason: str
    missing_data: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "required_domains": list(self.required_domains),
            "effective_confidence": round(self.effective_confidence, 3),
            "reason": self.reason,
            "missing_data": list(self.missing_data),
        }


@dataclass(frozen=True)
class ContextGuardVerdict:
    """Result of contextual protection check for one concrete ProposedAction."""

    allowed: bool
    block_reasons: tuple[str, ...] = ()
    reason_vi: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "block_reasons": list(self.block_reasons),
            "reason_vi": self.reason_vi,
        }


def _score_to_grade(score: float) -> str:
    if score >= 0.8:
        return "high"
    if score >= 0.6:
        return "medium"
    if score >= 0.4:
        return "low"
    return "insufficient"


class DataQualityEvaluator:
    """On-demand Action-Demand data quality evaluator.

    Answers ONLY: 'Are the exact data inputs needed for THIS specific decision/action trustworthy now?'
    NEVER polls, NEVER runs on a schedule, NEVER flags or alerts offline/unknown/stale devices.
    """

    @staticmethod
    def evaluate(
        home_state: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        *,
        presence_provenance: Mapping[str, Any] | None = None,
    ) -> DataQualityReport:
        fresh = home_state.get("data_freshness") or {}
        pres = home_state.get("presence") or {}
        en = home_state.get("energy") or {}
        dc = home_state.get("device_counts") or {}
        rooms = home_state.get("rooms") or {}

        ha_connected = fresh.get("ha_connected") is not False
        is_stale = bool(fresh.get("is_stale_snapshot", False))
        age_sec = fresh.get("data_age_sec")

        # 1. Presence domain
        p_gaps: list[str] = []
        if not ha_connected:
            p_score = 0.0
            p_gaps.append("ha_disconnected")
        else:
            p_score = float((presence_provenance or {}).get("presence_confidence", 0.9))
            total_p = (
                int(pres.get("people_home_count", 0))
                + int(pres.get("people_away_count", 0))
                + int(pres.get("people_unknown_count", 0))
            )
            if total_p == 0:
                p_gaps.append("no_person_entities")
            if int(pres.get("people_unknown_count", 0)) > 0:
                p_gaps.append("some_members_unknown")
            unk_rooms = pres.get("unknown_occupancy_rooms") or []
            if rooms and len(unk_rooms) == len(rooms):
                p_gaps.append("no_room_level_presence_sensors")
            if is_stale:
                p_score *= 0.5
                p_gaps.append("stale_snapshot")
        p_score = max(0.0, min(1.0, p_score))
        presence_q = DomainQuality(
            domain="presence",
            score=p_score,
            grade=_score_to_grade(p_score),
            usable_for_auto=bool(ha_connected and not is_stale and p_score >= 0.55),
            freshness_ok=bool(ha_connected and not is_stale),
            gaps=tuple(dict.fromkeys(p_gaps)),
        )

        # 2. Energy domain
        e_gaps: list[str] = []
        energy_enabled = bool(en.get("enabled", False))
        if not ha_connected:
            e_score = 0.0
            e_gaps.append("ha_disconnected")
            e_fresh = False
        elif not energy_enabled:
            e_score = 0.0
            e_gaps.append("energy_not_configured")
            e_fresh = False
        else:
            pred = en.get("prediction") or {}
            soc_fresh = bool(pred.get("soc_fresh", True))
            bp_fresh = bool(pred.get("battery_power_fresh", True))
            e_score = 1.0
            if en.get("battery_soc_pct") is None:
                e_score -= 0.45
                e_gaps.append("missing_battery_soc")
            if en.get("pv_power_w") is None:
                e_score -= 0.15
                e_gaps.append("missing_pv_power")
            if en.get("load_power_w") is None:
                e_score -= 0.15
                e_gaps.append("missing_load_power")
            if not soc_fresh or not bp_fresh:
                e_score -= 0.40
                e_gaps.append("unverified_energy_telemetry")
            if is_stale:
                e_score *= 0.5
                e_gaps.append("stale_snapshot")
            e_fresh = bool(not is_stale and soc_fresh and bp_fresh)
        e_score = max(0.0, min(1.0, e_score))
        energy_q = DomainQuality(
            domain="energy",
            score=e_score,
            grade=_score_to_grade(e_score),
            usable_for_auto=bool(ha_connected and energy_enabled and e_fresh and e_score >= 0.60),
            freshness_ok=e_fresh,
            gaps=tuple(dict.fromkeys(e_gaps)),
        )

        # 3. Climate domain
        c_gaps: list[str] = []
        if not ha_connected:
            c_score = 0.0
            c_gaps.append("ha_disconnected")
        else:
            c_score = 1.0
            climates_on = (dc.get("climates") or {}).get("on_entities") or []
            if climates_on:
                missing_temp = sum(1 for c in climates_on if c.get("current_temp") is None)
                if missing_temp > 0:
                    c_score -= 0.35 * (missing_temp / len(climates_on))
                    c_gaps.append("missing_room_temperature")
            if is_stale:
                c_score *= 0.5
                c_gaps.append("stale_snapshot")
        c_score = max(0.0, min(1.0, c_score))
        climate_q = DomainQuality(
            domain="climate",
            score=c_score,
            grade=_score_to_grade(c_score),
            usable_for_auto=bool(ha_connected and not is_stale and c_score >= 0.60),
            freshness_ok=bool(ha_connected and not is_stale),
            gaps=tuple(dict.fromkeys(c_gaps)),
        )

        # 4. Environment domain (weather / rain)
        env_gaps: list[str] = []
        if not ha_connected:
            env_score = 0.0
            env_gaps.append("ha_disconnected")
        else:
            w_info = (snapshot.get("climate_details") or {}).get("weather") or {}
            w_cond = str(w_info.get("condition") or "").strip().lower()
            env_score = 1.0
            if not w_cond or w_cond in ("unknown", "unavailable"):
                env_score -= 0.55
                env_gaps.append("missing_weather_state")
            if is_stale:
                env_score *= 0.5
                env_gaps.append("stale_snapshot")
        env_score = max(0.0, min(1.0, env_score))
        env_q = DomainQuality(
            domain="environment",
            score=env_score,
            grade=_score_to_grade(env_score),
            usable_for_auto=bool(ha_connected and not is_stale and env_score >= 0.55),
            freshness_ok=bool(ha_connected and not is_stale),
            gaps=tuple(dict.fromkeys(env_gaps)),
        )

        # 5. Security domain (doors / locks / event stream connectivity)
        sec_gaps: list[str] = []
        if not ha_connected:
            sec_score = 0.0
            sec_gaps.append("ha_disconnected")
        else:
            sec_score = 1.0 if not is_stale else 0.5
            if is_stale:
                sec_gaps.append("stale_snapshot")
        sec_q = DomainQuality(
            domain="security",
            score=sec_score,
            grade=_score_to_grade(sec_score),
            usable_for_auto=bool(ha_connected and not is_stale),
            freshness_ok=bool(ha_connected and not is_stale),
            gaps=tuple(dict.fromkeys(sec_gaps)),
        )

        domains = {
            "presence": presence_q,
            "energy": energy_q,
            "climate": climate_q,
            "environment": env_q,
            "security": sec_q,
        }
        # Informational score averages only configured domains (energy excluded when house has no solar/ESS)
        active_scores = [
            dq.score
            for name, dq in domains.items()
            if name != "energy" or energy_enabled
        ]
        info_overall = (sum(active_scores) / len(active_scores)) if (ha_connected and active_scores) else 0.0
        return DataQualityReport(
            ha_connected=ha_connected,
            snapshot_fresh=not is_stale,
            snapshot_age_sec=age_sec,
            domains=domains,
            informational_overall_score=info_overall,
            informational_grade=_score_to_grade(info_overall),
        )

    @staticmethod
    def evaluate_for_action(
        action: ProposedAction,
        dq_report: DataQualityReport,
        sit_ctx: Mapping[str, Any],
        *,
        all_states: Mapping[str, Mapping[str, Any]] | None = None,
        server_origin: str | None = None,
        decision_type: str = "",
    ) -> ActionQualityVerdict:
        """Demand-driven quality check for ONE specific ProposedAction.

        Only checks domains that THIS action actually depends on:
        - Missing energy sensors do NOT block light/fan/cover/climate comfort/security.
        - Missing weather or room temperature does NOT block turning on/off a light.
        """
        dom = action.domain.strip().lower()
        srv = action.service.strip().lower()
        eid = (action.entity_id or "").strip()
        mgr = (action.manager or "").strip().lower()
        origin = server_origin or action.command_origin or infer_server_command_origin(mgr)

        if not dq_report.ha_connected:
            return ActionQualityVerdict(
                allowed=False,
                required_domains=("transport",),
                effective_confidence=0.0,
                reason="Từ chối hành động do kết nối Home Assistant đang thất bại.",
                missing_data=("ha_disconnected",),
            )

        if dom in NOTIFICATION_ONLY_DOMAINS:
            return ActionQualityVerdict(
                allowed=True,
                required_domains=(),
                effective_confidence=1.0,
                reason="Dịch vụ thông báo không phụ thuộc cảm biến đo miền.",
            )

        # Target state readability check ONLY for the specific target entity being acted on
        if eid and all_states is not None:
            target_obj = all_states.get(eid)
            if target_obj is None:
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("target_entity",),
                    effective_confidence=0.0,
                    reason=f"Không tìm thấy dữ liệu hiện tại của thực thể đích '{eid}' trong trạng thái Home Assistant.",
                    missing_data=(f"missing_target:{eid}",),
                )
            target_state = str(target_obj.get("state") or "").strip().lower()
            if target_state in ("unavailable", "unknown", ""):
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("target_entity",),
                    effective_confidence=0.0,
                    reason=f"Trạng thái hiện tại của '{eid}' chưa đọc được hợp lệ ('{target_state or 'empty'}') tại thời điểm ra lệnh.",
                    missing_data=(f"unreadable_target:{eid}",),
                )

        # 1. Explicit direct user commands (UI / Chat): ONLY require transport + readable target entity!
        if origin in ("user_direct_ui", "chat_ai_extracted") and decision_type != "energy_load_shed":
            return ActionQualityVerdict(
                allowed=True,
                required_domains=("transport",),
                effective_confidence=0.95,
                reason="Lệnh trực tiếp của chủ nhà đủ dữ liệu thực thi (không phụ thuộc miền cảm biến khác).",
            )

        # 2. Energy load-shedding / energy optimization actions -> depend strictly on `energy` domain
        is_energy_action = (
            decision_type == "energy_load_shed"
            or mgr == "energy_manager"
            or "tiết kiệm pin" in (action.reason or "").lower()
            or "cắt tải" in (action.reason or "").lower()
        )
        if is_energy_action:
            eq = dq_report.domains["energy"]
            if not eq.usable_for_auto:
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("energy",),
                    effective_confidence=eq.score,
                    reason=f"Hạn chế riêng hành động năng lượng do dữ liệu miền energy chưa đủ tin cậy ({', '.join(eq.gaps) or eq.grade}).",
                    missing_data=eq.gaps,
                )
            return ActionQualityVerdict(
                allowed=True,
                required_domains=("energy",),
                effective_confidence=eq.score,
                reason="Dữ liệu miền năng lượng đủ tươi và tin cậy cho hành động tối ưu điện.",
            )

        # 3. Autonomous empty-room shutoff -> depends on `presence` domain + confirmed empty room
        is_empty_room_off = (
            decision_type in ("climate_off_empty_room", "lighting_or_fan_off")
            or (srv == "turn_off" and dom in ("climate", "fan", "light") and origin == "ai_proactive")
        )
        if is_empty_room_off:
            pq = dq_report.domains["presence"]
            if not pq.usable_for_auto:
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("presence",),
                    effective_confidence=pq.score,
                    reason=f"Hạn chế tắt tự động vì dữ liệu miền hiện diện chưa đủ tin cậy ({', '.join(pq.gaps) or pq.grade}).",
                    missing_data=pq.gaps,
                )
            return ActionQualityVerdict(
                allowed=True,
                required_domains=("presence",),
                effective_confidence=pq.score,
                reason="Dữ liệu miền hiện diện đủ tin cậy cho kiểm tra phòng trống.",
            )

        # 4. Environment-driven actions (weather/rain/humidity) -> require environment domain (plus climate if adjusting AC)
        if mgr == "environment_manager":
            evq = dq_report.domains["environment"]
            if not evq.usable_for_auto:
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("environment",),
                    effective_confidence=evq.score,
                    reason=f"Hạn chế hành động môi trường do thiếu dữ liệu thời tiết/mưa ({', '.join(evq.gaps) or evq.grade}).",
                    missing_data=evq.gaps,
                )
            return ActionQualityVerdict(
                allowed=True,
                required_domains=("environment",),
                effective_confidence=evq.score,
                reason="Dữ liệu miền môi trường đủ tin cậy.",
            )

        # 5. Autonomous climate comfort tuning -> depends strictly on `climate` domain (+ target AC temperature!)
        if dom == "climate" and srv in ("set_temperature", "set_hvac_mode"):
            cq = dq_report.domains["climate"]
            if eid and all_states is not None:
                ac_attrs = (all_states.get(eid) or {}).get("attributes") or {}
                if ac_attrs.get("current_temperature") is None and srv == "set_temperature":
                    return ActionQualityVerdict(
                        allowed=False,
                        required_domains=("climate",),
                        effective_confidence=min(cq.score, 0.4),
                        reason=f"Thiếu dữ liệu nhiệt độ phòng hiện tại của {eid} để tự động tinh chỉnh setpoint.",
                        missing_data=(f"missing_current_temp:{eid}",),
                    )
            if not cq.usable_for_auto:
                return ActionQualityVerdict(
                    allowed=False,
                    required_domains=("climate",),
                    effective_confidence=cq.score,
                    reason=f"Hạn chế tinh chỉnh điều hòa vì dữ liệu miền climate chưa đủ tin cậy ({', '.join(cq.gaps) or cq.grade}).",
                    missing_data=cq.gaps,
                )
            return ActionQualityVerdict(
                allowed=True,
                required_domains=("climate",),
                effective_confidence=cq.score,
                reason="Dữ liệu miền điều hòa đủ tin cậy.",
            )

        # 6. Security deterrent / preset scheduled rules (curtains, robot, etc.)
        sq = dq_report.domains["security"]
        return ActionQualityVerdict(
            allowed=sq.usable_for_auto,
            required_domains=("transport",),
            effective_confidence=sq.score,
            reason="Kết nối và trạng thái đích đủ điều kiện thực thi." if sq.usable_for_auto else "Snapshot dữ liệu đang cũ (stale).",
            missing_data=sq.gaps,
        )


class SituationalContextModel:
    """Maintains TTL-bounded situational context and evaluates on-demand Action-Demand data quality."""

    DEFAULT_TTLS_SEC: dict[str, float] = {
        "guest_present": 4 * 3600.0,
        "drying_laundry": 6 * 3600.0,
        "sleeping": 8 * 3600.0,
        "quiet_mode": 2 * 3600.0,
        "room_recently_occupied": 600.0,
        "member_recently_departed": 1800.0,
    }

    def __init__(
        self,
        supervisor: Any,
        *,
        return_grace_sec: float = 600.0,
        inferred_sleep_start_hour: int = 23,
        inferred_sleep_end_hour: int = 5,
        inferred_sleep_end_minute: int = 30,
    ) -> None:
        self._sup = supervisor
        self._return_grace_sec = max(60.0, float(return_grace_sec))
        self._inferred_sleep_start_hour = int(inferred_sleep_start_hour)
        self._inferred_sleep_end_hour = int(inferred_sleep_end_hour)
        self._inferred_sleep_end_minute = int(inferred_sleep_end_minute)
        self._assertions: dict[str, ContextAssertion] = {}
        self._expired_pruned_count: int = 0
        self._active_plans_cache: list[dict[str, Any]] = []
        self._common_area_last_activity_ts: float = 0.0

    # ------------------------------------------------------------------
    # TTL Assertion Management
    # ------------------------------------------------------------------
    def set_assertion(
        self,
        key: str,
        *,
        kind: str,
        value: Any = True,
        fact_type: str = "inferred_context",
        confidence: float = 0.8,
        source: str = "system",
        ttl_sec: float | None = None,
        room_id: str | None = None,
        entity_id: str | None = None,
        evidence: list[str] | None = None,
        note: str = "",
        now_ts: float | None = None,
    ) -> ContextAssertion:
        clean_key = str(key or "").strip().lower()
        if not clean_key:
            raise ValueError("Context assertion key không được để trống")
        clean_kind = str(kind or "").strip().lower()
        if not clean_kind:
            raise ValueError("Context assertion kind không được để trống")
        # Inferences/assertions can NEVER impersonate observed_fact!
        ft = "prediction" if fact_type == "prediction" else "inferred_context"
        now = float(now_ts) if now_ts is not None else time.time()
        eff_ttl = float(ttl_sec) if ttl_sec is not None else self.DEFAULT_TTLS_SEC.get(clean_kind, 3600.0)
        eff_ttl = max(10.0, min(eff_ttl, 7 * 86400.0))
        assertion = ContextAssertion(
            key=clean_key,
            kind=clean_kind,
            value=value,
            fact_type=ft,
            confidence=max(0.0, min(1.0, float(confidence))),
            source=str(source or "system"),
            created_at=now,
            ttl_sec=eff_ttl,
            expires_at=now + eff_ttl,
            room_id=str(room_id).strip() if room_id else None,
            entity_id=str(entity_id).strip() if entity_id else None,
            evidence=[str(e) for e in (evidence or []) if str(e).strip()],
            note=str(note or "").strip(),
        )
        self._assertions[clean_key] = assertion
        return assertion

    def set_user_api_assertion(
        self,
        key: str,
        *,
        kind: str,
        value: Any = True,
        confidence: float = 0.9,
        ttl_sec: float | None = None,
        room_id: str | None = None,
        entity_id: str | None = None,
        note: str = "",
        now_ts: float | None = None,
    ) -> ContextAssertion:
        """Strictly allowlisted API assertion setter: always server-stamps source='user_api' & fact_type='inferred_context'."""
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in ALLOWED_USER_API_ASSERTION_KINDS:
            raise ValueError(
                f"Loại context assertion '{kind}' không được phép qua API. "
                f"Chỉ chấp nhận: {sorted(ALLOWED_USER_API_ASSERTION_KINDS)}"
            )
        eff_ttl = float(ttl_sec) if ttl_sec is not None else self.DEFAULT_TTLS_SEC.get(clean_kind, 3600.0)
        if not (60.0 <= eff_ttl <= 86400.0):
            raise ValueError("ttl_sec qua API phải nằm trong khoảng [60, 86400] giây")
        return self.set_assertion(
            key,
            kind=clean_kind,
            value=value,
            fact_type="inferred_context",
            confidence=min(0.95, max(0.1, float(confidence))),
            source="user_api",
            ttl_sec=eff_ttl,
            room_id=room_id,
            entity_id=entity_id,
            evidence=["user_api_declaration"],
            note=note,
            now_ts=now_ts,
        )

    def remove_assertion(self, key: str) -> bool:
        clean_key = str(key or "").strip().lower()
        return self._assertions.pop(clean_key, None) is not None

    def prune_expired(self, now_ts: float | None = None) -> int:
        now = float(now_ts) if now_ts is not None else time.time()
        expired_keys = [k for k, a in self._assertions.items() if a.is_expired(now)]
        for k in expired_keys:
            self._assertions.pop(k, None)
        self._expired_pruned_count += len(expired_keys)
        return len(expired_keys)

    def get_active_assertions(
        self,
        *,
        kind: str | None = None,
        room_id: str | None = None,
        now_ts: float | None = None,
    ) -> list[ContextAssertion]:
        now = float(now_ts) if now_ts is not None else time.time()
        self.prune_expired(now)
        out: list[ContextAssertion] = []
        for a in self._assertions.values():
            if kind and a.kind != kind:
                continue
            if room_id and a.room_id != room_id:
                continue
            out.append(a)
        out.sort(key=lambda x: x.created_at, reverse=True)
        return out

    def update_active_plans_cache(self, plans: list[dict[str, Any]]) -> None:
        active_statuses = {"created", "executing", "pending_approval", "partial_pending_approval"}
        self._active_plans_cache = [
            {
                "plan_id": p.get("plan_id"),
                "goal": p.get("goal"),
                "status": p.get("status"),
                "created_at": p.get("created_at"),
                "approval_id": p.get("approval_id"),
            }
            for p in plans
            if str(p.get("status") or "").lower() in active_statuses
        ][:10]

    # ------------------------------------------------------------------
    # Live Observation Hooks (Read-Only Context Tracking)
    # ------------------------------------------------------------------
    def _entity_to_room_id(self, entity_id: str) -> str | None:
        rooms_cfg = (
            (self._sup.config.house_profile.get("rooms") or {})
            if isinstance(self._sup.config.house_profile, dict)
            else {}
        )
        for rid, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict):
                continue
            for grp in (
                "presence_sensors",
                "room_trackers",
                "sensors",
                "lights",
                "fans",
                "climates",
                "covers",
                "media_players",
            ):
                if entity_id in (rcfg.get(grp) or []):
                    return str(rid)
        return None

    def _is_common_room(self, room_id: str) -> bool:
        rooms_cfg = (
            (self._sup.config.house_profile.get("rooms") or {})
            if isinstance(self._sup.config.house_profile, dict)
            else {}
        )
        rcfg = rooms_cfg.get(room_id) if isinstance(rooms_cfg.get(room_id), dict) else {}
        if any(tok in room_id.lower() for tok in _COMMON_ROOM_TOKENS):
            return True
        return not bool(rcfg.get("members"))

    def observe_state_change(
        self,
        entity_id: str,
        old_state_obj: dict[str, Any] | None,
        new_state_obj: dict[str, Any],
        *,
        now_ts: float | None = None,
    ) -> list[ContextAssertion]:
        """Track transient room absence, single-member departures, and common-area activity with automatic TTL."""
        now = float(now_ts) if now_ts is not None else time.time()
        self.prune_expired(now)
        created: list[ContextAssertion] = []

        old_val = str((old_state_obj or {}).get("state") or "").strip().lower()
        new_val = str(new_state_obj.get("state") or "").strip().lower()
        if not entity_id or new_val in ("unavailable", "unknown", "") or old_val in ("unavailable", "unknown"):
            return created

        # 1. Member departure tracking (1 member leaving != whole house away)
        if entity_id.startswith("person."):
            if old_val == "home" and new_val == "not_home":
                created.append(
                    self.set_assertion(
                        f"member_recently_departed:{entity_id}",
                        kind="member_recently_departed",
                        value=True,
                        fact_type="inferred_context",
                        confidence=0.9,
                        source="state_transition",
                        ttl_sec=self.DEFAULT_TTLS_SEC["member_recently_departed"],
                        entity_id=entity_id,
                        evidence=[f"{entity_id}: home -> not_home"],
                        note="Một thành viên vừa rời nhà (không suy luận cả nhà đi vắng).",
                        now_ts=now,
                    )
                )
            elif new_val == "home":
                self.remove_assertion(f"member_recently_departed:{entity_id}")
            return created

        rid = self._entity_to_room_id(entity_id)
        if rid and self._is_common_room(rid) and new_val != old_val:
            if entity_id.startswith(("binary_sensor.", "light.", "fan.", "media_player.")) and new_val in ("on", "playing"):
                self._common_area_last_activity_ts = now

        # 2. Room presence sensor on -> off: room was just occupied, person likely returning soon
        attrs = new_state_obj.get("attributes") or {}
        dc = str(attrs.get("device_class") or "").lower()
        eid_l = entity_id.lower()
        is_presence_sensor = entity_id.startswith("binary_sensor.") and (
            dc in ("occupancy", "presence")
            or any(k in eid_l for k in ("_occupancy", "_presence", "person_occupancy", "fp1"))
        )
        if is_presence_sensor and rid:
            if old_val == "on" and new_val == "off":
                created.append(
                    self.set_assertion(
                        f"room_recently_occupied:{rid}",
                        kind="room_recently_occupied",
                        value={"last_occupied_ts": now, "sensor": entity_id},
                        fact_type="inferred_context",
                        confidence=0.82,
                        source="presence_transition",
                        ttl_sec=self._return_grace_sec,
                        room_id=rid,
                        entity_id=entity_id,
                        evidence=[f"{entity_id}: on -> off"],
                        note="Phòng vừa có người rời đi, có khả năng sắp quay lại.",
                        now_ts=now,
                    )
                )
            elif new_val == "on":
                self.remove_assertion(f"room_recently_occupied:{rid}")
                if self._is_common_room(rid):
                    self._common_area_last_activity_ts = now
        return created

    def capture_chat_context_assertions(
        self,
        message: str,
        *,
        now_ts: float | None = None,
    ) -> list[ContextAssertion]:
        """Extract explicit transient context statements from Vietnamese chat with bounded TTL."""
        now = float(now_ts) if now_ts is not None else time.time()
        msg_l = " ".join((message or "").strip().lower().split())
        if not msg_l or "?" in msg_l:
            return []

        created: list[ContextAssertion] = []
        rooms_cfg = (
            (self._sup.config.house_profile.get("rooms") or {})
            if isinstance(self._sup.config.house_profile, dict)
            else {}
        )

        def _detect_room() -> str | None:
            for rid, rcfg in rooms_cfg.items():
                rname = str((rcfg or {}).get("name") or rid).lower()
                short = rid.replace("phong_ngu_", "").replace("phong_", "").replace("_", " ")
                if rname in msg_l or (len(short) >= 2 and short in msg_l):
                    return str(rid)
            return None

        if any(k in msg_l for k in ("khách về rồi", "khách đã về", "hết khách", "không còn khách")):
            for a in list(self.get_active_assertions(kind="guest_present", now_ts=now)):
                self.remove_assertion(a.key)
            return created

        if any(k in msg_l for k in ("có khách", "khách đến", "khách tới", "đang tiếp khách")):
            rid = _detect_room()
            key = f"guest_present:{rid}" if rid else "guest_present:house"
            created.append(
                self.set_assertion(
                    key,
                    kind="guest_present",
                    value=True,
                    fact_type="inferred_context",
                    confidence=0.95,
                    source="explicit_user_chat",
                    ttl_sec=self.DEFAULT_TTLS_SEC["guest_present"],
                    room_id=rid,
                    evidence=[f"chat:{message[:80]}"],
                    note="Chủ nhà báo đang có khách — giữ điều hòa/tiện nghi phòng khách và phòng có khách.",
                    now_ts=now,
                )
            )

        if any(k in msg_l for k in ("đã cất đồ", "thu đồ rồi", "lấy đồ phơi rồi", "cất quần áo rồi")):
            self.remove_assertion("drying_laundry:house")
        elif any(k in msg_l for k in ("đang phơi đồ", "vừa phơi đồ", "phơi quần áo", "có phơi đồ")):
            created.append(
                self.set_assertion(
                    "drying_laundry:house",
                    kind="drying_laundry",
                    value=True,
                    fact_type="inferred_context",
                    confidence=0.92,
                    source="explicit_user_chat",
                    ttl_sec=self.DEFAULT_TTLS_SEC["drying_laundry"],
                    evidence=[f"chat:{message[:80]}"],
                    note="Gia đình đang phơi đồ ngoài trời — cần chú ý nhắc khi trời mưa.",
                    now_ts=now,
                )
            )

        if any(k in msg_l for k in ("đã dậy", "thức dậy rồi", "hết giờ ngủ")):
            self.remove_assertion("sleeping:house")
        elif any(k in msg_l for k in ("đi ngủ đây", "chuẩn bị đi ngủ", "cả nhà đi ngủ", "đang ngủ đừng làm phiền")):
            created.append(
                self.set_assertion(
                    "sleeping:house",
                    kind="sleeping",
                    value=True,
                    fact_type="inferred_context",
                    confidence=0.95,
                    source="explicit_user_chat",
                    ttl_sec=self.DEFAULT_TTLS_SEC["sleeping"],
                    evidence=[f"chat:{message[:80]}"],
                    note="Gia đình báo đi ngủ — hạn chế thông báo không khẩn cấp.",
                    now_ts=now,
                )
            )

        return created

    # ------------------------------------------------------------------
    # Uncertainty-First Presence Provenance & Sleeping Heuristic
    # ------------------------------------------------------------------
    def _effective_ha_connected(self) -> bool:
        sup = self._sup
        if getattr(sup, "_ha_sync_failed", False):
            return False
        if not getattr(getattr(sup, "ha_ws", None), "connected", True):
            return False
        if getattr(sup, "_last_ha_sync_ok", False):
            return True
        return getattr(sup.context_engine, "entity_count", 0) > 0

    def _is_late_night_sleep_window(self, now_dt: datetime.datetime) -> bool:
        hm = (now_dt.hour, now_dt.minute)
        start = (self._inferred_sleep_start_hour, 0)
        end = (self._inferred_sleep_end_hour, self._inferred_sleep_end_minute)
        return hm >= start or hm < end

    def _evaluate_presence_provenance(
        self,
        hs: Mapping[str, Any],
        states: Mapping[str, Mapping[str, Any]],
        now_utc: datetime.datetime,
    ) -> dict[str, Any]:
        fresh = hs.get("data_freshness") or {}
        pres = hs.get("presence") or {}
        ha_connected = fresh.get("ha_connected") is not False
        is_stale = bool(fresh.get("is_stale_snapshot", False))

        n_home = int(pres.get("people_home_count", 0))
        n_away = int(pres.get("people_away_count", 0))
        n_unk = int(pres.get("people_unknown_count", 0))
        total_p = n_home + n_away + n_unk
        occ_rooms = pres.get("occupied_rooms") or []

        if not ha_connected or is_stale:
            return {
                "presence_confidence": 0.0,
                "source": "ha_disconnected_or_stale",
                "corroborated": False,
                "stale_home_members": [],
            }

        if total_p == 0:
            if occ_rooms:
                return {
                    "presence_confidence": 0.78,
                    "source": "room_presence_sensors_only",
                    "corroborated": True,
                    "stale_home_members": [],
                }
            return {
                "presence_confidence": 0.35,
                "source": "no_presence_entities",
                "corroborated": False,
                "stale_home_members": [],
            }

        conf = 0.92 - (0.45 * (n_unk / max(1, total_p)))
        stale_home: list[str] = []
        for p in pres.get("people_home") or []:
            peid = str(p.get("entity_id") or "")
            sobj = states.get(peid) or {}
            ts_dt = _parse_iso_utc(sobj.get("last_updated")) or _parse_iso_utc(sobj.get("last_changed"))
            if ts_dt is not None and ((now_utc - ts_dt).total_seconds() / 3600.0) > 18.0:
                stale_home.append(peid)

        corroborated = bool(occ_rooms) or any(
            str((states.get(eid) or {}).get("state") or "").lower() in ("on", "playing")
            for eid in states
            if eid.startswith(("light.", "media_player.", "fan."))
        )
        if n_home > 0 and len(stale_home) == n_home and not corroborated:
            conf -= 0.40

        return {
            "presence_confidence": round(max(0.0, min(1.0, conf)), 3),
            "source": "person_plus_room_sensors" if occ_rooms else "person_trackers",
            "corroborated": corroborated,
            "stale_home_members": stale_home,
        }

    # ------------------------------------------------------------------
    # Full Situational Context Builder
    # ------------------------------------------------------------------
    def build_context(
        self,
        *,
        home_state: dict[str, Any] | None = None,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Build epistemic SituationalContext separating frozen observed_facts, TTL inferred_context, and predictions."""
        now_local = now_dt or datetime.datetime.now()
        now_epoch = float(now_ts) if now_ts is not None else (now_dt.timestamp() if now_dt is not None else time.time())
        now_utc = (
            now_local.astimezone(datetime.timezone.utc)
            if now_local.tzinfo is not None
            else datetime.datetime.fromtimestamp(now_epoch, tz=datetime.timezone.utc)
        )
        self.prune_expired(now_epoch)

        ha_conn = self._effective_ha_connected()
        utilities = getattr(self._sup, "utilities", None)
        room_guests_util = getattr(utilities, "_room_guests", None) if utilities is not None else None
        all_states = self._sup.context_engine.get_all_states()
        snap = self._sup.context_engine.build_snapshot()
        hs = (
            home_state
            if home_state is not None
            else self._sup.context_engine.build_home_state(
                room_guests=room_guests_util,
                ha_connected=ha_conn,
                energy_limits=self._sup.config.settings.get("energy_limits"),
                now_dt=now_local,
                now_ts=now_epoch,
            )
        )

        pres = hs.get("presence") or {}
        dc = hs.get("device_counts") or {}
        rooms = hs.get("rooms") or {}
        en = hs.get("energy") or {}
        family_home = bool(pres.get("family_home", False))
        presence_prov = self._evaluate_presence_provenance(hs, all_states, now_utc)
        pres_conf = float(presence_prov["presence_confidence"])

        # --- Observed Fact Wins reconciliation BEFORE assembling inferred_context ---
        for rid, rinfo in rooms.items():
            if isinstance(rinfo, dict) and rinfo.get("active_presence_sensors"):
                self.remove_assertion(f"room_recently_occupied:{rid}")
        for p in pres.get("people_home") or []:
            peid = str(p.get("entity_id") or "")
            if peid:
                self.remove_assertion(f"member_recently_departed:{peid}")

        active_assertions = self.get_active_assertions(now_ts=now_epoch)
        guest_assertions = [a for a in active_assertions if a.kind == "guest_present" and bool(a.value)]
        house_guest_active = any(a.room_id is None for a in guest_assertions)
        guest_room_ids: set[str] = {a.room_id for a in guest_assertions if a.room_id}
        if isinstance(room_guests_util, dict):
            guest_room_ids.update(str(rid) for rid, flag in room_guests_util.items() if flag)
        any_guest_present = house_guest_active or bool(guest_room_ids)

        house_fully_empty_confirmed = bool(
            not family_home
            and int(pres.get("people_away_count", 0)) > 0
            and int(pres.get("people_unknown_count", 0)) == 0
            and not any_guest_present
            and pres_conf >= 0.75
        )
        if house_fully_empty_confirmed:
            for a in list(self.get_active_assertions(kind="room_recently_occupied", now_ts=now_epoch)):
                self.remove_assertion(a.key)
            active_assertions = self.get_active_assertions(now_ts=now_epoch)

        ext_sec_lights = set(
            ((self._sup.config.house_profile.get("house") or {}).get("doors") or {}).get("exterior_security_lights")
            or []
        )
        indoor_lights_on = [
            l for l in ((dc.get("lights") or {}).get("on_entities") or [])
            if l.get("entity_id") not in ext_sec_lights
        ]
        covers_open = (dc.get("covers") or {}).get("open_entities") or []

        # Detect common-area media players currently playing (watching TV in dark != sleeping!)
        rooms_cfg = (
            (self._sup.config.house_profile.get("rooms") or {})
            if isinstance(self._sup.config.house_profile, dict)
            else {}
        )
        common_media_eids: set[str] = set()
        for rid, rcfg in rooms_cfg.items():
            if isinstance(rcfg, dict) and self._is_common_room(rid):
                for meid in rcfg.get("media_players") or []:
                    common_media_eids.add(str(meid))
        for eid in all_states:
            if eid.startswith("media_player.") and any(tok in eid.lower() for tok in ("tv", "khach", "living", "speaker", "loa")):
                common_media_eids.add(eid)
        common_media_playing = [
            eid
            for eid in sorted(common_media_eids)
            if str((all_states.get(eid) or {}).get("state") or "").strip().lower() == "playing"
        ]

        # Explicit sleeping assertion: NEVER invalidated by 1-2 brief midnight lights (22:00-05:30)!
        # Only invalidated on sustained morning wake (>= 06:00 AND >= 2 corroborating wake signals).
        sleep_assertions = [a for a in active_assertions if a.kind == "sleeping" and bool(a.value)]
        if sleep_assertions and now_local.hour >= 6:
            wake_signals = 0
            if len(indoor_lights_on) >= 2:
                wake_signals += 1
            if len(covers_open) >= 1:
                wake_signals += 1
            if common_media_playing:
                wake_signals += 1
            if (now_epoch - self._common_area_last_activity_ts) <= 900.0 and self._common_area_last_activity_ts > 0:
                wake_signals += 1
            if wake_signals >= 2:
                for sa in sleep_assertions:
                    self.remove_assertion(sa.key)
                sleep_assertions = []
                active_assertions = self.get_active_assertions(now_ts=now_epoch)

        laundry_assertions = [a for a in active_assertions if a.kind == "drying_laundry" and bool(a.value)]
        quiet_assertions = [a for a in active_assertions if a.kind == "quiet_mode" and bool(a.value)]
        departed_assertions = [a for a in active_assertions if a.kind == "member_recently_departed" and bool(a.value)]
        recent_occ_by_room: dict[str, ContextAssertion] = {
            a.room_id: a for a in active_assertions if a.kind == "room_recently_occupied" and a.room_id
        }

        common_recent_activity = (
            (self._common_area_last_activity_ts > 0 and (now_epoch - self._common_area_last_activity_ts) <= 900.0)
            or any(self._is_common_room(rid) for rid in recent_occ_by_room)
        )
        has_observable_activity_sources = (
            int((dc.get("lights") or {}).get("total", 0)) > 0
            or len(common_media_eids) > 0
            or any(bool((rooms.get(rid) or {}).get("active_presence_sensors")) for rid in rooms)
        )

        # --- Determine household_mode & sleeping_state (Uncertainty-First!) ---
        nap_quiet = (
            bool(utilities.is_nap_quiet_active(now_local))
            if (utilities is not None and hasattr(utilities, "is_nap_quiet_active"))
            else False
        )
        away_mode = bool(getattr(utilities, "away_mode_active", False)) if utilities is not None else False

        quiet_hours_active = False
        quiet_reason = "none"
        sleeping_state = "awake"  # awake | sleeping | nap_quiet | away | unknown
        sleeping_source = "observed_activity"
        sleeping_confidence = 0.85
        sleeping_evidence: list[str] = []

        if sleep_assertions:
            sa = sleep_assertions[0]
            household_mode = "sleeping"
            mode_conf = sa.effective_confidence(now_epoch)
            sleeping_state = "sleeping"
            sleeping_source = sa.source
            sleeping_confidence = mode_conf
            sleeping_evidence = list(sa.evidence) or ["explicit_sleeping_assertion"]
            quiet_hours_active = True
            quiet_reason = "user_stated_sleep"
        elif quiet_assertions:
            qa = quiet_assertions[0]
            household_mode = "quiet"
            mode_conf = qa.effective_confidence(now_epoch)
            sleeping_state = "unknown"
            sleeping_source = qa.source
            sleeping_confidence = mode_conf
            sleeping_evidence = list(qa.evidence) or ["user_quiet_mode"]
            quiet_hours_active = True
            quiet_reason = "user_quiet_mode"
        elif pres_conf < 0.60:
            # Uncertainty-first: NEVER infer sleeping=True when presence evidence is missing/unreliable!
            household_mode = "uncertain"
            mode_conf = pres_conf
            sleeping_state = "unknown"
            sleeping_source = "insufficient_evidence"
            sleeping_confidence = pres_conf
            sleeping_evidence = [f"presence_confidence={pres_conf}", f"source={presence_prov['source']}"]
        elif house_fully_empty_confirmed or (not family_home and away_mode and not any_guest_present):
            household_mode = "away"
            mode_conf = pres_conf
            sleeping_state = "away"
            sleeping_source = presence_prov["source"]
            sleeping_confidence = pres_conf
            sleeping_evidence = ["family_away"]
        elif any_guest_present:
            household_mode = "guest_present"
            mode_conf = 0.95
            sleeping_state = "awake"
            sleeping_source = "guest_present"
            sleeping_confidence = 0.9
            sleeping_evidence = ["guest_present_active"]
        elif family_home and self._is_late_night_sleep_window(now_local):
            if (
                pres_conf >= 0.75
                and len(indoor_lights_on) == 0
                and not common_media_playing
                and not common_recent_activity
                and has_observable_activity_sources
            ):
                household_mode = "sleeping"
                mode_conf = 0.72
                sleeping_state = "sleeping"
                sleeping_source = "inferred_heuristic"
                sleeping_confidence = 0.72
                sleeping_evidence = [
                    f"late_night_hour={now_local.hour:02d}:{now_local.minute:02d}",
                    "indoor_lights_on=0",
                    "common_media_playing=0",
                    "no_common_activity_15m",
                    f"presence_confidence={pres_conf}",
                ]
                quiet_hours_active = True
                quiet_reason = "inferred_night_sleep"
            elif len(indoor_lights_on) > 0 or common_media_playing or common_recent_activity:
                household_mode = "active_home"
                mode_conf = 0.85
                sleeping_state = "awake"
                sleeping_source = "observed_activity"
                sleeping_confidence = 0.88
                if common_media_playing:
                    sleeping_evidence.append(f"media_playing:{','.join(common_media_playing[:2])}")
                if indoor_lights_on:
                    sleeping_evidence.append(f"indoor_lights_on:{len(indoor_lights_on)}")
                if common_recent_activity:
                    sleeping_evidence.append("recent_common_area_activity")
            else:
                # Late night, lights off, but lacking reliable presence/activity sensors -> HONEST UNKNOWN!
                household_mode = "uncertain"
                mode_conf = min(pres_conf, 0.55)
                sleeping_state = "unknown"
                sleeping_source = "insufficient_evidence"
                sleeping_confidence = mode_conf
                sleeping_evidence = ["late_night_insufficient_corroboration"]
        elif nap_quiet and family_home:
            household_mode = "nap_quiet"
            mode_conf = 0.85
            sleeping_state = "nap_quiet"
            sleeping_source = "configured_nap_window"
            sleeping_confidence = 0.85
            sleeping_evidence = ["nap_quiet_window_active"]
            quiet_hours_active = True
            quiet_reason = "nap_quiet"
        elif family_home and now_local.hour == 22:
            household_mode = "evening_wind_down"
            mode_conf = 0.85
            sleeping_state = "awake"
            sleeping_source = "evening_hour"
            sleeping_confidence = 0.82
            sleeping_evidence = ["evening_22h_wind_down"]
        elif family_home:
            household_mode = "active_home"
            mode_conf = pres_conf
            sleeping_state = "awake"
            sleeping_source = presence_prov["source"]
            sleeping_confidence = pres_conf
            sleeping_evidence = ["daytime_family_home"]
        else:
            household_mode = "uncertain"
            mode_conf = min(pres_conf, 0.5)
            sleeping_state = "unknown"
            sleeping_source = "insufficient_evidence"
            sleeping_confidence = mode_conf
            sleeping_evidence = ["presence_uncertain"]

        # --- Data Quality Report (Per-Domain, On-Demand, Zero Monitoring) ---
        dq = DataQualityEvaluator.evaluate(hs, snap, presence_provenance=presence_prov)

        # --- Weather & Laundry Rain Risk ---
        weather_info = (snap.get("climate_details") or {}).get("weather") or {}
        w_cond = str(weather_info.get("condition") or "").strip().lower()
        rain_level = "none"
        rain_reasons: list[str] = []
        if utilities is not None and hasattr(utilities, "_assess_rain"):
            try:
                rain_level, rain_reasons = utilities._assess_rain()
            except Exception:
                rain_level, rain_reasons = "none", []
        is_raining = rain_level in ("light", "heavy") or w_cond in _RAIN_WEATHER_STATES
        rain_imminent = (not is_raining) and (w_cond in _UNSTABLE_RAIN_STATES)
        drying_laundry_active = bool(laundry_assertions)
        laundry_rain_risk = bool(drying_laundry_active and (is_raining or rain_imminent))

        # --- Per-Room Situational Protection ---
        room_situations: dict[str, dict[str, Any]] = {}
        likely_returning_rooms: list[dict[str, Any]] = []
        for rid, rinfo in rooms.items():
            if not isinstance(rinfo, dict):
                continue
            is_common = self._is_common_room(rid)
            guest_prot = bool(rinfo.get("guest_mode")) or (rid in guest_room_ids) or (house_guest_active and is_common)

            rec_occ_a = recent_occ_by_room.get(rid)
            sec_since_occ: float | None = None
            recently_occupied = False
            if rec_occ_a is not None:
                recently_occupied = True
                lo_ts = (rec_occ_a.value or {}).get("last_occupied_ts") if isinstance(rec_occ_a.value, dict) else rec_occ_a.created_at
                sec_since_occ = round(max(0.0, now_epoch - float(lo_ts)), 1)

            occ_status = str(rinfo.get("occupancy_status") or "unknown")
            likely_returning = bool(recently_occupied and family_home and occ_status != "occupied")
            if likely_returning:
                likely_returning_rooms.append(
                    {
                        "room_id": rid,
                        "name": rinfo.get("name") or rid,
                        "fact_type": "prediction",
                        "seconds_since_occupied": sec_since_occ,
                        "confidence": rec_occ_a.effective_confidence(now_epoch) if rec_occ_a else 0.7,
                        "reliable": True,
                        "inputs": [f"room_recently_occupied:{rid}", "family_home=True"],
                        "horizon_sec": int(self._return_grace_sec),
                        "expires_at": rec_occ_a.expires_at if rec_occ_a else (now_epoch + self._return_grace_sec),
                    }
                )

            block_reasons: list[str] = []
            if guest_prot:
                block_reasons.append("guest_present")
            if occ_status == "occupied":
                block_reasons.append("room_occupied")
            elif occ_status == "unknown":
                block_reasons.append("occupancy_unknown")
            if likely_returning:
                block_reasons.append("room_recently_occupied_likely_returning")
            if not dq.domains["presence"].usable_for_auto:
                block_reasons.append("presence_domain_insufficient")

            room_situations[rid] = {
                "room_id": rid,
                "name": rinfo.get("name") or rid,
                "occupancy_status": occ_status,
                "occupancy_confidence": rinfo.get("occupancy_confidence"),
                "guest_protected": guest_prot,
                "recently_occupied": recently_occupied,
                "seconds_since_occupied": sec_since_occ,
                "likely_returning": likely_returning,
                "safe_to_auto_turn_off": len(block_reasons) == 0,
                "auto_turn_off_block_reasons": block_reasons,
            }

        partial_departure = bool(family_home and (departed_assertions or int(pres.get("people_away_count", 0)) > 0))

        recent_ev_all = self._sup.event_engine.get_recent_events(limit=25) if hasattr(self._sup, "event_engine") else []
        recent_events_compact = [
            {
                "entity_id": e.get("entity_id"),
                "old_state": e.get("old_state"),
                "new_state": e.get("new_state"),
                "category": e.get("category"),
                "severity": e.get("severity"),
                "age_sec": round(max(0.0, now_epoch - float(e.get("timestamp") or now_epoch)), 1),
            }
            for e in recent_ev_all
            if (now_epoch - float(e.get("timestamp") or 0.0)) <= 900.0
        ][:12]

        # Strict 3-tier epistemic separation: observed_facts is deeply frozen (read-only)!
        observed_facts = deep_freeze(HomeStateModel.to_llm_context(hs))
        inferred_context = {
            "fact_type": "inferred_context",
            "household_mode": household_mode,
            "household_mode_confidence": round(mode_conf, 3),
            "sleeping_state": sleeping_state,
            "sleeping_source": sleeping_source,
            "sleeping_confidence": round(sleeping_confidence, 3),
            "sleeping_evidence": sleeping_evidence,
            "presence_provenance": presence_prov,
            "quiet_hours_active": quiet_hours_active,
            "quiet_reason": quiet_reason,
            "guest_present": any_guest_present,
            "guest_rooms": sorted(guest_room_ids),
            "house_wide_guest": house_guest_active,
            "drying_laundry": drying_laundry_active,
            "partial_departure": partial_departure,
            "house_fully_empty_confirmed": house_fully_empty_confirmed,
            "recently_departed_members": [a.entity_id for a in departed_assertions if a.entity_id],
            "weather_context": {
                "condition": w_cond or None,
                "is_raining": is_raining,
                "rain_level": rain_level,
                "rain_imminent": rain_imminent,
                "rain_reasons": rain_reasons,
                "laundry_rain_risk": laundry_rain_risk,
            },
            "room_situations": room_situations,
            "active_assertions": [a.to_dict(now_epoch) for a in active_assertions],
            "expired_assertions_pruned": self._expired_pruned_count,
        }

        en_pred = dict(en.get("prediction") or {})
        predictions = {
            "fact_type": "prediction",
            "energy_reserve": {
                "fact_type": "prediction",
                "value": en_pred,
                "confidence": 0.82 if en_pred.get("reliable") else 0.25,
                "reliable": bool(en_pred.get("reliable", False)),
                "inputs": ["battery_soc", "battery_power", "battery_kwh_capacity"],
                "horizon_sec": 3600,
                "expires_at": now_epoch + 300.0,
            },
            "likely_returning_rooms": likely_returning_rooms,
            "laundry_rain_reminder": {
                "fact_type": "prediction",
                "value": laundry_rain_risk,
                "confidence": (
                    min(laundry_assertions[0].effective_confidence(now_epoch), 0.9 if is_raining else 0.7)
                    if laundry_rain_risk
                    else 0.0
                ),
                "reliable": bool(dq.domains["environment"].usable_for_auto or is_raining),
                "inputs": ["drying_laundry", "rain_sensor_or_weather"],
                "horizon_sec": 1800,
                "expires_at": (laundry_assertions[0].expires_at if laundry_assertions else now_epoch),
            },
        }

        return {
            "timestamp": now_epoch,
            "local_time": now_local.strftime("%H:%M %d/%m/%Y"),
            "local_hour": now_local.hour,
            "data_quality": dq.to_dict(),
            "observed_facts": observed_facts,
            "inferred_context": inferred_context,
            "predictions": predictions,
            "recent_events": recent_events_compact,
            "active_plans": list(self._active_plans_cache),
            "behavioral_guards": {
                "off_device_does_not_imply_turn_on": True,
                "single_departure_not_whole_house_away": True,
                "protect_guest_rooms": any_guest_present,
                "suppress_non_urgent_in_quiet_hours": quiet_hours_active,
            },
            "_dq_report": dq,
            "_home_state": hs,
        }

    # ------------------------------------------------------------------
    # Contextual Guard & Action-Demand DataQuality Facade
    # ------------------------------------------------------------------
    def evaluate_action_data_quality(
        self,
        action: ProposedAction,
        sit_ctx: Mapping[str, Any],
        *,
        server_origin: str | None = None,
        decision_type: str = "",
    ) -> ActionQualityVerdict:
        dq_report = sit_ctx.get("_dq_report")
        if not isinstance(dq_report, DataQualityReport):
            hs = sit_ctx.get("_home_state") or self._sup.get_home_state()
            dq_report = DataQualityEvaluator.evaluate(hs, self._sup.context_engine.build_snapshot())
        return DataQualityEvaluator.evaluate_for_action(
            action,
            dq_report,
            sit_ctx,
            all_states=self._sup.context_engine.get_all_states(),
            server_origin=server_origin,
            decision_type=decision_type,
        )

    def evaluate_action_context(
        self,
        action: ProposedAction,
        sit_ctx: Mapping[str, Any],
        *,
        server_origin: str | None = None,
    ) -> ContextGuardVerdict:
        """Evaluate contextual guards for one action (guest protection, likely returning, OFF != turn_on)."""
        dom = action.domain.strip().lower()
        srv = action.service.strip().lower()
        eid = (action.entity_id or "").strip()
        mgr = (action.manager or "").strip().lower()
        origin = server_origin or action.command_origin or infer_server_command_origin(mgr)

        # Direct user instructions are governed by PolicyEngine, not overridden by heuristic convenience guards
        if origin in ("user_direct_ui", "chat_ai_extracted"):
            return ContextGuardVerdict(allowed=True)

        inf = sit_ctx.get("inferred_context") or {}
        room_sits = inf.get("room_situations") or {}
        en = (sit_ctx.get("observed_facts") or {}).get("energy") or {}
        offgrid_emg = bool(en.get("offgrid_shed", False))

        # Guard 1: OFF device does NOT imply autonomous turn_on (except deterministic security deterrent light)
        if (
            dom in ("climate", "fan", "light", "switch")
            and srv == "turn_on"
            and mgr not in ("security_vision_deterrent",)
            and eid
        ):
            cur_obj = self._sup.context_engine.get_state(eid)
            if cur_obj is not None and str(cur_obj.get("state") or "").strip().lower() == "off":
                return ContextGuardVerdict(
                    allowed=False,
                    block_reasons=("off_device_does_not_imply_turn_on",),
                    reason_vi=f"Ngữ cảnh: thiết bị {eid} đang tắt không đồng nghĩa cần tự động bật lên.",
                )

        # Guard 2: Guest-present or recently-occupied (likely returning) room protection on autonomous turn_off
        if dom in ("climate", "fan", "light") and srv == "turn_off" and eid and not offgrid_emg:
            rid = self._entity_to_room_id(eid)
            rs = room_sits.get(rid) if rid else None
            if isinstance(rs, dict) and (rs.get("guest_protected") or rs.get("likely_returning")):
                codes: list[str] = []
                reasons_vi: list[str] = []
                if rs.get("guest_protected"):
                    codes.append("guest_present")
                    reasons_vi.append(f"phòng {rs.get('name')} đang có khách")
                if rs.get("likely_returning"):
                    codes.append("room_recently_occupied_likely_returning")
                    sec = rs.get("seconds_since_occupied")
                    reasons_vi.append(
                        f"phòng {rs.get('name')} mới có người rời đi"
                        + (f" ({int(sec)}s trước)" if sec is not None else "")
                        + ", có khả năng sắp quay lại"
                    )
                return ContextGuardVerdict(
                    allowed=False,
                    block_reasons=tuple(codes),
                    reason_vi=f"Bảo vệ ngữ cảnh: không tự tắt {eid} vì {'; '.join(reasons_vi)}.",
                )

        # Guard 3: Nighttime bedroom sleep protection — never let autonomous AI turn off a bedroom
        # fan/AC at night (21:00–06:59) while the room's member is at home (presence sensors often
        # miss sleeping people or only cover the bathroom).
        if (
            dom in ("fan", "climate")
            and srv == "turn_off"
            and eid
            and not offgrid_emg
            and origin != "user_preset_rule"
        ):
            obs = sit_ctx.get("observed_facts") or {}
            local_hr = obs.get("local_hour")
            if not isinstance(local_hr, (int, float)):
                local_hr = datetime.datetime.now().hour
            is_night_sleep = int(local_hr) >= 21 or int(local_hr) < 7
            rid = self._entity_to_room_id(eid)
            if is_night_sleep and rid:
                hp = self._sup.config.house_profile or {}
                rooms_cfg = hp.get("rooms") or (hp.get("house") or {}).get("rooms") or {}
                rcfg = rooms_cfg.get(rid) if isinstance(rooms_cfg, dict) else None
                if isinstance(rcfg, dict):
                    rname = str(rcfg.get("name") or rid)
                    members = [str(m).strip() for m in (rcfg.get("members") or []) if str(m).strip()]
                    is_bedroom = bool(members) or any(
                        k in rid.lower() or k in rname.lower() for k in ("ngu", "ngủ", "bedroom", "bo_me", "bome", "master")
                    )
                    if is_bedroom and members:
                        any_member_home = any(
                            str((self._sup.context_engine.get_state(m) or {}).get("state", "")).strip().lower() == "home"
                            for m in members
                        )
                        if any_member_home:
                            return ContextGuardVerdict(
                                allowed=False,
                                block_reasons=("night_bedroom_sleep_protection",),
                                reason_vi=(
                                    f"Bảo vệ giấc ngủ ban đêm: không tự tắt {eid} khi thành viên phòng {rname} đang ở nhà."
                                ),
                            )

        return ContextGuardVerdict(allowed=True)

    @staticmethod
    def to_compact_llm_context(sit_ctx: Mapping[str, Any]) -> dict[str, Any]:
        """Token-efficient situational summary for prompts & read-only tools (JSON-serializable, zero device_health)."""
        inf = sit_ctx.get("inferred_context") or {}
        pred = sit_ctx.get("predictions") or {}
        dq = sit_ctx.get("data_quality") or {}
        protected_rooms = [
            {
                "room": rs.get("name"),
                "reasons": list(rs.get("auto_turn_off_block_reasons") or []),
            }
            for rs in (inf.get("room_situations") or {}).values()
            if isinstance(rs, Mapping) and (rs.get("guest_protected") or rs.get("likely_returning"))
        ]
        domain_scores = {
            k: {
                "score": (v or {}).get("score"),
                "usable_for_auto": (v or {}).get("usable_for_auto"),
            }
            for k, v in (dq.get("domains") or {}).items()
            if isinstance(v, Mapping)
        }
        return {
            "household_mode": inf.get("household_mode"),
            "sleeping_state": inf.get("sleeping_state"),
            "sleeping_source": inf.get("sleeping_source"),
            "quiet_hours_active": inf.get("quiet_hours_active"),
            "quiet_reason": inf.get("quiet_reason"),
            "guest_present": inf.get("guest_present"),
            "drying_laundry": inf.get("drying_laundry"),
            "laundry_rain_risk": (inf.get("weather_context") or {}).get("laundry_rain_risk", False),
            "partial_departure": inf.get("partial_departure"),
            "house_fully_empty_confirmed": inf.get("house_fully_empty_confirmed"),
            "protected_rooms": protected_rooms,
            "likely_returning_rooms": unfreeze_for_json(pred.get("likely_returning_rooms") or []),
            "active_plans_count": len(sit_ctx.get("active_plans") or []),
            "data_quality": {
                "ha_connected": dq.get("ha_connected"),
                "snapshot_fresh": dq.get("snapshot_fresh"),
                "domains": domain_scores,
            },
        }
