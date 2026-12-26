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
        "Bạn là Security Manager theo dõi cảm biến cửa, khóa cửa, báo động và tình trạng máy chủ camera. "
        "TUYỆT ĐỐI KHÔNG mở khóa cửa, KHÔNG tắt hệ thống an ninh hay camera. "
        "QUY TẮC QUAN TRỌNG: "
        "1) MỌI phát hiện người/chuyển động từ camera Frigate đã có bộ AI Vision riêng xác minh bằng hình ảnh thật và gửi ảnh qua Zalo — "
        "TUYỆT ĐỐI KHÔNG tự gửi cảnh báo người lạ qua camera hay tự bật đèn răn đe chỉ dựa vào cảm biến camera/occupancy! "
        "2) Chỉ can thiệp khi có sự cố an ninh ngoài camera rõ ràng (ví dụ: khóa cửa chính bị mở bất thường khi vắng nhà, cửa ngoài bị cạy/mở bất thường ban đêm, hoặc máy chủ camera bị mất kết nối). "
        "3) Kiểm tra trạng thái hiện tại của đèn trong 'lights': nếu đèn ĐÃ 'on' thì TUYỆT ĐỐI KHÔNG gọi light.turn_on nữa. "
        "4) Để gửi cảnh báo lên Zalo, dùng domain='zalo_bot', service='send_message', entity_id=null, data={'title': '...', 'message': '...'}. "
        "5) Nếu không có bất thường rõ ràng ở cửa/khóa/máy chủ camera, BẮT BUỘC đặt no_action_needed=true và actions=[]."
    )

    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        vision_handles_cameras = bool(snapshot.get("security_vision_enabled", False))
        camera_sub_tokens = (
            "_person_occupancy",
            "_all_occupancy",
            "_car_occupancy",
            "_motorcycle_occupancy",
            "_dog_occupancy",
            "_cat_occupancy",
            "_motion",
        )

        def _is_vision_camera_entity(eid: str) -> bool:
            el = eid.lower()
            is_srv = "camera_server" in el and not any(k in el for k in camera_sub_tokens)
            if is_srv:
                return False
            return el.startswith("camera.") or any(k in el for k in camera_sub_tokens)

        sec_items = [
            {"id": s.get("entity_id"), "s": s.get("state")}
            for s in snapshot.get("security", [])
            if s.get("state") not in ("unavailable", "unknown")
            and not (vision_handles_cameras and _is_vision_camera_entity(str(s.get("entity_id") or "")))
        ][:35]
        sec_events = [
            e
            for e in recent_events
            if e.get("category") == "security"
            and not (vision_handles_cameras and _is_vision_camera_entity(str(e.get("entity_id") or "")))
        ][:10]
        return {
            "local_time": snapshot.get("local_time"),
            "local_hour": snapshot.get("local_hour"),
            "security": sec_items,
            "presence": [
                {"id": p.get("entity_id"), "s": p.get("state"), **({"role": p["role"]} if p.get("role") else {})}
                for p in snapshot.get("presence", [])[:15]
            ],
            "lights": [
                {"id": d.get("entity_id"), "s": d.get("state")}
                for d in snapshot.get("devices", {}).get("lights", [])[:20]
            ],
            "recent_security_events": sec_events,
        }
