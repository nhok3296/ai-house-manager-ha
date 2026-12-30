"""Entity Filter Engine: prunes unnecessary Home Assistant entities from ContextEngine & EventEngine
to dramatically reduce AI prompt tokens, WebSocket churn, and CPU usage without breaking configured features.
"""

from __future__ import annotations

import copy
import fnmatch
from typing import Any

# Domains that typically generate noise/token bloat and are rarely needed by the AI Butler
# unless explicitly referenced in house_profile / settings / custom_utilities.
NOISE_DOMAINS: frozenset[str] = frozenset(
    {
        "update",
        "button",
        "input_button",
        "scene",
        "script",
        "number",
        "select",
        "input_text",
        "input_number",
        "input_select",
        "input_datetime",
        "event",
        "tts",
        "stt",
        "wake_word",
        "conversation",
        "zone",
        "sun",
        "device_tracker",
        "remote",
        "image",
        "persistent_notification",
        "timer",
        "counter",
        "todo",
        "tag",
        "automation",
    }
)

_DIAGNOSTIC_CATEGORIES: frozenset[str] = frozenset({"diagnostic", "config"})

DEFAULT_ENTITY_FILTER_CONFIG: dict[str, Any] = {
    "mode": "exclude_list",  # "exclude_list" | "profile_only"
    "auto_exclude_noise_domains": False,
    "auto_exclude_diagnostic": False,
    "excluded_domains": [],
    "excluded_entities": [],
    "excluded_patterns": [],
    "included_entities": [],
}


def _norm_str_list(items: Any, *, lowercase: bool = True) -> list[str]:
    if not isinstance(items, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip()
        if lowercase:
            s = s.lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def normalize_entity_filter_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize an entity_filter configuration dictionary."""
    cfg = copy.deepcopy(DEFAULT_ENTITY_FILTER_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    mode = str(raw.get("mode") or "exclude_list").strip().lower()
    cfg["mode"] = mode if mode in ("exclude_list", "profile_only") else "exclude_list"
    cfg["auto_exclude_noise_domains"] = bool(raw.get("auto_exclude_noise_domains", False))
    cfg["auto_exclude_diagnostic"] = bool(raw.get("auto_exclude_diagnostic", False))
    cfg["excluded_domains"] = sorted(
        d.rstrip(".") for d in _norm_str_list(raw.get("excluded_domains")) if d.rstrip(".")
    )
    cfg["excluded_entities"] = sorted(
        e for e in _norm_str_list(raw.get("excluded_entities")) if "." in e
    )
    cfg["excluded_patterns"] = _norm_str_list(raw.get("excluded_patterns"))
    cfg["included_entities"] = sorted(
        e for e in _norm_str_list(raw.get("included_entities")) if "." in e
    )
    return cfg


def collect_referenced_entities(
    house_profile: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    custom_utilities: list[dict[str, Any]] | None = None,
) -> set[str]:
    """Collect every entity_id actively referenced by house_profile, settings, and custom utilities."""
    refs: set[str] = set()

    def _add(val: Any) -> None:
        s = str(val or "").strip().lower()
        if "." in s and not s.startswith(".") and not s.endswith("."):
            refs.add(s)

    hp = house_profile if isinstance(house_profile, dict) else {}
    house = hp.get("house") if isinstance(hp.get("house"), dict) else {}

    # Members & room presence trackers
    for peid in (house.get("members") or {}).keys():
        _add(peid)
    for peid in (house.get("member_profiles") or {}).keys():
        _add(peid)
    rpt = house.get("room_presence_trackers") or {}
    if isinstance(rpt, dict):
        for k, v in rpt.items():
            _add(k)
            _add(v)

    # Energy system key entities
    ekeys = ((house.get("energy_system") or {}).get("key_entities")) or {}
    if isinstance(ekeys, dict):
        for v in ekeys.values():
            _add(v)

    # Doors & exterior security lights
    doors = house.get("doors") or {}
    if isinstance(doors, dict):
        _add(doors.get("main_lock"))
        _add(doors.get("fridge_door"))
        ext_doors = doors.get("exterior_doors") or {}
        if isinstance(ext_doors, dict):
            for k in ext_doors.keys():
                _add(k)
        for item in doors.get("sheltered_doors") or []:
            _add(item)
        for item in doors.get("exterior_security_lights") or []:
            _add(item)

    # Weather & rain
    wr = house.get("weather_and_rain") or {}
    if isinstance(wr, dict):
        for v in wr.values():
            _add(v)

    # Routines entities
    rt = house.get("routines_entities") or {}
    if isinstance(rt, dict):
        _add(rt.get("calendar_holiday"))
        _add(rt.get("robot_vacuum"))
        for item in rt.get("morning_ac_entities") or []:
            _add(item)
        for item in rt.get("curtains") or []:
            _add(item.get("entity_id") if isinstance(item, dict) else item)
        for item in rt.get("medicine_reminders") or []:
            if isinstance(item, dict):
                _add(item.get("entity_id"))
        for item in rt.get("monitored_appliances") or []:
            if isinstance(item, dict):
                _add(item.get("entity_id"))
        for item in rt.get("maintenance_items") or []:
            if isinstance(item, dict):
                _add(item.get("entity_id"))
                _add(item.get("fallback_entity_id"))

    # Managed entities override
    managed_ov = house.get("managed_entities") or {}
    if isinstance(managed_ov, dict):
        for items in managed_ov.values():
            if isinstance(items, (list, tuple, set)):
                for e in items:
                    _add(e)
    elif isinstance(managed_ov, (list, tuple, set)):
        for e in managed_ov:
            _add(e)

    # Rooms & companion climate telemetry sensors
    rooms = hp.get("rooms") or {}
    if isinstance(rooms, dict):
        for rcfg in rooms.values():
            if not isinstance(rcfg, dict):
                continue
            for grp in (
                "members",
                "lights",
                "fans",
                "climates",
                "covers",
                "switches",
                "locks",
                "vacuums",
                "sensors",
                "presence_sensors",
                "room_trackers",
                "cameras",
                "media_players",
            ):
                for e in rcfg.get(grp) or []:
                    _add(e)
            for ceid in rcfg.get("climates") or []:
                cs = str(ceid or "").strip().lower()
                if cs.startswith("climate."):
                    short = cs.split(".", 1)[1]
                    _add(f"sensor.{short}_compressor_freq")
                    _add(f"sensor.{short}_outside_temperature")

    # Fan profiles
    fprofs = hp.get("fan_profiles") or {}
    if isinstance(fprofs, dict):
        for feid, fcfg in fprofs.items():
            _add(feid)
            if isinstance(fcfg, dict):
                _add(fcfg.get("linked_climate"))

    # Settings: security_vision cameras + butler_utilities TTS & camera occupancy zones
    st = settings if isinstance(settings, dict) else {}
    cam_map = ((st.get("security_vision") or {}).get("camera_map")) or {}
    if isinstance(cam_map, dict):
        for cam_key, cinfo in cam_map.items():
            ck = str(cam_key or "").strip().lower()
            if ck:
                _add(f"binary_sensor.{ck}_person_occupancy")
                _add(f"image.{ck}_person")
            if isinstance(cinfo, dict):
                _add(cinfo.get("camera"))
                _add(cinfo.get("deterrent_light"))
                _add(cinfo.get("person_sensor"))

    butler = st.get("butler_utilities") or {}
    if isinstance(butler, dict):
        tts_cfg = butler.get("google_home_tts") or {}
        if isinstance(tts_cfg, dict):
            _add(tts_cfg.get("tts_entity"))
            _add(tts_cfg.get("speaker_entity"))
        cam_occ = butler.get("camera_occupancy_auto_off") or {}
        if isinstance(cam_occ, dict):
            for z in cam_occ.get("zones") or []:
                if not isinstance(z, dict):
                    continue
                _add(z.get("camera"))
                ck = str(z.get("camera_key") or "").strip().lower()
                if ck:
                    _add(f"binary_sensor.{ck}_person_occupancy")
                for s in z.get("person_sensors") or []:
                    _add(s)
                for t in z.get("target_entities") or []:
                    _add(t)

    # Custom user utilities
    for item in custom_utilities or []:
        if isinstance(item, dict):
            _add(item.get("entity_id"))
            _add(item.get("action_entity_id"))

    return refs


class EntityFilter:
    """Fast deterministic evaluator deciding which HA entities are tracked by ContextEngine & EventEngine."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        referenced_entities: set[str] | None = None,
    ) -> None:
        self._config = normalize_entity_filter_config(config)
        self._referenced: set[str] = {str(e).strip().lower() for e in (referenced_entities or set()) if "." in str(e)}
        self._rebuild_sets()

    def _rebuild_sets(self) -> None:
        self._excluded_entities = set(self._config["excluded_entities"])
        self._included_entities = set(self._config["included_entities"])
        self._excluded_domains = set(self._config["excluded_domains"])
        self._excluded_patterns = list(self._config["excluded_patterns"])

    @property
    def config(self) -> dict[str, Any]:
        return copy.deepcopy(self._config)

    @property
    def referenced_entities(self) -> set[str]:
        return set(self._referenced)

    def update(
        self,
        config: dict[str, Any] | None = None,
        referenced_entities: set[str] | None = None,
    ) -> dict[str, Any]:
        if config is not None:
            self._config = normalize_entity_filter_config(config)
        if referenced_entities is not None:
            self._referenced = {str(e).strip().lower() for e in referenced_entities if "." in str(e)}
        self._rebuild_sets()
        return self.config

    def is_active(self) -> bool:
        c = self._config
        return bool(
            c["mode"] == "profile_only"
            or c["auto_exclude_noise_domains"]
            or c["auto_exclude_diagnostic"]
            or self._excluded_domains
            or self._excluded_entities
            or self._excluded_patterns
        )

    def is_referenced(self, entity_id: str) -> bool:
        return str(entity_id or "").strip().lower() in self._referenced

    def evaluate(
        self,
        entity_id: str,
        state_obj: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Return `(should_track, reason_code)` for a Home Assistant entity."""
        eid_l = str(entity_id or "").strip().lower()
        if not eid_l or "." not in eid_l:
            return False, "invalid_entity_id"

        # 0. Safety-critical hazard sensors (smoke, gas, CO, moisture) are NEVER filtered out
        if eid_l.startswith("binary_sensor.") and isinstance(state_obj, dict):
            dc = str((state_obj.get("attributes") or {}).get("device_class") or "").strip().lower()
            if dc in ("smoke", "gas", "carbon_monoxide", "moisture"):
                return True, "hazard_sensor_protected"

        # 1. Explicit user single-entity exclusion always wins
        if eid_l in self._excluded_entities:
            return False, "excluded_entity"

        # 2. Explicit user single-entity inclusion override always keeps entity
        if eid_l in self._included_entities:
            return True, "included_override"

        is_ref = eid_l in self._referenced

        # 3. Profile-only mode (maximum token savings): keep ONLY configured house/utility entities
        #    (safely falls through if home is brand-new with 0 referenced entities yet).
        if self._config["mode"] == "profile_only" and self._referenced:
            if is_ref:
                return True, "referenced"
            return False, "not_in_house_profile"

        # 4. In exclude_list mode, referenced entities are protected from accidental domain/auto/pattern exclusions
        if is_ref:
            return True, "referenced"

        domain = eid_l.split(".", 1)[0]
        if domain in self._excluded_domains:
            return False, f"excluded_domain:{domain}"

        for pat in self._excluded_patterns:
            if fnmatch.fnmatch(eid_l, pat):
                return False, f"excluded_pattern:{pat}"

        if self._config["auto_exclude_noise_domains"] and domain in NOISE_DOMAINS:
            return False, f"noise_domain:{domain}"

        if self._config["auto_exclude_diagnostic"] and isinstance(state_obj, dict):
            attrs = state_obj.get("attributes") or {}
            cat = str(attrs.get("entity_category") or "").strip().lower()
            if cat in _DIAGNOSTIC_CATEGORIES:
                return False, f"entity_category:{cat}"

        return True, "tracked"

    def should_track(self, entity_id: str, state_obj: dict[str, Any] | None = None) -> bool:
        ok, _ = self.evaluate(entity_id, state_obj)
        return ok

    def preview_profile_only_stats(self, raw_states: dict[str, dict[str, Any]]) -> dict[str, int]:
        """Preview exact counts if the user switches to `profile_only` mode right now."""
        total = len(raw_states)
        if total == 0:
            return {"total_ha_entities": 0, "tracked_count": 0, "excluded_count": 0, "saved_pct": 0}
        preview = EntityFilter(
            {**self._config, "mode": "profile_only", "auto_exclude_noise_domains": True, "auto_exclude_diagnostic": True},
            referenced_entities=self._referenced,
        )
        tracked = sum(1 for eid, obj in raw_states.items() if preview.should_track(eid, obj))
        excluded = total - tracked
        saved_pct = int(round((excluded / total) * 100.0)) if total else 0
        return {
            "total_ha_entities": total,
            "tracked_count": tracked,
            "excluded_count": excluded,
            "saved_pct": saved_pct,
        }
