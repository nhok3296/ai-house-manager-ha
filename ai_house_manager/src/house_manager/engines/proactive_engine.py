"""Proactive Intelligence Engine: 0-LLM anomaly detection, importance scoring, anti-spam, and direct Zalo escalation."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from house_manager.engines.incident_manager import DetectedFault, SEVERITY_RANK
from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)


@dataclass
class ProactiveIncident:
    """A deterministic household anomaly detected without invoking an LLM."""

    topic_key: str
    entity_id: str | None
    severity: str  # info | advisory | high | critical
    score: int  # 0..100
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
            "suggested_actions_count": len(self.suggested_actions),
            "metadata": dict(self.metadata),
        }


class ProactiveEngine:
    """Detects household anomalies deterministically (0 LLM), routes all alerts & health faults
    through SQLite-backed IncidentManager (6h default cooldown, grouping by integration/area,
    state-transition-only alerting, escalation, and one-shot recovery notices)."""

    def __init__(
        self,
        supervisor: Any,
        *,
        advisory_cooldown_sec: float = 21600.0,
        critical_cooldown_sec: float = 21600.0,
    ) -> None:
        self._sup = supervisor
        self._advisory_cooldown = advisory_cooldown_sec
        self._critical_cooldown = critical_cooldown_sec
        self._scan_lock = asyncio.Lock()
        self._last_emitted: dict[tuple[str, str], float] = {}
        self._last_scan_result: dict[str, Any] = {"ts": 0.0, "incidents": []}

    def _effective_monitoring_mode(self) -> str:
        inc_mgr = getattr(self._sup, "incident_manager", None)
        if inc_mgr is None:
            return "off"
        return str((inc_mgr.config or {}).get("monitoring_mode") or "off").strip().lower()

    def detect_anomalies(self, home_state: dict[str, Any], *, monitoring_mode: str | None = None) -> list[ProactiveIncident]:
        """Pure 0-LLM Python detection across household anomalies & optional device monitoring.

        Device monitoring defaults to `off` (zero unsolicited offline/stale/unknown alerts).
        Optional `zigbee_only` checks strictly physical Zigbee device availability (`*_availability` or ZHA/Z2M).
        """
        incidents: list[ProactiveIncident] = []
        anom = home_state.get("anomalies") or {}
        en = home_state.get("energy") or {}
        dh = home_state.get("device_health") or {}
        pres = home_state.get("presence") or {}
        dc = home_state.get("device_counts") or {}
        local_hour = int(home_state.get("local_hour", 12))
        mon_mode = (monitoring_mode or self._effective_monitoring_mode()).strip().lower()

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

        # 2. Battery rapid drain / evening shortage risk
        #    NEVER panic-shed on stale telemetry OR when PV is actively rising & charging the battery!
        fresh = home_state.get("data_freshness") or {}
        is_stale_snap = bool(fresh.get("is_stale_snapshot", False)) or (fresh.get("ha_connected") is False)
        soc = en.get("battery_soc_pct")
        pv_kw = en.get("pv_power_kw")
        load_kw = en.get("load_power_kw")
        soc_rate = en.get("soc_rate_pct_per_hour")
        est_hrs = en.get("estimated_hours_to_reserve")
        pred = en.get("prediction") or {}
        soc_fresh = bool(pred.get("soc_fresh", True))
        bp_fresh = bool(pred.get("battery_power_fresh", True))
        pv_covering_load = (pv_kw is not None and load_kw is not None and pv_kw >= load_kw)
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

        # 3. PV underperformance during peak midday hours (10:00–14:30)
        pv_peak = float(en.get("pv_peak_w") or 0.0)
        pv_w = en.get("pv_power_w")
        if (
            en.get("enabled")
            and pv_peak >= 2000.0
            and pv_w is not None
            and 10 <= local_hour <= 14
            and pv_w < (pv_peak * 0.08)
            and (dh.get("critical_offline_count") or 0) == 0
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

        # 4. Device monitoring (STRICTLY governed by `monitoring_mode`: off | zigbee_only | full)
        #    - `off` (default): ZERO device offline / stale / unknown alerts!
        #    - `zigbee_only`: ONLY physical Zigbee devices showing offline availability (ignores Android TV, buttons, non-Zigbee, unknown, stale).
        #    - `full`: opt-in full device monitoring with IncidentManager + NotificationGateway.
        if mon_mode == "zigbee_only":
            zb_items = list(dh.get("zigbee_offline_entities") or [])
            if len(zb_items) >= 2:
                names = [str(x.get("name") or x["entity_id"]) for x in zb_items]
                max_min = max(int(x.get("offline_minutes") or 0) for x in zb_items)
                preview = ", ".join(names[:6]) + (f" (+{len(names) - 6} thiết bị khác)" if len(names) > 6 else "")
                incidents.append(
                    ProactiveIncident(
                        topic_key="proactive_integration_offline",
                        entity_id="zigbee:network",
                        severity="warning",
                        score=78,
                        title=f"📶 {len(zb_items)} thiết bị Zigbee ngoại tuyến",
                        summary=(
                            f"Phát hiện {len(zb_items)} thiết bị Zigbee đang ngoại tuyến "
                            f"(lâu nhất {max_min} phút): {preview} — vui lòng kiểm tra mạng Zigbee."
                        ),
                        needs_reasoning=False,
                        direct_zalo_alert=True,
                        metadata={
                            "group_key": "integration:zigbee",
                            "group_label": "Mạng Zigbee",
                            "incident_type": "integration_disconnected",
                            "sensor_profile": "zigbee_availability",
                            "verification_status": "verified",
                            "entity_ids": [x["entity_id"] for x in zb_items],
                            "entity_names": names,
                            "offline_minutes": max_min,
                        },
                    )
                )
            elif len(zb_items) == 1:
                zb = zb_items[0]
                eid = zb["entity_id"]
                incidents.append(
                    ProactiveIncident(
                        topic_key="proactive_device_offline",
                        entity_id=eid,
                        severity="warning",
                        score=72,
                        title="📶 Thiết bị Zigbee ngoại tuyến",
                        summary=(
                            f"{zb.get('name')} ({eid}) đang ở trạng thái ngoại tuyến "
                            f"đã {zb.get('offline_minutes')} phút — vui lòng kiểm tra pin hoặc sóng Zigbee."
                        ),
                        needs_reasoning=False,
                        direct_zalo_alert=True,
                        metadata={
                            **dict(zb),
                            "incident_type": "unavailable",
                            "sensor_profile": "zigbee_availability",
                            "group_key": zb.get("group_key") or "integration:zigbee",
                            "verification_status": "verified",
                            "entity_ids": [eid],
                            "entity_names": [str(zb.get("name") or eid)],
                        },
                    )
                )

        if mon_mode == "full":
            offline_by_group: dict[str, list[dict[str, Any]]] = {}
            for off in dh.get("offline_entities") or []:
                gk = str(off.get("group_key") or f"entity:{off['entity_id']}")
                offline_by_group.setdefault(gk, []).append(off)

            for gk, items in offline_by_group.items():
                non_excluded = [x for x in items if not (x.get("excluded_from_zalo") and x.get("exclusion_reason") and "không trọng yếu" not in str(x.get("exclusion_reason")))]
                actionable_items = [x for x in items if str(x.get("severity") or "informational").lower() in ("critical", "warning")]
                is_real_integration_group = gk.startswith(("integration:", "config_entry:", "device:"))

                if len(non_excluded) >= 2 and not gk.startswith("entity:") and (actionable_items or is_real_integration_group):
                    group_items = non_excluded
                    top_sev = max(
                        (str(x.get("severity") or "informational").lower() for x in group_items),
                        key=lambda s: SEVERITY_RANK.get(s, 1),
                    )
                    if top_sev == "informational" and is_real_integration_group:
                        top_sev = "warning"
                    names = [str(x.get("name") or x["entity_id"]) for x in group_items]
                    glabel = str(group_items[0].get("group_label") or gk)
                    max_min = max(int(x.get("offline_minutes") or 0) for x in group_items)
                    preview = ", ".join(names[:5]) + (f" (+{len(names) - 5} entity khác)" if len(names) > 5 else "")
                    incidents.append(
                        ProactiveIncident(
                            topic_key="proactive_integration_offline",
                            entity_id=gk,
                            severity=top_sev,
                            score=94 if top_sev == "critical" else 76,
                            title=f"⚠️ {glabel} mất kết nối ({len(group_items)} thiết bị)",
                            summary=(
                                f"Phát hiện {len(group_items)} entity cùng thuộc {glabel} đồng loạt 'unavailable' "
                                f"(lâu nhất {max_min} phút): {preview} — vui lòng kiểm tra integration trên Home Assistant."
                            ),
                            needs_reasoning=False,
                            direct_zalo_alert=(top_sev in ("critical", "warning")),
                            metadata={
                                "group_key": gk,
                                "group_label": glabel,
                                "incident_type": "integration_disconnected",
                                "sensor_profile": "integration",
                                "verification_status": "integration_outage",
                                "entity_ids": [x["entity_id"] for x in group_items],
                                "entity_names": names,
                                "offline_minutes": max_min,
                            },
                        )
                    )
                else:
                    for off in actionable_items:
                        eid = off["entity_id"]
                        sev = str(off.get("severity") or "informational").lower()
                        if sev == "informational" or off.get("excluded_from_zalo"):
                            continue
                        is_crit = sev == "critical"
                        incidents.append(
                            ProactiveIncident(
                                topic_key="proactive_critical_offline" if is_crit else "proactive_device_offline",
                                entity_id=eid,
                                severity=sev,
                                score=92 if is_crit else 72,
                                title="⚠️ Thiết bị trọng yếu mất kết nối" if is_crit else "⚠️ Thiết bị mất kết nối",
                                summary=(
                                    f"{off.get('name')} ({eid}) đang ở trạng thái 'unavailable' "
                                    f"đã {off.get('offline_minutes')} phút — vui lòng kiểm tra kết nối trên Home Assistant."
                                ),
                                needs_reasoning=False,
                                direct_zalo_alert=(sev in ("critical", "warning")),
                                metadata={
                                    **dict(off),
                                    "incident_type": "unavailable",
                                    "sensor_profile": str(off.get("sensor_profile") or "general"),
                                    "group_key": gk,
                                    "verification_status": off.get("verification_status") or "verified",
                                    "entity_ids": [eid],
                                    "entity_names": [str(off.get("name") or eid)],
                                },
                            )
                        )

            stale_by_group: dict[str, list[dict[str, Any]]] = {}
            for st in dh.get("stale_entities") or []:
                sev = str(st.get("severity") or "warning").lower()
                if sev == "informational":
                    continue
                gk = str(st.get("group_key") or f"entity:{st['entity_id']}")
                stale_by_group.setdefault(gk, []).append(st)

            for gk, items in stale_by_group.items():
                top_sev = max((str(x.get("severity") or "warning").lower() for x in items), key=lambda s: SEVERITY_RANK.get(s, 1))
                if len(items) >= 2 and not gk.startswith("entity:"):
                    names = [str(x.get("name") or x["entity_id"]) for x in items]
                    glabel = str(items[0].get("group_label") or gk)
                    max_stale = max(int(x.get("stale_minutes") or 0) for x in items)
                    preview = ", ".join(names[:5]) + (f" (+{len(names) - 5} cảm biến khác)" if len(names) > 5 else "")
                    incidents.append(
                        ProactiveIncident(
                            topic_key="proactive_telemetry_stale",
                            entity_id=gk,
                            severity=top_sev,
                            score=72 if top_sev == "warning" else 88,
                            title=f"📡 {glabel}: {len(items)} cảm biến đứng số telemetry",
                            summary=(
                                f"{len(items)} cảm biến định kỳ thuộc {glabel} chưa cập nhật dữ liệu mới "
                                f"(lâu nhất {max_stale} phút): {preview}."
                            ),
                            needs_reasoning=False,
                            direct_zalo_alert=(top_sev in ("critical", "warning")),
                            metadata={
                                "group_key": gk,
                                "group_label": glabel,
                                "incident_type": "stale_telemetry",
                                "sensor_profile": str(items[0].get("sensor_profile") or "periodic_telemetry"),
                                "explicit_stale_override": any(bool(x.get("explicit_stale_override")) for x in items),
                                "verification_status": "verified",
                                "entity_ids": [x["entity_id"] for x in items],
                                "entity_names": names,
                                "stale_minutes": max_stale,
                            },
                        )
                    )
                else:
                    for st in items:
                        eid = st["entity_id"]
                        sev = str(st.get("severity") or "warning").lower()
                        incidents.append(
                            ProactiveIncident(
                                topic_key="proactive_telemetry_stale",
                                entity_id=eid,
                                severity=sev,
                                score=70 if sev == "warning" else 86,
                                title="📡 Cảm biến telemetry không cập nhật",
                                summary=(
                                    f"{st.get('name')} ({st.get('sensor_profile') or st.get('sensor_group')}) "
                                    f"chưa cập nhật số liệu mới đã {st.get('stale_minutes')} phút "
                                    f"(ngưỡng {st.get('threshold_minutes')} phút)."
                                ),
                                needs_reasoning=False,
                                direct_zalo_alert=(sev in ("critical", "warning")),
                                metadata={
                                    **dict(st),
                                    "incident_type": "stale_telemetry",
                                    "sensor_profile": str(st.get("sensor_profile") or "periodic_telemetry"),
                                    "explicit_stale_override": bool(st.get("explicit_stale_override")),
                                    "group_key": gk,
                                    "verification_status": "verified",
                                    "entity_ids": [eid],
                                    "entity_names": [str(st.get("name") or eid)],
                                },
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

        # 6. Abnormal high household load OR unlocked main lock late at night / away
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

        unlocked_locks = (dc.get("locks") or {}).get("unlocked_entities") or []
        if unlocked_locks and ((local_hour >= 23 or local_hour < 5) or (not pres.get("family_home") and pres.get("people_away_count", 0) > 0)):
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

    @staticmethod
    def _incident_to_fault(inc: ProactiveIncident) -> DetectedFault:
        sev_map = {
            "critical": "critical",
            "high": "warning",
            "warning": "warning",
            "advisory": "informational",
            "info": "informational",
            "informational": "informational",
        }
        norm_sev = sev_map.get(str(inc.severity or "warning").lower(), "warning")
        meta = inc.metadata or {}
        inc_type = str(meta.get("incident_type") or inc.topic_key)
        gkey = str(meta.get("group_key") or f"entity:{inc.entity_id or inc.topic_key}")
        eids = list(meta.get("entity_ids") or ([inc.entity_id] if inc.entity_id else []))
        enames = list(meta.get("entity_names") or eids)
        ver_status = str(meta.get("verification_status") or "verified")
        fp = f"{inc.topic_key}:{gkey if inc_type in ('integration_disconnected',) else (inc.entity_id or gkey)}"
        return DetectedFault(
            fingerprint=fp,
            incident_type=inc_type,
            group_key=gkey,
            entity_ids=eids,
            entity_names=enames,
            severity=norm_sev,
            verification_status=ver_status,
            title=inc.title,
            summary=inc.summary,
            sensor_profile=str(meta.get("sensor_profile") or meta.get("sensor_group") or "general"),
            source_module="proactive_engine",
            notify_allowed=bool(inc.direct_zalo_alert),
            explicit_stale_override=bool(meta.get("explicit_stale_override", False)),
            metadata=dict(meta),
        )

    @staticmethod
    def _build_informational_health_faults(home_state: dict[str, Any]) -> list[DetectedFault]:
        """Track `unknown` / `never_had_data` / `nonexistent` as informational incidents in UI/SQLite ONLY (0 Zalo spam)."""
        dh = home_state.get("device_health") or {}
        faults: list[DetectedFault] = []
        # Group unknown entities per integration so UI stays clean instead of 50 noisy rows
        unk_by_group: dict[str, list[dict[str, Any]]] = {}
        for u in dh.get("unknown_entities") or []:
            gk = str(u.get("group_key") or f"entity:{u['entity_id']}")
            unk_by_group.setdefault(gk, []).append(u)
        for gk, items in unk_by_group.items():
            top_sev = max((str(x.get("severity") or "informational").lower() for x in items), key=lambda s: SEVERITY_RANK.get(s, 1))
            names = [str(x.get("name") or x["entity_id"]) for x in items]
            eids = [str(x["entity_id"]) for x in items]
            cls_set = {str(x.get("state_class") or "unknown") for x in items}
            inc_type = "never_had_data" if cls_set == {"never_had_data"} else "unknown"
            integ_ok = any(bool(x.get("integration_healthy")) for x in items)
            if len(items) == 1:
                x = items[0]
                label = "chưa từng có dữ liệu" if inc_type == "never_had_data" else "trạng thái unknown"
                note = " (integration vẫn hoạt động bình thường)" if integ_ok else ""
                faults.append(
                    DetectedFault(
                        fingerprint=f"health_unknown:{eids[0]}",
                        incident_type=inc_type,
                        group_key=gk,
                        entity_ids=eids,
                        entity_names=names,
                        severity=top_sev,
                        verification_status="integration_healthy" if integ_ok else "unverified",
                        title=f"ℹ️ {names[0]} ({label})",
                        summary=f"{names[0]} ({eids[0]}) đang ở trạng thái '{inc_type}'{note}.",
                        sensor_profile="event_driven",
                        source_module="proactive_engine",
                        notify_allowed=False,
                        metadata=dict(x),
                    )
                )
            else:
                glabel = str(items[0].get("group_label") or gk)
                preview = ", ".join(names[:5]) + (f" (+{len(names) - 5} khác)" if len(names) > 5 else "")
                faults.append(
                    DetectedFault(
                        fingerprint=f"health_unknown_group:{gk}",
                        incident_type=inc_type,
                        group_key=gk,
                        entity_ids=eids,
                        entity_names=names,
                        severity=top_sev,
                        verification_status="integration_healthy" if integ_ok else "unverified",
                        title=f"ℹ️ {glabel}: {len(items)} sensor chưa có dữ liệu / unknown",
                        summary=f"{len(items)} entity thuộc {glabel} đang ở trạng thái '{inc_type}': {preview}.",
                        sensor_profile="event_driven",
                        source_module="proactive_engine",
                        notify_allowed=False,
                        metadata={"group_key": gk, "group_label": glabel, "count": len(items)},
                    )
                )
        return faults

    async def scan_and_act(
        self,
        *,
        home_state: dict[str, Any] | None = None,
        now_ts: float | None = None,
        allow_llm_reasoning: bool = True,
    ) -> dict[str, Any]:
        """Serialized (atomic) 0-LLM detection + mandatory IncidentManager -> NotificationGateway routing.
        NEVER bypasses IncidentManager to call ZaloNotifier directly."""
        async with self._scan_lock:
            return await self._scan_and_act_locked(
                home_state=home_state,
                now_ts=now_ts,
                allow_llm_reasoning=allow_llm_reasoning,
            )

    async def _scan_and_act_locked(
        self,
        *,
        home_state: dict[str, Any] | None = None,
        now_ts: float | None = None,
        allow_llm_reasoning: bool = True,
    ) -> dict[str, Any]:
        now = float(now_ts) if now_ts is not None else time.time()
        hs = home_state if home_state is not None else self._sup.get_home_state()
        ha_connected = bool((hs.get("data_freshness") or {}).get("ha_connected", True))
        detected = self.detect_anomalies(hs)

        inc_mgr = getattr(self._sup, "incident_manager", None)
        learning = getattr(self._sup, "learning_engine", None)

        # Build fault list for IncidentManager reconciliation (preserving suppression by LearningEngine)
        active_incidents_map: dict[str, ProactiveIncident] = {}
        faults_for_mgr: list[DetectedFault] = []
        suppressed: list[dict[str, Any]] = []

        for inc in detected:
            if (
                learning is not None
                and inc.severity not in ("critical",)
                and await learning.is_suggestion_suppressed(inc.topic_key, inc.entity_id)
            ):
                suppressed.append({"topic_key": inc.topic_key, "entity_id": inc.entity_id, "reason": "user_rejected_history"})
                continue
            fault = self._incident_to_fault(inc)
            active_incidents_map[fault.fingerprint] = inc
            faults_for_mgr.append(fault)

        # Track informational unknown/never_had_data ONLY when monitoring_mode == "full"
        if self._effective_monitoring_mode() == "full":
            faults_for_mgr.extend(self._build_informational_health_faults(hs))

        reconcile_res: dict[str, Any] = {"opened": [], "escalated": [], "resolved": [], "suppressed": [], "notifications_sent": 0}
        if inc_mgr is None:
            logger.error("ProactiveEngine cannot dispatch monitoring alerts without IncidentManager (bypass forbidden).")
            self._last_scan_result = {
                "ts": now,
                "detected_count": len(detected),
                "handled_count": 0,
                "suppressed_count": len(detected),
                "resolved_count": 0,
                "notifications_sent": 0,
                "incidents": [],
                "resolved": [],
                "suppressed": [{"reason": "missing_incident_manager_bypass_blocked"}],
            }
            return self._last_scan_result

        dh = hs.get("device_health") or {}
        stale_status = str(dh.get("stale_check_status") or "").strip().lower()
        stale_verified = stale_status in ("ok", "partial")
        unchecked_telemetry = set(dh.get("unchecked_telemetry_entities") or [])
        reconcile_res = await inc_mgr.reconcile(
            faults_for_mgr,
            ha_connected=ha_connected,
            stale_check_verified=stale_verified,
            unchecked_telemetry_entities=unchecked_telemetry,
            now_ts=now,
            send_notifications=True,
        )
        actionable_fps = {
            x["fingerprint"] for x in (reconcile_res.get("opened") or [])
        } | {
            x["fingerprint"] for x in (reconcile_res.get("escalated") or [])
        }
        for sup_item in reconcile_res.get("suppressed") or []:
            fp = sup_item.get("fingerprint")
            if fp in active_incidents_map:
                inc = active_incidents_map[fp]
                suppressed.append({"topic_key": inc.topic_key, "entity_id": inc.entity_id, "reason": "incident_already_open"})

        handled: list[dict[str, Any]] = []
        for fp, inc in active_incidents_map.items():
            if fp not in actionable_fps:
                continue

            self._last_emitted[(inc.topic_key, str(inc.entity_id or ""))] = now
            entry: dict[str, Any] = inc.to_dict()
            entry["zalo_sent"] = any(
                x.get("fingerprint") == fp and x.get("notified")
                for x in (*(reconcile_res.get("opened") or []), *(reconcile_res.get("escalated") or []))
            )
            entry["plan"] = None
            entry["reasoning"] = None

            # Log episodic memory & anomaly table ONLY on state transition / escalation (not every 5-min poll!)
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

            # Optional deep reasoning + multi-step planning for multi-factor incidents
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

            # Route battery rapid drain through PlanningEngine (respects Kill Switch & ApprovalQueue!)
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

            # NOTE: Direct Zalo fallback path was permanently removed in v3.1.1 — all monitoring alerts
            # MUST go exclusively through IncidentManager -> NotificationGateway.

            handled.append(entry)

        self._last_scan_result = {
            "ts": now,
            "detected_count": len(detected),
            "handled_count": len(handled),
            "suppressed_count": len(suppressed),
            "resolved_count": len(reconcile_res.get("resolved") or []),
            "notifications_sent": int(reconcile_res.get("notifications_sent") or 0),
            "incidents": handled,
            "resolved": reconcile_res.get("resolved") or [],
            "suppressed": suppressed,
        }
        return self._last_scan_result

    def get_status(self) -> dict[str, Any]:
        return dict(self._last_scan_result)
