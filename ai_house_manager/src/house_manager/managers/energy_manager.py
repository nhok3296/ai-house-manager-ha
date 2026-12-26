"""Energy Manager: monitors PV, SOC, battery, inverter load, and EV charging (no direct Modbus writes)."""

from __future__ import annotations

from typing import Any

from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.managers.base import BaseManager


class EnergyManager(BaseManager):
    name = "energy_manager"
    allowed_services = [
        "climate.turn_off",
        "fan.turn_off",
        "zalo_bot.send_message",
    ]
    system_prompt = (
        "Bạn là Energy Manager cho hệ thống điện mặt trời, inverter hybrid và pin lưu trữ của ngôi nhà. "
        "Mục tiêu: giám sát tự tiêu thụ điện mặt trời và bảo vệ pin. "
        "TUYỆT ĐỐI KHÔNG đề xuất ghi Modbus, không thay đổi ngưỡng bảo vệ inverter hay SOC shutdown. "
        "TUYỆT ĐỐI KHÔNG BAO GIỜ tắt đèn sinh hoạt trong nhà (light.*) — đèn LED tốn rất ít điện và sẽ làm tối nhà khi gia đình đang ăn cơm/sinh hoạt. "
        "LƯU Ý ĐƠN VỊ: đọc công suất pin qua 'battery_power_w' (đơn vị W, đã quy đổi từ kW): "
        "giá trị ÂM (flow='charging') là đang SẠC pin, giá trị DƯƠNG (flow='discharging') là đang XẢ pin. "
        "QUY TẮC CẮT TẢI NGHIÊM NGẶT: Chỉ đề xuất tắt điều hòa/quạt khi ĐANG MẤT ĐIỆN LƯỚI (offgrid_shed = on) "
        "HOẶC pin lưu trữ xuống thấp (SOC <= 25%). "
        "Khi CÓ ĐIỆN LƯỚI ổn định (offgrid_shed khác 'on') và pin còn trên 25%, tải cao do gia đình nấu ăn/bếp từ/bình nước nóng "
        "là sinh hoạt hoàn toàn bình thường → BẮT BUỘC đặt no_action_needed=true và actions=[], KHÔNG tắt bất kỳ thiết bị nào. "
        "BẮT BUỘC viết 100% tiếng Việt (chữ Quốc ngữ), TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự) hay ngoại ngữ khác. "
        "Mỗi action chỉ chứa ĐÚNG 1 entity_id."
    )

    @staticmethod
    def _is_load_shed_allowed(snapshot: dict[str, Any], low_soc_threshold: float = 25.0) -> bool:
        es = snapshot.get("energy_summary") or {}
        if es:
            offgrid_st = str((es.get("offgrid_shed") or {}).get("state", "")).lower()
            if offgrid_st == "on":
                return True
            soc_state = (es.get("battery_soc") or {}).get("state")
            if soc_state not in (None, "unknown", "unavailable", ""):
                try:
                    return float(soc_state) <= low_soc_threshold
                except (TypeError, ValueError):
                    pass

        non_ess_keywords = ("phone", "iphone", "android", "watch", "door", "cua_", "contact", "lock", "vacuum", "robot", "remote")
        for item in snapshot.get("energy", []):
            eid = str(item.get("entity_id", "")).lower()
            state = item.get("state")
            if "offgrid_load_shed" in eid and str(state).lower() == "on":
                return True
            if any(k in eid for k in non_ess_keywords):
                continue
            if ("soc" in eid or eid == "sensor.inverter_battery") and state not in (None, "unknown", "unavailable", ""):
                try:
                    return float(state) <= low_soc_threshold
                except (TypeError, ValueError):
                    pass
        return False

    async def evaluate(
        self,
        brain: AIBrain,
        snapshot: dict[str, Any],
        recent_events: list[dict[str, Any]],
    ) -> AIPlan:
        ctx_slice = self.slice_context(snapshot, recent_events)
        can_shed = self._is_load_shed_allowed(snapshot)
        ctx_slice["load_shedding_allowed"] = can_shed
        if can_shed:
            allowed_tools = list(self.allowed_services)
        else:
            allowed_tools = ["zalo_bot.send_message"]
            ctx_slice["energy_status_note"] = (
                "Đang có điện lưới ổn định và pin trên 25% — KHÔNG được tắt bất kỳ thiết bị nào. "
                "Đặt no_action_needed=true và actions=[]."
            )
        return await brain.reason(
            manager_name=self.name,
            system_prompt=self.system_prompt,
            context_payload=ctx_slice,
            allowed_tools_desc=allowed_tools,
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
