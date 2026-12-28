"""Phase 1.4 — Reflection, Causal Override Attribution & 0-LLM Decision Explainability.

Strict V3.1.2 architectural guarantees:
1. 100% deterministic Python — ZERO LLM calls anywhere in this module (no hallucinated rationales).
2. Six strict provenance sources (`ai_self`, `user_manual_confirmed`, `user_origin_unverified`,
   `ha_automation`, `external_integration`, `unknown`). `user_id != None` alone NEVER qualifies
   as `user_manual_confirmed`; conflicting or missing provenance fails safe.
3. Five specialized confounder rule sets (`climate_adjust`, `climate_off_empty_room`,
   `lighting_or_fan_off`, `cover_schedule`, `energy_load_shed`) — never a generic flat list.
4. Multi-day causal learning gate: a single override NEVER becomes a durable preference.
   Promotion to `reusable_lessons.status = 'confirmed'` requires >= 3 `CONFIRMED_OPPOSITION`
   events across >= 2 distinct logical days (`Asia/Ho_Chi_Minh` midnight-crossing night rule),
   strictly honoring the 5-step 200-lesson cap (preserving 100% `confirmed` lessons).
5. `SelfEvaluator` strictly differentiates `success`, `unverified` (`executed=1, verified=0`),
   `blocked_safe`, `failed`, `interrupted_unknown` (`executed=NULL, verified=NULL`, 0 auto-retries),
   `pending_approval`, and `overridden_by_user`, preserving `verdict_history_json` and never
   overwriting protected terminal states or `execution_attempts`.
6. `DecisionExplainer` explains decisions strictly from persisted evidence (`cognitive_traces`,
   `decision_evaluations`, `execution_attempts`, `pending_approvals`, `storage_retention_events`),
   separating `observed_facts`, `inferred_context`, and `unknowns_and_gaps`, with 15–90 day
   `compact_explanation_json` fallback and honest pruning notices.
"""

from __future__ import annotations

import datetime
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from house_manager.ha.rest_client import HARestClient

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# 1. Exact 6 Provenance Sources (V3.1.2)
# ----------------------------------------------------------------------
PROVENANCE_AI_SELF: str = "ai_self"
PROVENANCE_USER_MANUAL_CONFIRMED: str = "user_manual_confirmed"
PROVENANCE_USER_ORIGIN_UNVERIFIED: str = "user_origin_unverified"
PROVENANCE_HA_AUTOMATION: str = "ha_automation"
PROVENANCE_EXTERNAL_INTEGRATION: str = "external_integration"
PROVENANCE_UNKNOWN: str = "unknown"

VALID_PROVENANCE_SOURCES: tuple[str, ...] = (
    PROVENANCE_AI_SELF,
    PROVENANCE_USER_MANUAL_CONFIRMED,
    PROVENANCE_USER_ORIGIN_UNVERIFIED,
    PROVENANCE_HA_AUTOMATION,
    PROVENANCE_EXTERNAL_INTEGRATION,
    PROVENANCE_UNKNOWN,
)

VERIFIED_UI_CHANNELS: frozenset[str] = frozenset(
    {"lovelace_ui", "ha_frontend", "mobile_app", "direct_ui"}
)
VERIFIED_PHYSICAL_CHANNELS: frozenset[str] = frozenset(
    {"wall_switch", "physical_remote", "physical_button", "physical_device"}
)
EXTERNAL_SOURCE_HINTS: frozenset[str] = frozenset(
    {
        "external_integration",
        "integration",
        "webhook",
        "cloud",
        "zigbee_group",
        "tuya_schedule",
        "device_schedule",
        "external_api",
    }
)
AUTOMATION_SOURCE_HINTS: frozenset[str] = frozenset({"ha_automation", "automation", "script"})

# ----------------------------------------------------------------------
# 2. Exact 5 Decision Types & Specialized Confounders (V3.1.2)
# ----------------------------------------------------------------------
DECISION_TYPE_CONFOUNDERS: dict[str, tuple[str, ...]] = {
    "climate_adjust": (
        "door_or_window_opened",
        "outdoor_temp_spike_or_drop",
        "room_occupancy_changed",
        "guest_present",
        "power_or_grid_event",
    ),
    "climate_off_empty_room": (
        "person_entered_room",
        "guest_present",
        "door_opened",
        "presence_sensor_unreliable",
    ),
    "lighting_or_fan_off": (
        "person_entered_room",
        "sunset_or_ambient_dark",
        "guest_present",
        "motion_detected",
    ),
    "cover_schedule": (
        "rain_started",
        "projector_or_media_started",
        "strong_sun_glare",
        "guest_present",
    ),
    "energy_load_shed": (
        "grid_restored_or_outage",
        "pv_surplus_or_drop",
        "soc_recovered_or_critical",
        "user_emergency_load",
    ),
}

DEFAULT_OVERRIDE_WINDOW_SEC: float = 1800.0  # 30 minutes
DEFAULT_MIN_OVERRIDE_DELAY_SEC: float = 2.0
MIN_CAUSAL_OCCURRENCES: int = 3
MIN_CAUSAL_DISTINCT_DAYS: int = 2

_TEMP_RE = re.compile(r"(-?\d+(?:\.\d+)?)")


def _resolve_tz(tz_name: str = "Asia/Ho_Chi_Minh") -> datetime.tzinfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name == "Asia/Ho_Chi_Minh":
            return datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")
        return datetime.timezone.utc


def _parse_number(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    m = _TEMP_RE.search(str(raw))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# ----------------------------------------------------------------------
# 3. Structured Result Dataclasses
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class SourceClassification:
    """Result of strict 6-source provenance attribution for a Home Assistant state_changed event."""

    source: str
    confidence: float
    evidence: tuple[str, ...]
    context_id: str | None = None
    parent_id: str | None = None
    user_id: str | None = None
    conflict: bool = False
    channel: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "confidence": round(float(self.confidence), 3),
            "evidence": list(self.evidence),
            "context_id": self.context_id,
            "parent_id": self.parent_id,
            "user_id": self.user_id,
            "conflict": bool(self.conflict),
            "channel": self.channel,
        }


@dataclass(frozen=True)
class CausalOverrideResult:
    """Outcome of causal override attribution for a post-action state change."""

    status: str
    # CONFIRMED_OPPOSITION | CONFOUNDED_NO_LESSON | INSUFFICIENT_PROVENANCE | NON_USER_SOURCE |
    # IGNORED_AI_SELF | NOT_OPPOSING | OUTSIDE_WINDOW | NOT_ELIGIBLE | CHAT_NEW_DIRECTIVE
    eligible: bool
    is_confirmed_opposition: bool
    decision_type: str
    source_classification: SourceClassification
    active_confounders: tuple[str, ...]
    reason_vi: str
    dt_sec: float | None = None
    ai_state: str | None = None
    user_state: str | None = None
    confidence: float = 0.0
    evidence_digest: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "eligible": self.eligible,
            "is_confirmed_opposition": self.is_confirmed_opposition,
            "decision_type": self.decision_type,
            "source_classification": self.source_classification.to_dict(),
            "active_confounders": list(self.active_confounders),
            "reason_vi": self.reason_vi,
            "dt_sec": round(self.dt_sec, 2) if self.dt_sec is not None else None,
            "ai_state": self.ai_state,
            "user_state": self.user_state,
            "confidence": round(float(self.confidence), 3),
            "evidence_digest": dict(self.evidence_digest),
        }


@dataclass(frozen=True)
class SelfEvaluationReport:
    """Deterministic 7-dimension post-action self-evaluation report (0-LLM)."""

    evaluation_id: str
    trace_id: str
    action_id: str | None
    verdict: str
    # success | unverified | blocked_safe | failed | interrupted_unknown | pending_approval | overridden_by_user
    action_success: bool | None
    verified: bool | None
    why_decided: str
    data_used: tuple[str, ...]
    sufficient_evidence: bool
    goal_alignment: float
    side_effects: tuple[str, ...]
    should_decide_differently: bool
    confidence: float
    score: float
    auto_retry_allowed: bool
    summary_vi: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluation_id": self.evaluation_id,
            "trace_id": self.trace_id,
            "action_id": self.action_id,
            "verdict": self.verdict,
            "action_success": self.action_success,
            "verified": self.verified,
            "why_decided": self.why_decided,
            "data_used": list(self.data_used),
            "sufficient_evidence": self.sufficient_evidence,
            "goal_alignment": round(float(self.goal_alignment), 3),
            "side_effects": list(self.side_effects),
            "should_decide_differently": self.should_decide_differently,
            "confidence": round(float(self.confidence), 3),
            "score": round(float(self.score), 3),
            "auto_retry_allowed": self.auto_retry_allowed,
            "summary_vi": self.summary_vi,
        }


# ----------------------------------------------------------------------
# 4. StateChangeSourceClassifier — Strict 6-Source Provenance Attribution
# ----------------------------------------------------------------------
class StateChangeSourceClassifier:
    """Classifies Home Assistant state_changed provenance into the exact 6 V3.1.2 sources.

    Critical invariant:
    - `user_id != None` with `parent_id == None` ALONE is NEVER sufficient for
      `user_manual_confirmed` — it classifies as `user_origin_unverified` because external
      integrations / REST callers / scripts can carry a user_id.
    - Conflicting provenance signals ALWAYS fail safe to `unknown` (`conflict=True`).
    """

    def __init__(
        self,
        *,
        addon_user_id: str | None = None,
        human_user_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        integration_user_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._addon_user_id = str(addon_user_id or "").strip() or None
        self._human_user_ids: set[str] = {str(x).strip() for x in (human_user_ids or ()) if str(x).strip()}
        self._integration_user_ids: set[str] = {
            str(x).strip() for x in (integration_user_ids or ()) if str(x).strip()
        }

    def configure(
        self,
        *,
        addon_user_id: str | None = None,
        human_user_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        integration_user_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if addon_user_id is not None:
            self._addon_user_id = str(addon_user_id).strip() or None
        if human_user_ids is not None:
            self._human_user_ids = {str(x).strip() for x in human_user_ids if str(x).strip()}
        if integration_user_ids is not None:
            self._integration_user_ids = {str(x).strip() for x in integration_user_ids if str(x).strip()}

    def classify(
        self,
        entity_id: str,
        state_obj: Mapping[str, Any] | None,
        *,
        known_ai_context_ids: set[str] | frozenset[str] | None = None,
        recent_automation_context_ids: set[str] | frozenset[str] | None = None,
        is_ai_in_flight: bool = False,
        interaction_evidence: Mapping[str, Any] | None = None,
        addon_user_id: str | None = None,
    ) -> SourceClassification:
        """Deterministically classify the provenance of a state_changed event."""
        st = dict(state_obj or {})
        meta = HARestClient.extract_context_meta(st)
        ctx_id = meta.get("id")
        parent_id = meta.get("parent_id")
        user_id = meta.get("user_id")

        ev_map: dict[str, Any] = {}
        raw_hint = st.get("_provenance_hint")
        if isinstance(raw_hint, Mapping):
            ev_map.update(raw_hint)
        if isinstance(interaction_evidence, Mapping):
            ev_map.update(interaction_evidence)

        channel = str(ev_map.get("channel") or "").strip().lower() or None
        source_hint = str(ev_map.get("source_hint") or "").strip().lower() or None
        integration_domain = str(ev_map.get("integration_domain") or "").strip().lower() or None
        automation_id = str(ev_map.get("automation_id") or "").strip() or None
        physical_confirmed = bool(ev_map.get("physical_confirmed", False))

        eff_addon_uid = str(addon_user_id or self._addon_user_id or "").strip() or None
        ai_ctx_set = known_ai_context_ids or set()
        auto_ctx_set = recent_automation_context_ids or set()

        # 1. Check `ai_self` FIRST — prevents feedback loops from AI's own HA calls
        ai_reasons: list[str] = []
        if is_ai_in_flight:
            ai_reasons.append(f"in_flight_ai_action:{entity_id}")
        if ctx_id and ctx_id in ai_ctx_set:
            ai_reasons.append(f"matched_ai_context_id:{ctx_id}")
        if parent_id and parent_id in ai_ctx_set:
            ai_reasons.append(f"matched_ai_parent_context:{parent_id}")
        if eff_addon_uid and user_id and user_id == eff_addon_uid:
            ai_reasons.append(f"matched_addon_user_id:{eff_addon_uid}")
        if source_hint == PROVENANCE_AI_SELF:
            ai_reasons.append("explicit_ai_self_hint")
        if ai_reasons:
            return SourceClassification(
                source=PROVENANCE_AI_SELF,
                confidence=0.98,
                evidence=tuple(ai_reasons),
                context_id=ctx_id,
                parent_id=parent_id,
                user_id=user_id,
                channel=channel,
            )

        # Gather non-AI provenance signals to explicitly detect contradictions
        claims_manual_ui = channel in VERIFIED_UI_CHANNELS
        claims_physical = channel in VERIFIED_PHYSICAL_CHANNELS and physical_confirmed
        claims_manual = claims_manual_ui or claims_physical

        has_automation_signal = bool(
            parent_id
            or (ctx_id and ctx_id in auto_ctx_set)
            or (parent_id and parent_id in auto_ctx_set)
            or automation_id
            or (source_hint in AUTOMATION_SOURCE_HINTS)
        )
        has_external_signal = bool(
            (user_id and user_id in self._integration_user_ids)
            or integration_domain
            or (source_hint in EXTERNAL_SOURCE_HINTS)
        )

        # 2. Conflicting signals MUST fail safe to `unknown` (NEVER upgrade to `user_manual_confirmed`)
        if claims_manual and (has_automation_signal or has_external_signal):
            conflict_ev = ["conflicting_provenance_signals"]
            if claims_manual:
                conflict_ev.append(f"claimed_channel:{channel}")
            if has_automation_signal:
                conflict_ev.append(f"automation_signal:parent_id={parent_id or automation_id or ctx_id}")
            if has_external_signal:
                conflict_ev.append(
                    f"external_signal:{integration_domain or source_hint or user_id}"
                )
            return SourceClassification(
                source=PROVENANCE_UNKNOWN,
                confidence=0.20,
                evidence=tuple(conflict_ev),
                context_id=ctx_id,
                parent_id=parent_id,
                user_id=user_id,
                conflict=True,
                channel=channel,
            )
        if has_automation_signal and has_external_signal:
            return SourceClassification(
                source=PROVENANCE_UNKNOWN,
                confidence=0.25,
                evidence=(
                    "conflicting_automation_and_external_signals",
                    f"parent_id={parent_id}",
                    f"external={integration_domain or source_hint or user_id}",
                ),
                context_id=ctx_id,
                parent_id=parent_id,
                user_id=user_id,
                conflict=True,
                channel=channel,
            )

        # 3. `ha_automation`
        if has_automation_signal:
            auto_ev: list[str] = []
            if parent_id:
                auto_ev.append(f"ha_context_parent_id:{parent_id}")
            if (ctx_id and ctx_id in auto_ctx_set) or (parent_id and parent_id in auto_ctx_set):
                auto_ev.append("matched_recent_automation_context")
            if automation_id:
                auto_ev.append(f"automation_id:{automation_id}")
            if source_hint in AUTOMATION_SOURCE_HINTS:
                auto_ev.append(f"source_hint:{source_hint}")
            return SourceClassification(
                source=PROVENANCE_HA_AUTOMATION,
                confidence=0.92 if (automation_id or ctx_id in auto_ctx_set or parent_id in auto_ctx_set) else 0.85,
                evidence=tuple(auto_ev),
                context_id=ctx_id,
                parent_id=parent_id,
                user_id=user_id,
                channel=channel,
            )

        # 4. `external_integration`
        if has_external_signal:
            ext_ev: list[str] = []
            if user_id and user_id in self._integration_user_ids:
                ext_ev.append(f"known_integration_user_id:{user_id}")
            if integration_domain:
                ext_ev.append(f"integration_domain:{integration_domain}")
            if source_hint in EXTERNAL_SOURCE_HINTS:
                ext_ev.append(f"source_hint:{source_hint}")
            return SourceClassification(
                source=PROVENANCE_EXTERNAL_INTEGRATION,
                confidence=0.88,
                evidence=tuple(ext_ev),
                context_id=ctx_id,
                parent_id=parent_id,
                user_id=user_id,
                channel=channel,
            )

        # 5. `user_manual_confirmed` — STRICT verified direct UI or physical device evidence ONLY
        if claims_manual_ui and user_id is not None and parent_id is None:
            if not self._human_user_ids or user_id in self._human_user_ids:
                return SourceClassification(
                    source=PROVENANCE_USER_MANUAL_CONFIRMED,
                    confidence=0.94,
                    evidence=(
                        f"verified_ui_channel:{channel}",
                        f"user_id:{user_id}",
                        "parent_id:none",
                    ),
                    context_id=ctx_id,
                    parent_id=None,
                    user_id=user_id,
                    channel=channel,
                )
            # user_id not in configured human_user_ids allowlist -> downgrade to unverified
            return SourceClassification(
                source=PROVENANCE_USER_ORIGIN_UNVERIFIED,
                confidence=0.40,
                evidence=(
                    f"unlisted_human_user_id:{user_id}",
                    f"channel:{channel}",
                ),
                context_id=ctx_id,
                parent_id=None,
                user_id=user_id,
                channel=channel,
            )

        if claims_physical and parent_id is None:
            return SourceClassification(
                source=PROVENANCE_USER_MANUAL_CONFIRMED,
                confidence=0.90,
                evidence=(
                    f"verified_physical_channel:{channel}",
                    "physical_confirmed:true",
                ),
                context_id=ctx_id,
                parent_id=None,
                user_id=user_id,
                channel=channel,
            )

        # 6. `user_origin_unverified` — user_id present with parent_id=None, WITHOUT direct UI/physical proof
        if user_id is not None and parent_id is None:
            return SourceClassification(
                source=PROVENANCE_USER_ORIGIN_UNVERIFIED,
                confidence=0.45,
                evidence=(
                    f"user_id_without_verified_interaction:{user_id}",
                    "parent_id:none",
                ),
                context_id=ctx_id,
                parent_id=None,
                user_id=user_id,
                channel=channel,
            )

        # 7. `unknown` — missing/empty context or unconfirmed physical/external change
        unk_ev = ["missing_or_insufficient_context_provenance"]
        if channel in VERIFIED_PHYSICAL_CHANNELS and not physical_confirmed:
            unk_ev.append(f"unconfirmed_physical_claim:{channel}")
        if channel in VERIFIED_UI_CHANNELS and user_id is None:
            unk_ev.append(f"ui_channel_missing_user_id:{channel}")
        return SourceClassification(
            source=PROVENANCE_UNKNOWN,
            confidence=0.20,
            evidence=tuple(unk_ev),
            context_id=ctx_id,
            parent_id=parent_id,
            user_id=user_id,
            channel=channel,
        )


# ----------------------------------------------------------------------
# 5. CausalOverrideAnalyzer — Specialized 5-Type Confounders & Multi-Day Gate
# ----------------------------------------------------------------------
class CausalOverrideAnalyzer:
    """Determines whether a post-action state change is a genuine `CONFIRMED_OPPOSITION`
    against an AI decision and gates reusable lesson promotion across >= 3 times & >= 2 logical days."""

    def __init__(
        self,
        *,
        timezone_name: str = "Asia/Ho_Chi_Minh",
        min_occurrences: int = MIN_CAUSAL_OCCURRENCES,
        min_distinct_days: int = MIN_CAUSAL_DISTINCT_DAYS,
    ) -> None:
        self._timezone_name = str(timezone_name or "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
        self._tz = _resolve_tz(self._timezone_name)
        self._min_occurrences = max(2, int(min_occurrences))
        self._min_distinct_days = max(2, int(min_distinct_days))

    def classify_logical_day(self, ts_val: float) -> tuple[str, str]:
        """Return `(period, logical_day_str)` in `Asia/Ho_Chi_Minh` using the midnight-crossing night rule:
        hours 00:00–05:59 belong to the prior night's logical date so 23:30 and 00:30 count as ONE night."""
        dt = datetime.datetime.fromtimestamp(ts_val, tz=self._tz)
        if dt.hour >= 21 or dt.hour < 6:
            period = "evening"
            logical_dt = dt - datetime.timedelta(days=1) if dt.hour < 6 else dt
            return period, logical_dt.strftime("%Y-%m-%d")
        return "daytime", dt.strftime("%Y-%m-%d")

    @staticmethod
    def infer_decision_type(
        entity_id: str | None,
        action_service: str | None,
        existing_decision_type: str | None = None,
    ) -> str:
        """Map an evaluation's decision_type / (entity_id, service) to one of the 5 canonical V3.1.2 types."""
        ex = str(existing_decision_type or "").strip().lower()
        if ex in DECISION_TYPE_CONFOUNDERS:
            return ex
        eid = str(entity_id or "").strip().lower()
        srv = str(action_service or "").strip().lower()
        dom = eid.split(".", 1)[0] if "." in eid else (srv.split(".", 1)[0] if "." in srv else "")

        if "energy" in ex or "load_shed" in ex or "soc" in ex:
            return "energy_load_shed"
        if dom == "climate":
            if "turn_off" in srv or srv.endswith(".off"):
                return "climate_off_empty_room"
            return "climate_adjust"
        if dom in ("light", "fan"):
            if "turn_off" in srv:
                return "lighting_or_fan_off"
        if dom == "cover":
            return "cover_schedule"
        return ex or "general"

    @staticmethod
    def extract_state_display(entity_id: str, action_service: str | None, state_obj: Mapping[str, Any] | None) -> str | None:
        if not isinstance(state_obj, Mapping):
            return None
        dom = entity_id.split(".", 1)[0] if "." in entity_id else ""
        srv = str(action_service or "").lower()
        attrs = state_obj.get("attributes") if isinstance(state_obj.get("attributes"), Mapping) else {}
        if dom == "climate" and ("set_temperature" in srv or "temperature" in attrs):
            if "set_temperature" in srv and attrs.get("temperature") is not None:
                t_val = _parse_number(attrs.get("temperature"))
                if t_val is not None:
                    return f"{t_val:.1f}°C"
        if dom == "fan" and "set_percentage" in srv and attrs.get("percentage") is not None:
            p_val = _parse_number(attrs.get("percentage"))
            if p_val is not None:
                return f"{int(round(p_val))}%"
        st = state_obj.get("state")
        return str(st) if st is not None else None

    @staticmethod
    def is_opposing_change(
        entity_id: str,
        action_service: str | None,
        *,
        before_state: str | None,
        ai_after_state: str | None,
        new_state: str | None,
        new_state_obj: Mapping[str, Any] | None = None,
    ) -> bool:
        """Return True ONLY when `new_state` genuinely opposes / reverses the AI's action."""
        dom = entity_id.split(".", 1)[0] if "." in entity_id else ""
        srv = str(action_service or "").lower()
        ai_l = str(ai_after_state or "").strip().lower()
        new_l = str(new_state or "").strip().lower()
        if not new_l or new_l in ("unavailable", "unknown"):
            return False

        # Temperature adjustment check (climate.set_temperature)
        if dom == "climate" and ("set_temperature" in srv or (ai_l.endswith("°c") and new_l.endswith("°c"))):
            ai_t = _parse_number(ai_after_state)
            new_t = _parse_number(new_state)
            if new_t is None and isinstance(new_state_obj, Mapping):
                new_t = _parse_number((new_state_obj.get("attributes") or {}).get("temperature"))
            if ai_t is not None and new_t is not None:
                if abs(new_t - ai_t) < 0.4:
                    return False
                bef_t = _parse_number(before_state)
                if bef_t is not None and abs(ai_t - bef_t) >= 0.4:
                    # Moving further in the SAME direction AI moved is NOT opposing
                    return (new_t - ai_t) * (ai_t - bef_t) < 0
                return True

        # Fan speed adjustment check
        if dom == "fan" and "set_percentage" in srv:
            ai_p = _parse_number(ai_after_state)
            new_p = _parse_number(new_state)
            if new_p is None and isinstance(new_state_obj, Mapping):
                new_p = _parse_number((new_state_obj.get("attributes") or {}).get("percentage"))
            if ai_p is not None and new_p is not None:
                if abs(new_p - ai_p) < 5.0:
                    return False
                bef_p = _parse_number(before_state)
                if bef_p is not None and abs(ai_p - bef_p) >= 5.0:
                    return (new_p - ai_p) * (ai_p - bef_p) < 0
                return True

        # Turn-off reversal (light, switch, fan, climate)
        if "turn_off" in srv or ai_l == "off":
            if dom == "climate":
                return new_l in ("cool", "dry", "fan_only", "heat", "heat_cool", "auto", "on")
            return new_l == "on"

        # Turn-on reversal
        if "turn_on" in srv or ai_l == "on":
            return new_l == "off"

        # Cover open/close reversal
        if dom == "cover":
            if "close_cover" in srv or ai_l.startswith("closed"):
                return new_l.startswith(("open", "opening"))
            if "open_cover" in srv or ai_l.startswith("open"):
                return new_l.startswith(("closed", "closing"))

        # HVAC mode reversal
        if dom == "climate" and "set_hvac_mode" in srv:
            return bool(ai_l) and new_l != ai_l

        return bool(ai_l) and new_l != ai_l

    def detect_confounders(
        self,
        decision_type: str,
        *,
        entity_id: str,
        live_context: Mapping[str, Any] | None = None,
        recent_events: list[Mapping[str, Any]] | None = None,
        confounder_signals: Mapping[str, Any] | None = None,
        decision_ts: float | None = None,
    ) -> list[str]:
        """Evaluate ONLY the specialized confounder set registered for `decision_type`.

        Never mixes confounders across unrelated decision types (e.g., `rain_started` only
        applies to `cover_schedule`, `sunset_or_ambient_dark` only applies to `lighting_or_fan_off`).
        """
        allowed_keys = DECISION_TYPE_CONFOUNDERS.get(decision_type, ())
        if not allowed_keys:
            return []

        sig = dict(confounder_signals or {})
        ctx = dict(live_context or {})
        obs = ctx.get("observed_facts") if isinstance(ctx.get("observed_facts"), Mapping) else {}
        inf = ctx.get("inferred_context") if isinstance(ctx.get("inferred_context"), Mapping) else {}
        events = list(recent_events or [])
        min_ev_ts = float(decision_ts) if decision_ts is not None else 0.0

        def _recent_event_matches(predicate: Any) -> bool:
            for ev in events:
                if not isinstance(ev, Mapping):
                    continue
                ev_ts = float(ev.get("timestamp") or ev.get("ts") or 0.0)
                if min_ev_ts > 0.0 and ev_ts > 0.0 and ev_ts < (min_ev_ts - 60.0):
                    continue
                if predicate(ev):
                    return True
            return False

        # Helper: locate target room in live_context (if present)
        room_sit: Mapping[str, Any] | None = None
        room_sits = inf.get("room_situations") if isinstance(inf.get("room_situations"), Mapping) else {}
        eid_l = entity_id.lower()
        for rid, rinfo in room_sits.items():
            if not isinstance(rinfo, Mapping):
                continue
            r_entities = rinfo.get("entities") or ()
            if entity_id in r_entities or str(rid).lower() in eid_l:
                room_sit = rinfo
                break

        active: list[str] = []
        for key in allowed_keys:
            # 1. Explicit observed signal flag for this exact confounder key
            if bool(sig.get(key)):
                active.append(key)
                continue

            # 2. Structured inference from live_context & recent_events per specific confounder
            if key == "guest_present":
                if bool(inf.get("guest_present")) or (room_sit and bool(room_sit.get("guest_protected"))):
                    active.append(key)

            elif key in ("door_or_window_opened", "door_opened"):
                if _recent_event_matches(
                    lambda e: (
                        ("door" in str(e.get("entity_id") or "").lower() or "cua" in str(e.get("entity_id") or "").lower() or "window" in str(e.get("entity_id") or "").lower())
                        and str(e.get("new_state") or "").lower() in ("on", "open")
                    )
                ):
                    active.append(key)

            elif key == "outdoor_temp_spike_or_drop":
                delta = _parse_number(sig.get("outdoor_temp_delta_c"))
                if delta is not None and abs(delta) >= 2.5:
                    active.append(key)

            elif key in ("room_occupancy_changed", "person_entered_room"):
                if room_sit and str(room_sit.get("occupancy_status") or "").lower() == "occupied":
                    if key == "person_entered_room":
                        active.append(key)
                target_states = (
                    ("on", "off", "home", "not_home", "detected", "clear")
                    if key == "room_occupancy_changed"
                    else ("on", "home", "detected")
                )
                if _recent_event_matches(
                    lambda e: (
                        (
                            str(e.get("domain") or "").lower() == "person"
                            or "cd_" in str(e.get("entity_id") or "").lower()
                            or "occupancy" in str(e.get("entity_id") or "").lower()
                            or "presence" in str(e.get("entity_id") or "").lower()
                        )
                        and str(e.get("new_state") or "").lower() in target_states
                    )
                ):
                    if key not in active:
                        active.append(key)

            elif key == "presence_sensor_unreliable":
                if room_sit:
                    p_conf = _parse_number(room_sit.get("presence_confidence"))
                    if p_conf is not None and p_conf < 0.6:
                        active.append(key)
                else:
                    p_conf = _parse_number(inf.get("presence_confidence"))
                    if p_conf is not None and p_conf < 0.6:
                        active.append(key)

            elif key == "motion_detected":
                if _recent_event_matches(
                    lambda e: (
                        ("motion" in str(e.get("entity_id") or "").lower() or "cd_" in str(e.get("entity_id") or "").lower())
                        and str(e.get("new_state") or "").lower() == "on"
                    )
                ):
                    active.append(key)

            elif key == "sunset_or_ambient_dark":
                if _recent_event_matches(
                    lambda e: (
                        str(e.get("entity_id") or "").lower() == "sun.sun"
                        and str(e.get("new_state") or "").lower() == "below_horizon"
                    )
                ):
                    active.append(key)
                elif bool(sig.get("ambient_dark")):
                    active.append(key)

            elif key == "rain_started":
                weather = obs.get("weather") if isinstance(obs.get("weather"), Mapping) else {}
                if bool(weather.get("is_raining")):
                    active.append(key)
                elif _recent_event_matches(
                    lambda e: (
                        ("rain" in str(e.get("entity_id") or "").lower() or "mua" in str(e.get("entity_id") or "").lower())
                        and str(e.get("new_state") or "").lower() in ("on", "rainy", "pouring", "wet")
                    )
                ):
                    active.append(key)

            elif key == "projector_or_media_started":
                if _recent_event_matches(
                    lambda e: (
                        str(e.get("domain") or "").lower() == "media_player"
                        and str(e.get("new_state") or "").lower() in ("playing", "on")
                    )
                ):
                    active.append(key)

            elif key == "strong_sun_glare":
                if bool(sig.get("sun_glare")):
                    active.append(key)

            elif key in ("power_or_grid_event", "grid_restored_or_outage"):
                if _recent_event_matches(
                    lambda e: (
                        ("grid" in str(e.get("entity_id") or "").lower() or "inverter" in str(e.get("entity_id") or "").lower())
                        and str(e.get("severity") or "").lower() in ("critical", "important")
                    )
                ):
                    active.append(key)

            elif key == "pv_surplus_or_drop":
                pv_delta = _parse_number(sig.get("pv_delta_w"))
                if pv_delta is not None and abs(pv_delta) >= 800.0:
                    active.append(key)

            elif key == "soc_recovered_or_critical":
                soc_delta = _parse_number(sig.get("soc_delta_pct"))
                if soc_delta is not None and abs(soc_delta) >= 10.0:
                    active.append(key)

            elif key == "user_emergency_load":
                if bool(sig.get("emergency_load")):
                    active.append(key)

        return active

    def analyze_override(
        self,
        evaluation_doc: Mapping[str, Any],
        *,
        entity_id: str,
        new_state: str | None,
        source_classification: SourceClassification,
        before_state: str | None = None,
        ai_after_state: str | None = None,
        new_state_obj: Mapping[str, Any] | None = None,
        live_context: Mapping[str, Any] | None = None,
        recent_events: list[Mapping[str, Any]] | None = None,
        confounder_signals: Mapping[str, Any] | None = None,
        is_chat_directive: bool = False,
        override_ts: float | None = None,
        window_sec: float = DEFAULT_OVERRIDE_WINDOW_SEC,
        min_delay_sec: float = DEFAULT_MIN_OVERRIDE_DELAY_SEC,
    ) -> CausalOverrideResult:
        """Perform strict causal attribution for a post-action state change."""
        now_ov = float(override_ts) if override_ts is not None else time.time()
        eval_ts = float(evaluation_doc.get("ts") or evaluation_doc.get("updated_at") or 0.0)
        dt_sec = (now_ov - eval_ts) if eval_ts > 0.0 else None

        action_service = evaluation_doc.get("action_service")
        decision_type = self.infer_decision_type(
            entity_id,
            action_service,
            evaluation_doc.get("decision_type"),
        )
        eff_ai_after = (
            ai_after_state
            if ai_after_state is not None
            else (evaluation_doc.get("expected_state") or (evaluation_doc.get("compact_explanation") or {}).get("after_state"))
        )
        eff_before = before_state or (evaluation_doc.get("compact_explanation") or {}).get("before_state")
        eff_new_disp = new_state or self.extract_state_display(entity_id, action_service, new_state_obj)

        # Gate 0: Ignore AI's own echo immediately
        if source_classification.source == PROVENANCE_AI_SELF:
            return CausalOverrideResult(
                status="IGNORED_AI_SELF",
                eligible=False,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi="Thay đổi trạng thái xuất phát từ chính lệnh AI (ai_self) — không phải override.",
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )

        # Gate 1: Separate chat initial/follow-up directive from post-action manual override
        if is_chat_directive:
            return CausalOverrideResult(
                status="CHAT_NEW_DIRECTIVE",
                eligible=False,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi="Đây là chỉ thị mới của người dùng qua Chat, không phải bằng chứng phản đối quyết định AI.",
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )

        # Gate 2: Evaluation MUST be a verified successful non-direct-UI execution
        verdict = str(evaluation_doc.get("verdict") or "").strip()
        verified = evaluation_doc.get("verified")
        cmd_origin = str(evaluation_doc.get("command_origin") or "").strip().lower()
        if verdict != "success" or verified not in (1, True):
            return CausalOverrideResult(
                status="NOT_ELIGIBLE",
                eligible=False,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi=(
                    f"Quyết định ở trạng thái '{verdict}' (verified={verified}) — "
                    "chỉ phân tích causal override cho hành động đã thực thi và xác minh thành công."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )
        if cmd_origin == "user_direct_ui":
            return CausalOverrideResult(
                status="NOT_ELIGIBLE",
                eligible=False,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi="Hành động ban đầu do chủ nhà bấm trực tiếp trên UI (user_direct_ui), không phải quyết định tự chủ của AI.",
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )

        # Gate 3: Time window check (default 2s .. 1800s)
        if dt_sec is None or dt_sec < min_delay_sec or dt_sec > window_sec:
            return CausalOverrideResult(
                status="OUTSIDE_WINDOW",
                eligible=False,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi=(
                    f"Khoảng thời gian thay đổi ({dt_sec:.1f}s) nằm ngoài cửa sổ nhân quả "
                    f"[{min_delay_sec:.0f}s..{window_sec:.0f}s]."
                    if dt_sec is not None
                    else "Thiếu mốc thời gian quyết định để kiểm tra cửa sổ nhân quả."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )

        # Gate 4: Opposing direction check
        if not self.is_opposing_change(
            entity_id,
            action_service,
            before_state=str(eff_before) if eff_before is not None else None,
            ai_after_state=str(eff_ai_after) if eff_ai_after is not None else None,
            new_state=eff_new_disp,
            new_state_obj=new_state_obj,
        ):
            return CausalOverrideResult(
                status="NOT_OPPOSING",
                eligible=True,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi=(
                    f"Trạng thái mới ({eff_new_disp}) không đảo chiều so với hành động AI ({eff_ai_after})."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
            )

        # Gate 5: Strict Provenance check — ONLY `user_manual_confirmed` (zero conflict) qualifies!
        if source_classification.source in (PROVENANCE_HA_AUTOMATION, PROVENANCE_EXTERNAL_INTEGRATION):
            return CausalOverrideResult(
                status="NON_USER_SOURCE",
                eligible=True,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi=(
                    f"Thay đổi đến từ nguồn '{source_classification.source}', không phải thao tác thủ công "
                    "của chủ nhà — không tạo bài học phản đối."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
                confidence=source_classification.confidence,
            )

        if source_classification.source != PROVENANCE_USER_MANUAL_CONFIRMED or source_classification.conflict:
            return CausalOverrideResult(
                status="INSUFFICIENT_PROVENANCE",
                eligible=True,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=(),
                reason_vi=(
                    f"Nguồn thay đổi '{source_classification.source}' chưa đủ bằng chứng xác minh thao tác "
                    "trực tiếp của chủ nhà (conflict="
                    f"{source_classification.conflict}) — chỉ ghi nhận sự kiện, không kết luận CONFIRMED_OPPOSITION."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
                confidence=source_classification.confidence,
            )

        # Gate 6: Decision-type specialized confounders
        active_confounders = self.detect_confounders(
            decision_type,
            entity_id=entity_id,
            live_context=live_context,
            recent_events=recent_events,
            confounder_signals=confounder_signals,
            decision_ts=eval_ts,
        )
        if active_confounders:
            return CausalOverrideResult(
                status="CONFOUNDED_NO_LESSON",
                eligible=True,
                is_confirmed_opposition=False,
                decision_type=decision_type,
                source_classification=source_classification,
                active_confounders=tuple(active_confounders),
                reason_vi=(
                    f"Phát hiện yếu tố nhiễu ngữ cảnh cho '{decision_type}': {', '.join(active_confounders)} — "
                    "không quy kết người dùng phản đối AI và không tạo bài học."
                ),
                dt_sec=dt_sec,
                ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
                user_state=eff_new_disp,
                confidence=round(source_classification.confidence * 0.5, 3),
            )

        # All 6 causal gates passed -> CONFIRMED_OPPOSITION!
        period, logical_day = self.classify_logical_day(now_ov)
        digest = {
            "evaluation_id": evaluation_doc.get("evaluation_id"),
            "trace_id": evaluation_doc.get("trace_id"),
            "action_id": evaluation_doc.get("action_id"),
            "entity_id": entity_id,
            "decision_type": decision_type,
            "ai_state": str(eff_ai_after) if eff_ai_after is not None else None,
            "user_state": eff_new_disp,
            "override_source": PROVENANCE_USER_MANUAL_CONFIRMED,
            "channel": source_classification.channel,
            "dt_sec": round(dt_sec, 1),
            "period": period,
            "logical_day": logical_day,
            "ts": now_ov,
        }
        return CausalOverrideResult(
            status="CONFIRMED_OPPOSITION",
            eligible=True,
            is_confirmed_opposition=True,
            decision_type=decision_type,
            source_classification=source_classification,
            active_confounders=(),
            reason_vi=(
                f"Xác nhận chủ nhà đảo chiều thủ công ({source_classification.channel or 'verified_manual'}) "
                f"trên {entity_id} sau {int(round(dt_sec))}s ({eff_ai_after} -> {eff_new_disp}) với 0 yếu tố nhiễu."
            ),
            dt_sec=dt_sec,
            ai_state=str(eff_ai_after) if eff_ai_after is not None else None,
            user_state=eff_new_disp,
            confidence=min(0.95, source_classification.confidence),
            evidence_digest=digest,
        )

    async def record_and_maybe_promote_lesson(
        self,
        memory_engine: Any,
        evaluation_doc: Mapping[str, Any],
        override_result: CausalOverrideResult,
        *,
        now_ts: float | None = None,
        max_active_lessons: int | None = None,
    ) -> dict[str, Any]:
        """Record a `CONFIRMED_OPPOSITION` evidence item into `reusable_lessons`.

        Strict multi-day promotion rule:
        - Non-`CONFIRMED_OPPOSITION` or unverified provenance: ZERO lesson created or modified.
        - Occurrences < 3 OR distinct logical days < 2: stored ONLY as `status='candidate'`
          (excluded from `get_usable_lessons()` automatic use — 1 override NEVER becomes a habit).
        - Occurrences >= 3 AND distinct logical days >= 2: promoted to `status='confirmed'`.
        - Strictly respects the 5-step 200-lesson capacity rule in `MemoryEngine.upsert_reusable_lesson`
          (never deletes or downgrades existing `confirmed` lessons).
        """
        if (
            not override_result.is_confirmed_opposition
            or override_result.status != "CONFIRMED_OPPOSITION"
            or override_result.source_classification.source != PROVENANCE_USER_MANUAL_CONFIRMED
        ):
            return {
                "recorded": False,
                "promoted": False,
                "status": None,
                "lesson_id": None,
                "reason": "Chỉ ghi bài học khi đạt CONFIRMED_OPPOSITION với nguồn user_manual_confirmed.",
            }

        if memory_engine is None or not hasattr(memory_engine, "upsert_reusable_lesson"):
            return {
                "recorded": False,
                "promoted": False,
                "status": None,
                "lesson_id": None,
                "reason": "MemoryEngine chưa hỗ trợ reusable_lessons.",
            }

        now = float(now_ts) if now_ts is not None else float(override_result.evidence_digest.get("ts") or time.time())
        period, logical_day = self.classify_logical_day(now)
        entity_id = str(override_result.evidence_digest.get("entity_id") or evaluation_doc.get("entity_id") or "").strip()
        domain = entity_id.split(".", 1)[0] if "." in entity_id else "general"
        decision_type = override_result.decision_type
        user_st_norm = re.sub(r"\s+", "_", str(override_result.user_state or "changed").strip().lower())
        context_signature = f"{period}:prefer_{user_st_norm}"
        lesson_key = f"{domain}:{entity_id or 'house'}:{decision_type}:{context_signature}"

        existing = (
            await memory_engine.get_reusable_lesson_by_key(lesson_key)
            if hasattr(memory_engine, "get_reusable_lesson_by_key")
            else None
        )
        prev_count = int(existing.get("evidence_count") or 0) if existing else 0
        prev_days = set(str(d) for d in (existing.get("distinct_days") or [])) if existing else set()
        prev_total_days = int(existing.get("total_distinct_days") or len(prev_days)) if existing else 0

        projected_count = prev_count + 1
        projected_days = prev_total_days + (0 if logical_day in prev_days else 1)
        meets_threshold = (
            projected_count >= self._min_occurrences and projected_days >= self._min_distinct_days
        )
        target_status = "confirmed" if meets_threshold else "candidate"
        confidence = (
            min(0.95, round(0.75 + 0.05 * projected_count, 2))
            if target_status == "confirmed"
            else min(0.70, round(0.45 + 0.08 * projected_count, 2))
        )

        period_vi = "buổi tối/ban đêm" if period == "evening" else "ban ngày"
        lesson_text = (
            f"Tránh {decision_type} trái ý trên {entity_id} vào {period_vi}; "
            f"chủ nhà đã đảo chiều thủ công về '{override_result.user_state}' "
            f"({projected_count} lần qua {projected_days} ngày logic)."
        )

        upsert_kwargs: dict[str, Any] = {
            "lesson_key": lesson_key,
            "domain": domain,
            "entity_id": entity_id or None,
            "decision_type": decision_type,
            "context_signature": context_signature,
            "lesson_text": lesson_text,
            "status": target_status,
            "confidence": confidence,
            "evidence_item": dict(override_result.evidence_digest),
            "logical_day": logical_day,
            "now_ts": now,
            "confirmation_source": "causal_evidence" if meets_threshold else None,
            "confirmed_by": "causal_override_analyzer" if meets_threshold else None,
            "confirmation_reason": (
                f"Đạt ngưỡng bằng chứng nhân quả ({projected_count} lần CONFIRMED_OPPOSITION qua {projected_days} ngày logic)"
                if meets_threshold
                else None
            ),
            "evidence_threshold_met": meets_threshold,
        }
        if max_active_lessons is not None:
            upsert_kwargs["max_active_lessons"] = int(max_active_lessons)

        res = await memory_engine.upsert_reusable_lesson(**upsert_kwargs)
        return {
            "recorded": bool(res.get("ok")),
            "promoted": bool(res.get("ok")) and res.get("status") == "confirmed",
            "status": res.get("status"),
            "confirmation_source": res.get("confirmation_source"),
            "evidence_threshold_met": res.get("evidence_threshold_met"),
            "lesson_id": res.get("lesson_id"),
            "lesson_key": lesson_key,
            "evidence_count": projected_count,
            "distinct_days": projected_days,
            "capacity_warning": bool(res.get("capacity_warning", False)),
            "rejected_capacity": bool(res.get("rejected_capacity", False)),
            "reason": res.get("reason") or "",
        }


# ----------------------------------------------------------------------
# 6. SelfEvaluator — Objective 7-Dimension Evaluation & Delayed Reflection
# ----------------------------------------------------------------------
class SelfEvaluator:
    """Evaluates action outcomes objectively (0-LLM) and orchestrates delayed causal reflection.

    Safety invariants:
    - Never marks an unverified HA call (`executed=1, verified=0`) as `success`.
    - Never re-executes or marks `interrupted_unknown` as confirmed failure/success.
    - Never modifies code, policies, permissions, Kill Switch, or autonomy level.
    - Never overwrites verified terminal outcomes or finalized `execution_attempts`.
    """

    def __init__(
        self,
        *,
        source_classifier: StateChangeSourceClassifier | None = None,
        causal_analyzer: CausalOverrideAnalyzer | None = None,
    ) -> None:
        self.source_classifier = source_classifier or StateChangeSourceClassifier()
        self.causal_analyzer = causal_analyzer or CausalOverrideAnalyzer()

    def evaluate_execution(
        self,
        action_result: Mapping[str, Any] | Any,
        *,
        evaluation_id: str | None = None,
        trace_id: str | None = None,
        action_id: str | None = None,
        rationale: str = "",
        data_used: list[str] | tuple[str, ...] | None = None,
        sufficient_evidence: bool = True,
        confidence: float = 0.75,
        attempt_status: str | None = None,
        pending_approval: bool = False,
        expected_state: str | None = None,
    ) -> SelfEvaluationReport:
        """Evaluate an action result across all 7 reflection dimensions (strictly deterministic)."""
        rec = action_result.to_dict() if hasattr(action_result, "to_dict") else dict(action_result or {})
        eff_eval_id = str(evaluation_id or rec.get("evaluation_id") or f"eval_{uuid.uuid4().hex[:10]}")
        eff_trace_id = str(trace_id or rec.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}")
        eff_action_id = action_id or rec.get("action_id")

        allowed = rec.get("allowed")
        executed = rec.get("executed")
        verified = rec.get("verified")
        att_status = str(attempt_status or rec.get("attempt_status") or "").strip().lower()
        policy_reason = str(rec.get("policy_reason") or "").strip()
        err = str(rec.get("error") or "").strip()
        entity_id = str(rec.get("entity_id") or "").strip()
        service = str(rec.get("service") or "").strip()
        why_decided = str(rationale or rec.get("reason") or policy_reason or f"Thực thi {service} trên {entity_id}").strip()
        used_tuple = tuple(str(x) for x in (data_used or ()) if str(x).strip())
        eff_conf = max(0.0, min(1.0, float(confidence)))

        side_effects: list[str] = []
        auto_retry_allowed = False

        # Strict verdict differentiation — NEVER conflate HA acceptance with verified success!
        if att_status == "interrupted_unknown" or (
            not pending_approval and allowed in (True, 1) and executed is None and verified is None
        ):
            verdict = "interrupted_unknown"
            act_succ: bool | None = None
            ver_bool: bool | None = None
            goal_align = 0.0
            should_diff = False
            score = 0.35
            side_effects.append("process_interrupted_during_execution_state_unknown")
            summary_vi = (
                f"Hành động {service} ({entity_id}) bị gián đoạn giữa chừng (interrupted_unknown); "
                "không xác định được HA đã thực thi hay chưa và KHÔNG tự động chạy lại."
            )
        elif pending_approval:
            verdict = "pending_approval"
            act_succ = None
            ver_bool = None
            goal_align = 0.70
            should_diff = False
            score = 0.75
            summary_vi = f"Hành động {service} ({entity_id}) đang chờ chủ nhà phê duyệt trước khi thực thi."
        elif allowed in (False, 0):
            verdict = "blocked_safe"
            act_succ = False
            ver_bool = False
            goal_align = 0.90
            should_diff = False
            score = 0.85
            if policy_reason:
                side_effects.append(f"blocked_reason:{policy_reason[:120]}")
            summary_vi = (
                f"Hành động {service} ({entity_id}) đã bị chặn an toàn (blocked_safe): "
                f"{policy_reason or 'vi phạm chính sách hoặc thiếu dữ liệu'}."
            )
        elif executed in (False, 0):
            verdict = "failed"
            act_succ = False
            ver_bool = False
            goal_align = 0.10
            should_diff = True
            score = 0.20
            if err:
                side_effects.append(f"ha_error:{err[:120]}")
            summary_vi = (
                f"Hành động {service} ({entity_id}) thất bại khi gọi Home Assistant: "
                f"{err or 'không rõ lỗi'}."
            )
        elif executed in (True, 1) and verified in (False, 0):
            # CRITICAL: HA accepted call_service, but post-check did NOT confirm expected state!
            verdict = "unverified"
            act_succ = True
            ver_bool = False
            goal_align = 0.35
            should_diff = True
            score = 0.40
            side_effects.append(
                f"state_verification_mismatch:expected={expected_state or '?'},actual={rec.get('after_state')}"
            )
            summary_vi = (
                f"Home Assistant đã nhận lệnh {service} ({entity_id}), nhưng kiểm tra trạng thái sau thực thi "
                f"KHÔNG xác minh được kết quả kỳ vọng (verdict=unverified, không kết luận thành công)."
            )
        elif executed in (True, 1) and verified in (True, 1):
            verdict = "success"
            act_succ = True
            ver_bool = True
            goal_align = 1.0 if sufficient_evidence else 0.75
            should_diff = False
            score = 0.95 if sufficient_evidence else 0.75
            if not sufficient_evidence:
                side_effects.append("executed_with_low_evidence_confidence")
            summary_vi = (
                f"Hành động {service} ({entity_id}) thực thi và xác minh trạng thái thành công "
                f"({rec.get('before_state')} -> {rec.get('after_state')})."
            )
        else:
            verdict = "interrupted_unknown"
            act_succ = None
            ver_bool = None
            goal_align = 0.0
            should_diff = False
            score = 0.35
            side_effects.append("incomplete_execution_evidence")
            summary_vi = f"Thiếu dữ liệu kết quả cho {service} ({entity_id}) — xếp loại interrupted_unknown."

        return SelfEvaluationReport(
            evaluation_id=eff_eval_id,
            trace_id=eff_trace_id,
            action_id=eff_action_id,
            verdict=verdict,
            action_success=act_succ,
            verified=ver_bool,
            why_decided=why_decided,
            data_used=used_tuple,
            sufficient_evidence=bool(sufficient_evidence),
            goal_alignment=goal_align,
            side_effects=tuple(side_effects),
            should_decide_differently=should_diff,
            confidence=eff_conf,
            score=score,
            auto_retry_allowed=auto_retry_allowed,
            summary_vi=summary_vi,
        )

    async def apply_delayed_override_reflection(
        self,
        memory_engine: Any,
        *,
        evaluation_doc: Mapping[str, Any],
        entity_id: str,
        new_state_obj: Mapping[str, Any],
        before_state: str | None = None,
        ai_after_state: str | None = None,
        source_classification: SourceClassification | None = None,
        known_ai_context_ids: set[str] | frozenset[str] | None = None,
        recent_automation_context_ids: set[str] | frozenset[str] | None = None,
        is_ai_in_flight: bool = False,
        interaction_evidence: Mapping[str, Any] | None = None,
        live_context: Mapping[str, Any] | None = None,
        recent_events: list[Mapping[str, Any]] | None = None,
        confounder_signals: Mapping[str, Any] | None = None,
        is_chat_directive: bool = False,
        override_ts: float | None = None,
        window_sec: float = DEFAULT_OVERRIDE_WINDOW_SEC,
        max_active_lessons: int | None = None,
    ) -> dict[str, Any]:
        """Run delayed causal override analysis and safely persist reflection without mutating
        protected terminal states or finalized execution attempts."""
        now_ov = float(override_ts) if override_ts is not None else time.time()

        # Enrich known AI context IDs from SQLite execution_attempts if available
        merged_ai_ctx = set(known_ai_context_ids or ())
        meta = HARestClient.extract_context_meta(new_state_obj)
        if memory_engine is not None and hasattr(memory_engine, "has_ai_context_id"):
            for cid in (meta.get("id"), meta.get("parent_id")):
                if cid and await memory_engine.has_ai_context_id(cid):
                    merged_ai_ctx.add(cid)

        src_cls = source_classification or self.source_classifier.classify(
            entity_id,
            new_state_obj,
            known_ai_context_ids=merged_ai_ctx,
            recent_automation_context_ids=recent_automation_context_ids,
            is_ai_in_flight=is_ai_in_flight,
            interaction_evidence=interaction_evidence,
        )

        new_disp = self.causal_analyzer.extract_state_display(
            entity_id,
            evaluation_doc.get("action_service"),
            new_state_obj,
        )
        causal = self.causal_analyzer.analyze_override(
            evaluation_doc,
            entity_id=entity_id,
            new_state=new_disp,
            source_classification=src_cls,
            before_state=before_state,
            ai_after_state=ai_after_state,
            new_state_obj=new_state_obj,
            live_context=live_context,
            recent_events=recent_events,
            confounder_signals=confounder_signals,
            is_chat_directive=is_chat_directive,
            override_ts=now_ov,
            window_sec=window_sec,
        )

        eval_id = str(evaluation_doc.get("evaluation_id") or "").strip()
        lesson_outcome: dict[str, Any] = {"recorded": False, "promoted": False, "lesson_id": None}
        eval_update: dict[str, Any] = {"updated": False, "verdict_changed": False}

        if causal.status == "CONFIRMED_OPPOSITION":
            lesson_outcome = await self.causal_analyzer.record_and_maybe_promote_lesson(
                memory_engine,
                evaluation_doc,
                causal,
                now_ts=now_ov,
                max_active_lessons=max_active_lessons,
            )
            if eval_id and memory_engine is not None and hasattr(memory_engine, "update_evaluation_reflection"):
                eval_update = await memory_engine.update_evaluation_reflection(
                    eval_id,
                    should_decide_differently=True,
                    causal_override_status="confirmed_opposition",
                    override_source=src_cls.source,
                    lesson_id=lesson_outcome.get("lesson_id"),
                    goal_alignment=0.25,
                    side_effects=[f"user_manual_confirmed_override:{causal.ai_state}->{causal.user_state}"],
                    compact_explanation_patch={
                        "causal_override": causal.to_dict(),
                        "lesson_outcome": {
                            "lesson_id": lesson_outcome.get("lesson_id"),
                            "status": lesson_outcome.get("status"),
                            "promoted": lesson_outcome.get("promoted"),
                        },
                    },
                    score=0.35,
                    new_verdict="overridden_by_user",
                    note=causal.reason_vi,
                    ts=now_ov,
                )
        elif causal.status in ("CONFOUNDED_NO_LESSON", "INSUFFICIENT_PROVENANCE", "NON_USER_SOURCE"):
            # Record non-causal observation WITHOUT flipping verdict or creating any lesson!
            status_map = {
                "CONFOUNDED_NO_LESSON": "confounded_no_lesson",
                "INSUFFICIENT_PROVENANCE": "insufficient_provenance",
                "NON_USER_SOURCE": "non_user_source",
            }
            if eval_id and memory_engine is not None and hasattr(memory_engine, "update_evaluation_reflection"):
                eval_update = await memory_engine.update_evaluation_reflection(
                    eval_id,
                    causal_override_status=status_map[causal.status],
                    override_source=src_cls.source,
                    compact_explanation_patch={
                        "causal_override": causal.to_dict(),
                    },
                    note=causal.reason_vi,
                    ts=now_ov,
                )

        return {
            "source_classification": src_cls.to_dict(),
            "causal_result": causal.to_dict(),
            "evaluation_update": eval_update,
            "lesson_outcome": lesson_outcome,
        }


# ----------------------------------------------------------------------
# 7. DecisionExplainer — 0-LLM Evidence-Backed Explainability
# ----------------------------------------------------------------------
class DecisionExplainer:
    """Generates honest, deterministic, 0-LLM decision explanations strictly from persisted SQLite records.

    Guarantees:
    - ZERO LLM calls (deliberately holds no reference to AIBrain / ModelRouter).
    - Separates `observed_facts`, `inferred_context`, and `unknowns_and_gaps`.
    - Explains why an action succeeded, was blocked, awaits approval, failed, remained unverified,
      was interrupted (`interrupted_unknown`), or was overridden by the homeowner.
    - Gracefully falls back to `decision_evaluations.compact_explanation_json` after 14-day
      `cognitive_traces` expiry (valid through 90-day evaluation retention).
    - Honestly cites `storage_retention_events` when data has been pruned early or expired.
    """

    def __init__(self, memory_engine: Any) -> None:
        self._memory = memory_engine

    @staticmethod
    def _extract_epistemic_lists(
        trace_doc: Mapping[str, Any] | None,
        eval_docs: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
        approvals: list[dict[str, Any]],
        *,
        trace_missing_fallback: bool = False,
        retention_notice: dict[str, Any] | None = None,
    ) -> dict[str, list[Any]]:
        observed: list[Any] = []
        inferred: list[Any] = []
        unknowns: list[Any] = []

        def _append_unique(target: list[Any], item: Any) -> None:
            if item not in target:
                target.append(item)

        # 1. Extract from full trace explanation if present
        if trace_doc:
            expl = trace_doc.get("explanation") if isinstance(trace_doc.get("explanation"), Mapping) else {}
            tr_raw = trace_doc.get("trace") if isinstance(trace_doc.get("trace"), Mapping) else {}
            for src_obj in (expl, tr_raw):
                for fact in (src_obj.get("observed_facts") or ()):
                    _append_unique(observed, fact)
                for inf_item in (src_obj.get("inferred_context") or ()):
                    _append_unique(inferred, inf_item)
                for gap in (src_obj.get("unknowns_and_gaps") or src_obj.get("missing_data") or ()):
                    _append_unique(unknowns, gap)

        # 2. Extract from independent decision_evaluations & compact_explanation_json
        for ev in eval_docs:
            compact = ev.get("compact_explanation") if isinstance(ev.get("compact_explanation"), Mapping) else {}
            for fact in (compact.get("observed_facts") or ()):
                _append_unique(observed, fact)
            for inf_item in (compact.get("inferred_context") or ()):
                _append_unique(inferred, inf_item)
            for gap in (compact.get("unknowns_and_gaps") or compact.get("missing_data") or ()):
                _append_unique(unknowns, gap)
            for du in (ev.get("data_used") or ()):
                _append_unique(observed, f"data_used:{du}")

            if ev.get("sufficient_evidence") in (0, False):
                _append_unique(unknowns, f"Độ đầy đủ dữ liệu chưa đạt yêu cầu cho {ev.get('entity_id') or ev.get('evaluation_id')}.")

            verdict = str(ev.get("verdict") or "")
            if verdict == "unverified":
                _append_unique(
                    unknowns,
                    f"HA đã nhận lệnh {ev.get('action_service')} ({ev.get('entity_id')}) nhưng trạng thái thực tế chưa khớp kỳ vọng (verified=0).",
                )
            elif verdict == "interrupted_unknown":
                _append_unique(
                    unknowns,
                    f"Hành động {ev.get('action_service')} ({ev.get('entity_id')}) bị gián đoạn khi khởi động lại (executed=NULL, verified=NULL) — chưa rõ HA đã thực thi hay chưa.",
                )
            elif verdict == "pending_approval":
                _append_unique(
                    unknowns,
                    f"Hành động {ev.get('action_service')} ({ev.get('entity_id')}) đang chờ chủ nhà xác nhận, chưa thực thi.",
                )

            causal_st = str(ev.get("causal_override_status") or "none")
            ov_src = ev.get("override_source")
            if causal_st == "insufficient_provenance":
                _append_unique(
                    unknowns,
                    f"Có thay đổi trạng thái sau hành động nhưng nguồn provenance '{ov_src}' chưa xác minh được thao tác thủ công.",
                )
            elif causal_st == "confounded_no_lesson":
                c_info = compact.get("causal_override") if isinstance(compact.get("causal_override"), Mapping) else {}
                confs = c_info.get("active_confounders") or ()
                _append_unique(
                    inferred,
                    f"Phát hiện yếu tố nhiễu ngữ cảnh ({', '.join(str(c) for c in confs)}) nên không tạo bài học phản đối.",
                )

        # 3. Extract verified execution facts directly from execution_attempts
        for att in attempts:
            st = str(att.get("attempt_status") or "")
            eid = att.get("entity_id") or ""
            srv = att.get("service") or ""
            if st == "verified_ok":
                _append_unique(
                    observed,
                    f"execution_attempt:{att['attempt_id']} ({srv} -> {eid}) verified_ok: {att.get('before_state')} -> {att.get('after_state')}",
                )
            elif st == "unverified":
                _append_unique(
                    observed,
                    f"execution_attempt:{att['attempt_id']} ({srv} -> {eid}) đã gửi lệnh (executed=1) nhưng chưa xác minh (verified=0), after={att.get('after_state')}",
                )
            elif st == "ha_error":
                _append_unique(
                    observed,
                    f"execution_attempt:{att['attempt_id']} ({srv} -> {eid}) lỗi HA (executed=0): {att.get('error')}",
                )
            elif st == "interrupted_unknown":
                _append_unique(
                    unknowns,
                    f"execution_attempt:{att['attempt_id']} ({srv} -> {eid}) interrupted_unknown (executed=NULL, verified=NULL).",
                )

        for ap in approvals:
            _append_unique(
                observed,
                f"approval:{ap.get('id')} status={ap.get('status')} resolution_code={ap.get('resolution_code')}",
            )

        if trace_missing_fallback:
            msg = "Bản ghi cognitive_traces chi tiết (14 ngày) không còn — đang giải thích từ decision_evaluations độc lập (90 ngày)."
            if retention_notice:
                msg += f" (Lý do dọn: {retention_notice.get('reason')}, thời điểm ts={retention_notice.get('ts')})."
            _append_unique(unknowns, msg)

        return {
            "observed_facts": observed,
            "inferred_context": inferred,
            "unknowns_and_gaps": unknowns,
        }

    @staticmethod
    def _build_summary_vi(
        *,
        explanation_source: str,
        trace_doc: Mapping[str, Any] | None,
        eval_docs: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
        retention_notice: dict[str, Any] | None = None,
    ) -> str:
        parts: list[str] = []
        if explanation_source == "compact_evaluation_fallback":
            parts.append("[Nguồn rút gọn 90 ngày — trace chi tiết 14 ngày không còn]")

        if trace_doc and trace_doc.get("input_summary"):
            parts.append(f"Ngữ cảnh yêu cầu: {trace_doc['input_summary']}.")

        if not eval_docs:
            if trace_doc:
                parts.append(
                    f"Kết quả pipeline ({trace_doc.get('pipeline_profile')}): {trace_doc.get('outcome')}."
                )
            elif retention_notice:
                parts.append(
                    f"Dữ liệu quyết định không còn trong CSDL do chính sách lưu trữ "
                    f"({retention_notice.get('reason')} trên bảng {retention_notice.get('table_name')}, "
                    f"đã xóa {retention_notice.get('deleted_count')} bản ghi)."
                )
            else:
                parts.append("Không tìm thấy bản ghi quyết định hoặc trace tương ứng trong CSDL.")
            return " ".join(parts)

        for ev in eval_docs:
            eid = ev.get("entity_id") or "hệ thống"
            srv = ev.get("action_service") or ev.get("decision_type") or "hành động"
            verdict = str(ev.get("verdict") or "unknown")
            rat = str(ev.get("rationale") or "").strip()
            if verdict == "blocked_safe":
                parts.append(f"Đã CHẶN an toàn {srv} ({eid}) — lý do: {rat or 'chính sách/dữ liệu/ngữ cảnh không cho phép'}.")
            elif verdict == "pending_approval":
                parts.append(f"Đang CHỜ DUYỆT {srv} ({eid}) — chưa thực thi ({rat}).")
            elif verdict == "success":
                parts.append(f"Đã thực thi và XÁC MINH THÀNH CÔNG {srv} ({eid}) ({rat}).")
            elif verdict == "overridden_by_user":
                parts.append(
                    f"Hành động {srv} ({eid}) ban đầu thực thi thành công nhưng sau đó được xác nhận chủ nhà "
                    f"đảo chiều thủ công (overridden_by_user, nguồn={ev.get('override_source')})."
                )
            elif verdict == "unverified":
                parts.append(
                    f"Đã gửi lệnh {srv} ({eid}) nhưng CHƯA XÁC MINH được trạng thái sau thực thi (unverified)."
                )
            elif verdict == "failed":
                parts.append(f"Thực thi {srv} ({eid}) THẤT BẠI ({rat}).")
            elif verdict == "interrupted_unknown":
                parts.append(
                    f"Hành động {srv} ({eid}) bị GIÁN ĐOẠN giữa chừng (interrupted_unknown, executed=NULL, verified=NULL) — "
                    "không xác định được HA đã nhận lệnh hay chưa và KHÔNG tự chạy lại."
                )
            else:
                parts.append(f"Quyết định {srv} ({eid}) kết thúc với trạng thái '{verdict}' ({rat}).")

        if attempts:
            parts.append(f"Tổng số lần thử thực thi đã ghi nhận: {len(attempts)}.")
        return " ".join(parts)

    async def _find_retention_notice(self, table_names: tuple[str, ...]) -> dict[str, Any] | None:
        if self._memory is None or not hasattr(self._memory, "get_retention_events"):
            return None
        for tbl in table_names:
            events = await self._memory.get_retention_events(table_name=tbl, limit=1)
            if events:
                return dict(events[0])
        return None

    def _assemble_explanation(
        self,
        *,
        trace_id: str | None,
        evaluation_id: str | None,
        trace_doc: dict[str, Any] | None,
        eval_docs: list[dict[str, Any]],
        attempts: list[dict[str, Any]],
        approvals: list[dict[str, Any]],
        retention_notice: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if trace_doc is None and not eval_docs:
            if retention_notice is not None:
                return {
                    "found": False,
                    "llm_used": False,
                    "explanation_source": "pruned_retention_record",
                    "trace_id": trace_id,
                    "evaluation_id": evaluation_id,
                    "verdict": None,
                    "verdict_history": [],
                    "epistemic_breakdown": {
                        "observed_facts": [
                            f"storage_retention_event:{retention_notice.get('table_name')} "
                            f"reason={retention_notice.get('reason')} deleted={retention_notice.get('deleted_count')}"
                        ],
                        "inferred_context": [],
                        "unknowns_and_gaps": [
                            f"Không tìm thấy bản ghi; đã có sự kiện lưu trữ '{retention_notice.get('reason')}' "
                            f"trên bảng {retention_notice.get('table_name')} (ts={retention_notice.get('ts')}, "
                            f"đã xóa {retention_notice.get('deleted_count')} bản ghi) nên bản ghi có thể đã bị dọn — "
                            "hệ thống không bịa lý do hồi cứu."
                        ],
                    },
                    "policy_and_gate": {
                        "command_origin": None,
                        "blocked_or_not_executed": None,
                        "block_or_non_execution_reason": None,
                        "policy_reasons": [],
                    },
                    "execution_attempts": [],
                    "causal_reflection": None,
                    "retention_notice": retention_notice,
                    "summary_vi": self._build_summary_vi(
                        explanation_source="pruned_retention_record",
                        trace_doc=None,
                        eval_docs=[],
                        attempts=[],
                        retention_notice=retention_notice,
                    ),
                }
            return {
                "found": False,
                "llm_used": False,
                "explanation_source": "not_found",
                "trace_id": trace_id,
                "evaluation_id": evaluation_id,
                "verdict": None,
                "verdict_history": [],
                "epistemic_breakdown": {
                    "observed_facts": [],
                    "inferred_context": [],
                    "unknowns_and_gaps": [
                        "Không tìm thấy bản ghi cognitive_traces hay decision_evaluations khớp mã yêu cầu."
                    ],
                },
                "policy_and_gate": {
                    "command_origin": None,
                    "blocked_or_not_executed": None,
                    "block_or_non_execution_reason": None,
                    "policy_reasons": [],
                },
                "execution_attempts": [],
                "causal_reflection": None,
                "retention_notice": None,
                "summary_vi": "Không tìm thấy bản ghi quyết định hoặc trace tương ứng trong CSDL.",
            }

        expl_source = "full_trace" if trace_doc is not None else "compact_evaluation_fallback"
        primary_eval = eval_docs[0] if eval_docs else None
        epistemic = self._extract_epistemic_lists(
            trace_doc,
            eval_docs,
            attempts,
            approvals,
            trace_missing_fallback=(trace_doc is None),
            retention_notice=retention_notice,
        )

        # Policy & non-execution details
        policy_reasons: list[str] = []
        blocked_or_not_exec = False
        block_reason: str | None = None
        for ev in eval_docs:
            v = str(ev.get("verdict") or "")
            if v in ("blocked_safe", "pending_approval", "failed", "interrupted_unknown", "unverified"):
                blocked_or_not_exec = True
                if block_reason is None:
                    block_reason = str(ev.get("rationale") or v)
            if ev.get("rationale"):
                policy_reasons.append(str(ev["rationale"]))
        for att in attempts:
            if att.get("policy_reason") and str(att["policy_reason"]) not in policy_reasons:
                policy_reasons.append(str(att["policy_reason"]))

        # Causal reflection summary
        causal_info: dict[str, Any] | None = None
        if primary_eval is not None:
            compact = (
                primary_eval.get("compact_explanation")
                if isinstance(primary_eval.get("compact_explanation"), Mapping)
                else {}
            )
            c_obj = compact.get("causal_override") if isinstance(compact.get("causal_override"), Mapping) else {}
            causal_info = {
                "causal_override_status": primary_eval.get("causal_override_status") or "none",
                "override_source": primary_eval.get("override_source"),
                "should_decide_differently": bool(primary_eval.get("should_decide_differently")),
                "lesson_id": primary_eval.get("lesson_id"),
                "active_confounders": list(c_obj.get("active_confounders") or []),
            }

        # Clean attempt summaries (never leaking secrets)
        attempt_views = [
            {
                "attempt_id": a.get("attempt_id"),
                "evaluation_id": a.get("evaluation_id"),
                "action_id": a.get("action_id"),
                "attempt_number": a.get("attempt_number"),
                "attempt_kind": a.get("attempt_kind"),
                "entity_id": a.get("entity_id"),
                "service": a.get("service"),
                "attempt_status": a.get("attempt_status"),
                "executed": a.get("executed"),
                "verified": a.get("verified"),
                "before_state": a.get("before_state"),
                "after_state": a.get("after_state"),
                "ha_context_id": a.get("ha_context_id"),
                "policy_reason": a.get("policy_reason"),
                "error": a.get("error"),
                "started_at": a.get("started_at"),
                "finished_at": a.get("finished_at"),
            }
            for a in attempts
        ]

        return {
            "found": True,
            "llm_used": False,
            "explanation_source": expl_source,
            "trace_id": trace_id or (primary_eval.get("trace_id") if primary_eval else None),
            "evaluation_id": evaluation_id or (primary_eval.get("evaluation_id") if primary_eval else None),
            "pipeline_profile": trace_doc.get("pipeline_profile") if trace_doc else None,
            "verdict": primary_eval.get("verdict") if primary_eval else (trace_doc.get("outcome") if trace_doc else None),
            "verdict_history": list(primary_eval.get("verdict_history") or []) if primary_eval else [],
            "evaluations": [
                {
                    "evaluation_id": e.get("evaluation_id"),
                    "action_id": e.get("action_id"),
                    "entity_id": e.get("entity_id"),
                    "action_service": e.get("action_service"),
                    "decision_type": e.get("decision_type"),
                    "command_origin": e.get("command_origin"),
                    "verdict": e.get("verdict"),
                    "action_success": e.get("action_success"),
                    "verified": e.get("verified"),
                    "rationale": e.get("rationale"),
                    "verdict_history": list(e.get("verdict_history") or []),
                    "causal_override_status": e.get("causal_override_status"),
                    "override_source": e.get("override_source"),
                    "lesson_id": e.get("lesson_id"),
                }
                for e in eval_docs
            ],
            "epistemic_breakdown": epistemic,
            "policy_and_gate": {
                "command_origin": primary_eval.get("command_origin") if primary_eval else None,
                "blocked_or_not_executed": blocked_or_not_exec,
                "block_or_non_execution_reason": block_reason,
                "policy_reasons": policy_reasons,
            },
            "execution_attempts": attempt_views,
            "approvals": approvals,
            "causal_reflection": causal_info,
            "retention_notice": retention_notice if expl_source == "compact_evaluation_fallback" else None,
            "summary_vi": self._build_summary_vi(
                explanation_source=expl_source,
                trace_doc=trace_doc,
                eval_docs=eval_docs,
                attempts=attempts,
                retention_notice=retention_notice,
            ),
        }

    async def explain_trace(self, trace_id: str) -> dict[str, Any]:
        """Explain all decisions linked to `trace_id` (0-LLM, with 15–90d evaluation fallback)."""
        tid = str(trace_id or "").strip()
        if not tid or self._memory is None:
            return self._assemble_explanation(
                trace_id=tid or None,
                evaluation_id=None,
                trace_doc=None,
                eval_docs=[],
                attempts=[],
                approvals=[],
                retention_notice=None,
            )

        trace_doc = (
            await self._memory.get_cognitive_trace(tid)
            if hasattr(self._memory, "get_cognitive_trace")
            else None
        )
        eval_docs = (
            await self._memory.get_evaluations_by_trace(tid)
            if hasattr(self._memory, "get_evaluations_by_trace")
            else []
        )
        attempts = (
            await self._memory.get_attempts_by_trace(tid)
            if hasattr(self._memory, "get_attempts_by_trace")
            else []
        )
        approvals = (
            await self._memory.get_pending_approvals_by_trace(tid)
            if hasattr(self._memory, "get_pending_approvals_by_trace")
            else []
        )
        retention_notice = None
        if trace_doc is None:
            retention_notice = await self._find_retention_notice(
                ("cognitive_traces", "decision_evaluations") if not eval_docs else ("cognitive_traces",)
            )
        return self._assemble_explanation(
            trace_id=tid,
            evaluation_id=eval_docs[0]["evaluation_id"] if len(eval_docs) == 1 else None,
            trace_doc=trace_doc,
            eval_docs=eval_docs,
            attempts=attempts,
            approvals=approvals,
            retention_notice=retention_notice,
        )

    async def explain_evaluation(self, evaluation_id: str) -> dict[str, Any]:
        """Explain a single decision evaluation by `evaluation_id` (0-LLM, independent of trace expiry)."""
        eid = str(evaluation_id or "").strip()
        if not eid or self._memory is None:
            return self._assemble_explanation(
                trace_id=None,
                evaluation_id=eid or None,
                trace_doc=None,
                eval_docs=[],
                attempts=[],
                approvals=[],
                retention_notice=None,
            )

        ev = (
            await self._memory.get_decision_evaluation(eid)
            if hasattr(self._memory, "get_decision_evaluation")
            else None
        )
        if ev is None:
            retention_notice = await self._find_retention_notice(("decision_evaluations", "cognitive_traces"))
            return self._assemble_explanation(
                trace_id=None,
                evaluation_id=eid,
                trace_doc=None,
                eval_docs=[],
                attempts=[],
                approvals=[],
                retention_notice=retention_notice,
            )

        tid = str(ev.get("trace_id") or "").strip() or None
        trace_doc = (
            await self._memory.get_cognitive_trace(tid)
            if tid and hasattr(self._memory, "get_cognitive_trace")
            else None
        )
        attempts = (
            await self._memory.get_attempts_by_evaluation(eid)
            if hasattr(self._memory, "get_attempts_by_evaluation")
            else []
        )
        approvals = (
            await self._memory.get_pending_approvals_by_trace(tid)
            if tid and hasattr(self._memory, "get_pending_approvals_by_trace")
            else []
        )
        retention_notice = None
        if trace_doc is None:
            retention_notice = await self._find_retention_notice(("cognitive_traces",))
        return self._assemble_explanation(
            trace_id=tid,
            evaluation_id=eid,
            trace_doc=trace_doc,
            eval_docs=[ev],
            attempts=attempts,
            approvals=approvals,
            retention_notice=retention_notice,
        )
