"""Context Engine: maintains live, structured state of the entire house."""

from __future__ import annotations

import copy
import datetime
import time
from collections import deque
from typing import Any

from house_manager.engines.home_state_model import HomeStateModel, _safe_float, _to_watts


class ContextEngine:
    """Builds and updates the unified house context from Home Assistant states."""

    def __init__(self, house_profile: dict[str, Any] | None = None) -> None:
        self._states: dict[str, dict[str, Any]] = {}
        self._last_full_sync: float = 0.0
        self._recent_actions: list[dict[str, Any]] = []
        self._house_profile: dict[str, Any] = house_profile or {}
        self._snapshot_cache: dict[str, Any] | None = None
        self._snapshot_cache_ts: float = 0.0
        self._live_last_reported: dict[str, str | None] = {}
        self._telemetry_check: dict[str, Any] = {
            "status": "not_run",
            "checked_at": None,
            "requested_entities": [],
            "unchecked_entities": [],
            "error": None,
        }
        self._soc_history: deque[tuple[float, float]] = deque(maxlen=120)
        self._battery_power_history: deque[tuple[float, float]] = deque(maxlen=120)
        self._offline_first_seen: dict[str, float] = {}
        # Track entities that have EVER reported a valid non-unknown/non-unavailable value
        # so we can distinguish `never_had_data` from `unknown` accurately!
        self._ever_valid_entities: set[str] = set()
        # Optional HA registry/integration metadata fetched via /api/template (config_entry_id, integration, device_id, area)
        self._entity_metadata: dict[str, dict[str, Any]] = {}

    def _invalidate_snapshot_cache(self) -> None:
        self._snapshot_cache = None
        self._snapshot_cache_ts = 0.0

    @property
    def entity_count(self) -> int:
        return len(self._states)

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

    def _track_offline_entity(self, entity_id: str, state_obj: dict[str, Any], now_ts: float) -> None:
        st_val = str(state_obj.get("state") or "").strip().lower()
        if st_val in ("unavailable", "unknown"):
            self._offline_first_seen.setdefault(entity_id, now_ts)
        else:
            self._offline_first_seen.pop(entity_id, None)
            if st_val not in ("", "none"):
                self._ever_valid_entities.add(entity_id)

    def update_entity_metadata(self, mapping: dict[str, dict[str, Any]]) -> None:
        if isinstance(mapping, dict):
            self._entity_metadata.update(mapping)

    def get_entity_metadata(self) -> dict[str, dict[str, Any]]:
        return dict(self._entity_metadata)

    def get_ever_valid_entities(self) -> set[str]:
        return set(self._ever_valid_entities)

    def load_all_states(self, states: list[dict[str, Any]]) -> None:
        """Replace internal state cache from HA /api/states."""
        now_ts = time.time()
        new_map: dict[str, dict[str, Any]] = {}
        for item in states:
            eid = item.get("entity_id")
            if eid:
                new_map[eid] = item
                self._track_offline_entity(eid, item, now_ts)
        # Drop offline markers for entities no longer present
        self._offline_first_seen = {k: v for k, v in self._offline_first_seen.items() if k in new_map}
        self._states = new_map
        self._last_full_sync = now_ts
        soc_eid = self._battery_soc_entity_id()
        if soc_eid and soc_eid in new_map:
            self._record_soc_sample(_safe_float(new_map[soc_eid].get("state")), now_ts)
        bp_eid = self._battery_power_entity_id()
        if bp_eid and bp_eid in new_map:
            self._record_battery_power_sample(new_map[bp_eid], now_ts)
        self._invalidate_snapshot_cache()

    async def update_state(self, entity_id: str, state_obj: dict[str, Any]) -> None:
        """Update a single entity state from WebSocket state_changed."""
        now_ts = time.time()
        self._states[entity_id] = state_obj
        self._track_offline_entity(entity_id, state_obj, now_ts)
        soc_eid = self._battery_soc_entity_id()
        if soc_eid and entity_id == soc_eid:
            self._record_soc_sample(_safe_float(state_obj.get("state")), now_ts)
        bp_eid = self._battery_power_entity_id()
        if bp_eid and entity_id == bp_eid:
            self._record_battery_power_sample(state_obj, now_ts)
        self._invalidate_snapshot_cache()

    def record_telemetry_refresh(
        self,
        *,
        requested_entities: list[str],
        live_last_reported: dict[str, str | None] | None,
        ok: bool,
        error: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Record outcome of a /api/template refresh — NEVER retains old timestamps when refresh fails."""
        ts = float(now_ts) if now_ts is not None else time.time()
        req = [str(e).strip() for e in requested_entities if str(e).strip()]
        if not ok:
            self._live_last_reported = {}
            self._telemetry_check = {
                "status": "failed",
                "checked_at": ts,
                "requested_entities": req,
                "unchecked_entities": list(req),
                "error": error or "Không đọc được last_reported từ HA /api/template",
            }
            return dict(self._telemetry_check)

        if not req:
            self._live_last_reported = {}
            self._telemetry_check = {
                "status": "not_applicable",
                "checked_at": ts,
                "requested_entities": [],
                "unchecked_entities": [],
                "error": None,
            }
            return dict(self._telemetry_check)

        raw = live_last_reported if isinstance(live_last_reported, dict) else {}
        fresh: dict[str, str | None] = {
            e: str(raw[e]).strip()
            for e in req
            if raw.get(e) is not None and str(raw.get(e)).strip()
        }
        unchecked = [e for e in req if e not in fresh]
        self._live_last_reported = fresh
        if not fresh:
            status = "failed"
            err = error or "HA /api/template không trả về last_reported hợp lệ cho cảm biến nào"
        elif unchecked:
            status = "partial"
            err = None
        else:
            status = "ok"
            err = None
        self._telemetry_check = {
            "status": status,
            "checked_at": ts,
            "requested_entities": req,
            "unchecked_entities": unchecked,
            "error": err,
        }
        return dict(self._telemetry_check)

    def clear_live_last_reported(self, reason: str = "Mất kết nối Home Assistant") -> None:
        """Invalidate cached last_reported timestamps immediately when HA disconnects."""
        req = list(self._telemetry_check.get("requested_entities") or [])
        self._live_last_reported = {}
        self._telemetry_check = {
            "status": "failed",
            "checked_at": time.time(),
            "requested_entities": req,
            "unchecked_entities": req,
            "error": reason,
        }

    def update_live_last_reported(self, mapping: dict[str, str | None]) -> None:
        """Store live `last_reported` timestamps obtained from HA POST /api/template."""
        if not isinstance(mapping, dict):
            return
        self.record_telemetry_refresh(
            requested_entities=list(mapping.keys()),
            live_last_reported=mapping,
            ok=True,
        )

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
        monitoring_config: dict[str, Any] | None = None,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Compute deterministic full-house state facts in Python via HomeStateModel."""
        return HomeStateModel.build(
            self._states,
            self._house_profile,
            room_guests=room_guests,
            live_last_reported=self._live_last_reported,
            telemetry_check=self._telemetry_check,
            soc_history=list(self._soc_history),
            battery_power_history=list(self._battery_power_history),
            ha_connected=ha_connected,
            last_sync_ts=self._last_full_sync,
            offline_first_seen=self._offline_first_seen,
            ever_valid_entities=self._ever_valid_entities,
            entity_metadata=self._entity_metadata,
            monitoring_config=monitoring_config,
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

        now_dt = datetime.datetime.now()
        region = str((self._house_profile.get("house") or {}).get("climate_region") or "tropical_central")
        return {
            "local_time": now_dt.strftime("%H:%M"),
            "local_hour": now_dt.hour,
            "month": now_dt.month,
            "season": self.detect_season(now_dt.month, region=region),
            "weather": {
                "condition": (weather_obj or {}).get("state"),
                "temperature": w_attrs.get("temperature"),
                "humidity": w_attrs.get("humidity"),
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
