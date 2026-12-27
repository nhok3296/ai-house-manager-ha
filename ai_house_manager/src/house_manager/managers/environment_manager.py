"""Environment Manager: monitors temperature, humidity, rain, water heater, and pump."""

from __future__ import annotations

from typing import Any

from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.managers.base import BaseManager


class EnvironmentManager(BaseManager):
    name = "environment_manager"
    allowed_services = [
        "climate.set_hvac_mode",
        "fan.turn_off",
        "zalo_bot.send_message",
    ]
    system_prompt = (
        "Bạn là Environment Manager theo dõi nhiệt độ, độ ẩm, mưa và các thiết bị môi trường trong nhà. "
        "QUY TẮC QUAN TRỌNG: "
        "1) Rèm trong nhà là rèm che nắng/riêng tư, KHÔNG phải rèm che mưa ngoài trời — TUYỆT ĐỐI KHÔNG tự đóng/mở rèm hay bật quạt/điều hòa đang 'off'. "
        "2) Chỉ đổi chế độ 'dry' cho điều hòa ĐANG BẬT ('cool') khi độ ẩm rất cao (>= 80%). "
        "3) Các nhắc cửa mở khi mưa, dự báo mưa, thông báo bình nước nóng/máy bơm đã có tiện ích Quản gia đảm nhiệm — nếu không có bất thường rõ ràng, BẮT BUỘC đặt no_action_needed=true và actions=[]. "
        "4) Để gửi cảnh báo, dùng đúng dịch vụ thông báo trong allowed_services với data={'title': '...', 'message': '...'}. "
        "5) BẮT BUỘC viết 100% tiếng Việt (chữ Quốc ngữ), TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự)."
    )

    async def evaluate(
        self,
        brain: AIBrain,
        snapshot: dict[str, Any],
        recent_events: list[dict[str, Any]],
    ) -> AIPlan:
        ctx_slice = self.slice_context(snapshot, recent_events)
        units = (snapshot.get("climate_details") or {}).get("units") or []
        active_acs = [u for u in units if str(u.get("hvac_mode", "")).lower() in ("cool", "dry", "heat_cool")]
        fans = snapshot.get("fan_details") or []
        active_fans = [f for f in fans if str(f.get("state", "")).lower() == "on"]
        allowed_tools = list(self.allowed_services)
        if not active_acs:
            allowed_tools = [s for s in allowed_tools if not s.startswith("climate.")]
        if not active_fans:
            allowed_tools = [s for s in allowed_tools if not s.startswith("fan.")]
        return await brain.reason(
            manager_name=self.name,
            system_prompt=self.system_prompt,
            context_payload=ctx_slice,
            allowed_tools_desc=allowed_tools,
        )

    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        env_items = snapshot.get("environment", [])
        rain_summary = {
            e.get("entity_id"): e.get("state")
            for e in env_items
            if any(k in str(e.get("entity_id", "")).lower() for k in ("rain", "mua", "weather."))
            and e.get("state") not in ("unavailable", "unknown")
        }
        return {
            "local_time": snapshot.get("local_time"),
            "local_hour": snapshot.get("local_hour"),
            "season": snapshot.get("season"),
            "rain_summary": rain_summary,
            "environment": [
                {"id": e.get("entity_id"), "s": e.get("state"), "u": e.get("unit")}
                for e in env_items[:35]
                if e.get("state") not in ("unavailable", "unknown")
            ],
            "covers": [{"id": c.get("entity_id"), "s": c.get("state")} for c in snapshot.get("devices", {}).get("covers", [])[:10]],
            "climates": [{"id": c.get("entity_id"), "s": c.get("state")} for c in snapshot.get("devices", {}).get("climates", [])[:10]],
            "recent_env_events": [e for e in recent_events if e.get("category") == "environment"][:10],
        }
