"""Environment Manager: monitors temperature, humidity, rain, water heater, and pump."""

from __future__ import annotations

from typing import Any

from house_manager.managers.base import BaseManager


class EnvironmentManager(BaseManager):
    name = "environment_manager"
    allowed_services = [
        "cover.close_cover",
        "cover.open_cover",
        "fan.turn_on",
        "fan.turn_off",
        "climate.set_hvac_mode",
        "zalo_bot.send_message",
    ]
    system_prompt = (
        "Bạn là Environment Manager theo dõi nhiệt độ, độ ẩm, mưa và các thiết bị môi trường trong nhà. "
        "QUY TẮC QUAN TRỌNG: "
        "1) Rèm trong nhà là rèm che nắng/riêng tư, KHÔNG phải rèm che mưa ngoài trời — TUYỆT ĐỐI KHÔNG gọi cover.close_cover chỉ vì trời mưa. Lịch đóng/mở rèm đã có tiện ích Quản gia đảm nhiệm; nếu không có bất thường cần xử lý, BẮT BUỘC đặt no_action_needed=true và actions=[]. "
        "2) Để gửi cảnh báo, dùng đúng dịch vụ thông báo trong allowed_services với data={'title': '...', 'message': '...'}. "
        "3) Chỉ dùng đúng dịch vụ trong allowed_services (không tự bịa tên script). "
        "4) Không tắt các automation an toàn của bình nước nóng hay máy bơm."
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
