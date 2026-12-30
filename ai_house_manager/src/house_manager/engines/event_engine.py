"""Event Engine: deduplication, noise filtering, grouping, and severity classification."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


@dataclass
class NormalizedEvent:
    """Normalized Home Assistant state_changed event."""

    timestamp: float
    entity_id: str
    domain: str
    old_state: str | None
    new_state: str | None
    friendly_name: str
    severity: str  # critical | important | normal | noise
    category: str  # energy | security | environment | home | system
    changed_attributes: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "timestamp": self.timestamp,
            "entity_id": self.entity_id,
            "domain": self.domain,
            "old_state": self.old_state,
            "new_state": self.new_state,
            "friendly_name": self.friendly_name,
            "severity": self.severity,
            "category": self.category,
            "changed_attributes": self.changed_attributes,
        }
        if self.context:
            out["context"] = dict(self.context)
        return out


BatchCallback = Callable[[list[NormalizedEvent]], Awaitable[None]]


class EventEngine:
    """Processes raw HA events, suppresses noise/duplicates, and batches important events."""

    def __init__(
        self,
        dedup_window_sec: float = 5.0,
        batch_window_sec: float = 4.0,
        max_recent_events: int = 200,
        important_domains: list[str] | None = None,
        ignored_attributes: list[str] | None = None,
        battery_soc_entity: str | None = None,
        max_pending_batch: int = 200,
    ) -> None:
        self._dedup_window_sec = dedup_window_sec
        self._batch_window_sec = batch_window_sec
        self._max_pending_batch = max(10, int(max_pending_batch))
        self._battery_soc_entity = (battery_soc_entity or "").strip().lower()
        self._important_domains = set(
            important_domains
            or ["binary_sensor", "lock", "alarm_control_panel", "climate", "cover", "person", "camera"]
        )
        self._ignored_attributes = set(
            ignored_attributes or ["last_seen", "linkquality", "update_available"]
        )

        self._recent_events: deque[NormalizedEvent] = deque(maxlen=max_recent_events)
        self._last_seen_fingerprints: dict[tuple[str, str | None], float] = {}
        self._last_wakeup_by_entity: dict[str, float] = {}
        self._entity_wakeup_cooldown_sec: float = 180.0
        # Phase 1.4: bounded cache of recent HA automation/script context IDs for causal attribution
        self._recent_automation_context_ids: dict[str, float] = {}
        self._pending_batch: list[NormalizedEvent] = []
        self._batch_task: asyncio.Task[None] | None = None
        self._batch_callbacks: list[BatchCallback] = []
        self._state_listeners: list[Callable[[str, dict[str, Any]], Awaitable[None]]] = []
        self._custom_event_handlers: dict[str, list[Callable[[dict[str, Any]], Awaitable[None]]]] = {}
        self._entity_filter_checker: Callable[[str, dict[str, Any]], bool] | None = None
        self._raw_state_recorder: Callable[[str, dict[str, Any]], None] | None = None

        self.stats = {
            "received": 0,
            "deduplicated": 0,
            "noise_dropped": 0,
            "filtered_out": 0,
            "important_queued": 0,
            "batches_dispatched": 0,
            "batch_overflow_dropped": 0,
        }

    def set_entity_filter(
        self,
        checker: Callable[[str, dict[str, Any]], bool] | None,
        raw_recorder: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        """Attach entity filter predicate to drop excluded HA entities before state/event processing."""
        self._entity_filter_checker = checker
        self._raw_state_recorder = raw_recorder

    def on_batch(self, callback: BatchCallback) -> None:
        self._batch_callbacks.append(callback)

    def on_state_update(self, callback: Callable[[str, dict[str, Any]], Awaitable[None]]) -> None:
        self._state_listeners.append(callback)

    def set_battery_soc_entity(self, entity_id: str | None) -> None:
        self._battery_soc_entity = (entity_id or "").strip().lower()

    def _is_battery_soc_entity(self, eid_lower: str, domain: str) -> bool:
        if self._battery_soc_entity and eid_lower == self._battery_soc_entity:
            return True
        if eid_lower in ("sensor.inverter_battery", "sensor.inverter_battery_soc"):
            return True
        return domain == "sensor" and "battery_soc" in eid_lower

    def stop(self) -> None:
        if self._batch_task and not self._batch_task.done():
            self._batch_task.cancel()
        self._batch_task = None
        self._pending_batch.clear()

    def _prune_caches(self, now: float) -> None:
        if len(self._last_seen_fingerprints) > 500:
            cutoff = now - max(self._dedup_window_sec * 4, 60.0)
            self._last_seen_fingerprints = {
                k: ts for k, ts in self._last_seen_fingerprints.items() if ts >= cutoff
            }
        if len(self._last_wakeup_by_entity) > 500:
            cutoff = now - max(self._entity_wakeup_cooldown_sec * 2, 300.0)
            self._last_wakeup_by_entity = {
                k: ts for k, ts in self._last_wakeup_by_entity.items() if ts >= cutoff
            }
        if len(self._recent_automation_context_ids) > 500:
            cutoff = now - 600.0
            self._recent_automation_context_ids = {
                k: ts for k, ts in self._recent_automation_context_ids.items() if ts >= cutoff
            }

    def record_automation_context_id(self, ctx_id: str | None, *, ts: float | None = None) -> None:
        cid = str(ctx_id or "").strip()
        if not cid:
            return
        now = float(ts) if ts is not None else time.time()
        self._recent_automation_context_ids[cid] = now
        self._prune_caches(now)

    def get_recent_automation_context_ids(self, max_age_sec: float = 300.0) -> set[str]:
        cutoff = time.time() - max(1.0, float(max_age_sec))
        return {cid for cid, ts in self._recent_automation_context_ids.items() if ts >= cutoff}

    def is_recent_automation_context(self, ctx_id: str | None, max_age_sec: float = 300.0) -> bool:
        cid = str(ctx_id or "").strip()
        if not cid:
            return False
        ts = self._recent_automation_context_ids.get(cid)
        return ts is not None and (time.time() - ts) <= max(1.0, float(max_age_sec))

    @staticmethod
    def _extract_event_context(ha_event: dict[str, Any], new_state_obj: dict[str, Any] | None) -> dict[str, Any]:
        raw_ctx: dict[str, Any] = {}
        ev_ctx = ha_event.get("context")
        if isinstance(ev_ctx, dict):
            raw_ctx.update(ev_ctx)
        if isinstance(new_state_obj, dict) and isinstance(new_state_obj.get("context"), dict):
            for k, v in new_state_obj["context"].items():
                if v is not None and str(v).strip() != "":
                    raw_ctx[k] = v
                elif k not in raw_ctx:
                    raw_ctx[k] = v
        return raw_ctx

    def get_recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._recent_events)[-limit:]
        return [e.to_dict() for e in reversed(items)]

    def register_event_handler(
        self,
        event_type: str,
        callback: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Register an async handler for non-state_changed HA WebSocket events."""
        key = str(event_type or "").strip()
        if not key:
            return
        self._custom_event_handlers.setdefault(key, []).append(callback)

    async def process_raw_event(self, ha_event: dict[str, Any]) -> NormalizedEvent | None:
        """Process a raw HA WebSocket event payload."""
        self.stats["received"] += 1
        ev_type = ha_event.get("event_type")
        if ev_type in self._custom_event_handlers:
            for cb in self._custom_event_handlers[ev_type]:
                try:
                    await cb(ha_event)
                except Exception:
                    logger.exception("Error in custom event handler for %s", ev_type)
            return None
        if ev_type in ("automation_triggered", "script_started"):
            ev_ctx = ha_event.get("context")
            if isinstance(ev_ctx, dict):
                self.record_automation_context_id(ev_ctx.get("id"))
            return None
        if ev_type != "state_changed":
            return None

        data = ha_event.get("data") or {}
        entity_id = data.get("entity_id")
        new_state_obj = data.get("new_state")
        old_state_obj = data.get("old_state")

        if not entity_id or not isinstance(new_state_obj, dict):
            return None

        merged_ctx = self._extract_event_context(ha_event, new_state_obj)
        if entity_id.startswith(("automation.", "script.")):
            self.record_automation_context_id(merged_ctx.get("id"))

        # Drop entities excluded by user EntityFilter immediately (saves CPU, WebSocket churn & LLM tokens)
        if self._entity_filter_checker is not None and not self._entity_filter_checker(entity_id, new_state_obj):
            if self._raw_state_recorder is not None:
                self._raw_state_recorder(entity_id, new_state_obj)
            self.stats["filtered_out"] += 1
            return None

        state_for_listener = new_state_obj
        if merged_ctx and merged_ctx != new_state_obj.get("context"):
            state_for_listener = dict(new_state_obj)
            state_for_listener["context"] = dict(merged_ctx)

        # Always update Context Engine with the latest raw state (preserving HA context provenance)
        for listener in self._state_listeners:
            await listener(entity_id, state_for_listener)

        new_val = new_state_obj.get("state")
        old_val = old_state_obj.get("state") if isinstance(old_state_obj, dict) else None
        attrs_new = new_state_obj.get("attributes") or {}
        attrs_old = (old_state_obj.get("attributes") or {}) if isinstance(old_state_obj, dict) else {}

        # Compute meaningful attribute diffs
        changed_attrs = {
            k: v
            for k, v in attrs_new.items()
            if k not in self._ignored_attributes and attrs_old.get(k) != v
        }

        # Drop pure noise (same state and only ignored attributes changed)
        if new_val == old_val and not changed_attrs:
            self.stats["noise_dropped"] += 1
            return None

        # Drop all unavailable/unknown transitions as noise — Device Status Monitoring is removed;
        # real security/safety events use explicit states (unlocked, jammed, on, fault code, low SOC).
        if (
            new_val in ("unavailable", "unknown", None)
            or old_val in ("unavailable", "unknown", None)
        ):
            self.stats["noise_dropped"] += 1
            return None

        now = time.time()
        self._prune_caches(now)
        fingerprint = (entity_id, str(new_val))
        last_ts = self._last_seen_fingerprints.get(fingerprint)
        if last_ts is not None and (now - last_ts) < self._dedup_window_sec and new_val == old_val:
            self.stats["deduplicated"] += 1
            return None
        self._last_seen_fingerprints[fingerprint] = now

        domain = entity_id.split(".", 1)[0]
        friendly_name = str(attrs_new.get("friendly_name") or entity_id)
        category = self._classify_category(entity_id, domain, attrs_new)
        severity = self._classify_severity(entity_id, domain, old_val, new_val, attrs_new, category)

        event = NormalizedEvent(
            timestamp=now,
            entity_id=entity_id,
            domain=domain,
            old_state=old_val,
            new_state=new_val,
            friendly_name=friendly_name,
            severity=severity,
            category=category,
            changed_attributes=changed_attrs if new_val == old_val else {},
            context=merged_ctx,
        )

        if severity != "noise":
            self._recent_events.append(event)
        elif domain == "climate" and any(k in changed_attrs for k in ("temperature", "hvac_mode")):
            event.severity = "normal"
            self._recent_events.append(event)
        elif domain == "fan" and "percentage" in changed_attrs:
            event.severity = "normal"
            self._recent_events.append(event)

        if severity == "critical":
            self.stats["important_queued"] += 1
            await self._enqueue_for_batch(event)
        elif severity == "important":
            # Prevent flapping entities (e.g. phone GPS/Wi-Fi tracker) from spamming LLM wakeups
            last_wake = self._last_wakeup_by_entity.get(entity_id, 0.0)
            if (now - last_wake) >= self._entity_wakeup_cooldown_sec:
                self._last_wakeup_by_entity[entity_id] = now
                self.stats["important_queued"] += 1
                await self._enqueue_for_batch(event)
            else:
                self.stats["deduplicated"] += 1

        return event

    def _classify_category(self, entity_id: str, domain: str, attrs: dict[str, Any]) -> str:
        eid = entity_id.lower()
        dc = str(attrs.get("device_class") or "").lower()
        # Room presence sensors, fridge door, and person trackers belong to home comfort
        if domain == "person" or eid.startswith("binary_sensor.cd_") or "tu_lanh" in eid or "fridge" in eid:
            return "home"
        if any(k in eid for k in ("inverter", "pv", "battery", "soc", "grid", "solar", "power", "energy")):
            return "energy"
        if domain in ("camera", "lock", "alarm_control_panel") or any(
            k in eid
            for k in (
                "frigate",
                "cua_",
                "door",
                "tamper",
                "camera_server",
                "_person_occupancy",
                "_all_occupancy",
                "_car_occupancy",
                "_motorcycle_occupancy",
            )
        ):
            return "security"
        if domain == "weather" or dc in ("temperature", "humidity", "moisture", "illuminance") or any(
            k in eid for k in ("mua", "rain", "flood", "river", "nuocnong", "bom", "temp", "humidity")
        ):
            return "environment"
        if domain in ("light", "fan", "climate", "cover", "switch", "media_player"):
            return "home"
        return "system"

    def _classify_severity(
        self,
        entity_id: str,
        domain: str,
        old_val: str | None,
        new_val: str | None,
        attrs: dict[str, Any],
        category: str,
    ) -> str:
        if new_val == old_val:
            return "noise"

        eid = entity_id.lower()

        # Diagnostic availability flags, static number settings, or brief fridge door opens should never wake AI
        if (
            eid.endswith("_data_available")
            or "tu_lanh" in eid
            or "fridge" in eid
            or domain in ("number", "input_number", "select", "update")
        ):
            return "normal"

        # Critical triggers (exact matches to prevent false positives)
        if "offgrid_load_shed" in eid and new_val == "on":
            return "critical"
        if "camera_server" in eid and not any(
            k in eid for k in ("occupancy", "motion", "person", "car", "motorcycle", "dog", "cat", "detected")
        ) and new_val == "off":
            return "critical"
        if domain == "lock" and new_val in ("unlocked", "jammed"):
            return "critical"
        if self._is_battery_soc_entity(eid, domain):
            try:
                if new_val is not None and float(new_val) <= 20.0:
                    return "critical"
            except ValueError:
                pass

        # Frigate non-person camera sub-sensors and camera.* idle/recording flips must never wake AI directly
        if domain == "camera" or any(
            k in eid
            for k in (
                "_all_occupancy",
                "_car_occupancy",
                "_motorcycle_occupancy",
                "_dog_occupancy",
                "_cat_occupancy",
                "_motion",
            )
        ):
            return "normal"

        # Important triggers that may warrant AI evaluation
        if domain in self._important_domains:
            # Only wake security/home when binary_sensor turns ON (or door opens), not every 'off' reset
            if domain == "binary_sensor" and new_val == "off" and category == "security":
                return "normal"
            return "important"
        if category == "security" and new_val in ("on", "open", "detected", "person"):
            return "important"
        if category == "energy" and domain == "sensor" and new_val not in ("unavailable", "unknown"):
            try:
                if old_val is not None and new_val is not None:
                    diff = abs(float(new_val) - float(old_val))
                    if diff >= 300 or (self._is_battery_soc_entity(eid, domain) and diff >= 3):
                        return "important"
            except ValueError:
                pass

        return "normal"

    async def _enqueue_for_batch(self, event: NormalizedEvent) -> None:
        if len(self._pending_batch) >= self._max_pending_batch:
            if event.severity == "critical":
                # Preserve critical event by evicting the oldest non-critical item
                evict_idx = next(
                    (i for i, e in enumerate(self._pending_batch) if e.severity != "critical"),
                    0,
                )
                self._pending_batch.pop(evict_idx)
                self.stats["batch_overflow_dropped"] += 1
                self._pending_batch.append(event)
            else:
                self.stats["batch_overflow_dropped"] += 1
                return
        else:
            self._pending_batch.append(event)
        if event.severity == "critical":
            # Flush immediately for critical events
            if self._batch_task and not self._batch_task.done():
                self._batch_task.cancel()
            await self._flush_batch()
            return

        if self._batch_task is None or self._batch_task.done():
            self._batch_task = asyncio.create_task(self._delayed_flush())

    async def _delayed_flush(self) -> None:
        try:
            await asyncio.sleep(self._batch_window_sec)
            await self._flush_batch()
        except asyncio.CancelledError:
            pass

    async def _flush_batch(self) -> None:
        if not self._pending_batch:
            return
        batch = list(self._pending_batch)
        self._pending_batch.clear()
        self.stats["batches_dispatched"] += 1
        for cb in self._batch_callbacks:
            try:
                await cb(batch)
            except Exception:
                logger.exception("Error in EventEngine batch callback")
