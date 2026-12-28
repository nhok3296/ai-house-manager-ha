"""Proactive Intelligence Engine: 0-LLM household & electrical safety anomaly detection,
importance scoring, cooldown filtering, and escalation to ReasoningEngine & PlanningEngine.

NOTE: Device Status Monitoring (unknown / unavailable / offline / stale entity alerts) was
completely removed in v3.3.0. This engine handles ONLY genuine household comfort, energy safety,
and home security conditions (empty-room AC, battery rapid drain, inverter fault/off-grid,
midday PV underperformance, ineffective AC cooling with open door, high load, unlocked door at night).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)


@dataclass
class ProactiveIncident:
    """A deterministically detected household anomaly with importance score."""

    topic_key: str
    entity_id: str | None
    severity: str  # info | advisory | high | critical
    score: int  # 0..100 importance score
    title: str
    summary: str
    needs_reasoning: bool = False
    direct_zalo_alert: bool = False
    suggested_actions: list[ProposedAction] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_key": self.topic_key,
            "entity_id": self.entity_id,
            "severity": self.severity,
            "score": self.score,
            "title": self.title,
            "summary": self.summary,
            "needs_reasoning": self.needs_reasoning,
            "direct_zalo_alert": self.direct_zalo_alert,
            "suggested_actions": [
                {
                    "domain": a.domain,
                    "service": a.full_service,
                    "entity_id": a.entity_id,
                    "data": dict(a.data or {}),
                    "reason": a.reason,
                }
                for a in self.suggested_actions
            ],
            "metadata": self.metadata,
        }


class ProactiveEngine:
    """Detects household comfort, energy safety, and home security anomalies deterministically (0 LLM),
    filters repeat noise with cooldown + LearningEngine suppression, and escalates multi-factor
    incidents to ReasoningEngine & PlanningEngine. Never generates device offline/unknown/stale alerts."""

    def __init__(
        self,
        supervisor: Any,
        *,
        advisory_cooldown_sec: float = 3600.0,
        critical_cooldown_sec: float = 1800.0,
    ) -> None:
        self._sup = supervisor
        self._advisory_cooldown = advisory_cooldown_sec
        self._critical_cooldown = critical_cooldown_sec
        self._scan_lock = asyncio.Lock()
        self._last_emitted: dict[tuple[str, str], float] = {}
        self._last_scan_result: dict[str, Any] = {"ts": 0.0, "incidents": []}
        self._proposal_history: list[dict[str, Any]] = []
        self._dedup_expiry: dict[str, float] = {}

    def detect_anomalies(self, home_state: dict[str, Any]) -> list[ProactiveIncident]:
        """Pure 0-LLM Python detection across genuine household, energy safety, and security conditions."""
        incidents: list[ProactiveIncident] = []
        anom = home_state.get("anomalies") or {}
        en = home_state.get("energy") or {}
        pres = home_state.get("presence") or {}
        dc = home_state.get("device_counts") or {}
        fresh = home_state.get("data_freshness") or {}
        local_hour = int(home_state.get("local_hour", 12))

        # 1. AC running long in confirmed empty room
        for ac in anom.get("ac_in_empty_rooms") or []:
            rt = ac.get("runtime_minutes")
            if rt is not None and rt < 20:
                continue
            eid = ac["entity_id"]
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_ac_empty_room",
                    entity_id=eid,
                    severity="high",
                    score=75,
                    title="❄️ Điều hòa chạy trong phòng trống",
                    summary=(
                        f"{ac.get('name')} ({ac.get('room')}) đang bật {ac.get('hvac_mode')} "
                        f"{f'{rt} phút ' if rt is not None else ''}khi phòng không có người."
                    ),
                    needs_reasoning=False,
                    direct_zalo_alert=True,
                    suggested_actions=[
                        ProposedAction(
                            domain="climate",
                            service="turn_off",
                            entity_id=eid,
                            reason=f"Tắt {ac.get('name')} vì phòng {ac.get('room')} đang trống",
                            manager="ai_proactive",
                            expected_state="off",
                        )
                    ],
                    metadata=dict(ac),
                )
            )

        # 2. Real electrical safety: Inverter fault code or active off-grid load shed
        if en.get("inverter_fault"):
            fault_code = str(en["inverter_fault"])
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_inverter_fault",
                    entity_id="inverter_system",
                    severity="critical",
                    score=96,
                    title="🚨 Cảnh báo lỗi Inverter điện mặt trời",
                    summary=(
                        f"Inverter đang báo mã lỗi thực tế '{fault_code}' "
                        f"(Pin {en.get('battery_soc_pct')}%, PV {en.get('pv_power_kw')} kW, tải {en.get('load_power_kw')} kW) — "
                        f"gia đình kiểm tra hệ thống điện ngay nhé ạ!"
                    ),
                    needs_reasoning=False,
                    direct_zalo_alert=True,
                    metadata={"inverter_fault": fault_code, "soc": en.get("battery_soc_pct")},
                )
            )

        # 3. Battery rapid drain / evening shortage risk
        #    NEVER panic-shed when HA is disconnected, energy data is invalid/unfresh, OR PV is charging the battery!
        is_stale_snap = bool(fresh.get("is_stale_snapshot", False)) or (fresh.get("ha_connected") is False)
        soc = en.get("battery_soc_pct")
        pv_kw = en.get("pv_power_kw")
        load_kw = en.get("load_power_kw")
        soc_rate = en.get("soc_rate_pct_per_hour")
        est_hrs = en.get("estimated_hours_to_reserve")
        pred = en.get("prediction") or {}
        soc_fresh = bool(pred.get("soc_fresh", True))
        bp_fresh = bool(pred.get("battery_power_fresh", True))
        pv_covering_load = pv_kw is not None and load_kw is not None and pv_kw >= load_kw
        rapid_drain = (
            en.get("enabled")
            and not is_stale_snap
            and soc_fresh
            and bp_fresh
            and en.get("battery_flow") == "discharging"
            and not pv_covering_load
            and (
                (soc_rate is not None and soc_rate <= -10.0)
                or (pred.get("reliable") and est_hrs is not None and est_hrs <= 3.0)
                or (soc is not None and soc <= 40.0 and (pv_kw is not None and pv_kw <= 1.0) and (load_kw is not None and load_kw >= 2.0))
            )
        )
        if rapid_drain:
            heavy_names = ", ".join(str(h.get("name")) for h in (en.get("heavy_loads_active") or [])[:5])
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_battery_rapid_drain",
                    entity_id="battery_system",
                    severity="high" if (soc is None or soc > 25.0) else "critical",
                    score=85 if (soc is not None and soc <= 25.0) else 78,
                    title="🔋 Pin lưu trữ giảm nhanh — cần tối ưu tải",
                    summary=(
                        f"Pin còn {soc}% (đang xả {en.get('battery_power_kw')} kW, PV {pv_kw} kW, tải {load_kw} kW"
                        f"{f', ước còn {est_hrs}h tới ngưỡng dự trữ' if est_hrs is not None else ''})."
                        + (f" Tải lớn đang bật: {heavy_names}." if heavy_names else "")
                    ),
                    needs_reasoning=True,
                    direct_zalo_alert=True,
                    metadata={"soc": soc, "pv_kw": pv_kw, "load_kw": load_kw, "est_hrs": est_hrs},
                )
            )

        # 4. PV underperformance during peak midday hours (10:00–14:30)
        pv_peak = float(en.get("pv_peak_w") or 0.0)
        pv_w = en.get("pv_power_w")
        if (
            en.get("enabled")
            and not is_stale_snap
            and pv_peak >= 2000.0
            and pv_w is not None
            and 10 <= local_hour <= 14
            and pv_w < (pv_peak * 0.08)
        ):
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_pv_low",
                    entity_id="pv_system",
                    severity="advisory",
                    score=58,
                    title="☀️ Sản lượng điện mặt trời thấp bất thường giữa trưa",
                    summary=(
                        f"Công suất PV hiện chỉ đạt {en.get('pv_power_kw')} kW "
                        f"(< 8% công suất đỉnh {round(pv_peak / 1000.0, 1)} kW) trong khung giờ trưa."
                    ),
                    needs_reasoning=True,
                    direct_zalo_alert=False,
                    metadata={"pv_w": pv_w, "pv_peak_w": pv_peak},
                )
            )

        # 5. AC ineffective cooling (especially with open door/window in same room!)
        for item in anom.get("ac_ineffective_cooling") or []:
            eid = item["entity_id"]
            doors = [d.get("name") for d in (item.get("open_doors_in_room") or [])]
            door_txt = f" — phát hiện cửa đang mở: {', '.join(doors)} gây thất thoát nhiệt" if doors else ""
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_ac_ineffective",
                    entity_id=eid,
                    severity="high" if doors else "advisory",
                    score=76 if doors else 62,
                    title="🌡️ Điều hòa chạy lâu nhưng phòng chưa mát",
                    summary=(
                        f"{item.get('name')} chạy {item.get('runtime_minutes')} phút ở {item.get('setpoint')}°C "
                        f"nhưng phòng vẫn {item.get('current_temp')}°C{door_txt}. Gia đình kiểm tra đóng cửa giúp em nhé ạ!"
                    ),
                    needs_reasoning=True,
                    direct_zalo_alert=True,
                    metadata=dict(item),
                )
            )

        # 6. Abnormal high household load (>= 6.5 kW)
        if load_kw is not None and load_kw >= 6.5:
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_high_load",
                    entity_id="load_power",
                    severity="high",
                    score=80,
                    title="⚡ Tải điện toàn nhà tăng rất cao",
                    summary=f"Công suất tiêu thụ đang ở mức {load_kw} kW — vui lòng kiểm tra các thiết bị công suất lớn đang chạy cùng lúc.",
                    needs_reasoning=True,
                    direct_zalo_alert=True,
                    metadata={"load_kw": load_kw},
                )
            )

        # 7. Main lock unlocked late at night / away
        unlocked_locks = (dc.get("locks") or {}).get("unlocked_entities") or []
        if unlocked_locks and (
            (local_hour >= 23 or local_hour < 5)
            or (not pres.get("family_home") and pres.get("people_away_count", 0) > 0)
        ):
            lk = unlocked_locks[0]
            incidents.append(
                ProactiveIncident(
                    topic_key="proactive_lock_unlocked",
                    entity_id=lk["entity_id"],
                    severity="critical",
                    score=95,
                    title="🔓 Cảnh báo khóa cửa chưa khóa",
                    summary=f"{lk.get('name')} đang ở trạng thái MỞ vào lúc khuya / khi vắng nhà — gia đình kiểm tra ngay nhé ạ!",
                    needs_reasoning=False,
                    direct_zalo_alert=True,
                    metadata=dict(lk),
                )
            )

        incidents.sort(key=lambda x: x.score, reverse=True)
        return incidents

    def _prune_emitted_cache(self, now_ts: float) -> None:
        if len(self._last_emitted) <= 128:
            return
        max_cd = max(self._advisory_cooldown, self._critical_cooldown, 3600.0) * 2.0
        self._last_emitted = {k: ts for k, ts in self._last_emitted.items() if (now_ts - ts) <= max_cd}

    def _is_in_cooldown(self, inc: ProactiveIncident, now_ts: float) -> bool:
        self._prune_emitted_cache(now_ts)
        key = (inc.topic_key, str(inc.entity_id or ""))
        last = self._last_emitted.get(key)
        cd = self._critical_cooldown if inc.severity in ("high", "critical") else self._advisory_cooldown
        return last is not None and (now_ts - last) < cd

    async def scan_and_act(
        self,
        *,
        home_state: dict[str, Any] | None = None,
        now_ts: float | None = None,
        allow_llm_reasoning: bool = True,
    ) -> dict[str, Any]:
        """Serialized 0-LLM household & safety anomaly scan with cooldown, LearningEngine suppression,
        and escalation to ReasoningEngine & PlanningEngine."""
        async with self._scan_lock:
            now = float(now_ts) if now_ts is not None else time.time()
            hs = home_state if home_state is not None else self._sup.get_home_state()
            detected = self.detect_anomalies(hs)
            learning = getattr(self._sup, "learning_engine", None)

            handled: list[dict[str, Any]] = []
            suppressed: list[dict[str, Any]] = []
            notifications_sent = 0

            for inc in detected:
                dkey = f"{inc.topic_key}:{inc.entity_id or ''}"
                if (
                    learning is not None
                    and inc.severity not in ("critical",)
                    and await learning.is_suggestion_suppressed(inc.topic_key, inc.entity_id)
                ):
                    self.evaluate_proposal(
                        context=inc.title,
                        reason=inc.summary,
                        priority=inc.severity,
                        confidence=min(1.0, inc.score / 100.0),
                        expected_benefit="Giảm thông báo lặp không mong muốn",
                        risk="low",
                        dedup_key=dkey,
                        suppressed_by_rejection=True,
                        now_ts=now,
                    )
                    suppressed.append({"topic_key": inc.topic_key, "entity_id": inc.entity_id, "reason": "user_rejected_history"})
                    continue

                if self._is_in_cooldown(inc, now):
                    self.evaluate_proposal(
                        context=inc.title,
                        reason=inc.summary,
                        priority=inc.severity,
                        confidence=min(1.0, inc.score / 100.0),
                        expected_benefit="Tránh spam trong cooldown",
                        risk="low",
                        dedup_key=dkey,
                        suppressed_by_cooldown=True,
                        now_ts=now,
                    )
                    suppressed.append({"topic_key": inc.topic_key, "entity_id": inc.entity_id, "reason": "cooldown"})
                    continue

                cd = self._critical_cooldown if inc.severity in ("high", "critical") else self._advisory_cooldown
                prop = self.evaluate_proposal(
                    context=inc.title,
                    reason=inc.summary,
                    priority=inc.severity,
                    confidence=min(1.0, inc.score / 100.0),
                    expected_benefit=inc.summary[:120],
                    risk="high" if inc.severity == "critical" else "low",
                    required_approval=bool(inc.suggested_actions),
                    expiry_sec=cd,
                    dedup_key=dkey,
                    can_execute_governed=bool(inc.suggested_actions),
                    now_ts=now,
                )
                self._last_emitted[(inc.topic_key, str(inc.entity_id or ""))] = now
                entry: dict[str, Any] = inc.to_dict()
                entry["proactive_decision"] = prop["decision"]
                entry["zalo_sent"] = False
                entry["plan"] = None
                entry["reasoning"] = None

                await self._sup.memory_engine.log_anomaly(inc.topic_key, inc.severity, inc.summary, inc.metadata)
                if hasattr(self._sup.memory_engine, "log_episode"):
                    await self._sup.memory_engine.log_episode(
                        "proactive_incident",
                        inc.summary,
                        entity_id=inc.entity_id,
                        importance=min(1.0, inc.score / 100.0),
                        details=inc.metadata,
                        ts=now,
                    )

                if hasattr(self._sup, "cognitive_orchestrator"):
                    orch_out = await self._sup.cognitive_orchestrator.process_proactive_incident(
                        inc,
                        home_state=hs,
                        allow_llm_reasoning=allow_llm_reasoning,
                    )
                    entry["trace_id"] = orch_out.get("trace_id")
                    entry["pipeline_profile"] = orch_out.get("pipeline_profile")
                    entry["reasoning"] = orch_out.get("reasoning")
                    entry["plan"] = orch_out.get("plan")
                    if orch_out.get("execution"):
                        entry["execution"] = orch_out["execution"]
                    if orch_out.get("pending_approval") is not None:
                        entry["pending_approval"] = orch_out["pending_approval"]
                else:
                    if inc.needs_reasoning and allow_llm_reasoning and hasattr(self._sup, "reasoning_engine"):
                        try:
                            rr = await self._sup.reasoning_engine.analyze(
                                inc.summary,
                                domain_hint="energy" if "battery" in inc.topic_key or "pv" in inc.topic_key or "load" in inc.topic_key else "general",
                                extra_context=inc.metadata,
                            )
                            entry["reasoning"] = rr.to_dict()
                        except Exception as exc:
                            logger.debug("Proactive ReasoningEngine skipped (%s): %s", inc.topic_key, exc)

                    if inc.topic_key == "proactive_battery_rapid_drain" and hasattr(self._sup, "planning_engine"):
                        plan = await self._sup.planning_engine.build_and_run_energy_optimization_plan(
                            goal=f"Tối ưu điện năng: {inc.title}",
                            home_state=hs,
                            execute=True,
                        )
                        entry["plan"] = plan
                    elif inc.suggested_actions:
                        dispatch_out = await self._sup.dispatch_governed_actions(
                            inc.suggested_actions,
                            server_origin="ai_proactive",
                            summary=inc.title,
                            reason=inc.summary,
                            home_state=hs,
                        )
                        entry["execution"] = [r.to_dict() for r in dispatch_out["exec_results"]]
                        entry["pending_approval"] = dispatch_out["pending_approval"]

                if inc.direct_zalo_alert and self._sup.notifier is not None:
                    cd = self._critical_cooldown if inc.severity in ("high", "critical") else self._advisory_cooldown
                    sent = await self._sup.notifier.send(
                        title=inc.title,
                        message=inc.summary,
                        scenario=inc.topic_key,
                        skip_ai_voice=True,
                        topic_key=f"{inc.topic_key}:{inc.entity_id or ''}",
                        dedup_sec=cd,
                    )
                    entry["zalo_sent"] = bool(sent)
                    if sent:
                        notifications_sent += 1

                handled.append(entry)

            self._last_scan_result = {
                "ts": now,
                "detected_count": len(detected),
                "handled_count": len(handled),
                "suppressed_count": len(suppressed),
                "notifications_sent": notifications_sent,
                "incidents": handled,
                "suppressed": suppressed,
            }
            return self._last_scan_result

    def get_status(self) -> dict[str, Any]:
        return dict(self._last_scan_result)

    PROACTIVE_ACTIONS: tuple[str, ...] = (
        "notify",
        "recommend",
        "ask_owner",
        "execute_governed",
        "defer",
        "suppress",
    )

    def evaluate_proposal(
        self,
        *,
        context: str,
        reason: str,
        priority: str = "medium",
        confidence: float = 0.7,
        expected_benefit: str = "",
        risk: str = "low",
        required_approval: bool = False,
        expiry_sec: float = 3600.0,
        dedup_key: str,
        can_execute_governed: bool = False,
        suppressed_by_rejection: bool = False,
        suppressed_by_cooldown: bool = False,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Select structured proactive action (notify/recommend/ask_owner/execute_governed/defer/suppress)."""
        now = float(now_ts) if now_ts is not None else time.time()
        conf = max(0.0, min(1.0, float(confidence)))
        exp_ts = now + max(60.0, float(expiry_sec))
        dkey = (dedup_key or "").strip() or f"prop_{int(now)}"
        suppression_reason: str | None = None

        prev_exp = self._dedup_expiry.get(dkey, 0.0)
        if suppressed_by_rejection:
            decision = "suppress"
            suppression_reason = "user_rejected_history"
        elif suppressed_by_cooldown or prev_exp > now:
            decision = "suppress"
            suppression_reason = "dedup_active_window"
        elif conf < 0.45:
            decision = "defer"
            suppression_reason = "low_confidence"
        elif required_approval or str(risk).lower() in ("high", "critical"):
            decision = "ask_owner"
        elif can_execute_governed and conf >= 0.75 and str(risk).lower() == "low":
            decision = "execute_governed"
        elif str(priority).lower() in ("high", "critical"):
            decision = "notify"
        else:
            decision = "recommend"

        if decision != "suppress":
            self._dedup_expiry[dkey] = exp_ts

        doc = {
            "decision": decision,
            "context": context,
            "reason": reason,
            "priority": priority,
            "confidence": round(conf, 3),
            "expected_benefit": expected_benefit,
            "risk": risk,
            "required_approval": bool(required_approval),
            "expiry": exp_ts,
            "dedup_key": dkey,
            "suppression_reason": suppression_reason,
            "ts": now,
        }
        self._proposal_history.append(doc)
        if len(self._proposal_history) > 200:
            self._proposal_history = self._proposal_history[-200:]
        return doc

    def get_proactive_stats(self) -> dict[str, Any]:
        total = len(self._proposal_history)
        by_decision: dict[str, int] = {a: 0 for a in self.PROACTIVE_ACTIONS}
        for p in self._proposal_history:
            d = str(p.get("decision") or "")
            if d in by_decision:
                by_decision[d] += 1
        suppressed = by_decision["suppress"]
        return {
            "total": total,
            "by_decision": by_decision,
            "suppressed_count": suppressed,
            "suppression_rate": round(suppressed / total, 4) if total > 0 else None,
            "recent": list(self._proposal_history[-20:]),
        }
