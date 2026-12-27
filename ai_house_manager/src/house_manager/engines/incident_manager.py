"""Incident Manager & Monitoring Policy: persistent SQLite incident lifecycle, grouping, escalation, and recovery."""

from __future__ import annotations

import copy
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

MONITORING_CONFIG_STORAGE_KEY = "monitoring_config"

VALID_SEVERITIES: tuple[str, ...] = ("critical", "warning", "informational")
SEVERITY_RANK: dict[str, int] = {
    "informational": 1,
    "warning": 2,
    "critical": 3,
}

VALID_SENSOR_PROFILES: tuple[str, ...] = (
    "periodic_telemetry",
    "environment",
    "load_dependent",
    "event_driven",
)

DEFAULT_MONITORING_CONFIG: dict[str, Any] = {
    "default_cooldown_sec": 21600,  # 6 hours default anti-spam cooldown
    "escalation_after_sec": 21600,  # 6 hours before escalating still-open critical/warning incident
    "max_escalations": 3,
    "offline_threshold_min": 15,
    "telemetry_thresholds_min": {
        "periodic_telemetry": 15,
        "environment": 120,
        "load_dependent": None,  # Never flagged stale when load is constant/zero
        "event_driven": None,  # Never flagged stale
    },
    "domain_severity": {
        "lock": "critical",
        "alarm_control_panel": "critical",
        "camera": "warning",
        "binary_sensor": "warning",
        "sensor": "warning",
        "climate": "warning",
        "light": "informational",
        "fan": "informational",
        "switch": "warning",
        "cover": "informational",
        "media_player": "informational",
        "weather": "informational",
    },
    "muted_entities": {},  # entity_id -> reason
    "entity_overrides": {},  # entity_id -> {severity, stale_threshold_min, sensor_profile, muted, mute_reason}
}


def merge_monitoring_config(base_cfg: dict[str, Any] | None, override_cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Deep-merge monitoring config safely over DEFAULT_MONITORING_CONFIG."""
    out = copy.deepcopy(DEFAULT_MONITORING_CONFIG)
    for src in (base_cfg, override_cfg):
        if not isinstance(src, dict):
            continue
        for scalar in ("default_cooldown_sec", "escalation_after_sec", "max_escalations", "offline_threshold_min"):
            if scalar in src and src[scalar] is not None:
                try:
                    out[scalar] = max(0, int(src[scalar]))
                except (TypeError, ValueError):
                    pass
        if isinstance(src.get("telemetry_thresholds_min"), dict):
            for k, v in src["telemetry_thresholds_min"].items():
                if k in VALID_SENSOR_PROFILES:
                    if v is None or v == "" or v == 0:
                        out["telemetry_thresholds_min"][k] = None
                    else:
                        try:
                            out["telemetry_thresholds_min"][k] = max(1, int(v))
                        except (TypeError, ValueError):
                            pass
        if isinstance(src.get("domain_severity"), dict):
            for dom, sev in src["domain_severity"].items():
                sev_l = str(sev or "").strip().lower()
                if dom and sev_l in VALID_SEVERITIES:
                    out["domain_severity"][str(dom).strip().lower()] = sev_l
        if isinstance(src.get("muted_entities"), dict):
            for eid, reason in src["muted_entities"].items():
                e_clean = str(eid or "").strip().lower()
                if e_clean:
                    out["muted_entities"][e_clean] = str(reason or "Người dùng tắt giám sát").strip()
        if isinstance(src.get("entity_overrides"), dict):
            for eid, ov in src["entity_overrides"].items():
                e_clean = str(eid or "").strip().lower()
                if not e_clean or not isinstance(ov, dict):
                    continue
                cur = dict(out["entity_overrides"].get(e_clean) or {})
                if "severity" in ov:
                    sev_l = str(ov.get("severity") or "").strip().lower()
                    if sev_l in VALID_SEVERITIES:
                        cur["severity"] = sev_l
                    elif sev_l == "":
                        cur.pop("severity", None)
                if "stale_threshold_min" in ov:
                    raw_th = ov.get("stale_threshold_min")
                    if raw_th is None or raw_th == "":
                        cur["stale_threshold_min"] = None
                    else:
                        try:
                            iv = int(raw_th)
                            cur["stale_threshold_min"] = None if iv <= 0 else iv
                        except (TypeError, ValueError):
                            pass
                if "sensor_profile" in ov:
                    prof_l = str(ov.get("sensor_profile") or "").strip().lower()
                    if prof_l in VALID_SENSOR_PROFILES:
                        cur["sensor_profile"] = prof_l
                    elif prof_l == "":
                        cur.pop("sensor_profile", None)
                if "muted" in ov:
                    cur["muted"] = bool(ov["muted"])
                    if cur["muted"]:
                        out["muted_entities"][e_clean] = str(
                            ov.get("mute_reason") or cur.get("mute_reason") or "Người dùng tắt giám sát"
                        ).strip()
                    else:
                        out["muted_entities"].pop(e_clean, None)
                if "mute_reason" in ov and ov["mute_reason"] is not None:
                    cur["mute_reason"] = str(ov["mute_reason"]).strip()
                    if cur.get("muted") or e_clean in out["muted_entities"]:
                        out["muted_entities"][e_clean] = cur["mute_reason"] or "Người dùng tắt giám sát"
                out["entity_overrides"][e_clean] = cur
    return out


def format_duration_vi(seconds: float) -> str:
    """Format duration cleanly in Vietnamese (e.g. '12 phút', '2 giờ 15 phút')."""
    total_sec = max(0, int(round(seconds)))
    if total_sec < 60:
        return f"{total_sec} giây"
    total_min = total_sec // 60
    if total_min < 60:
        return f"{total_min} phút"
    hours = total_min // 60
    mins = total_min % 60
    if hours < 24:
        return f"{hours} giờ {mins} phút" if mins > 0 else f"{hours} giờ"
    days = hours // 24
    rem_h = hours % 24
    return f"{days} ngày {rem_h} giờ" if rem_h > 0 else f"{days} ngày"


@dataclass
class DetectedFault:
    """A normalized fault candidate fed into IncidentManager for deduplicated lifecycle tracking."""

    fingerprint: str
    incident_type: str  # unavailable | integration_disconnected | stale_telemetry | unknown | never_had_data | nonexistent | anomaly
    group_key: str
    entity_ids: list[str]
    entity_names: list[str]
    severity: str  # critical | warning | informational
    verification_status: str  # verified | unverified | partial | integration_outage
    title: str
    summary: str
    notify_allowed: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


def _fault_family(incident_type: str) -> str:
    """Map compatible incident types to a family so group-vs-single transitions never emit false recoveries."""
    t = str(incident_type or "").strip().lower()
    if t in ("unavailable", "integration_disconnected"):
        return "offline"
    if t == "stale_telemetry":
        return "stale"
    if t in ("unknown", "never_had_data"):
        return "unknown"
    return t


class IncidentManager:
    """SQLite-backed incident lifecycle manager preventing duplicate spam, supporting grouping,
    6-hour cooldown, severity/duration escalation, HA restart continuity, and one-shot recovery notices."""

    def __init__(
        self,
        memory_engine: Any,
        notifier: Any | None = None,
        base_config: dict[str, Any] | None = None,
    ) -> None:
        self._memory = memory_engine
        self._notifier = notifier
        self._base_config = copy.deepcopy(base_config or {})
        self._config: dict[str, Any] = merge_monitoring_config(self._base_config, None)
        self._initialized = False
        self._stats: dict[str, int] = {
            "opened": 0,
            "suppressed_already_open": 0,
            "suppressed_informational": 0,
            "escalated": 0,
            "resolved": 0,
            "recovery_notifications_sent": 0,
        }

    @property
    def config(self) -> dict[str, Any]:
        return copy.deepcopy(self._config)

    def reload_base_config(self, base_config: dict[str, Any] | None) -> None:
        self._base_config = copy.deepcopy(base_config or {})
        self._config = merge_monitoring_config(self._base_config, self._config)

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitoring_incidents (
                    incident_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    incident_type TEXT NOT NULL,
                    group_key TEXT NOT NULL,
                    entity_ids_json TEXT NOT NULL,
                    entity_names_json TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    initial_severity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verification_status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    resolved_at REAL,
                    duration_sec REAL,
                    notified_count INTEGER NOT NULL DEFAULT 0,
                    last_notified_at REAL,
                    escalation_level INTEGER NOT NULL DEFAULT 0,
                    recovery_notified INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_mon_incidents_status_fp
                    ON monitoring_incidents(status, fingerprint);
                CREATE INDEX IF NOT EXISTS idx_mon_incidents_started
                    ON monitoring_incidents(started_at);
                """
            )
            await conn.commit()

        # Load persisted monitoring configuration from SQLite if present
        if hasattr(self._memory, "get_house_profile"):
            try:
                saved = await self._memory.get_house_profile(MONITORING_CONFIG_STORAGE_KEY)
                if isinstance(saved, dict):
                    self._config = merge_monitoring_config(self._base_config, saved)
            except Exception as exc:
                logger.debug("Could not load persisted monitoring_config: %s", exc)
        self._initialized = True

    async def _persist_config(self) -> None:
        if hasattr(self._memory, "save_house_profile"):
            await self._memory.save_house_profile(MONITORING_CONFIG_STORAGE_KEY, self._config)

    async def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Update global monitoring thresholds, cooldown, escalation, or domain severities."""
        await self.initialize()
        self._config = merge_monitoring_config(self._config, updates)
        await self._persist_config()
        return self.config

    async def set_entity_override(
        self,
        entity_id: str,
        *,
        muted: bool | None = None,
        mute_reason: str | None = None,
        stale_threshold_min: int | None = None,
        clear_stale_threshold: bool = False,
        severity: str | None = None,
        sensor_profile: str | None = None,
    ) -> dict[str, Any]:
        """Configure monitoring rule for a single entity (mute, custom stale threshold, severity, profile)."""
        await self.initialize()
        eid = str(entity_id or "").strip().lower()
        if not eid or "." not in eid:
            raise ValueError(f"entity_id không hợp lệ: {entity_id}")

        ov = dict(self._config.get("entity_overrides", {}).get(eid) or {})
        if muted is not None:
            ov["muted"] = bool(muted)
        if mute_reason is not None:
            ov["mute_reason"] = str(mute_reason).strip()
        if clear_stale_threshold:
            ov.pop("stale_threshold_min", None)
        elif stale_threshold_min is not None:
            ov["stale_threshold_min"] = None if int(stale_threshold_min) <= 0 else int(stale_threshold_min)
        if severity is not None:
            sev_l = str(severity).strip().lower()
            if sev_l == "":
                ov.pop("severity", None)
            elif sev_l in VALID_SEVERITIES:
                ov["severity"] = sev_l
            else:
                raise ValueError(f"Mức độ nghiêm trọng không hợp lệ: {severity}")
        if sensor_profile is not None:
            prof_l = str(sensor_profile).strip().lower()
            if prof_l == "":
                ov.pop("sensor_profile", None)
            elif prof_l in VALID_SENSOR_PROFILES:
                ov["sensor_profile"] = prof_l
            else:
                raise ValueError(f"Loại cảm biến không hợp lệ: {sensor_profile}")

        self._config = merge_monitoring_config(self._config, {"entity_overrides": {eid: ov}})
        await self._persist_config()

        # If entity was just muted, cleanly resolve any open single-entity incident for it without recovery spam
        if ov.get("muted"):
            await self.close_incidents_for_muted_entity(eid, reason=ov.get("mute_reason") or "Người dùng tắt giám sát")
        return self.config

    async def delete_entity_override(self, entity_id: str) -> dict[str, Any]:
        """Remove custom override and unmute an entity."""
        await self.initialize()
        eid = str(entity_id or "").strip().lower()
        self._config.get("entity_overrides", {}).pop(eid, None)
        self._config.get("muted_entities", {}).pop(eid, None)
        await self._persist_config()
        return self.config

    async def close_incidents_for_muted_entity(self, entity_id: str, reason: str = "Tắt giám sát") -> int:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return 0
        now = time.time()
        open_rows = await self.list_incidents(status="open", limit=200)
        closed = 0
        async with self._memory._write_lock:
            for row in open_rows:
                eids = [str(e).lower() for e in (row.get("entity_ids") or [])]
                if eids == [entity_id.lower()]:
                    dur = max(0.0, now - float(row["started_at"]))
                    await conn.execute(
                        """
                        UPDATE monitoring_incidents
                        SET status = 'resolved', resolved_at = ?, duration_sec = ?,
                            recovery_notified = 1, summary = ?
                        WHERE incident_id = ? AND status = 'open'
                        """,
                        (now, dur, f"{row['summary']} (Đã đóng: {reason})", row["incident_id"]),
                    )
                    closed += 1
            if closed > 0:
                await conn.commit()
        return closed

    async def list_incidents(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return []
        if status in ("open", "resolved"):
            order = "started_at DESC" if status == "open" else "resolved_at DESC, started_at DESC"
            sql = f"SELECT * FROM monitoring_incidents WHERE status = ? ORDER BY {order} LIMIT ?"
            params: tuple[Any, ...] = (status, max(1, limit))
        else:
            sql = "SELECT * FROM monitoring_incidents ORDER BY started_at DESC LIMIT ?"
            params = (max(1, limit),)
        async with conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        now = time.time()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = self._row_to_dict(dict(r))
            if item["status"] == "open":
                item["duration_sec"] = round(max(0.0, now - float(item["started_at"])), 1)
            item["duration_text"] = format_duration_vi(float(item.get("duration_sec") or 0.0))
            out.append(item)
        return out

    async def reconcile(
        self,
        detected_faults: list[DetectedFault],
        *,
        ha_connected: bool = True,
        stale_check_verified: bool = True,
        unchecked_telemetry_entities: set[str] | None = None,
        now_ts: float | None = None,
        send_notifications: bool = True,
    ) -> dict[str, Any]:
        """Reconcile current detected faults with persisted SQLite open incidents.

        Guarantees:
        - Opens 1 persistent incident per unique fingerprint; never duplicates on repeat scans or HA restarts.
        - Sends alert ONLY on state transition (open) or genuine escalation (severity rise or >= cooldown_sec).
        - Informational incidents (or `notify_allowed=False`) are tracked in SQLite/UI ONLY and NEVER spam notifications.
        - Closes resolved incidents cleanly and sends EXACTLY ONE recovery notification per previously-alerted fault.
        - Freezes recovery closure while `ha_connected=False`, and freezes `stale_telemetry` recovery when
          the `/api/template` stale verification failed/expired or did not check the incident's entities.
        """
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return {"opened": [], "escalated": [], "resolved": [], "suppressed": [], "notifications_sent": 0}

        now = float(now_ts) if now_ts is not None else time.time()
        cooldown_sec = float(self._config.get("default_cooldown_sec", 21600))
        esc_after_sec = float(self._config.get("escalation_after_sec", cooldown_sec))
        max_esc = int(self._config.get("max_escalations", 3))
        unchecked_eids = {str(e).lower() for e in (unchecked_telemetry_entities or set())}

        # Deduplicate incoming faults by fingerprint (keeping highest severity if collision)
        fault_by_fp: dict[str, DetectedFault] = {}
        for f in detected_faults:
            existing_f = fault_by_fp.get(f.fingerprint)
            if existing_f is None or SEVERITY_RANK.get(f.severity, 1) > SEVERITY_RANK.get(existing_f.severity, 1):
                fault_by_fp[f.fingerprint] = f

        open_incidents = await self.list_incidents(status="open", limit=500)
        open_by_fp: dict[str, dict[str, Any]] = {inc["fingerprint"]: inc for inc in open_incidents}

        opened_out: list[dict[str, Any]] = []
        escalated_out: list[dict[str, Any]] = []
        resolved_out: list[dict[str, Any]] = []
        suppressed_out: list[dict[str, Any]] = []
        notifications_sent = 0

        # Track active entity_ids per fault family so single <-> group transitions never trigger false recoveries
        active_eids_by_family: dict[str, set[str]] = {}
        grouped_eids_by_family: dict[str, set[str]] = {}
        for f in fault_by_fp.values():
            fam = _fault_family(f.incident_type)
            active_eids_by_family.setdefault(fam, set()).update(f.entity_ids)
            if len(f.entity_ids) >= 2 or f.incident_type == "integration_disconnected":
                grouped_eids_by_family.setdefault(fam, set()).update(f.entity_ids)

        # 1. Process currently active faults
        for fp, fault in fault_by_fp.items():
            existing = open_by_fp.get(fp)
            if existing is None:
                # State transition: healthy -> fault -> OPEN new incident
                inc_id = f"inc_{uuid.uuid4().hex[:10]}"
                should_notify = fault.notify_allowed and fault.severity in ("critical", "warning")
                sent = False
                if send_notifications and should_notify and self._notifier is not None:
                    sent = await self._send_incident_alert(fault, is_escalation=False, duration_sec=0.0)
                    if sent:
                        notifications_sent += 1
                elif not should_notify:
                    self._stats["suppressed_informational"] += 1

                async with self._memory._write_lock:
                    await conn.execute(
                        """
                        INSERT INTO monitoring_incidents (
                            incident_id, fingerprint, incident_type, group_key,
                            entity_ids_json, entity_names_json, severity, initial_severity,
                            status, verification_status, title, summary,
                            started_at, last_seen_at, resolved_at, duration_sec,
                            notified_count, last_notified_at, escalation_level, recovery_notified, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, NULL, 0.0, ?, ?, 0, 0, ?)
                        """,
                        (
                            inc_id,
                            fp,
                            fault.incident_type,
                            fault.group_key,
                            json.dumps(fault.entity_ids, ensure_ascii=False),
                            json.dumps(fault.entity_names, ensure_ascii=False),
                            fault.severity,
                            fault.severity,
                            fault.verification_status,
                            fault.title,
                            fault.summary,
                            now,
                            now,
                            1 if sent else 0,
                            now if sent else None,
                            json.dumps(fault.metadata, ensure_ascii=False),
                        ),
                    )
                    await conn.commit()

                # Close any superseded single-entity incidents now subsumed into this grouped incident
                fam = _fault_family(fault.incident_type)
                if len(fault.entity_ids) >= 2 or fault.incident_type == "integration_disconnected":
                    async with self._memory._write_lock:
                        for old_fp, old_inc in list(open_by_fp.items()):
                            if old_fp == fp or _fault_family(str(old_inc.get("incident_type") or "")) != fam:
                                continue
                            old_eids = set(old_inc.get("entity_ids") or [])
                            if old_eids and len(old_eids) < len(fault.entity_ids) and old_eids.issubset(set(fault.entity_ids)):
                                await conn.execute(
                                    """
                                    UPDATE monitoring_incidents
                                    SET status = 'resolved', resolved_at = ?, duration_sec = ?,
                                        recovery_notified = 1, summary = ?
                                    WHERE incident_id = ? AND status = 'open'
                                    """,
                                    (
                                        now,
                                        max(0.0, now - float(old_inc["started_at"])),
                                        f"{old_inc['summary']} (Đã gộp vào sự cố nhóm {fault.group_key})",
                                        old_inc["incident_id"],
                                    ),
                                )
                                open_by_fp.pop(old_fp, None)
                        await conn.commit()

                self._stats["opened"] += 1
                opened_out.append(
                    {
                        "incident_id": inc_id,
                        "fingerprint": fp,
                        "incident_type": fault.incident_type,
                        "severity": fault.severity,
                        "title": fault.title,
                        "summary": fault.summary,
                        "entity_ids": fault.entity_ids,
                        "notified": sent,
                    }
                )
            else:
                # Incident ALREADY OPEN -> update last_seen_at; DO NOT re-notify unless escalating!
                old_sev = str(existing["severity"])
                new_sev = fault.severity
                sev_upgraded = SEVERITY_RANK.get(new_sev, 1) > SEVERITY_RANK.get(old_sev, 1)
                last_notified = float(existing.get("last_notified_at") or 0.0)
                esc_level = int(existing.get("escalation_level") or 0)
                notified_count = int(existing.get("notified_count") or 0)
                duration_sec = max(0.0, now - float(existing["started_at"]))

                can_time_escalate = (
                    fault.notify_allowed
                    and new_sev in ("critical", "warning")
                    and esc_after_sec > 0
                    and esc_level < max_esc
                    and last_notified > 0
                    and (now - last_notified) >= max(cooldown_sec, esc_after_sec)
                )
                should_escalate = (fault.notify_allowed and sev_upgraded and new_sev in ("critical", "warning")) or can_time_escalate

                sent = False
                new_esc_level = esc_level
                new_notified_count = notified_count
                new_last_notified = existing.get("last_notified_at")

                if should_escalate:
                    if send_notifications and self._notifier is not None:
                        sent = await self._send_incident_alert(
                            fault,
                            is_escalation=True,
                            duration_sec=duration_sec,
                            severity_upgraded=sev_upgraded,
                            old_severity=old_sev,
                        )
                        if sent:
                            notifications_sent += 1
                            new_notified_count += 1
                            new_last_notified = now
                    new_esc_level = esc_level + 1
                    self._stats["escalated"] += 1
                    escalated_out.append(
                        {
                            "incident_id": existing["incident_id"],
                            "fingerprint": fp,
                            "old_severity": old_sev,
                            "severity": new_sev,
                            "escalation_level": new_esc_level,
                            "duration_sec": round(duration_sec, 1),
                            "notified": sent,
                        }
                    )
                else:
                    self._stats["suppressed_already_open"] += 1
                    suppressed_out.append(
                        {
                            "incident_id": existing["incident_id"],
                            "fingerprint": fp,
                            "reason": "incident_already_open",
                            "severity": new_sev,
                        }
                    )

                async with self._memory._write_lock:
                    await conn.execute(
                        """
                        UPDATE monitoring_incidents
                        SET entity_ids_json = ?, entity_names_json = ?, severity = ?,
                            verification_status = ?, title = ?, summary = ?,
                            last_seen_at = ?, duration_sec = ?,
                            notified_count = ?, last_notified_at = ?, escalation_level = ?,
                            metadata_json = ?
                        WHERE incident_id = ?
                        """,
                        (
                            json.dumps(fault.entity_ids, ensure_ascii=False),
                            json.dumps(fault.entity_names, ensure_ascii=False),
                            new_sev,
                            fault.verification_status,
                            fault.title,
                            fault.summary,
                            now,
                            duration_sec,
                            new_notified_count,
                            new_last_notified,
                            new_esc_level,
                            json.dumps(fault.metadata, ensure_ascii=False),
                            existing["incident_id"],
                        ),
                    )
                    await conn.commit()

        # 2. Close incidents whose faults have recovered (ONLY when HA is connected!)
        if ha_connected:
            for fp, open_inc in open_by_fp.items():
                if fp in fault_by_fp:
                    continue
                inc_type = str(open_inc.get("incident_type") or "")
                fam = _fault_family(inc_type)
                open_eids_list = [str(e) for e in (open_inc.get("entity_ids") or [])]
                open_eids = set(open_eids_list)

                # NEVER close an open `stale_telemetry` incident if the stale check failed/expired
                # or did not verify one of its entities in this cycle (prevents false recovery + re-open flapping!)
                if inc_type == "stale_telemetry":
                    if not stale_check_verified or any(e.lower() in unchecked_eids for e in open_eids_list):
                        continue

                # If this open incident's entities are completely covered by an active grouped fault in the same family,
                # close silently without firing a false recovery notice!
                fam_grouped_eids = grouped_eids_by_family.get(fam, set())
                if open_eids and open_eids.issubset(fam_grouped_eids):
                    async with self._memory._write_lock:
                        await conn.execute(
                            """
                            UPDATE monitoring_incidents
                            SET status = 'resolved', resolved_at = ?, duration_sec = ?, recovery_notified = 1
                            WHERE incident_id = ? AND status = 'open'
                            """,
                            (now, max(0.0, now - float(open_inc["started_at"])), open_inc["incident_id"]),
                        )
                        await conn.commit()
                    continue

                # Determine which entities ACTUALLY recovered (excluding any still down in the same family)
                still_active_eids = active_eids_by_family.get(fam, set())
                open_names_list = [str(n) for n in (open_inc.get("entity_names") or open_eids_list)]
                recovered_names = [
                    open_names_list[i] if i < len(open_names_list) else eid
                    for i, eid in enumerate(open_eids_list)
                    if eid not in still_active_eids
                ]

                duration_sec = max(0.0, now - float(open_inc["started_at"]))
                was_notified = int(open_inc.get("notified_count") or 0) > 0
                already_rec_notified = bool(open_inc.get("recovery_notified"))
                should_send_recovery = (
                    send_notifications
                    and was_notified
                    and not already_rec_notified
                    and (bool(recovered_names) or not open_eids_list)
                    and str(open_inc.get("severity") or "") in ("critical", "warning")
                    and self._notifier is not None
                )
                rec_sent = False
                if should_send_recovery:
                    rec_sent = await self._send_recovery_notice(
                        open_inc,
                        duration_sec,
                        recovered_names=recovered_names or None,
                    )
                    if rec_sent:
                        notifications_sent += 1
                        self._stats["recovery_notifications_sent"] += 1

                async with self._memory._write_lock:
                    await conn.execute(
                        """
                        UPDATE monitoring_incidents
                        SET status = 'resolved', resolved_at = ?, duration_sec = ?,
                            recovery_notified = CASE WHEN ? THEN 1 ELSE recovery_notified END
                        WHERE incident_id = ? AND status = 'open'
                        """,
                        (now, duration_sec, 1 if rec_sent else 0, open_inc["incident_id"]),
                    )
                    await conn.commit()

                self._stats["resolved"] += 1
                resolved_out.append(
                    {
                        "incident_id": open_inc["incident_id"],
                        "fingerprint": fp,
                        "title": open_inc["title"],
                        "entity_ids": open_inc.get("entity_ids") or [],
                        "started_at": open_inc["started_at"],
                        "resolved_at": now,
                        "duration_sec": round(duration_sec, 1),
                        "duration_text": format_duration_vi(duration_sec),
                        "recovery_notified": rec_sent,
                    }
                )

        return {
            "opened": opened_out,
            "escalated": escalated_out,
            "resolved": resolved_out,
            "suppressed": suppressed_out,
            "notifications_sent": notifications_sent,
        }

    async def _send_incident_alert(
        self,
        fault: DetectedFault,
        *,
        is_escalation: bool,
        duration_sec: float,
        severity_upgraded: bool = False,
        old_severity: str = "",
    ) -> bool:
        if self._notifier is None:
            return False
        sev_vi = {"critical": "NGHIÊM TRỌNG", "warning": "Cảnh báo", "informational": "Thông tin"}.get(
            fault.severity, fault.severity
        )
        if is_escalation:
            prefix = (
                f"⬆️ Tăng mức độ ({old_severity} → {fault.severity})"
                if severity_upgraded
                else f"⏱️ Nhắc kéo dài ({format_duration_vi(duration_sec)})"
            )
            title = f"{fault.title} — {prefix}"
            msg = f"[{sev_vi}] {fault.summary}\n• Tình trạng đã kéo dài {format_duration_vi(duration_sec)} và vẫn chưa phục hồi."
        else:
            title = fault.title
            msg = f"[{sev_vi}] {fault.summary}"

        return bool(
            await self._notifier.send(
                title=title,
                message=msg,
                scenario=f"incident_{fault.incident_type}",
                skip_ai_voice=True,
                topic_key=f"inc:{fault.fingerprint}:{'esc' if is_escalation else 'open'}",
                dedup_sec=30.0,  # Deduplication & 6h cooldown are owned authoritatively by IncidentManager!
            )
        )

    async def _send_recovery_notice(
        self,
        inc: dict[str, Any],
        duration_sec: float,
        *,
        recovered_names: list[str] | None = None,
    ) -> bool:
        if self._notifier is None:
            return False
        names = [str(n) for n in (recovered_names or inc.get("entity_names") or inc.get("entity_ids") or [])]
        target_txt = ", ".join(names[:5]) + (f" (+{len(names) - 5} thiết bị khác)" if len(names) > 5 else "")
        dur_txt = format_duration_vi(duration_sec)
        return bool(
            await self._notifier.send(
                title="✅ Thiết bị đã hoạt động trở lại",
                message=(
                    f"Dạ {target_txt} đã phục hồi và hoạt động ổn định trở lại rồi ạ.\n"
                    f"• Tổng thời gian sự cố: {dur_txt}."
                ),
                scenario="incident_recovery",
                skip_ai_voice=True,
                topic_key=f"inc_rec:{inc['incident_id']}",
                dedup_sec=60.0,
            )
        )

    def get_stats(self) -> dict[str, Any]:
        return dict(self._stats)

    @staticmethod
    def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst, default in (
            ("entity_ids_json", "entity_ids", []),
            ("entity_names_json", "entity_names", []),
            ("metadata_json", "metadata", {}),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        row["recovery_notified"] = bool(row.get("recovery_notified"))
        return row
