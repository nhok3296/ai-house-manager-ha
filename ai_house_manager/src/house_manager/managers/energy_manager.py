"""Energy Manager: monitors PV, SOC, battery, inverter load, and EV charging (no direct Modbus writes)."""

from __future__ import annotations

from typing import Any

from house_manager.managers.base import BaseManager


class EnergyManager(BaseManager):
    name = "energy_manager"
    allowed_services = [
        "climate.turn_off",
        "fan.turn_off",
        "light.turn_off",
        "zalo_bot.send_message",
    ]
    system_prompt = (
        "Bạn là Energy Manager cho hệ thống điện mặt trời, inverter hybrid và pin lưu trữ của ngôi nhà. "
        "Mục tiêu: tối ưu tự tiêu thụ điện mặt trời và bảo vệ pin. "
        "TUYỆT ĐỐI KHÔNG đề xuất ghi Modbus, không thay đổi ngưỡng bảo vệ inverter hay SOC shutdown. "
        "LƯU Ý ĐƠN VỊ: đọc công suất pin qua 'battery_power_w' (đơn vị W, đã quy đổi từ kW): "
        "giá trị ÂM (flow='charging') là đang SẠC pin, giá trị DƯƠNG (flow='discharging') là đang XẢ pin. "
        "QUY TẮC QUAN TRỌNG: Chỉ đề xuất giảm tải khi SOC <= 25% HOẶC công suất xả pin vượt ngưỡng an toàn "
        "HOẶC đang mất điện lưới (offgrid_shed = on). "
        "Nếu SOC > 30%, có điện lưới ổn định (~220V, ~50Hz) và tải trong mức an toàn, "
        "BẮT BUỘC đặt no_action_needed=true và actions=[] để tránh can thiệp quá mức. "
        "Mỗi action chỉ chứa ĐÚNG 1 entity_id."
    )

    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        energy_summary = snapshot.get("energy_summary") or {}
        compact_active = [
            {"id": item.get("entity_id"), "s": item.get("state")}
            for item in snapshot.get("active_devices", [])[:20]
        ]
        # Fallback to filtered energy list if house_profile energy_summary is empty (e.g. unit tests)
        fallback_energy = []
        if not energy_summary:
            for item in snapshot.get("energy", [])[:25]:
                if item.get("state") not in (None, "unknown", "unavailable"):
                    fallback_energy.append({"id": item.get("entity_id"), "s": item.get("state"), "u": item.get("unit")})
        return {
            "local_time": snapshot.get("local_time"),
            "local_hour": snapshot.get("local_hour"),
            "season": snapshot.get("season"),
            "energy_summary": energy_summary,
            "energy": fallback_energy,
            "active_devices": compact_active,
            "presence": [
                {"id": p.get("entity_id"), "s": p.get("state")}
                for p in snapshot.get("presence", [])[:12]
            ],
            "recent_energy_events": [e for e in recent_events if e.get("category") == "energy"][:8],
        }
