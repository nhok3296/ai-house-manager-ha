"""Deterministic Home State Model: computes exact house facts in Python (zero LLM guessing)."""

from __future__ import annotations

import datetime
import time
from typing import Any

# Entities that legitimately stay in 'unknown' / stateless mode and must NOT be flagged offline.
_STATELESS_OFFLINE_EXEMPT_DOMAINS: frozenset[str] = frozenset(
    {
        "input_button",
        "button",
        "tts",
        "scene",
        "script",
        "event",
        "conversation",
        "stt",
        "wake_word",
        "zone",
        "sun",
    }
)

# Event-based domains whose timestamp naturally stays unchanged for hours/days -> NEVER flagged stale.
_EVENT_ONLY_DOMAINS: frozenset[str] = frozenset(
    {
        "binary_sensor",
        "lock",
        "light",
        "fan",
        "climate",
        "cover",
        "switch",
        "person",
        "device_tracker",
        "media_player",
        "vacuum",
        "camera",
        "alarm_control_panel",
        "automation",
        "input_boolean",
        "input_button",
        "input_datetime",
        "input_number",
        "input_select",
        "input_text",
        "button",
        "number",
        "select",
        "script",
        "scene",
        "tts",
        "calendar",
        "zone",
        "sun",
        "update",
    }
)

_CONTINUOUS_TELEMETRY_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"power", "voltage", "current", "frequency", "apparent_power", "reactive_power", "power_factor"}
)

_ENVIRONMENT_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"temperature", "humidity", "aqi", "pm25", "pm10", "atmospheric_pressure", "co2", "volatile_organic_compounds"}
)

_CONTINUOUS_ENERGY_KEYS: frozenset[str] = frozenset(
    {
        "pv_total_power",
        "load_power",
        "total_power",
        "output_power",
        "grid_ct1_power",
        "battery_soc",
        "battery_voltage",
        "battery_power",
        "battery_current",
        "grid_voltage",
        "grid_frequency",
    }
)

_ACTIVE_HVAC_MODES: frozenset[str] = frozenset({"cool", "dry", "heat_cool", "heat", "fan_only", "auto"})

_CRITICAL_OFFLINE_KEYWORDS: tuple[str, ...] = (
    "inverter",
    "battery",
    "pv",
    "grid",
    "camera_server",
    "lock",
)


def _safe_float(val: Any) -> float | None:
    if val in (None, "", "unknown", "unavailable", "none", "None"):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_iso_utc(raw: Any) -> datetime.datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except ValueError:
        return None


def _to_watts(val: float | None, unit: str | None) -> float | None:
    if val is None:
        return None
    u = str(unit or "").strip().lower()
    if u == "kw":
        return round(val * 1000.0, 1)
    if u == "mw":
        return round(val * 1_000_000.0, 1)
    return round(val, 1)


def _to_kwh(val: float | None, unit: str | None) -> float | None:
    if val is None:
        return None
    u = str(unit or "").strip().lower()
    if u == "wh":
        return round(val / 1000.0, 3)
    if u == "mwh":
        return round(val * 1000.0, 3)
    return round(val, 3)


def _is_pv_power_entity(eid: str, energy_key_map: dict[str, str]) -> bool:
    pv_eid = str(energy_key_map.get("pv_total_power") or "").strip().lower()
    eid_l = eid.lower()
    if pv_eid and eid_l == pv_eid:
        return True
    return eid_l.startswith("sensor.") and ("pv" in eid_l or "solar" in eid_l) and "power" in eid_l


def _classify_sensor_staleness_group(
    eid: str,
    state_obj: dict[str, Any],
    energy_key_map: dict[str, str],
) -> tuple[str | None, int | None]:
    """Return (group_name, stale_threshold_minutes) or (None, None) if sensor must NEVER be flagged stale."""
    domain = eid.split(".", 1)[0].lower()
    if domain in _EVENT_ONLY_DOMAINS:
        return None, None

    attrs = state_obj.get("attributes") or {}
    dc = str(attrs.get("device_class") or "").strip().lower()

    if domain == "weather":
        return "environment", 120

    if domain != "sensor":
        return None, None

    continuous_eids = {
        str(energy_key_map.get(k) or "").strip().lower()
        for k in _CONTINUOUS_ENERGY_KEYS
        if energy_key_map.get(k)
    }
    eid_l = eid.lower()
    if eid_l in continuous_eids or dc in _CONTINUOUS_TELEMETRY_DEVICE_CLASSES:
        return "continuous_telemetry", 15

    if dc in _ENVIRONMENT_DEVICE_CLASSES:
        return "environment", 120

    return None, None


def select_telemetry_entities_for_template(
    states: dict[str, dict[str, Any]],
    house_profile: dict[str, Any] | None = None,
    max_entities: int = 25,
) -> list[str]:
    """Select the small set of continuous telemetry & environment entities to query via POST /api/template."""
    hp = house_profile or {}
    house = hp.get("house") or {}
    energy_keys = (house.get("energy_system") or {}).get("key_entities") or {}
    weather_eid = str((house.get("weather_and_rain") or {}).get("weather_entity") or "").strip()

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(eid: str) -> None:
        if eid and eid in states and eid not in seen and len(ordered) < max_entities:
            grp, _ = _classify_sensor_staleness_group(eid, states[eid], energy_keys)
            if grp is not None:
                seen.add(eid)
                ordered.append(eid)

    # 1. Configured continuous energy telemetry first (highest priority)
    for key in sorted(_CONTINUOUS_ENERGY_KEYS):
        eid = str(energy_keys.get(key) or "").strip()
        _add(eid)

    # 2. Primary weather entity
    _add(weather_eid)

    # 3. Remaining continuous telemetry & environment sensors present in HA
    for eid in sorted(states.keys()):
        if len(ordered) >= max_entities:
            break
        _add(eid)

    return ordered


class HomeStateModel:
    """Deterministic full-house state analyzer built from live Home Assistant states."""

    @classmethod
    def build(
        cls,
        states: dict[str, dict[str, Any]],
        house_profile: dict[str, Any] | None = None,
        *,
        room_guests: dict[str, bool] | None = None,
        live_last_reported: dict[str, str | None] | None = None,
        soc_history: list[tuple[float, float]] | None = None,
        ha_connected: bool = True,
        last_sync_ts: float = 0.0,
        offline_first_seen: dict[str, float] | None = None,
        energy_limits: dict[str, Any] | None = None,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
        offline_threshold_min: int = 15,
        ineffective_ac_min_runtime: int = 30,
        ineffective_ac_delta_c: float = 3.0,
    ) -> dict[str, Any]:
        hp = house_profile or {}
        house = hp.get("house") or {}
        rooms_cfg = hp.get("rooms") or {}
        friendly_map = house.get("friendly_names") or {}
        doors_cfg = house.get("doors") or {}
        energy_cfg = house.get("energy_system") or {}
        energy_keys = energy_cfg.get("key_entities") or {}
        routines_cfg = house.get("routines_entities") or {}
        guests = {str(k): bool(v) for k, v in (room_guests or {}).items()}
        live_lr = live_last_reported or {}
        offline_seen = offline_first_seen or {}
        elim = energy_limits or {}

        now_local = now_dt or datetime.datetime.now()
        if now_ts is not None:
            now_epoch = float(now_ts)
        elif now_dt is not None:
            now_epoch = now_dt.timestamp()
        else:
            now_epoch = time.time()
        now_utc = (
            now_local.astimezone(datetime.timezone.utc)
            if now_local.tzinfo is not None
            else datetime.datetime.fromtimestamp(now_epoch, tz=datetime.timezone.utc)
        )
        local_hour = now_local.hour
        is_night_pv_window = local_hour >= 18 or local_hour < 6

        def _display_name(eid: str) -> str:
            if eid in friendly_map and str(friendly_map[eid]).strip():
                return str(friendly_map[eid]).strip()
            st_obj = states.get(eid) or {}
            fn = (st_obj.get("attributes") or {}).get("friendly_name")
            return str(fn).strip() if fn else eid

        # Reverse lookup entity_id -> (room_id, room_name)
        entity_room: dict[str, tuple[str, str]] = {}
        for rid, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict):
                continue
            rname = str(rcfg.get("name") or rid)
            for grp in (
                "lights",
                "fans",
                "climates",
                "covers",
                "switches",
                "locks",
                "vacuums",
                "sensors",
                "presence_sensors",
                "cameras",
                "media_players",
            ):
                for eid in rcfg.get(grp) or []:
                    if eid not in entity_room:
                        entity_room[eid] = (rid, rname)

        # 1. Data freshness & HA connection health
        data_age_sec = round(max(0.0, now_epoch - last_sync_ts), 1) if last_sync_ts > 0 else None
        is_stale_snapshot = (not ha_connected) or (data_age_sec is not None and data_age_sec > 300.0)
        data_freshness = {
            "ha_connected": bool(ha_connected),
            "last_sync_ts": last_sync_ts,
            "data_age_sec": data_age_sec,
            "is_stale_snapshot": is_stale_snapshot,
            "stale_check_active": len(live_lr) > 0,
            "last_reported_source": "api_template" if live_lr else "unavailable",
        }

        # 2. Household members & presence
        members_cfg = house.get("members") or {}
        member_profiles = house.get("member_profiles") or {}
        person_eids = list(members_cfg.keys()) if members_cfg else sorted(
            eid for eid in states if eid.startswith("person.")
        )
        people_home: list[dict[str, Any]] = []
        people_away: list[dict[str, Any]] = []
        people_unknown: list[dict[str, Any]] = []
        person_state_map: dict[str, str] = {}
        person_label_map: dict[str, str] = {}

        for peid in person_eids:
            st_obj = states.get(peid) or {}
            st_val = str(st_obj.get("state") or "unknown").strip().lower()
            mprof = member_profiles.get(peid) if isinstance(member_profiles.get(peid), dict) else {}
            label = str(members_cfg.get(peid) or mprof.get("name") or _display_name(peid)).strip()
            person_state_map[peid] = st_val
            person_label_map[peid] = label
            rec = {
                "entity_id": peid,
                "name": label,
                "role": str(mprof.get("role") or ""),
                "note": str(mprof.get("note") or mprof.get("notes") or ""),
                "room": str(mprof.get("room") or ""),
                "state": st_val,
            }
            if st_val == "home":
                people_home.append(rec)
            elif st_val == "not_home":
                people_away.append(rec)
            else:
                people_unknown.append(rec)

        # Exterior doors & security lights lookup
        exterior_doors_map = {
            str(k).strip(): str(v).strip()
            for k, v in (doors_cfg.get("exterior_doors") or {}).items()
            if str(k).strip()
        }
        sheltered_doors = {str(x).strip() for x in (doors_cfg.get("sheltered_doors") or []) if str(x).strip()}
        exterior_sec_lights = {
            str(x).strip() for x in (doors_cfg.get("exterior_security_lights") or []) if str(x).strip()
        }

        # 3. Deterministic room occupancy & per-room breakdown
        rooms_out: dict[str, dict[str, Any]] = {}
        occupied_rooms: list[dict[str, Any]] = []
        empty_rooms: list[dict[str, Any]] = []
        unknown_occupancy_rooms: list[dict[str, Any]] = []

        for rid, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict):
                continue
            rname = str(rcfg.get("name") or rid)
            guest_on = bool(guests.get(rid, False))
            room_members = [str(m).strip() for m in (rcfg.get("members") or []) if str(m).strip()]

            # Collect explicit presence_sensors + any occupancy/presence binary_sensor listed in room.sensors
            pres_eids: list[str] = []
            for pe in rcfg.get("presence_sensors") or []:
                if pe and pe not in pres_eids:
                    pres_eids.append(str(pe))
            for se in rcfg.get("sensors") or []:
                se_str = str(se)
                if se_str in pres_eids or not se_str.startswith("binary_sensor."):
                    continue
                sobj = states.get(se_str) or {}
                sdc = str((sobj.get("attributes") or {}).get("device_class") or "").lower()
                se_l = se_str.lower()
                if sdc in ("occupancy", "presence") or any(
                    k in se_l for k in ("_occupancy", "_presence", "person_occupancy", "fp1")
                ):
                    pres_eids.append(se_str)

            m_home = [person_label_map.get(m, m) for m in room_members if person_state_map.get(m) == "home"]
            m_away = [person_label_map.get(m, m) for m in room_members if person_state_map.get(m) == "not_home"]
            m_known = [m for m in room_members if person_state_map.get(m) in ("home", "not_home")]

            active_pres: list[str] = []
            online_pres: list[str] = []
            for pe in pres_eids:
                pst = str((states.get(pe) or {}).get("state") or "").lower()
                if pst in ("on", "off"):
                    online_pres.append(pe)
                if pst == "on":
                    active_pres.append(pe)

            reasons: list[str] = []
            if guest_on:
                reasons.append("guest_mode")
            if active_pres:
                reasons.extend(f"presence_sensor:{_display_name(pe)}" for pe in active_pres)
            if m_home:
                reasons.extend(f"member_home:{nm}" for nm in m_home)

            if guest_on or active_pres or m_home:
                occ_status = "occupied"
            elif room_members and len(m_away) == len(room_members) and not active_pres:
                occ_status = "empty"
            elif not room_members and online_pres and not active_pres:
                occ_status = "empty"
            else:
                occ_status = "unknown"

            # Per-room active devices, open doors, and temperature (honest: None if room has no temp source!)
            r_lights_on = [
                {"entity_id": eid, "name": _display_name(eid)}
                for eid in (rcfg.get("lights") or [])
                if (states.get(eid) or {}).get("state") == "on"
            ]
            r_fans_on = [
                {
                    "entity_id": eid,
                    "name": _display_name(eid),
                    "percentage": ((states.get(eid) or {}).get("attributes") or {}).get("percentage"),
                }
                for eid in (rcfg.get("fans") or [])
                if (states.get(eid) or {}).get("state") == "on"
            ]
            r_climates_active: list[dict[str, Any]] = []
            room_temp_c: float | None = None
            for ceid in rcfg.get("climates") or []:
                cobj = states.get(ceid)
                if not cobj:
                    continue
                cattrs = cobj.get("attributes") or {}
                cmode = str(cobj.get("state") or "").lower()
                ctemp = _safe_float(cattrs.get("current_temperature"))
                if room_temp_c is None and ctemp is not None:
                    room_temp_c = ctemp
                if cmode in _ACTIVE_HVAC_MODES:
                    r_climates_active.append(
                        {
                            "entity_id": ceid,
                            "name": _display_name(ceid),
                            "hvac_mode": cmode,
                            "setpoint": _safe_float(cattrs.get("temperature")),
                            "current_temp": ctemp,
                        }
                    )

            r_open_doors: list[dict[str, Any]] = []
            for seid in rcfg.get("sensors") or []:
                sobj = states.get(seid)
                if not sobj:
                    continue
                sattrs = sobj.get("attributes") or {}
                sdc = str(sattrs.get("device_class") or "").lower()
                if seid.startswith("sensor.") and sdc == "temperature" and room_temp_c is None:
                    room_temp_c = _safe_float(sobj.get("state"))
                if seid.startswith("binary_sensor.") and (
                    sdc in ("door", "window", "opening")
                    or "contact" in seid.lower()
                    or "cua_" in seid.lower()
                ):
                    if str(sobj.get("state") or "").lower() == "on":
                        r_open_doors.append(
                            {
                                "entity_id": seid,
                                "name": _display_name(seid),
                                "is_exterior": seid in exterior_doors_map,
                            }
                        )

            room_rec = {
                "room_id": rid,
                "name": rname,
                "occupancy_status": occ_status,
                "occupancy_reasons": reasons,
                "guest_mode": guest_on,
                "members_home": m_home,
                "members_away": m_away,
                "members_known_count": len(m_known),
                "active_presence_sensors": active_pres,
                "lights_on": r_lights_on,
                "fans_on": r_fans_on,
                "climates_active": r_climates_active,
                "open_doors": r_open_doors,
                "temperature_c": room_temp_c,
            }
            rooms_out[rid] = room_rec

            brief = {"room_id": rid, "name": rname, "reasons": reasons}
            if occ_status == "occupied":
                occupied_rooms.append(brief)
            elif occ_status == "empty":
                empty_rooms.append({"room_id": rid, "name": rname})
            else:
                unknown_occupancy_rooms.append({"room_id": rid, "name": rname})

        # 4. Exact deterministic device counts (zero truncation!)
        lights_on: list[dict[str, Any]] = []
        lights_total = lights_off = lights_unavail = 0

        fans_on: list[dict[str, Any]] = []
        fans_total = fans_off = fans_unavail = 0

        climates_on: list[dict[str, Any]] = []
        climates_by_mode: dict[str, int] = {}
        climates_total = climates_off = climates_unavail = 0

        covers_open: list[dict[str, Any]] = []
        covers_total = covers_closed = covers_unavail = 0

        locks_unlocked: list[dict[str, Any]] = []
        locks_total = locks_locked = locks_unavail = 0

        open_doors_windows: list[dict[str, Any]] = []
        monitored_switches_on: list[dict[str, Any]] = []

        monitored_switch_map: dict[str, str] = {
            str(item.get("entity_id", "")).strip(): str(item.get("name") or item.get("entity_id") or "")
            for item in (routines_cfg.get("monitored_appliances") or [])
            if isinstance(item, dict) and item.get("entity_id")
        }

        fridge_eid = str(doors_cfg.get("fridge_door") or "").strip().lower()

        for eid, obj in sorted(states.items()):
            domain = eid.split(".", 1)[0].lower()
            st_val = str(obj.get("state") or "").strip().lower()
            attrs = obj.get("attributes") or {}
            rm = entity_room.get(eid)
            rm_id = rm[0] if rm else None
            rm_name = rm[1] if rm else None
            dname = _display_name(eid)

            if domain == "light":
                lights_total += 1
                if st_val == "on":
                    lights_on.append({"entity_id": eid, "name": dname, "room_id": rm_id, "room": rm_name, "state": "on"})
                elif st_val in ("unavailable", "unknown"):
                    lights_unavail += 1
                else:
                    lights_off += 1

            elif domain == "fan":
                fans_total += 1
                if st_val == "on":
                    fans_on.append(
                        {
                            "entity_id": eid,
                            "name": dname,
                            "room_id": rm_id,
                            "room": rm_name,
                            "state": "on",
                            "percentage": attrs.get("percentage"),
                        }
                    )
                elif st_val in ("unavailable", "unknown"):
                    fans_unavail += 1
                else:
                    fans_off += 1

            elif domain == "climate":
                climates_total += 1
                if st_val in _ACTIVE_HVAC_MODES:
                    climates_by_mode[st_val] = climates_by_mode.get(st_val, 0) + 1
                    runtime_min: int | None = None
                    lc_dt = _parse_iso_utc(obj.get("last_changed"))
                    if lc_dt is not None:
                        runtime_min = max(0, int((now_utc - lc_dt).total_seconds() // 60))
                    climates_on.append(
                        {
                            "entity_id": eid,
                            "name": dname,
                            "room_id": rm_id,
                            "room": rm_name,
                            "hvac_mode": st_val,
                            "setpoint": _safe_float(attrs.get("temperature")),
                            "current_temp": _safe_float(attrs.get("current_temperature")),
                            "runtime_minutes": runtime_min,
                        }
                    )
                elif st_val in ("unavailable", "unknown"):
                    climates_unavail += 1
                else:
                    climates_off += 1

            elif domain == "cover":
                covers_total += 1
                if st_val in ("open", "opening"):
                    covers_open.append(
                        {
                            "entity_id": eid,
                            "name": dname,
                            "room_id": rm_id,
                            "room": rm_name,
                            "state": st_val,
                            "position": attrs.get("current_position"),
                        }
                    )
                elif st_val in ("unavailable", "unknown"):
                    covers_unavail += 1
                else:
                    covers_closed += 1

            elif domain == "lock":
                locks_total += 1
                if st_val == "locked":
                    locks_locked += 1
                elif st_val in ("unavailable", "unknown"):
                    locks_unavail += 1
                else:
                    locks_unlocked.append({"entity_id": eid, "name": dname, "room_id": rm_id, "room": rm_name, "state": st_val})

            elif domain == "switch" and st_val == "on":
                eid_l = eid.lower()
                if eid in monitored_switch_map or any(
                    k in eid_l for k in ("nuocnong", "water_heater", "bom_nuoc", "water_pump")
                ):
                    monitored_switches_on.append(
                        {
                            "entity_id": eid,
                            "name": monitored_switch_map.get(eid) or dname,
                            "room_id": rm_id,
                            "room": rm_name,
                            "state": "on",
                        }
                    )

            elif domain == "binary_sensor" and st_val == "on":
                dc = str(attrs.get("device_class") or "").lower()
                eid_l = eid.lower()
                is_fridge = (fridge_eid and eid_l == fridge_eid) or ("tu_lanh" in eid_l) or ("fridge" in eid_l)
                if not is_fridge and (
                    eid in exterior_doors_map
                    or dc in ("door", "window", "opening")
                    or "cua_" in eid_l
                ):
                    open_doors_windows.append(
                        {
                            "entity_id": eid,
                            "name": exterior_doors_map.get(eid) or dname,
                            "room_id": rm_id,
                            "room": rm_name,
                            "is_exterior": eid in exterior_doors_map,
                            "is_sheltered": eid in sheltered_doors,
                        }
                    )

        device_counts = {
            "lights": {
                "total": lights_total,
                "on": len(lights_on),
                "off": lights_off,
                "unavailable": lights_unavail,
                "on_entities": lights_on,
            },
            "fans": {
                "total": fans_total,
                "on": len(fans_on),
                "off": fans_off,
                "unavailable": fans_unavail,
                "on_entities": fans_on,
            },
            "climates": {
                "total": climates_total,
                "on": len(climates_on),
                "off": climates_off,
                "unavailable": climates_unavail,
                "by_mode": climates_by_mode,
                "on_entities": climates_on,
            },
            "covers": {
                "total": covers_total,
                "open": len(covers_open),
                "closed": covers_closed,
                "unavailable": covers_unavail,
                "open_entities": covers_open,
            },
            "locks": {
                "total": locks_total,
                "locked": locks_locked,
                "unlocked": len(locks_unlocked),
                "unavailable": locks_unavail,
                "unlocked_entities": locks_unlocked,
            },
            "monitored_switches_on": monitored_switches_on,
            "open_doors_windows": open_doors_windows,
            "total_active_devices": len(lights_on) + len(fans_on) + len(climates_on) + len(monitored_switches_on),
        }

        # 5. Cross-entity deterministic anomalies (empty-room AC/devices & ineffective AC cooling)
        ac_in_empty_rooms: list[dict[str, Any]] = []
        ac_ineffective_cooling: list[dict[str, Any]] = []
        devices_on_in_empty_rooms: list[dict[str, Any]] = []

        for ac in climates_on:
            rm_id = ac.get("room_id")
            rm_info = rooms_out.get(rm_id) if rm_id else None
            if rm_info and rm_info["occupancy_status"] == "empty" and not rm_info["guest_mode"]:
                ac_in_empty_rooms.append(
                    {
                        "entity_id": ac["entity_id"],
                        "name": ac["name"],
                        "room_id": rm_id,
                        "room": rm_info["name"],
                        "hvac_mode": ac["hvac_mode"],
                        "setpoint": ac["setpoint"],
                        "runtime_minutes": ac["runtime_minutes"],
                    }
                )
            rt = ac.get("runtime_minutes")
            ct = ac.get("current_temp")
            sp = ac.get("setpoint")
            if (
                ac["hvac_mode"] == "cool"
                and rt is not None
                and rt >= ineffective_ac_min_runtime
                and ct is not None
                and sp is not None
                and (ct - sp) >= ineffective_ac_delta_c
            ):
                ac_ineffective_cooling.append(
                    {
                        "entity_id": ac["entity_id"],
                        "name": ac["name"],
                        "room_id": rm_id,
                        "room": ac.get("room"),
                        "setpoint": sp,
                        "current_temp": ct,
                        "delta_c": round(ct - sp, 1),
                        "runtime_minutes": rt,
                        "open_doors_in_room": list(rm_info["open_doors"]) if rm_info else [],
                    }
                )

        for dev_list, kind in ((lights_on, "light"), (fans_on, "fan")):
            for item in dev_list:
                if kind == "light" and item["entity_id"] in exterior_sec_lights:
                    continue
                rm_id = item.get("room_id")
                rm_info = rooms_out.get(rm_id) if rm_id else None
                if rm_info and rm_info["occupancy_status"] == "empty" and not rm_info["guest_mode"]:
                    devices_on_in_empty_rooms.append(
                        {
                            "entity_id": item["entity_id"],
                            "name": item["name"],
                            "domain": kind,
                            "room_id": rm_id,
                            "room": rm_info["name"],
                        }
                    )

        # 6. Normalized Energy Model (zero W/kW or Wh/kWh confusion!)
        def _metric_val_unit(metric: str) -> tuple[float | None, str | None, str | None]:
            eid = str(energy_keys.get(metric) or "").strip()
            if not eid or eid not in states:
                return None, None, eid or None
            sobj = states[eid]
            unit = (sobj.get("attributes") or {}).get("unit_of_measurement")
            return _safe_float(sobj.get("state")), (str(unit) if unit is not None else None), eid

        pv_raw, pv_unit, _ = _metric_val_unit("pv_total_power")
        load_raw, load_unit, _ = _metric_val_unit("load_power")
        soc_raw, _, _ = _metric_val_unit("battery_soc")
        bp_raw, bp_unit, _ = _metric_val_unit("battery_power")
        grid_v_raw, _, _ = _metric_val_unit("grid_voltage")
        today_pv_raw, today_pv_unit, _ = _metric_val_unit("today_pv")
        today_load_raw, today_load_unit, _ = _metric_val_unit("today_load")
        wh_power_raw, wh_power_unit, _ = _metric_val_unit("water_heater_power")

        pv_w = _to_watts(pv_raw, pv_unit)
        load_w = _to_watts(load_raw, load_unit)
        bp_w = _to_watts(bp_raw, bp_unit)
        today_pv_kwh = _to_kwh(today_pv_raw, today_pv_unit)
        today_load_kwh = _to_kwh(today_load_raw, today_load_unit)

        if bp_w is None:
            battery_flow = "unknown"
        elif bp_w < -10.0:
            battery_flow = "charging"
        elif bp_w > 10.0:
            battery_flow = "discharging"
        else:
            battery_flow = "idle"

        offgrid_eid = str(energy_keys.get("offgrid_shed") or "").strip()
        offgrid_shed = bool(offgrid_eid and str((states.get(offgrid_eid) or {}).get("state") or "").lower() == "on")

        fault_eid = str(energy_keys.get("inverter_fault") or "").strip()
        fault_raw = str((states.get(fault_eid) or {}).get("state") or "").strip() if fault_eid else ""
        inverter_fault = (
            fault_raw
            if fault_raw
            and fault_raw.lower() not in ("0", "0.0", "none", "ok", "normal", "no_fault", "no fault", "unknown", "unavailable")
            else None
        )

        # Rolling SOC change rate (%/hour) when ≥2 samples cover ≥5 minutes
        soc_rate_per_hour: float | None = None
        if soc_history and len(soc_history) >= 2:
            valid_samples = sorted((float(ts), float(v)) for ts, v in soc_history if ts <= now_epoch + 5.0)
            if len(valid_samples) >= 2:
                t0, s0 = valid_samples[0]
                t1, s1 = valid_samples[-1]
                dt_hours = (t1 - t0) / 3600.0
                if dt_hours >= (5.0 / 60.0):
                    soc_rate_per_hour = round((s1 - s0) / dt_hours, 2)

        bat_kwh = _safe_float(energy_cfg.get("battery_kwh")) or 0.0
        reserve_soc = _safe_float(elim.get("critical_soc_pct")) or 15.0
        estimated_hours_to_reserve: float | None = None
        if bat_kwh > 0 and soc_raw is not None and bp_w is not None and bp_w > 50.0:
            usable_kwh = bat_kwh * max(0.0, soc_raw - reserve_soc) / 100.0
            estimated_hours_to_reserve = round(usable_kwh / (bp_w / 1000.0), 2)

        heavy_loads_active: list[dict[str, Any]] = [
            {
                "entity_id": ac["entity_id"],
                "name": ac["name"],
                "kind": "climate",
                "state": ac["hvac_mode"],
                "room": ac.get("room"),
            }
            for ac in climates_on
        ]
        wh_w = _to_watts(wh_power_raw, wh_power_unit)
        for sw in monitored_switches_on:
            entry: dict[str, Any] = {
                "entity_id": sw["entity_id"],
                "name": sw["name"],
                "kind": "switch",
                "state": "on",
            }
            if ("nuocnong" in sw["entity_id"].lower() or "water_heater" in sw["entity_id"].lower()) and wh_w is not None:
                entry["power_w"] = wh_w
            heavy_loads_active.append(entry)

        energy_out = {
            "enabled": bool(energy_cfg.get("enabled", False)) or any(
                x is not None for x in (pv_w, load_w, soc_raw, bp_w)
            ),
            "pv_power_w": pv_w,
            "pv_power_kw": round(pv_w / 1000.0, 2) if pv_w is not None else None,
            "load_power_w": load_w,
            "load_power_kw": round(load_w / 1000.0, 2) if load_w is not None else None,
            "battery_soc_pct": round(soc_raw, 1) if soc_raw is not None else None,
            "battery_power_w": bp_w,
            "battery_power_kw": round(bp_w / 1000.0, 2) if bp_w is not None else None,
            "battery_flow": battery_flow,
            "grid_voltage_v": round(grid_v_raw, 1) if grid_v_raw is not None else None,
            "offgrid_shed": offgrid_shed,
            "inverter_fault": inverter_fault,
            "today_pv_kwh": today_pv_kwh,
            "today_load_kwh": today_load_kwh,
            "battery_kwh_capacity": bat_kwh,
            "pv_peak_w": _safe_float(energy_cfg.get("pv_peak_w")) or 0.0,
            "soc_rate_pct_per_hour": soc_rate_per_hour,
            "estimated_hours_to_reserve": estimated_hours_to_reserve,
            "heavy_loads_active": heavy_loads_active,
        }

        # 7. Device health: offline (unavailable/unknown >= offline_threshold_min) & stale (via /api/template ONLY!)
        offline_entities: list[dict[str, Any]] = []
        critical_offline: list[dict[str, Any]] = []
        stale_entities: list[dict[str, Any]] = []

        for eid, obj in sorted(states.items()):
            domain = eid.split(".", 1)[0].lower()
            st_val = str(obj.get("state") or "").strip().lower()
            eid_l = eid.lower()

            # 7a. Offline check
            if domain not in _STATELESS_OFFLINE_EXEMPT_DOMAINS and st_val in ("unavailable", "unknown"):
                lc_dt = _parse_iso_utc(obj.get("last_changed"))
                if lc_dt is not None:
                    offline_min = max(0.0, (now_utc - lc_dt).total_seconds() / 60.0)
                elif eid in offline_seen:
                    offline_min = max(0.0, (now_epoch - float(offline_seen[eid])) / 60.0)
                else:
                    offline_min = 0.0

                if offline_min >= float(offline_threshold_min):
                    is_crit = any(k in eid_l for k in _CRITICAL_OFFLINE_KEYWORDS) or eid in energy_keys.values()
                    rec = {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "state": st_val,
                        "offline_minutes": int(round(offline_min)),
                        "critical": is_crit,
                    }
                    offline_entities.append(rec)
                    if is_crit:
                        critical_offline.append(rec)
                continue

            # 7b. Stale telemetry check — ONLY evaluated when live_last_reported from POST /api/template is present
            #     (avoids false positives from home-assistant/core#181392 on REST /api/states!).
            if eid not in live_lr:
                continue
            group, thresh_min = _classify_sensor_staleness_group(eid, obj, energy_keys)
            if group is None or thresh_min is None:
                continue

            # Nighttime PV = 0 W exemption (18:00–06:00)
            if is_night_pv_window and _is_pv_power_entity(eid, energy_keys):
                pv_num = _safe_float(obj.get("state"))
                if pv_num is not None and abs(pv_num) <= 5.0:
                    continue

            lr_dt = _parse_iso_utc(live_lr.get(eid))
            if lr_dt is None:
                continue
            age_min = max(0.0, (now_utc - lr_dt).total_seconds() / 60.0)
            if age_min > float(thresh_min):
                stale_entities.append(
                    {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "sensor_group": group,
                        "stale_minutes": int(round(age_min)),
                        "threshold_minutes": thresh_min,
                        "last_reported": live_lr.get(eid),
                        "state": obj.get("state"),
                    }
                )

        device_health = {
            "offline_count": len(offline_entities),
            "critical_offline_count": len(critical_offline),
            "offline_entities": offline_entities,
            "critical_offline_entities": critical_offline,
            "stale_count": len(stale_entities),
            "stale_entities": stale_entities,
            "stale_check_active": len(live_lr) > 0,
        }

        return {
            "timestamp": now_epoch,
            "local_time": now_local.strftime("%H:%M %d/%m/%Y"),
            "local_hour": local_hour,
            "house_name": str(house.get("name") or "Ngôi nhà thông minh"),
            "data_freshness": data_freshness,
            "presence": {
                "people_home_count": len(people_home),
                "people_away_count": len(people_away),
                "people_unknown_count": len(people_unknown),
                "family_home": len(people_home) > 0,
                "people_home": people_home,
                "people_away": people_away,
                "occupied_rooms": occupied_rooms,
                "empty_rooms": empty_rooms,
                "unknown_occupancy_rooms": unknown_occupancy_rooms,
            },
            "device_counts": device_counts,
            "energy": energy_out,
            "rooms": rooms_out,
            "anomalies": {
                "ac_in_empty_rooms": ac_in_empty_rooms,
                "ac_ineffective_cooling": ac_ineffective_cooling,
                "devices_on_in_empty_rooms": devices_on_in_empty_rooms,
            },
            "device_health": device_health,
        }

    @staticmethod
    def to_llm_context(home_state: dict[str, Any]) -> dict[str, Any]:
        """Compact, exact deterministic summary for Chat & Reasoning prompts (no truncation of counts)."""
        dc = home_state.get("device_counts") or {}
        pres = home_state.get("presence") or {}
        en = home_state.get("energy") or {}
        anom = home_state.get("anomalies") or {}
        dh = home_state.get("device_health") or {}
        fresh = home_state.get("data_freshness") or {}
        rooms = home_state.get("rooms") or {}

        return {
            "data_freshness": fresh,
            "presence": {
                "people_home_count": pres.get("people_home_count", 0),
                "people_away_count": pres.get("people_away_count", 0),
                "family_home": pres.get("family_home", False),
                "people_home": [p.get("name") for p in (pres.get("people_home") or [])],
                "people_away": [p.get("name") for p in (pres.get("people_away") or [])],
                "occupied_rooms": [r.get("name") for r in (pres.get("occupied_rooms") or [])],
                "empty_rooms": [r.get("name") for r in (pres.get("empty_rooms") or [])],
            },
            "exact_counts": {
                "total_active_devices": dc.get("total_active_devices", 0),
                "lights_on": (dc.get("lights") or {}).get("on", 0),
                "lights_total": (dc.get("lights") or {}).get("total", 0),
                "fans_on": (dc.get("fans") or {}).get("on", 0),
                "fans_total": (dc.get("fans") or {}).get("total", 0),
                "climates_on": (dc.get("climates") or {}).get("on", 0),
                "climates_total": (dc.get("climates") or {}).get("total", 0),
                "climates_by_mode": (dc.get("climates") or {}).get("by_mode") or {},
                "active_climates": (dc.get("climates") or {}).get("on_entities") or [],
                "covers_open": (dc.get("covers") or {}).get("open", 0),
                "locks_unlocked": (dc.get("locks") or {}).get("unlocked", 0),
                "monitored_switches_on": dc.get("monitored_switches_on") or [],
                "open_doors_windows": dc.get("open_doors_windows") or [],
            },
            "energy": en,
            "room_temperatures_c": {
                rinfo.get("name") or rid: rinfo.get("temperature_c")
                for rid, rinfo in rooms.items()
                if isinstance(rinfo, dict)
            },
            "anomalies": anom,
            "device_health": {
                "offline_count": dh.get("offline_count", 0),
                "critical_offline_entities": dh.get("critical_offline_entities") or [],
                "offline_entities": (dh.get("offline_entities") or [])[:15],
                "stale_count": dh.get("stale_count", 0),
                "stale_entities": dh.get("stale_entities") or [],
                "stale_check_active": dh.get("stale_check_active", False),
            },
        }
