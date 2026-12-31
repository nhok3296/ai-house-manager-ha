"""Zalo Bot notifier with natural Vietnamese household butler tone (no computer jargon)."""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any

from house_manager.ha.rest_client import HARestClient

logger = logging.getLogger(__name__)

# Generic defaults — actual labels are loaded dynamically from house_profile.yaml, settings.yaml & live HA attributes
CAMERA_LABELS: dict[str, str] = {}

FRIENDLY_OVERRIDES: dict[str, str] = {}

# Device Status Monitoring was completely removed in v3.3.0 — permanently block any accidental
# unknown/unavailable/offline/stale monitoring notifications from ever being sent to Zalo!
_FORBIDDEN_DEVICE_MONITORING_SCENARIOS: tuple[str, ...] = (
    "proactive_critical_offline",
    "proactive_device_offline",
    "proactive_integration_offline",
    "proactive_telemetry_stale",
    "incident_unavailable",
    "incident_integration_disconnected",
    "incident_stale_telemetry",
    "incident_unknown",
    "incident_never_had_data",
    "device_monitoring",
)


def _is_forbidden_device_monitoring_dispatch(scenario: str, topic_key: str | None) -> bool:
    sc = str(scenario or "").strip().lower()
    tk = str(topic_key or "").strip().lower()
    return any(sc.startswith(p) or tk.startswith(p) for p in _FORBIDDEN_DEVICE_MONITORING_SCENARIOS)


class ZaloNotifier:
    """Sends polite, natural Vietnamese butler notifications via Home Assistant zalo_bot."""

    def __init__(
        self,
        ha_client: HARestClient,
        enabled: bool = True,
        domain: str = "zalo_bot",
        service: str = "send_message",
        notify_on_action: bool = True,
        notify_on_anomaly: bool = True,
        notify_on_startup: bool = False,
        dedup_sec: float = 15.0,
    ) -> None:
        self._ha = ha_client
        self._context: Any = None
        self._voice: Any = None
        self._tts_mirror_cb: Any = None
        self.enabled = enabled
        self.domain = domain
        self.service = service
        self.notify_on_action = notify_on_action
        self.notify_on_anomaly = notify_on_anomaly
        self.notify_on_startup = notify_on_startup
        self._dedup_sec = dedup_sec
        self._last_sent: dict[str, float] = {}

    def attach_context(self, context_engine: Any) -> None:
        self._context = context_engine

    def attach_voice(self, voice_engine: Any) -> None:
        self._voice = voice_engine

    def attach_tts_mirror(self, callback: Any) -> None:
        self._tts_mirror_cb = callback

    def resolve_device_name(self, entity_id: str | None) -> str:
        """Convert a technical HA entity_id into a natural Vietnamese device name."""
        if not entity_id:
            return "thiết bị trong nhà"
        if self._context is not None:
            hp = getattr(self._context, "_house_profile", None) or {}
            custom_names = (hp.get("house") or {}).get("friendly_names") or {}
            if entity_id in custom_names and custom_names[entity_id]:
                return str(custom_names[entity_id])
        if entity_id in FRIENDLY_OVERRIDES:
            return FRIENDLY_OVERRIDES[entity_id]
        if self._context is not None:
            st = self._context.get_state(entity_id)
            if st:
                fn = (st.get("attributes") or {}).get("friendly_name")
                if fn:
                    return str(fn)
        # Fallback: humanize entity_id nicely without domain dot
        raw = entity_id.split(".", 1)[-1].replace("_", " ").strip()
        return raw.capitalize() if raw else "thiết bị trong nhà"

    @staticmethod
    def _clean_reason(reason: str) -> str:
        text = (reason or "").strip()
        if not text:
            return ""
        # Strip accidental technical prefixes
        if text.startswith("Hợp lệ theo PolicyEngine"):
            return ""
        return text

    async def send(
        self,
        title: str,
        message: str,
        force: bool = False,
        *,
        scenario: str = "generic",
        required_substrings: list[str] | None = None,
        skip_ai_voice: bool = False,
        mirror_tts: bool = True,
        urgent_tts: bool = False,
        now_dt: datetime.datetime | None = None,
        topic_key: str | None = None,
        dedup_sec: float | None = None,
        target_person: str | None = None,
    ) -> bool:
        """Send a natural butler message to Zalo through Home Assistant (with topic_key dedup & optional speaker mirror)."""
        if _is_forbidden_device_monitoring_dispatch(scenario, topic_key):
            logger.warning(
                "Blocked removed Device Monitoring Zalo dispatch: scenario=%s topic_key=%s title=%s",
                scenario,
                topic_key,
                title,
            )
            return False

        if not self.enabled and not force:
            return False

        now = time.time()
        if len(self._last_sent) > 256:
            cutoff = now - max(self._dedup_sec * 4.0, 7200.0)
            self._last_sent = {k: ts for k, ts in self._last_sent.items() if ts >= cutoff}
        eff_dedup = float(dedup_sec) if dedup_sec is not None else self._dedup_sec
        fingerprint = f"topic:{topic_key}" if topic_key else f"{title}|{message}"
        last_ts = self._last_sent.get(fingerprint)
        if not force and last_ts is not None and (now - last_ts) < eff_dedup:
            logger.debug("Skipping duplicate Zalo notification within dedup window (%s).", fingerprint[:60])
            return False

        final_message = message
        if self._voice is not None and not skip_ai_voice:
            try:
                final_message, _ = await self._voice.compose(
                    scenario=scenario,
                    base_message=message,
                    channel="zalo",
                    required_substrings=required_substrings,
                    now_dt=now_dt,
                    target_person=target_person,
                )
            except Exception as exc:
                logger.debug("ButlerVoiceEngine compose skipped (%s): %s", scenario, exc)

        ts_str = (now_dt or datetime.datetime.now()).strftime("%H:%M %d/%m")
        full_msg = f"{final_message.rstrip()}\n🕒 {ts_str}"
        try:
            await self._ha.call_service(
                self.domain,
                self.service,
                {"title": title, "message": full_msg},
            )
            self._last_sent[fingerprint] = now
            logger.info("Sent Zalo notification: %s", title)
        except Exception as exc:
            logger.warning("Failed to send Zalo notification (%s): %s", title, exc)
            return False

        # Mirror to smart speaker when someone is at home (non-blocking error isolation)
        if mirror_tts and self._tts_mirror_cb is not None:
            try:
                await self._tts_mirror_cb(
                    title=title,
                    message=final_message,
                    scenario=scenario,
                    now_dt=now_dt,
                    urgent=urgent_tts,
                )
            except Exception as exc:
                logger.debug("Zalo->TTS speaker mirror skipped (%s): %s", scenario, exc)
        return True

    async def report_action(self, action_rec: dict[str, Any]) -> bool:
        """Report an executed household action in warm, natural Vietnamese butler tone."""
        if not self.enabled or not self.notify_on_action:
            return False
        service = str(action_rec.get("service", "")).lower()
        if service.startswith(f"{self.domain}."):
            return False

        entity_id = action_rec.get("entity_id")
        device_name = self.resolve_device_name(entity_id)
        reason = self._clean_reason(str(action_rec.get("reason") or ""))
        before = action_rec.get("before_state")
        after = action_rec.get("after_state")

        if not action_rec.get("allowed"):
            pol = str(action_rec.get("policy_reason", ""))
            if "cấm tuyệt đối" in pol.lower() or "bảo vệ an toàn" in pol.lower():
                target_desc = device_name if entity_id else "hệ thống an toàn của ngôi nhà"
                return await self.send(
                    title="🛡️ Quản gia đã chặn thao tác không an toàn",
                    message=(
                        f"Dạ em vừa tự động ngăn một yêu cầu không được phép liên quan đến {target_desc} "
                        f"để đảm bảo an toàn cho ngôi nhà ạ."
                    ),
                )
            return False

        if not action_rec.get("executed"):
            return await self.send(
                title="⚠️ Quản gia chưa thực hiện được",
                message=(
                    f"Dạ em định điều chỉnh {device_name} nhưng thiết bị tạm thời chưa phản hồi ạ. "
                    f"Gia đình để ý giúp em nhé."
                ),
            )

        # Avoid duplicate per-device Zalo spam for routines/vision alerts that already send a dedicated summary/photo notice
        mgr = str(action_rec.get("manager") or "").lower()
        if mgr in ("butler_away", "butler_room_away", "butler_camera_occupancy", "butler_robot", "security_vision_deterrent"):
            return False

        # Natural phrasing by action type
        title, sentence = self._format_butler_action(service, device_name, before, after)

        if not action_rec.get("verified"):
            sentence = (
                f"Dạ em vừa gửi lệnh điều chỉnh {device_name}, "
                f"nhưng thiết bị phản hồi hơi chậm nên em chưa xác nhận xong trạng thái mới ạ."
            )

        lines = [sentence]
        if reason:
            lines.append(f"Lý do: {reason}")
        req = [device_name]
        if not action_rec.get("verified"):
            req.append("chưa xác nhận")
        return await self.send(
            title=title,
            message="\n".join(lines),
            scenario=f"action_{service.replace('.', '_')}",
            required_substrings=req,
        )

    @staticmethod
    def _format_butler_action(
        service: str,
        device_name: str,
        before: Any,
        after: Any,
    ) -> tuple[str, str]:
        if service == "light.turn_on":
            return "💡 Quản gia báo cáo", f"Dạ em vừa bật {device_name} rồi ạ."
        if service == "light.turn_off":
            return "💡 Quản gia báo cáo", f"Dạ em vừa tắt {device_name} rồi ạ."
        if service == "fan.turn_on":
            return "🌀 Quản gia báo cáo", f"Dạ em vừa bật {device_name} rồi ạ."
        if service == "fan.turn_off":
            return "🌀 Quản gia báo cáo", f"Dạ em vừa tắt {device_name} rồi ạ."
        if service == "fan.set_percentage":
            if before and after:
                return "🌀 Quản gia điều chỉnh quạt", f"Dạ em vừa chỉnh {device_name} từ {before} sang {after} ạ."
            return "🌀 Quản gia điều chỉnh quạt", f"Dạ em vừa điều chỉnh tốc độ {device_name} sang {after or 'mức phù hợp'} ạ."
        if service == "climate.turn_on":
            return "❄️ Quản gia báo cáo", f"Dạ em vừa bật {device_name} rồi ạ."
        if service == "climate.turn_off":
            return "❄️ Quản gia báo cáo", f"Dạ em vừa tắt {device_name} rồi ạ."
        if service == "climate.set_temperature":
            if before and after:
                return "❄️ Quản gia điều chỉnh điều hòa", f"Dạ em vừa chỉnh {device_name} từ {before} sang {after} ạ."
            return "❄️ Quản gia điều chỉnh điều hòa", f"Dạ em vừa đặt nhiệt độ {device_name} ở mức {after or 'phù hợp'} ạ."
        if service == "climate.set_hvac_mode":
            mode_vi = {"cool": "Làm lạnh", "dry": "Hút ẩm", "fan_only": "Quạt gió", "off": "Tắt"}.get(
                str(after or ""), str(after or "")
            )
            return "❄️ Quản gia điều chỉnh điều hòa", f"Dạ em vừa chuyển {device_name} sang chế độ {mode_vi} ạ."
        if service == "cover.open_cover":
            return "🪟 Quản gia báo cáo", f"Dạ em vừa mở {device_name} rồi ạ."
        if service == "cover.close_cover":
            return "🪟 Quản gia báo cáo", f"Dạ em vừa đóng {device_name} rồi ạ."
        if service == "cover.stop_cover":
            return "🪟 Quản gia báo cáo", f"Dạ em vừa dừng {device_name} rồi ạ."
        if service == "vacuum.start":
            return "🤖 Quản gia báo cáo", f"Dạ em vừa cho {device_name} bắt đầu dọn dẹp rồi ạ."
        if service == "vacuum.return_to_base":
            return "🤖 Quản gia báo cáo", f"Dạ em vừa cho {device_name} quay về dock sạc rồi ạ."
        return "🏠 Quản gia báo cáo", f"Dạ em vừa điều chỉnh {device_name} giúp gia đình rồi ạ."

    async def report_anomaly(self, source: str, severity: str, description: str) -> bool:
        """Translate technical anomalies into calm, helpful Vietnamese butler updates."""
        if not self.enabled or not self.notify_on_anomaly:
            return False

        desc_l = (description or "").lower()
        # Silent on AI token/quota exhaustion or automatic failover to local backup (logged in Web UI only)
        if (
            "dự phòng" in desc_l
            or "backup" in desc_l
            or any(
                k in desc_l
                for k in ("hết token", "hết quota", "quota", "rate_limit", "rate limit", "hết lượt", "429", "402", "cooldown")
            )
        ):
            logger.info("Suppressed Zalo/TTS notification for AI quota/fallback event (%s): %s", source, description)
            return False
        if "mất kết nối ha" in desc_l:
            return await self.send(
                title="⚠️ Quản gia tạm mất kết nối nhà thông minh",
                message=(
                    "Dạ em tạm thời không liên lạc được với bộ điều khiển nhà thông minh, "
                    "em đang tự kết nối lại. Gia đình kiểm tra giúp em mạng nội bộ nếu lát nữa vẫn chưa ổn nhé ạ."
                ),
            )
        if "ai lỗi" in desc_l or "lỗi liên tiếp" in desc_l:
            return await self.send(
                title="⚠️ Quản gia cần gia đình để ý",
                message=(
                    "Dạ bộ xử lý thông minh của em đang gặp chút trục trặc liên tiếp nên em tạm dừng "
                    "tự động điều chỉnh để đảm bảo an toàn, các thiết bị trong nhà vẫn hoạt động bình thường ạ."
                ),
                topic_key="ai_consecutive_failures",
                dedup_sec=1800.0,
            )

        icon = "🚨" if severity in ("high", "critical") else "ℹ️"
        title = f"{icon} Quản gia lưu ý gia đình" if severity in ("high", "critical") else "ℹ️ Quản gia thông báo"
        return await self.send(
            title=title,
            message=f"Dạ em xin báo tình hình trong nhà:\n{description}",
            scenario="anomaly",
        )

    async def send_camera_alert_photo(
        self,
        camera_entity_id: str,
        camera_key: str,
        caption: str,
        existing_photo_path: str | None = None,
        camera_label: str | None = None,
    ) -> bool:
        """Send the exact snapshot analyzed by AI Vision via zalo_bot.send_photo."""
        if not self.enabled:
            return False
        area_name = (camera_label or "").strip() or CAMERA_LABELS.get(camera_key) or camera_key.replace("_", " ").title()
        ts_str = datetime.datetime.now().strftime("%H:%M %d/%m")
        full_caption = f"{caption.rstrip()}\n🕒 {ts_str}"
        photo_path = existing_photo_path or f"/config/www/ai_security_{camera_key}.jpg"
        try:
            if not existing_photo_path:
                await self._ha.call_service(
                    "camera",
                    "snapshot",
                    {"entity_id": camera_entity_id, "filename": photo_path},
                )
                await asyncio.sleep(1.5)
            await self._ha.call_service(
                self.domain,
                "send_photo",
                {"photo": photo_path, "caption": full_caption},
            )
            logger.info("Sent Zalo security photo for %s", camera_entity_id)
            if self._tts_mirror_cb is not None:
                try:
                    await self._tts_mirror_cb(
                        title=f"Cảnh báo an ninh {area_name}",
                        message=caption,
                        scenario="security_intruder",
                        urgent=True,
                    )
                except Exception as exc:
                    logger.debug("Security photo TTS mirror skipped: %s", exc)
            return True
        except Exception as exc:
            logger.warning("send_camera_alert_photo failed (%s), falling back to text: %s", camera_entity_id, exc)
            return await self.send(
                title=f"🚨 Quản gia báo động — {area_name}",
                message=caption,
                scenario="security_intruder",
                urgent_tts=True,
            )
