"""HTTP API routes (health, context, events, decisions, actions, model switch)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from house_manager.api.cognitive_routes import (
    AuthPrincipal,
    SCOPE_LESSONS_ADMIN,
    SCOPE_PROCESS,
    SCOPE_READ,
    SCOPE_SERVICE_CHAT_UI,
    _require_any_scope,
    _require_human_admin,
    _require_scope,
    cognitive_router,
    redact_sensitive_payload,
)
from house_manager.engines.butler_utilities import ALL_UTILITY_KEYS
from house_manager.engines.butler_voice import PREVIEW_SCENARIOS, VOICE_STYLES
from house_manager.engines.notifier import CAMERA_LABELS, FRIENDLY_OVERRIDES
from house_manager.engines.policy_engine import ProposedAction
from house_manager.version import APP_VERSION, get_build_info
from house_manager.gui.windows_startup import (
    get_autostart_command,
    is_autostart_enabled,
    set_autostart,
    update_env_key,
)

router = APIRouter()
router.include_router(cognitive_router)

_LOG_SECRET_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._\-/+:=]{6,}|sk-[A-Za-z0-9._\-]{6,}|bot\d+:[A-Za-z0-9._\-]{6,})",
    re.IGNORECASE,
)


def _redact_log_line(line: str) -> str:
    return _LOG_SECRET_RE.sub("[REDACTED]", line)


def _require_human_process():
    """Require verified human (owner or human_roles_map operator) with SCOPE_PROCESS."""
    async def _dep(request: Request) -> AuthPrincipal:
        p = getattr(request.state, "auth_principal", None)
        if p is None:
            raise HTTPException(status_code=401, detail="Thiếu xác thực.")
        if p.principal_kind == "service" or not p.human_verified:
            raise HTTPException(status_code=403, detail="Chỉ chủ nhà hoặc thành viên được cấp quyền mới được chat điều khiển.")
        if not p.has_scope(SCOPE_PROCESS):
            raise HTTPException(status_code=403, detail="Thiếu quyền SCOPE_PROCESS.")
        return p
    return _dep


def _resolve_web_index() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / "house_manager" / "gui" / "web" / "index.html"
        if p.exists():
            return p
    return Path(__file__).resolve().parents[1] / "gui" / "web" / "index.html"


class ModelSwitchRequest(BaseModel):
    provider: str
    model: str = ""
    fallback_provider: str | None = None
    persist: bool = True


class ProviderConfigRequest(BaseModel):
    provider: str
    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False
    model: str | None = None
    vision_model: str | None = None
    set_as_primary: bool = True
    fallback_provider: str | None = None
    primary_remote_timeout_sec: float | None = Field(default=None, ge=10.0, le=180.0)


class ProviderTestRequest(BaseModel):
    provider: str | None = None


class ButlerChatRequest(BaseModel):
    message: str
    history: list[dict[str, str]] = Field(default_factory=list)


class ModeSwitchRequest(BaseModel):
    mode: str
    persist: bool = True


class KillSwitchRequest(BaseModel):
    enabled: bool
    reason: str = ""


class AutostartRequest(BaseModel):
    enabled: bool
    minimized: bool = True


class ActionRequest(BaseModel):
    domain: str
    service: str
    entity_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    reason: str = "Manual/API trigger"
    expected_state: str | None = None


class ZaloToggleRequest(BaseModel):
    enabled: bool


class ZaloTestRequest(BaseModel):
    title: str = "🏠 Quản gia chào gia đình"
    message: str = "Dạ em đã sẵn sàng trông coi ngôi nhà và sẽ báo cáo tự nhiên bằng tiếng Việt mỗi khi có việc cần lưu ý ạ."


class UtilityToggleRequest(BaseModel):
    feature: str
    enabled: bool


class BriefingTriggerRequest(BaseModel):
    send_zalo: bool = False


class WeatherBriefingTriggerRequest(BaseModel):
    send_zalo: bool = False
    speak_tts: bool = False


class RoomGuestRequest(BaseModel):
    room_id: str
    has_guest: bool


class MaintenanceMarkRequest(BaseModel):
    key: str


class HouseSetupSaveRequest(BaseModel):
    house_profile: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None
    policies: dict[str, Any] | None = None
    custom_utilities: list[dict[str, Any]] | None = None


class CustomUtilityRequest(BaseModel):
    type: str
    name: str
    enabled: bool = True
    presence_condition: str = "any"
    notify_channel: str = "zalo"
    time: str | None = None
    days: list[str] = Field(default_factory=list)
    entity_id: str | None = None
    service: str | None = None
    service_data: dict[str, Any] = Field(default_factory=dict)
    title: str | None = None
    message: str | None = None
    operator: str | None = None
    target_value: str | None = None
    for_seconds: int = 0
    cooldown_minutes: int = 15
    action_entity_id: str | None = None
    action_service: str | None = None
    action_data: dict[str, Any] = Field(default_factory=dict)
    interval_days: int | None = None
    last_done_date: str | None = None
    remind_hour: int | None = None
    repeat_every_days: int | None = None


class CustomUtilityToggleRequest(BaseModel):
    enabled: bool


class BuiltinUtilityConfigRequest(BaseModel):
    feature: str
    updates: dict[str, Any] = Field(default_factory=dict)


class CameraOccupancyZoneRequest(BaseModel):
    id: str | None = None
    name: str
    enabled: bool = True
    camera_entity: str = ""
    occupancy_sensors: list[str] | str = Field(default_factory=list)
    target_entities: list[str] | str = Field(default_factory=list)
    media_players: list[str] | str = Field(default_factory=list)
    confirm_empty_minutes: int = 10
    vision_verify: bool = True


class CameraOccupancyCheckRequest(BaseModel):
    execute_if_empty: bool = False


class TTSTestRequest(BaseModel):
    message: str = "Xin chào cả nhà, Quản gia AI đã kết nối loa phòng khách thành công ạ."


class VoiceConfigRequest(BaseModel):
    use_ai_generation: bool | None = None
    style: str | None = None


class VoicePreviewRequest(BaseModel):
    scenario: str = "curtain_open"
    style: str | None = None


class EntityFilterUpdateRequest(BaseModel):
    mode: str | None = None
    auto_exclude_noise_domains: bool | None = None
    auto_exclude_diagnostic: bool | None = None
    excluded_domains: list[str] | None = None
    excluded_entities: list[str] | None = None
    excluded_patterns: list[str] | None = None
    included_entities: list[str] | None = None


class EntityFilterBulkRequest(BaseModel):
    action: str  # exclude_entities | restore_entities | exclude_domain | restore_domain | add_pattern | remove_pattern | apply_preset
    entity_ids: list[str] = Field(default_factory=list)
    domain: str | None = None
    pattern: str | None = None
    preset: str | None = None


@router.get("/", response_class=HTMLResponse)
async def dashboard_ui() -> HTMLResponse:
    web_index = _resolve_web_index()
    if not web_index.exists():
        raise HTTPException(status_code=404, detail="Dashboard UI file not found")
    return HTMLResponse(
        content=web_index.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/gui/meta")
async def gui_meta(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    autostart_on = is_autostart_enabled()
    existing_cmd = get_autostart_command() or ""
    minimized_on = ("--minimized" in existing_cmd) if autostart_on else True
    cam_map = (sup.config.settings.get("security_vision") or {}).get("camera_map") or {}
    dyn_cameras = {
        k: str((v.get("label") if isinstance(v, dict) else None) or k.replace("_", " ").title())
        for k, v in cam_map.items()
    }
    if not dyn_cameras:
        dyn_cameras = dict(CAMERA_LABELS)
    house_cfg = (sup.config.house_profile or {}).get("house") or {}
    dyn_friendly = dict(FRIENDLY_OVERRIDES)
    if isinstance(house_cfg.get("friendly_names"), dict):
        dyn_friendly.update({str(k): str(v) for k, v in house_cfg["friendly_names"].items()})
    return {
        "version": APP_VERSION,
        "build_info": get_build_info(
            db_path=sup.config.db_file,
            config_dir=sup.config.config_dir,
            is_ha_addon=sup.config.is_ha_addon,
        ),
        "ha_url": sup.config.env.ha_url,
        "is_ha_addon": sup.config.is_ha_addon,
        "house_name": str(house_cfg.get("name") or "Ngôi nhà thông minh"),
        "energy_system": house_cfg.get("energy_system") or {},
        "energy_limits": sup.config.settings.get("energy_limits") or {},
        "autostart": autostart_on,
        "start_minimized": minimized_on,
        "zalo_enabled": sup.notifier.enabled if sup.notifier is not None else False,
        "butler_voice": sup.voice_engine.get_status() if hasattr(sup, "voice_engine") else {},
        "camera_labels": dyn_cameras,
        "friendly_names": dyn_friendly,
        "members": house_cfg.get("members") or {},
        "member_profiles": house_cfg.get("member_profiles") or {},
    }


@router.post("/gui/autostart", dependencies=[Depends(_require_human_admin())])
async def gui_autostart(body: AutostartRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        cmd = set_autostart(body.enabled, sup.config.base_dir, minimized=body.minimized)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"enabled": body.enabled, "minimized": body.minimized, "command": cmd}


@router.post("/gui/open-logs", dependencies=[Depends(_require_human_admin())])
async def gui_open_logs(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    log_dir = sup.config.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(log_dir))  # type: ignore[attr-defined]
    return {"opened": str(log_dir)}


@router.get("/logs/tail", dependencies=[Depends(_require_human_admin())])
async def get_logs_tail(request: Request, limit: int = 200) -> dict[str, Any]:
    sup = request.app.state.supervisor
    log_file = sup.config.log_dir / "house_manager.log"
    if not log_file.exists():
        return {"lines": []}
    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": [_redact_log_line(ln) for ln in lines[-max(1, min(limit, 1000)) :]]}


@router.get("/camera/snapshot/{camera_key}", dependencies=[Depends(_require_human_admin())])
async def get_camera_snapshot_proxy(camera_key: str, request: Request) -> Response:
    sup = request.app.state.supervisor
    cam_map = sup.config.settings.get("security_vision", {}).get("camera_map", {})
    cam_info = cam_map.get(camera_key)
    if not cam_info:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_key}' không tồn tại")
    try:
        jpg = await sup.ha_rest.get_camera_snapshot(cam_info["camera"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không lấy được ảnh camera: {exc}") from exc
    return Response(content=jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.get_health()


@router.get("/context")
async def get_context(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.context_engine.build_snapshot()


@router.get("/events")
async def get_events(request: Request, limit: int = 50) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"events": sup.event_engine.get_recent_events(limit=max(1, min(limit, 500)))}


def _resolve_device_name_for_api(sup: Any, entity_id: str | None) -> str:
    if not entity_id:
        return "Hệ thống"
    notifier = getattr(sup, "notifier", None)
    if notifier is not None and hasattr(notifier, "resolve_device_name"):
        return str(notifier.resolve_device_name(entity_id))
    hp = getattr(sup.config, "house_profile", None) or {}
    fn_map = (hp.get("house") or {}).get("friendly_names") or {}
    if entity_id in fn_map and fn_map[entity_id]:
        return str(fn_map[entity_id])
    st = sup.context_engine.get_state(entity_id)
    if st and (st.get("attributes") or {}).get("friendly_name"):
        return str(st["attributes"]["friendly_name"])
    return entity_id.split(".", 1)[-1].replace("_", " ").strip().capitalize() or entity_id


def _describe_action_vi(
    service: str,
    data: dict[str, Any] | None = None,
    before_state: str | None = None,
    after_state: str | None = None,
) -> str:
    """Turn a technical HA service + data payload into clear Vietnamese for the Audit History UI."""
    srv = (service or "").strip().lower()
    d = data if isinstance(data, dict) else {}
    hvac_vi = {
        "cool": "Làm lạnh",
        "dry": "Hút ẩm",
        "fan_only": "Quạt gió",
        "heat": "Sưởi",
        "heat_cool": "Tự động",
        "off": "Tắt",
    }
    if srv == "climate.set_temperature":
        temp = d.get("temperature")
        if temp is not None:
            try:
                t_val = float(temp)
                t_str = f"{t_val:g}°C"
            except (TypeError, ValueError):
                t_str = f"{temp}°C"
            return f"Chỉnh nhiệt độ → {t_str}"
        if after_state:
            return f"Chỉnh nhiệt độ → {after_state}"
        return "Chỉnh nhiệt độ điều hòa"
    if srv == "climate.set_hvac_mode":
        mode = str(d.get("hvac_mode") or after_state or "").lower()
        return f"Đổi chế độ → {hvac_vi.get(mode, mode or 'mới')}"
    if srv == "climate.turn_on":
        return "Bật điều hòa"
    if srv == "climate.turn_off":
        return "Tắt điều hòa"
    if srv == "fan.set_percentage":
        pct = d.get("percentage")
        if pct is not None:
            return f"Chỉnh tốc độ quạt → {pct}%"
        if after_state:
            return f"Chỉnh tốc độ quạt → {after_state}"
        return "Chỉnh tốc độ quạt"
    if srv == "fan.turn_on":
        return "Bật quạt"
    if srv == "fan.turn_off":
        return "Tắt quạt"
    if srv == "light.turn_on":
        br = d.get("brightness_pct")
        return f"Bật đèn ({br}%)" if br is not None else "Bật đèn"
    if srv == "light.turn_off":
        return "Tắt đèn"
    if srv == "cover.open_cover":
        return "Mở rèm"
    if srv == "cover.close_cover":
        return "Đóng rèm"
    if srv == "cover.stop_cover":
        return "Dừng rèm"
    if srv == "switch.turn_on":
        return "Bật công tắc"
    if srv == "switch.turn_off":
        return "Tắt công tắc"
    if srv == "vacuum.start":
        return "Cho robot bắt đầu dọn"
    if srv == "vacuum.return_to_base":
        return "Cho robot về dock sạc"
    if srv == "zalo_bot.send_photo":
        title = str(d.get("title") or "").strip()
        return f"Gửi ảnh Zalo: {title[:60]}" if title else "Gửi ảnh cảnh báo Zalo"
    if srv in ("zalo_bot.send_message", "notify.send_message"):
        title = str(d.get("title") or d.get("message") or "").strip()
        return f"Gửi tin Zalo: {title[:60]}" if title else "Gửi thông báo Zalo"
    if srv == "tts.speak":
        msg = str(d.get("message") or "").strip()
        return f"Đọc loa: {msg[:60]}" if msg else "Phát thông báo qua loa"
    if srv.endswith(".turn_on"):
        return "Bật thiết bị"
    if srv.endswith(".turn_off"):
        return "Tắt thiết bị"
    if not srv:
        return "Điều khiển thiết bị"
    return srv


def _format_ai_source(
    provider: str | None,
    model: str | None,
    used_fallback: bool | None,
    manager: str | None = None,
) -> dict[str, Any]:
    prov = str(provider or "").strip()
    mod = str(model or "").strip()
    mgr = str(manager or "").strip().lower()
    if prov or mod or used_fallback is not None:
        is_fb = bool(used_fallback)
        return {
            "ai_tier": "backup" if is_fb else "primary",
            "ai_tier_label": "AI Dự phòng" if is_fb else "AI Chính",
            "ai_provider": prov,
            "ai_model": mod,
            "ai_used_fallback": is_fb,
        }
    if mgr in ("api_gateway", "rollback"):
        return {
            "ai_tier": "manual",
            "ai_tier_label": "Thủ công",
            "ai_provider": "",
            "ai_model": "",
            "ai_used_fallback": None,
        }
    return {
        "ai_tier": "rule",
        "ai_tier_label": "Quy tắc",
        "ai_provider": "",
        "ai_model": "",
        "ai_used_fallback": None,
    }


@router.get("/decisions")
async def get_decisions(request: Request, limit: int = 30) -> dict[str, Any]:
    sup = request.app.state.supervisor
    clamped = max(1, min(limit, 500))
    decisions = await sup.memory_engine.get_recent_decisions(limit=clamped)
    # Fetch recent actions once to backfill execution outcomes for legacy decision rows
    recent_acts = await sup.memory_engine.get_recent_actions(limit=max(clamped * 3, 60))

    for d in decisions:
        d.update(
            _format_ai_source(
                d.get("ai_provider"),
                d.get("ai_model"),
                d.get("ai_used_fallback"),
                d.get("manager"),
            )
        )
        acts = list(d.get("actions") or [])
        execs = list(d.get("execution") or [])
        d_ts = float(d.get("ts") or 0.0)
        d_mgr = str(d.get("manager") or "")

        # Legacy fallback: if decision has no embedded execution list, match nearby action_results within ±15s
        if acts and not execs and d_ts > 0:
            matched: list[dict[str, Any]] = []
            for a_row in recent_acts:
                a_ts = float(a_row.get("ts") or 0.0)
                if abs(a_ts - d_ts) <= 15.0 and (not d_mgr or str(a_row.get("manager") or "") == d_mgr):
                    matched.append(a_row)
            execs = matched

        enriched_actions: list[dict[str, Any]] = []
        used_exec_idxs: set[int] = set()
        for a in acts:
            eid = a.get("entity_id")
            srv = str(a.get("service") or "")
            adata = a.get("data") if isinstance(a.get("data"), dict) else {}
            # Find matching execution record (exact entity_id + service, or entity_id match for legacy chat rows)
            match_ex: dict[str, Any] | None = None
            for idx, ex in enumerate(execs):
                if idx in used_exec_idxs:
                    continue
                if ex.get("entity_id") == eid and (not srv or ex.get("service") == srv):
                    match_ex = ex
                    used_exec_idxs.add(idx)
                    break
            if match_ex is not None and not srv:
                srv = str(match_ex.get("service") or "")
            before_st = match_ex.get("before_state") if match_ex else None
            after_st = match_ex.get("after_state") if match_ex else None
            eff_data = adata or (match_ex.get("data") if isinstance((match_ex or {}).get("data"), dict) else {})
            enriched_actions.append(
                {
                    "domain": a.get("domain") or (srv.split(".", 1)[0] if "." in srv else ""),
                    "service": srv,
                    "entity_id": eid,
                    "device_name": _resolve_device_name_for_api(sup, eid),
                    "action_label": _describe_action_vi(srv, eff_data, before_st, after_st),
                    "data": eff_data,
                    "reason": str(a.get("reason") or (match_ex.get("reason") if match_ex else "") or ""),
                    "allowed": bool(match_ex.get("allowed")) if match_ex is not None else None,
                    "executed": bool(match_ex.get("executed")) if match_ex is not None else None,
                    "verified": bool(match_ex.get("verified")) if match_ex is not None else None,
                    "before_state": before_st,
                    "after_state": after_st,
                    "policy_reason": str(match_ex.get("policy_reason") or "") if match_ex else "",
                    "error": match_ex.get("error") if match_ex else None,
                }
            )
        d["actions"] = enriched_actions
    return {"decisions": decisions}


@router.get("/actions")
async def get_actions(request: Request, limit: int = 30) -> dict[str, Any]:
    sup = request.app.state.supervisor
    clamped = max(1, min(limit, 500))
    actions = await sup.memory_engine.get_recent_actions(limit=clamped)
    # Fetch recent decisions once to backfill AI primary/backup source on legacy action_results rows
    needs_backfill = any(not a.get("ai_provider") and a.get("ai_used_fallback") is None for a in actions)
    recent_decs = (
        await sup.memory_engine.get_recent_decisions(limit=max(clamped * 2, 60))
        if needs_backfill
        else []
    )
    ai_managers = {
        "energy_manager",
        "home_manager",
        "environment_manager",
        "security_manager",
        "security_vision",
        "security_vision_deterrent",
        "butler_chat",
        "butler_camera_occupancy",
    }
    for a in actions:
        prov = a.get("ai_provider")
        mod = a.get("ai_model")
        ufb = a.get("ai_used_fallback")
        a_mgr = str(a.get("manager") or "")
        if not prov and ufb is None and recent_decs and a_mgr in ai_managers:
            a_ts = float(a.get("ts") or 0.0)
            a_eid = a.get("entity_id")
            for dec in recent_decs:
                if not dec.get("ai_provider") and dec.get("ai_used_fallback") is None:
                    continue
                d_ts = float(dec.get("ts") or 0.0)
                if abs(a_ts - d_ts) > 15.0:
                    continue
                d_mgr = str(dec.get("manager") or "")
                mgr_match = (a_mgr == d_mgr) or (
                    a_mgr == "security_vision_deterrent" and d_mgr == "security_vision"
                )
                eid_match = not dec.get("actions") or any(
                    isinstance(x, dict) and x.get("entity_id") == a_eid
                    for x in (dec.get("actions") or [])
                )
                if mgr_match and eid_match:
                    prov = dec.get("ai_provider")
                    mod = dec.get("ai_model")
                    ufb = dec.get("ai_used_fallback")
                    break
        a.update(_format_ai_source(prov, mod, ufb, a.get("manager")))
        a["device_name"] = _resolve_device_name_for_api(sup, a.get("entity_id"))
        a["action_label"] = _describe_action_vi(
            str(a.get("service") or ""),
            a.get("data") if isinstance(a.get("data"), dict) else {},
            a.get("before_state"),
            a.get("after_state"),
        )
    return {"actions": actions}


@router.get("/anomalies")
async def get_anomalies(request: Request, limit: int = 30) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"anomalies": await sup.memory_engine.get_recent_anomalies(limit=max(1, min(limit, 500)))}


@router.get("/overrides", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_overrides(request: Request, limit: int = 30) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"overrides": await sup.memory_engine.get_recent_overrides(limit=max(1, min(limit, 500)))}


@router.get("/mode")
async def get_mode(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"mode": sup.current_mode}


@router.get("/safety/kill-switch")
async def get_kill_switch(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.get_kill_switch_state()


@router.post("/safety/kill-switch", dependencies=[Depends(_require_human_admin())])
async def set_kill_switch(body: KillSwitchRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.set_kill_switch(body.enabled, reason=body.reason)


@router.get("/safety/hazards")
async def get_hazards_status(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if not hasattr(sup, "hazard_monitor"):
        return {"monitored_sensors": [], "active_hazards": [], "mobile_services": []}
    return sup.hazard_monitor.get_status()


@router.post("/safety/hazards/ack", dependencies=[Depends(_require_human_admin())])
async def ack_hazard(request: Request, entity_id: str | None = None) -> dict[str, Any]:
    sup = request.app.state.supervisor
    auth = getattr(request.state, "auth", None)
    actor = str(getattr(auth, "user_id", None) or "owner")
    return await sup.hazard_monitor.acknowledge(entity_id, actor=actor)


@router.post("/safety/hazards/test", dependencies=[Depends(_require_human_admin())])
async def test_hazard_alert(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    auth = getattr(request.state, "auth", None)
    actor = str(getattr(auth, "user_id", None) or "owner")
    return await sup.hazard_monitor.send_test_alert(actor=actor)


@router.post("/mode", dependencies=[Depends(_require_human_admin())])
async def set_mode(body: ModeSwitchRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        sup.set_mode(body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.persist:
        await sup.persist_runtime_override(
            "mode",
            {"value": sup.current_mode, "env_baseline": sup.config.mode},
        )
        if not sup.config.is_ha_addon:
            try:
                update_env_key(sup.config.base_dir / ".env", "ORCHESTRATOR_MODE", body.mode)
            except Exception:
                pass
    return {"mode": sup.current_mode, "autonomy_mode": sup.autonomy_mode}


@router.post("/actions/execute", dependencies=[Depends(_require_human_admin())])
async def execute_action(body: ActionRequest, request: Request) -> dict[str, Any]:
    """Execute a single direct UI action strictly through Autonomy Matrix + PolicyEngine + ActionGateway."""
    sup = request.app.state.supervisor
    # Strip any internal '_'-prefixed keys so clients cannot spoof internal policy flags
    clean_data = {k: v for k, v in dict(body.data or {}).items() if not str(k).startswith("_")}
    action = ProposedAction(
        domain=body.domain,
        service=body.service,
        entity_id=body.entity_id,
        data=clean_data,
        reason=body.reason,
        manager="api_gateway",
        expected_state=body.expected_state,
        command_origin="user_direct_ui",
        auto_confirm=False,
    )
    out = await sup.dispatch_user_ui_action(
        action,
        summary=f"Thao tác trực tiếp: {body.domain}.{body.service} ({body.entity_id})",
        reason=body.reason,
    )
    results = out["exec_results"]
    return {
        "result": results[0].to_dict() if results else None,
        "pending_approval": out["pending_approval"],
    }


@router.post("/actions/rollback/{entity_id}", dependencies=[Depends(_require_human_admin())])
async def rollback_action(entity_id: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    res = await sup.autonomy_gate.execute_rollback(entity_id=entity_id, mode=sup.current_mode)
    if res is None:
        raise HTTPException(status_code=404, detail=f"Không có lịch sử rollback hợp lệ cho {entity_id}")
    return {"result": res.to_dict()}


@router.get("/home-state")
async def get_home_state(request: Request) -> dict[str, Any]:
    """Return deterministic full-house state computed in Python by HomeStateModel."""
    sup = request.app.state.supervisor
    return sup.get_home_state()


@router.get("/ai/chat/history", dependencies=[Depends(_require_human_admin())])
async def get_chat_history(request: Request, session_id: str = "default", limit: int = 30) -> dict[str, Any]:
    sup = request.app.state.supervisor
    msgs = await sup.memory_engine.get_chat_history(session_id=session_id, limit=max(1, min(limit, 100)))
    return {"session_id": session_id, "messages": msgs}


@router.delete("/ai/chat/history", dependencies=[Depends(_require_human_admin())])
async def clear_chat_history(request: Request, session_id: str = "default") -> dict[str, Any]:
    sup = request.app.state.supervisor
    deleted = await sup.memory_engine.clear_chat_history(session_id=session_id)
    return {"session_id": session_id, "deleted": deleted}


@router.get("/memory/search", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def search_memory(
    request: Request,
    q: str = "",
    layer: str | None = None,
    entity_id: str | None = None,
    days_back: float | None = None,
    limit: int = 12,
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    layers = [layer] if layer else None
    hits = await sup.memory_engine.search_memories(
        q,
        layers=layers,
        entity_id=entity_id,
        days_back=days_back,
        limit=max(1, min(limit, 50)),
    )
    return {
        "query": q,
        "fts5_enabled": sup.memory_engine.fts5_enabled,
        "count": len(hits),
        "results": hits,
    }


@router.get("/memory/selective", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def selective_memory_search(
    request: Request,
    q: str = "",
    entity_id: str | None = None,
    domain: str | None = None,
    period: str | None = None,
    day_type: str | None = None,
    season: str | None = None,
    limit: int = 12,
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    from house_manager.engines.memory_retriever import RetrievalContext, SelectiveMemoryRetriever

    conn = getattr(sup.memory_engine, "_conn", None)
    if conn is None:
        return {"count": 0, "results": []}
    retriever = SelectiveMemoryRetriever(conn)
    items = await retriever.retrieve(
        RetrievalContext(
            query=q,
            entity_id=entity_id,
            domain=domain,
            period=period,
            day_type=day_type,
            season=season,
            limit=max(1, min(limit, 50)),
        )
    )
    return {"query": q, "count": len(items), "results": items}


@router.get("/memory/6-layers", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_six_layer_memory_summary(request: Request) -> dict[str, Any]:
    """Read-only 6-layer epistemic memory summary distinguishing fact, inference, and governance state."""
    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"db_available": False, "layers": {}, "governance": {"open_conflicts": 0, "pending_owner_drift_reviews": 0}}
    from house_manager.engines.memory_context_adapter import get_6layer_memory_summary

    summary = await get_6layer_memory_summary(conn)
    return {"db_available": True, **summary}


class PredictionGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prediction_type: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    input_data_refs: list[str] = Field(default_factory=list)
    horizon_sec: float = Field(default=3600.0, gt=0.0, le=86400.0 * 30)


class PredictionActualRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actual_observed: float


@router.get("/predictions", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_predictions_api(
    request: Request,
    prediction_type: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    sup = request.app.state.supervisor
    pe = getattr(sup, "predictive_engine", None)
    if pe is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}
    return await pe.list_predictions(prediction_type=prediction_type, limit=limit, offset=offset)


@router.get("/predictions/metrics", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_prediction_metrics_api(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    pe = getattr(sup, "predictive_engine", None)
    if pe is None:
        return {"total": 0, "evaluated": 0, "insufficient_data": 0, "mae": None, "by_type": {}}
    return await pe.get_accuracy_metrics()


@router.post("/predictions/generate", dependencies=[Depends(_require_scope(SCOPE_PROCESS))])
async def generate_prediction_api(body: PredictionGenerateRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    pe = getattr(sup, "predictive_engine", None)
    if pe is None:
        raise HTTPException(status_code=503, detail="PredictiveEngine chưa sẵn sàng.")
    try:
        return await pe.generate_prediction(
            body.prediction_type,
            inputs=body.inputs,
            input_data_refs=body.input_data_refs,
            horizon_sec=body.horizon_sec,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/predictions/{prediction_id}/actual")
async def record_prediction_actual_api(
    prediction_id: str,
    body: PredictionActualRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    _ = principal
    sup = request.app.state.supervisor
    pe = getattr(sup, "predictive_engine", None)
    if pe is None:
        raise HTTPException(status_code=503, detail="PredictiveEngine chưa sẵn sàng.")
    res = await pe.record_actual(prediction_id, actual_observed=body.actual_observed)
    if res.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=f"Không tìm thấy prediction '{prediction_id}'.")
    if not res.get("evaluated"):
        raise HTTPException(status_code=400, detail=str(res.get("status")))
    return redact_sensitive_payload(res)


class StructuredPlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    horizon: str
    domain: str
    goal: str = Field(..., min_length=1, max_length=500)
    constraints: list[str] = Field(default_factory=list)
    priorities: list[str] = Field(default_factory=list)
    required_inputs: list[str] = Field(default_factory=list)
    available_inputs: dict[str, Any] = Field(default_factory=dict)
    preconditions: list[str] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    expected_outcome: str = ""
    fallback: str = ""
    deadline: float | None = None
    verification_criteria: str = ""


class StructuredPlanRecalcRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_inputs: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(..., min_length=1, max_length=500)
    progress: float | None = None
    new_status: str | None = None


@router.get("/plans/structured", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_structured_plans_api(
    request: Request,
    horizon: str | None = None,
    domain: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    items = await sup.planning_engine.list_structured_plans(horizon=horizon, domain=domain, limit=limit)
    return redact_sensitive_payload({"items": items, "count": len(items)})


@router.post("/plans/structured", dependencies=[Depends(_require_scope(SCOPE_PROCESS))])
async def create_structured_plan_api(body: StructuredPlanCreateRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        doc = await sup.planning_engine.create_structured_plan(**body.model_dump())
        return redact_sensitive_payload(doc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/plans/structured/{plan_id}/recalculate", dependencies=[Depends(_require_scope(SCOPE_PROCESS))])
async def recalculate_structured_plan_api(
    plan_id: str, body: StructuredPlanRecalcRequest, request: Request
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    res = await sup.planning_engine.recalculate_plan(
        plan_id, new_inputs=body.new_inputs, reason=body.reason, progress=body.progress, new_status=body.new_status
    )
    if res.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=f"Không tìm thấy plan '{plan_id}'.")
    return redact_sensitive_payload(res)


@router.get("/proactive/decisions", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_proactive_decisions_api(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return redact_sensitive_payload(sup.proactive_engine.get_proactive_stats())


@router.get("/observability/metrics", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_observability_metrics_api(request: Request, window_hours: int = 24) -> dict[str, Any]:
    sup = request.app.state.supervisor
    data = await sup.observability_engine.compute_metrics(window_hours=window_hours)
    return redact_sensitive_payload(data)


@router.get("/logs/correlation/{correlation_id}", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_logs_by_correlation_api(correlation_id: str, request: Request, limit: int = 200) -> dict[str, Any]:
    sup = request.app.state.supervisor
    al = getattr(sup, "audit_logger", None)
    events = al.query_by_correlation(correlation_id, limit=max(1, min(limit, 500))) if al is not None else []
    return redact_sensitive_payload({"correlation_id": correlation_id, "count": len(events), "events": events})


@router.get("/diagnostics/bundle", dependencies=[Depends(_require_human_admin())])
async def get_diagnostic_bundle_api(
    request: Request, correlation_id: str | None = None, window_hours: int = 24
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    al = getattr(sup, "audit_logger", None)
    obs = await sup.observability_engine.compute_metrics(window_hours=window_hours)
    traces = await sup.memory_engine.list_cognitive_traces(limit=20) if hasattr(sup.memory_engine, "list_cognitive_traces") else []
    events = al.query_by_correlation(correlation_id, limit=200) if (al is not None and correlation_id) else []
    return redact_sensitive_payload(
        {
            "mode": sup.current_mode,
            "autonomy_mode": sup.autonomy_mode,
            "kill_switch_active": sup.kill_switch_active,
            "log_file": str(al.log_file) if al is not None else None,
            "correlation_id": correlation_id,
            "correlated_events": events,
            "observability": obs,
            "recent_traces": traces,
        }
    )


class FamilyItemCreateRequest(BaseModel):
    visibility: str = "shared_family"
    category: str = "note"
    title: str
    payload: dict[str, Any] = Field(default_factory=dict)
    assigned_to: str | None = None
    due_date: str | None = None
    reminder_at: str | None = None
    recurrence: str = "none"


class FamilyItemCompleteRequest(BaseModel):
    note: str = ""


@router.get("/family/items")
async def list_family_items_api(
    request: Request,
    category: str | None = None,
    visibility: str | None = None,
    limit: int = 50,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        res = await sup.family_intelligence.list_items(
            principal, category=category, visibility=visibility, limit=limit
        )
        return redact_sensitive_payload(res)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/family/items")
async def create_family_item_api(
    body: FamilyItemCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_process()),
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        res = await sup.family_intelligence.create_item(
            principal,
            visibility=body.visibility,
            category=body.category,
            title=body.title,
            payload=body.payload,
            assigned_to=body.assigned_to,
            due_date=body.due_date,
            reminder_at=body.reminder_at,
            recurrence=body.recurrence,
        )
        return redact_sensitive_payload(res)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/family/items/{item_id}/complete")
async def complete_family_item_api(
    item_id: str,
    body: FamilyItemCompleteRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_process()),
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        res = await sup.family_intelligence.complete_item(principal, item_id, note=body.note)
        return redact_sensitive_payload(res)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/family/reminders")
async def list_family_reminders_api(
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        res = await sup.family_intelligence.list_due_reminders(principal)
        return redact_sensitive_payload(res)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


_LIFECYCLE_TRIGGER_SOURCES: tuple[str, ...] = (
    "lifecycle_rollup",
    "lifecycle_seal",
    "lifecycle_consolidation",
    "lifecycle_purge",
    "lifecycle_daily",
)
_VALID_RUN_TRIGGER_FILTERS: frozenset[str] = frozenset(_LIFECYCLE_TRIGGER_SOURCES) | frozenset(
    {"scheduled", "manual"}
)
_VALID_MONTH_STATUS_FILTERS: frozenset[str] = frozenset({"open", "sealed"})
_ALLOWED_RUN_SUMMARY_KEYS: tuple[str, ...] = (
    "year_month",
    "daily_rows",
    "sealed_months",
    "purge_months",
    "quarantine_purged",
    "dry_run",
)


def _sanitize_run_summary(raw_json: Any) -> dict[str, Any]:
    """Parse summary_json and return only allowlisted, redacted summary fields."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        return {}
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _ALLOWED_RUN_SUMMARY_KEYS:
        if key in parsed:
            out[key] = parsed[key]
    return out


@router.get("/memory/lifecycle/status", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_memory_lifecycle_status(request: Request) -> dict[str, Any]:
    """Read-only observability for process-local lifecycle runtime and persisted DB history."""
    sup = request.app.state.supervisor
    ml = getattr(sup, "memory_lifecycle", None)
    lc_task = getattr(sup, "_memory_lifecycle_task", None)
    ingest_q = getattr(sup, "_behavioral_ingest_queue", None)
    ingest_task = getattr(sup, "_behavioral_ingest_worker_task", None)

    if ml is not None and hasattr(ml, "get_runtime_status"):
        ml_runtime = ml.get_runtime_status()
    else:
        ml_runtime = {
            "enabled": bool(getattr(ml, "enabled", False)) if ml is not None else False,
            "startup_delay_sec": None,
            "rollup_interval_sec": None,
            "daily_interval_sec": None,
            "started_at_ep": None,
            "lock_held": False,
            "last_tick_at": None,
            "last_success_at": None,
            "last_tick_status": "unavailable",
            "last_tick_errors": [],
        }

    runtime_section: dict[str, Any] = {
        **ml_runtime,
        "task_running": bool(lc_task is not None and not lc_task.done()),
        "ingest_queue": {
            "qsize": int(ingest_q.qsize()) if ingest_q is not None else 0,
            "maxsize": int(getattr(ingest_q, "maxsize", 0)) if ingest_q is not None else 0,
            "dropped_count": int(getattr(sup, "_behavioral_ingest_dropped", 0)),
            "worker_running": bool(ingest_task is not None and not ingest_task.done()),
        },
    }

    last_runs: dict[str, float | None] = {src: None for src in _LIFECYCLE_TRIGGER_SOURCES}
    months_counts: dict[str, int] = {"open": 0, "sealed": 0}
    quarantine_count = 0
    open_conflicts = 0

    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is not None and ml is not None and hasattr(ml, "sync_persisted_pause_state"):
        await ml.sync_persisted_pause_state(conn)
        if hasattr(ml, "get_runtime_status"):
            runtime_section.update(ml.get_runtime_status())
    if conn is not None:
        async with conn.execute(
            """
            SELECT trigger_source, MAX(finished_at)
            FROM memory_consolidation_runs
            WHERE finished_at IS NOT NULL
            GROUP BY trigger_source
            """
        ) as cur:
            for src, ts_val in await cur.fetchall():
                if src is not None and ts_val is not None:
                    last_runs[str(src)] = float(ts_val)

        async with conn.execute(
            "SELECT status, COUNT(*) FROM behavioral_rollup_months GROUP BY status"
        ) as cur:
            for st, cnt in await cur.fetchall():
                if st in months_counts:
                    months_counts[str(st)] = int(cnt or 0)

        async with conn.execute("SELECT COUNT(*) FROM behavioral_sealed_quarantine") as cur:
            row_q = await cur.fetchone()
            quarantine_count = int(row_q[0] or 0) if row_q is not None else 0

        async with conn.execute(
            "SELECT COUNT(*) FROM memory_conflicts WHERE status = 'open'"
        ) as cur:
            row_c = await cur.fetchone()
            open_conflicts = int(row_c[0] or 0) if row_c is not None else 0

    if hasattr(sup, "get_memory_lifecycle_preflight"):
        preflight_info = sup.get_memory_lifecycle_preflight()
    else:
        ml_enabled = bool(ml_runtime.get("enabled", False))
        preflight_info = {
            "status": "warning_missing_owner_mapping" if ml_enabled else "disabled",
            "owner_mapping_configured": False,
            "owner_count": 0,
            "warning": (
                "Chưa cấu hình provenance.owner_ha_user_ids; "
                "behavioral ingestion user_manual_confirmed sẽ không chấp nhận sự kiện từ chủ nhà."
            )
            if ml_enabled
            else None,
        }

    return redact_sensitive_payload(
        {
            "db_available": conn is not None,
            "preflight": preflight_info,
            "runtime": runtime_section,
            "db_history": {
                "last_runs": last_runs,
                "months": months_counts,
                "quarantine_count": quarantine_count,
                "open_conflicts": open_conflicts,
            },
        }
    )


class LifecycleResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=500)


@router.post("/memory/lifecycle/resume")
async def resume_memory_lifecycle_api(
    request: Request,
    body: LifecycleResumeRequest | None = None,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-Admin-only controlled resume of an auto-paused MemoryLifecycleManager."""
    import time as _time
    from house_manager.engines.owner_assertions import OwnerAssertionAuthError

    sup = request.app.state.supervisor
    ml = getattr(sup, "memory_lifecycle", None)
    if ml is None or not hasattr(ml, "resume_lifecycle"):
        raise HTTPException(status_code=503, detail="MemoryLifecycleManager chưa sẵn sàng.")
    try:
        res = await ml.resume_lifecycle(
            caller_principal=principal,
            now_ts=_time.time(),
            reason=body.reason if body is not None else "",
        )
    except OwnerAssertionAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Lỗi nội bộ khi khôi phục lifecycle.") from exc

    st = res.get("status")
    if st == "not_paused":
        raise HTTPException(status_code=409, detail="MemoryLifecycleManager hiện không ở trạng thái auto_paused.")
    if st == "skipped_locked":
        raise HTTPException(status_code=409, detail="MemoryLifecycleManager đang bận xử lý.")
    if not res.get("resumed"):
        raise HTTPException(status_code=500, detail="Không thể khôi phục MemoryLifecycleManager.")
    return redact_sensitive_payload(res)


class LifecycleToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    persist: bool = True


@router.post("/memory/lifecycle/toggle")
async def toggle_memory_lifecycle_api(
    body: LifecycleToggleRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-Admin-only toggle for MemoryLifecycleManager.enabled (persisted to settings.yaml)."""
    sup = request.app.state.supervisor
    ml = getattr(sup, "memory_lifecycle", None)
    if ml is None:
        raise HTTPException(status_code=503, detail="MemoryLifecycleManager chưa sẵn sàng.")

    new_enabled = bool(body.enabled)
    ml.enabled = new_enabled

    cfg = getattr(sup, "config", None)
    settings = getattr(cfg, "settings", None) if cfg is not None else None
    if isinstance(settings, dict):
        ml_cfg = settings.get("memory_lifecycle")
        if not isinstance(ml_cfg, dict):
            ml_cfg = {}
            settings["memory_lifecycle"] = ml_cfg
        ml_cfg["enabled"] = new_enabled

    if body.persist:
        _update_settings_yaml(sup, "memory_lifecycle", "enabled", new_enabled)

    if new_enabled and hasattr(sup, "_trigger_memory_lifecycle_task"):
        sup._trigger_memory_lifecycle_task()

    preflight = sup.get_memory_lifecycle_preflight() if hasattr(sup, "get_memory_lifecycle_preflight") else {}
    return redact_sensitive_payload(
        {
            "ok": True,
            "enabled": new_enabled,
            "updated_by": principal.human_id,
            "preflight": preflight,
        }
    )



@router.get("/memory/lifecycle/runs", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_memory_lifecycle_runs(
    request: Request,
    trigger_source: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only paginated list of memory_consolidation_runs with allowlisted summary fields."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if trigger_source is not None and trigger_source not in _VALID_RUN_TRIGGER_FILTERS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"trigger_source '{trigger_source}' không hợp lệ. "
                f"Hợp lệ: {sorted(_VALID_RUN_TRIGGER_FILTERS)}"
            ),
        )

    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    where_sql = "WHERE trigger_source = ?" if trigger_source is not None else ""
    params_where: tuple[Any, ...] = (trigger_source,) if trigger_source is not None else ()

    async with conn.execute(
        f"SELECT COUNT(*) FROM memory_consolidation_runs {where_sql}",
        params_where,
    ) as cur:
        row_cnt = await cur.fetchone()
        total = int(row_cnt[0] or 0) if row_cnt is not None else 0

    items: list[dict[str, Any]] = []
    async with conn.execute(
        f"""
        SELECT run_id, started_at, finished_at, trigger_source,
               months_recomputed, months_sealed, temporary_assertions_expired,
               stale_lessons_marked, causal_freshness_flagged, conflicts_detected,
               drift_candidates, drift_reviews_opened, fts_orphans_cleaned, summary_json
        FROM memory_consolidation_runs
        {where_sql}
        ORDER BY started_at DESC, run_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params_where, limit, offset),
    ) as cur:
        for r in await cur.fetchall():
            items.append(
                {
                    "run_id": r[0],
                    "started_at": r[1],
                    "finished_at": r[2],
                    "trigger_source": r[3],
                    "months_recomputed": int(r[4] or 0),
                    "months_sealed": int(r[5] or 0),
                    "temporary_assertions_expired": int(r[6] or 0),
                    "stale_lessons_marked": int(r[7] or 0),
                    "causal_freshness_flagged": int(r[8] or 0),
                    "conflicts_detected": int(r[9] or 0),
                    "drift_candidates": int(r[10] or 0),
                    "drift_reviews_opened": int(r[11] or 0),
                    "fts_orphans_cleaned": int(r[12] or 0),
                    "summary": _sanitize_run_summary(r[13]),
                }
            )

    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@router.get("/memory/lifecycle/months", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_memory_lifecycle_months(
    request: Request,
    status: str | None = None,
    limit: int = 24,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only paginated list of behavioral_rollup_months."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if status is not None and status not in _VALID_MONTH_STATUS_FILTERS:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(_VALID_MONTH_STATUS_FILTERS)}",
        )

    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    where_sql = "WHERE status = ?" if status is not None else ""
    params_where: tuple[Any, ...] = (status,) if status is not None else ()

    async with conn.execute(
        f"SELECT COUNT(*) FROM behavioral_rollup_months {where_sql}",
        params_where,
    ) as cur:
        row_cnt = await cur.fetchone()
        total = int(row_cnt[0] or 0) if row_cnt is not None else 0

    items: list[dict[str, Any]] = []
    async with conn.execute(
        f"""
        SELECT year_month, status, dirty, dirty_reason, dirty_since_at,
               schema_version, canonicalizer_version, source_daily_row_count,
               total_clean_votes_verified, rollup_checksum, last_rollup_at, sealed_at
        FROM behavioral_rollup_months
        {where_sql}
        ORDER BY year_month DESC
        LIMIT ? OFFSET ?
        """,
        (*params_where, limit, offset),
    ) as cur:
        for r in await cur.fetchall():
            items.append(
                {
                    "year_month": r[0],
                    "status": r[1],
                    "dirty": bool(r[2]),
                    "dirty_reason": r[3],
                    "dirty_since_at": r[4],
                    "schema_version": r[5],
                    "canonicalizer_version": r[6],
                    "source_daily_row_count": int(r[7] or 0),
                    "total_clean_votes_verified": int(r[8] or 0),
                    "has_checksum": bool(r[9]),
                    "last_rollup_at": r[10],
                    "sealed_at": r[11],
                }
            )

    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


_VALID_CONFLICT_STATUSES: frozenset[str] = frozenset(
    {"open", "resolved_keep_left", "resolved_keep_right", "resolved_merged", "dismissed"}
)
_VALID_DRIFT_STATUSES: frozenset[str] = frozenset(
    {"candidate", "pending_owner_review", "auto_marked_stale", "accepted", "dismissed", "expired"}
)
_VALID_ASSERTION_STATUSES: frozenset[str] = frozenset(
    {"active", "superseded", "revoked", "expired"}
)
_ALLOWED_DRIFT_EVIDENCE_KEYS: tuple[str, ...] = ("first_day", "last_day", "days", "total_days")


def _sanitize_drift_evidence(raw_json: Any) -> list[dict[str, Any]]:
    """Parse evidence_json and return only allowlisted quantitative evidence fields."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        return []
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in parsed[:10]:
        if isinstance(entry, dict):
            out.append({k: entry[k] for k in _ALLOWED_DRIFT_EVIDENCE_KEYS if k in entry})
    return out


@router.get("/memory/conflicts", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_memory_conflicts(
    request: Request,
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only paginated list of memory_conflicts."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if status is not None and status not in _VALID_CONFLICT_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(_VALID_CONFLICT_STATUSES)}",
        )

    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    where_sql = "WHERE status = ?" if status is not None else ""
    params_where: tuple[Any, ...] = (status,) if status is not None else ()

    async with conn.execute(
        f"SELECT COUNT(*) FROM memory_conflicts {where_sql}",
        params_where,
    ) as cur:
        row_cnt = await cur.fetchone()
        total = int(row_cnt[0] or 0) if row_cnt is not None else 0

    from house_manager.engines.owner_assertions import parse_conflict_resolution_note

    items: list[dict[str, Any]] = []
    async with conn.execute(
        f"""
        SELECT conflict_id, conflict_key, entity_id, subject, period, day_type,
               left_layer, left_id, left_value, left_provenance,
               right_layer, right_id, right_value, right_provenance,
               status, resolution_note, resolved_by, detected_at, updated_at, resolved_at
        FROM memory_conflicts
        {where_sql}
        ORDER BY detected_at DESC, conflict_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params_where, limit, offset),
    ) as cur:
        for r in await cur.fetchall():
            merged_val, clean_note = parse_conflict_resolution_note(r[15], status=r[14])
            items.append(
                {
                    "conflict_id": r[0],
                    "conflict_key": r[1],
                    "entity_id": r[2],
                    "subject": r[3],
                    "period": r[4],
                    "day_type": r[5],
                    "left": {
                        "layer": r[6],
                        "id": r[7],
                        "value": r[8],
                        "provenance": r[9],
                    },
                    "right": {
                        "layer": r[10],
                        "id": r[11],
                        "value": r[12],
                        "provenance": r[13],
                    },
                    "status": r[14],
                    "merged_value": merged_val,
                    "resolution_note": clean_note,
                    "resolved_by": r[16],
                    "detected_at": r[17],
                    "updated_at": r[18],
                    "resolved_at": r[19],
                }
            )

    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@router.get("/memory/drift-events", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_habit_drift_events(
    request: Request,
    status: str | None = None,
    entity_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only paginated list of habit_drift_events (sanitized quantitative evidence, no raw evidence_json)."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if status is not None and status not in _VALID_DRIFT_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(_VALID_DRIFT_STATUSES)}",
        )

    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if entity_id is not None and entity_id.strip():
        clauses.append("entity_id = ?")
        params.append(entity_id.strip())
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    async with conn.execute(
        f"SELECT COUNT(*) FROM habit_drift_events {where_sql}",
        tuple(params),
    ) as cur:
        row_cnt = await cur.fetchone()
        total = int(row_cnt[0] or 0) if row_cnt is not None else 0

    items: list[dict[str, Any]] = []
    async with conn.execute(
        f"""
        SELECT drift_id, drift_key, entity_id, domain, period, day_type, season,
               baseline_ref_type, baseline_ref_id, baseline_provenance,
               baseline_state, observed_state, status,
               independent_days, sustained_span_days, dominance_ratio,
               consistency_score, recent_baseline_days_7d, confidence,
               evidence_json, stale_applied_at, dismissed_cooldown_until,
               resolution_by, resolution_reason, created_at, updated_at, resolved_at
        FROM habit_drift_events
        {where_sql}
        ORDER BY updated_at DESC, drift_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ) as cur:
        for r in await cur.fetchall():
            items.append(
                {
                    "drift_id": r[0],
                    "drift_key": r[1],
                    "entity_id": r[2],
                    "domain": r[3],
                    "period": r[4],
                    "day_type": r[5],
                    "season": r[6],
                    "baseline_ref_type": r[7],
                    "baseline_ref_id": r[8],
                    "baseline_provenance": r[9],
                    "baseline_state": r[10],
                    "observed_state": r[11],
                    "status": r[12],
                    "independent_days": int(r[13] or 0),
                    "sustained_span_days": int(r[14] or 0),
                    "dominance_ratio": float(r[15] or 0.0),
                    "consistency_score": float(r[16] or 0.0),
                    "recent_baseline_days_7d": int(r[17] or 0),
                    "confidence": float(r[18] or 0.0),
                    "evidence": _sanitize_drift_evidence(r[19]),
                    "stale_applied_at": r[20],
                    "dismissed_cooldown_until": r[21],
                    "resolution_by": r[22],
                    "resolution_reason": r[23],
                    "created_at": r[24],
                    "updated_at": r[25],
                    "resolved_at": r[26],
                }
            )

    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@router.get("/memory/assertions", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_owner_assertions(
    request: Request,
    status: str | None = None,
    entity_id: str | None = None,
    assertion_key: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only paginated list of owner_assertions without exposing raw utterances."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if status is not None and status not in _VALID_ASSERTION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(_VALID_ASSERTION_STATUSES)}",
        )

    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if entity_id is not None and entity_id.strip():
        clauses.append("entity_id = ?")
        params.append(entity_id.strip())
    if assertion_key is not None and assertion_key.strip():
        clauses.append("assertion_key = ?")
        params.append(assertion_key.strip())
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    async with conn.execute(
        f"SELECT COUNT(*) FROM owner_assertions {where_sql}",
        tuple(params),
    ) as cur:
        row_cnt = await cur.fetchone()
        total = int(row_cnt[0] or 0) if row_cnt is not None else 0

    items: list[dict[str, Any]] = []
    async with conn.execute(
        f"""
        SELECT assertion_id, assertion_key, assertion_kind, entity_id, room_id,
               period, day_type, season, desired_value, provenance_source,
               asserted_by, asserted_at, reason, ttl_sec, expires_at,
               status, target_ref_type, target_ref_id, superseded_by, updated_at
        FROM owner_assertions
        {where_sql}
        ORDER BY asserted_at DESC, assertion_id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ) as cur:
        for r in await cur.fetchall():
            items.append(
                {
                    "assertion_id": r[0],
                    "assertion_key": r[1],
                    "assertion_kind": r[2],
                    "entity_id": r[3],
                    "room_id": r[4],
                    "period": r[5],
                    "day_type": r[6],
                    "season": r[7],
                    "desired_value": r[8],
                    "provenance_source": r[9],
                    "asserted_by": r[10],
                    "asserted_at": r[11],
                    "reason": r[12],
                    "ttl_sec": r[13],
                    "expires_at": r[14],
                    "status": r[15],
                    "target_ref_type": r[16],
                    "target_ref_id": r[17],
                    "superseded_by": r[18],
                    "updated_at": r[19],
                }
            )

    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@router.get("/memory/assertions/{assertion_key}/history", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_owner_assertion_history(
    assertion_key: str,
    request: Request,
) -> dict[str, Any]:
    """Read-only chronological supersession chain for an assertion_key."""
    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    if conn is None:
        return {"assertion_key": assertion_key, "count": 0, "items": []}

    items: list[dict[str, Any]] = []
    async with conn.execute(
        """
        SELECT assertion_id, assertion_key, assertion_kind, desired_value,
               provenance_source, asserted_by, asserted_at, expires_at,
               status, superseded_by, reason, updated_at
        FROM owner_assertions
        WHERE assertion_key = ?
        ORDER BY asserted_at ASC, assertion_id ASC
        """,
        (assertion_key,),
    ) as cur:
        for r in await cur.fetchall():
            items.append(
                {
                    "assertion_id": r[0],
                    "assertion_key": r[1],
                    "assertion_kind": r[2],
                    "desired_value": r[3],
                    "provenance_source": r[4],
                    "asserted_by": r[5],
                    "asserted_at": r[6],
                    "expires_at": r[7],
                    "status": r[8],
                    "superseded_by": r[9],
                    "reason": r[10],
                    "updated_at": r[11],
                }
            )

    return redact_sensitive_payload(
        {
            "assertion_key": assertion_key,
            "count": len(items),
            "items": items,
        }
    )


@router.get("/memory/governance/capabilities")
async def get_memory_governance_capabilities(
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Read-only server-stamped governance capabilities for UI role differentiation."""
    is_human = principal.principal_kind != "service"
    has_admin = principal.has_scope(SCOPE_LESSONS_ADMIN)
    can_write = bool(is_human and principal.human_verified and has_admin)
    if can_write:
        reason: str | None = None
    elif not is_human:
        reason = "service_principal_read_only"
    elif not principal.human_verified:
        reason = "human_verification_required"
    else:
        reason = "missing_lessons_admin_scope"
    return {
        "can_write": can_write,
        "mode": "human_admin" if can_write else "read_only",
        "reason": reason,
    }


def _mask_ha_user_id(uid: str) -> str:
    s = (uid or "").strip()
    if len(s) <= 8:
        return "***" if s else ""
    return f"{s[:4]}...{s[-4:]}"


def _resolve_person_states(sup: Any) -> list[dict[str, Any]]:
    ctx = getattr(sup, "context_engine", None)
    if ctx is None:
        return []
    raw_states = ctx.get_all_states() if hasattr(ctx, "get_all_states") else getattr(ctx, "states", {})
    if not isinstance(raw_states, dict):
        return []
    out: list[dict[str, Any]] = []
    for eid, st in sorted(raw_states.items()):
        if not str(eid).startswith("person.") or not isinstance(st, dict):
            continue
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        uid = str(attrs.get("user_id") or "").strip()
        fname = str(attrs.get("friendly_name") or eid)
        out.append({"entity_id": str(eid), "friendly_name": fname, "user_id": uid})
    return out


class OwnerVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_entity_id: str | None = Field(default=None, max_length=128)
    ha_user_id: str | None = Field(default=None, max_length=128)
    persist: bool = False


def _update_settings_yaml(sup: Any, section: str, key: str, value: Any) -> None:
    """Atomically update a single section/key in settings.yaml when config_dir is present."""
    cfg_dir = getattr(getattr(sup, "config", None), "config_dir", None)
    if cfg_dir is None:
        return
    settings_path = Path(cfg_dir) / "settings.yaml"
    if not settings_path.exists():
        return
    data = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        data = {}
    sec = data.get(section)
    if not isinstance(sec, dict):
        sec = {}
    sec[key] = value
    data[section] = sec
    tmp_path = settings_path.with_suffix(".yaml.tmp")
    tmp_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp_path.replace(settings_path)


def _persist_owner_ids_to_settings(sup: Any, owner_ids: list[str]) -> None:
    _update_settings_yaml(sup, "provenance", "owner_ha_user_ids", list(owner_ids))


@router.get("/memory/owner-verification/candidates", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def list_owner_verification_candidates(request: Request) -> dict[str, Any]:
    """Read-only list of HA person.* candidates with masked user_id previews."""
    sup = request.app.state.supervisor
    registered = sup.get_owner_ha_user_ids() if hasattr(sup, "get_owner_ha_user_ids") else frozenset()
    candidates = []
    for p in _resolve_person_states(sup):
        uid = p["user_id"]
        candidates.append(
            {
                "entity_id": p["entity_id"],
                "friendly_name": p["friendly_name"],
                "has_user_id": bool(uid),
                "user_id_preview": _mask_ha_user_id(uid) if uid else None,
                "already_registered": bool(uid and uid in registered),
            }
        )
    preflight = sup.get_memory_lifecycle_preflight() if hasattr(sup, "get_memory_lifecycle_preflight") else {}
    return redact_sensitive_payload(
        {
            "candidates": candidates,
            "owner_count": len(registered),
            "preflight": preflight,
        }
    )


@router.post("/memory/owner-verification/verify")
async def verify_owner_ha_identity(
    body: OwnerVerifyRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-Admin-only registration of a verified HA user_id from trusted HA person state."""
    sup = request.app.state.supervisor
    target_uid = (body.ha_user_id or "").strip()

    if body.person_entity_id:
        pid = body.person_entity_id.strip()
        persons = {p["entity_id"]: p for p in _resolve_person_states(sup)}
        match = persons.get(pid)
        if match is None:
            raise HTTPException(status_code=404, detail=f"Không tìm thấy entity '{pid}'.")
        person_uid = match["user_id"]
        if not person_uid:
            raise HTTPException(status_code=400, detail=f"Entity '{pid}' không có attributes.user_id từ HA.")
        if target_uid and target_uid != person_uid:
            raise HTTPException(status_code=400, detail="ha_user_id không khớp với attributes.user_id của person.")
        target_uid = person_uid

    if not target_uid or any(ch.isspace() for ch in target_uid):
        raise HTTPException(status_code=400, detail="Cần cung cấp person_entity_id hoặc ha_user_id hợp lệ.")

    settings = sup.config.settings if isinstance(getattr(sup.config, "settings", None), dict) else {}
    prov = settings.get("provenance")
    if not isinstance(prov, dict):
        prov = {}
        settings["provenance"] = prov
    current = list(sup.get_owner_ha_user_ids()) if hasattr(sup, "get_owner_ha_user_ids") else []
    if target_uid not in current:
        current.append(target_uid)
    prov["owner_ha_user_ids"] = current

    if body.persist:
        _persist_owner_ids_to_settings(sup, current)

    return redact_sensitive_payload(
        {
            "verified": True,
            "verified_by": principal.human_id,
            "owner_count": len(current),
            "preflight": sup.get_memory_lifecycle_preflight() if hasattr(sup, "get_memory_lifecycle_preflight") else {},
        }
    )


@router.post("/memory/owner-verification/remove")
async def remove_owner_ha_identity(
    body: OwnerVerifyRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-Admin-only removal of a registered HA user_id."""
    sup = request.app.state.supervisor
    target_uid = (body.ha_user_id or "").strip()
    if not target_uid and body.person_entity_id:
        persons = {p["entity_id"]: p for p in _resolve_person_states(sup)}
        match = persons.get(body.person_entity_id.strip())
        if match is not None:
            target_uid = match["user_id"]
    if not target_uid:
        raise HTTPException(status_code=400, detail="Cần cung cấp ha_user_id hoặc person_entity_id hợp lệ.")

    current = list(sup.get_owner_ha_user_ids()) if hasattr(sup, "get_owner_ha_user_ids") else []
    if target_uid not in current:
        raise HTTPException(status_code=404, detail="HA user_id không nằm trong danh sách owner đã đăng ký.")
    updated = [u for u in current if u != target_uid]
    settings = sup.config.settings if isinstance(getattr(sup.config, "settings", None), dict) else {}
    prov = settings.get("provenance")
    if not isinstance(prov, dict):
        prov = {}
        settings["provenance"] = prov
    prov["owner_ha_user_ids"] = updated
    if body.persist:
        _persist_owner_ids_to_settings(sup, updated)

    return redact_sensitive_payload(
        {
            "removed": True,
            "removed_by": principal.human_id,
            "owner_count": len(updated),
            "preflight": sup.get_memory_lifecycle_preflight() if hasattr(sup, "get_memory_lifecycle_preflight") else {},
        }
    )


class ConflictResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution: Literal["resolved_keep_left", "resolved_keep_right", "resolved_merged", "dismissed"]
    resolution_note: str = Field(default="", max_length=500)
    merged_value: str | None = Field(default=None, max_length=512)


class DriftResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "dismiss"]
    reason: str = Field(default="", max_length=500)


class OwnerAssertionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assertion_key: str = Field(..., min_length=1, max_length=256)
    assertion_kind: Literal[
        "temporary_preference",
        "durable_preference",
        "manual_lesson_confirmation",
        "habit_edit",
        "baseline_protection",
    ]
    desired_value: str = Field(..., min_length=1, max_length=512)
    entity_id: str | None = Field(default=None, max_length=128)
    room_id: str | None = Field(default=None, max_length=128)
    period: str | None = Field(default=None, max_length=64)
    day_type: str | None = Field(default=None, max_length=64)
    season: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=500)
    ttl_sec: float | None = None
    target_ref_type: str | None = Field(default=None, max_length=64)
    target_ref_id: str | None = Field(default=None, max_length=128)


class OwnerAssertionRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=500)


def _get_governed_memory_conn_lock(request: Request) -> tuple[Any, Any]:
    sup = request.app.state.supervisor
    mem = getattr(sup, "memory_engine", None)
    conn = getattr(mem, "_conn", None) if mem is not None else None
    lock = getattr(mem, "_write_lock", None) if mem is not None else None
    if conn is None or lock is None:
        raise HTTPException(status_code=503, detail="MemoryEngine chưa sẵn sàng.")
    return conn, lock


@router.post("/memory/conflicts/{conflict_id}/resolve")
async def resolve_memory_conflict(
    conflict_id: str,
    body: ConflictResolveRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-verified conflict resolution without mutating the other side's assertions."""
    import time as _time
    from house_manager.engines.owner_assertions import (
        InvalidOwnerAssertionError,
        OwnerAssertionAuthError,
        OwnerAssertionEngine,
    )

    conn, lock = _get_governed_memory_conn_lock(request)
    eng = OwnerAssertionEngine(conn, lock)
    try:
        res = await eng.resolve_conflict(
            conflict_id,
            resolution=body.resolution,
            caller_principal=principal,
            now_ts=_time.time(),
            resolution_note=body.resolution_note,
            merged_value=body.merged_value,
        )
    except OwnerAssertionAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except InvalidOwnerAssertionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Lỗi nội bộ khi giải quyết conflict.") from exc

    st = res.get("status")
    if st == "not_found":
        raise HTTPException(status_code=404, detail=f"Không tìm thấy conflict '{conflict_id}'.")
    if st == "already_resolved":
        raise HTTPException(status_code=409, detail=f"Conflict '{conflict_id}' đã được giải quyết trước đó.")
    if not res.get("resolved"):
        raise HTTPException(status_code=500, detail="Không thể lưu quyết định conflict (transaction chưa commit).")
    return redact_sensitive_payload(res)



@router.post("/memory/drift-events/{drift_id}/resolve")
async def resolve_habit_drift_event(
    drift_id: str,
    body: DriftResolveRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-verified habit drift resolution delegating to HabitConsolidationEngine."""
    import time as _time
    from house_manager.engines.habit_consolidation import HabitConsolidationEngine
    from house_manager.engines.owner_assertions import OwnerAssertionAuthError

    conn, lock = _get_governed_memory_conn_lock(request)
    eng = HabitConsolidationEngine(conn, lock)
    try:
        res = await eng.resolve_drift_event(
            drift_id,
            action=body.action,
            caller_principal=principal,
            now_ts=_time.time(),
            reason=body.reason,
        )
    except OwnerAssertionAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Lỗi nội bộ khi xử lý drift event.") from exc

    st = res.get("status")
    if st == "not_found":
        raise HTTPException(status_code=404, detail=f"Không tìm thấy drift event '{drift_id}'.")
    if st == "already_resolved":
        raise HTTPException(status_code=409, detail=f"Drift event '{drift_id}' đã được xử lý trước đó.")
    if not res.get("resolved"):
        raise HTTPException(status_code=500, detail="Không thể lưu quyết định drift event (transaction chưa commit).")
    return redact_sensitive_payload(res)



@router.post("/memory/assertions", status_code=201)
async def create_owner_assertion_api(
    body: OwnerAssertionCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-verified manual creation of an owner assertion with server-stamped provenance."""
    import time as _time
    from house_manager.engines.owner_assertions import (
        InvalidOwnerAssertionError,
        OwnerAssertionAuthError,
        OwnerAssertionEngine,
        OwnerAssertionInput,
    )

    conn, lock = _get_governed_memory_conn_lock(request)
    eng = OwnerAssertionEngine(conn, lock)
    try:
        res = await eng.create_assertion(
            OwnerAssertionInput(
                assertion_key=body.assertion_key,
                assertion_kind=body.assertion_kind,
                desired_value=body.desired_value,
                entity_id=body.entity_id,
                room_id=body.room_id,
                period=body.period,
                day_type=body.day_type,
                season=body.season,
                reason=body.reason,
                ttl_sec=body.ttl_sec,
                target_ref_type=body.target_ref_type,
                target_ref_id=body.target_ref_id,
            ),
            caller_principal=principal,
            provenance_source="manual_owner_api",
            now_ts=_time.time(),
        )
    except OwnerAssertionAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except InvalidOwnerAssertionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Lỗi nội bộ khi tạo owner assertion.") from exc

    st = res.get("status")
    if st == "baseline_protection_active":
        raise HTTPException(
            status_code=409,
            detail=f"Assertion key '{body.assertion_key}' đang được bảo vệ bởi baseline_protection.",
        )
    if st != "created":
        raise HTTPException(status_code=500, detail="Không thể tạo owner assertion (transaction chưa commit).")
    return redact_sensitive_payload(
        {
            **res,
            "provenance_source": "manual_owner_api",
            "asserted_by": principal.human_id,
        }
    )


@router.post("/memory/assertions/{assertion_key}/revoke")
async def revoke_owner_assertion_api(
    assertion_key: str,
    request: Request,
    body: OwnerAssertionRevokeRequest | None = None,
    principal: AuthPrincipal = Depends(_require_human_admin()),
) -> dict[str, Any]:
    """Human-verified revocation of an active owner assertion without deleting history."""
    import time as _time
    from house_manager.engines.owner_assertions import (
        InvalidOwnerAssertionError,
        OwnerAssertionAuthError,
        OwnerAssertionEngine,
    )

    conn, lock = _get_governed_memory_conn_lock(request)
    eng = OwnerAssertionEngine(conn, lock)
    try:
        res = await eng.revoke_assertion_by_key(
            assertion_key,
            caller_principal=principal,
            now_ts=_time.time(),
            reason=body.reason if body is not None else "",
        )
    except OwnerAssertionAuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except InvalidOwnerAssertionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Lỗi nội bộ khi thu hồi owner assertion.") from exc

    st = res.get("status")
    if st == "not_found":
        raise HTTPException(status_code=404, detail=f"Không tìm thấy assertion '{assertion_key}'.")
    if st == "already_inactive":
        raise HTTPException(status_code=409, detail=f"Assertion '{assertion_key}' không còn trạng thái active.")
    if not res.get("revoked"):
        raise HTTPException(status_code=500, detail="Không thể thu hồi owner assertion (transaction chưa commit).")
    return redact_sensitive_payload(res)



class ReasonRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    domain_hint: str = "general"
    tier: str = "reasoning"


@router.post("/ai/reason", dependencies=[Depends(_require_human_admin())])
async def run_reasoning(body: ReasonRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    result = await sup.reasoning_engine.analyze(
        body.question,
        domain_hint=body.domain_hint,
        tier=body.tier,
    )
    return result.to_dict()


@router.get("/ai/router/stats")
async def get_router_stats(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {
        "router": sup.model_router.get_stats(),
        "tools": sup.tool_registry.list_specs(),
        "recent_tool_calls": sup.tool_registry.get_recent_audit(limit=20),
    }


class ApprovalRejectRequest(BaseModel):
    reason: str = ""


@router.get("/approvals")
async def list_approvals(request: Request, status: str | None = None, limit: int = 50) -> dict[str, Any]:
    sup = request.app.state.supervisor
    items = await sup.approval_queue.list_items(status=status, limit=max(1, min(limit, 100)))
    pending_count = sum(1 for i in items if i.get("status") == "pending")
    return {"items": items, "pending_count": pending_count}


@router.post("/approvals/{approval_id}/approve", dependencies=[Depends(_require_human_admin())])
async def approve_pending_action(approval_id: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    expected_hash: str | None = None
    try:
        raw_body = await request.body()
        if raw_body and raw_body.strip():
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("expected_payload_hash"):
                expected_hash = str(parsed["expected_payload_hash"]).strip()
    except (TypeError, ValueError):
        pass
    return await sup.approval_queue.approve(
        approval_id,
        mode=sup.current_mode,
        resolved_by="web_ui",
        expected_payload_hash=expected_hash,
    )


@router.post("/approvals/{approval_id}/reject", dependencies=[Depends(_require_human_admin())])
async def reject_pending_action(approval_id: str, body: ApprovalRejectRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.approval_queue.reject(approval_id, reason=body.reason, resolved_by="web_ui")


@router.get("/proactive/status")
async def get_proactive_status(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.proactive_engine.get_status()


@router.post("/proactive/scan", dependencies=[Depends(_require_human_admin())])
async def run_proactive_scan(request: Request, allow_llm: bool = True) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.proactive_engine.scan_and_act(allow_llm_reasoning=allow_llm)


@router.get("/plans")
async def list_plans(request: Request, limit: int = 20) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"plans": await sup.planning_engine.list_plans(limit=max(1, min(limit, 50)))}


@router.post("/plans/optimize-energy", dependencies=[Depends(_require_human_admin())])
async def run_energy_plan(request: Request, execute: bool = True) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.planning_engine.build_and_run_energy_optimization_plan(execute=execute)


@router.post("/plans/{plan_id}/rollback", dependencies=[Depends(_require_human_admin())])
async def rollback_plan_endpoint(plan_id: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.planning_engine.rollback_plan(plan_id)


class HabitUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str | None = None
    preferred_state: str | None = None
    period: str | None = None


@router.get("/learning/summary", dependencies=[Depends(_require_scope(SCOPE_READ))])
async def get_learning_summary(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.learning_engine.get_summary()


@router.post("/learning/distill", dependencies=[Depends(_require_human_admin())])
async def run_learning_distill(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    promoted = await sup.learning_engine.distill_multi_day_habits()
    return {"promoted_count": len(promoted), "promoted": promoted}


@router.put("/learning/habits/{mem_key:path}", dependencies=[Depends(_require_human_admin())])
async def update_learned_habit(mem_key: str, body: HabitUpdateRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    updated = await sup.learning_engine.update_habit(
        mem_key,
        content=body.content,
        preferred_state=body.preferred_state,
        period=body.period,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy thói quen '{mem_key}'")
    return {"habit": updated}


@router.delete("/learning/habits/{mem_key:path}", dependencies=[Depends(_require_human_admin())])
async def delete_learned_habit(mem_key: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    deleted = await sup.learning_engine.delete_habit(mem_key)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy thói quen '{mem_key}'")
    return {"deleted": True, "mem_key": mem_key}


@router.post("/sync", dependencies=[Depends(_require_human_admin())])
async def sync_states(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    ok = await sup.sync_ha_states()
    return {"synced": ok, "entity_count": sup.context_engine.entity_count}


@router.post("/managers/{manager_name}/evaluate", dependencies=[Depends(_require_human_admin())])
async def evaluate_manager(manager_name: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if manager_name not in sup.managers:
        raise HTTPException(status_code=404, detail=f"Manager '{manager_name}' không tồn tại")
    async with sup._eval_lock:
        out = await sup.run_manager_cycle(manager_name)
    out.pop("_raw_exec_results", None)
    return out


@router.post("/security/verify-camera/{camera_key}", dependencies=[Depends(_require_human_admin())])
async def verify_camera(camera_key: str, request: Request, trigger_alert: bool = False) -> dict[str, Any]:
    """Capture snapshot from camera and verify via AI Vision (default dry-run trigger_alert=false)."""
    sup = request.app.state.supervisor
    try:
        async with sup._vision_lock:
            return await sup.verify_camera_security(camera_key, trigger_alert=trigger_alert)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/model/list")
async def list_models(request: Request, provider: str | None = None) -> dict[str, Any]:
    sup = request.app.state.supervisor
    target = (provider or sup.ai_brain.provider).lower()
    models = await sup.ai_brain.list_models(target)
    return {"provider": target, "models": models, "ai_status": sup.ai_brain.get_status()}


@router.post("/model/retry-primary", dependencies=[Depends(_require_human_admin())])
async def retry_primary_model(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    sup.ai_brain.reset_fallback()
    healthy = await sup.ai_brain.health_check()
    return {"ai_healthy": healthy, "ai_status": sup.ai_brain.get_status()}


@router.post("/model/switch", dependencies=[Depends(_require_human_admin())])
async def switch_model(body: ModelSwitchRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    prov = body.provider.lower().strip()
    if prov not in ("9router", "ai_proxy_router", "ollama"):
        raise HTTPException(status_code=400, detail="Provider phải là '9router', 'ai_proxy_router' hoặc 'ollama'")
    sup.ai_brain.switch_model(prov, body.model, fallback_provider=body.fallback_provider)
    if body.persist:
        await sup.persist_runtime_override(
            "llm",
            {
                "provider": prov,
                "model": body.model,
                "fallback_provider": sup.ai_brain.fallback_provider,
                "env_baseline": sup._env_llm_baseline(),
            },
        )
        if not sup.config.is_ha_addon:
            try:
                env_file = sup.config.base_dir / ".env"
                update_env_key(env_file, "LLM_PROVIDER", prov)
                if body.fallback_provider is not None:
                    update_env_key(env_file, "LLM_FALLBACK_PROVIDER", body.fallback_provider)
                if prov == "9router":
                    update_env_key(env_file, "NINEROUTER_MODEL", body.model)
                elif prov == "ai_proxy_router":
                    update_env_key(env_file, "AI_PROXY_MODEL", body.model)
                else:
                    update_env_key(env_file, "OLLAMA_MODEL", body.model)
            except Exception:
                pass
    return sup.ai_brain.get_status()


@router.post("/model/config", dependencies=[Depends(_require_human_admin())])
async def configure_provider(body: ProviderConfigRequest, request: Request) -> dict[str, Any]:
    """Update provider endpoint, API key (optional), text/vision model & fallback hot without restarting Add-on."""
    sup = request.app.state.supervisor
    try:
        sup.ai_brain.configure_provider(
            body.provider,
            base_url=body.base_url,
            api_key=body.api_key,
            clear_api_key=body.clear_api_key,
            model=body.model,
            vision_model=body.vision_model,
            set_as_primary=body.set_as_primary,
            fallback_provider=body.fallback_provider,
            primary_remote_timeout_sec=body.primary_remote_timeout_sec,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Persist provider connection configs securely in SQLite runtime_overrides
    if hasattr(sup.memory_engine, "get_house_profile"):
        try:
            saved = await sup.memory_engine.get_house_profile("runtime_overrides") or {}
            if not isinstance(saved, dict):
                saved = {}
            pc = dict(saved.get("provider_configs") or {})
            prov = body.provider.lower().strip()
            entry = dict(pc.get(prov) or {})
            if body.base_url is not None and body.base_url.strip():
                entry["base_url"] = body.base_url.strip().rstrip("/")
            if body.clear_api_key:
                entry["api_key"] = ""
            elif body.api_key is not None and body.api_key.strip():
                entry["api_key"] = body.api_key.strip()
            if body.model is not None and body.model.strip():
                entry["model"] = body.model.strip()
            if body.vision_model is not None:
                entry["vision_model"] = body.vision_model.strip()
            pc[prov] = entry
            saved["provider_configs"] = pc
            if body.set_as_primary:
                saved["llm"] = {
                    "provider": sup.ai_brain.provider,
                    "model": sup.ai_brain.get_model_for(sup.ai_brain.provider) if sup.ai_brain.provider != "9router" else sup.ai_brain.ninerouter_model,
                    "fallback_provider": sup.ai_brain.fallback_provider,
                    "env_baseline": sup._env_llm_baseline(),
                }
            if body.primary_remote_timeout_sec is not None:
                saved["primary_remote_timeout_sec"] = sup.ai_brain.primary_remote_timeout_sec
            await sup.memory_engine.save_house_profile("runtime_overrides", saved)
        except Exception:
            pass

    await sup.ai_brain.health_check()
    return sup.ai_brain.get_status()


@router.post("/model/test", dependencies=[Depends(_require_human_admin())])
async def test_provider_connection(body: ProviderTestRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.ai_brain.test_provider_connection(body.provider)


@router.post("/ai/chat", dependencies=[Depends(_require_human_process())])
async def butler_chat(body: ButlerChatRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    from house_manager.engines.chat_assertion_bridge import use_caller_principal

    try:
        with use_caller_principal(getattr(request.state, "auth_principal", None)):
            return await sup.chat_with_butler(body.message, history=body.history)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/ai/insights")
async def get_ai_insights(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    prefs = (
        await sup.memory_engine.get_learned_preferences()
        if hasattr(sup.memory_engine, "get_learned_preferences")
        else []
    )
    overrides = await sup.memory_engine.get_recent_overrides(limit=12)

    mem_ctx: dict[str, Any] = {
        "active_owner_assertions": [],
        "verified_habits_and_lessons": [],
        "behavioral_clean_evidence": [],
        "legacy_memories": [],
        "open_conflicts": [],
    }
    conn = getattr(sup.memory_engine, "_conn", None)
    if conn is not None:
        from house_manager.engines.memory_context_adapter import build_memory_context

        mem_ctx = await build_memory_context(conn, per_tier_limit=6, total_limit=24)

    return redact_sensitive_payload(
        {
            "learned_preferences": prefs,
            "recent_overrides": overrides,
            "ai_status": sup.ai_brain.get_status(),
            "memory_context": mem_ctx,
        }
    )


@router.post("/notify/zalo/toggle", dependencies=[Depends(_require_human_admin())])
async def toggle_zalo(body: ZaloToggleRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if sup.notifier is None:
        raise HTTPException(status_code=503, detail="Notifier chưa được khởi tạo")
    sup.notifier.enabled = body.enabled
    await sup.persist_runtime_override(
        "zalo_enabled",
        {"value": sup.notifier.enabled, "env_baseline": sup._env_zalo_baseline()},
    )
    return {"zalo_enabled": sup.notifier.enabled}


@router.post("/notify/zalo/test", dependencies=[Depends(_require_human_admin())])
async def test_zalo(body: ZaloTestRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if sup.notifier is None:
        raise HTTPException(status_code=503, detail="Notifier chưa được khởi tạo")
    msg = body.message
    if hasattr(sup, "voice_engine") and body.message == ZaloTestRequest().message:
        msg = sup.voice_engine.pick_local_variant("zalo_test", body.message)
    sent = await sup.notifier.send(title=body.title, message=msg, force=True, scenario="zalo_test")
    return {"sent": sent, "service": f"{sup.notifier.domain}.{sup.notifier.service}"}


@router.get("/voice/status")
async def get_voice_status(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.voice_engine.get_status()


@router.post("/voice/config", dependencies=[Depends(_require_human_admin())])
async def update_voice_config(body: VoiceConfigRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        st = sup.voice_engine.set_options(
            use_ai_generation=body.use_ai_generation,
            style=body.style,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await sup.persist_runtime_override(
        "butler_voice",
        {
            "use_ai_generation": sup.voice_engine.use_ai_generation,
            "style": sup.voice_engine.style,
        },
    )
    return st


@router.post("/voice/preview", dependencies=[Depends(_require_human_admin())])
async def preview_voice(body: VoicePreviewRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    spec = PREVIEW_SCENARIOS.get(body.scenario)
    if not spec:
        raise HTTPException(
            status_code=400,
            detail=f"Tình huống không hợp lệ: {body.scenario}. Hợp lệ: {sorted(PREVIEW_SCENARIOS.keys())}",
        )
    prev_style = sup.voice_engine.style
    if body.style and body.style in VOICE_STYLES:
        sup.voice_engine.style = body.style
    try:
        generated, meta = await sup.voice_engine.compose(
            scenario=f"preview_{body.scenario}",
            base_message=str(spec["base"]),
            channel=str(spec["channel"]),
            required_substrings=list(spec.get("required") or []),
            force_ai=sup.voice_engine.use_ai_generation,
        )
    finally:
        sup.voice_engine.style = prev_style
    return {
        "scenario": body.scenario,
        "label": spec["label"],
        "channel": spec["channel"],
        "style": body.style if (body.style in VOICE_STYLES) else prev_style,
        "base_message": spec["base"],
        "generated_message": generated,
        "source": meta.get("source"),
        "model": meta.get("model"),
    }


@router.get("/utilities/status")
async def get_utilities_status(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.utilities.get_status()


@router.post("/utilities/toggle", dependencies=[Depends(_require_human_admin())])
async def toggle_utility(body: UtilityToggleRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    valid = set(ALL_UTILITY_KEYS)
    if body.feature not in valid:
        raise HTTPException(status_code=400, detail=f"Tiện ích không hợp lệ: {body.feature}")
    await sup.utilities.set_feature_enabled_async(body.feature, body.enabled)
    return sup.utilities.get_status()


@router.post("/utilities/builtin/config", dependencies=[Depends(_require_human_admin())])
async def update_builtin_utility_config(body: BuiltinUtilityConfigRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if body.feature not in set(ALL_UTILITY_KEYS):
        raise HTTPException(status_code=400, detail=f"Tiện ích không hợp lệ: {body.feature}")
    settings = dict(sup.config.settings or {})
    butler = dict(settings.get("butler_utilities") or {})
    feat_cfg = dict(butler.get(body.feature) or {})
    for k, v in (body.updates or {}).items():
        if k == "enabled":
            continue
        feat_cfg[k] = v
    butler[body.feature] = feat_cfg
    settings["butler_utilities"] = butler
    cfg_dir = sup.config.config_dir
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "settings.yaml").write_text(
        yaml.safe_dump(settings, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    await sup.reload_house_config(sync_feature_toggles_from_settings=False)
    return sup.utilities.get_status()


@router.get("/utilities/custom")
async def list_custom_utilities(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"items": sup.utilities.list_custom_utilities()}


@router.post("/utilities/custom", dependencies=[Depends(_require_human_admin())])
async def create_custom_utility(body: CustomUtilityRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        item = await sup.utilities.create_custom_utility(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sup.apply_entity_filter()
    return {"item": item, "status": sup.utilities.get_status()}


@router.put("/utilities/custom/{uid}", dependencies=[Depends(_require_human_admin())])
async def update_custom_utility(uid: str, body: CustomUtilityRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        item = await sup.utilities.update_custom_utility(uid, body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sup.apply_entity_filter()
    return {"item": item, "status": sup.utilities.get_status()}


@router.post("/utilities/custom/{uid}/toggle", dependencies=[Depends(_require_human_admin())])
async def toggle_custom_utility(uid: str, body: CustomUtilityToggleRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        item = await sup.utilities.toggle_custom_utility(uid, body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"item": item, "status": sup.utilities.get_status()}


@router.post("/utilities/custom/{uid}/test", dependencies=[Depends(_require_human_admin())])
async def test_custom_utility(uid: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        result = await sup.utilities.test_custom_utility(uid)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"result": result, "status": sup.utilities.get_status()}


@router.delete("/utilities/custom/{uid}", dependencies=[Depends(_require_human_admin())])
async def delete_custom_utility(uid: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        await sup.utilities.delete_custom_utility(uid)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    sup.apply_entity_filter()
    return {"deleted": uid, "status": sup.utilities.get_status()}


@router.post("/utilities/room-guest", dependencies=[Depends(_require_human_admin())])
async def set_room_guest(body: RoomGuestRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        await sup.utilities.set_room_guest(body.room_id, body.has_guest)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return sup.utilities.get_status()


@router.get("/utilities/camera-occupancy")
async def list_camera_occupancy_zones(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return {"zones": sup.utilities.get_camera_occupancy_status()}


@router.post("/utilities/camera-occupancy/zone", dependencies=[Depends(_require_human_admin())])
async def upsert_camera_occupancy_zone(body: CameraOccupancyZoneRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        zone = await sup.utilities.upsert_camera_occupancy_zone(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sup.apply_entity_filter()
    return {"zone": zone, "status": sup.utilities.get_status()}


@router.delete("/utilities/camera-occupancy/zone/{zone_id}", dependencies=[Depends(_require_human_admin())])
async def delete_camera_occupancy_zone(zone_id: str, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        await sup.utilities.delete_camera_occupancy_zone(zone_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    sup.apply_entity_filter()
    return {"deleted": zone_id, "status": sup.utilities.get_status()}


@router.post("/utilities/camera-occupancy/zone/{zone_id}/check", dependencies=[Depends(_require_human_admin())])
async def check_camera_occupancy_zone(zone_id: str, body: CameraOccupancyCheckRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        res = await sup.utilities.check_camera_occupancy_zone_now(
            zone_id, execute_if_empty=bool(body.execute_if_empty)
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"result": res, "status": sup.utilities.get_status()}


@router.post("/utilities/maintenance/mark", dependencies=[Depends(_require_human_admin())])
async def mark_maintenance_done(body: MaintenanceMarkRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    try:
        return await sup.utilities.mark_maintenance_done(body.key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/utilities/solar-summary/send", dependencies=[Depends(_require_human_admin())])
async def trigger_solar_summary(body: BriefingTriggerRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if body.send_zalo:
        return await sup.utilities.send_solar_summary(force=True)
    return {"sent": False, "message": sup.utilities.build_solar_summary_text()}


@router.post("/utilities/briefing/send", dependencies=[Depends(_require_human_admin())])
async def trigger_daily_briefing(body: BriefingTriggerRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    if body.send_zalo:
        return await sup.utilities.send_daily_briefing(force=True)
    return {"sent": False, "message": sup.utilities.build_daily_briefing_text()}


@router.post("/utilities/weather-briefing/send", dependencies=[Depends(_require_human_admin())])
async def trigger_weather_briefing(body: WeatherBriefingTriggerRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return await sup.utilities.send_weather_briefing(
        send_zalo=bool(body.send_zalo),
        speak_tts=bool(body.speak_tts),
        force=True,
    )


@router.post("/utilities/tts/test", dependencies=[Depends(_require_human_admin())])
async def test_google_home_tts(body: TTSTestRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    msg = body.message
    if hasattr(sup, "voice_engine") and body.message == TTSTestRequest().message:
        msg = sup.voice_engine.pick_local_variant("tts_test", body.message)
    ok = await sup.utilities.speak_google_home(msg, force=True, scenario="tts_test")
    return {"spoken": ok, "message": msg}


# --- Multi-Home Setup, Auto-Discovery & Import/Export APIs ---
def _discover_ha_entities(states: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    buckets: dict[str, list[dict[str, str]]] = {
        "persons": [],
        "climates": [],
        "fans": [],
        "lights": [],
        "covers": [],
        "locks": [],
        "vacuums": [],
        "cameras": [],
        "weathers": [],
        "calendars": [],
        "media_players": [],
        "tts_entities": [],
        "rain_sensors": [],
        "aqi_sensors": [],
        "pm25_sensors": [],
        "uv_sensors": [],
        "wind_sensors": [],
        "door_sensors": [],
        "presence_sensors": [],
        "hazard_sensors": [],
        "switches": [],
        "energy_sensors": [],
        "maintenance_buttons": [],
    }
    for eid, st in sorted(states.items()):
        domain = eid.split(".", 1)[0]
        attrs = st.get("attributes") or {}
        name = str(attrs.get("friendly_name") or eid)
        dc = str(attrs.get("device_class") or "").lower()
        item = {"entity_id": eid, "name": name, "state": str(st.get("state") or "")}
        el = eid.lower()

        if domain == "person":
            buckets["persons"].append(item)
        elif domain == "climate":
            buckets["climates"].append(item)
        elif domain == "fan":
            buckets["fans"].append(item)
        elif domain == "light":
            buckets["lights"].append(item)
        elif domain == "cover":
            buckets["covers"].append(item)
        elif domain == "lock":
            buckets["locks"].append(item)
        elif domain == "vacuum":
            buckets["vacuums"].append(item)
        elif domain == "camera":
            buckets["cameras"].append(item)
        elif domain == "weather":
            buckets["weathers"].append(item)
        elif domain == "calendar":
            buckets["calendars"].append(item)
        elif domain == "media_player":
            buckets["media_players"].append(item)
        elif domain == "tts":
            buckets["tts_entities"].append(item)
        elif domain == "switch":
            buckets["switches"].append(item)
        elif domain in ("input_button", "input_datetime"):
            buckets["maintenance_buttons"].append(item)
        elif domain == "binary_sensor":
            if dc in ("smoke", "gas", "carbon_monoxide", "moisture"):
                buckets["hazard_sensors"].append({**item, "device_class": dc})
            if dc in ("door", "window", "opening") or "door" in el or "cua_" in el:
                buckets["door_sensors"].append(item)
            if dc in ("occupancy", "presence", "motion") or any(k in el for k in ("presence", "occupancy", "motion")):
                buckets["presence_sensors"].append(item)
            if dc == "moisture" or "rain" in el or "mua" in el:
                buckets["rain_sensors"].append(item)
        elif domain == "sensor":
            if any(k in el for k in ("rain", "mua")) or dc == "precipitation":
                buckets["rain_sensors"].append(item)
            if dc == "aqi" or any(k in el for k in ("_aqi", "aqi_", "air_quality_index", "waqi", "iqair")):
                buckets["aqi_sensors"].append(item)
            if dc == "pm25" or any(k in el for k in ("pm25", "pm2_5", "pm_2_5", "bui_min")):
                buckets["pm25_sensors"].append(item)
            if any(k in el for k in ("uv_index", "_uv")):
                buckets["uv_sensors"].append(item)
            if dc == "wind_speed" or any(k in el for k in ("wind_speed", "toc_do_gio")):
                buckets["wind_sensors"].append(item)
            non_ess_battery = any(
                k in el
                for k in (
                    "phone",
                    "iphone",
                    "android",
                    "watch",
                    "door",
                    "cua_",
                    "contact",
                    "motion",
                    "presence",
                    "occupancy",
                    "button",
                    "remote",
                    "lock",
                    "vacuum",
                    "robot",
                    "temp",
                    "humid",
                )
            )
            is_ess_sensor = any(k in el for k in ("inverter", "pv", "solar", "grid", "load", "ess", "bms", "soc"))
            if is_ess_sensor or (dc in ("power", "energy") and not non_ess_battery) or (
                dc == "battery" and not non_ess_battery and any(k in el for k in ("inverter", "solar", "ess", "ups", "bms", "hybrid", "pack"))
            ):
                buckets["energy_sensors"].append(item)
    return buckets


@router.get("/setup/discover")
async def setup_discover(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    states = (
        sup.context_engine.get_all_raw_states()
        if hasattr(sup.context_engine, "get_all_raw_states")
        else (getattr(sup.context_engine, "_states", {}) or {})
    )
    return {
        "total_entities": len(states),
        "tracked_entities": sup.context_engine.entity_count,
        "discovered": _discover_ha_entities(states),
    }


# --- Entity Filter & Token-Saving Management APIs ---
@router.get("/entities/filter")
async def get_entity_filter_overview(
    request: Request,
    q: str = "",
    domain: str = "",
    status: str = "all",
    limit: int = 150,
    offset: int = 0,
) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return sup.context_engine.get_entity_filter_overview(
        query=q,
        domain=domain,
        status=status,
        limit=limit,
        offset=offset,
    )


@router.post("/entities/filter", dependencies=[Depends(_require_human_admin())])
async def update_entity_filter(body: EntityFilterUpdateRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    cur = sup.context_engine.entity_filter.config
    updates = body.model_dump(exclude_none=True)
    merged = {**cur, **updates}
    await sup.save_entity_filter(merged)
    return sup.context_engine.get_entity_filter_overview(limit=150)


@router.post("/entities/filter/bulk", dependencies=[Depends(_require_human_admin())])
async def bulk_update_entity_filter(body: EntityFilterBulkRequest, request: Request) -> dict[str, Any]:
    from house_manager.engines.entity_filter import DEFAULT_ENTITY_FILTER_CONFIG

    sup = request.app.state.supervisor
    cfg = sup.context_engine.entity_filter.config
    act = str(body.action or "").strip().lower()

    excl_e = set(cfg.get("excluded_entities") or [])
    incl_e = set(cfg.get("included_entities") or [])
    excl_d = set(cfg.get("excluded_domains") or [])
    excl_p = list(cfg.get("excluded_patterns") or [])

    if act == "exclude_entities":
        for raw_eid in body.entity_ids:
            eid = str(raw_eid or "").strip().lower()
            if "." in eid:
                excl_e.add(eid)
                incl_e.discard(eid)
        cfg["excluded_entities"] = sorted(excl_e)
        cfg["included_entities"] = sorted(incl_e)
    elif act == "restore_entities":
        from house_manager.engines.entity_filter import EntityFilter

        raw_map = sup.context_engine.get_all_raw_states()
        for raw_eid in body.entity_ids:
            eid = str(raw_eid or "").strip().lower()
            if "." in eid:
                excl_e.discard(eid)
        probe_cfg = {**cfg, "excluded_entities": sorted(excl_e), "included_entities": sorted(incl_e)}
        probe_ef = EntityFilter(probe_cfg, referenced_entities=sup.context_engine.entity_filter.referenced_entities)
        for raw_eid in body.entity_ids:
            eid = str(raw_eid or "").strip().lower()
            if "." in eid and not probe_ef.should_track(eid, raw_map.get(eid)):
                incl_e.add(eid)
        cfg["excluded_entities"] = sorted(excl_e)
        cfg["included_entities"] = sorted(incl_e)
    elif act == "exclude_domain":
        dom = str(body.domain or "").strip().lower().rstrip(".")
        if not dom:
            raise HTTPException(status_code=400, detail="Thiếu tên domain cần loại trừ")
        excl_d.add(dom)
        cfg["excluded_domains"] = sorted(excl_d)
    elif act == "restore_domain":
        dom = str(body.domain or "").strip().lower().rstrip(".")
        if not dom:
            raise HTTPException(status_code=400, detail="Thiếu tên domain cần khôi phục")
        excl_d.discard(dom)
        cfg["excluded_domains"] = sorted(excl_d)
    elif act == "add_pattern":
        pat = str(body.pattern or "").strip().lower()
        if not pat:
            raise HTTPException(status_code=400, detail="Thiếu mẫu wildcard (vd: *_linkquality)")
        if pat not in excl_p:
            excl_p.append(pat)
        cfg["excluded_patterns"] = excl_p
    elif act == "remove_pattern":
        pat = str(body.pattern or "").strip().lower()
        cfg["excluded_patterns"] = [p for p in excl_p if p != pat]
    elif act == "apply_preset":
        preset = str(body.preset or "").strip().lower()
        if preset == "profile_only":
            cfg["mode"] = "profile_only"
            cfg["auto_exclude_noise_domains"] = True
            cfg["auto_exclude_diagnostic"] = True
        elif preset == "smart_clean":
            cfg["mode"] = "exclude_list"
            cfg["auto_exclude_noise_domains"] = True
            cfg["auto_exclude_diagnostic"] = True
        elif preset == "track_all":
            cfg = dict(DEFAULT_ENTITY_FILTER_CONFIG)
        else:
            raise HTTPException(status_code=400, detail=f"Preset không hợp lệ: {preset}")
    else:
        raise HTTPException(status_code=400, detail=f"Hành động lọc không hợp lệ: {act}")

    await sup.save_entity_filter(cfg)
    return sup.context_engine.get_entity_filter_overview(limit=150)


@router.get("/setup/config", dependencies=[Depends(_require_human_admin())])
async def setup_get_config(request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    return redact_sensitive_payload(
        {
            "house_profile": sup.config.house_profile,
            "settings": sup.config.settings,
            "policies": sup.config.policies,
            "custom_utilities": sup.utilities.list_custom_utilities(),
        }
    )


@router.post("/setup/config", dependencies=[Depends(_require_human_admin())])
async def setup_save_config(body: HouseSetupSaveRequest, request: Request) -> dict[str, Any]:
    sup = request.app.state.supervisor
    cfg_dir = sup.config.config_dir
    cfg_dir.mkdir(parents=True, exist_ok=True)
    saved_files: list[str] = []

    if body.house_profile is not None:
        if not isinstance(body.house_profile, dict):
            raise HTTPException(status_code=400, detail="house_profile phải là object JSON hợp lệ")
        (cfg_dir / "house_profile.yaml").write_text(
            yaml.safe_dump(body.house_profile, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        saved_files.append("house_profile.yaml")

    if body.settings is not None:
        if not isinstance(body.settings, dict):
            raise HTTPException(status_code=400, detail="settings phải là object JSON hợp lệ")
        (cfg_dir / "settings.yaml").write_text(
            yaml.safe_dump(body.settings, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        saved_files.append("settings.yaml")

    if body.policies is not None:
        if not isinstance(body.policies, dict):
            raise HTTPException(status_code=400, detail="policies phải là object JSON hợp lệ")
        (cfg_dir / "policies.yaml").write_text(
            yaml.safe_dump(body.policies, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        saved_files.append("policies.yaml")

    await sup.reload_house_config(sync_feature_toggles_from_settings=(body.settings is not None))
    if body.custom_utilities is not None:
        await sup.utilities.import_custom_utilities(body.custom_utilities)
        saved_files.append("custom_utilities")
    return {
        "saved": saved_files,
        "utilities_status": sup.utilities.get_status(),
    }


@router.post("/setup/auto-generate", dependencies=[Depends(_require_human_admin())])
async def setup_auto_generate(request: Request) -> dict[str, Any]:
    """Auto-build a working starter house_profile & settings from live HA entities for any new home."""
    sup = request.app.state.supervisor
    states = (
        sup.context_engine.get_all_raw_states()
        if hasattr(sup.context_engine, "get_all_raw_states")
        else (getattr(sup.context_engine, "_states", {}) or {})
    )
    disc = _discover_ha_entities(states)

    members = {p["entity_id"]: p["name"] for p in disc["persons"]}
    exterior_doors = {
        d["entity_id"]: d["name"]
        for d in disc["door_sensors"]
        if not any(k in d["entity_id"].lower() for k in ("wc", "toilet", "fridge", "tu_lanh"))
    }
    fridge_door = next(
        (d["entity_id"] for d in disc["door_sensors"] if any(k in d["entity_id"].lower() for k in ("fridge", "tu_lanh"))),
        "",
    )
    main_lock = disc["locks"][0]["entity_id"] if disc["locks"] else ""
    weather_eid = disc["weathers"][0]["entity_id"] if disc["weathers"] else ""
    rain_sensor = next(
        (r["entity_id"] for r in disc["rain_sensors"] if "rainwater" in r["entity_id"].lower() or r["entity_id"].startswith("binary_sensor.")),
        disc["rain_sensors"][0]["entity_id"] if disc["rain_sensors"] else "",
    )
    robot_eid = disc["vacuums"][0]["entity_id"] if disc["vacuums"] else ""
    calendar_eid = disc["calendars"][0]["entity_id"] if disc["calendars"] else ""

    # Auto-group climates into bedrooms/rooms if rooms are currently empty
    rooms: dict[str, Any] = {}
    for idx, c in enumerate(disc["climates"], 1):
        rid = f"phong_{idx}"
        rooms[rid] = {
            "name": c["name"],
            "guest_supported": True,
            "auto_away": False,
            "members": [],
            "lights": [],
            "fans": [],
            "climates": [c["entity_id"]],
            "sensors": [],
        }

    # Auto-detect energy sensors if present (strictly ESS/inverter/solar; never phone/door batteries)
    def _find_energy(*keywords: str) -> str:
        for e in disc["energy_sensors"]:
            el = e["entity_id"].lower()
            if all(k in el for k in keywords):
                return e["entity_id"]
        return ""

    battery_soc_eid = (
        _find_energy("battery", "soc")
        or _find_energy("inverter", "battery")
        or _find_energy("solar", "battery")
        or _find_energy("ess", "battery")
        or _find_energy("bms", "soc")
    )
    energy_keys = {
        "pv_total_power": _find_energy("pv", "power") or _find_energy("solar", "power"),
        "load_power": _find_energy("load", "power"),
        "battery_soc": battery_soc_eid,
        "battery_power": _find_energy("battery", "power"),
        "today_pv": _find_energy("today", "production") or _find_energy("today", "pv"),
        "today_load": _find_energy("today", "load"),
    }
    energy_keys = {k: v for k, v in energy_keys.items() if v}

    new_profile: dict[str, Any] = {
        "house": {
            "name": "Ngôi nhà thông minh",
            "location": "Việt Nam",
            "climate_region": "tropical_central",
            "members": members,
            "member_profiles": {},
            "friendly_names": {},
            "energy_system": {
                "enabled": bool(energy_keys),
                "inverter": "",
                "battery_kwh": 0,
                "max_discharge_w": 3000,
                "ev": "",
                "key_entities": energy_keys,
            },
            "doors": {
                "main_lock": main_lock,
                "fridge_door": fridge_door,
                "exterior_doors": exterior_doors,
                "sheltered_doors": [],
                "exterior_security_lights": [],
            },
            "weather_and_rain": {
                "weather_entity": weather_eid,
                "aqi_sensor": disc["aqi_sensors"][0]["entity_id"] if disc["aqi_sensors"] else "",
                "pm25_sensor": disc["pm25_sensors"][0]["entity_id"] if disc["pm25_sensors"] else "",
                "uv_sensor": disc["uv_sensors"][0]["entity_id"] if disc["uv_sensors"] else "",
                "wind_speed_sensor": disc["wind_sensors"][0]["entity_id"] if disc["wind_sensors"] else "",
                "wind_gust_sensor": "",
                "rain_sensor": rain_sensor,
                "heavy_rain_sensor": "",
                "rain_intensity_sensor": "",
                "rain_1h_sensor": "",
                "rain_10m_sensor": "",
            },
            "routines_entities": {
                "calendar_holiday": calendar_eid,
                "curtains": [],
                "morning_ac_entities": [c["entity_id"] for c in disc["climates"]],
                "robot_vacuum": robot_eid,
                "medicine_reminders": [],
                "monitored_appliances": [],
                "maintenance_items": [],
            },
        },
        "rooms": rooms,
        "fan_profiles": {},
    }

    # Update settings camera_map & TTS speaker if discovered
    new_settings = dict(sup.config.settings or {})
    sec_vis = dict(new_settings.get("security_vision") or {})
    cam_map: dict[str, Any] = {}
    for cam in disc["cameras"][:6]:
        ckey = cam["entity_id"].split(".", 1)[-1]
        cam_map[ckey] = {
            "camera": cam["entity_id"],
            "label": cam["name"],
            "deterrent_light": None,
            "is_public_sidewalk": False,
            "zone_desc": f"Khu vực {cam['name']}",
        }
    sec_vis["camera_map"] = cam_map
    new_settings["security_vision"] = sec_vis

    butler_cfg = dict(new_settings.get("butler_utilities") or {})
    tts_cfg = dict(butler_cfg.get("google_home_tts") or {})
    if disc["tts_entities"] and not tts_cfg.get("tts_entity"):
        tts_cfg["tts_entity"] = disc["tts_entities"][0]["entity_id"]
    if disc["media_players"] and not tts_cfg.get("speaker_entity"):
        tts_cfg["speaker_entity"] = disc["media_players"][0]["entity_id"]
    butler_cfg["google_home_tts"] = tts_cfg
    new_settings["butler_utilities"] = butler_cfg

    cfg_dir = sup.config.config_dir
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "house_profile.yaml").write_text(
        yaml.safe_dump(new_profile, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (cfg_dir / "settings.yaml").write_text(
        yaml.safe_dump(new_settings, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    await sup.reload_house_config()
    return {
        "house_profile": new_profile,
        "settings": new_settings,
        "discovered_counts": {k: len(v) for k, v in disc.items()},
    }
