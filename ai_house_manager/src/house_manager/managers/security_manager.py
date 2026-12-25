"""Security Manager: analyzes Frigate cameras, doors, and presence alerts."""

from __future__ import annotations

from typing import Any

from house_manager.managers.base import BaseManager


class SecurityManager(BaseManager):
    name = "security_manager"
    allowed_services = [
        "light.turn_on",
        "light.turn_off",
        "zalo_bot.send_message",
        "tts.speak",
    ]
    system_prompt = (
        "Bạn là Security Manager theo dõi camera Frigate, cảm biến cửa và hiện diện. "
        "TUYỆT ĐỐI KHÔNG mở khóa cửa, KHÔNG tắt hệ thống an ninh hay camera. "
        "QUY TẮC QUAN TRỌNG: "
        "1) Kiểm tra trạng thái hiện tại của đèn trong 'lights': nếu đèn ĐÃ 'on' thì TUYỆT ĐỐI KHÔNG gọi light.turn_on nữa! "
        "2) Chỉ bật đèn răn đe (light.turn_on) vào BAN ĐÊM (local_hour >= 18 hoặc local_hour < 6) khi phát hiện người lạ / xâm nhập thực sự VÀ đèn đó đang 'off' (hệ thống sẽ tự tắt lại sau 5 phút). KHÔNG bật đèn răn đe vào ban ngày! "
        "3) Để gửi cảnh báo lên Zalo, dùng domain='zalo_bot', service='send_message', entity_id=null, data={'title': '...', 'message': '...'}. "
        "4) Nếu không có bất thường rõ ràng (ví dụ thành viên trong nhà đi lại bình thường, camera bình thường, cửa đều đóng), BẮT BUỘC đặt no_action_needed=true và actions=[]."
    )

    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "local_time": snapshot.get("local_time"),
            "local_hour": snapshot.get("local_hour"),
            "security": [
                {"id": s.get("entity_id"), "s": s.get("state")}
                for s in snapshot.get("security", [])[:35]
                if s.get("state") not in ("unavailable", "unknown")
            ],
            "presence": [
                {"id": p.get("entity_id"), "s": p.get("state"), **({"role": p["role"]} if p.get("role") else {})}
                for p in snapshot.get("presence", [])[:15]
            ],
            "lights": [
                {"id": d.get("entity_id"), "s": d.get("state")}
                for d in snapshot.get("devices", {}).get("lights", [])[:20]
            ],
            "recent_security_events": [e for e in recent_events if e.get("category") == "security"][:10],
        }
