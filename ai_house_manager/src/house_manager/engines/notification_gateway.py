"""Single Authoritative NotificationGateway for all monitoring alerts.

Architecture invariant:
- Every monitoring alert (open, escalation, recovery) MUST pass through IncidentManager -> NotificationGateway.
- No other module (ProactiveEngine, Supervisor, Managers, ButlerUtilities) is allowed to bypass this gateway
  for monitoring alerts. ZaloNotifier itself enforces `_via_gateway=True` for monitoring scenarios.
- Hard final safety gates block `unknown`, `never_had_data`, `diagnostic`, `config`, `disabled`, `nonexistent`,
  `informational`, and un-overridden `load_dependent`/`event_driven` stale alerts from EVER reaching Zalo.
- Every dispatch decision (sent / blocked / suppressed / failed) emits a full structured audit log and
  persists to SQLite `monitoring_notification_log` with version & commit SHA provenance.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from house_manager.version import APP_VERSION, get_build_commit

logger = logging.getLogger(__name__)

# Classifications that MUST NEVER trigger a Zalo monitoring alert (defense-in-depth final gate)
FORBIDDEN_ZALO_CLASSIFICATIONS: frozenset[str] = frozenset(
    {
        "unknown",
        "never_had_data",
        "diagnostic",
        "diagnostic_or_config",
        "config",
        "disabled",
        "nonexistent",
        "muted",
        "pattern_excluded",
        "stateless_domain",
    }
)

# Sensor profiles that MUST NEVER trigger a `stale_telemetry` Zalo alert unless user explicitly set a custom threshold
EXEMPT_STALE_PROFILES: frozenset[str] = frozenset({"load_dependent", "event_driven"})


@dataclass
class MonitoringNotificationRequest:
    """Normalized request issued strictly by IncidentManager to NotificationGateway."""

    incident_id: str
    fingerprint: str
    entity_ids: list[str]
    entity_names: list[str]
    classification: str  # unavailable | integration_disconnected | stale_telemetry | recovery | unknown | ...
    severity: str  # critical | warning | informational
    sensor_profile: str  # periodic_telemetry | environment | load_dependent | event_driven | security | core_energy | integration | general
    source_module: str
    reason: str
    title: str
    message: str
    is_escalation: bool = False
    is_recovery: bool = False
    explicit_stale_override: bool = False
    topic_key: str = ""
    dedup_sec: float = 30.0
    metadata: dict[str, Any] = field(default_factory=dict)


class NotificationGateway:
    """Single gateway enforcing monitoring alert invariants, structured logging, and SQLite audit trail."""

    def __init__(self, notifier: Any | None = None, memory_engine: Any | None = None) -> None:
        self._notifier = notifier
        self._memory = memory_engine
        self._recent_decisions: deque[dict[str, Any]] = deque(maxlen=200)
        self._stats: dict[str, int] = {
            "sent": 0,
            "blocked": 0,
            "suppressed": 0,
            "failed": 0,
        }

    def attach_notifier(self, notifier: Any | None) -> None:
        self._notifier = notifier

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitoring_notification_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    decision TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    entity_ids_json TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    sensor_profile TEXT NOT NULL,
                    source_module TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    version TEXT NOT NULL,
                    commit_sha TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mon_notif_log_ts
                    ON monitoring_notification_log(ts);
                """
            )
            await conn.commit()

    def _validate_policy_gate(self, req: MonitoringNotificationRequest) -> str | None:
        """Return a block reason string if this request violates any hard monitoring alert invariant."""
        if not (req.incident_id or "").strip():
            return "missing_incident_id_bypass_blocked"

        cls_l = str(req.classification or "").strip().lower()
        sev_l = str(req.severity or "").strip().lower()
        prof_l = str(req.sensor_profile or "").strip().lower()

        if cls_l in FORBIDDEN_ZALO_CLASSIFICATIONS:
            return f"classification_forbidden_for_zalo:{cls_l}"

        if sev_l == "informational" and not req.is_recovery:
            return "severity_informational_dashboard_only"

        if cls_l == "stale_telemetry" and prof_l in EXEMPT_STALE_PROFILES and not req.explicit_stale_override:
            return f"sensor_profile_exempt_from_stale:{prof_l}"

        if req.metadata.get("excluded_from_zalo"):
            return f"excluded_by_monitoring_rule:{req.metadata.get('exclusion_reason') or 'rule'}"

        return None

    async def record_decision(
        self,
        *,
        decision: str,
        entity_ids: list[str],
        incident_id: str,
        fingerprint: str,
        classification: str,
        severity: str,
        sensor_profile: str,
        source_module: str,
        reason: str,
        ts: float | None = None,
        emit_log: bool = True,
    ) -> dict[str, Any]:
        """Log and persist every monitoring notification decision with full provenance."""
        now = float(ts) if ts is not None else time.time()
        ver = APP_VERSION
        commit = get_build_commit()
        primary_eid = entity_ids[0] if entity_ids else (fingerprint or "system")
        rec = {
            "ts": now,
            "decision": decision,
            "entity_id": primary_eid,
            "entity_ids": list(entity_ids),
            "incident_id": incident_id,
            "fingerprint": fingerprint,
            "classification": classification,
            "severity": severity,
            "sensor_profile": sensor_profile,
            "source_module": source_module,
            "reason": reason,
            "version": ver,
            "commit_sha": commit,
        }
        self._recent_decisions.append(rec)

        if emit_log:
            log_fn = logger.warning if decision in ("blocked", "failed") else logger.info
            log_fn(
                "MONITORING_NOTIFY decision=%s entity_id=%s incident_id=%s classification=%s "
                "severity=%s sensor_profile=%s source_module=%s reason=%s version=%s commit=%s",
                decision,
                primary_eid,
                incident_id,
                classification,
                severity,
                sensor_profile,
                source_module,
                reason,
                ver,
                commit,
            )

        conn = getattr(self._memory, "_conn", None)
        if conn is not None:
            try:
                async with self._memory._write_lock:
                    await conn.execute(
                        """
                        INSERT INTO monitoring_notification_log (
                            ts, decision, entity_id, entity_ids_json, incident_id, fingerprint,
                            classification, severity, sensor_profile, source_module, reason,
                            version, commit_sha
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            now,
                            decision,
                            primary_eid,
                            json.dumps(list(entity_ids), ensure_ascii=False),
                            incident_id,
                            fingerprint,
                            classification,
                            severity,
                            sensor_profile,
                            source_module,
                            reason,
                            ver,
                            commit,
                        ),
                    )
                    await conn.commit()
            except Exception as exc:
                logger.debug("Could not persist monitoring_notification_log row: %s", exc)
        return rec

    async def dispatch_monitoring(self, req: MonitoringNotificationRequest, *, now_ts: float | None = None) -> bool:
        """Validate invariants, log full metadata, and send through ZaloNotifier as the sole monitoring gateway."""
        block_reason = self._validate_policy_gate(req)
        if block_reason is not None:
            self._stats["blocked"] += 1
            await self.record_decision(
                decision="blocked",
                entity_ids=req.entity_ids,
                incident_id=req.incident_id or "none",
                fingerprint=req.fingerprint,
                classification=req.classification,
                severity=req.severity,
                sensor_profile=req.sensor_profile,
                source_module=req.source_module,
                reason=block_reason,
                ts=now_ts,
                emit_log=True,
            )
            return False

        if self._notifier is None:
            self._stats["suppressed"] += 1
            await self.record_decision(
                decision="suppressed",
                entity_ids=req.entity_ids,
                incident_id=req.incident_id,
                fingerprint=req.fingerprint,
                classification=req.classification,
                severity=req.severity,
                sensor_profile=req.sensor_profile,
                source_module=req.source_module,
                reason="notifier_not_attached",
                ts=now_ts,
                emit_log=True,
            )
            return False

        scenario = (
            "incident_recovery"
            if req.is_recovery
            else f"incident_{str(req.classification or 'alert').strip().lower()}"
        )
        topic = req.topic_key or (
            f"inc_rec:{req.incident_id}"
            if req.is_recovery
            else f"inc:{req.fingerprint}:{'esc' if req.is_escalation else 'open'}"
        )

        sent = bool(
            await self._notifier.send(
                title=req.title,
                message=req.message,
                scenario=scenario,
                skip_ai_voice=True,
                topic_key=topic,
                dedup_sec=req.dedup_sec,
                _via_gateway=True,
            )
        )
        if sent:
            self._stats["sent"] += 1
            await self.record_decision(
                decision="sent",
                entity_ids=req.entity_ids,
                incident_id=req.incident_id,
                fingerprint=req.fingerprint,
                classification=req.classification,
                severity=req.severity,
                sensor_profile=req.sensor_profile,
                source_module=req.source_module,
                reason=req.reason,
                ts=now_ts,
                emit_log=True,
            )
        else:
            self._stats["failed"] += 1
            await self.record_decision(
                decision="failed",
                entity_ids=req.entity_ids,
                incident_id=req.incident_id,
                fingerprint=req.fingerprint,
                classification=req.classification,
                severity=req.severity,
                sensor_profile=req.sensor_profile,
                source_module=req.source_module,
                reason=f"notifier_returned_false ({req.reason})",
                ts=now_ts,
                emit_log=True,
            )
        return sent

    async def list_recent_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = getattr(self._memory, "_conn", None)
        if conn is not None:
            try:
                async with conn.execute(
                    "SELECT * FROM monitoring_notification_log ORDER BY ts DESC, id DESC LIMIT ?",
                    (max(1, limit),),
                ) as cur:
                    rows = await cur.fetchall()
                out: list[dict[str, Any]] = []
                for r in rows:
                    d = dict(r)
                    try:
                        d["entity_ids"] = json.loads(d.get("entity_ids_json") or "[]")
                    except (TypeError, ValueError):
                        d["entity_ids"] = [d.get("entity_id")] if d.get("entity_id") else []
                    out.append(d)
                return out
            except Exception:
                pass
        return list(reversed(list(self._recent_decisions)))[:limit]

    def get_stats(self) -> dict[str, int]:
        return dict(self._stats)
