"""Butler Utilities Engine: 14 multi-home 24/7 household utilities driven dynamically by house_profile & settings."""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
import uuid
from typing import Any

from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)

RAIN_LEVEL_RANK: dict[str, int] = {
    "none": 0,
    "light": 1,
    "moderate": 2,
    "heavy": 3,
}

RAIN_LEVEL_LABELS_VI: dict[str, str] = {
    "none": "Không mưa",
    "light": "Mưa nhẹ",
    "moderate": "Mưa vừa",
    "heavy": "Mưa to / gió mạnh",
}

RAIN_STATE_STORAGE_KEY = "butler_rain_alert_state"
ROOM_GUESTS_STORAGE_KEY = "butler_room_guests"
BATTERY_STATE_STORAGE_KEY = "butler_battery_alert_state"
FEATURE_TOGGLES_STORAGE_KEY = "butler_feature_toggles"
CUSTOM_UTILITIES_STORAGE_KEY = "butler_custom_utilities"
CAMERA_OCCUPANCY_ZONES_STORAGE_KEY = "butler_camera_occupancy_zones"

CUSTOM_UTILITY_TYPES: tuple[str, ...] = (
    "schedule_action",
    "schedule_reminder",
    "state_watch",
    "maintenance",
)

WEEKDAY_CODES: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

ALL_UTILITY_KEYS: tuple[str, ...] = (
    "fridge_and_doors",
    "solar_summary",
    "daily_briefing",
    "battery_alerts",
    "room_away",
    "camera_occupancy_auto_off",
    "away_mode",
    "smart_curtain",
    "morning_ac_off",
    "morning_routines",
    "robot_vacuum",
    "pump_heater_notify",
    "maintenance_reminders",
    "solar_surplus",
    "google_home_tts",
    "zalo_mirror_tts",
    "nap_quiet_tts",
)


class ButlerUtilitiesEngine:
    """Runs deterministic, zero-spam household utilities dynamically configured for any Home Assistant home."""

    def __init__(self, supervisor: Any, cfg: dict[str, Any] | None = None) -> None:
        self._sup = supervisor
        self._cfg: dict[str, Any] = dict(cfg or {})
        self._tick_lock = asyncio.Lock()

        # Runtime tracking state (anti-spam & timers)
        self._fridge_open_since: float | None = None
        self._last_fridge_alert_ts: float = 0.0
        self._rain_started_ts: float | None = None
        self._rain_dry_since: float | None = None
        self._rain_episode_alerted_eids: set[str] = set()
        self._rain_episode_max_rank: int = 0
        self._last_rain_doors_alert_ts: float = 0.0
        self._last_bedtime_check_date: str = ""
        self._last_solar_summary_date: str = ""
        self._last_daily_briefing_date: str = ""
        self._last_maintenance_alert_date: str = ""
        self._last_solar_surplus_date: str = ""
        self._solar_surplus_since: float | None = None
        self._away_since: float | None = None
        self._away_mode_active: bool = False
        self._away_handled: bool = False

        # Per-room away tracking & guest mode (persisted in SQLite)
        self._room_guests: dict[str, bool] = {}
        self._room_away_since: dict[str, float | None] = {}
        self._room_away_handled: dict[str, bool] = {}

        # Battery SOC alert latches (persisted in SQLite)
        self._bat_full_latched: bool = False
        self._bat_low_latched: bool = False
        self._bat_critical_latched: bool = False
        self._bat_evening_insufficient_date: str = ""
        self._bat_evening_soc_at_check: float | None = None
        self._bat_evening_warned_date: str = ""

        # Routines state
        self._curtain_done_slots: set[str] = set()
        self._last_morning_ac_off_date: str = ""
        self._last_morning_weather_date: str = ""
        self._last_holiday_check_date: str = ""
        self._medicine_done_slots: set[str] = set()
        self._last_rain_forecast_active: bool | None = None
        self._last_rain_forecast_tts_ts: float = 0.0
        self._last_robot_warn_date: str = ""
        self._last_robot_start_date: str = ""
        self._last_robot_idle_return_date: str = ""
        self._last_robot_state: str | None = None
        self._last_appliance_states: dict[str, str] = {}
        self._last_offgrid_state: str | None = None
        self._last_tts_ts: float = 0.0
        self._last_mirror_tts_ts: float = 0.0
        self._last_briefing_preview: str = ""
        self._last_solar_summary_preview: str = ""

        # User-defined custom utilities (persisted in SQLite; works for any HA house)
        self._custom_utilities: list[dict[str, Any]] = []
        self._custom_last_run_date: dict[str, str] = {}
        self._custom_state_prev: dict[str, str] = {}
        self._custom_state_since: dict[str, float | None] = {}
        self._custom_last_trigger_ts: dict[str, float] = {}

        # Camera-verified empty area auto-off (e.g. Phòng khách, Sân xe — multi-home configurable)
        self._cam_occ_zones_override: list[dict[str, Any]] | None = None
        self._cam_occ_empty_since: dict[str, float | None] = {}
        self._cam_occ_handled: dict[str, bool] = {}
        self._cam_occ_last_vision: dict[str, dict[str, Any]] = {}

        self._sync_room_dicts()

    # --- Dynamic House Profile accessors ---
    def _house(self) -> dict[str, Any]:
        return (self._sup.config.house_profile or {}).get("house") or {}

    def _doors_cfg(self) -> dict[str, Any]:
        return self._house().get("doors") or {}

    def _weather_cfg(self) -> dict[str, Any]:
        return self._house().get("weather_and_rain") or {}

    def _energy_cfg(self) -> dict[str, Any]:
        return self._house().get("energy_system") or {}

    def _energy_keys(self) -> dict[str, str]:
        return self._energy_cfg().get("key_entities") or {}

    def _routines_cfg(self) -> dict[str, Any]:
        return self._house().get("routines_entities") or {}

    def _managed_bedrooms(self) -> list[dict[str, Any]]:
        """Derive managed bedrooms dynamically from house_profile.rooms + member_profiles."""
        rooms_cfg = (self._sup.config.house_profile or {}).get("rooms") or {}
        member_profiles = self._house().get("member_profiles") or {}

        # Map room_id -> person entity IDs assigned via member_profiles
        members_by_room: dict[str, list[str]] = {}
        for pid, prof in member_profiles.items():
            if isinstance(prof, dict) and prof.get("room"):
                members_by_room.setdefault(str(prof["room"]), []).append(str(pid))

        bedrooms: list[dict[str, Any]] = []
        for room_id, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict):
                continue
            explicit_members = [str(m) for m in (rcfg.get("members") or []) if str(m).strip()]
            assigned_members = explicit_members or members_by_room.get(room_id, [])
            is_bedroom = bool(
                rcfg.get("guest_supported")
                or assigned_members
                or "phong_ngu" in room_id.lower()
                or "bedroom" in room_id.lower()
            )
            if not is_bedroom:
                continue

            presence_sensors = [str(s) for s in (rcfg.get("presence_sensors") or []) if str(s).strip()]
            if not presence_sensors:
                presence_sensors = [
                    str(s)
                    for s in (rcfg.get("sensors") or [])
                    if any(k in str(s).lower() for k in ("presence", "occupancy", "motion"))
                ]

            auto_away = bool(rcfg.get("auto_away", bool(assigned_members))) and bool(assigned_members)
            bedrooms.append(
                {
                    "room_id": room_id,
                    "name": str(rcfg.get("name") or room_id),
                    "members": assigned_members,
                    "presence_sensors": presence_sensors,
                    "auto_away": auto_away,
                }
            )
        return bedrooms

    def _sync_room_dicts(self) -> None:
        for room in self._managed_bedrooms():
            rid = room["room_id"]
            self._room_guests.setdefault(rid, False)
            self._room_away_since.setdefault(rid, None)
            self._room_away_handled.setdefault(rid, False)

    def reload_config(self, cfg: dict[str, Any] | None = None) -> None:
        self._cfg = dict(cfg or {})
        self._sync_room_dicts()

    # --- Config helpers ---
    @property
    def away_mode_active(self) -> bool:
        return self._away_mode_active

    def is_enabled(self, key: str, default: bool = True) -> bool:
        sec = self._cfg.get(key)
        if isinstance(sec, dict):
            return bool(sec.get("enabled", default))
        return bool(self._cfg.get(key, default))

    def set_feature_enabled(self, key: str, enabled: bool) -> bool:
        if key not in self._cfg or not isinstance(self._cfg.get(key), dict):
            self._cfg[key] = {"enabled": enabled}
        else:
            self._cfg[key]["enabled"] = enabled
        logger.info("Butler utility '%s' set to enabled=%s", key, enabled)
        return enabled

    async def set_feature_enabled_async(self, key: str, enabled: bool) -> bool:
        res = self.set_feature_enabled(key, enabled)
        await self._persist_feature_toggles()
        return res

    async def _persist_feature_toggles(self) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            toggles = {k: self.is_enabled(k, True) for k in ALL_UTILITY_KEYS}
            await mem.save_house_profile(FEATURE_TOGGLES_STORAGE_KEY, toggles)
        except Exception as exc:
            logger.debug("Could not persist feature toggles: %s", exc)

    # --- Family, Doors & Rain helpers ---
    def _family_members_status(self, snapshot: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
        """Return (home_names, away_names, unknown_names) for configured or discovered person.* members."""
        members_cfg = self._house().get("members") or {}
        if not members_cfg:
            # Auto-discover from live HA person.* states if house_profile.members is empty
            members_cfg = {}
            for p in snapshot.get("presence") or []:
                eid = str(p.get("entity_id", ""))
                if eid.startswith("person."):
                    members_cfg[eid] = str(p.get("name") or eid.split(".", 1)[-1])

        home, away, unknown = [], [], []
        for eid, label in members_cfg.items():
            st = (self._sup.context_engine.get_state(eid) or {}).get("state", "unknown")
            if st == "home":
                home.append(str(label))
            elif st == "not_home":
                away.append(str(label))
            else:
                unknown.append(str(label))
        return home, away, unknown

    def _exterior_doors_map(self) -> dict[str, str]:
        raw = self._doors_cfg().get("exterior_doors")
        if isinstance(raw, dict):
            return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
        return {}

    def _sheltered_door_eids(self) -> set[str]:
        raw_profile = self._doors_cfg().get("sheltered_doors")
        if isinstance(raw_profile, list):
            return {str(x).strip() for x in raw_profile if str(x).strip()}
        cfg = self._cfg.get("fridge_and_doors") or {}
        raw_cfg = cfg.get("sheltered_doors")
        if isinstance(raw_cfg, list):
            return {str(x).strip() for x in raw_cfg if str(x).strip()}
        return set()

    def _exterior_security_lights(self) -> set[str]:
        raw = self._doors_cfg().get("exterior_security_lights")
        if isinstance(raw, list):
            return {str(x).strip() for x in raw if str(x).strip()}
        return set()

    def _main_lock_entity(self) -> str:
        eid = str(self._doors_cfg().get("main_lock") or "").strip()
        if eid:
            return eid
        # Auto-fallback to first lock.* in rooms if any
        for rcfg in ((self._sup.config.house_profile or {}).get("rooms") or {}).values():
            if isinstance(rcfg, dict) and rcfg.get("locks"):
                return str(rcfg["locks"][0])
        return ""

    def _fridge_door_entity(self) -> str:
        return str(self._doors_cfg().get("fridge_door") or "").strip()

    def _weather_entity(self) -> str:
        eid = str(self._weather_cfg().get("weather_entity") or "").strip()
        if eid:
            return eid
        # Auto-pick first weather.* from ContextEngine
        for k in sorted(getattr(self._sup.context_engine, "_states", {}).keys()):
            if k.startswith("weather."):
                return k
        return ""

    def _open_exterior_doors(self, include_sheltered: bool = True) -> list[str]:
        sheltered = self._sheltered_door_eids()
        opened: list[str] = []
        for eid, label in self._exterior_doors_map().items():
            if not include_sheltered and eid in sheltered:
                continue
            st = (self._sup.context_engine.get_state(eid) or {}).get("state")
            if st == "on":
                opened.append(label)
        return opened

    def _open_doors_for_rain_level(self, level: str) -> list[tuple[str, str]]:
        if level == "none":
            return []
        sheltered = self._sheltered_door_eids()
        include_sheltered = level == "heavy"
        opened: list[tuple[str, str]] = []
        for eid, label in self._exterior_doors_map().items():
            if not include_sheltered and eid in sheltered:
                continue
            st = (self._sup.context_engine.get_state(eid) or {}).get("state")
            if st == "on":
                opened.append((eid, label))
        return opened

    @staticmethod
    def _safe_float(val: Any) -> float | None:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_hhmm(raw: Any, default: tuple[int, int]) -> tuple[int, int]:
        """Safely parse 'HH:MM' (or 'HH:MM:SS'), falling back to default on malformed user config."""
        if not raw:
            return default
        parts = str(raw).strip().split(":")
        if len(parts) < 2:
            return default
        try:
            h, m = int(parts[0]), int(parts[1])
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h, m
        except ValueError:
            pass
        return default

    @classmethod
    def _power_watts(cls, es: dict[str, Any], key: str) -> float | None:
        """Read a power metric from energy_summary in Watts (converting kW -> W automatically)."""
        entry = es.get(key)
        if not isinstance(entry, dict):
            return None
        val = cls._safe_float(entry.get("state"))
        if val is None:
            return None
        unit = str(entry.get("unit") or "").strip().lower()
        return val * 1000.0 if unit == "kw" else val

    def _assess_rain(self) -> tuple[str, list[str]]:
        """Classify current rain into ('none', 'light', 'moderate', 'heavy') from configured sensors."""
        cfg = self._cfg.get("fridge_and_doors") or {}
        heavy_wind_kmh = float(cfg.get("rain_heavy_wind_kmh", 22.0))
        wcfg = self._weather_cfg()

        level = "none"
        reasons: list[str] = []

        def _promote(new_level: str, reason: str) -> None:
            nonlocal level
            if RAIN_LEVEL_RANK[new_level] > RAIN_LEVEL_RANK[level]:
                level = new_level
            if reason and reason not in reasons:
                reasons.append(reason)

        # 1. Local rain sensor on the house (optional)
        rain_sensor = str(wcfg.get("rain_sensor") or "").strip()
        cb_known_dry = False
        cb_active = False
        if rain_sensor:
            cb_raw = str((self._sup.context_engine.get_state(rain_sensor) or {}).get("state", "none")).strip().lower()
            cb_known_dry = cb_raw in ("none", "dry", "off", "0")
            cb_active = cb_raw not in ("none", "dry", "off", "0", "unknown", "unavailable", "")
            if cb_active:
                _promote("light", "cảm biến mưa tại nhà báo có nước")

        # 2. Heavy rain binary sensor (optional)
        heavy_sensor = str(wcfg.get("heavy_rain_sensor") or "").strip()
        if heavy_sensor:
            heavy_raw = str((self._sup.context_engine.get_state(heavy_sensor) or {}).get("state", "off")).strip().lower()
            if heavy_raw == "on":
                _promote("heavy", "trạm đo báo mưa lớn")

        # 3. Rain intensity label sensor (optional)
        int_sensor = str(wcfg.get("rain_intensity_sensor") or "").strip()
        if int_sensor:
            intensity_raw = str((self._sup.context_engine.get_state(int_sensor) or {}).get("state", "")).strip()
            intensity_low = intensity_raw.lower()
            if intensity_low in ("mưa rất to", "mưa to", "heavy", "very heavy"):
                _promote("heavy", f"trạm đo gần nhà báo {intensity_raw.lower()}")
            elif intensity_low in ("mưa vừa", "moderate"):
                _promote("moderate", "trạm đo gần nhà báo mưa vừa")
            elif intensity_low in ("mưa nhỏ", "light") and not cb_known_dry:
                _promote("light", "trạm đo gần nhà báo mưa nhỏ")

        # 4. Precipitation rate sensors (optional)
        r1h_eid = str(wcfg.get("rain_1h_sensor") or "").strip()
        r10_eid = str(wcfg.get("rain_10m_sensor") or "").strip()
        rain_1h = self._safe_float((self._sup.context_engine.get_state(r1h_eid) or {}).get("state")) if r1h_eid else None
        rain_10m = self._safe_float((self._sup.context_engine.get_state(r10_eid) or {}).get("state")) if r10_eid else None
        if (rain_1h is not None and rain_1h >= 16.0) or (rain_10m is not None and rain_10m >= 5.0):
            _promote("heavy", f"lượng mưa lớn ({rain_1h or 0:.1f} mm/giờ)")
        elif (rain_1h is not None and rain_1h >= 5.0) or (rain_10m is not None and rain_10m >= 1.5):
            _promote("moderate", f"lượng mưa vừa ({rain_1h or 0:.1f} mm/giờ)")

        # 5. Weather entity (pouring / lightning-rainy / strong wind while raining)
        weather_eid = self._weather_entity()
        if weather_eid:
            weather_obj = self._sup.context_engine.get_state(weather_eid) or {}
            weather_st = str(weather_obj.get("state", "")).strip().lower()
            weather_attrs = weather_obj.get("attributes") or {}
            wind_speed = self._safe_float(weather_attrs.get("wind_speed"))

            if weather_st in ("pouring", "lightning-rainy") and (cb_active or not cb_known_dry):
                _promote("heavy", "thời tiết báo mưa to/dông")

            if level != "none" and wind_speed is not None and wind_speed >= heavy_wind_kmh:
                _promote("heavy", f"kèm gió mạnh {wind_speed:.0f} km/h dễ tạt nước")

        return level, reasons

    def _is_raining_now(self) -> bool:
        level, _ = self._assess_rain()
        return level != "none"

    # --- Persistent state (SQLite) ---
    async def load_persisted_state(
        self,
        now_ts: float | None = None,
        restore_feature_toggles: bool = True,
    ) -> None:
        """Restore rain episode, per-room guest flags, battery latches, and utility toggles from SQLite."""
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "get_house_profile"):
            return

        # 1. Rain alert episode
        try:
            saved = await mem.get_house_profile(RAIN_STATE_STORAGE_KEY)
        except Exception:
            saved = None
        if saved:
            now_val = now_ts if now_ts is not None else time.time()
            saved_ts = self._safe_float(saved.get("ts")) or 0.0
            if saved_ts > 0.0 and (now_val - saved_ts) <= 21600.0:
                eids = saved.get("alerted_eids")
                if isinstance(eids, list):
                    self._rain_episode_alerted_eids = {str(x) for x in eids if str(x)}
                self._rain_episode_max_rank = int(saved.get("max_rank") or 0)
                self._last_rain_doors_alert_ts = saved_ts

        # 2. Per-room guest checkboxes
        try:
            saved_guests = await mem.get_house_profile(ROOM_GUESTS_STORAGE_KEY)
        except Exception:
            saved_guests = None
        if isinstance(saved_guests, dict):
            self._sync_room_dicts()
            valid_ids = {r["room_id"] for r in self._managed_bedrooms()}
            for rid in valid_ids:
                if rid in saved_guests:
                    self._room_guests[rid] = bool(saved_guests[rid])

        # 3. Battery SOC alert latches
        try:
            saved_bat = await mem.get_house_profile(BATTERY_STATE_STORAGE_KEY)
        except Exception:
            saved_bat = None
        if isinstance(saved_bat, dict):
            self._bat_full_latched = bool(saved_bat.get("full_latched", False))
            self._bat_low_latched = bool(saved_bat.get("low_latched", False))
            self._bat_critical_latched = bool(saved_bat.get("critical_latched", False))
            self._bat_evening_insufficient_date = str(saved_bat.get("evening_insufficient_date") or "")
            self._bat_evening_soc_at_check = self._safe_float(saved_bat.get("evening_soc_at_check"))
            self._bat_evening_warned_date = str(saved_bat.get("evening_warned_date") or "")

        # 4. Persisted utility enabled/disabled toggles
        if restore_feature_toggles:
            try:
                saved_toggles = await mem.get_house_profile(FEATURE_TOGGLES_STORAGE_KEY)
            except Exception:
                saved_toggles = None
            if isinstance(saved_toggles, dict):
                for key, val in saved_toggles.items():
                    if key in ALL_UTILITY_KEYS and isinstance(val, bool):
                        self.set_feature_enabled(key, val)

        # 5. Persisted user-added custom utilities
        try:
            saved_custom = await mem.get_house_profile(CUSTOM_UTILITIES_STORAGE_KEY)
        except Exception:
            saved_custom = None
        if isinstance(saved_custom, dict) and isinstance(saved_custom.get("items"), list):
            self._custom_utilities = [
                self._normalize_custom_utility(it, existing_id=str(it.get("id") or ""))
                for it in saved_custom["items"]
                if isinstance(it, dict) and it.get("type") in CUSTOM_UTILITY_TYPES
            ]

        # 6. Persisted camera occupancy auto-off zones (if customized via Web UI)
        try:
            saved_cam_zones = await mem.get_house_profile(CAMERA_OCCUPANCY_ZONES_STORAGE_KEY)
        except Exception:
            saved_cam_zones = None
        if isinstance(saved_cam_zones, dict) and isinstance(saved_cam_zones.get("zones"), list):
            self._cam_occ_zones_override = [
                self._normalize_camera_occupancy_zone(z)
                for z in saved_cam_zones["zones"]
                if isinstance(z, dict)
            ]

    async def _persist_rain_state(self, now_ts: float) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            await mem.save_house_profile(
                RAIN_STATE_STORAGE_KEY,
                {
                    "ts": now_ts if self._rain_episode_max_rank > 0 else 0.0,
                    "max_rank": self._rain_episode_max_rank,
                    "alerted_eids": sorted(self._rain_episode_alerted_eids),
                },
            )
        except Exception as exc:
            logger.debug("Could not persist rain alert state: %s", exc)

    async def _persist_room_guests(self) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            await mem.save_house_profile(ROOM_GUESTS_STORAGE_KEY, dict(self._room_guests))
        except Exception as exc:
            logger.debug("Could not persist room guest state: %s", exc)

    async def _persist_battery_state(self) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            await mem.save_house_profile(
                BATTERY_STATE_STORAGE_KEY,
                {
                    "full_latched": self._bat_full_latched,
                    "low_latched": self._bat_low_latched,
                    "critical_latched": self._bat_critical_latched,
                    "evening_insufficient_date": self._bat_evening_insufficient_date,
                    "evening_soc_at_check": self._bat_evening_soc_at_check,
                    "evening_warned_date": self._bat_evening_warned_date,
                },
            )
        except Exception as exc:
            logger.debug("Could not persist battery alert state: %s", exc)

    async def set_room_guest(self, room_id: str, has_guest: bool) -> bool:
        valid_ids = {r["room_id"] for r in self._managed_bedrooms()}
        if room_id not in valid_ids:
            raise ValueError(f"Phòng không hợp lệ: {room_id}. Hợp lệ: {sorted(valid_ids)}")
        self._room_guests[room_id] = bool(has_guest)
        self._room_away_since[room_id] = None
        self._room_away_handled[room_id] = False
        await self._persist_room_guests()
        logger.info("Room guest mode for '%s' set to %s", room_id, bool(has_guest))
        return bool(has_guest)

    def _room_controllable_entities(self, room_id: str) -> list[str]:
        rooms_cfg = ((self._sup.config.house_profile or {}).get("rooms") or {}).get(room_id) or {}
        sec_lights = self._exterior_security_lights()
        eids: list[str] = []
        for group in ("lights", "fans", "climates"):
            for eid in rooms_cfg.get(group) or []:
                s = str(eid).strip()
                if s and s not in sec_lights:
                    eids.append(s)
        return eids

    def _guest_protected_entities(self) -> set[str]:
        protected: set[str] = set()
        for rid, has_guest in self._room_guests.items():
            if has_guest:
                protected.update(self._room_controllable_entities(rid))
        return protected

    def _guest_room_names(self) -> list[str]:
        return [r["name"] for r in self._managed_bedrooms() if self._room_guests.get(r["room_id"])]

    @staticmethod
    def _parse_iso_days_ago(raw_val: str | None, now_dt: datetime.datetime) -> int | None:
        if not raw_val or raw_val in ("unknown", "unavailable", "none"):
            return None
        text = str(raw_val).strip()
        try:
            if "T" in text:
                dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    now_cmp = datetime.datetime.now(datetime.timezone.utc)
                    return max(0, (now_cmp - dt).days)
                return max(0, (now_dt - dt).days)
            if len(text) >= 10:
                d = datetime.date.fromisoformat(text[:10])
                return max(0, (now_dt.date() - d).days)
        except ValueError:
            return None
        return None

    # --- TTS helper ---
    def get_nap_quiet_window(self) -> tuple[str, str]:
        nap_cfg = self._cfg.get("nap_quiet_tts") or {}
        tts_cfg = self._cfg.get("google_home_tts") or {}
        start_s = str(nap_cfg.get("start_time") or tts_cfg.get("nap_start_time") or "12:00").strip()
        end_s = str(nap_cfg.get("end_time") or tts_cfg.get("nap_end_time") or "14:00").strip()
        return start_s, end_s

    def is_nap_quiet_active(self, now_dt: datetime.datetime | None = None) -> bool:
        """Return True during configured midday nap quiet hours (suppresses speaker TTS, keeps Zalo)."""
        if not self.is_enabled("nap_quiet_tts", True):
            return False
        now_dt = now_dt or datetime.datetime.now()
        start_s, end_s = self.get_nap_quiet_window()
        sh, sm = self._parse_hhmm(start_s, (12, 0))
        eh, em = self._parse_hhmm(end_s, (14, 0))
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        cur = now_dt.hour * 60 + now_dt.minute
        if start_m < end_m:
            return start_m <= cur < end_m
        if start_m > end_m:
            return cur >= start_m or cur < end_m
        return False

    def _in_tts_quiet_allowed_hours(self, now_dt: datetime.datetime) -> bool:
        tts_cfg = self._cfg.get("google_home_tts") or {}
        start_h, start_m = self._parse_hhmm(tts_cfg.get("start_time"), (6, 15))
        end_h, end_m = self._parse_hhmm(tts_cfg.get("end_time"), (22, 30))
        cur = now_dt.hour * 60 + now_dt.minute
        if not ((start_h * 60 + start_m) <= cur <= (end_h * 60 + end_m)):
            return False
        if self.is_nap_quiet_active(now_dt):
            return False
        return True

    async def speak_google_home(
        self,
        message: str,
        force: bool = False,
        now_dt: datetime.datetime | None = None,
        skip_if_playing: bool = False,
        priority: bool = False,
        scenario: str = "tts_generic",
        required_substrings: list[str] | None = None,
        skip_ai_voice: bool = False,
        target_person: str | None = None,
    ) -> bool:
        """Speak natural Vietnamese notice on configured HA TTS speaker when family is home."""
        if not force and not self.is_enabled("google_home_tts", True):
            return False
        tts_cfg = self._cfg.get("google_home_tts") or {}
        tts_entity = str(tts_cfg.get("tts_entity") or "").strip()
        speaker_entity = str(tts_cfg.get("speaker_entity") or "").strip()
        if not tts_entity or not speaker_entity:
            return False

        now_dt = now_dt or datetime.datetime.now()
        if not force:
            if not self._in_tts_quiet_allowed_hours(now_dt):
                return False
            home, _, _ = self._family_members_status(self._sup.context_engine.build_snapshot())
            if not home:
                return False
            if skip_if_playing:
                spk_st = str((self._sup.context_engine.get_state(speaker_entity) or {}).get("state", "")).lower()
                if spk_st == "playing":
                    return False
            if not priority and (time.time() - self._last_tts_ts) < 60.0:
                return False

        spoken_message = message
        voice = getattr(self._sup, "voice_engine", None)
        if voice is not None and not skip_ai_voice:
            try:
                spoken_message, _ = await voice.compose(
                    scenario=scenario,
                    base_message=message,
                    channel="tts",
                    required_substrings=required_substrings,
                    now_dt=now_dt,
                    target_person=target_person,
                )
            except Exception as exc:
                logger.debug("TTS ButlerVoiceEngine compose skipped (%s): %s", scenario, exc)

        try:
            await self._sup.ha_rest.call_service(
                "tts",
                "speak",
                {
                    "entity_id": tts_entity,
                    "media_player_entity_id": speaker_entity,
                    "message": spoken_message,
                },
            )
            self._last_tts_ts = time.time()
            logger.info("Spoke on TTS speaker (%s): %s", speaker_entity, spoken_message)
            return True
        except Exception as exc:
            logger.warning("Failed to speak on TTS speaker (%s): %s", speaker_entity, exc)
            return False

    async def speak_zalo_mirror(
        self,
        *,
        title: str,
        message: str,
        scenario: str = "generic",
        now_dt: datetime.datetime | None = None,
        urgent: bool = False,
    ) -> bool:
        """Mirror a Zalo notification onto Google Home speaker when at least one member is home."""
        if not self.is_enabled("google_home_tts", True) or not self.is_enabled("zalo_mirror_tts", True):
            return False
        tts_cfg = self._cfg.get("google_home_tts") or {}
        tts_entity = str(tts_cfg.get("tts_entity") or "").strip()
        speaker_entity = str(tts_cfg.get("speaker_entity") or "").strip()
        if not tts_entity or not speaker_entity:
            return False

        now_dt = now_dt or datetime.datetime.now()
        home, _, _ = self._family_members_status(self._sup.context_engine.build_snapshot())
        if not home:
            return False

        if not urgent:
            if not self._in_tts_quiet_allowed_hours(now_dt):
                return False
            spk_st = str((self._sup.context_engine.get_state(speaker_entity) or {}).get("state", "")).lower()
            if spk_st == "playing":
                return False
            mirror_cfg = self._cfg.get("zalo_mirror_tts") or {}
            mirror_cd = float(mirror_cfg.get("mirror_cooldown_sec", 20.0))
            if (time.time() - self._last_mirror_tts_ts) < mirror_cd:
                return False

        # Zalo message was already phrased naturally by ButlerVoiceEngine; sanitize directly to spoken Vietnamese
        # instead of firing a redundant second LLM call (saves 50% AI proxy CPU/tokens & cuts speaker latency).
        voice = getattr(self._sup, "voice_engine", None)
        spoken_message = voice._sanitize_output(message, "tts") if voice is not None else message

        if not spoken_message or len(spoken_message.strip()) < 4:
            return False
        # Keep speaker announcements pleasant and concise if fallback text was very long
        if len(spoken_message) > 340:
            cut = spoken_message[:340].rsplit(".", 1)[0].strip()
            spoken_message = (cut + ".") if len(cut) >= 40 else spoken_message[:340].strip()

        try:
            await self._sup.ha_rest.call_service(
                "tts",
                "speak",
                {
                    "entity_id": tts_entity,
                    "media_player_entity_id": speaker_entity,
                    "message": spoken_message,
                },
            )
            self._last_mirror_tts_ts = time.time()
            logger.info("Mirrored Zalo (%s) to TTS speaker (%s): %s", scenario, speaker_entity, spoken_message)
            return True
        except Exception as exc:
            logger.warning("Failed to mirror Zalo (%s) to TTS speaker (%s): %s", scenario, speaker_entity, exc)
            return False

    # --- Main periodic tick ---
    async def tick(self, now_dt: datetime.datetime | None = None, now_ts: float | None = None) -> dict[str, Any]:
        if self._tick_lock.locked():
            logger.debug("ButlerUtilitiesEngine.tick() skipped: previous tick is still running.")
            return {}
        async with self._tick_lock:
            return await self._run_tick_body(now_dt=now_dt, now_ts=now_ts)

    async def _run_tick_body(
        self,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        now_dt = now_dt or datetime.datetime.now()
        now_ts = now_ts if now_ts is not None else time.time()
        snapshot = self._sup.context_engine.build_snapshot()
        triggered: dict[str, Any] = {}

        if self.is_enabled("fridge_and_doors", True):
            if await self._check_fridge_door(now_dt, now_ts):
                triggered["fridge_door_alert"] = True
            if await self._check_rain_open_doors(now_ts, now_dt=now_dt):
                triggered["rain_doors_alert"] = True
            if await self._check_bedtime_doors(now_dt):
                triggered["bedtime_doors_alert"] = True

        if self.is_enabled("google_home_tts", True):
            if await self._check_offgrid_voice_alert(now_dt):
                triggered["offgrid_tts_alert"] = True

        if self.is_enabled("solar_summary", True):
            if await self._check_solar_summary(now_dt, snapshot):
                triggered["solar_summary_sent"] = True

        if self.is_enabled("daily_briefing", True):
            if await self._check_daily_briefing(now_dt, snapshot):
                triggered["daily_briefing_sent"] = True

        if self.is_enabled("maintenance_reminders", True):
            if await self._check_maintenance_reminders(now_dt):
                triggered["maintenance_alert"] = True

        if self.is_enabled("room_away", True):
            room_res = await self._check_room_away(now_ts, now_dt=now_dt)
            if room_res:
                triggered["room_away"] = room_res

        if self.is_enabled("camera_occupancy_auto_off", True):
            cam_occ_res = await self._check_camera_occupancy_auto_off(now_ts, now_dt=now_dt)
            if cam_occ_res:
                triggered["camera_occupancy_auto_off"] = cam_occ_res

        if self.is_enabled("away_mode", True):
            away_res = await self._check_away_mode(now_ts, snapshot)
            if away_res:
                triggered["away_mode"] = away_res

        if self.is_enabled("solar_surplus", True):
            if await self._check_solar_surplus(now_dt, now_ts, snapshot):
                triggered["solar_surplus_alert"] = True

        if self.is_enabled("battery_alerts", True):
            bat_events = await self._check_battery_alerts(now_dt, snapshot)
            if bat_events:
                triggered["battery_alerts"] = bat_events

        if self.is_enabled("smart_curtain", True):
            curtain_res = await self._check_smart_curtain(now_dt)
            if curtain_res:
                triggered["smart_curtain"] = curtain_res

        if self.is_enabled("morning_ac_off", True):
            ac_res = await self._check_morning_ac_off(now_dt)
            if ac_res:
                triggered["morning_ac_off"] = ac_res

        if self.is_enabled("morning_routines", True):
            morn_res = await self._check_morning_routines(now_dt, now_ts)
            if morn_res:
                triggered["morning_routines"] = morn_res

        if self.is_enabled("robot_vacuum", True):
            robot_res = await self._check_robot_vacuum(now_dt)
            if robot_res:
                triggered["robot_vacuum"] = robot_res

        if self.is_enabled("pump_heater_notify", True):
            ph_res = await self._check_monitored_appliances_notify(snapshot, now_dt=now_dt)
            if ph_res:
                triggered["pump_heater_notify"] = ph_res

        custom_res = await self._check_custom_utilities(now_dt, now_ts, snapshot)
        if custom_res:
            triggered["custom_utilities"] = custom_res

        return triggered

    # --- 1a. Fridge door ---
    async def _check_fridge_door(self, now_dt: datetime.datetime, now_ts: float) -> bool:
        fridge_eid = self._fridge_door_entity()
        if not fridge_eid:
            return False
        st = (self._sup.context_engine.get_state(fridge_eid) or {}).get("state")
        if st != "on":
            self._fridge_open_since = None
            return False

        if self._fridge_open_since is None:
            self._fridge_open_since = now_ts
            return False

        cfg = self._cfg.get("fridge_and_doors") or {}
        threshold_sec = float(cfg.get("fridge_open_threshold_sec", 120))
        repeat_sec = float(cfg.get("fridge_repeat_cooldown_sec", 300))

        open_sec = now_ts - self._fridge_open_since
        if open_sec >= threshold_sec and (now_ts - self._last_fridge_alert_ts) >= repeat_sec:
            self._last_fridge_alert_ts = now_ts
            mins = max(1, int(round(open_sec / 60)))
            voice = getattr(self._sup, "voice_engine", None)
            default_zalo = f"Dạ cửa tủ lạnh đang mở khoảng {mins} phút chưa đóng, gia đình ra khép giúp em kẻo thoát hơi lạnh nhé ạ!"
            msg = voice.pick_local_variant("fridge_open_zalo", default_zalo, mins=mins) if voice else default_zalo
            if self._sup.notifier is not None:
                await self._sup.notifier.send(
                    title="🧊 Quản gia nhắc đóng tủ lạnh",
                    message=msg,
                    scenario="fridge_open",
                    required_substrings=["tủ lạnh", str(mins)],
                    mirror_tts=False,
                    now_dt=now_dt,
                )
            default_tts = "Chú ý, cửa tủ lạnh đang mở hơn hai phút chưa đóng, mọi người ra đóng cửa tủ lạnh giúp em nhé ạ."
            tts_msg = voice.pick_local_variant("fridge_open_tts", default_tts) if voice else default_tts
            await self.speak_google_home(
                tts_msg,
                now_dt=now_dt,
                scenario="fridge_open",
                required_substrings=["tủ lạnh"],
            )
            return True
        return False

    # --- 1b. Exterior doors open while raining ---
    async def _check_rain_open_doors(self, now_ts: float, now_dt: datetime.datetime | None = None) -> bool:
        if not self._exterior_doors_map():
            return False
        cfg = self._cfg.get("fridge_and_doors") or {}
        confirm_sec = float(cfg.get("rain_confirm_sec", 150))
        dry_reset_sec = float(cfg.get("rain_dry_reset_sec", 600))

        level, reasons = self._assess_rain()
        rank = RAIN_LEVEL_RANK[level]

        if rank == 0:
            self._rain_started_ts = None
            if self._rain_episode_max_rank > 0 or self._rain_episode_alerted_eids:
                if self._rain_dry_since is None:
                    self._rain_dry_since = now_ts
                elif (now_ts - self._rain_dry_since) >= dry_reset_sec:
                    self._rain_dry_since = None
                    self._rain_episode_alerted_eids.clear()
                    self._rain_episode_max_rank = 0
                    await self._persist_rain_state(now_ts)
            return False

        self._rain_dry_since = None
        if self._rain_started_ts is None:
            self._rain_started_ts = now_ts

        if level == "heavy":
            required_confirm = 0.0
        elif level == "moderate":
            required_confirm = min(60.0, confirm_sec)
        else:
            required_confirm = confirm_sec

        if (now_ts - self._rain_started_ts) < required_confirm:
            return False

        relevant = self._open_doors_for_rain_level(level)
        if not relevant:
            return False

        new_doors = [(eid, label) for eid, label in relevant if eid not in self._rain_episode_alerted_eids]
        escalated = rank > self._rain_episode_max_rank and self._rain_episode_max_rank > 0
        if not new_doors and not escalated:
            return False

        prev_max_rank = self._rain_episode_max_rank
        self._rain_episode_max_rank = max(self._rain_episode_max_rank, rank)
        for eid, _ in relevant:
            self._rain_episode_alerted_eids.add(eid)
        self._last_rain_doors_alert_ts = now_ts
        await self._persist_rain_state(now_ts)

        sheltered_set = self._sheltered_door_eids()
        doors_to_name = relevant if (prev_max_rank == 0 or escalated) else new_doors
        doors_txt = ", ".join(label for _, label in doors_to_name)
        level_vi = RAIN_LEVEL_LABELS_VI[level]
        reason_suffix = f" ({', '.join(reasons[:2])})" if reasons else ""

        if level == "heavy":
            title = "⛈️ Trời mưa to / gió mạnh — còn cửa chưa đóng"
            has_sheltered = any(eid in sheltered_set for eid, _ in doors_to_name)
            shelter_note = " (kể cả cửa có mái che cũng có thể bị gió tạt)" if has_sheltered else ""
            verb = "vừa chuyển sang" if escalated else "đang"
            msg = (
                f"Dạ trời {verb} {level_vi.lower()}{reason_suffix}, em thấy các cửa sau vẫn đang mở: "
                f"{doors_txt}{shelter_note}. Gia đình kiểm tra đóng giúp em kẻo hắt nước nhé ạ!"
            )
        else:
            title = f"🌧️ Trời đang {level_vi.lower()} — còn cửa lộ thiên chưa đóng"
            if prev_max_rank > 0 and new_doors and not escalated:
                msg = (
                    f"Dạ trời vẫn đang {level_vi.lower()} và em thấy có cửa lộ thiên mới mở thêm: {doors_txt}. "
                    f"Gia đình kiểm tra khép giúp em kẻo hắt nước nhé ạ!"
                )
            else:
                msg = (
                    f"Dạ trời đang {level_vi.lower()}{reason_suffix} nhưng em thấy cửa lộ thiên vẫn đang mở: "
                    f"{doors_txt}. Gia đình kiểm tra đóng giúp em kẻo hắt nước nhé ạ!"
                )

        door_names = [label for _, label in doors_to_name]
        if self._sup.notifier is not None:
            await self._sup.notifier.send(
                title=title,
                message=msg,
                scenario=f"rain_doors_{level}",
                required_substrings=door_names,
                mirror_tts=False,
                now_dt=now_dt,
            )
        tts_prefix = "Chú ý, trời đang mưa to gió mạnh!" if level == "heavy" else "Chú ý, trời đang mưa!"
        await self.speak_google_home(
            f"{tts_prefix} Các cửa chưa đóng: {doors_txt}. Mọi người kiểm tra đóng giúp em nhé ạ.",
            now_dt=now_dt,
            scenario=f"rain_doors_{level}",
            required_substrings=door_names,
        )
        return True

    # --- 1c. Bedtime 22:30 door & main lock audit ---
    async def _check_bedtime_doors(self, now_dt: datetime.datetime) -> bool:
        doors_map = self._exterior_doors_map()
        lock_eid = self._main_lock_entity()
        if not doors_map and not lock_eid:
            return False

        cfg = self._cfg.get("fridge_and_doors") or {}
        th, tm = self._parse_hhmm(cfg.get("bedtime_check_time"), (22, 30))
        today = now_dt.strftime("%Y-%m-%d")
        if self._last_bedtime_check_date == today:
            return False
        cur_min = now_dt.hour * 60 + now_dt.minute
        target_min = th * 60 + tm
        if cur_min < target_min:
            return False
        if cur_min > target_min + 30:
            self._last_bedtime_check_date = today
            return False

        self._last_bedtime_check_date = today
        open_doors = self._open_exterior_doors()
        lock_st = (self._sup.context_engine.get_state(lock_eid) or {}).get("state") if lock_eid else None
        unlocked = lock_st is not None and lock_st not in ("locked", "unknown", "unavailable")

        if not open_doors and not unlocked:
            return False

        issues: list[str] = []
        if unlocked:
            issues.append("Khóa cửa chính đang MỞ")
        if open_doors:
            issues.append(f"Cửa ngoài chưa đóng: {', '.join(open_doors)}")
        if self._sup.notifier is not None:
            req_bed = list(open_doors)
            if unlocked:
                req_bed.append("Khóa cửa chính đang MỞ")
            await self._sup.notifier.send(
                title="🌙 Quản gia kiểm tra cửa trước khi ngủ",
                message="Dạ trước giờ nghỉ đêm em rà soát thấy:\n• " + "\n• ".join(issues) + "\nGia đình kiểm tra đóng khóa cẩn thận rồi ngủ ngon ạ!",
                scenario="bedtime_doors",
                required_substrings=req_bed,
                now_dt=now_dt,
            )
        return True

    # --- Off-grid voice alert ---
    async def _check_offgrid_voice_alert(self, now_dt: datetime.datetime) -> bool:
        offgrid_eid = str(self._energy_keys().get("offgrid_shed") or "").strip()
        if not offgrid_eid:
            return False
        cur = str((self._sup.context_engine.get_state(offgrid_eid) or {}).get("state", "")).lower()
        if cur not in ("on", "off"):
            return False
        prev = self._last_offgrid_state
        self._last_offgrid_state = cur
        if prev == "off" and cur == "on":
            voice = getattr(self._sup, "voice_engine", None)
            default_tts = "Chú ý, nhà vừa mất điện lưới và đang chạy bằng pin lưu trữ. Mọi người vui lòng giảm bớt thiết bị công suất lớn để bảo vệ hệ thống điện ạ."
            tts_msg = voice.pick_local_variant("offgrid_alert_tts", default_tts) if voice else default_tts
            spoken = await self.speak_google_home(
                tts_msg,
                now_dt=now_dt,
                priority=True,
                scenario="offgrid_alert",
                required_substrings=["mất điện lưới"],
            )
            if not spoken and self.is_nap_quiet_active(now_dt) and self._sup.notifier is not None:
                await self._sup.notifier.send(
                    title="⚡ Cảnh báo mất điện lưới (giờ ngủ trưa — chỉ gửi Zalo)",
                    message=default_tts,
                    scenario="offgrid_alert",
                    required_substrings=["mất điện lưới"],
                    mirror_tts=False,
                    now_dt=now_dt,
                )
            return True
        return False

    # --- 2a. Daily 17:15 Solar Summary ---
    def _has_solar_energy(self, es: dict[str, Any]) -> bool:
        return bool(
            self._energy_keys().get("today_pv")
            or self._energy_keys().get("pv_total_power")
            or self._energy_keys().get("battery_soc")
            or es.get("today_pv")
            or es.get("battery_soc")
        )

    def build_solar_summary_text(self, snapshot: dict[str, Any] | None = None) -> str:
        snap = snapshot or self._sup.context_engine.build_snapshot()
        es = snap.get("energy_summary") or {}

        def _kwh(key: str) -> str:
            raw = (es.get(key) or {}).get("state")
            unit = str((es.get(key) or {}).get("unit") or "").lower()
            try:
                val = float(raw)
                if unit == "kwh":
                    return f"{val:.2f} kWh"
                return f"{val / 1000.0:.2f} kWh"
            except (TypeError, ValueError):
                return "-- kWh"

        pv_today = _kwh("today_pv")
        load_today = _kwh("today_load")
        soc_raw = (es.get("battery_soc") or {}).get("state", "--")
        soc_val = self._safe_float(soc_raw)
        bpw = es.get("battery_power_w") or {}
        flow_vi = {"charging": "đang sạc", "discharging": "đang xả", "idle": "ổn định"}.get(
            str(bpw.get("flow", "idle")), "ổn định"
        )

        if soc_val is not None and soc_val >= 80:
            soc_note = "Pin đầy tốt, thoải mái dùng cho buổi tối ạ."
        elif soc_val is not None and soc_val < 60:
            soc_note = "Pin đầu tối hơi thấp, buổi tối nhà mình hạn chế thiết bị công suất lớn giúp em nhé ạ."
        else:
            soc_note = "Pin đầu tối ở mức ổn định ạ."

        text = (
            f"Dạ hết giờ nắng, em gửi tổng kết điện mặt trời hôm nay ạ:\n"
            f"• Mặt trời thu được: {pv_today} | Nhà đã dùng: {load_today}.\n"
            f"• Pin lưu trữ đầu tối: {soc_raw}% ({flow_vi}). {soc_note}"
        )
        self._last_solar_summary_preview = text
        return text

    async def send_solar_summary(
        self,
        snapshot: dict[str, Any] | None = None,
        force: bool = False,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        text = self.build_solar_summary_text(snapshot)
        sent = False
        if self._sup.notifier is not None:
            sent = await self._sup.notifier.send(
                title="☀️ Tổng kết điện mặt trời hôm nay",
                message=text,
                force=force,
                scenario="solar_summary",
                now_dt=now_dt,
            )
        return {"sent": sent, "message": text}

    async def _check_solar_summary(self, now_dt: datetime.datetime, snapshot: dict[str, Any]) -> bool:
        es = snapshot.get("energy_summary") or {}
        if not self._has_solar_energy(es):
            return False
        cfg = self._cfg.get("solar_summary") or {}
        th, tm = self._parse_hhmm(cfg.get("time"), (17, 15))
        today = now_dt.strftime("%Y-%m-%d")
        if self._last_solar_summary_date == today:
            return False
        cur_min = now_dt.hour * 60 + now_dt.minute
        target_min = th * 60 + tm
        if cur_min < target_min:
            return False
        if cur_min > target_min + 30:
            self._last_solar_summary_date = today
            return False

        self._last_solar_summary_date = today
        res = await self.send_solar_summary(snapshot, force=False, now_dt=now_dt)
        return bool(res.get("sent"))

    # --- 2c. Rich Morning Weather Forecast (Temp, Wind, AQI/PM2.5, UV, Rain & Plant/Outdoor Care) ---
    _WEATHER_CONDITION_VI: dict[str, str] = {
        "sunny": "Trời nắng",
        "clear-night": "Trời quang",
        "partlycloudy": "Có mây rải rác",
        "cloudy": "Nhiều mây",
        "rainy": "Có mưa",
        "pouring": "Mưa to",
        "lightning": "Có dông sét",
        "lightning-rainy": "Mưa dông",
        "windy": "Có gió mạnh",
        "windy-variant": "Nhiều mây và gió mạnh",
        "fog": "Có sương mù",
        "hail": "Mưa đá",
        "snowy": "Trời rét có tuyết",
        "snowy-rainy": "Mưa lạnh",
        "exceptional": "Thời tiết cực đoan",
    }

    @staticmethod
    def _wind_bearing_to_vi(bearing: Any) -> str:
        if bearing is None or str(bearing).strip().lower() in ("", "unknown", "unavailable", "none"):
            return ""
        s = str(bearing).strip().upper()
        compass_map = {
            "N": "Bắc",
            "NNE": "Đông Bắc",
            "NE": "Đông Bắc",
            "ENE": "Đông Bắc",
            "E": "Đông",
            "ESE": "Đông Nam",
            "SE": "Đông Nam",
            "SSE": "Đông Nam",
            "S": "Nam",
            "SSW": "Tây Nam",
            "SW": "Tây Nam",
            "WSW": "Tây Nam",
            "W": "Tây",
            "WNW": "Tây Bắc",
            "NW": "Tây Bắc",
            "NNW": "Tây Bắc",
        }
        if s in compass_map:
            return compass_map[s]
        try:
            deg = float(bearing) % 360.0
        except (TypeError, ValueError):
            return ""
        dirs = ("Bắc", "Đông Bắc", "Đông", "Đông Nam", "Nam", "Tây Nam", "Tây", "Tây Bắc")
        idx = int((deg + 22.5) // 45) % 8
        return dirs[idx]

    @staticmethod
    def _wind_speed_to_kmh(val: float | None, unit: str | None) -> float | None:
        if val is None or val < 0:
            return None
        u = str(unit or "km/h").strip().lower()
        if u in ("m/s", "mps", "m/sec"):
            return round(val * 3.6, 1)
        if u in ("mph", "mi/h"):
            return round(val * 1.60934, 1)
        if u in ("kn", "kt", "knots"):
            return round(val * 1.852, 1)
        return round(val, 1)

    @staticmethod
    def _classify_beaufort(kmh: float) -> tuple[int, str]:
        if kmh < 1.0:
            return 0, "lặng gió"
        if kmh < 6.0:
            return 1, "gió rất nhẹ"
        if kmh < 12.0:
            return 2, "gió nhẹ"
        if kmh < 20.0:
            return 3, "gió nhẹ đến vừa"
        if kmh < 29.0:
            return 4, "gió vừa"
        if kmh < 39.0:
            return 5, "gió khá mạnh"
        if kmh < 50.0:
            return 6, "gió mạnh"
        if kmh < 62.0:
            return 7, "gió rất mạnh"
        if kmh < 75.0:
            return 8, "gió giật mạnh cấp bão nhỏ"
        return 9, "gió bão nguy hiểm"

    @staticmethod
    def _classify_aqi(aqi: float) -> tuple[str, str]:
        if aqi <= 50.0:
            return "tốt", "good"
        if aqi <= 100.0:
            return "trung bình", "moderate"
        if aqi <= 150.0:
            return "kém", "unhealthy_sensitive"
        if aqi <= 200.0:
            return "xấu", "unhealthy"
        if aqi <= 300.0:
            return "rất xấu", "very_unhealthy"
        return "nguy hại", "hazardous"

    @staticmethod
    def _classify_pm25(pm25: float) -> tuple[str, str]:
        if pm25 <= 12.0:
            return "tốt", "good"
        if pm25 <= 35.4:
            return "trung bình", "moderate"
        if pm25 <= 55.4:
            return "kém", "unhealthy_sensitive"
        if pm25 <= 150.4:
            return "xấu", "unhealthy"
        return "rất xấu", "very_unhealthy"

    @staticmethod
    def _classify_uv(uv: float) -> str:
        if uv < 3.0:
            return "thấp"
        if uv < 6.0:
            return "trung bình"
        if uv < 8.0:
            return "cao"
        if uv < 11.0:
            return "rất cao"
        return "cực kỳ nguy hại"

    def _resolve_weather_aux_sensor(
        self,
        cfg_key: str,
        *,
        device_classes: tuple[str, ...],
        name_tokens: tuple[str, ...],
    ) -> tuple[float | None, str | None, str | None]:
        """Read configured weather auxiliary sensor (AQI, PM2.5, UV, wind) or auto-detect from HA states."""
        wcfg = self._weather_cfg()
        explicit_eid = str(wcfg.get(cfg_key) or "").strip()

        def _extract(eid: str, obj: dict[str, Any] | None) -> tuple[float | None, str | None, str | None]:
            if not isinstance(obj, dict):
                return None, None, None
            num = self._safe_float(obj.get("state"))
            if num is None:
                return None, None, None
            unit = (obj.get("attributes") or {}).get("unit_of_measurement")
            return num, (str(unit) if unit is not None else None), eid

        raw_states = (
            self._sup.context_engine.get_all_raw_states()
            if hasattr(self._sup.context_engine, "get_all_raw_states")
            else self._sup.context_engine.get_all_states()
        )
        if explicit_eid:
            st_obj = self._sup.context_engine.get_state(explicit_eid) or raw_states.get(explicit_eid)
            return _extract(explicit_eid, st_obj)

        # Auto-detect cleanly across tracked states first, then raw HA catalog (prefer outdoor AQI/weather providers)
        indoor_hints = ("purifier", "may_loc", "bedroom", "living", "phong_", "bep", "kitchen", "indoor")
        outdoor_hints = ("waqi", "iqair", "airvisual", "aqicn", "open_meteo", "openweather", "accuweather", "outdoor", "ngoai_troi", "da_nang", "hanoi", "hcm")
        candidates: list[tuple[int, str, float, str | None]] = []

        for pool_priority, pool in ((0, self._sup.context_engine.get_all_states()), (1, raw_states)):
            for eid, obj in sorted(pool.items()):
                if not eid.startswith("sensor."):
                    continue
                attrs = obj.get("attributes") or {}
                dc = str(attrs.get("device_class") or "").strip().lower()
                el = eid.lower()
                if dc not in device_classes and not any(tok in el for tok in name_tokens):
                    continue
                val, unit, found_eid = _extract(eid, obj)
                if val is None or not found_eid:
                    continue
                score = pool_priority * 10
                if any(h in el for h in outdoor_hints):
                    score -= 5
                if any(h in el for h in indoor_hints):
                    score += 5
                candidates.append((score, found_eid, val, unit))
            if candidates:
                break

        if not candidates:
            return None, None, None
        candidates.sort(key=lambda x: (x[0], x[1]))
        _, best_eid, best_val, best_unit = candidates[0]
        return best_val, best_unit, best_eid

    def build_morning_weather_briefing(
        self,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        """Build a full Vietnamese weather broadcast (TTS + Zalo) with temp, humidity, wind, AQI/PM2.5, UV, rain & plant care."""
        weather_eid = self._weather_entity()
        w_obj = self._sup.context_engine.get_state(weather_eid) if weather_eid else None
        if not w_obj and weather_eid and hasattr(self._sup.context_engine, "get_all_raw_states"):
            w_obj = self._sup.context_engine.get_all_raw_states().get(weather_eid)
        w_obj = w_obj or {}
        attrs = w_obj.get("attributes") or {}
        w_state = str(w_obj.get("state") or "").strip().lower()

        def _fmt_spoken(val: Any, unit: str, nd: int = 1) -> str:
            num = self._safe_float(val)
            if num is None:
                return "chưa rõ"
            v = round(num, nd)
            s = str(int(v)) if (nd == 0 or v == int(v)) else str(v).replace(".", " phẩy ")
            return f"{s} {unit}".strip()

        def _fmt_num_short(val: float | None, nd: int = 1) -> str:
            if val is None:
                return "--"
            v = round(val, nd)
            return str(int(v)) if (nd == 0 or v == int(v)) else f"{v:.{nd}f}".rstrip("0").rstrip(".")

        # 1. Location & Temperature / Humidity / Condition
        location = str(
            attrs.get("location")
            or (self._sup.config.house_profile.get("house") or {}).get("location")
            or ""
        ).strip()
        temp_val = self._safe_float(attrs.get("temperature"))
        hum_val = self._safe_float(attrs.get("humidity"))

        # Daily high/low: prefer NCHMF today/tonight attrs, fallback to attributes.forecast[0]
        fc_list = attrs.get("forecast") if isinstance(attrs.get("forecast"), list) else []
        fc0 = fc_list[0] if fc_list and isinstance(fc_list[0], dict) else {}
        high_val = self._safe_float(attrs.get("today_temperature"))
        low_val = self._safe_float(attrs.get("tonight_temperature"))
        if high_val is None:
            high_val = self._safe_float(fc0.get("temperature") or fc0.get("native_temperature"))
        if low_val is None:
            low_val = self._safe_float(fc0.get("templow") or fc0.get("native_templow"))
        if high_val is not None and low_val is not None and low_val > high_val:
            low_val, high_val = high_val, low_val

        cond_raw = str(attrs.get("condition_text") or "").strip()
        if not cond_raw or cond_raw.lower() in ("unknown", "unavailable", "none"):
            cond_raw = self._WEATHER_CONDITION_VI.get(w_state, "")

        # 2. Wind (speed, gust, bearing, Beaufort scale, NCHMF wind_text)
        wind_sensor_val, wind_sensor_unit, _ = self._resolve_weather_aux_sensor(
            "wind_speed_sensor",
            device_classes=("wind_speed",),
            name_tokens=("wind_speed", "toc_do_gio"),
        )
        wind_raw = wind_sensor_val if wind_sensor_val is not None else self._safe_float(attrs.get("wind_speed"))
        wind_unit = wind_sensor_unit if wind_sensor_val is not None else str(attrs.get("wind_speed_unit") or "km/h")
        wind_kmh = self._wind_speed_to_kmh(wind_raw, wind_unit)

        gust_sensor_val, gust_sensor_unit, _ = self._resolve_weather_aux_sensor(
            "wind_gust_sensor",
            device_classes=(),
            name_tokens=("wind_gust", "gio_giat"),
        )
        gust_raw = gust_sensor_val if gust_sensor_val is not None else self._safe_float(attrs.get("wind_gust_speed"))
        gust_unit = gust_sensor_unit if gust_sensor_val is not None else wind_unit
        gust_kmh = self._wind_speed_to_kmh(gust_raw, gust_unit)

        wind_dir = self._wind_bearing_to_vi(attrs.get("wind_bearing"))
        wind_text_raw = str(attrs.get("wind_text") or "").strip()
        if wind_text_raw.lower() in ("unknown", "unavailable", "none"):
            wind_text_raw = ""
        wind_bft_num, wind_bft_label = self._classify_beaufort(wind_kmh) if wind_kmh is not None else (None, "")

        # 3. Air Quality (AQI & PM2.5) + UV Index
        aqi_val, _, aqi_eid = self._resolve_weather_aux_sensor(
            "aqi_sensor",
            device_classes=("aqi",),
            name_tokens=("_aqi", "aqi_", "air_quality_index", "waqi", "iqair"),
        )
        if aqi_val is None:
            aqi_val = self._safe_float(attrs.get("aqi") or attrs.get("air_quality_index"))

        pm25_val, _, pm25_eid = self._resolve_weather_aux_sensor(
            "pm25_sensor",
            device_classes=("pm25",),
            name_tokens=("pm25", "pm2_5", "pm_2_5", "bui_min"),
        )
        if pm25_val is None:
            pm25_val = self._safe_float(attrs.get("pm25") or attrs.get("pm2_5"))

        uv_val, _, _ = self._resolve_weather_aux_sensor(
            "uv_sensor",
            device_classes=(),
            name_tokens=("uv_index", "_uv"),
        )
        if uv_val is None:
            uv_val = self._safe_float(attrs.get("uv_index"))

        aqi_label, aqi_tier = (
            self._classify_aqi(aqi_val)
            if aqi_val is not None
            else (self._classify_pm25(pm25_val) if pm25_val is not None else ("", ""))
        )
        uv_label = self._classify_uv(uv_val) if uv_val is not None else ""

        # 4. Rain probability & local rain sensors
        wcfg = self._weather_cfg()
        int_eid = str(wcfg.get("rain_intensity_sensor") or "").strip()
        r1h_eid = str(wcfg.get("rain_1h_sensor") or "").strip()
        heavy_eid = str(wcfg.get("heavy_rain_sensor") or "").strip()
        rain_intensity = (
            str((self._sup.context_engine.get_state(int_eid) or {}).get("state") or "").strip()
            if int_eid
            else ""
        )
        if rain_intensity.lower() in ("unknown", "unavailable", "none", "không mưa", "khong mua"):
            rain_intensity = ""
        rain_1h_mm = (
            self._safe_float((self._sup.context_engine.get_state(r1h_eid) or {}).get("state"))
            if r1h_eid
            else None
        )
        heavy_rain_on = bool(
            heavy_eid and str((self._sup.context_engine.get_state(heavy_eid) or {}).get("state") or "").lower() == "on"
        )
        precip_prob = self._safe_float(
            attrs.get("precipitation_probability") or fc0.get("precipitation_probability")
        )

        # 5. Practical Plant Care, Laundry & Outdoor Advice
        advice_list: list[str] = []
        is_storm_wind = (wind_kmh is not None and wind_kmh >= 39.0) or (gust_kmh is not None and gust_kmh >= 45.0)
        is_strong_wind = (wind_kmh is not None and wind_kmh >= 29.0) or (gust_kmh is not None and gust_kmh >= 35.0)
        is_heavy_rain = (
            heavy_rain_on
            or w_state in ("pouring", "lightning-rainy", "hail")
            or rain_intensity in ("Mưa to", "Mưa rất to")
            or (rain_1h_mm is not None and rain_1h_mm >= 10.0)
        )
        is_rainy = (
            is_heavy_rain
            or w_state in ("rainy", "lightning")
            or bool(rain_intensity)
            or (precip_prob is not None and precip_prob >= 60.0)
            or ("mưa" in cond_raw.lower() and "không mưa" not in cond_raw.lower())
        )
        is_hot = (high_val is not None and high_val >= 34.0) or (temp_val is not None and temp_val >= 33.0) or (uv_val is not None and uv_val >= 8.0)
        is_dry = (hum_val is not None and hum_val <= 50.0) and not is_rainy
        is_cold = (low_val is not None and low_val <= 16.0) or (temp_val is not None and temp_val <= 17.0)
        is_poor_air = aqi_tier in ("unhealthy_sensitive", "unhealthy", "very_unhealthy", "hazardous")

        if is_storm_wind:
            advice_list.append(
                "Gió rất mạnh, gia đình nhớ kiểm tra chằng chống cây cối, mang chậu cây ban công và sân thượng vào chỗ khuất gió, cất gọn đồ phơi và đóng kín cửa nhé ạ."
            )
        elif is_strong_wind:
            advice_list.append(
                "Gió khá mạnh, lưu ý kê gọn các chậu cây nhẹ ngoài ban công và kẹp chặt đồ phơi kẻo gió thổi đổ nhé ạ."
            )

        if is_heavy_rain:
            advice_list.append(
                "Hôm nay có mưa to hoặc dông, nhớ kiểm tra thoát nước chậu cây, che chắn cây sợ úng và mang áo mưa khi ra ngoài ạ."
            )
        elif is_rainy:
            advice_list.append(
                "Trời có khả năng mưa nên cây ngoài trời chưa cần tưới thêm, ra đường nhớ mang theo áo mưa và để ý đồ phơi nhé ạ."
            )
        elif is_hot:
            advice_list.append(
                "Trời nắng nóng và tia UV cao, nên tưới bổ sung hoặc che nắng cho cây cối vào sáng sớm hay chiều mát, và che chắn kỹ khi ra ngoài ạ."
            )
        elif is_dry:
            advice_list.append(
                "Độ ẩm khá thấp, trời hanh khô nên gia đình nhớ tưới giữ ẩm cho cây cối nhé ạ."
            )

        if is_poor_air:
            advice_list.append(
                "Chất lượng không khí hôm nay không tốt, ra đường nên đeo khẩu trang lọc bụi mịn và hạn chế mở cửa đón bụi ạ."
            )
        elif is_cold and len(advice_list) < 2:
            advice_list.append(
                "Trời se lạnh, cả nhà nhớ giữ ấm khi ra ngoài sớm và tránh tưới cây bằng nước quá lạnh ạ."
            )

        if not advice_list:
            advice_list.append(
                "Thời tiết khá dễ chịu, thuận lợi để mở cửa đón gió, phơi đồ và chăm sóc tưới cây ngoài trời ạ."
            )

        # 6. Compose natural TTS broadcast (spoken Vietnamese units, smooth cadence)
        temp_s = _fmt_spoken(temp_val, "độ xê", 1)
        hum_s = _fmt_spoken(hum_val, "phần trăm", 0)
        loc_part = f" tại {location}" if location else ""
        range_part = ""
        if low_val is not None and high_val is not None:
            range_part = f", thấp nhất {_fmt_spoken(low_val, 'độ xê', 1)}, cao nhất {_fmt_spoken(high_val, 'độ xê', 1)}"
        elif high_val is not None:
            range_part = f", cao nhất hôm nay {_fmt_spoken(high_val, 'độ xê', 1)}"
        elif low_val is not None:
            range_part = f", thấp nhất {_fmt_spoken(low_val, 'độ xê', 1)}"

        cond_tts = f", {cond_raw}" if cond_raw else ""
        precip_tts = (
            f", khả năng mưa {int(round(precip_prob))} phần trăm"
            if precip_prob is not None and precip_prob >= 20
            else ""
        )
        rain_now_tts = f", hiện đang {rain_intensity.lower()}" if rain_intensity else ""

        wind_tts = ""
        if wind_kmh is not None:
            dir_s = f" hướng {wind_dir}" if wind_dir else ""
            bft_s = f", {wind_bft_label} cấp {wind_bft_num}" if wind_bft_num is not None else ""
            spd_s = f", khoảng {_fmt_spoken(wind_kmh, 'ki lô mét một giờ', 0)}"
            gust_s = (
                f", gió giật tới {_fmt_spoken(gust_kmh, 'ki lô mét một giờ', 0)}"
                if gust_kmh is not None and gust_kmh >= (wind_kmh + 8.0)
                else ""
            )
            wind_tts = f" Gió{dir_s}{bft_s}{spd_s}{gust_s}."
        elif wind_text_raw:
            wind_tts = f" Gió {wind_text_raw}."

        aqi_tts = ""
        if aqi_val is not None:
            pm_extra = f", bụi mịn PM 2 phẩy 5 là {_fmt_spoken(pm25_val, '', 1)}" if pm25_val is not None else ""
            aqi_tts = f" Chất lượng không khí ở mức {aqi_label}, chỉ số AQI là {int(round(aqi_val))}{pm_extra}."
        elif pm25_val is not None:
            aqi_tts = f" Chất lượng không khí ở mức {aqi_label}, bụi mịn PM 2 phẩy 5 là {_fmt_spoken(pm25_val, 'mích rô gam trên mét khối', 1)}."

        uv_tts = f" Chỉ số UV mức {uv_label} ({_fmt_spoken(uv_val, '', 1)})." if uv_val is not None and uv_val >= 3.0 else ""
        advice_tts = " " + " ".join(advice_list[:2])

        tts_msg = (
            f"Chào buổi sáng! Dự báo thời tiết hôm nay{loc_part}: "
            f"nhiệt độ hiện tại {temp_s}{range_part}, độ ẩm {hum_s}{cond_tts}{precip_tts}{rain_now_tts}."
            f"{wind_tts}{aqi_tts}{uv_tts}{advice_tts} Chúc cả nhà một ngày tốt lành!"
        )

        # 7. Compose rich scannable Zalo bulletin
        zalo_lines: list[str] = [
            f"Dạ em gửi bản tin dự báo thời tiết hôm nay{loc_part} ạ:"
        ]
        temp_line = f"• 🌡️ Nhiệt độ: hiện tại {_fmt_num_short(temp_val, 1)}°C"
        if low_val is not None and high_val is not None:
            temp_line += f" (trong ngày {_fmt_num_short(low_val, 1)}°C – {_fmt_num_short(high_val, 1)}°C)"
        elif high_val is not None:
            temp_line += f" (cao nhất {_fmt_num_short(high_val, 1)}°C)"
        zalo_lines.append(temp_line)

        sky_parts: list[str] = []
        if cond_raw:
            sky_parts.append(cond_raw)
        if hum_val is not None:
            sky_parts.append(f"độ ẩm {_fmt_num_short(hum_val, 0)}%")
        if precip_prob is not None:
            sky_parts.append(f"khả năng mưa {_fmt_num_short(precip_prob, 0)}%")
        if rain_intensity:
            r_extra = f" ({_fmt_num_short(rain_1h_mm, 1)} mm/h)" if rain_1h_mm is not None else ""
            sky_parts.append(f"hiện tại: {rain_intensity}{r_extra}")
        if sky_parts:
            zalo_lines.append(f"• 💧 Thời tiết & Độ ẩm: {', '.join(sky_parts)}")

        if wind_kmh is not None:
            w_desc = f"Gió {wind_dir} " if wind_dir else "Gió "
            w_desc += f"cấp {wind_bft_num} ({wind_bft_label}), {_fmt_num_short(wind_kmh, 1)} km/h"
            if gust_kmh is not None and gust_kmh >= (wind_kmh + 5.0):
                w_desc += f" • giật {_fmt_num_short(gust_kmh, 1)} km/h"
            zalo_lines.append(f"• 💨 Gió: {w_desc}")
        elif wind_text_raw:
            zalo_lines.append(f"• 💨 Gió: {wind_text_raw}")

        if aqi_val is not None or pm25_val is not None:
            aq_parts: list[str] = [f"mức {aqi_label.capitalize()}"]
            if aqi_val is not None:
                aq_parts.append(f"AQI {int(round(aqi_val))}")
            if pm25_val is not None:
                aq_parts.append(f"PM2.5 {_fmt_num_short(pm25_val, 1)} µg/m³")
            zalo_lines.append(f"• 🍃 Chất lượng không khí: {' • '.join(aq_parts)}")
        else:
            zalo_lines.append("• 🍃 Chất lượng không khí: chưa cấu hình cảm biến AQI/PM2.5 (có thể thêm tại tab Thiết lập Nhà)")

        if uv_val is not None:
            zalo_lines.append(f"• ☀️ Chỉ số UV: {_fmt_num_short(uv_val, 1)} ({uv_label})")

        zalo_lines.append("• 🌱 Lưu ý cây cối & sinh hoạt: " + " ".join(advice_list))
        zalo_lines.append("Chúc cả nhà một ngày thật nhiều năng lượng ạ!")
        zalo_msg = "\n".join(zalo_lines)

        return {
            "tts_message": tts_msg,
            "zalo_message": zalo_msg,
            "data": {
                "location": location,
                "weather_entity": weather_eid,
                "temperature_c": temp_val,
                "temp_low_c": low_val,
                "temp_high_c": high_val,
                "humidity_pct": hum_val,
                "condition": cond_raw,
                "wind_kmh": wind_kmh,
                "wind_gust_kmh": gust_kmh,
                "wind_direction": wind_dir,
                "wind_beaufort": wind_bft_num,
                "wind_beaufort_label": wind_bft_label,
                "wind_text": wind_text_raw,
                "aqi": aqi_val,
                "aqi_label": aqi_label,
                "aqi_tier": aqi_tier,
                "aqi_entity": aqi_eid,
                "pm25": pm25_val,
                "pm25_entity": pm25_eid,
                "uv_index": uv_val,
                "uv_label": uv_label,
                "rain_intensity": rain_intensity,
                "precipitation_probability": precip_prob,
                "advice": advice_list,
            },
        }

    async def send_weather_briefing(
        self,
        *,
        send_zalo: bool = False,
        speak_tts: bool = False,
        force: bool = True,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        briefing = self.build_morning_weather_briefing(now_dt=now_dt)
        zalo_sent = False
        tts_spoken = False
        if send_zalo and self._sup.notifier is not None:
            zalo_sent = await self._sup.notifier.send(
                title="🌤️ Dự báo thời tiết hôm nay",
                message=briefing["zalo_message"],
                force=force,
                scenario="morning_weather_zalo",
                mirror_tts=False,
                now_dt=now_dt,
            )
        if speak_tts:
            tts_spoken = await self.speak_google_home(
                briefing["tts_message"],
                force=force,
                now_dt=now_dt,
                skip_if_playing=not force,
                scenario="morning_weather",
                required_substrings=["Chào buổi sáng"],
            )
        return {
            "zalo_sent": zalo_sent,
            "tts_spoken": tts_spoken,
            "message": briefing["zalo_message"],
            "tts_message": briefing["tts_message"],
            "data": briefing["data"],
        }

    # --- 2b. Daily 21:30 Evening Briefing ---
    def build_daily_briefing_text(self, snapshot: dict[str, Any] | None = None) -> str:
        snap = snapshot or self._sup.context_engine.build_snapshot()
        es = snap.get("energy_summary") or {}

        lines: list[str] = ["Dạ em xin gửi bản tin buổi tối của ngôi nhà ạ:"]

        soc = (es.get("battery_soc") or {}).get("state")
        if soc not in (None, "unknown", "unavailable", ""):
            bpw = es.get("battery_power_w") or {}
            flow_vi = {"charging": "đang sạc", "discharging": "đang xả", "idle": "ổn định"}.get(
                str(bpw.get("flow", "idle")), "ổn định"
            )
            lines.append(f"• Pin lưu trữ: còn {soc}% ({flow_vi}).")

        doors_map = self._exterior_doors_map()
        open_doors = self._open_exterior_doors()
        lock_eid = self._main_lock_entity()
        sec_parts: list[str] = []
        if lock_eid:
            lock_st = (self._sup.context_engine.get_state(lock_eid) or {}).get("state")
            lock_txt = "đã khóa an toàn" if lock_st == "locked" else f"đang mở ({lock_st})" if lock_st else "chưa rõ"
            sec_parts.append(f"Khóa cửa chính {lock_txt}")
        if doors_map:
            doors_txt = (
                f"đã đóng kín cả {len(doors_map)} cửa ngoài"
                if not open_doors
                else f"còn mở: {', '.join(open_doors)}"
            )
            sec_parts.append(doors_txt)
        if sec_parts:
            lines.append(f"• An ninh: {'; '.join(sec_parts)}.")

        active_devs = snap.get("active_devices") or []
        on_lights = sum(1 for d in active_devs if str(d.get("entity_id", "")).startswith("light."))
        on_fans = sum(1 for d in active_devs if str(d.get("entity_id", "")).startswith("fan."))
        on_acs = sum(1 for d in active_devs if str(d.get("entity_id", "")).startswith("climate."))
        lines.append(f"• Thiết bị đang bật: {on_lights} đèn, {on_fans} quạt, {on_acs} điều hòa.")

        home, _, _ = self._family_members_status(snap)
        home_txt = ", ".join(home) if home else "Chưa có ai ở nhà"
        lines.append(f"• Thành viên ở nhà: {home_txt}.")

        guest_rooms = self._guest_room_names()
        if guest_rooms:
            lines.append(f"• Phòng đang có khách: {', '.join(guest_rooms)}.")

        maint = self.get_maintenance_status()
        due_items = [m["name"] for m in maint if m["is_due"]]
        if due_items:
            lines.append(f"• Nhắc bảo trì: {', '.join(due_items)} đã đến kỳ kiểm tra ạ.")

        lines.append("Chúc cả nhà buổi tối thật thoải mái và ngủ ngon ạ!")
        text = "\n".join(lines)
        self._last_briefing_preview = text
        return text

    async def send_daily_briefing(
        self,
        snapshot: dict[str, Any] | None = None,
        force: bool = False,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        text = self.build_daily_briefing_text(snapshot)
        sent = False
        if self._sup.notifier is not None:
            sent = await self._sup.notifier.send(
                title="🌙 Bản tin Quản gia cuối ngày",
                message=text,
                force=force,
                scenario="daily_briefing",
                now_dt=now_dt,
            )
        return {"sent": sent, "message": text}

    async def _check_daily_briefing(self, now_dt: datetime.datetime, snapshot: dict[str, Any]) -> bool:
        cfg = self._cfg.get("daily_briefing") or {}
        th, tm = self._parse_hhmm(cfg.get("time"), (21, 30))
        today = now_dt.strftime("%Y-%m-%d")
        if self._last_daily_briefing_date == today:
            return False
        cur_min = now_dt.hour * 60 + now_dt.minute
        target_min = th * 60 + tm
        if cur_min < target_min:
            return False
        if cur_min > target_min + 30:
            self._last_daily_briefing_date = today
            return False

        self._last_daily_briefing_date = today
        res = await self.send_daily_briefing(snapshot, force=False, now_dt=now_dt)
        return bool(res.get("sent"))

    # --- 3. Maintenance Reminders (dynamic list from house_profile) ---
    def _maintenance_items_cfg(self) -> list[dict[str, Any]]:
        raw = self._routines_cfg().get("maintenance_items")
        if isinstance(raw, list):
            return [it for it in raw if isinstance(it, dict) and it.get("key") and it.get("entity_id")]
        return []

    def get_maintenance_status(self, now_dt: datetime.datetime | None = None) -> list[dict[str, Any]]:
        now_dt = now_dt or datetime.datetime.now()
        results: list[dict[str, Any]] = []
        for it in self._maintenance_items_cfg():
            eid = str(it["entity_id"]).strip()
            fb_eid = str(it.get("fallback_entity_id") or "").strip()
            raw = (self._sup.context_engine.get_state(eid) or {}).get("state")
            if (not raw or raw in ("unknown", "unavailable", "none")) and fb_eid:
                raw = (self._sup.context_engine.get_state(fb_eid) or {}).get("state")
            interval_days = int(it.get("interval_days", 180))
            days_ago = self._parse_iso_days_ago(raw, now_dt)
            remaining = (interval_days - days_ago) if days_ago is not None else None
            results.append(
                {
                    "key": str(it["key"]),
                    "source": "ha",
                    "entity_id": eid,
                    "name": str(it.get("name") or it["key"]),
                    "button_label": str(it.get("button_label") or "Ghi nhận hôm nay"),
                    "can_press": eid.startswith("input_button."),
                    "last_date": str(raw)[:10] if raw and raw not in ("unknown", "unavailable") else None,
                    "days_ago": days_ago,
                    "interval_days": interval_days,
                    "days_remaining": remaining,
                    "is_due": bool(days_ago is not None and days_ago >= interval_days),
                }
            )
        # Merge user-added custom maintenance items (stored in SQLite, works on any house without HA helpers)
        for u in self._custom_utilities:
            if u.get("type") != "maintenance" or not u.get("enabled", True):
                continue
            uid = str(u["id"])
            eid = str(u.get("entity_id") or "").strip()
            raw = str(u.get("last_done_date") or "").strip()
            if eid:
                ha_raw = (self._sup.context_engine.get_state(eid) or {}).get("state")
                if ha_raw and ha_raw not in ("unknown", "unavailable", "none"):
                    raw = str(ha_raw)
            interval_days = max(1, int(u.get("interval_days") or 30))
            days_ago = self._parse_iso_days_ago(raw, now_dt)
            remaining = (interval_days - days_ago) if days_ago is not None else None
            results.append(
                {
                    "key": f"custom:{uid}",
                    "custom_id": uid,
                    "source": "custom",
                    "entity_id": eid,
                    "name": str(u.get("name") or uid),
                    "button_label": "Ghi nhận hôm nay",
                    "can_press": True,
                    "last_date": str(raw)[:10] if raw else None,
                    "days_ago": days_ago,
                    "interval_days": interval_days,
                    "days_remaining": remaining,
                    "is_due": bool(days_ago is not None and days_ago >= interval_days),
                }
            )
        return results

    async def mark_maintenance_done(self, key: str, now_dt: datetime.datetime | None = None) -> dict[str, Any]:
        # Support custom maintenance items ("custom:<id>" or raw custom id)
        clean_uid = key.split(":", 1)[1] if key.startswith("custom:") else key
        custom_item = next(
            (u for u in self._custom_utilities if u.get("type") == "maintenance" and u.get("id") == clean_uid),
            None,
        )
        if custom_item is not None:
            today = (now_dt or datetime.datetime.now()).strftime("%Y-%m-%d")
            custom_item["last_done_date"] = today
            await self._persist_custom_utilities()
            eid = str(custom_item.get("entity_id") or "").strip()
            if eid.startswith("input_button."):
                try:
                    await self._sup.ha_rest.call_service("input_button", "press", {"entity_id": eid})
                except Exception as exc:
                    logger.debug("Optional input_button press failed for custom maintenance %s: %s", eid, exc)
            return self.get_status()

        target = next((it for it in self._maintenance_items_cfg() if str(it.get("key")) == key), None)
        if not target:
            raise ValueError(f"Hạng mục bảo trì không hợp lệ: {key}")
        entity_id = str(target["entity_id"]).strip()
        if not entity_id.startswith("input_button."):
            raise ValueError(f"Hạng mục '{key}' ({entity_id}) không phải input_button.*")
        await self._sup.ha_rest.call_service("input_button", "press", {"entity_id": entity_id})
        try:
            fresh = await self._sup.ha_rest.get_state(entity_id)
            if isinstance(fresh, dict) and fresh.get("entity_id"):
                await self._sup.context_engine.update_state(entity_id, fresh)
        except Exception as exc:
            logger.debug("Could not immediately refresh %s after press: %s", entity_id, exc)
        return self.get_status()

    async def _check_maintenance_reminders(self, now_dt: datetime.datetime) -> bool:
        items = self.get_maintenance_status(now_dt)
        if not items:
            return False
        cfg = self._cfg.get("maintenance_reminders") or {}
        check_hour = int(cfg.get("remind_hour", 9))
        repeat_days = int(cfg.get("repeat_every_days", 3))
        if now_dt.hour != check_hour:
            return False

        today = now_dt.strftime("%Y-%m-%d")
        if self._last_maintenance_alert_date:
            try:
                prev_d = datetime.date.fromisoformat(self._last_maintenance_alert_date)
                if (now_dt.date() - prev_d).days < repeat_days:
                    return False
            except ValueError:
                pass

        due = [m for m in self.get_maintenance_status(now_dt) if m["is_due"]]
        if not due:
            return False

        self._last_maintenance_alert_date = today
        lines = [
            f"• {m['name']}: đã qua {m['days_ago']} ngày (chu kỳ {m['interval_days']} ngày, mốc gần nhất {m['last_date']})."
            for m in due
        ]
        if self._sup.notifier is not None:
            await self._sup.notifier.send(
                title="🔧 Quản gia nhắc lịch bảo trì",
                message="Dạ em điểm qua sổ bảo trì thấy có hạng mục đã đến hạn ạ:\n" + "\n".join(lines),
                scenario="maintenance",
                required_substrings=[m["name"] for m in due],
                now_dt=now_dt,
            )
        return True

    # --- 4a. Per-Room Away Auto-Off ---
    async def _check_room_away(
        self,
        now_ts: float,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, list[str]]:
        cfg = self._cfg.get("room_away") or {}
        delay_sec = float(cfg.get("confirm_away_minutes", 15)) * 60.0
        auto_off = bool(cfg.get("auto_turn_off", True))
        results_by_room: dict[str, list[str]] = {}

        for room in self._managed_bedrooms():
            rid = room["room_id"]
            members: list[str] = room.get("members") or []
            if not room.get("auto_away") or not members:
                continue

            if self._room_guests.get(rid, False):
                self._room_away_since[rid] = None
                self._room_away_handled[rid] = False
                continue

            member_states = [
                (self._sup.context_engine.get_state(pid) or {}).get("state", "unknown")
                for pid in members
            ]
            if not all(st == "not_home" for st in member_states):
                self._room_away_since[rid] = None
                self._room_away_handled[rid] = False
                continue

            presence_on = any(
                (self._sup.context_engine.get_state(ps) or {}).get("state") == "on"
                for ps in (room.get("presence_sensors") or [])
            )
            if presence_on:
                self._room_away_since[rid] = None
                continue

            since = self._room_away_since.get(rid)
            if since is None:
                self._room_away_since[rid] = now_ts
                continue

            if (now_ts - since) < delay_sec:
                continue

            if self._room_away_handled.get(rid):
                continue
            self._room_away_handled[rid] = True

            actions: list[ProposedAction] = []
            active_eids: list[str] = []
            allow_climate = self._sup.current_mode == "full_auto"
            for eid in self._room_controllable_entities(rid):
                st = (self._sup.context_engine.get_state(eid) or {}).get("state")
                if not st or st in ("off", "unavailable", "unknown"):
                    continue
                active_eids.append(eid)
                domain = eid.split(".", 1)[0]
                if domain in ("light", "fan") or (domain == "climate" and allow_climate):
                    actions.append(
                        ProposedAction(
                            domain=domain,
                            service="turn_off",
                            entity_id=eid,
                            reason=f"Chủ {room['name']} đã đi vắng hơn {int(round(delay_sec / 60))} phút nên em tắt giúp cho tiết kiệm điện ạ.",
                            manager="butler_room_away",
                            expected_state="off",
                        )
                    )

            if not active_eids:
                continue

            turned_off: list[str] = []
            if actions and auto_off and self._sup.current_mode in ("stage2_basic", "full_auto"):
                gate_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    actions,
                    summary=f"Tắt điện phòng vắng chủ: {room['name']}",
                    reason=f"Chủ {room['name']} đã đi vắng hơn {int(round(delay_sec / 60))} phút",
                )
                exec_res = gate_out["exec_results"]
                turned_off.extend(r.entity_id for r in exec_res if r.allowed and r.executed and r.entity_id)

            mins = max(1, int(round(delay_sec / 60)))
            if turned_off:
                names = [self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e for e in turned_off]
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title=f"🚪 Quản gia tắt điện {room['name']}",
                        message=(
                            f"Dạ em thấy chủ {room['name']} đã vắng nhà hơn {mins} phút nên em đã tắt giúp: {', '.join(names)}.\n"
                            f"(Nếu phòng đang có khách, gia đình tích 'Có khách' cho phòng này trên giao diện Quản gia nhé ạ!)"
                        ),
                        scenario="room_away",
                        required_substrings=[room["name"], *names],
                        now_dt=now_dt,
                    )
                results_by_room[rid] = turned_off
            else:
                names = [self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e for e in active_eids]
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title=f"💡 {room['name']} đang vắng chủ nhưng còn bật điện",
                        message=f"Dạ chủ {room['name']} đã vắng nhà hơn {mins} phút mà em thấy vẫn đang bật: {', '.join(names)}. Gia đình kiểm tra giúp em nhé ạ!",
                        scenario="room_away_warn",
                        required_substrings=[room["name"], *names],
                        now_dt=now_dt,
                    )
                results_by_room[rid] = active_eids

        return results_by_room

    # --- 4a2. Camera-Verified Empty Zone Auto-Off (Common areas: Phòng khách, Sân xe, ...) ---
    def _normalize_camera_occupancy_zone(self, raw: dict[str, Any]) -> dict[str, Any]:
        cfg = self._cfg.get("camera_occupancy_auto_off") or {}
        default_min = max(1, int(cfg.get("confirm_empty_minutes", 10)))
        default_vis = bool(cfg.get("vision_verify_before_off", True))
        zid = str(raw.get("id") or "").strip().lower().replace(" ", "_") or f"zone_{uuid.uuid4().hex[:6]}"
        name = str(raw.get("name") or zid).strip()
        cam = str(raw.get("camera_entity") or "").strip()
        raw_sensors = raw.get("occupancy_sensors") or []
        if isinstance(raw_sensors, str):
            raw_sensors = [x.strip() for x in raw_sensors.split(",") if x.strip()]
        sensors = [str(s).strip() for s in raw_sensors if str(s).strip()]
        raw_targets = raw.get("target_entities") or []
        if isinstance(raw_targets, str):
            raw_targets = [x.strip() for x in raw_targets.split(",") if x.strip()]
        # Safety invariant: only allow lights and fans in camera occupancy auto-off
        targets = [
            str(e).strip()
            for e in raw_targets
            if str(e).strip().startswith(("light.", "fan."))
        ]
        raw_media = raw.get("media_players") or []
        if isinstance(raw_media, str):
            raw_media = [x.strip() for x in raw_media.split(",") if x.strip()]
        media = [str(m).strip() for m in raw_media if str(m).strip()]
        try:
            c_min = max(1, min(120, int(raw.get("confirm_empty_minutes", default_min))))
        except (TypeError, ValueError):
            c_min = default_min
        return {
            "id": zid,
            "name": name,
            "enabled": bool(raw.get("enabled", True)),
            "camera_entity": cam,
            "occupancy_sensors": list(dict.fromkeys(sensors)),
            "target_entities": list(dict.fromkeys(targets)),
            "media_players": list(dict.fromkeys(media)),
            "confirm_empty_minutes": c_min,
            "vision_verify": bool(raw.get("vision_verify", default_vis)),
        }

    def _auto_derive_camera_occupancy_zones(self) -> list[dict[str, Any]]:
        """Generically derive common-area camera occupancy zones from house_profile.rooms + camera_map (zero hardcoded IDs)."""
        rooms_cfg = (self._sup.config.house_profile or {}).get("rooms") or {}
        cam_map = ((self._sup.config.settings or {}).get("security_vision") or {}).get("camera_map") or {}
        sec_lights = self._exterior_security_lights()
        member_profiles = self._house().get("member_profiles") or {}
        bedroom_ids = {r["room_id"] for r in self._managed_bedrooms()}
        for prof in member_profiles.values():
            if isinstance(prof, dict) and prof.get("room"):
                bedroom_ids.add(str(prof["room"]))

        cam_meta_by_entity: dict[str, tuple[str, dict[str, Any]]] = {}
        for ck, cv in cam_map.items():
            if isinstance(cv, dict) and cv.get("camera"):
                cam_meta_by_entity[str(cv["camera"]).strip()] = (str(ck), cv)

        derived: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for rid, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict) or rid in bedroom_ids:
                continue
            cams = [str(c).strip() for c in (rcfg.get("cameras") or []) if str(c).strip()]
            if not cams:
                continue
            room_lights = [str(e).strip() for e in (rcfg.get("lights") or []) if str(e).strip().startswith("light.")]
            room_fans = [str(e).strip() for e in (rcfg.get("fans") or []) if str(e).strip().startswith("fan.")]
            room_sensors = [str(s).strip() for s in (rcfg.get("sensors") or []) if str(s).strip()]
            room_media = [str(m).strip() for m in (rcfg.get("media_players") or []) if str(m).strip()]

            if len(cams) == 1:
                cam_eid = cams[0]
                ck, cmeta = cam_meta_by_entity.get(cam_eid, (cam_eid.split(".", 1)[-1], {}))
                if cmeta.get("is_public_sidewalk"):
                    continue
                det_light = str(cmeta.get("deterrent_light") or "").strip()
                targets = [
                    e for e in room_lights if (e not in sec_lights or e == det_light)
                ] + room_fans
                if not targets:
                    continue
                person_sensors = [s for s in room_sensors if "person" in s.lower()]
                if not person_sensors:
                    guess = f"binary_sensor.{ck}_person_occupancy"
                    if self._sup.context_engine.get_state(guess) is not None:
                        person_sensors = [guess]
                zid = str(rid)
                if zid in seen_ids:
                    continue
                seen_ids.add(zid)
                derived.append(
                    self._normalize_camera_occupancy_zone(
                        {
                            "id": zid,
                            "name": str(rcfg.get("name") or cmeta.get("label") or zid),
                            "camera_entity": cam_eid,
                            "occupancy_sensors": person_sensors,
                            "target_entities": targets,
                            "media_players": room_media,
                        }
                    )
                )
            else:
                # Multi-camera area (e.g. exterior + garage): only attach non-sidewalk cameras with an explicit room light
                for cam_eid in cams:
                    ck, cmeta = cam_meta_by_entity.get(cam_eid, (cam_eid.split(".", 1)[-1], {}))
                    if cmeta.get("is_public_sidewalk"):
                        continue
                    det_light = str(cmeta.get("deterrent_light") or "").strip()
                    if not det_light or not det_light.startswith("light."):
                        continue
                    targets = [det_light] + room_fans
                    person_sensors = [
                        s for s in room_sensors if "person" in s.lower() and ck.lower() in s.lower()
                    ]
                    if not person_sensors:
                        guess = f"binary_sensor.{ck}_person_occupancy"
                        if self._sup.context_engine.get_state(guess) is not None:
                            person_sensors = [guess]
                    zid = ck
                    if zid in seen_ids:
                        continue
                    seen_ids.add(zid)
                    derived.append(
                        self._normalize_camera_occupancy_zone(
                            {
                                "id": zid,
                                "name": str(cmeta.get("label") or ck),
                                "camera_entity": cam_eid,
                                "occupancy_sensors": person_sensors,
                                "target_entities": targets,
                                "media_players": [],
                            }
                        )
                    )
        return derived

    def get_camera_occupancy_zones(self) -> tuple[list[dict[str, Any]], str]:
        """Return (zones, source) where source is 'custom' (UI/SQLite), 'config' (settings.yaml), or 'auto'."""
        if self._cam_occ_zones_override is not None:
            return [dict(z) for z in self._cam_occ_zones_override], "custom"
        cfg = self._cfg.get("camera_occupancy_auto_off") or {}
        cfg_zones = cfg.get("zones")
        if isinstance(cfg_zones, list) and cfg_zones:
            return [self._normalize_camera_occupancy_zone(z) for z in cfg_zones if isinstance(z, dict)], "config"
        return self._auto_derive_camera_occupancy_zones(), "auto"

    async def _persist_camera_occupancy_zones(self) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            await mem.save_house_profile(
                CAMERA_OCCUPANCY_ZONES_STORAGE_KEY,
                {"zones": self._cam_occ_zones_override or []},
            )
        except Exception as exc:
            logger.debug("Could not persist camera occupancy zones: %s", exc)

    async def upsert_camera_occupancy_zone(self, payload: dict[str, Any]) -> dict[str, Any]:
        zones, _ = self.get_camera_occupancy_zones()
        norm = self._normalize_camera_occupancy_zone(payload)
        if not norm["camera_entity"] and not norm["occupancy_sensors"]:
            raise ValueError("Cần chọn ít nhất Camera hoặc Cảm biến phát hiện người cho khu vực.")
        if not norm["target_entities"]:
            raise ValueError("Cần chọn ít nhất 1 đèn (light.*) hoặc quạt (fan.*) cần tự tắt.")
        updated = False
        new_list: list[dict[str, Any]] = []
        for z in zones:
            if z["id"] == norm["id"]:
                new_list.append(norm)
                updated = True
            else:
                new_list.append(z)
        if not updated:
            new_list.append(norm)
        self._cam_occ_zones_override = new_list
        self._cam_occ_empty_since.pop(norm["id"], None)
        self._cam_occ_handled.pop(norm["id"], None)
        await self._persist_camera_occupancy_zones()
        return norm

    async def delete_camera_occupancy_zone(self, zone_id: str) -> bool:
        zones, _ = self.get_camera_occupancy_zones()
        new_list = [z for z in zones if z["id"] != zone_id]
        if len(new_list) == len(zones):
            raise ValueError(f"Không tìm thấy khu vực '{zone_id}'")
        self._cam_occ_zones_override = new_list
        self._cam_occ_empty_since.pop(zone_id, None)
        self._cam_occ_handled.pop(zone_id, None)
        self._cam_occ_last_vision.pop(zone_id, None)
        await self._persist_camera_occupancy_zones()
        return True

    def _zone_sensor_status(self, sensors: list[str]) -> tuple[bool, bool]:
        """Return (any_occupied, has_valid_online_sensor)."""
        any_occ = False
        valid_online = False
        for s in sensors:
            st = str((self._sup.context_engine.get_state(s) or {}).get("state", "unknown")).lower()
            if st in ("on", "home", "detected", "true"):
                any_occ = True
                valid_online = True
            elif st in ("off", "not_home", "clear", "false"):
                valid_online = True
        return any_occ, valid_online

    async def _verify_zone_with_camera_vision(self, zone: dict[str, Any]) -> dict[str, Any]:
        cam_eid = str(zone.get("camera_entity") or "").strip()
        if not cam_eid:
            return {"verified": False, "has_person": False, "confidence": 0.0, "description": "Chưa gán camera"}
        try:
            img_bytes = await self._sup.ha_rest.get_camera_snapshot(cam_eid)
        except Exception as exc:
            logger.debug("Camera snapshot failed for occupancy zone %s (%s): %s", zone["id"], cam_eid, exc)
            return {
                "verified": False,
                "has_person": False,
                "confidence": 0.0,
                "description": f"Không chụp được ảnh từ {cam_eid}",
                "error": str(exc),
            }
        media_playing = any(
            str((self._sup.context_engine.get_state(m) or {}).get("state", "")).lower() == "playing"
            for m in (zone.get("media_players") or [])
        )
        res = await self._sup.ai_brain.check_room_occupancy_image(
            camera_key=zone["id"],
            image_bytes=img_bytes,
            area_name=zone["name"],
            media_playing=media_playing,
        )
        self._cam_occ_last_vision[zone["id"]] = {
            "ts": time.time(),
            "verified": bool(res.get("verified")),
            "has_person": bool(res.get("has_person")),
            "confidence": float(res.get("confidence", 0.0)),
            "description": str(res.get("description") or ""),
            "provider_used": str(res.get("provider_used") or ""),
            "model_used": str(res.get("model_used") or ""),
            "used_fallback": res.get("used_fallback"),
        }
        return res

    async def check_camera_occupancy_zone_now(self, zone_id: str, *, execute_if_empty: bool = False) -> dict[str, Any]:
        """Manually inspect a camera occupancy zone right now (for Web UI test button)."""
        zones, _ = self.get_camera_occupancy_zones()
        zone = next((z for z in zones if z["id"] == zone_id), None)
        if not zone:
            raise ValueError(f"Không tìm thấy khu vực '{zone_id}'")
        sensor_occ, sensor_online = self._zone_sensor_status(zone.get("occupancy_sensors") or [])
        active_eids = [
            e
            for e in (zone.get("target_entities") or [])
            if str((self._sup.context_engine.get_state(e) or {}).get("state", "off")).lower()
            not in ("off", "unavailable", "unknown")
        ]
        vision = await self._verify_zone_with_camera_vision(zone) if zone.get("camera_entity") else None
        is_occupied = sensor_occ or bool((vision or {}).get("verified") and (vision or {}).get("has_person"))
        turned_off: list[str] = []
        if execute_if_empty and not is_occupied and active_eids:
            if (vision and vision.get("verified") and not vision.get("has_person")) or (not vision and sensor_online):
                turned_off = await self._turn_off_zone_targets(
                    zone,
                    active_eids,
                    now_dt=datetime.datetime.now(),
                    mins=0,
                    vision_desc=(vision or {}).get("description", ""),
                    vision_meta=vision,
                )
        return {
            "zone_id": zone_id,
            "name": zone["name"],
            "sensor_occupied": sensor_occ,
            "sensor_online": sensor_online,
            "vision": vision,
            "is_occupied": is_occupied,
            "active_entities": active_eids,
            "turned_off": turned_off,
        }

    async def _turn_off_zone_targets(
        self,
        zone: dict[str, Any],
        active_eids: list[str],
        *,
        now_dt: datetime.datetime | None,
        mins: int,
        vision_desc: str = "",
        vision_meta: dict[str, Any] | None = None,
    ) -> list[str]:
        actions: list[ProposedAction] = []
        reason_txt = (
            f"Camera {zone['name']} xác nhận không có người"
            + (f" hơn {mins} phút" if mins > 0 else "")
            + " nên em tắt giúp cho tiết kiệm điện ạ."
        )
        for eid in active_eids:
            domain = eid.split(".", 1)[0]
            if domain not in ("light", "fan"):
                continue
            actions.append(
                ProposedAction(
                    domain=domain,
                    service="turn_off",
                    entity_id=eid,
                    reason=reason_txt,
                    manager="butler_camera_occupancy",
                    expected_state="off",
                )
            )
        if not actions:
            return []

        vm = vision_meta if isinstance(vision_meta, dict) and vision_meta.get("provider_used") else None
        ai_meta = (
            {
                "provider": str(vm.get("provider_used") or ""),
                "model": str(vm.get("model_used") or ""),
                "used_fallback": bool(vm.get("used_fallback", False)),
            }
            if vm
            else None
        )

        turned_off: list[str] = []
        exec_dicts: list[dict[str, Any]] = []
        if self._sup.current_mode in ("stage2_basic", "full_auto"):
            gate_out = await self._sup._dispatch_preset_from_utilities(
                self,
                actions,
                summary=f"[{zone['name']}] Tắt điện khu vực trống theo camera",
                reason=reason_txt,
                ai_meta=ai_meta,
            )
            exec_res = gate_out["exec_results"]
            exec_dicts.extend(r.to_dict() for r in exec_res)
            turned_off.extend(r.entity_id for r in exec_res if r.allowed and r.executed and r.entity_id)

        mem = getattr(self._sup, "memory_engine", None)
        if mem is not None and hasattr(mem, "log_decision"):
            await mem.log_decision(
                {
                    "manager": "butler_camera_occupancy",
                    "summary": f"[{zone['name']}] Camera xác nhận khu vực trống"
                    + (f" ({vision_desc})" if vision_desc else "")
                    + f" → tắt {len(turned_off) or len(actions)} thiết bị.",
                    "risk_level": "low",
                    "no_action_needed": False,
                    "provider_used": ai_meta["provider"] if ai_meta else "",
                    "model_used": ai_meta["model"] if ai_meta else "",
                    "used_fallback": ai_meta["used_fallback"] if ai_meta else None,
                    "actions": [
                        {
                            "domain": a.domain,
                            "service": a.full_service,
                            "entity_id": a.entity_id,
                            "data": dict(a.data or {}),
                            "reason": a.reason,
                            "expected_state": a.expected_state,
                        }
                        for a in actions
                    ],
                    "execution": exec_dicts,
                }
            )

        if turned_off:
            names = [self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e for e in turned_off]
            if self._sup.notifier is not None:
                dur_part = f" hơn {mins} phút" if mins > 0 else ""
                await self._sup.notifier.send(
                    title=f"💡 Quản gia tắt thiết bị khu vực {zone['name']}",
                    message=(
                        f"Dạ em kiểm tra camera {zone['name']} không thấy có người{dur_part} "
                        f"nên em đã tắt giúp: {', '.join(names)} cho tiết kiệm điện ạ."
                    ),
                    scenario="camera_occupancy_auto_off",
                    required_substrings=[zone["name"], *names],
                    now_dt=now_dt,
                )
        elif self._sup.current_mode == "readonly" and self._sup.notifier is not None:
            names = [self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e for e in active_eids]
            await self._sup.notifier.send(
                title=f"💡 {zone['name']} đang trống nhưng còn bật thiết bị",
                message=(
                    f"Dạ em thấy khu vực {zone['name']} không có người hơn {max(1, mins)} phút "
                    f"nhưng vẫn đang bật: {', '.join(names)}. Gia đình kiểm tra tắt giúp em nhé ạ!"
                ),
                scenario="camera_occupancy_warn",
                required_substrings=[zone["name"], *names],
                now_dt=now_dt,
            )
        return turned_off

    async def _check_camera_occupancy_auto_off(
        self,
        now_ts: float,
        now_dt: datetime.datetime | None = None,
    ) -> dict[str, list[str]]:
        cfg = self._cfg.get("camera_occupancy_auto_off") or {}
        recheck_sec = max(60.0, float(cfg.get("recheck_if_occupied_minutes", 5)) * 60.0)
        zones, _ = self.get_camera_occupancy_zones()
        results_by_zone: dict[str, list[str]] = {}

        for zone in zones:
            zid = zone["id"]
            if not zone.get("enabled", True):
                self._cam_occ_empty_since[zid] = None
                self._cam_occ_handled[zid] = False
                continue

            active_eids = [
                e
                for e in (zone.get("target_entities") or [])
                if str((self._sup.context_engine.get_state(e) or {}).get("state", "off")).lower()
                not in ("off", "unavailable", "unknown")
            ]
            # Zero CPU / zero Vision calls when all target lights/fans in this zone are already OFF
            if not active_eids:
                self._cam_occ_empty_since[zid] = None
                self._cam_occ_handled[zid] = False
                continue

            sensors = zone.get("occupancy_sensors") or []
            sensor_occ, sensor_online = self._zone_sensor_status(sensors)
            if sensor_occ:
                self._cam_occ_empty_since[zid] = None
                self._cam_occ_handled[zid] = False
                continue

            # If sensor-only mode (no camera Vision) and sensors are offline/unavailable, never blindly turn off!
            vision_enabled = bool(zone.get("vision_verify", True)) and bool(zone.get("camera_entity"))
            if not vision_enabled and not sensor_online:
                self._cam_occ_empty_since[zid] = None
                continue

            delay_sec = max(60.0, float(zone.get("confirm_empty_minutes", 10)) * 60.0)
            since = self._cam_occ_empty_since.get(zid)
            if since is None:
                self._cam_occ_empty_since[zid] = now_ts
                continue

            if (now_ts - since) < delay_sec:
                continue

            if self._cam_occ_handled.get(zid):
                continue

            vision_desc = ""
            vision_res: dict[str, Any] | None = None
            if vision_enabled:
                vis = await self._verify_zone_with_camera_vision(zone)
                vision_res = vis
                if vis.get("verified"):
                    if vis.get("has_person"):
                        # Camera sees someone sitting/standing still -> DO NOT turn off; wait recheck_sec before checking again
                        self._cam_occ_empty_since[zid] = now_ts - max(0.0, delay_sec - recheck_sec)
                        logger.info(
                            "Camera occupancy [%s]: AI Vision detected person (%s) — keeping %s ON",
                            zone["name"],
                            vis.get("description", ""),
                            active_eids,
                        )
                        continue
                    vision_desc = str(vis.get("description") or "")
                else:
                    # Vision unavailable: only fall back to turning off if an online occupancy sensor confirmed empty
                    if not sensor_online:
                        self._cam_occ_empty_since[zid] = now_ts - max(0.0, delay_sec - recheck_sec)
                        continue

            self._cam_occ_handled[zid] = True
            mins = max(1, int(round(delay_sec / 60.0)))
            turned_off = await self._turn_off_zone_targets(
                zone,
                active_eids,
                now_dt=now_dt,
                mins=mins,
                vision_desc=vision_desc,
                vision_meta=vision_res,
            )
            if not turned_off and self._sup.current_mode == "full_auto":
                # Blocked by policy/context guard (e.g. recently_occupied grace window):
                # recheck after recheck_sec instead of locking out forever
                self._cam_occ_handled[zid] = False
                self._cam_occ_empty_since[zid] = now_ts - max(0.0, delay_sec - recheck_sec)
            results_by_zone[zid] = turned_off or active_eids

        return results_by_zone

    def get_camera_occupancy_status(self) -> list[dict[str, Any]]:
        zones, source = self.get_camera_occupancy_zones()
        now_ts = time.time()
        out: list[dict[str, Any]] = []
        for z in zones:
            zid = z["id"]
            sensor_occ, sensor_online = self._zone_sensor_status(z.get("occupancy_sensors") or [])
            active_names: list[str] = []
            for eid in z.get("target_entities") or []:
                st = str((self._sup.context_engine.get_state(eid) or {}).get("state", "off")).lower()
                if st not in ("off", "unavailable", "unknown"):
                    nm = self._sup.notifier.resolve_device_name(eid) if self._sup.notifier else eid
                    active_names.append(nm)
            since = self._cam_occ_empty_since.get(zid)
            empty_min = int((now_ts - since) // 60) if (since is not None and active_names) else 0
            target_names = [
                self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e
                for e in (z.get("target_entities") or [])
            ]
            out.append(
                {
                    **z,
                    "source": source,
                    "target_names": target_names,
                    "active_devices": active_names,
                    "sensor_occupied": sensor_occ if sensor_online else None,
                    "empty_minutes": empty_min,
                    "last_vision": self._cam_occ_last_vision.get(zid),
                }
            )
        return out

    # --- 4b. Smart Away Mode ---
    async def _check_away_mode(self, now_ts: float, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        home, away, unknown = self._family_members_status(snapshot)
        all_away = len(home) == 0 and len(unknown) == 0 and len(away) > 0

        if not all_away:
            if self._away_mode_active:
                logger.info("Family member returned home (%s); exiting Away Mode.", ", ".join(home))
            self._away_since = None
            self._away_mode_active = False
            self._away_handled = False
            return None

        if self._away_since is None:
            self._away_since = now_ts
            return None

        cfg = self._cfg.get("away_mode") or {}
        delay_sec = float(cfg.get("confirm_away_minutes", 15)) * 60.0
        if (now_ts - self._away_since) < delay_sec:
            return None

        self._away_mode_active = True
        if self._away_handled:
            return None
        self._away_handled = True

        guest_protected = self._guest_protected_entities()
        guest_rooms = self._guest_room_names()
        sec_lights = self._exterior_security_lights()

        actions: list[ProposedAction] = []
        active_devs = snapshot.get("active_devices") or []
        allow_climate = self._sup.current_mode == "full_auto"
        for dev in active_devs:
            eid = str(dev.get("entity_id", ""))
            if eid in guest_protected:
                continue
            if eid.startswith("light.") and eid not in sec_lights:
                actions.append(
                    ProposedAction(
                        domain="light",
                        service="turn_off",
                        entity_id=eid,
                        reason="Cả nhà đã đi vắng hơn 15 phút nên em tắt giúp cho tiết kiệm điện ạ.",
                        manager="butler_away",
                        expected_state="off",
                    )
                )
            elif eid.startswith("fan."):
                actions.append(
                    ProposedAction(
                        domain="fan",
                        service="turn_off",
                        entity_id=eid,
                        reason="Cả nhà đã đi vắng hơn 15 phút nên em tắt quạt giúp ạ.",
                        manager="butler_away",
                        expected_state="off",
                    )
                )
            elif eid.startswith("climate.") and allow_climate:
                actions.append(
                    ProposedAction(
                        domain="climate",
                        service="turn_off",
                        entity_id=eid,
                        reason="Cả nhà đã đi vắng hơn 15 phút nên em tắt điều hòa giúp ạ.",
                        manager="butler_away",
                        expected_state="off",
                    )
                )

        turned_off: list[str] = []
        if actions and bool(cfg.get("auto_turn_off_indoor", True)) and self._sup.current_mode in ("stage2_basic", "full_auto"):
            gate_out = await self._sup._dispatch_preset_from_utilities(
                self,
                actions,
                summary="Chế độ cả nhà đi vắng — tắt thiết bị trong nhà",
                reason="Cả nhà đã đi vắng hơn 15 phút",
            )
            results = gate_out["exec_results"]
            turned_off.extend(r.entity_id for r in results if r.allowed and r.executed and r.entity_id)

        open_doors = self._open_exterior_doors()
        lock_eid = self._main_lock_entity()
        lock_st = (self._sup.context_engine.get_state(lock_eid) or {}).get("state") if lock_eid else None
        unlocked = lock_st is not None and lock_st not in ("locked", "unknown", "unavailable")

        notes: list[str] = ["Em đã bật chế độ vắng nhà và tăng cường cảnh giác camera cả ban ngày ạ."]
        if guest_rooms:
            notes.append(f"Giữ nguyên điện cho phòng đang có khách: {', '.join(guest_rooms)}.")
        if turned_off:
            names = [self._sup.notifier.resolve_device_name(e) if self._sup.notifier else e for e in turned_off]
            notes.append(f"Đã tắt giúp thiết bị quên tắt: {', '.join(names)}.")
        if unlocked:
            notes.append("⚠️ Khóa cửa chính hiện chưa khóa!")
        if open_doors:
            notes.append(f"⚠️ Cửa ngoài vẫn đang mở: {', '.join(open_doors)}.")

        if self._sup.notifier is not None:
            await self._sup.notifier.send(
                title="🏡 Quản gia bật chế độ Cả nhà đi vắng",
                message="Dạ em thấy cả nhà đều đã ra ngoài hơn 15 phút.\n• " + "\n• ".join(notes),
                scenario="away_mode",
                required_substrings=list(open_doors) + list(guest_rooms),
                mirror_tts=False,
            )
        return {"turned_off": turned_off, "open_doors": open_doors, "unlocked": unlocked, "guest_rooms": guest_rooms}

    # --- 5. Solar Surplus Advisor ---
    async def _check_solar_surplus(
        self,
        now_dt: datetime.datetime,
        now_ts: float,
        snapshot: dict[str, Any],
    ) -> bool:
        cfg = self._cfg.get("solar_surplus") or {}
        start_h = int(cfg.get("start_hour", 9))
        end_h = int(cfg.get("end_hour", 15))
        if not (start_h <= now_dt.hour < end_h):
            self._solar_surplus_since = None
            return False

        today = now_dt.strftime("%Y-%m-%d")
        if self._last_solar_surplus_date == today:
            return False

        es = snapshot.get("energy_summary") or {}
        pv_w = self._power_watts(es, "pv_total_power")
        soc = self._safe_float((es.get("battery_soc") or {}).get("state"))
        load_w = self._power_watts(es, "load_power")
        if pv_w is None or soc is None or load_w is None:
            self._solar_surplus_since = None
            return False

        min_pv = float(cfg.get("min_pv_w", 3500))
        min_soc = float(cfg.get("min_soc_pct", 85))
        max_load = float(cfg.get("max_load_w", 1200))
        sustain_sec = float(cfg.get("sustain_minutes", 5)) * 60.0

        if pv_w >= min_pv and soc >= min_soc and load_w <= max_load:
            if self._solar_surplus_since is None:
                self._solar_surplus_since = now_ts
                return False
            if (now_ts - self._solar_surplus_since) >= sustain_sec:
                self._last_solar_surplus_date = today
                ev_name = str(self._energy_cfg().get("ev") or self._energy_cfg().get("ev_name") or "").strip()
                ev_hint = f"cắm sạc xe {ev_name}, " if ev_name else ""
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="☀️ Trời đang dư điện mặt trời",
                        message=(
                            f"Dạ trời đang nắng rất tốt (điện mặt trời {pv_w / 1000:.2f} kW, pin lưu trữ đã đạt {int(round(soc))}%, "
                            f"tải nhà chỉ {int(round(load_w))} W).\n"
                            f"Lúc này rất đẹp để {ev_hint}chạy máy giặt hoặc bật bình nước nóng tận dụng điện sạch miễn phí ạ!"
                        ),
                        scenario="solar_surplus",
                        required_substrings=[ev_name] if ev_name else None,
                        now_dt=now_dt,
                    )
                return True
        else:
            self._solar_surplus_since = None
        return False

    # --- 6. Battery SOC Alerts ---
    async def _check_battery_alerts(
        self,
        now_dt: datetime.datetime,
        snapshot: dict[str, Any],
    ) -> list[str]:
        es = snapshot.get("energy_summary") or {}
        soc = self._safe_float((es.get("battery_soc") or {}).get("state"))
        if soc is None:
            return []

        cfg = self._cfg.get("battery_alerts") or {}
        full_soc = float(cfg.get("full_soc_pct", 99.5))
        full_reset_soc = float(cfg.get("full_reset_soc_pct", 94.0))
        low_soc = float(cfg.get("low_soc_pct", 20.0))
        low_reset_soc = float(cfg.get("low_reset_soc_pct", 26.0))
        critical_soc = float(cfg.get("critical_soc_pct", 15.0))
        critical_reset_soc = float(cfg.get("critical_reset_soc_pct", 22.0))
        evening_min_soc = float(cfg.get("evening_min_soc_pct", 60.0))
        evening_fast_drop_soc = float(cfg.get("evening_fast_drop_soc_pct", 45.0))

        check_h, check_m = self._parse_hhmm(cfg.get("evening_check_time"), (17, 0))
        notify_h, notify_m = self._parse_hhmm(cfg.get("evening_notify_time"), (19, 0))
        cur_min = now_dt.hour * 60 + now_dt.minute
        check_min = check_h * 60 + check_m
        notify_min = notify_h * 60 + notify_m
        today = now_dt.strftime("%Y-%m-%d")

        pv_w = self._power_watts(es, "pv_total_power")
        load_w = self._power_watts(es, "load_power")
        offgrid_eid = str(self._energy_keys().get("offgrid_shed") or "").strip()
        offgrid_on = (
            bool(offgrid_eid)
            and str((self._sup.context_engine.get_state(offgrid_eid) or {}).get("state", "off")).lower() == "on"
        )
        soc_txt = f"{int(round(soc))}%" if abs(soc - round(soc)) < 0.05 else f"{soc:.1f}%"
        load_txt = f"{int(round(load_w))} W" if load_w is not None else "-- W"
        ev_name = str(self._energy_cfg().get("ev") or self._energy_cfg().get("ev_name") or "").strip()
        ev_tail = f" hoặc cắm sạc xe {ev_name}" if ev_name else ""

        fired: list[str] = []
        dirty = False

        if soc >= full_soc:
            if not self._bat_full_latched:
                self._bat_full_latched = True
                dirty = True
                fired.append("full")
                if pv_w is not None and pv_w >= 1000:
                    msg = (
                        f"Dạ pin lưu trữ đã sạc đầy {soc_txt} (mặt trời đang thu {pv_w / 1000:.2f} kW, tải nhà {load_txt}).\n"
                        f"Gia đình có thể tận dụng điện mặt trời để chạy máy giặt, bật bình nước nóng{ev_tail} ạ!"
                    )
                else:
                    msg = f"Dạ pin lưu trữ đã sạc đầy {soc_txt} (tải nhà hiện {load_txt}) ạ!"
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="🔋 Pin lưu trữ đã sạc đầy",
                        message=msg,
                        scenario="battery_full",
                        required_substrings=[soc_txt],
                        now_dt=now_dt,
                    )
        elif soc <= full_reset_soc and self._bat_full_latched:
            self._bat_full_latched = False
            dirty = True

        if soc <= low_soc:
            if not self._bat_low_latched:
                self._bat_low_latched = True
                dirty = True
                fired.append("low")
                if offgrid_on:
                    msg = (
                        f"Dạ nhà đang mất điện lưới và pin lưu trữ chỉ còn {soc_txt} (tải nhà {load_txt}). "
                        f"Gia đình tắt bớt thiết bị công suất lớn ngay để giữ điện duy trì nhé ạ!"
                    )
                else:
                    msg = (
                        f"Dạ pin lưu trữ chỉ còn {soc_txt} (tải nhà {load_txt}), hệ thống sắp/đang chuyển sang điện lưới. "
                        f"Gia đình hạn chế bật thêm thiết bị công suất lớn giúp em nhé ạ!"
                    )
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="🪫 Pin lưu trữ đang yếu",
                        message=msg,
                        scenario="battery_low",
                        required_substrings=[soc_txt],
                        mirror_tts=not offgrid_on,
                        now_dt=now_dt,
                    )
                if offgrid_on:
                    await self.speak_google_home(
                        f"Chú ý, pin lưu trữ chỉ còn {int(round(soc))} phần trăm trong lúc mất điện lưới, mọi người vui lòng giảm tải ngay ạ.",
                        now_dt=now_dt,
                        priority=True,
                        scenario="battery_low",
                        required_substrings=[f"{int(round(soc))} phần trăm"],
                    )
        elif soc >= low_reset_soc and self._bat_low_latched:
            self._bat_low_latched = False
            dirty = True

        if soc <= critical_soc:
            if not self._bat_critical_latched:
                self._bat_critical_latched = True
                dirty = True
                fired.append("critical")
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="🚨 Pin lưu trữ sắp cạn",
                        message=(
                            f"Dạ pin lưu trữ đã tụt xuống mức rất thấp ({soc_txt}, tải nhà {load_txt}). "
                            f"Gia đình kiểm tra tắt các thiết bị tiêu thụ lớn để bảo vệ pin giúp em nhé ạ!"
                        ),
                        scenario="battery_critical",
                        required_substrings=[soc_txt],
                        mirror_tts=False,
                        now_dt=now_dt,
                    )
                await self.speak_google_home(
                    f"Chú ý, pin lưu trữ chỉ còn {int(round(soc))} phần trăm, mọi người vui lòng hạn chế thiết bị công suất lớn để bảo vệ pin ạ.",
                    now_dt=now_dt,
                    priority=True,
                    scenario="battery_critical",
                    required_substrings=[f"{int(round(soc))} phần trăm"],
                )
        elif soc >= critical_reset_soc and self._bat_critical_latched:
            self._bat_critical_latched = False
            dirty = True

        if check_min <= cur_min <= (check_min + 45):
            if self._bat_evening_insufficient_date != today and soc < evening_min_soc:
                self._bat_evening_insufficient_date = today
                self._bat_evening_soc_at_check = soc
                dirty = True

        if notify_min <= cur_min <= (notify_min + 45):
            if self._bat_evening_warned_date != today and (
                self._bat_evening_insufficient_date == today or soc < evening_min_soc
            ):
                self._bat_evening_warned_date = today
                dirty = True
                fired.append("evening_insufficient")
                at_17_note = (
                    f" (lúc 17h đạt {int(round(self._bat_evening_soc_at_check))}%)"
                    if self._bat_evening_insufficient_date == today and self._bat_evening_soc_at_check is not None
                    else ""
                )
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="⚠️ Pin lưu trữ không đủ dùng cho buổi tối",
                        message=(
                            f"Dạ pin lưu trữ hiện còn {soc_txt}{at_17_note}, không đủ dùng trọn buổi tối (tải nhà {load_txt}). "
                            f"Gia đình hạn chế sử dụng các thiết bị công suất lớn để tránh phát sinh tiền điện lưới nhé ạ!"
                        ),
                        scenario="battery_evening",
                        required_substrings=[soc_txt],
                        mirror_tts=False,
                        now_dt=now_dt,
                    )
                await self.speak_google_home(
                    "Thông báo. Pin lưu trữ không đủ dùng cho buổi tối. Đề nghị mọi người hạn chế sử dụng các thiết bị điện công suất lớn để tránh phát sinh tiền điện ạ.",
                    now_dt=now_dt,
                    scenario="battery_evening",
                    required_substrings=["không đủ dùng cho buổi tối"],
                )

        elif (notify_min + 45) < cur_min <= (21 * 60 + 30):
            if self._bat_evening_warned_date != today and low_soc < soc < evening_fast_drop_soc:
                self._bat_evening_warned_date = today
                dirty = True
                fired.append("evening_insufficient")
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title="⚠️ Pin lưu trữ buổi tối đang tụt nhanh",
                        message=(
                            f"Dạ buổi tối mới đến {now_dt.strftime('%H:%M')} mà pin lưu trữ chỉ còn {soc_txt} (tải nhà {load_txt}), "
                            f"có thể không đủ dùng qua đêm. Gia đình hạn chế tải lớn để tiết kiệm điện lưới nhé ạ!"
                        ),
                        scenario="battery_evening_fast_drop",
                        required_substrings=[soc_txt],
                        now_dt=now_dt,
                    )

        if dirty:
            await self._persist_battery_state()
        return fired

    # --- 7. Smart Indoor Sun-Shading Curtains (dynamic list, NOT for rain!) ---
    async def _check_smart_curtain(self, now_dt: datetime.datetime) -> str | None:
        curtains = self._routines_cfg().get("curtains") or []
        if not curtains:
            return None

        cfg = self._cfg.get("smart_curtain") or {}
        today = now_dt.strftime("%Y-%m-%d")
        cur_min = now_dt.hour * 60 + now_dt.minute
        self._curtain_done_slots = {s for s in self._curtain_done_slots if s.startswith(today + ":")}
        last_executed_slot: str | None = None

        for idx, ccfg in enumerate(curtains):
            if not isinstance(ccfg, dict) or not ccfg.get("entity_id"):
                continue
            entity_id = str(ccfg["entity_id"]).strip()
            projector_id = str(ccfg.get("projector_entity") or "").strip()
            room_id = str(ccfg.get("room_id") or "").strip()
            schedule = [
                ("open_morning", str(ccfg.get("open_morning") or cfg.get("open_morning") or "08:00"), (8, 0), "open_cover"),
                ("close_noon", str(ccfg.get("close_noon") or cfg.get("close_noon") or "12:00"), (12, 0), "close_cover"),
                ("open_afternoon", str(ccfg.get("open_afternoon") or cfg.get("open_afternoon") or "16:00"), (16, 0), "open_cover"),
                ("close_evening", str(ccfg.get("close_evening") or cfg.get("close_evening") or "18:00"), (18, 0), "close_cover"),
            ]

            for slot_name, time_str, default_hm, service in schedule:
                if not time_str:
                    continue
                slot_key = f"{today}:{idx}:{slot_name}"
                if slot_key in self._curtain_done_slots:
                    continue
                th, tm = self._parse_hhmm(time_str, default_hm)
                target_min = th * 60 + tm
                if cur_min < target_min:
                    continue
                if cur_min > target_min + 20:
                    self._curtain_done_slots.add(slot_key)
                    continue

                self._curtain_done_slots.add(slot_key)
                if self._sup.current_mode not in ("stage2_basic", "full_auto"):
                    continue

                if service == "open_cover":
                    if projector_id:
                        proj_st = str((self._sup.context_engine.get_state(projector_id) or {}).get("state", "")).lower()
                        if proj_st == "playing":
                            continue
                    if slot_name == "open_morning" and room_id and self._room_guests.get(room_id, False):
                        continue

                cur_st = str((self._sup.context_engine.get_state(entity_id) or {}).get("state", "")).lower()
                if (service == "open_cover" and cur_st in ("open", "opening")) or (
                    service == "close_cover" and cur_st in ("closed", "closing")
                ):
                    continue

                reason_map = {
                    "open_morning": f"Mở rèm sáng đón ánh sáng tự nhiên ({time_str}).",
                    "close_noon": f"Đóng rèm che nắng trưa giữ mát phòng ({time_str}).",
                    "open_afternoon": f"Mở rèm chiều khi nắng đã dịu ({time_str}).",
                    "close_evening": f"Đóng rèm buổi tối giữ riêng tư ({time_str}).",
                }
                action = ProposedAction(
                    domain="cover",
                    service=service,
                    entity_id=entity_id,
                    reason=reason_map[slot_name],
                    manager="butler_curtain",
                    expected_state="open" if service == "open_cover" else "closed",
                )
                gate_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    [action],
                    summary=f"Rèm tự động ({slot_name})",
                    reason=reason_map[slot_name],
                )
                results = gate_out["exec_results"]
                if any(r.allowed and r.executed for r in results):
                    last_executed_slot = slot_name
        return last_executed_slot

    # --- 8. Morning AC Off (06:00, dynamic climates, respects Guest Mode) ---
    async def _check_morning_ac_off(self, now_dt: datetime.datetime) -> list[str]:
        cfg = self._cfg.get("morning_ac_off") or {}
        th, tm = self._parse_hhmm(cfg.get("time"), (6, 0))
        today = now_dt.strftime("%Y-%m-%d")
        if self._last_morning_ac_off_date == today:
            return []
        cur_min = now_dt.hour * 60 + now_dt.minute
        target_min = th * 60 + tm
        if cur_min < target_min:
            return []
        if cur_min > target_min + 20:
            self._last_morning_ac_off_date = today
            return []

        self._last_morning_ac_off_date = today
        if self._sup.current_mode != "full_auto":
            return []

        ac_entities = [str(e).strip() for e in (self._routines_cfg().get("morning_ac_entities") or []) if str(e).strip()]
        if not ac_entities:
            # Auto-collect all climate.* configured across rooms
            for rcfg in ((self._sup.config.house_profile or {}).get("rooms") or {}).values():
                if isinstance(rcfg, dict):
                    for ceid in rcfg.get("climates") or []:
                        if str(ceid).strip() and str(ceid).strip() not in ac_entities:
                            ac_entities.append(str(ceid).strip())
        if not ac_entities:
            return []

        guest_protected = self._guest_protected_entities()
        actions: list[ProposedAction] = []
        for eid in ac_entities:
            if eid in guest_protected:
                continue
            st = str((self._sup.context_engine.get_state(eid) or {}).get("state", "")).lower()
            if st in ("cool", "dry"):
                actions.append(
                    ProposedAction(
                        domain="climate",
                        service="turn_off",
                        entity_id=eid,
                        reason=f"Đến {cfg.get('time', '06:00')} sáng, tắt điều hòa đang chạy cool/dry để tiết kiệm điện ạ.",
                        manager="butler_morning_ac",
                        expected_state="off",
                    )
                )
        if not actions:
            return []
        gate_out = await self._sup._dispatch_preset_from_utilities(
            self,
            actions[:5],
            summary="Tắt điều hòa buổi sáng theo lịch",
            reason=f"Đến {cfg.get('time', '06:00')} sáng, tắt điều hòa đang chạy cool/dry",
        )
        results = gate_out["exec_results"]
        return [r.entity_id for r in results if r.allowed and r.executed and r.entity_id]

    # --- 9. Morning Routines (weather, holiday, custom reminders, rain forecast) ---
    async def _check_morning_routines(self, now_dt: datetime.datetime, now_ts: float) -> list[str]:
        cfg = self._cfg.get("morning_routines") or {}
        today = now_dt.strftime("%Y-%m-%d")
        cur_min = now_dt.hour * 60 + now_dt.minute
        fired: list[str] = []

        # 9a. Morning Weather Briefing (rich broadcast: temp, humidity, wind, AQI/PM2.5, UV, rain & plant/outdoor care)
        weather_eid = self._weather_entity()
        if weather_eid:
            w_h, w_m = self._parse_hhmm(cfg.get("weather_time"), (6, 20))
            w_min = w_h * 60 + w_m
            if self._last_morning_weather_date != today and cur_min >= w_min:
                self._last_morning_weather_date = today
                if cur_min <= w_min + 25:
                    briefing = self.build_morning_weather_briefing(now_dt=now_dt)
                    spoken = await self.speak_google_home(
                        briefing["tts_message"],
                        now_dt=now_dt,
                        skip_if_playing=True,
                        scenario="morning_weather",
                        required_substrings=["Chào buổi sáng"],
                    )
                    if spoken:
                        fired.append("morning_weather")
                    if bool(cfg.get("send_zalo_weather", False)) and self._sup.notifier is not None:
                        sent_w = await self._sup.notifier.send(
                            title="🌤️ Dự báo thời tiết sáng nay",
                            message=briefing["zalo_message"],
                            scenario="morning_weather_zalo",
                            mirror_tts=False,
                            now_dt=now_dt,
                        )
                        if sent_w and "morning_weather_zalo" not in fired:
                            fired.append("morning_weather_zalo")

        # 9b. Holiday / Calendar Reminder
        cal_eid = str(self._routines_cfg().get("calendar_holiday") or "").strip()
        if cal_eid:
            h_h, h_m = self._parse_hhmm(cfg.get("holiday_time"), (6, 50))
            h_min = h_h * 60 + h_m
            if self._last_holiday_check_date != today and cur_min >= h_min:
                self._last_holiday_check_date = today
                if cur_min <= h_min + 25:
                    cal = self._sup.context_engine.get_state(cal_eid) or {}
                    cal_attrs = cal.get("attributes") or {}
                    start_raw = str(cal_attrs.get("start_time") or "").strip()
                    event_msg = str(cal_attrs.get("message") or "").strip()
                    if start_raw and event_msg:
                        try:
                            st_dt = datetime.datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                            if st_dt.tzinfo is not None:
                                local_tz = now_dt.tzinfo or datetime.datetime.now().astimezone().tzinfo
                                st_local = st_dt.astimezone(local_tz)
                            else:
                                st_local = st_dt
                            tomorrow_date = now_dt.date() + datetime.timedelta(days=1)
                            if st_local.date() == tomorrow_date:
                                if self._sup.notifier is not None:
                                    await self._sup.notifier.send(
                                        title="📅 Nhắc lịch ngày mai",
                                        message=f"Dạ ngày mai là {event_msg} ạ!",
                                        scenario="holiday",
                                        required_substrings=[event_msg],
                                        mirror_tts=False,
                                        now_dt=now_dt,
                                    )
                                await self.speak_google_home(
                                    f"Thông báo, mai là {event_msg.replace('/', ' tháng ')}!",
                                    now_dt=now_dt,
                                    skip_if_playing=True,
                                    scenario="holiday",
                                    required_substrings=[event_msg.replace("/", " tháng ")],
                                )
                                fired.append("holiday_reminder")
                        except ValueError:
                            pass

        # 9c. Personal / Medicine Reminders (list of custom reminders)
        reminders = self._routines_cfg().get("medicine_reminders") or []
        self._medicine_done_slots = {s for s in self._medicine_done_slots if s.startswith(today + ":")}
        for idx, rcfg in enumerate(reminders):
            if not isinstance(rcfg, dict) or not rcfg.get("time"):
                continue
            slot_key = f"{today}:{idx}"
            if slot_key in self._medicine_done_slots:
                continue
            mh, mm = self._parse_hhmm(rcfg.get("time"), (-1, -1))
            if mh < 0:
                continue
            m_min = mh * 60 + mm
            if cur_min < m_min:
                continue
            self._medicine_done_slots.add(slot_key)
            if cur_min > m_min + 25:
                continue

            person_eid = str(rcfg.get("person_entity") or "").strip()
            members_map = (self._sup.config.house_profile.get("house") or {}).get("members") or {}
            target_name = str(members_map.get(person_eid) or "").strip() if person_eid else ""
            if not target_name and person_eid:
                st_p = self._sup.context_engine.get_state(person_eid) or {}
                target_name = str((st_p.get("attributes") or {}).get("friendly_name") or "").strip()

            tts_msg = str(rcfg.get("tts_message") or "Đến giờ uống thuốc rồi ạ!").strip()
            zalo_title = str(rcfg.get("zalo_title") or "💊 Nhắc uống thuốc").strip()
            zalo_msg = str(rcfg.get("zalo_message") or f"Dạ đã đến {rcfg['time']}, em nhắc uống thuốc đúng giờ ạ!").strip()

            def _med_req(text_val: str) -> list[str] | None:
                reqs: list[str] = []
                low_t = text_val.lower()
                if target_name:
                    if target_name.lower() in low_t:
                        reqs.append(target_name)
                    else:
                        first_tok = target_name.split()[0]
                        if first_tok and first_tok.lower() in low_t:
                            reqs.append(first_tok)
                if "uống thuốc" in low_t:
                    reqs.append("uống thuốc")
                return reqs or None

            person_home = (
                not person_eid
                or str((self._sup.context_engine.get_state(person_eid) or {}).get("state", "unknown")).lower() == "home"
            )
            if person_home:
                spoken = await self.speak_google_home(
                    tts_msg,
                    now_dt=now_dt,
                    scenario="medicine",
                    required_substrings=_med_req(tts_msg),
                    target_person=target_name or None,
                )
                if spoken:
                    fired.append("medicine_tts")
                elif self.is_nap_quiet_active(now_dt) and self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title=f"{zalo_title} (giờ ngủ trưa)",
                        message=zalo_msg,
                        scenario="medicine",
                        required_substrings=_med_req(zalo_msg),
                        target_person=target_name or None,
                        mirror_tts=False,
                        now_dt=now_dt,
                    )
                    fired.append("medicine_zalo")
                else:
                    fired.append("medicine_tts")
            else:
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title=zalo_title,
                        message=zalo_msg,
                        scenario="medicine",
                        required_substrings=_med_req(zalo_msg),
                        target_person=target_name or None,
                        mirror_tts=False,
                        now_dt=now_dt,
                    )
                fired.append("medicine_zalo")

        # 9d. Rain Forecast Transition Notice
        int_sensor = str(self._weather_cfg().get("rain_intensity_sensor") or "").strip()
        if weather_eid or int_sensor:
            fc_start_h = int(cfg.get("rain_forecast_start_hour", 7))
            fc_end_h = int(cfg.get("rain_forecast_end_hour", 21))
            fc_cooldown = float(cfg.get("rain_forecast_cooldown_sec", 10800))
            weather_st = (
                str((self._sup.context_engine.get_state(weather_eid) or {}).get("state", "")).lower()
                if weather_eid
                else ""
            )
            dn_int = (
                str((self._sup.context_engine.get_state(int_sensor) or {}).get("state", "")).strip()
                if int_sensor
                else ""
            )
            has_valid_weather = weather_st not in ("", "unknown", "unavailable")
            has_valid_int = dn_int.lower() not in ("", "unknown", "unavailable")
            if has_valid_weather or has_valid_int:
                rain_fc_active = weather_st in ("rainy", "pouring", "lightning-rainy") or dn_int in (
                    "Mưa nhỏ",
                    "Mưa vừa",
                    "Mưa to",
                    "Mưa rất to",
                )
                prev_fc = self._last_rain_forecast_active
                self._last_rain_forecast_active = rain_fc_active
                if (
                    prev_fc is False
                    and rain_fc_active
                    and fc_start_h <= now_dt.hour < fc_end_h
                    and (now_ts - self._last_rain_forecast_tts_ts) >= fc_cooldown
                ):
                    voice = getattr(self._sup, "voice_engine", None)
                    default_rain_tts = "Thông báo: khu vực đang có mưa hoặc chuyển mưa, chú ý khi ra ngoài nhớ mang áo mưa và kiểm tra cửa sổ nhé ạ!"
                    rain_tts_msg = voice.pick_local_variant("rain_forecast_tts", default_rain_tts) if voice else default_rain_tts
                    spoken = await self.speak_google_home(
                        rain_tts_msg,
                        now_dt=now_dt,
                        skip_if_playing=True,
                        scenario="rain_forecast",
                        required_substrings=["mưa"],
                    )
                    if spoken:
                        self._last_rain_forecast_tts_ts = now_ts
                        fired.append("rain_forecast_tts")

        return fired

    # --- 10. Robot Vacuum ---
    async def _check_robot_vacuum(self, now_dt: datetime.datetime) -> list[str]:
        vacuum_id = str(self._routines_cfg().get("robot_vacuum") or "").strip()
        if not vacuum_id:
            return []
        cfg = self._cfg.get("robot_vacuum") or {}
        today = now_dt.strftime("%Y-%m-%d")
        cur_min = now_dt.hour * 60 + now_dt.minute
        fired: list[str] = []

        voice = getattr(self._sup, "voice_engine", None)
        wh, wm = self._parse_hhmm(cfg.get("warn_time"), (16, 15))
        w_min = wh * 60 + wm
        if self._last_robot_warn_date != today and cur_min >= w_min:
            self._last_robot_warn_date = today
            if cur_min <= w_min + 10:
                default_warn = "Robot chuẩn bị dọn nhà sau năm phút nữa! Chú ý mở cửa phòng và dọn đồ gọn gàng nhé ạ."
                warn_msg = voice.pick_local_variant("robot_warn_tts", default_warn) if voice else default_warn
                if await self.speak_google_home(
                    warn_msg,
                    now_dt=now_dt,
                    skip_if_playing=True,
                    scenario="robot_warn",
                    required_substrings=["robot"],
                ):
                    fired.append("robot_warn")

        sh, sm = self._parse_hhmm(cfg.get("start_time"), (16, 20))
        s_min = sh * 60 + sm
        if self._last_robot_start_date != today and cur_min >= s_min:
            self._last_robot_start_date = today
            if cur_min <= s_min + 15 and self._sup.current_mode in ("stage2_basic", "full_auto"):
                act = ProposedAction(
                    domain="vacuum",
                    service="start",
                    entity_id=vacuum_id,
                    reason=f"Đến giờ dọn nhà định kỳ ({cfg.get('start_time', '16:20')}).",
                    manager="butler_robot",
                    expected_state="cleaning",
                )
                gate_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    [act],
                    summary="Khởi động robot hút bụi theo lịch",
                    reason=act.reason,
                )
                results = gate_out["exec_results"]
                if any(r.allowed and r.executed for r in results):
                    default_st_tts = "Robot bắt đầu đi dọn nhà! Chú ý dọn dẹp đồ gọn gàng nhé ạ."
                    st_tts = voice.pick_local_variant("robot_start_tts", default_st_tts) if voice else default_st_tts
                    await self.speak_google_home(
                        st_tts,
                        now_dt=now_dt,
                        skip_if_playing=True,
                        scenario="robot_start",
                        required_substrings=["robot"],
                    )
                    if self._sup.notifier is not None:
                        default_st_zalo = "Dạ đến giờ dọn nhà, em đã cho robot hút bụi bắt đầu chạy rồi ạ!"
                        st_zalo = voice.pick_local_variant("robot_start_zalo", default_st_zalo) if voice else default_st_zalo
                        await self._sup.notifier.send(
                            title="🤖 Robot bắt đầu dọn dẹp",
                            message=st_zalo,
                            scenario="robot_start",
                            required_substrings=["robot"],
                            mirror_tts=False,
                            now_dt=now_dt,
                        )
                    fired.append("robot_started")

        cur_vac_st = str((self._sup.context_engine.get_state(vacuum_id) or {}).get("state", "")).lower()
        prev_vac_st = self._last_robot_state
        if cur_vac_st:
            self._last_robot_state = cur_vac_st
        if prev_vac_st == "cleaning" and cur_vac_st == "returning":
            default_dn_tts = "Robot đã dọn xong rồi ạ!"
            dn_tts = voice.pick_local_variant("robot_done_tts", default_dn_tts) if voice else default_dn_tts
            await self.speak_google_home(
                dn_tts,
                now_dt=now_dt,
                skip_if_playing=True,
                scenario="robot_done",
                required_substrings=["robot"],
            )
            if self._sup.notifier is not None:
                default_dn_zalo = "Dạ robot hút bụi đã dọn dẹp xong và đang quay về dock sạc rồi ạ!"
                dn_zalo = voice.pick_local_variant("robot_done_zalo", default_dn_zalo) if voice else default_dn_zalo
                await self._sup.notifier.send(
                    title="✅ Robot đã dọn dẹp xong",
                    message=dn_zalo,
                    scenario="robot_done",
                    required_substrings=["robot"],
                    mirror_tts=False,
                    now_dt=now_dt,
                )
            fired.append("robot_finished")

        rh, rm = self._parse_hhmm(cfg.get("return_idle_time"), (19, 0))
        r_min = rh * 60 + rm
        if self._last_robot_idle_return_date != today and cur_min >= r_min:
            self._last_robot_idle_return_date = today
            if cur_min <= r_min + 20 and cur_vac_st == "idle" and self._sup.current_mode in ("stage2_basic", "full_auto"):
                act = ProposedAction(
                    domain="vacuum",
                    service="return_to_base",
                    entity_id=vacuum_id,
                    reason="Robot đang đứng chờ nên em cho quay về dock sạc ạ.",
                    manager="butler_robot",
                    expected_state="returning",
                )
                gate_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    [act],
                    summary="Đưa robot hút bụi về dock sạc",
                    reason=act.reason,
                )
                results = gate_out["exec_results"]
                if any(r.allowed and r.executed for r in results):
                    fired.append("robot_returned_idle")

        return fired

    # --- 11. Monitored Appliances ON Notifications (dynamic list: pump, water heater, etc.) ---
    async def _check_monitored_appliances_notify(
        self,
        snapshot: dict[str, Any],
        now_dt: datetime.datetime | None = None,
    ) -> list[str]:
        appliances = self._routines_cfg().get("monitored_appliances") or []
        if not appliances:
            return []

        fired: list[str] = []
        es = snapshot.get("energy_summary") or {}
        soc = (es.get("battery_soc") or {}).get("state")
        pv_w = self._power_watts(es, "pv_total_power")
        if pv_w is not None and pv_w > 50 and soc is not None:
            energy_note = f" (PV {pv_w / 1000:.2f} kW, pin {soc}%)"
        elif soc not in (None, "unknown", "unavailable", ""):
            energy_note = f" (pin {soc}%)"
        else:
            energy_note = ""

        for app in appliances:
            if not isinstance(app, dict) or not app.get("entity_id"):
                continue
            eid = str(app["entity_id"]).strip()
            name = str(app.get("name") or (self._sup.notifier.resolve_device_name(eid) if self._sup.notifier else eid))
            title = str(app.get("title") or f"⚡ {name} đã bật")
            auto_off = app.get("auto_off_minutes")
            st = str((self._sup.context_engine.get_state(eid) or {}).get("state", "")).lower()
            prev = self._last_appliance_states.get(eid)
            if st in ("on", "off"):
                self._last_appliance_states[eid] = st
            if prev == "off" and st == "on":
                safety_note = f" Hệ thống an toàn sẽ tự tắt sau {int(auto_off)} phút ạ." if auto_off else ""
                req_app = [name]
                if auto_off:
                    req_app.append(str(int(auto_off)))
                if self._sup.notifier is not None:
                    await self._sup.notifier.send(
                        title=title,
                        message=f"Dạ {name} vừa được bật{energy_note}.{safety_note}",
                        scenario=f"appliance_on_{app.get('key') or eid}",
                        required_substrings=req_app,
                        now_dt=now_dt,
                    )
                fired.append(str(app.get("key") or eid))

        return fired

    # --- User-Defined Custom Utilities (Add / Edit / Toggle / Test / Delete for ANY house) ---
    @staticmethod
    def _normalize_custom_utility(payload: dict[str, Any], *, existing_id: str = "") -> dict[str, Any]:
        u_type = str(payload.get("type") or "").strip().lower()
        if u_type not in CUSTOM_UTILITY_TYPES:
            raise ValueError(f"Loại tiện ích không hợp lệ: '{u_type}'. Hợp lệ: {', '.join(CUSTOM_UTILITY_TYPES)}")
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Tên tiện ích không được để trống")

        uid = existing_id.strip() or str(payload.get("id") or "").strip() or f"u_{uuid.uuid4().hex[:8]}"
        enabled = bool(payload.get("enabled", True))
        presence_cond = str(payload.get("presence_condition") or "any").strip().lower()
        if presence_cond not in ("any", "home", "away"):
            presence_cond = "any"
        notify_channel = str(payload.get("notify_channel") or ("both" if u_type == "schedule_reminder" else "zalo")).strip().lower()
        if notify_channel not in ("none", "zalo", "tts", "both"):
            notify_channel = "zalo"

        raw_days = payload.get("days") or []
        days = [str(d).strip().lower() for d in raw_days if str(d).strip().lower() in WEEKDAY_CODES] if isinstance(raw_days, list) else []

        item: dict[str, Any] = {
            "id": uid,
            "type": u_type,
            "name": name,
            "enabled": enabled,
            "presence_condition": presence_cond,
            "notify_channel": notify_channel,
        }

        if u_type == "schedule_action":
            t_str = str(payload.get("time") or "07:00").strip()
            th, tm = ButlerUtilitiesEngine._parse_hhmm(t_str, (-1, -1))
            if th < 0:
                raise ValueError(f"Giờ hẹn không hợp lệ (định dạng HH:MM): '{t_str}'")
            eid = str(payload.get("entity_id") or "").strip()
            if not eid or "." not in eid:
                raise ValueError("Vui lòng chọn thiết bị Home Assistant hợp lệ (vd: light.*, switch.*, cover.*, climate.*)")
            service = str(payload.get("service") or "turn_on").strip().lower()
            if "." in service:
                service = service.split(".", 1)[1]
            sdata = payload.get("service_data") if isinstance(payload.get("service_data"), dict) else {}
            item.update(
                {
                    "time": f"{th:02d}:{tm:02d}",
                    "days": days,
                    "entity_id": eid,
                    "service": service,
                    "service_data": dict(sdata),
                    "title": str(payload.get("title") or f"⏰ {name}").strip(),
                    "message": str(payload.get("message") or "").strip(),
                }
            )
        elif u_type == "schedule_reminder":
            t_str = str(payload.get("time") or "08:00").strip()
            th, tm = ButlerUtilitiesEngine._parse_hhmm(t_str, (-1, -1))
            if th < 0:
                raise ValueError(f"Giờ nhắc không hợp lệ (định dạng HH:MM): '{t_str}'")
            msg = str(payload.get("message") or "").strip()
            if not msg:
                raise ValueError("Nội dung lời nhắc không được để trống")
            item.update(
                {
                    "time": f"{th:02d}:{tm:02d}",
                    "days": days,
                    "title": str(payload.get("title") or f"🔔 {name}").strip(),
                    "message": msg,
                }
            )
        elif u_type == "state_watch":
            eid = str(payload.get("entity_id") or "").strip()
            if not eid or "." not in eid:
                raise ValueError("Vui lòng chọn cảm biến hoặc thiết bị cần theo dõi")
            op = str(payload.get("operator") or "eq").strip().lower()
            if op not in ("eq", "neq", "gt", "lt", "became"):
                op = "eq"
            target_val = str(payload.get("target_value") if payload.get("target_value") is not None else "on").strip()
            for_sec = max(0, int(payload.get("for_seconds") or 0))
            cd_min = max(1, int(payload.get("cooldown_minutes") or 15))
            act_eid = str(payload.get("action_entity_id") or "").strip()
            act_srv = str(payload.get("action_service") or "").strip().lower()
            if "." in act_srv:
                act_srv = act_srv.split(".", 1)[1]
            act_data = payload.get("action_data") if isinstance(payload.get("action_data"), dict) else {}
            item.update(
                {
                    "entity_id": eid,
                    "operator": op,
                    "target_value": target_val,
                    "for_seconds": for_sec,
                    "cooldown_minutes": cd_min,
                    "title": str(payload.get("title") or f"⚡ {name}").strip(),
                    "message": str(payload.get("message") or f"Dạ {{name}} hiện đang ở trạng thái {{state}} ạ.").strip(),
                    "action_entity_id": act_eid,
                    "action_service": act_srv,
                    "action_data": dict(act_data),
                }
            )
        elif u_type == "maintenance":
            interval_days = max(1, int(payload.get("interval_days") or 30))
            last_done = str(payload.get("last_done_date") or datetime.datetime.now().strftime("%Y-%m-%d")).strip()[:10]
            try:
                datetime.date.fromisoformat(last_done)
            except ValueError:
                last_done = datetime.datetime.now().strftime("%Y-%m-%d")
            remind_hour = max(0, min(23, int(payload.get("remind_hour") if payload.get("remind_hour") is not None else 9)))
            repeat_days = max(1, int(payload.get("repeat_every_days") or 3))
            item.update(
                {
                    "interval_days": interval_days,
                    "last_done_date": last_done,
                    "remind_hour": remind_hour,
                    "repeat_every_days": repeat_days,
                    "entity_id": str(payload.get("entity_id") or "").strip(),
                }
            )
        return item

    def list_custom_utilities(self) -> list[dict[str, Any]]:
        return [dict(u) for u in self._custom_utilities]

    async def _persist_custom_utilities(self) -> None:
        mem = getattr(self._sup, "memory_engine", None)
        if mem is None or not hasattr(mem, "save_house_profile"):
            return
        try:
            await mem.save_house_profile(
                CUSTOM_UTILITIES_STORAGE_KEY,
                {"items": list(self._custom_utilities)},
            )
        except Exception as exc:
            logger.debug("Could not persist custom utilities: %s", exc)

    async def import_custom_utilities(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for raw in items:
            if isinstance(raw, dict) and raw.get("type") in CUSTOM_UTILITY_TYPES:
                try:
                    normalized.append(self._normalize_custom_utility(raw, existing_id=str(raw.get("id") or "")))
                except ValueError:
                    continue
        self._custom_utilities = normalized
        await self._persist_custom_utilities()
        return self.list_custom_utilities()

    async def create_custom_utility(self, payload: dict[str, Any]) -> dict[str, Any]:
        item = self._normalize_custom_utility(payload)
        self._custom_utilities.append(item)
        await self._persist_custom_utilities()
        logger.info("Created custom utility [%s] (%s): %s", item["id"], item["type"], item["name"])
        return dict(item)

    async def update_custom_utility(self, uid: str, payload: dict[str, Any]) -> dict[str, Any]:
        idx = next((i for i, u in enumerate(self._custom_utilities) if u["id"] == uid), -1)
        if idx < 0:
            raise ValueError(f"Không tìm thấy tiện ích tùy chỉnh '{uid}'")
        merged = {**self._custom_utilities[idx], **payload}
        item = self._normalize_custom_utility(merged, existing_id=uid)
        self._custom_utilities[idx] = item
        self._custom_state_since.pop(uid, None)
        await self._persist_custom_utilities()
        logger.info("Updated custom utility [%s]: %s", uid, item["name"])
        return dict(item)

    async def toggle_custom_utility(self, uid: str, enabled: bool) -> dict[str, Any]:
        item = next((u for u in self._custom_utilities if u["id"] == uid), None)
        if item is None:
            raise ValueError(f"Không tìm thấy tiện ích tùy chỉnh '{uid}'")
        item["enabled"] = bool(enabled)
        if not enabled:
            self._custom_state_since.pop(uid, None)
        await self._persist_custom_utilities()
        return dict(item)

    async def delete_custom_utility(self, uid: str) -> bool:
        before = len(self._custom_utilities)
        self._custom_utilities = [u for u in self._custom_utilities if u["id"] != uid]
        if len(self._custom_utilities) == before:
            raise ValueError(f"Không tìm thấy tiện ích tùy chỉnh '{uid}'")
        self._custom_last_run_date.pop(uid, None)
        self._custom_state_prev.pop(uid, None)
        self._custom_state_since.pop(uid, None)
        self._custom_last_trigger_ts.pop(uid, None)
        await self._persist_custom_utilities()
        logger.info("Deleted custom utility [%s]", uid)
        return True

    def _matches_presence_condition(self, cond: str, snapshot: dict[str, Any]) -> bool:
        if cond == "any":
            return True
        home, away, unknown = self._family_members_status(snapshot)
        total = len(home) + len(away) + len(unknown)
        if total == 0:
            return True
        if cond == "home":
            return len(home) > 0
        if cond == "away":
            return len(home) == 0 and len(unknown) == 0 and len(away) > 0
        return True

    async def _send_custom_notify(
        self,
        *,
        channel: str,
        title: str,
        message: str,
        scenario: str,
        now_dt: datetime.datetime,
        force_tts: bool = False,
    ) -> dict[str, bool]:
        zalo_sent = False
        tts_sent = False
        if channel in ("zalo", "both") and self._sup.notifier is not None:
            zalo_sent = await self._sup.notifier.send(
                title=title,
                message=message,
                scenario=scenario,
                mirror_tts=(channel == "zalo"),
                now_dt=now_dt,
            )
        if channel in ("tts", "both"):
            tts_sent = await self.speak_google_home(
                message,
                force=force_tts,
                now_dt=now_dt,
                skip_if_playing=not force_tts,
                scenario=f"{scenario}_tts",
            )
            # During midday nap quiet hours, downgrade TTS-only reminders to Zalo so nothing is silently lost
            if channel == "tts" and not tts_sent and not force_tts and self.is_nap_quiet_active(now_dt):
                if self._sup.notifier is not None:
                    zalo_sent = await self._sup.notifier.send(
                        title=f"{title} (giờ ngủ trưa)",
                        message=message,
                        scenario=scenario,
                        mirror_tts=False,
                        now_dt=now_dt,
                    )
        return {"zalo": zalo_sent, "tts": tts_sent}

    async def _execute_custom_item(
        self,
        item: dict[str, Any],
        now_dt: datetime.datetime,
        *,
        duration_min: int = 0,
        force: bool = False,
    ) -> dict[str, Any]:
        uid = item["id"]
        u_type = item["type"]
        channel = str(item.get("notify_channel") or "zalo")
        action_results: list[dict[str, Any]] = []
        notif_res = {"zalo": False, "tts": False}

        if u_type == "schedule_action":
            eid = str(item["entity_id"])
            domain = eid.split(".", 1)[0]
            service = str(item["service"])
            if self._sup.current_mode in ("stage2_basic", "full_auto") or force:
                dispatch_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    [
                        ProposedAction(
                            domain=domain,
                            service=service,
                            entity_id=eid,
                            data={k: v for k, v in dict(item.get("service_data") or {}).items() if not str(k).startswith("_")},
                            reason=item.get("message") or f"Thực hiện lịch tiện ích: {item['name']}",
                            manager="butler_custom",
                            auto_confirm=bool(item.get("auto_confirm", False)),
                        )
                    ],
                    summary=f"Tiện ích theo lịch: {item['name']}",
                    reason=item.get("message") or f"Thực hiện lịch tiện ích: {item['name']}",
                )
                action_results = [r.to_dict() for r in dispatch_out["exec_results"]]
            if channel != "none":
                dev_name = self._sup.notifier.resolve_device_name(eid) if self._sup.notifier else eid
                msg = str(item.get("message") or f"Dạ đến giờ {item['time']}, em đã thực hiện '{item['name']}' cho {dev_name} rồi ạ.")
                notif_res = await self._send_custom_notify(
                    channel=channel,
                    title=str(item.get("title") or f"⏰ {item['name']}"),
                    message=msg,
                    scenario=f"custom_{uid}",
                    now_dt=now_dt,
                    force_tts=force,
                )
        elif u_type == "schedule_reminder":
            notif_res = await self._send_custom_notify(
                channel=channel,
                title=str(item.get("title") or f"🔔 {item['name']}"),
                message=str(item.get("message") or item["name"]),
                scenario=f"custom_{uid}",
                now_dt=now_dt,
                force_tts=force,
            )
        elif u_type == "state_watch":
            eid = str(item["entity_id"])
            cur_state = str((self._sup.context_engine.get_state(eid) or {}).get("state") or "unknown")
            dev_name = self._sup.notifier.resolve_device_name(eid) if self._sup.notifier else eid
            act_eid = str(item.get("action_entity_id") or "").strip()
            act_srv = str(item.get("action_service") or "").strip()
            if act_eid and "." in act_eid and act_srv and (self._sup.current_mode in ("stage2_basic", "full_auto") or force):
                act_domain = act_eid.split(".", 1)[0]
                dispatch_out = await self._sup._dispatch_preset_from_utilities(
                    self,
                    [
                        ProposedAction(
                            domain=act_domain,
                            service=act_srv,
                            entity_id=act_eid,
                            data={k: v for k, v in dict(item.get("action_data") or {}).items() if not str(k).startswith("_")},
                            reason=f"Tự động theo tiện ích '{item['name']}' ({dev_name} = {cur_state})",
                            manager="butler_custom",
                            auto_confirm=bool(item.get("auto_confirm", False)),
                        )
                    ],
                    summary=f"Tiện ích theo dõi trạng thái: {item['name']}",
                    reason=f"Tự động theo tiện ích '{item['name']}' ({dev_name} = {cur_state})",
                )
                action_results = [r.to_dict() for r in dispatch_out["exec_results"]]
            if channel != "none":
                raw_msg = str(item.get("message") or f"Dạ {dev_name} đang ở trạng thái {cur_state} ạ.")
                try:
                    msg = raw_msg.format(name=dev_name, state=cur_state, duration_min=max(1, duration_min))
                except Exception:
                    msg = raw_msg
                notif_res = await self._send_custom_notify(
                    channel=channel,
                    title=str(item.get("title") or f"⚡ {item['name']}"),
                    message=msg,
                    scenario=f"custom_{uid}",
                    now_dt=now_dt,
                    force_tts=force,
                )
        elif u_type == "maintenance":
            st_list = [m for m in self.get_maintenance_status(now_dt) if m.get("custom_id") == uid]
            info = st_list[0] if st_list else {}
            msg = (
                f"Dạ nhắc lịch bảo trì '{item['name']}': đã qua {info.get('days_ago', 0)} ngày "
                f"(chu kỳ {item.get('interval_days', 30)} ngày, mốc gần nhất {item.get('last_done_date')})."
            )
            notif_res = await self._send_custom_notify(
                channel="zalo",
                title=f"🔧 Nhắc bảo trì: {item['name']}",
                message=msg,
                scenario=f"custom_maint_{uid}",
                now_dt=now_dt,
                force_tts=force,
            )

        return {"id": uid, "name": item["name"], "type": u_type, "actions": action_results, "notified": notif_res}

    async def test_custom_utility(self, uid: str, now_dt: datetime.datetime | None = None) -> dict[str, Any]:
        item = next((u for u in self._custom_utilities if u["id"] == uid), None)
        if item is None:
            raise ValueError(f"Không tìm thấy tiện ích tùy chỉnh '{uid}'")
        return await self._execute_custom_item(item, now_dt or datetime.datetime.now(), force=True)

    async def _check_custom_utilities(
        self,
        now_dt: datetime.datetime,
        now_ts: float,
        snapshot: dict[str, Any],
    ) -> list[str]:
        if not self._custom_utilities:
            return []
        fired: list[str] = []
        today = now_dt.strftime("%Y-%m-%d")
        weekday = WEEKDAY_CODES[now_dt.weekday()]
        cur_min = now_dt.hour * 60 + now_dt.minute

        for item in list(self._custom_utilities):
            if not item.get("enabled", True):
                continue
            uid = str(item["id"])
            u_type = str(item["type"])
            if not self._matches_presence_condition(str(item.get("presence_condition") or "any"), snapshot):
                continue

            if u_type in ("schedule_action", "schedule_reminder"):
                days = item.get("days") or []
                if days and weekday not in days:
                    continue
                if self._custom_last_run_date.get(uid) == today:
                    continue
                th, tm = self._parse_hhmm(item.get("time"), (-1, -1))
                if th < 0:
                    continue
                target_min = th * 60 + tm
                if target_min <= cur_min <= target_min + 5:
                    self._custom_last_run_date[uid] = today
                    await self._execute_custom_item(item, now_dt)
                    fired.append(uid)

            elif u_type == "state_watch":
                eid = str(item.get("entity_id") or "")
                st_raw = (self._sup.context_engine.get_state(eid) or {}).get("state")
                if st_raw in (None, "unknown", "unavailable", ""):
                    self._custom_state_since[uid] = None
                    continue
                cur_s = str(st_raw).strip()
                prev_s = self._custom_state_prev.get(uid)
                self._custom_state_prev[uid] = cur_s

                op = str(item.get("operator") or "eq")
                target = str(item.get("target_value") or "").strip()
                matched = False
                if op == "became":
                    if prev_s is not None and prev_s.lower() != cur_s.lower():
                        matched = (not target) or (cur_s.lower() == target.lower())
                elif op == "eq":
                    matched = cur_s.lower() == target.lower()
                elif op == "neq":
                    matched = cur_s.lower() != target.lower()
                elif op in ("gt", "lt"):
                    cur_f = self._safe_float(cur_s)
                    tgt_f = self._safe_float(target)
                    if cur_f is not None and tgt_f is not None:
                        matched = (cur_f > tgt_f) if op == "gt" else (cur_f < tgt_f)

                if not matched:
                    self._custom_state_since[uid] = None
                    continue

                for_sec = float(item.get("for_seconds") or 0)
                cd_sec = float(item.get("cooldown_minutes") or 15) * 60.0
                if op == "became" and for_sec <= 0:
                    if (now_ts - self._custom_last_trigger_ts.get(uid, 0.0)) >= cd_sec:
                        self._custom_last_trigger_ts[uid] = now_ts
                        await self._execute_custom_item(item, now_dt, duration_min=0)
                        fired.append(uid)
                else:
                    since = self._custom_state_since.get(uid)
                    if since is None:
                        self._custom_state_since[uid] = now_ts
                        since = now_ts
                    held_sec = now_ts - since
                    if held_sec >= for_sec and (now_ts - self._custom_last_trigger_ts.get(uid, 0.0)) >= cd_sec:
                        self._custom_last_trigger_ts[uid] = now_ts
                        await self._execute_custom_item(item, now_dt, duration_min=int(round(held_sec / 60.0)))
                        fired.append(uid)

            elif u_type == "maintenance":
                # If built-in maintenance_reminders is OFF, still alert individually for custom maintenance items
                if not self.is_enabled("maintenance_reminders", True):
                    rem_h = int(item.get("remind_hour") if item.get("remind_hour") is not None else 9)
                    rep_days = max(1, int(item.get("repeat_every_days") or 3))
                    if now_dt.hour == rem_h:
                        last_d = self._custom_last_run_date.get(uid, "")
                        can_remind = True
                        if last_d:
                            try:
                                can_remind = (now_dt.date() - datetime.date.fromisoformat(last_d)).days >= rep_days
                            except ValueError:
                                can_remind = True
                        if can_remind:
                            days_ago = self._parse_iso_days_ago(str(item.get("last_done_date") or ""), now_dt)
                            if days_ago is not None and days_ago >= int(item.get("interval_days") or 30):
                                self._custom_last_run_date[uid] = today
                                await self._execute_custom_item(item, now_dt)
                                fired.append(uid)

        return fired

    def get_builtin_applicability(self) -> dict[str, dict[str, Any]]:
        """Describe which built-in modules match this house's configured devices & their active schedules."""
        ek = self._energy_keys()
        has_solar = bool(ek.get("pv_total_power") or ek.get("today_pv"))
        has_battery = bool(ek.get("battery_soc"))
        has_doors = bool(self._fridge_door_entity() or self._exterior_doors_map())
        has_bedrooms = bool(self._managed_bedrooms())
        has_curtains = bool(self._routines_cfg().get("curtains"))
        has_morning_ac = bool(self._routines_cfg().get("morning_ac_entities"))
        has_robot = bool(str(self._routines_cfg().get("robot_vacuum") or "").strip())
        has_appliances = bool(self._routines_cfg().get("monitored_appliances"))
        has_maint = bool(self._maintenance_items_cfg() or any(u.get("type") == "maintenance" for u in self._custom_utilities))
        tts_cfg = self._cfg.get("google_home_tts") or {}
        has_tts = bool(str(tts_cfg.get("tts_entity") or "").strip() and str(tts_cfg.get("speaker_entity") or "").strip())
        has_weather_or_cal = bool(self._weather_entity() or str(self._routines_cfg().get("calendar_holiday") or "").strip() or self._routines_cfg().get("medicine_reminders"))

        curtain_cfg = self._cfg.get("smart_curtain") or {}
        robot_cfg = self._cfg.get("robot_vacuum") or {}
        morn_cfg = self._cfg.get("morning_routines") or {}

        return {
            "fridge_and_doors": {
                "applicable": has_doors,
                "hint": "Cần cấu hình cửa tủ lạnh / cửa ngoài trong Thiết lập Nhà",
                "schedule": f"Kiểm tra đêm {str((self._cfg.get('fridge_and_doors') or {}).get('bedtime_check_time', '22:30'))}",
                "editable": {"bedtime_check_time": str((self._cfg.get("fridge_and_doors") or {}).get("bedtime_check_time", "22:30"))},
            },
            "solar_summary": {
                "applicable": has_solar or has_battery,
                "hint": "Chỉ áp dụng cho nhà có hệ thống điện mặt trời / pin lưu trữ",
                "schedule": f"Hằng ngày lúc {str((self._cfg.get('solar_summary') or {}).get('time', '17:15'))}",
                "editable": {"time": str((self._cfg.get("solar_summary") or {}).get("time", "17:15"))},
            },
            "daily_briefing": {
                "applicable": True,
                "hint": "Phù hợp mọi ngôi nhà",
                "schedule": f"Hằng ngày lúc {str((self._cfg.get('daily_briefing') or {}).get('time', '21:30'))}",
                "editable": {"time": str((self._cfg.get("daily_briefing") or {}).get("time", "21:30"))},
            },
            "battery_alerts": {
                "applicable": has_battery,
                "hint": "Chỉ áp dụng cho nhà có pin lưu trữ (inverter hybrid)",
                "schedule": f"Kiểm tra tối {str((self._cfg.get('battery_alerts') or {}).get('evening_notify_time', '19:00'))}",
                "editable": {"evening_notify_time": str((self._cfg.get("battery_alerts") or {}).get("evening_notify_time", "19:00"))},
            },
            "room_away": {
                "applicable": has_bedrooms,
                "hint": "Cần cấu hình phòng ngủ & chủ phòng trong Thiết lập Nhà",
                "schedule": f"Sau {int((self._cfg.get('room_away') or {}).get('confirm_away_minutes', 15))} phút vắng",
                "editable": {"confirm_away_minutes": int((self._cfg.get("room_away") or {}).get("confirm_away_minutes", 15))},
            },
            "camera_occupancy_auto_off": {
                "applicable": bool(self.get_camera_occupancy_zones()[0]),
                "hint": "Thêm khu vực camera (VD: Phòng khách, Sân xe) ngay ở bảng phía dưới để tự tắt đèn/quạt khi trống",
                "schedule": f"Chờ {int((self._cfg.get('camera_occupancy_auto_off') or {}).get('confirm_empty_minutes', 10))} phút trống • Xác minh Camera AI",
                "editable": {"confirm_empty_minutes": int((self._cfg.get("camera_occupancy_auto_off") or {}).get("confirm_empty_minutes", 10))},
            },
            "away_mode": {
                "applicable": True,
                "hint": "Phù hợp mọi ngôi nhà có person.*",
                "schedule": f"Sau {int((self._cfg.get('away_mode') or {}).get('confirm_away_minutes', 15))} phút cả nhà vắng",
                "editable": {"confirm_away_minutes": int((self._cfg.get("away_mode") or {}).get("confirm_away_minutes", 15))},
            },
            "smart_curtain": {
                "applicable": has_curtains,
                "hint": "Chỉ áp dụng khi đã khai báo rèm motor trong Thiết lập Nhà",
                "schedule": f"{curtain_cfg.get('open_morning', '08:00')} / {curtain_cfg.get('close_noon', '12:00')} / {curtain_cfg.get('open_afternoon', '16:00')} / {curtain_cfg.get('close_evening', '18:00')}",
                "editable": {
                    "open_morning": str(curtain_cfg.get("open_morning", "08:00")),
                    "close_noon": str(curtain_cfg.get("close_noon", "12:00")),
                    "open_afternoon": str(curtain_cfg.get("open_afternoon", "16:00")),
                    "close_evening": str(curtain_cfg.get("close_evening", "18:00")),
                },
            },
            "morning_ac_off": {
                "applicable": has_morning_ac,
                "hint": "Cần khai báo điều hòa cần tắt sáng trong Thiết lập Nhà",
                "schedule": f"Hằng ngày lúc {str((self._cfg.get('morning_ac_off') or {}).get('time', '06:00'))}",
                "editable": {"time": str((self._cfg.get("morning_ac_off") or {}).get("time", "06:00"))},
            },
            "morning_routines": {
                "applicable": has_weather_or_cal,
                "hint": "Cần cảm biến thời tiết hoặc lịch ngày lễ trong Thiết lập Nhà",
                "schedule": f"Thời tiết {morn_cfg.get('weather_time', '06:20')} • Lễ {morn_cfg.get('holiday_time', '06:50')}",
                "editable": {
                    "weather_time": str(morn_cfg.get("weather_time", "06:20")),
                    "holiday_time": str(morn_cfg.get("holiday_time", "06:50")),
                },
            },
            "robot_vacuum": {
                "applicable": has_robot,
                "hint": "Chỉ áp dụng cho nhà có robot hút bụi (vacuum.*)",
                "schedule": f"Nhắc {robot_cfg.get('warn_time', '16:15')} • Chạy {robot_cfg.get('start_time', '16:20')} • Về dock {robot_cfg.get('return_idle_time', '19:00')}",
                "editable": {
                    "warn_time": str(robot_cfg.get("warn_time", "16:15")),
                    "start_time": str(robot_cfg.get("start_time", "16:20")),
                    "return_idle_time": str(robot_cfg.get("return_idle_time", "19:00")),
                },
            },
            "pump_heater_notify": {
                "applicable": has_appliances,
                "hint": "Hoặc dùng '+ Thêm tiện ích mới' → Theo dõi trạng thái cho bất kỳ thiết bị nào",
                "schedule": "Theo dõi tức thì",
                "editable": {},
            },
            "maintenance_reminders": {
                "applicable": has_maint,
                "hint": "Tự thêm hạng mục bảo trì ngay bên trên hoặc dùng nút HA",
                "schedule": f"Nhắc lúc {int((self._cfg.get('maintenance_reminders') or {}).get('remind_hour', 9)):02d}:00",
                "editable": {"remind_hour": int((self._cfg.get("maintenance_reminders") or {}).get("remind_hour", 9))},
            },
            "solar_surplus": {
                "applicable": has_solar and has_battery,
                "hint": "Chỉ áp dụng cho nhà có điện mặt trời + pin lưu trữ",
                "schedule": f"Khung giờ {int((self._cfg.get('solar_surplus') or {}).get('start_hour', 9)):02d}h–{int((self._cfg.get('solar_surplus') or {}).get('end_hour', 15)):02d}h",
                "editable": {},
            },
            "google_home_tts": {
                "applicable": has_tts,
                "hint": "Cần cấu hình TTS & Loa trong Thiết lập Nhà",
                "schedule": f"Cho phép phát {tts_cfg.get('start_time', '06:15')}–{tts_cfg.get('end_time', '22:30')}",
                "editable": {
                    "start_time": str(tts_cfg.get("start_time", "06:15")),
                    "end_time": str(tts_cfg.get("end_time", "22:30")),
                },
            },
            "zalo_mirror_tts": {
                "applicable": has_tts,
                "hint": "Phát lại tin nhắn Zalo ra loa khi có người ở nhà",
                "schedule": "Tự động theo khung giờ loa",
                "editable": {},
            },
            "nap_quiet_tts": {
                "applicable": has_tts,
                "hint": "Cần cấu hình TTS & Loa trong Thiết lập Nhà",
                "schedule": f"Yên tĩnh loa {self.get_nap_quiet_window()[0]}–{self.get_nap_quiet_window()[1]} (chỉ Zalo)",
                "editable": {
                    "start_time": self.get_nap_quiet_window()[0],
                    "end_time": self.get_nap_quiet_window()[1],
                },
            },
        }

    # --- Dashboard live status ---
    def get_rooms_away_status(self) -> list[dict[str, Any]]:
        members_labels = self._house().get("members") or {}
        now_ts = time.time()
        out: list[dict[str, Any]] = []
        for room in self._managed_bedrooms():
            rid = room["room_id"]
            r_home, r_away, r_unk = [], [], []
            for pid in room.get("members") or []:
                lbl = str(members_labels.get(pid) or pid.split(".", 1)[-1])
                st = (self._sup.context_engine.get_state(pid) or {}).get("state", "unknown")
                if st == "home":
                    r_home.append(lbl)
                elif st == "not_home":
                    r_away.append(lbl)
                else:
                    r_unk.append(lbl)

            active_names: list[str] = []
            for eid in self._room_controllable_entities(rid):
                st = (self._sup.context_engine.get_state(eid) or {}).get("state")
                if st and st not in ("off", "unavailable", "unknown"):
                    nm = self._sup.notifier.resolve_device_name(eid) if self._sup.notifier else eid
                    active_names.append(nm)

            since = self._room_away_since.get(rid)
            away_min = int((now_ts - since) // 60) if since is not None else 0
            has_guest = bool(self._room_guests.get(rid, False))
            all_residents_away = bool(room.get("members")) and len(r_home) == 0 and len(r_unk) == 0 and len(r_away) > 0
            out.append(
                {
                    "room_id": rid,
                    "name": room["name"],
                    "auto_away": bool(room.get("auto_away")),
                    "has_guest": has_guest,
                    "residents_home": r_home,
                    "residents_away": r_away,
                    "all_residents_away": all_residents_away,
                    "away_minutes": away_min,
                    "handled": bool(self._room_away_handled.get(rid, False)),
                    "active_devices": active_names,
                }
            )
        return out

    def get_status(self) -> dict[str, Any]:
        snap = self._sup.context_engine.build_snapshot()
        home, away, unknown = self._family_members_status(snap)
        fridge_open_sec = (
            int(time.time() - self._fridge_open_since) if self._fridge_open_since is not None else 0
        )
        rain_level, rain_reasons = self._assess_rain()
        sheltered = self._sheltered_door_eids()
        open_exposed = self._open_exterior_doors(include_sheltered=False)
        open_all = self._open_exterior_doors(include_sheltered=True)
        open_sheltered = [
            label
            for eid, label in self._exterior_doors_map().items()
            if eid in sheltered and (self._sup.context_engine.get_state(eid) or {}).get("state") == "on"
        ]
        return {
            "features": {k: self.is_enabled(k, True) for k in ALL_UTILITY_KEYS},
            "house_name": str(self._house().get("name") or "Ngôi nhà thông minh"),
            "away_mode_active": self._away_mode_active,
            "members_home": home,
            "members_away": away,
            "room_guests": dict(self._room_guests),
            "rooms_status": self.get_rooms_away_status(),
            "camera_occupancy_zones": self.get_camera_occupancy_status(),
            "fridge_open_sec": fridge_open_sec,
            "open_exterior_doors": open_all,
            "open_exposed_doors": open_exposed,
            "open_sheltered_doors": open_sheltered,
            "is_raining": rain_level != "none",
            "rain_level": rain_level,
            "rain_level_vi": RAIN_LEVEL_LABELS_VI[rain_level],
            "rain_reasons": rain_reasons,
            "battery_alert_state": {
                "full_latched": self._bat_full_latched,
                "low_latched": self._bat_low_latched,
                "critical_latched": self._bat_critical_latched,
                "evening_insufficient_date": self._bat_evening_insufficient_date or None,
                "evening_warned_date": self._bat_evening_warned_date or None,
            },
            "maintenance": self.get_maintenance_status(),
            "custom_utilities": self.list_custom_utilities(),
            "builtin_meta": self.get_builtin_applicability(),
            "last_solar_summary_date": self._last_solar_summary_date or None,
            "last_daily_briefing_date": self._last_daily_briefing_date or None,
            "last_solar_surplus_date": self._last_solar_surplus_date or None,
            "solar_summary_time": str((self._cfg.get("solar_summary") or {}).get("time", "17:15")),
            "daily_briefing_time": str((self._cfg.get("daily_briefing") or {}).get("time", "21:30")),
            "bedtime_check_time": str((self._cfg.get("fridge_and_doors") or {}).get("bedtime_check_time", "22:30")),
            "tts_speaker": str((self._cfg.get("google_home_tts") or {}).get("speaker_entity", "")),
            "nap_quiet_active": self.is_nap_quiet_active(),
            "nap_quiet_window": {
                "enabled": self.is_enabled("nap_quiet_tts", True),
                "start_time": self.get_nap_quiet_window()[0],
                "end_time": self.get_nap_quiet_window()[1],
            },
        }
