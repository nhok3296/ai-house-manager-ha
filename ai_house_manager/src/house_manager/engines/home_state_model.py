"""Deterministic Home State Model: computes exact house facts in Python (zero LLM guessing)."""

from __future__ import annotations

import datetime
import time
from typing import Any

from house_manager.engines.incident_manager import match_exclusion_pattern

# Entities/domains that legitimately stay 'unknown' or go 'unavailable' when powered off (e.g. Android TV, remotes, buttons).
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
        "media_player",
        "remote",
        "update",
        "number",
        "select",
        "image",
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

_EVENT_SENSOR_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"enum", "timestamp", "date", "duration", "monetary", "data_size"}
)

_EVENT_SENSOR_NAME_TOKENS: tuple[str, ...] = (
    "last_event",
    "last_seen",
    "last_boot",
    "last_restart",
    "last_camera",
    "object_classification",
    "_classification",
    "_detected",
    "_active_count",
    "_count",
    "fault",
    "error",
    "alarm_code",
    "today_",
    "daily_",
    "monthly_",
    "yearly_",
    "total_energy",
    "firmware",
    "rssi",
    "linkquality",
    "ip_address",
    "uptime",
)

_LOAD_DEPENDENT_UNITS: frozenset[str] = frozenset(
    {"w", "kw", "mw", "a", "ma", "v", "mv", "va", "var", "hz"}
)

_LOAD_DEPENDENT_SUFFIXES: tuple[str, ...] = (
    "_power",
    "_watt",
    "_current",
    "_voltage",
    "_battery",
    "_battery_level",
    "_battery_voltage",
    "_cong_suat",
)

_SECURITY_BINARY_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"door", "window", "lock", "opening", "tamper", "smoke", "gas", "moisture"}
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

_SECURITY_DOMAINS: frozenset[str] = frozenset({"lock", "alarm_control_panel"})

_NON_MANAGED_ENTITY_CATEGORIES: frozenset[str] = frozenset({"diagnostic", "config"})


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


def _is_group_entity(state_obj: dict[str, Any]) -> bool:
    """Detect Home Assistant group entities (light/fan/cover/lock/switch groups carry list `entity_id` attr)."""
    attrs = state_obj.get("attributes") or {}
    members = attrs.get("entity_id")
    return isinstance(members, (list, tuple)) and len(members) > 0


def _is_non_managed_diagnostic(state_obj: dict[str, Any]) -> bool:
    attrs = state_obj.get("attributes") or {}
    cat = str(attrs.get("entity_category") or "").strip().lower()
    return cat in _NON_MANAGED_ENTITY_CATEGORIES


def _is_pv_power_entity(eid: str, energy_key_map: dict[str, str]) -> bool:
    pv_eid = str(energy_key_map.get("pv_total_power") or "").strip().lower()
    eid_l = eid.lower()
    if pv_eid and eid_l == pv_eid:
        return True
    return eid_l.startswith("sensor.") and ("pv" in eid_l or "solar" in eid_l) and "power" in eid_l


def _is_entity_disabled(state_obj: dict[str, Any], meta: dict[str, Any] | None = None) -> bool:
    attrs = state_obj.get("attributes") or {}
    if bool(attrs.get("disabled")) or bool(attrs.get("disabled_by")):
        return True
    if meta and (bool(meta.get("disabled")) or bool(meta.get("disabled_by"))):
        return True
    return False


def _infer_integration_group(
    eid: str,
    state_obj: dict[str, Any],
    energy_key_map: dict[str, str],
    meta: dict[str, Any] | None = None,
    room_id: str | None = None,
) -> tuple[str, str]:
    """Return (group_key, group_label) for integration/area grouping without hardcoding any specific house."""
    m = meta or {}
    attrs = state_obj.get("attributes") or {}

    cid = str(m.get("config_entry_id") or attrs.get("config_entry_id") or "").strip()
    integ = str(m.get("integration") or attrs.get("integration") or "").strip().lower()
    dev_id = str(m.get("device_id") or attrs.get("device_id") or "").strip()
    area = str(m.get("area") or attrs.get("area_name") or "").strip()

    if integ and cid:
        return f"integration:{integ}:{cid}", f"Integration {integ}"
    if integ:
        return f"integration:{integ}", f"Integration {integ}"
    if cid:
        return f"config_entry:{cid}", f"Integration ({cid[:8]})"
    if dev_id:
        return f"device:{dev_id}", f"Thiết bị ({dev_id[:8]})"
    if eid in energy_key_map.values():
        return "integration:energy_system", "Hệ thống năng lượng"
    # Generic prefix heuristic: share first token of object_id if structured (e.g. zigbee_*, solarman_*, frigate_*)
    obj_id = eid.split(".", 1)[-1].lower()
    parts = [p for p in obj_id.split("_") if p]
    if len(parts) >= 2 and len(parts[0]) >= 3:
        return f"prefix:{parts[0]}", f"Nhóm {parts[0]}"
    if area:
        return f"area:{area.lower()}", f"Khu vực {area}"
    if room_id:
        return f"room:{room_id}", f"Phòng {room_id}"
    return f"entity:{eid}", eid


def _classify_sensor_profile(
    eid: str,
    state_obj: dict[str, Any],
    energy_key_map: dict[str, str],
    monitoring_config: dict[str, Any] | None = None,
) -> tuple[str | None, int | None, str | None]:
    """Classify sensor telemetry profile into:
    - `periodic_telemetry` (default 15m): configured continuous core telemetry (e.g. inverter PV/load/SOC/grid)
    - `environment` (default 120m): weather & environmental sensors (temperature/humidity/CO2/AQI)
    - `load_dependent` (default None = NO stale alarm): appliance power/current/voltage that stays 0W/steady when idle
    - `event_driven` (default None = NO stale alarm): binary_sensor, locks, switches, total_increasing, fault/event sensors
    Returns `(profile, stale_threshold_min, exclusion_reason_if_no_stale)`.
    """
    mcfg = monitoring_config or {}
    thresholds = mcfg.get("telemetry_thresholds_min") or {}
    overrides = mcfg.get("entity_overrides") or {}
    muted = mcfg.get("muted_entities") or {}

    eid_l = eid.lower()
    if eid_l in muted:
        return None, None, f"Người dùng tắt giám sát: {muted[eid_l]}"
    if _is_non_managed_diagnostic(state_obj):
        return None, None, "Entity chẩn đoán/cấu hình (diagnostic/config)"

    ov = overrides.get(eid_l) if isinstance(overrides.get(eid_l), dict) else {}
    if ov.get("muted"):
        return None, None, f"Người dùng tắt giám sát: {ov.get('mute_reason') or 'Đã tắt'}"

    def _thresh_for(prof: str, fallback: int | None) -> int | None:
        if "stale_threshold_min" in ov:
            val = ov["stale_threshold_min"]
            return None if (val is None or int(val) <= 0) else int(val)
        if prof in thresholds:
            val = thresholds[prof]
            return None if (val is None or int(val) <= 0) else int(val)
        return fallback

    # Respect explicit user-configured sensor_profile override first
    if ov.get("sensor_profile"):
        prof = str(ov["sensor_profile"]).strip().lower()
        defaults = {"periodic_telemetry": 15, "environment": 120, "load_dependent": None, "event_driven": None}
        th = _thresh_for(prof, defaults.get(prof))
        reason = None if th is not None else f"Hồ sơ cảm biến '{prof}' không áp ngưỡng stale"
        return prof, th, reason

    domain = eid.split(".", 1)[0].lower()
    if domain in _EVENT_ONLY_DOMAINS:
        return "event_driven", None, "Domain sự kiện (chỉ cập nhật khi có sự kiện/thao tác)"

    attrs = state_obj.get("attributes") or {}
    dc = str(attrs.get("device_class") or "").strip().lower()
    sc = str(attrs.get("state_class") or "").strip().lower()

    if domain == "weather":
        th = _thresh_for("environment", 120)
        return "environment", th, (None if th is not None else "Đã tắt ngưỡng stale cho nhóm môi trường")

    if domain != "sensor":
        return "event_driven", None, "Domain không phải cảm biến telemetry định kỳ"

    # Event-driven or cumulative energy/diagnostic sensors -> NEVER stale!
    if (
        dc in _EVENT_SENSOR_DEVICE_CLASSES
        or sc in ("total", "total_increasing")
        or any(tok in eid_l for tok in _EVENT_SENSOR_NAME_TOKENS)
    ):
        return "event_driven", None, "Cảm biến sự kiện / tích lũy (không áp ngưỡng stale)"

    continuous_eids = {
        str(energy_key_map.get(k) or "").strip().lower()
        for k in _CONTINUOUS_ENERGY_KEYS
        if energy_key_map.get(k)
    }

    # Check configurable exclusion patterns BEFORE environment/telemetry selection so excluded entities
    # are never polled for stale telemetry or alerted on Zalo!
    if "stale_threshold_min" not in ov:
        fn_str = str(attrs.get("friendly_name") or eid)
        matched_rule = match_exclusion_pattern(eid, fn_str, mcfg, is_core_entity=(eid_l in continuous_eids))
        if matched_rule is not None:
            return "event_driven", None, str(matched_rule.get("reason") or "Loại trừ theo cấu hình giám sát")

    if eid_l in continuous_eids:
        th = _thresh_for("periodic_telemetry", 15)
        return "periodic_telemetry", th, (None if th is not None else "Đã tắt ngưỡng stale cho telemetry định kỳ")

    if dc in _ENVIRONMENT_DEVICE_CLASSES:
        th = _thresh_for("environment", 120)
        return "environment", th, (None if th is not None else "Đã tắt ngưỡng stale cho nhóm môi trường")

    # Electrical / auxiliary battery sensors NOT in core continuous energy_system keys
    # (e.g. smart plugs, appliance power/current, auxiliary battery voltages) are load-dependent:
    # they legitimately sit at 0W or constant voltage and MUST NEVER trigger stale alerts!
    unit_l = str(attrs.get("unit_of_measurement") or "").strip().lower()
    if (
        dc in _CONTINUOUS_TELEMETRY_DEVICE_CLASSES
        or dc == "battery"
        or unit_l in _LOAD_DEPENDENT_UNITS
        or eid_l.endswith(_LOAD_DEPENDENT_SUFFIXES)
    ):
        th = _thresh_for("load_dependent", None)
        reason = None if th is not None else "Cảm biến phụ thuộc tải / pin phụ (không báo stale khi giá trị đứng yên)"
        return "load_dependent", th, reason

    # Explicit user stale threshold on any other sensor still works
    if "stale_threshold_min" in ov and ov["stale_threshold_min"] is not None:
        th = _thresh_for("periodic_telemetry", 15)
        if th is not None:
            return "periodic_telemetry", th, None

    return "event_driven", None, "Cảm biến không định kỳ / cập nhật theo sự kiện"


def _classify_sensor_staleness_group(
    eid: str,
    state_obj: dict[str, Any],
    energy_key_map: dict[str, str],
    monitoring_config: dict[str, Any] | None = None,
) -> tuple[str | None, int | None]:
    """Backwards-compatible wrapper returning (profile_name, stale_threshold_minutes) or (None, None)."""
    prof, th, _ = _classify_sensor_profile(eid, state_obj, energy_key_map, monitoring_config)
    if th is None:
        return None, None
    return prof, th


def select_telemetry_entities_for_template(
    states: dict[str, dict[str, Any]],
    house_profile: dict[str, Any] | None = None,
    max_entities: int = 25,
    monitoring_config: dict[str, Any] | None = None,
) -> list[str]:
    """Select ONLY periodic telemetry & environment entities eligible for stale verification via POST /api/template."""
    hp = house_profile or {}
    house = hp.get("house") or {}
    energy_keys = (house.get("energy_system") or {}).get("key_entities") or {}
    weather_eid = str((house.get("weather_and_rain") or {}).get("weather_entity") or "").strip()

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(eid: str) -> None:
        if eid and eid in states and eid not in seen and len(ordered) < max_entities:
            grp, th = _classify_sensor_staleness_group(eid, states[eid], energy_keys, monitoring_config)
            if grp is not None and th is not None:
                seen.add(eid)
                ordered.append(eid)

    # 1. Configured continuous energy telemetry first (highest priority)
    for key in sorted(_CONTINUOUS_ENERGY_KEYS):
        eid = str(energy_keys.get(key) or "").strip()
        _add(eid)

    # 2. Primary weather entity
    _add(weather_eid)

    # 3. Remaining eligible periodic / environment / user-overridden sensors present in HA
    for eid in sorted(states.keys()):
        if len(ordered) >= max_entities:
            break
        _add(eid)

    return ordered


def _collect_managed_entities_by_domain(house_profile: dict[str, Any]) -> dict[str, set[str]]:
    """Collect explicitly managed physical device entities from house_profile across rooms & routines."""
    house = house_profile.get("house") or {}
    rooms_cfg = house_profile.get("rooms") or {}
    doors_cfg = house.get("doors") or {}
    routines_cfg = house.get("routines_entities") or {}
    managed_override = house.get("managed_entities") or {}

    managed: dict[str, set[str]] = {
        "light": set(),
        "fan": set(),
        "climate": set(),
        "cover": set(),
        "lock": set(),
    }

    def _add(raw_eid: Any) -> None:
        eid = str(raw_eid or "").strip()
        if "." not in eid:
            return
        dom = eid.split(".", 1)[0].lower()
        if dom in managed:
            managed[dom].add(eid)

    for rcfg in rooms_cfg.values():
        if not isinstance(rcfg, dict):
            continue
        for grp in ("lights", "fans", "climates", "covers", "locks"):
            for eid in rcfg.get(grp) or []:
                _add(eid)

    for eid in doors_cfg.get("exterior_security_lights") or []:
        _add(eid)
    _add(doors_cfg.get("main_lock"))

    for item in routines_cfg.get("curtains") or []:
        if isinstance(item, dict):
            _add(item.get("entity_id"))
        else:
            _add(item)
    for eid in routines_cfg.get("morning_ac_entities") or []:
        _add(eid)

    if isinstance(managed_override, dict):
        for dom_key, eids in managed_override.items():
            if isinstance(eids, (list, tuple, set)):
                for eid in eids:
                    _add(eid)
    elif isinstance(managed_override, (list, tuple, set)):
        for eid in managed_override:
            _add(eid)

    return managed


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
        telemetry_check: dict[str, Any] | None = None,
        soc_history: list[tuple[float, float]] | None = None,
        battery_power_history: list[tuple[float, float]] | None = None,
        ha_connected: bool = True,
        last_sync_ts: float = 0.0,
        offline_first_seen: dict[str, float] | None = None,
        ever_valid_entities: set[str] | None = None,
        entity_metadata: dict[str, dict[str, Any]] | None = None,
        monitoring_config: dict[str, Any] | None = None,
        energy_limits: dict[str, Any] | None = None,
        now_dt: datetime.datetime | None = None,
        now_ts: float | None = None,
        offline_threshold_min: int | None = None,
        max_telemetry_check_age_sec: float = 600.0,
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
        offline_seen = offline_first_seen or {}
        ever_valid = ever_valid_entities or set()
        ent_meta = entity_metadata or {}
        mcfg = monitoring_config or {}
        elim = energy_limits or {}
        eff_offline_thresh = (
            int(offline_threshold_min)
            if offline_threshold_min is not None
            else int(mcfg.get("offline_threshold_min", 15))
        )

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
                "room_trackers",
                "cameras",
                "media_players",
            ):
                for eid in rcfg.get(grp) or []:
                    if eid not in entity_room:
                        entity_room[eid] = (rid, rname)

        # 1. Telemetry stale-check metadata & HA connection freshness
        #    NEVER reuse old last_reported data when refresh failed or expired!
        expected_telemetry_eids = select_telemetry_entities_for_template(states, hp, monitoring_config=mcfg)
        raw_tc = dict(telemetry_check) if isinstance(telemetry_check, dict) else None
        raw_lr = dict(live_last_reported or {})

        stale_check_error: str | None = None
        stale_checked_at: float | None = None
        unchecked_telemetry: list[str] = []
        effective_lr: dict[str, str] = {}

        if not ha_connected:
            stale_check_status = "failed"
            stale_check_error = "Mất kết nối Home Assistant"
            unchecked_telemetry = list(expected_telemetry_eids)
        elif raw_tc is not None:
            tc_status = str(raw_tc.get("status") or "not_run").strip().lower()
            stale_check_error = raw_tc.get("error")
            stale_checked_at = _safe_float(raw_tc.get("checked_at"))
            age_too_old = (
                stale_checked_at is not None
                and max_telemetry_check_age_sec > 0
                and (now_epoch - stale_checked_at) > max_telemetry_check_age_sec
            )
            if tc_status in ("failed", "not_run"):
                stale_check_status = tc_status
                unchecked_telemetry = list(raw_tc.get("unchecked_entities") or expected_telemetry_eids)
            elif age_too_old and tc_status in ("ok", "partial"):
                stale_check_status = "expired"
                stale_check_error = "Dữ liệu kiểm tra last_reported đã quá hạn"
                unchecked_telemetry = list(expected_telemetry_eids)
            elif tc_status == "not_applicable":
                stale_check_status = "not_applicable"
                unchecked_telemetry = []
            else:
                # ok or partial
                effective_lr = {
                    str(k): str(v).strip()
                    for k, v in raw_lr.items()
                    if v is not None and str(v).strip()
                }
                req_eids = list(raw_tc.get("requested_entities") or expected_telemetry_eids)
                unchecked_telemetry = [e for e in req_eids if e not in effective_lr]
                if not req_eids:
                    stale_check_status = "not_applicable"
                elif not effective_lr:
                    stale_check_status = "failed"
                    stale_check_error = stale_check_error or "Không đọc được last_reported nào"
                elif unchecked_telemetry:
                    stale_check_status = "partial"
                else:
                    stale_check_status = "ok"
        elif raw_lr:
            # Direct live_last_reported dict passed (e.g. unit test without explicit telemetry_check)
            effective_lr = {
                str(k): str(v).strip()
                for k, v in raw_lr.items()
                if v is not None and str(v).strip()
            }
            unchecked_telemetry = [e for e in expected_telemetry_eids if e not in effective_lr]
            if not expected_telemetry_eids:
                stale_check_status = "ok" if effective_lr else "not_applicable"
            elif not effective_lr:
                stale_check_status = "failed"
            elif unchecked_telemetry:
                stale_check_status = "partial"
            else:
                stale_check_status = "ok"
        else:
            stale_check_status = "not_applicable" if not expected_telemetry_eids else "not_run"
            unchecked_telemetry = list(expected_telemetry_eids)

        data_age_sec = round(max(0.0, now_epoch - last_sync_ts), 1) if last_sync_ts > 0 else None
        is_stale_snapshot = (not ha_connected) or (data_age_sec is not None and data_age_sec > 300.0)
        data_freshness = {
            "ha_connected": bool(ha_connected),
            "last_sync_ts": last_sync_ts,
            "data_age_sec": data_age_sec,
            "is_stale_snapshot": is_stale_snapshot,
            "stale_check_active": stale_check_status in ("ok", "partial"),
            "stale_check_status": stale_check_status,
            "stale_checked_at": stale_checked_at,
            "stale_check_error": stale_check_error,
            "last_reported_source": "api_template" if stale_check_status in ("ok", "partial") else "unavailable",
        }

        # 2. Household members & house-level presence (distinct from room-level occupancy!)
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
                "assigned_room": str(mprof.get("room") or ""),
                "state": st_val,
            }
            if st_val == "home":
                people_home.append(rec)
            elif st_val == "not_home":
                people_away.append(rec)
            else:
                people_unknown.append(rec)

        # Future ESP32 / BLE room-level person trackers (e.g. ESPresense / Bermuda BLE):
        # house.room_presence_trackers: {"person.nguyen": "sensor.espresense_nguyen"}
        # where tracker state matches room_id, room.tracker_area, or room.name.
        room_presence_trackers = house.get("room_presence_trackers") or {}
        room_aliases: dict[str, str] = {}
        for rid, rcfg in rooms_cfg.items():
            if not isinstance(rcfg, dict):
                continue
            room_aliases[rid.strip().lower()] = rid
            rname_l = str(rcfg.get("name") or "").strip().lower()
            if rname_l:
                room_aliases[rname_l] = rid
            for alias in rcfg.get("tracker_areas") or ([] if not rcfg.get("tracker_area") else [rcfg["tracker_area"]]):
                a_l = str(alias or "").strip().lower()
                if a_l:
                    room_aliases[a_l] = rid

        tracker_occupants_by_room: dict[str, list[dict[str, str]]] = {}
        if isinstance(room_presence_trackers, dict):
            for peid, tracker_eid in room_presence_trackers.items():
                t_eid = str(tracker_eid or "").strip()
                if not t_eid or t_eid not in states:
                    continue
                t_state = str((states.get(t_eid) or {}).get("state") or "").strip().lower()
                if not t_state or t_state in ("unknown", "unavailable", "not_home", "away", "none", "off"):
                    continue
                matched_rid = room_aliases.get(t_state)
                if matched_rid:
                    tracker_occupants_by_room.setdefault(matched_rid, []).append(
                        {
                            "person_entity_id": str(peid),
                            "name": person_label_map.get(str(peid), _display_name(str(peid))),
                            "tracker_entity_id": t_eid,
                            "source": "esp32_room_tracker",
                        }
                    )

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

        # 3. Deterministic room occupancy — NEVER infer room occupancy from `person.* == home` alone!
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

            # Collect room-level presence/occupancy sensors & optional per-room ESP32 binary trackers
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

            room_tracker_eids = [str(t).strip() for t in (rcfg.get("room_trackers") or []) if str(t).strip()]
            active_room_trackers: list[dict[str, str]] = list(tracker_occupants_by_room.get(rid) or [])
            online_room_trackers = 0
            for teid in room_tracker_eids:
                if teid not in states:
                    continue
                tst = str((states.get(teid) or {}).get("state") or "").strip().lower()
                if tst not in ("unknown", "unavailable", ""):
                    online_room_trackers += 1
                if tst == "on" or room_aliases.get(tst) == rid:
                    active_room_trackers.append(
                        {
                            "person_entity_id": "",
                            "name": _display_name(teid),
                            "tracker_entity_id": teid,
                            "source": "esp32_room_tracker",
                        }
                    )

            m_home = [person_label_map.get(m, m) for m in room_members if person_state_map.get(m) == "home"]
            m_away = [person_label_map.get(m, m) for m in room_members if person_state_map.get(m) == "not_home"]
            m_known = [m for m in room_members if person_state_map.get(m) in ("home", "not_home")]
            all_owners_away = bool(room_members) and len(m_away) == len(room_members)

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
            if active_room_trackers:
                reasons.extend(
                    f"room_tracker:{t.get('name') or t.get('tracker_entity_id')}" for t in active_room_trackers
                )

            if active_pres or active_room_trackers:
                occ_status = "occupied"
                occ_confidence = "confirmed"
            elif guest_on:
                occ_status = "occupied"
                occ_confidence = "guest_override"
            elif all_owners_away and not active_pres and not active_room_trackers:
                # All assigned room owners are away from the house, no guest, no sensor/tracker activity
                occ_status = "empty"
                occ_confidence = "inferred_owners_away"
                reasons.append("all_owners_away")
            elif not room_members and (online_pres or online_room_trackers) and not active_pres and not active_room_trackers:
                # Common room with online room-level occupancy sensor(s) / ESP32 tracker all reporting clear
                occ_status = "empty"
                occ_confidence = "confirmed"
                reasons.append("room_sensors_clear")
            else:
                # Honest unknown: either no room-level sensor, OR an owner is in zone.home without room-level proof
                occ_status = "unknown"
                occ_confidence = "none"
                if m_home:
                    reasons.append("owner_home_no_room_level_sensor")

            # Per-room active devices, open doors, and temperature (honest: None if room has no temp source!)
            r_lights_on = [
                {"entity_id": eid, "name": _display_name(eid)}
                for eid in (rcfg.get("lights") or [])
                if eid in states and not _is_group_entity(states[eid]) and (states.get(eid) or {}).get("state") == "on"
            ]
            r_fans_on = [
                {
                    "entity_id": eid,
                    "name": _display_name(eid),
                    "percentage": ((states.get(eid) or {}).get("attributes") or {}).get("percentage"),
                }
                for eid in (rcfg.get("fans") or [])
                if eid in states and not _is_group_entity(states[eid]) and (states.get(eid) or {}).get("state") == "on"
            ]
            r_climates_active: list[dict[str, Any]] = []
            room_temp_c: float | None = None
            for ceid in rcfg.get("climates") or []:
                cobj = states.get(ceid)
                if not cobj or _is_group_entity(cobj):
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
                "occupancy_confidence": occ_confidence,
                "occupancy_reasons": reasons,
                "guest_mode": guest_on,
                "members_home": m_home,
                "members_away": m_away,
                "all_owners_away": all_owners_away,
                "members_known_count": len(m_known),
                "active_presence_sensors": active_pres,
                "room_tracker_occupants": active_room_trackers,
                "lights_on": r_lights_on,
                "fans_on": r_fans_on,
                "climates_active": r_climates_active,
                "open_doors": r_open_doors,
                "temperature_c": room_temp_c,
            }
            rooms_out[rid] = room_rec

            brief = {"room_id": rid, "name": rname, "confidence": occ_confidence, "reasons": reasons}
            if occ_status == "occupied":
                occupied_rooms.append(brief)
            elif occ_status == "empty":
                empty_rooms.append(brief)
            else:
                unknown_occupancy_rooms.append({"room_id": rid, "name": rname, "members_home": m_home})

        # 4. Exact deterministic device counts with Managed Scope + Group Deduplication + Strict Consistency
        managed_by_domain = _collect_managed_entities_by_domain(hp)
        explicit_excluded = {str(x).strip() for x in (house.get("excluded_entities") or []) if str(x).strip()}
        scope_by_domain: dict[str, str] = {
            dom: ("configured_scope" if len(eids) > 0 else "all_physical_fallback")
            for dom, eids in managed_by_domain.items()
        }
        excluded_groups: list[str] = []
        unmanaged_entities: dict[str, list[str]] = {
            "lights": [],
            "fans": [],
            "climates": [],
            "covers": [],
            "locks": [],
        }

        def _is_in_managed_scope(domain: str, eid: str, obj: dict[str, Any]) -> bool:
            if eid in explicit_excluded:
                return False
            if _is_group_entity(obj):
                excluded_groups.append(eid)
                return False
            if _is_non_managed_diagnostic(obj):
                return False
            managed_set = managed_by_domain.get(domain)
            if managed_set:
                if eid in managed_set:
                    return True
                unmanaged_entities[f"{domain}s"].append(eid)
                return False
            return True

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
                if not _is_in_managed_scope("light", eid, obj):
                    continue
                lights_total += 1
                if st_val == "on":
                    lights_on.append({"entity_id": eid, "name": dname, "room_id": rm_id, "room": rm_name, "state": "on"})
                elif st_val in ("unavailable", "unknown", ""):
                    lights_unavail += 1
                else:
                    lights_off += 1

            elif domain == "fan":
                if not _is_in_managed_scope("fan", eid, obj):
                    continue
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
                elif st_val in ("unavailable", "unknown", ""):
                    fans_unavail += 1
                else:
                    fans_off += 1

            elif domain == "climate":
                if not _is_in_managed_scope("climate", eid, obj):
                    continue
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
                elif st_val in ("unavailable", "unknown", ""):
                    climates_unavail += 1
                else:
                    climates_off += 1

            elif domain == "cover":
                if not _is_in_managed_scope("cover", eid, obj):
                    continue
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
                elif st_val in ("unavailable", "unknown", ""):
                    covers_unavail += 1
                else:
                    covers_closed += 1

            elif domain == "lock":
                if not _is_in_managed_scope("lock", eid, obj):
                    continue
                locks_total += 1
                if st_val == "locked":
                    locks_locked += 1
                elif st_val in ("unavailable", "unknown", ""):
                    locks_unavail += 1
                else:
                    locks_unlocked.append({"entity_id": eid, "name": dname, "room_id": rm_id, "room": rm_name, "state": st_val})

            elif domain == "switch" and st_val == "on" and eid not in explicit_excluded and not _is_group_entity(obj):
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

            elif domain == "binary_sensor" and st_val == "on" and not _is_group_entity(obj):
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
            "scope_by_domain": scope_by_domain,
            "excluded_groups": excluded_groups,
            "unmanaged_entities": {k: v for k, v in unmanaged_entities.items() if v},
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

        # 6. Device health FIRST (accurate state classification: healthy | unknown | never_had_data |
        #    unavailable | integration_disconnected | stale_telemetry | disabled | nonexistent)
        offline_entities: list[dict[str, Any]] = []
        critical_offline: list[dict[str, Any]] = []
        unknown_entities: list[dict[str, Any]] = []
        stale_entities: list[dict[str, Any]] = []
        excluded_monitoring: list[dict[str, Any]] = []
        nonexistent_entities: list[dict[str, Any]] = []
        stale_entity_ids: set[str] = set()
        offline_entity_ids: set[str] = set()

        muted_map = {str(k).lower(): str(v) for k, v in (mcfg.get("muted_entities") or {}).items()}
        entity_overrides = {
            str(k).lower(): v for k, v in (mcfg.get("entity_overrides") or {}).items() if isinstance(v, dict)
        }
        domain_sev_cfg = {str(k).lower(): str(v).lower() for k, v in (mcfg.get("domain_severity") or {}).items()}

        # Configured security, camera, core energy & essential automation sets (derived dynamically from house_profile, ZERO hardcoding!)
        configured_security_eids: set[str] = set()
        configured_camera_eids: set[str] = set()
        configured_essential_eids: set[str] = set()

        main_lock_eid = str(doors_cfg.get("main_lock") or "").strip().lower()
        if main_lock_eid:
            configured_security_eids.add(main_lock_eid)
        for d_eid in exterior_doors_map.keys():
            configured_security_eids.add(d_eid.lower())
        fridge_eid = str(doors_cfg.get("fridge_door") or "").strip().lower()
        if fridge_eid:
            configured_essential_eids.add(fridge_eid)

        weather_cfg = house.get("weather_and_rain") or {}
        for wk in ("weather_entity", "rain_sensor", "heavy_rain_sensor"):
            wv = str(weather_cfg.get(wk) or "").strip().lower()
            if wv:
                configured_essential_eids.add(wv)

        for rcfg in rooms_cfg.values():
            if not isinstance(rcfg, dict):
                continue
            for c_eid in rcfg.get("cameras") or []:
                if c_eid:
                    configured_camera_eids.add(str(c_eid).strip().lower())
            for p_eid in rcfg.get("presence_sensors") or []:
                if p_eid:
                    configured_essential_eids.add(str(p_eid).strip().lower())
            for l_eid in rcfg.get("locks") or []:
                if l_eid:
                    configured_security_eids.add(str(l_eid).strip().lower())

        core_energy_eids: set[str] = {
            str(energy_keys.get(k) or "").strip().lower()
            for k in _CONTINUOUS_ENERGY_KEYS
            if energy_keys.get(k)
        }
        inv_fault_eid = str(energy_keys.get("inverter_fault") or "").strip().lower()
        if inv_fault_eid:
            core_energy_eids.add(inv_fault_eid)
        all_core_or_security_eids = core_energy_eids | configured_security_eids | configured_camera_eids

        def _is_security_door_binary(eid_l: str, domain: str, state_obj: dict[str, Any] | None) -> bool:
            if domain != "binary_sensor":
                return False
            if eid_l in configured_security_eids:
                return True
            dc = str(((state_obj or {}).get("attributes") or {}).get("device_class") or "").strip().lower()
            return dc in _SECURITY_BINARY_DEVICE_CLASSES

        def _is_dedicated_camera_server_binary(eid_l: str, domain: str) -> bool:
            """Only match a genuine binary camera-server health sensor — NEVER Frigate classification / last_camera sensors!"""
            if domain != "binary_sensor" or "camera_server" not in eid_l:
                return False
            non_health = (
                "occupancy",
                "motion",
                "person",
                "car",
                "motorcycle",
                "dog",
                "cat",
                "classification",
                "last_camera",
                "detected",
                "count",
            )
            return not any(tok in eid_l for tok in non_health)

        def _resolve_entity_severity(
            eid: str,
            domain: str,
            fault_kind: str,
            state_obj: dict[str, Any] | None = None,
            *,
            pattern_excluded: bool = False,
        ) -> str:
            ov = entity_overrides.get(eid.lower()) or {}
            # `unknown` / `never_had_data` / `nonexistent` / `diagnostic` / `config` / `disabled`
            # ALWAYS default to informational (dashboard only, NEVER Zalo spam!)
            if fault_kind in ("unknown", "never_had_data", "nonexistent", "diagnostic", "config", "disabled"):
                return "informational"
            if ov.get("severity") in ("critical", "warning", "informational"):
                return str(ov["severity"])
            if pattern_excluded:
                return "informational"
            if fault_kind == "stale_telemetry":
                return "warning"
            # True disconnect (`unavailable` / `integration_disconnected`)
            eid_l = eid.lower()
            if (
                domain in _SECURITY_DOMAINS
                or domain == "camera"
                or eid_l in configured_camera_eids
                or eid_l in configured_security_eids
                or _is_security_door_binary(eid_l, domain, state_obj)
                or _is_dedicated_camera_server_binary(eid_l, domain)
                or eid_l in core_energy_eids
            ):
                return "critical"
            if eid_l in configured_essential_eids:
                return "warning"
            dom_sev = domain_sev_cfg.get(domain)
            if dom_sev in ("critical", "warning", "informational"):
                return dom_sev
            return "informational"

        # Pre-pass: compute per-integration health counts so we distinguish:
        #   (a) single `unknown` sensor inside a healthy integration -> informational (NEVER offline!)
        #   (b) multiple entities in same integration simultaneously `unavailable` -> `integration_disconnected`!
        entity_group_map: dict[str, tuple[str, str]] = {}
        group_counts: dict[str, dict[str, int]] = {}
        for eid, obj in states.items():
            rm = entity_room.get(eid)
            gk, glabel = _infer_integration_group(eid, obj, energy_keys, ent_meta.get(eid), rm[0] if rm else None)
            entity_group_map[eid] = (gk, glabel)
            gc = group_counts.setdefault(gk, {"online": 0, "unavailable": 0, "unknown": 0})
            sv = str(obj.get("state") or "").strip().lower()
            if sv == "unavailable":
                gc["unavailable"] += 1
            elif sv in ("unknown", ""):
                gc["unknown"] += 1
            else:
                gc["online"] += 1

        for eid, obj in sorted(states.items()):
            domain = eid.split(".", 1)[0].lower()
            st_val = str(obj.get("state") or "").strip().lower()
            eid_l = eid.lower()
            meta = ent_meta.get(eid) or {}
            gk, glabel = entity_group_map.get(eid, (f"entity:{eid}", eid))
            gc = group_counts.get(gk, {"online": 0, "unavailable": 0, "unknown": 0})
            ov = entity_overrides.get(eid_l) or {}

            # 6.0 Exclusions: muted, disabled on HA, stateless domain, or diagnostic/config category
            if eid_l in muted_map or ov.get("muted"):
                excluded_monitoring.append(
                    {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "category": "muted",
                        "reason": muted_map.get(eid_l) or ov.get("mute_reason") or "Người dùng tắt giám sát",
                    }
                )
                continue
            if _is_entity_disabled(obj, meta):
                excluded_monitoring.append(
                    {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "category": "disabled",
                        "reason": "Entity đang bị vô hiệu hóa (disabled) trên Home Assistant",
                    }
                )
                continue
            if domain in _STATELESS_OFFLINE_EXEMPT_DOMAINS:
                excluded_monitoring.append(
                    {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "category": "stateless_domain",
                        "reason": f"Domain '{domain}' không lưu trạng thái liên tục (stateless)",
                    }
                )
                continue
            if _is_non_managed_diagnostic(obj):
                excluded_monitoring.append(
                    {
                        "entity_id": eid,
                        "name": _display_name(eid),
                        "category": "diagnostic_or_config",
                        "reason": "Entity chẩn đoán/cấu hình nội bộ (diagnostic/config)",
                    }
                )
                continue

            # 6.0b Configurable exclusion patterns (e.g. Last Camera, Object Classification, auxiliary battery voltages, load power plugs)
            disp_name = _display_name(eid)
            has_explicit_override = bool(ov.get("severity") or ov.get("stale_threshold_min") is not None)
            matched_excl = (
                None
                if has_explicit_override
                else match_exclusion_pattern(
                    eid,
                    disp_name,
                    mcfg,
                    is_core_entity=(eid_l in all_core_or_security_eids),
                )
            )
            if matched_excl is not None:
                excl_scope = str(matched_excl.get("scope") or "no_zalo").lower()
                attrs_ex = obj.get("attributes") or {}
                dc_ex = str(attrs_ex.get("device_class") or "").strip().lower()
                unit_ex = str(attrs_ex.get("unit_of_measurement") or "").strip().lower()
                is_load_dep_excl = domain == "sensor" and (
                    dc_ex in _CONTINUOUS_TELEMETRY_DEVICE_CLASSES
                    or unit_ex in _LOAD_DEPENDENT_UNITS
                    or eid_l.endswith(("_power", "_watt", "_current", "_cong_suat"))
                )
                excluded_monitoring.append(
                    {
                        "entity_id": eid,
                        "name": disp_name,
                        "category": "load_dependent" if is_load_dep_excl else "pattern_excluded",
                        "pattern": matched_excl.get("pattern"),
                        "reason": str(matched_excl.get("reason") or "Loại trừ theo cấu hình giám sát"),
                    }
                )
                if excl_scope == "exclude_all":
                    continue

            # 6a. `unknown` / `never_had_data` — NEVER defaulted to offline/disconnected, NEVER sends Zalo!
            if st_val in ("unknown", ""):
                lc_raw = obj.get("last_changed")
                lu_raw = obj.get("last_updated")
                has_ever_valid = eid in ever_valid
                state_class = "unknown" if has_ever_valid else "never_had_data"
                integ_healthy = gc["online"] > 0
                sev = _resolve_entity_severity(eid, domain, state_class, obj, pattern_excluded=(matched_excl is not None))
                unknown_entities.append(
                    {
                        "entity_id": eid,
                        "name": disp_name,
                        "state": st_val or "unknown",
                        "state_class": state_class,
                        "severity": sev,
                        "sensor_profile": "event_driven",
                        "excluded_from_zalo": True,
                        "exclusion_reason": (
                            str(matched_excl.get("reason"))
                            if matched_excl
                            else "Trạng thái unknown/chưa có dữ liệu — chỉ hiển thị dashboard, không gửi Zalo"
                        ),
                        "group_key": gk,
                        "group_label": glabel,
                        "integration_healthy": integ_healthy,
                        "verification_status": "integration_healthy" if integ_healthy else "unverified",
                        "last_changed": lc_raw,
                        "last_updated": lu_raw,
                    }
                )
                continue

            # 6b. `unavailable` — genuine disconnect (single entity vs integration-wide outage)
            if st_val == "unavailable":
                lc_dt = _parse_iso_utc(obj.get("last_changed"))
                if lc_dt is not None:
                    offline_min = max(0.0, (now_utc - lc_dt).total_seconds() / 60.0)
                elif eid in offline_seen:
                    offline_min = max(0.0, (now_epoch - float(offline_seen[eid])) / 60.0)
                else:
                    offline_min = 0.0

                if offline_min >= float(eff_offline_thresh):
                    is_integ_outage = gc["unavailable"] >= 2 and not gk.startswith("entity:")
                    state_class = "integration_disconnected" if is_integ_outage else "unavailable"
                    sev = _resolve_entity_severity(
                        eid,
                        domain,
                        state_class,
                        obj,
                        pattern_excluded=(matched_excl is not None),
                    )
                    prof_offline = (
                        "security"
                        if (domain in _SECURITY_DOMAINS or domain == "camera" or eid_l in configured_security_eids or eid_l in configured_camera_eids or _is_security_door_binary(eid_l, domain, obj))
                        else ("core_energy" if eid_l in core_energy_eids else (_classify_sensor_profile(eid, obj, energy_keys, mcfg)[0] or "general"))
                    )
                    rec = {
                        "entity_id": eid,
                        "name": disp_name,
                        "state": st_val,
                        "state_class": state_class,
                        "severity": sev,
                        "sensor_profile": prof_offline,
                        "excluded_from_zalo": bool(matched_excl is not None or sev == "informational"),
                        "exclusion_reason": (
                            str(matched_excl.get("reason"))
                            if matched_excl
                            else ("Sensor không trọng yếu — chỉ hiển thị dashboard" if sev == "informational" else None)
                        ),
                        "offline_minutes": int(round(offline_min)),
                        "critical": sev == "critical",
                        "group_key": gk,
                        "group_label": glabel,
                        "area": meta.get("area") or (entity_room[eid][1] if eid in entity_room else None),
                        "verification_status": "integration_outage" if is_integ_outage else "verified",
                    }
                    offline_entities.append(rec)
                    offline_entity_ids.add(eid)
                    if sev == "critical":
                        critical_offline.append(rec)
                continue

            # 6c. Telemetry profile & stale check — ONLY for periodic/environment/user-opted sensors!
            if matched_excl is not None:
                continue
            profile, thresh_min, excl_reason = _classify_sensor_profile(eid, obj, energy_keys, mcfg)
            if thresh_min is None:
                if domain == "sensor" and excl_reason:
                    excluded_monitoring.append(
                        {
                            "entity_id": eid,
                            "name": disp_name,
                            "category": profile or "excluded",
                            "reason": excl_reason,
                        }
                    )
                continue

            if eid not in effective_lr:
                continue

            # Nighttime PV = 0 W exemption (18:00–06:00)
            if is_night_pv_window and _is_pv_power_entity(eid, energy_keys):
                pv_num = _safe_float(obj.get("state"))
                if pv_num is not None and abs(pv_num) <= 5.0:
                    continue

            # Steady 100% full-charge SOC exemption when battery is NOT discharging
            soc_cfg_eid = str(energy_keys.get("battery_soc") or "").strip().lower()
            if soc_cfg_eid and eid_l == soc_cfg_eid:
                soc_num = _safe_float(obj.get("state"))
                bp_cfg_eid = str(energy_keys.get("battery_power") or "").strip()
                bp_val = _safe_float((states.get(bp_cfg_eid) or {}).get("state")) if bp_cfg_eid else None
                if soc_num is not None and soc_num >= 99.5 and (bp_val is None or bp_val <= 10.0):
                    continue

            # Check ALL available freshness timestamps (`last_reported`, `last_updated`, `last_changed`)
            # so a sensor whose HA metadata refreshed recently is NEVER falsely flagged stale!
            ts_candidates = [
                dt
                for dt in (
                    _parse_iso_utc(effective_lr.get(eid)),
                    _parse_iso_utc(obj.get("last_updated")),
                    _parse_iso_utc(obj.get("last_changed")),
                )
                if dt is not None
            ]
            if not ts_candidates:
                continue
            newest_dt = max(ts_candidates)
            age_min = max(0.0, (now_utc - newest_dt).total_seconds() / 60.0)
            if age_min > float(thresh_min):
                sev = _resolve_entity_severity(eid, domain, "stale_telemetry", obj, pattern_excluded=False)
                explicit_stale_ov = "stale_threshold_min" in ov and ov["stale_threshold_min"] is not None
                stale_entity_ids.add(eid)
                stale_entities.append(
                    {
                        "entity_id": eid,
                        "name": disp_name,
                        "sensor_group": profile,
                        "sensor_profile": profile,
                        "state_class": "stale_telemetry",
                        "severity": sev,
                        "explicit_stale_override": explicit_stale_ov,
                        "stale_minutes": int(round(age_min)),
                        "threshold_minutes": thresh_min,
                        "last_reported": effective_lr.get(eid),
                        "last_updated": obj.get("last_updated"),
                        "last_changed": obj.get("last_changed"),
                        "state": obj.get("state"),
                        "group_key": gk,
                        "group_label": glabel,
                        "area": meta.get("area") or (entity_room[eid][1] if eid in entity_room else None),
                        "verification_status": "verified",
                    }
                )

        # 6d. Nonexistent configured entities (configured in house_profile / overrides but absent from HA states)
        if ha_connected and states:
            configured_check_eids: set[str] = set()
            for v in energy_keys.values():
                if v:
                    configured_check_eids.add(str(v).strip())
            if main_lock_eid:
                configured_check_eids.add(str(doors_cfg.get("main_lock")).strip())
            for rcfg in rooms_cfg.values():
                if not isinstance(rcfg, dict):
                    continue
                for grp in ("climates", "lights", "fans", "presence_sensors"):
                    for ce in rcfg.get(grp) or []:
                        if ce:
                            configured_check_eids.add(str(ce).strip())
            for ce in sorted(configured_check_eids):
                if ce not in states and ce.lower() not in muted_map and not (entity_overrides.get(ce.lower()) or {}).get("muted"):
                    nonexistent_entities.append(
                        {
                            "entity_id": ce,
                            "name": _display_name(ce),
                            "state_class": "nonexistent",
                            "severity": _resolve_entity_severity(ce, ce.split(".", 1)[0].lower(), "nonexistent"),
                            "reason": "Được khai báo trong cấu hình nhưng không tồn tại trên Home Assistant",
                        }
                    )

        # 6e. Zigbee-only availability tracking (strictly Zigbee devices: Z2M `*_availability` or ZHA/Z2M devices)
        #     Deduplicated per physical Zigbee device; completely ignores Android TV, buttons, non-Zigbee sensors, unknown & stale!
        zigbee_offline_by_dev: dict[str, dict[str, Any]] = {}
        for eid, obj in sorted(states.items()):
            domain = eid.split(".", 1)[0].lower()
            eid_l = eid.lower()
            if domain in _STATELESS_OFFLINE_EXEMPT_DOMAINS or _is_non_managed_diagnostic(obj):
                continue
            ov = entity_overrides.get(eid_l) or {}
            if eid_l in muted_map or ov.get("muted"):
                continue
            meta = ent_meta.get(eid) or {}
            if _is_entity_disabled(obj, meta):
                continue
            attrs = obj.get("attributes") or {}
            st_val = str(obj.get("state") or "").strip().lower()
            integ = str(meta.get("integration") or attrs.get("integration") or "").strip().lower()
            is_z2m_avail = eid_l.endswith("_availability") and domain in ("binary_sensor", "sensor")
            is_zigbee_integ = integ in ("zha", "mqtt", "zigbee2mqtt", "deconz") or ("linkquality" in attrs)

            if is_z2m_avail:
                # Zigbee2MQTT availability entity: 'off' / 'offline' / 'unavailable' means device offline; NEVER 'unknown'!
                is_offline_zb = st_val in ("off", "offline", "unavailable")
            elif is_zigbee_integ:
                # Non-availability entity on a Zigbee integration: ONLY genuine 'unavailable' (NEVER 'unknown'!)
                is_offline_zb = st_val == "unavailable"
            else:
                continue

            if not is_offline_zb:
                continue

            lc_dt = _parse_iso_utc(obj.get("last_changed"))
            if lc_dt is not None:
                off_min = max(0.0, (now_utc - lc_dt).total_seconds() / 60.0)
            elif eid in offline_seen:
                off_min = max(0.0, (now_epoch - float(offline_seen[eid])) / 60.0)
            else:
                off_min = 0.0
            if off_min < float(eff_offline_thresh):
                continue

            # Deduplicate per physical Zigbee device (by HA device_id or stripped base name)
            dev_id = str(meta.get("device_id") or attrs.get("device_id") or "").strip()
            obj_part = eid_l.split(".", 1)[-1]
            base_slug = obj_part[: -len("_availability")] if obj_part.endswith("_availability") else obj_part.rsplit("_", 1)[0]
            dev_key = f"device:{dev_id}" if dev_id else f"zigbee:{base_slug}"
            raw_name = _display_name(eid)
            clean_name = raw_name.replace(" Availability", "").replace(" availability", "").replace(" Tính khả dụng", "").strip() or raw_name
            cur = zigbee_offline_by_dev.get(dev_key)
            if cur is None or is_z2m_avail or off_min > cur["offline_minutes"]:
                zigbee_offline_by_dev[dev_key] = {
                    "device_key": dev_key,
                    "entity_id": eid,
                    "name": clean_name,
                    "state": st_val,
                    "state_class": "zigbee_offline",
                    "severity": "warning",
                    "sensor_profile": "zigbee_availability",
                    "offline_minutes": int(round(off_min)),
                    "integration": integ or "zigbee",
                    "group_key": f"integration:{integ or 'zigbee'}",
                    "group_label": f"Zigbee ({integ or 'zigbee2mqtt'})",
                    "area": meta.get("area") or (entity_room[eid][1] if eid in entity_room else None),
                    "verification_status": "verified",
                }
        zigbee_offline_entities = sorted(zigbee_offline_by_dev.values(), key=lambda x: x["name"].lower())

        # Honest health conclusion — NEVER claim "healthy" when stale check failed / not_run / partial / expired!
        if critical_offline or stale_entities:
            health_conclusion = "unhealthy"
        elif stale_check_status in ("failed", "not_run", "expired"):
            health_conclusion = "unknown"
        elif stale_check_status == "partial":
            health_conclusion = "degraded_partial"
        else:
            health_conclusion = "healthy"

        device_health = {
            "offline_count": len(offline_entities),
            "critical_offline_count": len(critical_offline),
            "offline_entities": offline_entities,
            "critical_offline_entities": critical_offline,
            "unknown_count": len(unknown_entities),
            "unknown_entities": unknown_entities,
            "nonexistent_count": len(nonexistent_entities),
            "nonexistent_entities": nonexistent_entities,
            "stale_count": len(stale_entities),
            "stale_entities": stale_entities,
            "zigbee_offline_count": len(zigbee_offline_entities),
            "zigbee_offline_entities": zigbee_offline_entities,
            "excluded_count": len(excluded_monitoring),
            "excluded_entities": excluded_monitoring,
            "stale_check_active": stale_check_status in ("ok", "partial"),
            "stale_check_status": stale_check_status,
            "stale_check_error": stale_check_error,
            "stale_checked_at": stale_checked_at,
            "unchecked_telemetry_entities": unchecked_telemetry,
            "telemetry_health_conclusion": health_conclusion,
        }

        # 7. Normalized Energy Model + Trustworthy Energy Prediction
        def _metric_val_unit(metric: str) -> tuple[float | None, str | None, str | None]:
            eid = str(energy_keys.get(metric) or "").strip()
            if not eid or eid not in states:
                return None, None, eid or None
            sobj = states[eid]
            unit = (sobj.get("attributes") or {}).get("unit_of_measurement")
            return _safe_float(sobj.get("state")), (str(unit) if unit is not None else None), eid

        pv_raw, pv_unit, _ = _metric_val_unit("pv_total_power")
        load_raw, load_unit, _ = _metric_val_unit("load_power")
        soc_raw, _, soc_eid = _metric_val_unit("battery_soc")
        bp_raw, bp_unit, bp_eid = _metric_val_unit("battery_power")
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

        def _is_energy_metric_fresh(eid: str | None) -> bool:
            if not eid or eid not in states or not ha_connected or is_stale_snapshot:
                return False
            sobj = states.get(eid) or {}
            st_val = str(sobj.get("state") or "").strip().lower()
            if st_val in ("unavailable", "unknown", ""):
                return False
            if eid in offline_entity_ids or eid in stale_entity_ids:
                return False
            # Never trust freshness if /api/template refresh failed, expired, or left this sensor unchecked in partial mode
            if stale_check_status in ("failed", "expired"):
                return False
            if stale_check_status == "partial" and eid in unchecked_telemetry:
                return False
            if eid in effective_lr:
                lr_dt = _parse_iso_utc(effective_lr.get(eid))
                if lr_dt is None or ((now_utc - lr_dt).total_seconds() / 60.0) > 15.0:
                    return False
                return True
            # Fallback when /api/template has not run yet (not_run): verify state timestamp if present, else fresh sync
            raw_ts = sobj.get("last_reported") or sobj.get("last_updated") or sobj.get("last_changed")
            if raw_ts:
                st_dt = _parse_iso_utc(raw_ts)
                if st_dt is None or ((now_utc - st_dt).total_seconds() / 60.0) > 15.0:
                    return False
                return True
            return last_sync_ts > 0 and not is_stale_snapshot

        soc_fresh = _is_energy_metric_fresh(soc_eid)
        bp_fresh = _is_energy_metric_fresh(bp_eid)

        # Rolling SOC change rate (%/hour): only when SOC is fresh, valid [0..100], span >= 5 min, latest sample recent
        soc_rate_per_hour: float | None = None
        if soc_fresh and soc_history and len(soc_history) >= 2:
            valid_samples = sorted(
                (float(ts), float(v))
                for ts, v in soc_history
                if (now_epoch - 7200.0) <= float(ts) <= (now_epoch + 5.0) and 0.0 <= float(v) <= 100.0
            )
            if len(valid_samples) >= 2:
                t0, s0 = valid_samples[0]
                t1, s1 = valid_samples[-1]
                dt_hours = (t1 - t0) / 3600.0
                if dt_hours >= (5.0 / 60.0) and (now_epoch - t1) <= 1200.0:
                    soc_rate_per_hour = round((s1 - s0) / dt_hours, 2)

        # Rolling average discharge power (W) over current contiguous discharge run in recent 15-min window
        avg_discharge_power_w: float | None = None
        if bp_fresh and battery_power_history:
            recent_bp = sorted(
                (float(ts), float(w))
                for ts, w in battery_power_history
                if (now_epoch - 900.0) <= float(ts) <= (now_epoch + 5.0)
            )
            contiguous_dis: list[tuple[float, float]] = []
            for ts_val, w_val in reversed(recent_bp):
                if w_val > 50.0:
                    contiguous_dis.append((ts_val, w_val))
                else:
                    break
            contiguous_dis.reverse()
            if (
                len(contiguous_dis) >= 2
                and (contiguous_dis[-1][0] - contiguous_dis[0][0]) >= 120.0
                and (now_epoch - contiguous_dis[-1][0]) <= 300.0
            ):
                avg_discharge_power_w = round(sum(w for _, w in contiguous_dis) / len(contiguous_dis), 1)

        # Energy Prediction with strict freshness, bounds, reserve, and average-discharge handling
        bat_kwh = _safe_float(energy_cfg.get("battery_kwh")) or 0.0
        reserve_soc = _safe_float(elim.get("critical_soc_pct")) or 15.0
        estimated_hours_to_reserve: float | None = None
        pred_reliable = False
        pred_status = "unreliable"
        pred_reason: str | None = None
        discharge_used_w: float | None = None
        power_source: str | None = None

        if not ha_connected or is_stale_snapshot:
            pred_reason = "ha_disconnected_or_stale_snapshot"
        elif bat_kwh <= 0:
            pred_reason = "missing_battery_capacity_kwh"
        elif soc_raw is None or bp_w is None:
            pred_reason = "missing_soc_or_battery_power"
        elif not (0.0 <= soc_raw <= 100.0):
            pred_reason = "invalid_soc_out_of_range"
        elif not soc_fresh or not bp_fresh:
            pred_reason = "stale_or_unverified_energy_telemetry"
        elif bp_w <= 50.0:
            pred_status = "not_discharging"
            pred_reliable = True
            pred_reason = "battery_charging_or_idle"
        elif soc_raw <= reserve_soc:
            pred_status = "at_or_below_reserve"
            pred_reliable = True
            estimated_hours_to_reserve = 0.0
            discharge_used_w = avg_discharge_power_w if avg_discharge_power_w is not None else bp_w
            power_source = "rolling_avg" if avg_discharge_power_w is not None else "instantaneous"
            pred_reason = f"soc_at_or_below_reserve_{reserve_soc:g}pct"
        else:
            discharge_used_w = avg_discharge_power_w if avg_discharge_power_w is not None else bp_w
            power_source = "rolling_avg" if avg_discharge_power_w is not None else "instantaneous"
            if discharge_used_w > 50.0:
                usable_kwh = bat_kwh * (soc_raw - reserve_soc) / 100.0
                estimated_hours_to_reserve = round(usable_kwh / (discharge_used_w / 1000.0), 2)
                pred_reliable = True
                pred_status = "ok"
            else:
                pred_status = "not_discharging"
                pred_reliable = True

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
            "battery_soc_pct": round(soc_raw, 1) if (soc_raw is not None and 0.0 <= soc_raw <= 100.0) else None,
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
            "prediction": {
                "reliable": pred_reliable,
                "status": pred_status,
                "reason": pred_reason,
                "estimated_hours_to_reserve": estimated_hours_to_reserve,
                "reserve_soc_pct": reserve_soc,
                "discharge_power_used_w": discharge_used_w,
                "avg_discharge_power_w": avg_discharge_power_w,
                "power_source": power_source,
                "soc_fresh": soc_fresh,
                "battery_power_fresh": bp_fresh,
            },
            "heavy_loads_active": heavy_loads_active,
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
                "unknown_occupancy_rooms": [r.get("name") for r in (pres.get("unknown_occupancy_rooms") or [])],
            },
            "exact_counts": {
                "scope_by_domain": dc.get("scope_by_domain") or {},
                "excluded_groups": dc.get("excluded_groups") or [],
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
                "stale_check_status": dh.get("stale_check_status", "not_run"),
                "unchecked_telemetry_entities": dh.get("unchecked_telemetry_entities") or [],
                "telemetry_health_conclusion": dh.get("telemetry_health_conclusion", "unknown"),
            },
        }
