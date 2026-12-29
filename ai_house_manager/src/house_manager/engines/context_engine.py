"""Context Engine: maintains live, structured state of the entire house."""

from __future__ import annotations

import copy
import datetime
import time
from collections import deque
from typing import Any

from house_manager.engines.entity_filter import EntityFilter
from house_manager.engines.home_state_model import HomeStateModel, _safe_float, _to_watts


class ContextEngine:
    """Builds and updates the unified house context from Home Assistant states."""

    def __init__(
        self,
        house_profile: dict[str, Any] | None = None,
        entity_filter_config: dict[str, Any] | None = None,
        referenced_entities: set[str] | None = None,
    ) -> None:
        self._all_states: dict[str, dict[str, Any]] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._entity_filter = EntityFilter(
            config=entity_filter_config,
            referenced_entities=referenced_entities,
        )
        self._last_full_sync: float = 0.0
        self._recent_actions: list[dict[str, Any]] = []
        self._house_profile: dict[str, Any] = house_profile or {}
        self._snapshot_cache: dict[str, Any] | None = None
        self._snapshot_cache_ts: float = 0.0
        self._soc_history: deque[tuple[float, float]] = deque(maxlen=120)
        self._battery_power_history: deque[tuple[float, float]] = deque(maxlen=120)

    def _invalidate_snapshot_cache(self) -> None:
        self._snapshot_cache = None
        self._snapshot_cache_ts = 0.0

    @property
    def entity_count(self) -> int:
        return len(self._states)

    @property
    def total_ha_entity_count(self) -> int:
        return len(self._all_states)

    @property
    def entity_filter(self) -> EntityFilter:
        return self._entity_filter

    def should_track_entity(self, entity_id: str, state_obj: dict[str, Any] | None = None) -> bool:
        return self._entity_filter.should_track(entity_id, state_obj)

    def record_raw_state_only(self, entity_id: str, state_obj: dict[str, Any]) -> None:
        """Keep lightweight HA catalog updated for filtered-out entities without touching tracked states or snapshot cache."""
        if entity_id and isinstance(state_obj, dict):
            self._all_states[entity_id] = state_obj

    def configure_entity_filter(
        self,
        filter_config: dict[str, Any] | None = None,
        *,
        referenced_entities: set[str] | None = None,
    ) -> dict[str, Any]:
        """Update entity filter rules and immediately recompute tracked states from the raw HA catalog."""
        self._entity_filter.update(config=filter_config, referenced_entities=referenced_entities)
        self._reapply_entity_filter()
        return self.get_entity_filter_stats()

    def _reapply_entity_filter(self) -> None:
        new_tracked: dict[str, dict[str, Any]] = {}
        for eid, item in self._all_states.items():
            if self._entity_filter.should_track(eid, item):
                new_tracked[eid] = item
        self._states = new_tracked
        self._invalidate_snapshot_cache()

    def get_all_raw_states(self) -> dict[str, dict[str, Any]]:
        """Return unfiltered HA states catalog (used by Setup Auto-Discovery & Entity Filter UI)."""
        return dict(self._all_states)

    def get_entity_filter_stats(self) -> dict[str, Any]:
        total = len(self._all_states)
        tracked = len(self._states)
        excluded = max(0, total - tracked)
        saved_pct = int(round((excluded / total) * 100.0)) if total else 0
        return {
            "active": self._entity_filter.is_active(),
            "mode": self._entity_filter.config["mode"],
            "total_ha_entities": total,
            "tracked_count": tracked,
            "excluded_count": excluded,
            "referenced_count": sum(1 for eid in self._all_states if self._entity_filter.is_referenced(eid)),
            "saved_pct": saved_pct,
        }

    def get_entity_filter_overview(
        self,
        *,
        query: str = "",
        domain: str = "",
        status: str = "all",
        limit: int = 150,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Build full filter overview with domain breakdown, preview savings, and paginated entity rows."""
        q_l = str(query or "").strip().lower()
        dom_l = str(domain or "").strip().lower()
        st_l = str(status or "all").strip().lower()

        domain_counts: dict[str, dict[str, int]] = {}
        matched: list[dict[str, Any]] = []

        for eid, obj in sorted(self._all_states.items()):
            dom = eid.split(".", 1)[0].lower() if "." in eid else "unknown"
            attrs = obj.get("attributes") or {}
            name = str(attrs.get("friendly_name") or eid)
            cat = str(attrs.get("entity_category") or "").strip().lower()
            tracked, reason = self._entity_filter.evaluate(eid, obj)
            is_ref = self._entity_filter.is_referenced(eid)

            dc = domain_counts.setdefault(dom, {"domain": dom, "total": 0, "tracked": 0, "excluded": 0})
            dc["total"] += 1
            if tracked:
                dc["tracked"] += 1
            else:
                dc["excluded"] += 1

            if dom_l and dom != dom_l:
                continue
            if st_l == "tracked" and not tracked:
                continue
            if st_l == "excluded" and tracked:
                continue
            if st_l == "referenced" and not is_ref:
                continue
            if q_l and q_l not in eid.lower() and q_l not in name.lower():
                continue

            matched.append(
                {
                    "entity_id": eid,
                    "name": name,
                    "domain": dom,
                    "state": str(obj.get("state") or ""),
                    "entity_category": cat,
                    "tracked": tracked,
                    "referenced": is_ref,
                    "reason": reason,
                }
            )

        # Surface removable tracked entities first, then referenced tracked entities, then excluded entities
        matched.sort(key=lambda x: (not x["tracked"], x["referenced"], x["entity_id"]))
        domains_sorted = sorted(domain_counts.values(), key=lambda x: (-x["total"], x["domain"]))
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(int(limit), 500))
        page = matched[safe_offset : safe_offset + safe_limit]

        return {
            "config": self._entity_filter.config,
            "stats": self.get_entity_filter_stats(),
            "preview_profile_only": self._entity_filter.preview_profile_only_stats(self._all_states),
            "domains": domains_sorted,
            "matched_total": len(matched),
            "offset": safe_offset,
            "limit": safe_limit,
            "entities": page,
        }

    @property
    def last_full_sync(self) -> float:
        return self._last_full_sync

    def _energy_key_entity_id(self, key: str) -> str:
        return str(
            ((self._house_profile.get("house") or {}).get("energy_system") or {})
            .get("key_entities", {})
            .get(key)
            or ""
        ).strip()

    def _battery_soc_entity_id(self) -> str:
        return self._energy_key_entity_id("battery_soc")

    def _battery_power_entity_id(self) -> str:
        return self._energy_key_entity_id("battery_power")

    def _record_soc_sample(self, soc_val: float | None, now_ts: float) -> None:
        if soc_val is None or not (0.0 <= soc_val <= 100.0):
            return
        if self._soc_history:
            last_ts, last_val = self._soc_history[-1]
            # Sample at most once per 60s when unchanged, or immediately when SOC changes after >= 15s
            if (now_ts - last_ts) < 15.0:
                return
            if abs(soc_val - last_val) < 0.05 and (now_ts - last_ts) < 300.0:
                return
        self._soc_history.append((now_ts, soc_val))

    def _record_battery_power_sample(self, state_obj: dict[str, Any], now_ts: float) -> None:
        raw_val = _safe_float(state_obj.get("state"))
        unit = (state_obj.get("attributes") or {}).get("unit_of_measurement")
        watts = _to_watts(raw_val, str(unit) if unit is not None else None)
        if watts is None:
            return
        if self._battery_power_history:
            last_ts, last_w = self._battery_power_history[-1]
            if (now_ts - last_ts) < 15.0:
                return
            if abs(watts - last_w) < 25.0 and (now_ts - last_ts) < 60.0:
                return
        self._battery_power_history.append((now_ts, watts))

    def load_all_states(self, states: list[dict[str, Any]]) -> None:
        """Replace internal state cache from HA /api/states (applying EntityFilter into active _states)."""
        now_ts = time.time()
        raw_map: dict[str, dict[str, Any]] = {}
        tracked_map: dict[str, dict[str, Any]] = {}
        for item in states:
            eid = item.get("entity_id")
            if eid:
                raw_map[eid] = item
                if self._entity_filter.should_track(eid, item):
                    tracked_map[eid] = item
        self._all_states = raw_map
        self._states = tracked_map
        self._last_full_sync = now_ts
        soc_eid = self._battery_soc_entity_id()
        if soc_eid and soc_eid in tracked_map:
            self._record_soc_sample(_safe_float(tracked_map[soc_eid].get("state")), now_ts)
        bp_eid = self._battery_power_entity_id()
        if bp_eid and bp_eid in tracked_map:
            self._record_battery_power_sample(tracked_map[bp_eid], now_ts)
        self._invalidate_snapshot_cache()

    async def update_state(self, entity_id: str, state_obj: dict[str, Any]) -> None:
        """Update a single entity state from WebSocket state_changed (drops excluded entities from active cache)."""
        self._all_states[entity_id] = state_obj
        if not self._entity_filter.should_track(entity_id, state_obj):
            if entity_id in self._states:
                self._states.pop(entity_id, None)
                self._invalidate_snapshot_cache()
            return
        now_ts = time.time()
        self._states[entity_id] = state_obj
        if self._last_full_sync > 0:
            self._last_full_sync = max(self._last_full_sync, now_ts)
        soc_eid = self._battery_soc_entity_id()
        if soc_eid and entity_id == soc_eid:
            self._record_soc_sample(_safe_float(state_obj.get("state")), now_ts)
        bp_eid = self._battery_power_entity_id()
        if bp_eid and entity_id == bp_eid:
            self._record_battery_power_sample(state_obj, now_ts)
        self._invalidate_snapshot_cache()

    def get_soc_history(self) -> list[tuple[float, float]]:
        return list(self._soc_history)

    def get_battery_power_history(self) -> list[tuple[float, float]]:
        return list(self._battery_power_history)

    def build_home_state(
        self,
        *,
        room_guests: dict[str, bool] | None = None,
        ha_connected: bool = True,
        energy_limits: dict[str, Any] | None = None,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
        last_sync_ts_override: float | None = None,
    ) -> dict[str, Any]:
        """Compute deterministic full-house state facts in Python via HomeStateModel."""
        eff_sync_ts = (
            float(last_sync_ts_override)
            if last_sync_ts_override is not None
            else self._last_full_sync
        )
        return HomeStateModel.build(
            self._states,
            self._house_profile,
            room_guests=room_guests,
            soc_history=list(self._soc_history),
            battery_power_history=list(self._battery_power_history),
            ha_connected=ha_connected,
            last_sync_ts=eff_sync_ts,
            energy_limits=energy_limits,
            now_dt=now_dt,
            now_ts=now_ts,
        )

    def get_state(self, entity_id: str) -> dict[str, Any] | None:
        return self._states.get(entity_id)

    def get_all_states(self) -> dict[str, dict[str, Any]]:
        return dict(self._states)

    def record_action(self, action_record: dict[str, Any]) -> None:
        self._recent_actions.append(action_record)
        if len(self._recent_actions) > 50:
            self._recent_actions = self._recent_actions[-50:]
        self._invalidate_snapshot_cache()

    def _compact_entity(self, eid: str, obj: dict[str, Any]) -> dict[str, Any]:
        attrs = obj.get("attributes") or {}
        return {
            "entity_id": eid,
            "state": obj.get("state"),
            "name": attrs.get("friendly_name", eid),
            "unit": attrs.get("unit_of_measurement"),
            "device_class": attrs.get("device_class"),
            "last_changed": obj.get("last_changed"),
        }

    def update_house_profile(self, house_profile: dict[str, Any]) -> None:
        self._house_profile = house_profile or {}
        self._invalidate_snapshot_cache()

    @staticmethod
    def detect_season(month: int, region: str = "tropical_central") -> dict[str, str]:
        """Classify climate season by month and region for AC & fan comfort tuning."""
        reg = (region or "tropical_central").lower()
        if reg == "tropical_south":
            if 5 <= month <= 11:
                info = {
                    "code": "rainy_humid",
                    "name": "Mùa mưa (Miền Nam)",
                    "guidance": "Độ ẩm cao, mưa rào chiều tối; cân nhắc chế độ dry khi ẩm >= 80% và điều chỉnh quạt linh hoạt.",
                }
            else:
                info = {
                    "code": "summer_hot",
                    "name": "Mùa khô nắng nóng (Miền Nam)",
                    "guidance": "Trời nắng nóng, ưu tiên chủ động hạ setpoint điều hòa và TĂNG tốc độ quạt khi nhiệt độ tăng.",
                }
        elif reg == "temperate_north":
            if 5 <= month <= 9:
                info = {
                    "code": "summer_hot",
                    "name": "Mùa hè nóng ẩm (Miền Bắc)",
                    "guidance": "Nắng nóng cao, ưu tiên hạ setpoint điều hòa và TĂNG tốc độ quạt khi phòng nóng.",
                }
            elif 2 <= month <= 4:
                info = {
                    "code": "rainy_humid",
                    "name": "Mùa xuân nồm ẩm (Miền Bắc)",
                    "guidance": "Độ ẩm rất cao dễ nồm, ưu tiên chế độ dry khi ẩm >= 80%.",
                }
            else:
                info = {
                    "code": "cool_winter",
                    "name": "Mùa thu/đông mát-lạnh (Miền Bắc)",
                    "guidance": "Thời tiết mát/lạnh, giữ quạt êm và setpoint điều hòa cao hơn.",
                }
        else:
            # Default: tropical_central (Miền Trung)
            if 4 <= month <= 8:
                info = {
                    "code": "summer_hot",
                    "name": "Mùa nóng (Hè)",
                    "guidance": "Trời nắng nóng cao, ưu tiên chủ động hạ setpoint điều hòa và TĂNG tốc độ quạt khi nhiệt độ phòng/ngoài trời tăng.",
                }
            elif 9 <= month <= 11:
                info = {
                    "code": "rainy_humid",
                    "name": "Mùa mưa ẩm (Thu)",
                    "guidance": "Độ ẩm cao dễ nồm/bí, cân nhắc chế độ dry khi ẩm >= 80% và điều chỉnh tốc độ quạt linh hoạt tăng khi oi, giảm khi mưa mát.",
                }
            else:
                info = {
                    "code": "cool_winter",
                    "name": "Mùa mát/lạnh (Đông-Xuân)",
                    "guidance": "Ban đêm và sáng sớm mát/lạnh nên giữ quạt êm và setpoint điều hòa cao hơn; vẫn chủ động TĂNG quạt/hạ setpoint nếu trưa nắng ấm > 27°C.",
                }
        info["region"] = reg
        return info

    @classmethod
    def detect_danang_season(cls, month: int) -> dict[str, str]:
        """Backwards-compatible alias for central Vietnam climate season detection."""
        return cls.detect_season(month, region="tropical_central")

    def build_snapshot(self) -> dict[str, Any]:
        """Build a structured, token-efficient snapshot of the house for AI & APIs (1s read cache)."""
        now_ts = time.time()
        if self._snapshot_cache is not None and (now_ts - self._snapshot_cache_ts) < 1.0:
            return copy.deepcopy(self._snapshot_cache)

        presence: list[dict[str, Any]] = []
        active_devices: list[dict[str, Any]] = []
        lights: list[dict[str, Any]] = []
        fans: list[dict[str, Any]] = []
        climates: list[dict[str, Any]] = []
        covers: list[dict[str, Any]] = []
        energy: list[dict[str, Any]] = []
        security: list[dict[str, Any]] = []
        environment: list[dict[str, Any]] = []

        for eid, obj in sorted(self._states.items()):
            domain = eid.split(".", 1)[0]
            state = str(obj.get("state", ""))
            attrs = obj.get("attributes") or {}
            dc = str(attrs.get("device_class") or "").lower()
            eid_l = eid.lower()
            compact = self._compact_entity(eid, obj)

            if domain == "person" or "fp1" in eid_l or dc in ("occupancy", "presence"):
                if domain == "person":
                    house_cfg = self._house_profile.get("house") or {}
                    members_map = house_cfg.get("members") or {}
                    mprof = (house_cfg.get("member_profiles") or {}).get(eid)
                    member_label = str(members_map.get(eid) or "").strip()
                    if member_label:
                        compact["name"] = member_label
                    if isinstance(mprof, dict):
                        prof_name = str(mprof.get("name") or "").strip()
                        # Preserve richer display label from house.members (e.g. "Mẹ Thuận") over bare name ("Thuận")
                        if not member_label and prof_name:
                            compact["name"] = prof_name
                        if mprof.get("role"):
                            compact["role"] = mprof.get("role")
                        if mprof.get("room"):
                            compact["room"] = mprof.get("room")
                        note_val = mprof.get("note") or mprof.get("notes")
                        if note_val:
                            compact["note"] = str(note_val).strip()
                presence.append(compact)

            if domain == "light":
                lights.append(compact)
                if state == "on":
                    active_devices.append(compact)
            elif domain == "fan":
                fans.append(compact)
                if state == "on":
                    active_devices.append(compact)
            elif domain == "climate":
                climates.append(compact)
                if state not in ("off", "unavailable", "unknown"):
                    active_devices.append(compact)
            elif domain == "cover":
                covers.append(compact)
            elif domain == "switch" and state == "on":
                monitored_switches = {
                    str(item.get("entity_id", "")).lower()
                    for item in (((self._house_profile.get("house") or {}).get("routines_entities") or {}).get("monitored_appliances") or [])
                    if isinstance(item, dict)
                }
                if eid_l in monitored_switches or any(k in eid_l for k in ("nuocnong", "water_heater", "bom_nuoc", "water_pump")):
                    active_devices.append(compact)

            if any(k in eid_l for k in ("inverter", "pv", "battery", "soc", "grid", "solar", "ev_")) or dc in (
                "power",
                "energy",
                "battery",
            ):
                energy.append(compact)

            fridge_eid = str(((self._house_profile.get("house") or {}).get("doors") or {}).get("fridge_door") or "").lower()
            is_fridge = (fridge_eid and eid_l == fridge_eid) or ("tu_lanh" in eid_l) or ("fridge" in eid_l)
            if not is_fridge and (
                domain in ("camera", "lock", "alarm_control_panel")
                or dc in ("door", "window", "motion", "lock")
                or any(k in eid_l for k in ("frigate", "cua_", "cua."))
            ):
                security.append(compact)

            if domain == "weather" or dc in ("temperature", "humidity", "moisture", "illuminance") or any(
                k in eid_l for k in ("mua", "rain", "nuocnong", "bom", "water_heater")
            ):
                environment.append(compact)

        energy_summary = self._build_energy_summary()
        rooms_summary = self._build_rooms_summary()
        climate_details = self._build_climate_details()
        fan_details = self._build_fan_details()

        now_dt = datetime.datetime.now()
        region = str((self._house_profile.get("house") or {}).get("climate_region") or "tropical_central")
        season_info = self.detect_season(now_dt.month, region=region)

        snapshot = {
            "timestamp": now_ts,
            "local_time": now_dt.strftime("%H:%M %d/%m/%Y"),
            "local_hour": now_dt.hour,
            "month": now_dt.month,
            "season": season_info,
            "total_entities": len(self._states),
            "presence": presence,
            "rooms": rooms_summary,
            "climate_details": climate_details,
            "fan_details": fan_details,
            "active_devices": active_devices,
            "devices": {
                "lights": lights,
                "fans": fans,
                "climates": climates,
                "covers": covers,
            },
            "energy_summary": energy_summary,
            "energy": energy,
            "security": security,
            "environment": environment,
            "recent_actions": self._recent_actions[-10:],
        }
        self._snapshot_cache = snapshot
        self._snapshot_cache_ts = now_ts
        return copy.deepcopy(snapshot)

    def _build_energy_summary(self) -> dict[str, Any]:
        key_map = (
            self._house_profile.get("house", {})
            .get("energy_system", {})
            .get("key_entities", {})
        )
        summary: dict[str, Any] = {}
        for metric, eid in key_map.items():
            st = self._states.get(eid)
            if st is None:
                continue
            attrs = st.get("attributes") or {}
            summary[metric] = {
                "entity_id": eid,
                "state": st.get("state"),
                "unit": attrs.get("unit_of_measurement"),
            }
        # Normalize inverter_battery_power (HA reports kW; negative = charging, positive = discharging)
        bp = summary.get("battery_power")
        if bp and bp.get("state") not in (None, "unknown", "unavailable"):
            try:
                raw_val = float(bp["state"])
                unit_l = str(bp.get("unit") or "").strip().lower()
                watts = round(raw_val * 1000.0, 1) if unit_l == "kw" else round(raw_val, 1)
                flow = "charging" if watts < -10.0 else "discharging" if watts > 10.0 else "idle"
                summary["battery_power_w"] = {
                    "entity_id": bp["entity_id"],
                    "state": watts,
                    "unit": "W",
                    "flow": flow,
                }
            except (TypeError, ValueError):
                pass
        return summary

    def _build_rooms_summary(self) -> dict[str, Any]:
        rooms_cfg = self._house_profile.get("rooms", {})
        out: dict[str, Any] = {}
        for room_id, cfg in rooms_cfg.items():
            room_data: dict[str, Any] = {"name": cfg.get("name", room_id)}
            for group in (
                "lights",
                "fans",
                "climates",
                "covers",
                "switches",
                "locks",
                "vacuums",
                "sensors",
                "cameras",
                "media_players",
            ):
                eids = cfg.get(group, [])
                if not eids:
                    continue
                room_data[group] = [
                    {
                        "entity_id": eid,
                        "state": (self._states.get(eid) or {}).get("state", "unknown"),
                    }
                    for eid in eids
                    if eid in self._states
                ]
            out[room_id] = room_data
        return out

    def _build_climate_details(self) -> dict[str, Any]:
        """Build detailed telemetry for all ACs + outdoor weather for smart AI temperature control."""
        weather_eid = str(((self._house_profile.get("house") or {}).get("weather_and_rain") or {}).get("weather_entity") or "")
        weather_obj = (
            self._states.get(weather_eid)
            if weather_eid and weather_eid in self._states
            else next((v for k, v in self._states.items() if k.startswith("weather.")), None)
        )
        w_attrs = (weather_obj or {}).get("attributes") or {}
        outside_sensor = next(
            (v for k, v in self._states.items() if k.startswith("sensor.") and k.endswith("_outside_temperature")),
            None,
        )

        room_by_climate: dict[str, str] = {}
        for room_id, rcfg in (self._house_profile.get("rooms") or {}).items():
            rname = rcfg.get("name", room_id)
            for ceid in rcfg.get("climates") or []:
                room_by_climate[ceid] = rname

        units: list[dict[str, Any]] = []
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        for eid, st in sorted(self._states.items()):
            if not eid.startswith("climate."):
                continue
            attrs = st.get("attributes") or {}
            short_id = eid.split(".", 1)[1]
            comp_sensor = self._states.get(f"sensor.{short_id}_compressor_freq")
            out_sensor = self._states.get(f"sensor.{short_id}_outside_temperature") or outside_sensor
            hvac_mode = st.get("state")

            runtime_min: int | None = None
            last_changed = st.get("last_changed")
            if last_changed and hvac_mode in ("cool", "dry", "fan_only", "heat_cool"):
                try:
                    dt = datetime.datetime.fromisoformat(str(last_changed).replace("Z", "+00:00"))
                    runtime_min = max(0, int((now_utc - dt).total_seconds() // 60))
                except ValueError:
                    pass

            units.append(
                {
                    "entity_id": eid,
                    "name": attrs.get("friendly_name", eid),
                    "room": room_by_climate.get(eid),
                    "hvac_mode": hvac_mode,
                    "can_adjust": hvac_mode in ("cool", "dry", "heat_cool"),
                    "hvac_action": attrs.get("hvac_action"),
                    "current_temp": attrs.get("current_temperature"),
                    "setpoint": attrs.get("temperature"),
                    "temp_step": attrs.get("target_temp_step", 1.0),
                    "fan_mode": attrs.get("fan_mode"),
                    "runtime_minutes": runtime_min,
                    "outside_temp": out_sensor.get("state") if out_sensor else w_attrs.get("temperature"),
                    "compressor_freq_hz": comp_sensor.get("state") if comp_sensor else None,
                }
            )

        wr_cfg = ((self._house_profile.get("house") or {}).get("weather_and_rain")) or {}
        aqi_eid = str(wr_cfg.get("aqi_sensor") or "").strip()
        pm25_eid = str(wr_cfg.get("pm25_sensor") or "").strip()
        uv_eid = str(wr_cfg.get("uv_sensor") or "").strip()
        wind_eid = str(wr_cfg.get("wind_speed_sensor") or "").strip()
        aqi_val = (self._states.get(aqi_eid) or {}).get("state") if aqi_eid else w_attrs.get("aqi")
        pm25_val = (self._states.get(pm25_eid) or {}).get("state") if pm25_eid else w_attrs.get("pm25")
        uv_val = (self._states.get(uv_eid) or {}).get("state") if uv_eid else w_attrs.get("uv_index")
        wind_val = (self._states.get(wind_eid) or {}).get("state") if wind_eid else w_attrs.get("wind_speed")

        now_dt = datetime.datetime.now()
        region = str((self._house_profile.get("house") or {}).get("climate_region") or "tropical_central")
        return {
            "local_time": now_dt.strftime("%H:%M"),
            "local_hour": now_dt.hour,
            "month": now_dt.month,
            "season": self.detect_season(now_dt.month, region=region),
            "weather": {
                "condition": (weather_obj or {}).get("state"),
                "condition_text": w_attrs.get("condition_text"),
                "temperature": w_attrs.get("temperature"),
                "humidity": w_attrs.get("humidity"),
                "wind_speed": wind_val,
                "wind_speed_unit": w_attrs.get("wind_speed_unit"),
                "wind_bearing": w_attrs.get("wind_bearing"),
                "wind_text": w_attrs.get("wind_text"),
                "aqi": aqi_val,
                "pm25": pm25_val,
                "uv_index": uv_val,
            },
            "units": units,
        }

    def _build_fan_details(self) -> list[dict[str, Any]]:
        """Build detailed telemetry for all fans, including size profile (large vs small) and linked AC."""
        profiles = self._house_profile.get("fan_profiles", {})
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        out: list[dict[str, Any]] = []

        for eid, st in sorted(self._states.items()):
            if not eid.startswith("fan."):
                continue
            attrs = st.get("attributes") or {}
            prof = profiles.get(eid) or {}
            pct = attrs.get("percentage")
            try:
                step = float(attrs.get("percentage_step") or 16.6667)
                if step <= 0:
                    step = 16.6667
            except (TypeError, ValueError):
                step = 16.6667
            try:
                pct_val = float(pct) if pct is not None else None
            except (TypeError, ValueError):
                pct_val = None
            speed_level = int(round(pct_val / step)) if pct_val is not None else 0

            linked_climate = prof.get("linked_climate")
            climate_st = self._states.get(linked_climate) if linked_climate else None
            climate_attrs = (climate_st or {}).get("attributes") or {}

            runtime_min: int | None = None
            last_changed = st.get("last_changed")
            if last_changed and st.get("state") == "on":
                try:
                    dt = datetime.datetime.fromisoformat(str(last_changed).replace("Z", "+00:00"))
                    runtime_min = max(0, int((now_utc - dt).total_seconds() // 60))
                except ValueError:
                    pass

            out.append(
                {
                    "entity_id": eid,
                    "name": attrs.get("friendly_name", eid),
                    "state": st.get("state"),
                    "size": prof.get("size", "large"),
                    "speed_level": speed_level,
                    "max_levels": int(prof.get("max_levels", 6)),
                    "percentage": pct,
                    "linked_climate": linked_climate,
                    "linked_climate_mode": climate_st.get("state") if climate_st else None,
                    "linked_room_temp": climate_attrs.get("current_temperature"),
                    "runtime_minutes": runtime_min,
                    "notes": prof.get("notes", ""),
                }
            )
        return out
