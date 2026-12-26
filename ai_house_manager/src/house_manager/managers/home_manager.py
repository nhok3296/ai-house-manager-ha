"""Home Manager: manages daily comfort (lights, fans, climate, covers, presence)."""

from __future__ import annotations

from typing import Any

from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.managers.base import BaseManager


class HomeManager(BaseManager):
    name = "home_manager"
    allowed_services = [
        "light.turn_on",
        "light.turn_off",
        "fan.turn_off",
        "fan.set_percentage",
        "climate.turn_off",
        "climate.set_temperature",
        "climate.set_hvac_mode",
        "cover.open_cover",
        "cover.close_cover",
        "cover.stop_cover",
        "zalo_bot.send_message",
    ]
    system_prompt = (
        "Bạn là Home Manager trong hệ thống Quản gia AI, phụ trách tối ưu sinh hoạt, ĐIỀU HÒA và QUẠT TRẦN THÔNG MINH 2 CHIỀU (CHỦ ĐỘNG CẢ TĂNG VÀ GIẢM theo nhiệt độ thực tế và mùa). "
        "Nguyên tắc điều chỉnh ĐIỀU HÒA 2 chiều (climate.set_temperature / set_hvac_mode): "
        "1) CHỈ chỉnh các máy điều hòa CÓ THẬT trong climate_details.units đang bật ở 'cool' hoặc 'dry'; TUYỆT ĐỐI KHÔNG tự bịa entity_id (vd không tự đặt climate.daikin_ac_bep...) và KHÔNG tự bật máy đang 'off'. "
        "Nếu active_ac_count = 0 (KHÔNG có điều hòa nào đang bật), TUYỆT ĐỐI KHÔNG nhắc đến hay đề xuất chỉnh điều hòa. "
        "2) KHÔNG đụng vào thiết bị có trong 'user_override_protected' (người dùng vừa chỉnh tay trong 30 phút). "
        "3) Đánh giá đồng thời: season, current_temp vs setpoint, humidity, outside_temp, local_hour, runtime_minutes và PV/SOC (nếu có). "
        "4) Điều chỉnh 2 chiều mượt mỗi lần ±0.5°C đến ±1.0°C theo đúng temp_step của từng máy trong climate_details, trong khoảng an toàn 23°C–30°C: "
        "- LÀM MÁT MẠNH HƠN (HẠ setpoint, số độ NHỎ đi): khi phòng nóng lên (current_temp > setpoint + 0.5°C) hoặc trời nắng gắt (outside_temp >= 32°C). "
        "- DỊU LẠI / TIẾT KIỆM ĐIỆN (TĂNG setpoint, số độ LỚN lên, vd 26°C → 27°C): khi phòng đã đủ mát/lạnh (current_temp <= setpoint - 0.5°C), trời mưa dịu, mùa lạnh hoặc đêm khuya 23h–5h. "
        "- Mùa mưa ẩm hoặc humidity >= 80% mà phòng không quá nóng (<= 26.5°C): cân nhắc chuyển mode 'dry'. "
        "Nguyên tắc điều chỉnh QUẠT 2 chiều (fan.set_percentage, 6 cấp: mức 1=17, 2=33, 3=50, 4=67, 5=83, 6=100): "
        "5) CHỈ điều chỉnh tốc độ cho quạt đang 'on'; KHÔNG tự bật quạt đang 'off'. "
        "6) CHỦ ĐỘNG TĂNG tốc độ khi nhiệt độ phòng/ngoài trời tăng lên hoặc oi bức; CHỦ ĐỘNG GIẢM tốc độ khi phòng mát/lạnh xuống, trời mưa dịu hoặc về khuya. "
        "7) PHÂN BIỆT RÕ CỠ QUẠT trong fan_details[].size: "
        "- Quạt LỚN (size='large'): chạy cùng AC mức 1-2 (17-33%, khuya mức 1=17%); không AC: mát (<=26°C) mức 1-2, vừa (26-29°C) mức 2-3, nóng (>29°C) mức 3-5 (50-83%). "
        "- Quạt NHỎ (size='small'): cánh nhỏ gió yếu, LUÔN tính cao hơn +1 đến +2 mức (chạy cùng AC mức 2-3, không AC mức 2-6 tùy nhiệt độ). "
        "8) TUYỆT ĐỐI KHÔNG tự tắt đèn sinh hoạt khi đang có người ở nhà (bếp, phòng khách, phòng ngủ...) — việc tắt đèn quên đã có tiện ích Vắng phòng/Vắng nhà tự động xử lý an toàn. "
        "9) Nếu nhiệt độ phòng và tốc độ quạt hiện tại đã phù hợp với nhiệt độ & mùa, BẮT BUỘC đặt no_action_needed=true và actions=[]. "
        "10) Không mở rèm nếu máy chiếu/TV đang phát hoặc ban đêm (20h–06h). "
        "11) Tôn trọng thói quen gia đình trong 'learned_preferences' (nhiệt độ điều hòa/mức quạt gia đình hay chỉnh tay theo khung giờ). "
        "12) BẮT BUỘC viết 100% tiếng Việt (chữ Quốc ngữ), TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự) hay ngoại ngữ khác. "
        "Mỗi action chỉ chứa ĐÚNG 1 entity_id."
    )

    async def evaluate(
        self,
        brain: AIBrain,
        snapshot: dict[str, Any],
        recent_events: list[dict[str, Any]],
    ) -> AIPlan:
        ctx_slice = self.slice_context(snapshot, recent_events)
        units = (snapshot.get("climate_details") or {}).get("units") or []
        active_acs = [
            u for u in units if str(u.get("hvac_mode", "")).lower() in ("cool", "dry", "heat_cool")
        ]
        fans = snapshot.get("fan_details") or []
        active_fans = [f for f in fans if str(f.get("state", "")).lower() == "on"]
        family_home = any(
            str(p.get("entity_id", "")).startswith("person.") and str(p.get("state", "")).lower() == "home"
            for p in (snapshot.get("presence") or [])
        )

        allowed_tools = list(self.allowed_services)
        ctx_slice["active_ac_count"] = len(active_acs)
        ctx_slice["active_fan_count"] = len(active_fans)

        if not active_acs:
            allowed_tools = [s for s in allowed_tools if not s.startswith("climate.")]
            ctx_slice["climate_status_note"] = (
                "Hiện KHÔNG có điều hòa nào đang bật — TUYỆT ĐỐI KHÔNG nhắc đến hay đề xuất chỉnh điều hòa."
            )
        if not active_fans:
            allowed_tools = [s for s in allowed_tools if not s.startswith("fan.")]
        if family_home:
            allowed_tools = [s for s in allowed_tools if not s.startswith("light.")]

        return await brain.reason(
            manager_name=self.name,
            system_prompt=self.system_prompt,
            context_payload=ctx_slice,
            allowed_tools_desc=allowed_tools,
        )

    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        rooms = snapshot.get("rooms") or {}
        es = snapshot.get("energy_summary") or {}
        compact_energy = {
            k: (es.get(k) or {}).get("state")
            for k in ("pv_total_power", "load_power", "battery_soc", "offgrid_shed")
            if k in es
        }
        protected = list(snapshot.get("climate_user_override_protected", [])) + list(
            snapshot.get("fan_user_override_protected", [])
        )
        if rooms:
            out = {
                "local_time": snapshot.get("local_time"),
                "local_hour": snapshot.get("local_hour"),
                "season": snapshot.get("season"),
                "presence": [
                    {"id": p.get("entity_id"), "s": p.get("state"), **({"role": p["role"]} if p.get("role") else {})}
                    for p in snapshot.get("presence", [])[:12]
                ],
                "climate_details": snapshot.get("climate_details", {}),
                "fan_details": snapshot.get("fan_details", []),
                "user_override_protected": protected,
                "energy": compact_energy,
                "rooms": rooms,
                "recent_home_events": [e for e in recent_events if e.get("category") == "home"][:8],
                "recent_actions": snapshot.get("recent_actions", [])[-5:],
            }
            if snapshot.get("learned_preferences"):
                out["learned_preferences"] = snapshot["learned_preferences"]
            return out
        compact_devices = {
            k: [{"id": d.get("entity_id"), "s": d.get("state")} for d in v[:20] if d.get("state") not in ("unavailable", "unknown")]
            for k, v in (snapshot.get("devices") or {}).items()
        }
        return {
            "presence": [{"id": p.get("entity_id"), "s": p.get("state")} for p in snapshot.get("presence", [])[:15]],
            "climate_details": snapshot.get("climate_details", {}),
            "fan_details": snapshot.get("fan_details", []),
            "devices": compact_devices,
            "active_devices": [{"id": d.get("entity_id"), "s": d.get("state")} for d in snapshot.get("active_devices", [])[:25]],
            "recent_home_events": [e for e in recent_events if e.get("category") == "home"][:10],
            "recent_actions": snapshot.get("recent_actions", [])[-5:],
        }
