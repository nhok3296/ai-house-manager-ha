"""0-LLM Emergency Hazard Monitor for smoke, gas, carbon_monoxide, and moisture sensors.

Safety invariants:
- Runs completely deterministically with ZERO LLM dependency.
- Dedicated emergency dispatch bypasses zalo_enabled, long dedup, quiet hours, away mode, and Kill Switch.
- Gas alerts NEVER trigger any electrical switching (spark hazard); smoke/CO/moisture default to alert-only.
- Narrow health exception: alerts homeowner when a hazard sensor becomes unavailable or low-battery.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

HAZARD_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"smoke", "gas", "carbon_monoxide", "moisture"}
)

_HAZARD_LABELS_VI: dict[str, tuple[str, str]] = {
    "gas": ("🚨 CẢNH BÁO RÒ RỈ GAS", "Phát hiện khí GAS nguy hiểm! Tuyệt đối không bật/tắt công tắc điện, hãy khóa van gas và mở cửa thông thoáng ngay."),
    "smoke": ("🔥 CẢNH BÁO KHÓI / CHÁY", "Phát hiện KHÓI bất thường! Vui lòng kiểm tra khu vực ngay lập tức."),
    "carbon_monoxide": ("☠️ CẢNH BÁO KHÍ ĐỘC CO", "Phát hiện nồng độ khí CO nguy hiểm! Hãy sơ tán và thông gió ngay lập tức."),
    "moisture": ("💧 CẢNH BÁO RÒ RỈ NƯỚC", "Phát hiện rò rỉ/tràn nước! Vui lòng kiểm tra đường ống hoặc khu vực ẩm ướt."),
}


def is_hazard_sensor(entity_id: str, state_obj: dict[str, Any] | None) -> bool:
    """Return True if entity_id is a binary_sensor with a monitored hazard device_class."""
    eid_l = str(entity_id or "").strip().lower()
    if not eid_l.startswith("binary_sensor."):
        return False
    attrs = (state_obj or {}).get("attributes") or {}
    dc = str(attrs.get("device_class") or "").strip().lower()
    return dc in HAZARD_DEVICE_CLASSES


class HazardMonitor:
    """Deterministic emergency monitor for smoke, gas, CO, and moisture sensors."""

    def __init__(
        self,
        *,
        ha_rest: Any,
        context_engine: Any,
        notifier: Any = None,
        utilities: Any = None,
        memory_engine: Any = None,
        settings: dict[str, Any] | None = None,
        repeat_interval_sec: float = 90.0,
        max_repeats: int = 10,
        slow_repeat_interval_sec: float = 300.0,
        low_battery_threshold: float = 20.0,
        health_dedup_sec: float = 21600.0,
    ) -> None:
        self._ha = ha_rest
        self._context = context_engine
        self._notifier = notifier
        self._utilities = utilities
        self._memory = memory_engine
        self._settings = settings or {}
        self.repeat_interval_sec = max(60.0, float(repeat_interval_sec))
        self.max_repeats = max(1, int(max_repeats))
        self.slow_repeat_interval_sec = max(60.0, float(slow_repeat_interval_sec))
        self.low_battery_threshold = float(low_battery_threshold)
        self.health_dedup_sec = float(health_dedup_sec)

        self._active_hazards: dict[str, dict[str, Any]] = {}
        self._health_notified: dict[str, float] = {}
        self._mobile_services: list[str] = []
        self._last_scan_ts: float = 0.0
        self._last_test_ts: float = 0.0

    def _raw_states(self) -> dict[str, dict[str, Any]]:
        if hasattr(self._context, "get_all_raw_states"):
            return self._context.get_all_raw_states()
        return dict(getattr(self._context, "_states", {}) or {})

    async def _discover_mobile_services(self) -> list[str]:
        try:
            services = await self._ha.get_services()
        except Exception as exc:
            logger.debug("HazardMonitor get_services failed: %s", exc)
            return self._mobile_services
        found: list[str] = []
        for item in services or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("domain") or "").strip().lower() != "notify":
                continue
            srvs = item.get("services")
            if isinstance(srvs, dict):
                for name in srvs.keys():
                    sname = str(name or "").strip()
                    if sname.startswith("mobile_app_") and sname not in found:
                        found.append(sname)
        self._mobile_services = sorted(found)
        return self._mobile_services

    def _resolve_tts_targets(self) -> tuple[str, str]:
        cfg = (self._utilities._cfg if self._utilities is not None and hasattr(self._utilities, "_cfg") else None) or (
            self._settings.get("butler_utilities") or {}
        )
        tts_cfg = cfg.get("google_home_tts") or {}
        return str(tts_cfg.get("tts_entity") or "").strip(), str(tts_cfg.get("speaker_entity") or "").strip()

    @staticmethod
    def _sensor_label(entity_id: str, state_obj: dict[str, Any] | None) -> str:
        attrs = (state_obj or {}).get("attributes") or {}
        fn = str(attrs.get("friendly_name") or "").strip()
        return fn if fn else entity_id

    @staticmethod
    def _extract_battery_pct(entity_id: str, state_obj: dict[str, Any], all_states: dict[str, dict[str, Any]]) -> float | None:
        attrs = state_obj.get("attributes") or {}
        for key in ("battery_level", "battery"):
            raw = attrs.get(key)
            if raw is not None and not isinstance(raw, bool):
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    pass
        stem = entity_id.split(".", 1)[-1]
        for cand in (f"sensor.{stem}_battery", f"sensor.{stem}_battery_level"):
            st = all_states.get(cand)
            if isinstance(st, dict):
                try:
                    return float(st.get("state"))
                except (TypeError, ValueError):
                    pass
        return None

    async def _dispatch_emergency(
        self,
        *,
        title: str,
        message: str,
        spoken_text: str,
        tag: str,
        scenario: str = "hazard_alert",
        hazard_entity_id: str | None = None,
    ) -> dict[str, Any]:
        """Send emergency alert across Zalo, notify.mobile_app_*, and TTS speaker with zero LLM."""
        results: dict[str, Any] = {"zalo": False, "mobile_app": [], "tts": False}

        # 1. Zalo emergency channel (force=True bypasses zalo_enabled & dedup; skip_ai_voice=True avoids LLM)
        if self._notifier is not None:
            try:
                results["zalo"] = bool(
                    await self._notifier.send(
                        title=title,
                        message=message,
                        force=True,
                        skip_ai_voice=True,
                        mirror_tts=False,
                        scenario=scenario,
                        topic_key=tag,
                    )
                )
            except Exception as exc:
                logger.warning("HazardMonitor Zalo dispatch failed (%s): %s", tag, exc)

        # 2. Mobile App critical push notifications
        if not self._mobile_services:
            await self._discover_mobile_services()
        mobile_data: dict[str, Any] = {
            "push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
            "ttl": 0,
            "priority": "high",
            "importance": "high",
            "channel": "alarm_stream",
            "tag": tag,
        }
        if hazard_entity_id:
            mobile_data["actions"] = [
                {"action": f"ACK_HAZARD_{hazard_entity_id}", "title": "Đã xử lý / Xác nhận"}
            ]
        for srv in list(self._mobile_services):
            try:
                await self._ha.call_service(
                    "notify",
                    srv,
                    {
                        "title": title,
                        "message": message,
                        "data": mobile_data,
                    },
                )
                results["mobile_app"].append(srv)
            except Exception as exc:
                logger.warning("HazardMonitor mobile_app (%s) dispatch failed: %s", srv, exc)

        # 3. Direct TTS speaker alert (bypasses nap_quiet_tts, away check, and google_home_tts disabled flag)
        tts_entity, speaker_entity = self._resolve_tts_targets()
        if tts_entity and speaker_entity:
            try:
                await self._ha.call_service(
                    "tts",
                    "speak",
                    {
                        "entity_id": tts_entity,
                        "media_player_entity_id": speaker_entity,
                        "message": spoken_text,
                    },
                )
                results["tts"] = True
            except Exception as exc:
                logger.warning("HazardMonitor TTS dispatch failed (%s): %s", speaker_entity, exc)

        return results

    async def _maybe_alert_hazard(
        self,
        entity_id: str,
        state_obj: dict[str, Any],
        now_ts: float,
    ) -> bool:
        attrs = state_obj.get("attributes") or {}
        dc = str(attrs.get("device_class") or "").strip().lower()
        name = self._sensor_label(entity_id, state_obj)
        entry = self._active_hazards.get(entity_id)

        if entry is None:
            entry = {
                "entity_id": entity_id,
                "device_class": dc,
                "name": name,
                "first_seen_ts": now_ts,
                "last_alert_ts": 0.0,
                "alert_count": 0,
                "acknowledged": False,
                "ack_by": None,
                "ack_ts": None,
            }
            self._active_hazards[entity_id] = entry

        if entry["acknowledged"]:
            return False
        eff_interval = (
            self.slow_repeat_interval_sec
            if entry["alert_count"] >= self.max_repeats
            else self.repeat_interval_sec
        )
        if entry["last_alert_ts"] > 0 and (now_ts - entry["last_alert_ts"]) < eff_interval:
            return False

        title, detail = _HAZARD_LABELS_VI.get(
            dc, ("🚨 CẢNH BÁO NGUY HIỂM", "Phát hiện cảm biến nguy hiểm đang kích hoạt!")
        )
        attempt = entry["alert_count"] + 1
        if attempt <= self.max_repeats:
            suffix = f"(Lần báo #{attempt}/{self.max_repeats})"
        else:
            suffix = f"(Nhắc lại định kỳ 5 phút - Lần #{attempt})"
        msg = f"[{name}] ({entity_id}): {detail} {suffix}"
        spoken = f"Khẩn cấp! {name}. {detail}"

        await self._dispatch_emergency(
            title=title,
            message=msg,
            spoken_text=spoken,
            tag=f"hazard_{entity_id}",
            scenario=f"hazard_{dc}",
            hazard_entity_id=entity_id,
        )
        entry["last_alert_ts"] = now_ts
        entry["alert_count"] = attempt

        if self._memory is not None and hasattr(self._memory, "log_anomaly"):
            try:
                await self._memory.log_anomaly(
                    "hazard_monitor",
                    "critical",
                    msg,
                    {"entity_id": entity_id, "device_class": dc, "attempt": attempt},
                )
            except Exception:
                pass
        return True

    async def _check_sensor_health(
        self,
        entity_id: str,
        state_obj: dict[str, Any],
        all_states: dict[str, dict[str, Any]],
        now_ts: float,
    ) -> None:
        st = str(state_obj.get("state") or "").strip().lower()
        name = self._sensor_label(entity_id, state_obj)
        dc = str((state_obj.get("attributes") or {}).get("device_class") or "").strip().lower()

        if st in ("unavailable", "unknown"):
            hkey = f"unavail:{entity_id}"
            last_ts = self._health_notified.get(hkey, 0.0)
            if (now_ts - last_ts) >= self.health_dedup_sec:
                self._health_notified[hkey] = now_ts
                msg = (
                    f"Cảm biến an toàn [{name}] ({entity_id}, loại {dc}) đang ở trạng thái {st}. "
                    "Vui lòng kiểm tra nguồn điện hoặc kết nối để đảm bảo cảnh báo khẩn hoạt động."
                )
                if self._notifier is not None:
                    try:
                        await self._notifier.send(
                            title="⚠️ Cảm biến an toàn mất kết nối",
                            message=msg,
                            force=True,
                            skip_ai_voice=True,
                            mirror_tts=False,
                            scenario="hazard_sensor_health",
                            topic_key=hkey,
                        )
                    except Exception as exc:
                        logger.debug("Hazard health notify failed: %s", exc)
        else:
            self._health_notified.pop(f"unavail:{entity_id}", None)

        batt = self._extract_battery_pct(entity_id, state_obj, all_states)
        if batt is not None and batt < self.low_battery_threshold:
            bkey = f"battery:{entity_id}"
            last_ts = self._health_notified.get(bkey, 0.0)
            if (now_ts - last_ts) >= self.health_dedup_sec:
                self._health_notified[bkey] = now_ts
                msg = (
                    f"Cảm biến an toàn [{name}] ({entity_id}) sắp hết pin ({batt:.0f}%). "
                    "Vui lòng thay pin sớm."
                )
                if self._notifier is not None:
                    try:
                        await self._notifier.send(
                            title="🔋 Cảm biến an toàn yếu pin",
                            message=msg,
                            force=True,
                            skip_ai_voice=True,
                            mirror_tts=False,
                            scenario="hazard_sensor_health",
                            topic_key=bkey,
                        )
                    except Exception as exc:
                        logger.debug("Hazard battery notify failed: %s", exc)
        elif batt is not None and batt >= self.low_battery_threshold:
            self._health_notified.pop(f"battery:{entity_id}", None)

    async def scan_all(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Scan all raw HA states for active hazards or unhealthy hazard sensors."""
        ts = time.time() if now_ts is None else float(now_ts)
        self._last_scan_ts = ts
        await self._discover_mobile_services()
        all_states = self._raw_states()
        monitored = 0
        alerted = 0

        for eid, st_obj in sorted(all_states.items()):
            if not is_hazard_sensor(eid, st_obj):
                continue
            monitored += 1
            st_val = str(st_obj.get("state") or "").strip().lower()
            if st_val == "on":
                if await self._maybe_alert_hazard(eid, st_obj, ts):
                    alerted += 1
            elif st_val == "off":
                self._active_hazards.pop(eid, None)
            await self._check_sensor_health(eid, st_obj, all_states, ts)

        return {
            "monitored_sensors": monitored,
            "active_hazards": len(self._active_hazards),
            "alerted_now": alerted,
            "mobile_services": len(self._mobile_services),
        }

    async def handle_state_change(
        self,
        entity_id: str,
        state_obj: dict[str, Any],
        *,
        now_ts: float | None = None,
    ) -> None:
        """React immediately to a state_changed event for a hazard sensor."""
        if not is_hazard_sensor(entity_id, state_obj):
            return
        ts = time.time() if now_ts is None else float(now_ts)
        st_val = str(state_obj.get("state") or "").strip().lower()
        if st_val == "on":
            await self._maybe_alert_hazard(entity_id, state_obj, ts)
        elif st_val == "off":
            self._active_hazards.pop(entity_id, None)
        await self._check_sensor_health(entity_id, state_obj, self._raw_states(), ts)

    async def tick(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Repeat unacknowledged active hazard alerts at the configured interval."""
        ts = time.time() if now_ts is None else float(now_ts)
        all_states = self._raw_states()
        repeated = 0
        for eid in list(self._active_hazards.keys()):
            st_obj = all_states.get(eid)
            if st_obj is not None:
                st_val = str(st_obj.get("state") or "").strip().lower()
                if st_val == "off":
                    self._active_hazards.pop(eid, None)
                    continue
            else:
                st_obj = {
                    "entity_id": eid,
                    "state": "on",
                    "attributes": {"device_class": self._active_hazards[eid].get("device_class", "")},
                }
            if await self._maybe_alert_hazard(eid, st_obj, ts):
                repeated += 1
        return {"active_hazards": len(self._active_hazards), "repeated": repeated}

    async def acknowledge(self, entity_id: str | None = None, *, actor: str = "owner") -> dict[str, Any]:
        """Acknowledge one or all active hazards to stop repeat alerts."""
        ts = time.time()
        acked: list[str] = []
        targets = [entity_id] if entity_id else list(self._active_hazards.keys())
        for eid in targets:
            if eid and eid in self._active_hazards:
                self._active_hazards[eid]["acknowledged"] = True
                self._active_hazards[eid]["ack_by"] = actor
                self._active_hazards[eid]["ack_ts"] = ts
                acked.append(eid)
        return {"ok": True, "acknowledged": acked}

    async def send_test_alert(self, *, actor: str = "owner") -> dict[str, Any]:
        """Send a non-destructive test alert across all emergency channels."""
        self._last_test_ts = time.time()
        await self._discover_mobile_services()
        channels = await self._dispatch_emergency(
            title="🔔 THỬ CẢNH BÁO KHẨN CẤP (Khói / Gas / CO / Nước)",
            message=f"Đây là thông báo kiểm tra hệ thống cảnh báo nguy hiểm 0-LLM (kích hoạt bởi {actor}). Không có sự cố thật.",
            spoken_text="Đây là thông báo thử nghiệm hệ thống cảnh báo khẩn cấp khói và ga. Không có sự cố thật.",
            tag="hazard_test_alert",
            scenario="hazard_test",
        )
        return {"ok": True, "actor": actor, "channels": channels}

    def get_status(self) -> dict[str, Any]:
        all_states = self._raw_states()
        sensors = [
            {
                "entity_id": eid,
                "name": self._sensor_label(eid, st),
                "device_class": str((st.get("attributes") or {}).get("device_class") or "").lower(),
                "state": st.get("state"),
            }
            for eid, st in sorted(all_states.items())
            if is_hazard_sensor(eid, st)
        ]
        return {
            "monitored_sensors": sensors,
            "active_hazards": list(self._active_hazards.values()),
            "mobile_services": list(self._mobile_services),
            "repeat_interval_sec": self.repeat_interval_sec,
            "slow_repeat_interval_sec": self.slow_repeat_interval_sec,
            "max_repeats": self.max_repeats,
            "last_scan_ts": self._last_scan_ts,
            "last_test_ts": self._last_test_ts,
        }
