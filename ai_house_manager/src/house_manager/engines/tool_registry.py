"""Tool Registry: strictly allowlisted, schema-validated read/diagnostic tools for ReasoningEngine."""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from house_manager.engines.home_state_model import HomeStateModel, _safe_float

logger = logging.getLogger(__name__)

_SAFE_EID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


@dataclass(frozen=True)
class ToolSpec:
    """Metadata and argument schema for an allowlisted read/diagnostic tool."""

    name: str
    description: str
    parameters: dict[str, Any]
    read_only: bool = True


class ToolRegistry:
    """Governed tool dispatcher — LLM can ONLY invoke registered read/diagnostic tools, never raw HA APIs."""

    def __init__(self, supervisor: Any) -> None:
        self._sup = supervisor
        self._tools: dict[str, tuple[ToolSpec, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]] = {}
        self._audit: deque[dict[str, Any]] = deque(maxlen=150)
        self._register_builtin_tools()

    def _register_builtin_tools(self) -> None:
        self.register(
            ToolSpec(
                name="get_home_state",
                description="Lấy trạng thái tổng hợp chính xác toàn nhà tính bằng Python (số đếm thiết bị, hiện diện, phòng trống có AC, điện năng, sức khỏe thiết bị).",
                parameters={"type": "object", "properties": {}, "required": []},
            ),
            self._tool_get_home_state,
        )
        self.register(
            ToolSpec(
                name="get_entity_state",
                description="Đọc trạng thái hiện tại và thuộc tính chi tiết của 1 entity_id cụ thể trên Home Assistant.",
                parameters={
                    "type": "object",
                    "properties": {"entity_id": {"type": "string"}},
                    "required": ["entity_id"],
                },
            ),
            self._tool_get_entity_state,
        )
        self.register(
            ToolSpec(
                name="get_energy_analysis",
                description="Phân tích chuyên sâu hệ thống điện mặt trời, pin lưu trữ, tải lớn đang chạy và xu hướng lịch sử SOC/PV/tải trong N giờ gần nhất.",
                parameters={
                    "type": "object",
                    "properties": {"hours_back": {"type": "number", "minimum": 0.25, "maximum": 24}},
                    "required": [],
                },
            ),
            self._tool_get_energy_analysis,
        )
        self.register(
            ToolSpec(
                name="get_entity_history",
                description="Truy vấn lịch sử biến thiên trạng thái từ Home Assistant History API cho tối đa 5 entity_id trong <= 24 giờ.",
                parameters={
                    "type": "object",
                    "properties": {
                        "entity_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
                        "hours_back": {"type": "number", "minimum": 0.25, "maximum": 24},
                    },
                    "required": ["entity_ids"],
                },
            ),
            self._tool_get_entity_history,
        )
        self.register(
            ToolSpec(
                name="search_memory",
                description="Tìm kiếm trong bộ nhớ 5 tầng (sở thích, quyết định nhiều ngày trước, sự cố, thói quen, hội thoại) theo từ khóa và khoảng thời gian.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "layers": {"type": "array", "items": {"type": "string"}},
                        "entity_id": {"type": "string"},
                        "days_back": {"type": "number", "minimum": 0.1, "maximum": 90},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    },
                    "required": [],
                },
            ),
            self._tool_search_memory,
        )
        self.register(
            ToolSpec(
                name="inspect_camera",
                description="Chụp và phân tích hình ảnh hiện tại của 1 camera đã cấu hình trong camera_map (chỉ đọc, không bật còi/đèn).",
                parameters={
                    "type": "object",
                    "properties": {"camera_key": {"type": "string"}},
                    "required": ["camera_key"],
                },
            ),
            self._tool_inspect_camera,
        )
        self.register(
            ToolSpec(
                name="get_situational_context",
                description="Lấy ngữ cảnh tình huống 3 tầng có TTL (chế độ sinh hoạt/ngủ/khách, phòng vừa rời, nguy cơ mưa phơi đồ) và đánh giá chất lượng dữ liệu theo từng miền (chỉ đọc).",
                parameters={"type": "object", "properties": {}, "required": []},
            ),
            self._tool_get_situational_context,
        )

    def register(
        self,
        spec: ToolSpec,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        self._tools[spec.name] = (spec, handler)

    def list_specs(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
                "read_only": spec.read_only,
            }
            for spec, _ in self._tools.values()
        ]

    def get_recent_audit(self, limit: int = 30) -> list[dict[str, Any]]:
        return list(reversed(list(self._audit)))[: max(1, limit)]

    async def execute(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Validate tool name and arguments, execute strictly allowlisted tool, and record audit trace."""
        name = str(tool_name or "").strip()
        call_args = dict(args) if isinstance(args, dict) else {}
        t0 = time.perf_counter()

        entry = self._tools.get(name)
        if entry is None:
            res = {"ok": False, "tool": name, "error": f"Tool '{name}' không được phép hoặc không tồn tại"}
            self._audit.append({"ts": time.time(), "tool": name, "args": call_args, "ok": False, "latency_ms": 0, "error": res["error"]})
            return res

        spec, handler = entry
        for req_key in spec.parameters.get("required") or []:
            if req_key not in call_args or call_args[req_key] in (None, "", []):
                err = f"Thiếu tham số bắt buộc '{req_key}' cho tool '{name}'"
                self._audit.append({"ts": time.time(), "tool": name, "args": call_args, "ok": False, "latency_ms": 0, "error": err})
                return {"ok": False, "tool": name, "error": err}

        try:
            data = await handler(call_args)
            lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
            self._audit.append({"ts": time.time(), "tool": name, "args": call_args, "ok": True, "latency_ms": lat_ms, "error": None})
            return {"ok": True, "tool": name, "latency_ms": lat_ms, "data": data}
        except Exception as exc:
            lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
            err = f"{type(exc).__name__}: {exc}"
            logger.warning("ToolRegistry '%s' failed: %s", name, err)
            self._audit.append({"ts": time.time(), "tool": name, "args": call_args, "ok": False, "latency_ms": lat_ms, "error": err})
            return {"ok": False, "tool": name, "latency_ms": lat_ms, "error": err}

    # --- Built-in governed tool handlers ---
    async def _tool_get_home_state(self, _args: dict[str, Any]) -> dict[str, Any]:
        hs = self._sup.get_home_state()
        return HomeStateModel.to_llm_context(hs)

    async def _tool_get_entity_state(self, args: dict[str, Any]) -> dict[str, Any]:
        eid = str(args.get("entity_id") or "").strip().lower()
        if not _SAFE_EID_RE.match(eid):
            raise ValueError(f"entity_id không hợp lệ: {eid}")
        st = self._sup.context_engine.get_state(eid)
        if st is None:
            return {"exists": False, "entity_id": eid}
        return {
            "exists": True,
            "entity_id": eid,
            "state": st.get("state"),
            "attributes": st.get("attributes") or {},
            "last_changed": st.get("last_changed"),
            "last_updated": st.get("last_updated"),
        }

    async def _tool_get_entity_history(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_eids = args.get("entity_ids") or []
        if not isinstance(raw_eids, list):
            raise ValueError("entity_ids phải là danh sách")
        eids = [str(e).strip().lower() for e in raw_eids[:5] if _SAFE_EID_RE.match(str(e or "").strip().lower())]
        if not eids:
            raise ValueError("Không có entity_id hợp lệ trong entity_ids")
        hours = max(0.25, min(float(args.get("hours_back", 2.0)), 24.0))
        if not hasattr(self._sup.ha_rest, "get_history"):
            return {"hours_back": hours, "series": {}, "note": "HA History API không khả dụng"}
        raw = await self._sup.ha_rest.get_history(eids, hours_back=hours)
        # Downsample each entity series to <= 20 points for compact reasoning context
        compact: dict[str, list[dict[str, Any]]] = {}
        for eid, pts in raw.items():
            if len(pts) <= 20:
                compact[eid] = pts
            else:
                step = max(1, len(pts) // 20)
                sampled = pts[::step]
                if sampled[-1] != pts[-1]:
                    sampled.append(pts[-1])
                compact[eid] = sampled[:21]
        return {"hours_back": hours, "series": compact}

    async def _tool_get_energy_analysis(self, args: dict[str, Any]) -> dict[str, Any]:
        hours = max(0.25, min(float(args.get("hours_back", 2.0)), 24.0))
        hs = self._sup.get_home_state()
        en = hs.get("energy") or {}
        key_map = ((self._sup.config.house_profile.get("house") or {}).get("energy_system") or {}).get("key_entities") or {}
        track_keys = ("battery_soc", "pv_total_power", "load_power", "battery_power")
        eids = [str(key_map[k]).strip() for k in track_keys if key_map.get(k)]
        history_trends: dict[str, Any] = {}
        if eids and hasattr(self._sup.ha_rest, "get_history"):
            try:
                hist = await self._sup.ha_rest.get_history(eids, hours_back=hours)
                for k in track_keys:
                    eid = str(key_map.get(k) or "").strip().lower()
                    pts = hist.get(eid) or []
                    nums = [v for v in (_safe_float(p.get("state")) for p in pts) if v is not None]
                    if len(nums) >= 2:
                        history_trends[k] = {
                            "start": nums[0],
                            "end": nums[-1],
                            "min": min(nums),
                            "max": max(nums),
                            "delta": round(nums[-1] - nums[0], 2),
                            "samples": len(nums),
                        }
            except Exception as exc:
                history_trends["history_error"] = str(exc)

        factors: list[str] = []
        pv_kw = en.get("pv_power_kw")
        load_kw = en.get("load_power_kw")
        pv_peak = float(en.get("pv_peak_w") or 0.0)
        if en.get("battery_flow") == "discharging":
            factors.append(f"Pin đang xả {en.get('battery_power_kw')} kW (SOC hiện tại {en.get('battery_soc_pct')}%)")
        if pv_kw is not None and pv_peak > 0 and (pv_kw * 1000.0) < (pv_peak * 0.2):
            factors.append(f"Sản lượng điện mặt trời PV thấp ({pv_kw} kW so với công suất đỉnh {round(pv_peak / 1000.0, 1)} kW)")
        if load_kw is not None and load_kw >= 3.0:
            factors.append(f"Tải tiêu thụ toàn nhà đang cao ({load_kw} kW)")
        heavy = en.get("heavy_loads_active") or []
        if heavy:
            names = ", ".join(str(h.get("name") or h.get("entity_id")) for h in heavy[:8])
            factors.append(f"Các tải lớn đang chạy ({len(heavy)}): {names}")
        if en.get("offgrid_shed"):
            factors.append("Đang ở chế độ mất điện lưới (off-grid)")
        if "battery_soc" in history_trends and isinstance(history_trends["battery_soc"], dict):
            d_soc = history_trends["battery_soc"]["delta"]
            if d_soc <= -10:
                factors.append(f"Pin giảm {abs(d_soc):.1f}% trong {hours:g} giờ qua ({history_trends['battery_soc']['start']}% → {history_trends['battery_soc']['end']}%)")

        return {
            "energy": en,
            "history_trends": history_trends,
            "contributing_factors": factors,
            "data_freshness": hs.get("data_freshness"),
        }

    async def _tool_search_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        from house_manager.engines.memory_context_adapter import build_memory_context, derive_vn_context_dims

        query = str(args.get("query") or "")
        layers = args.get("layers") if isinstance(args.get("layers"), list) else None
        entity_id = str(args.get("entity_id") or "").strip() or None
        days_back = float(args["days_back"]) if args.get("days_back") is not None else None
        limit = max(1, min(int(args.get("limit", 8)), 20))

        mem = self._sup.memory_engine
        conn = getattr(mem, "_conn", None)
        memory_ctx: dict[str, Any] | None = None
        if conn is not None:
            period_now, day_type_now = derive_vn_context_dims()
            memory_ctx = await build_memory_context(
                conn,
                query=query,
                entity_id=entity_id,
                period=period_now,
                day_type=day_type_now,
                per_tier_limit=limit,
                total_limit=limit,
            )

        if layers is not None or days_back is not None or conn is None:
            hits = await mem.search_memories(
                query,
                layers=layers,
                entity_id=entity_id,
                days_back=days_back,
                limit=limit,
            )
            out: dict[str, Any] = {"count": len(hits), "results": hits}
            if memory_ctx is not None:
                out["memory_context"] = memory_ctx
            return out

        ordered = [
            *memory_ctx["active_owner_assertions"],
            *memory_ctx["verified_habits_and_lessons"],
            *memory_ctx["behavioral_clean_evidence"],
            *memory_ctx["legacy_memories"],
        ][:limit]
        return {
            "count": len(ordered),
            "memory_context": memory_ctx,
            "results": ordered,
        }

    async def _tool_inspect_camera(self, args: dict[str, Any]) -> dict[str, Any]:
        cam_key = str(args.get("camera_key") or "").strip()
        cam_map = (self._sup.config.settings.get("security_vision") or {}).get("camera_map") or {}
        if cam_key not in cam_map:
            raise ValueError(f"Camera '{cam_key}' không nằm trong camera_map")
        async with self._sup._vision_lock:
            out = await self._sup.verify_camera_security(cam_key, trigger_alert=False)
        return {
            "camera_key": cam_key,
            "vision": (out or {}).get("vision") or {},
        }

    async def _tool_get_situational_context(self, _args: dict[str, Any]) -> dict[str, Any]:
        ctx_model = getattr(self._sup, "context_model", None)
        if ctx_model is None:
            return {"available": False}
        sit = ctx_model.build_context()
        return {
            "available": True,
            "summary": ctx_model.to_compact_llm_context(sit),
            "active_assertions": sit["inferred_context"].get("active_assertions") or [],
            "data_quality": sit.get("data_quality") or {},
        }
