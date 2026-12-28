"""Planning Engine: multi-step household action plans with SQLite tracking, Policy/Approval gating, and rollback."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)


class PlanningEngine:
    """Creates, tracks, executes (via Autonomy/Policy/Approval gate), and rolls back multi-step plans."""

    def __init__(self, supervisor: Any) -> None:
        self._sup = supervisor

    async def initialize(self) -> None:
        mem = self._sup.memory_engine
        conn = getattr(mem, "_conn", None)
        if conn is None:
            return
        async with mem._write_lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS execution_plans (
                    plan_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    steps_json TEXT NOT NULL,
                    actions_json TEXT NOT NULL,
                    results_json TEXT NOT NULL DEFAULT '[]',
                    approval_id TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_plans_created ON execution_plans(created_at);
                """
            )
            await conn.commit()

    async def _save_plan(self, plan: dict[str, Any]) -> None:
        await self.initialize()
        mem = self._sup.memory_engine
        conn = getattr(mem, "_conn", None)
        if conn is None:
            return
        now = time.time()
        async with mem._write_lock:
            await conn.execute(
                """
                INSERT INTO execution_plans (
                    plan_id, created_at, goal, status, steps_json, actions_json, results_json, approval_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET
                    status=excluded.status,
                    steps_json=excluded.steps_json,
                    actions_json=excluded.actions_json,
                    results_json=excluded.results_json,
                    approval_id=excluded.approval_id,
                    updated_at=excluded.updated_at
                """,
                (
                    plan["plan_id"],
                    float(plan.get("created_at") or now),
                    str(plan.get("goal") or ""),
                    str(plan.get("status") or "created"),
                    json.dumps(plan.get("steps") or [], ensure_ascii=False),
                    json.dumps(plan.get("actions") or [], ensure_ascii=False),
                    json.dumps(plan.get("results") or [], ensure_ascii=False),
                    plan.get("approval_id"),
                    now,
                ),
            )
            await conn.commit()

    async def list_plans(self, limit: int = 20) -> list[dict[str, Any]]:
        await self.initialize()
        mem = self._sup.memory_engine
        conn = getattr(mem, "_conn", None)
        if conn is None:
            return []
        async with conn.execute(
            "SELECT * FROM execution_plans ORDER BY created_at DESC LIMIT ?", (max(1, limit),)
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            for src, dst in (("steps_json", "steps"), ("actions_json", "actions"), ("results_json", "results")):
                try:
                    item[dst] = json.loads(item.get(src) or "[]")
                except (TypeError, ValueError):
                    item[dst] = []
            out.append(item)
        return out

    async def execute_multi_step_plan(
        self,
        *,
        goal: str,
        steps: list[dict[str, Any]],
        actions: list[ProposedAction],
        server_origin: str = "ai_proactive",
        reason: str = "",
        ai_meta: dict[str, Any] | None = None,
        home_state: dict[str, Any] | None = None,
        trace_id: str | None = None,
        record_trace: bool = True,
    ) -> dict[str, Any]:
        """Persist a multi-step plan and dispatch its actions strictly through Autonomy Matrix / PolicyEngine / ApprovalQueue."""
        plan_id = f"plan_{uuid.uuid4().hex[:10]}"
        eff_trace_id = trace_id or f"trc_{uuid.uuid4().hex[:12]}"
        now = time.time()
        actions_ser = [
            {
                "domain": a.domain,
                "service": a.full_service,
                "entity_id": a.entity_id,
                "data": dict(a.data or {}),
                "reason": a.reason,
                "manager": a.manager,
            }
            for a in actions
        ]

        plan_doc: dict[str, Any] = {
            "plan_id": plan_id,
            "trace_id": eff_trace_id,
            "created_at": now,
            "goal": goal,
            "status": "executing",
            "steps": steps,
            "actions": actions_ser,
            "results": [],
            "approval_id": None,
        }
        await self._save_plan(plan_doc)

        if not actions:
            plan_doc["status"] = "advisory_only"
            await self._save_plan(plan_doc)
            if record_trace and hasattr(self._sup, "cognitive_orchestrator"):
                await self._sup.cognitive_orchestrator.record_planning_trace(
                    trace_id=eff_trace_id,
                    goal=goal,
                    status="advisory_only",
                    home_state=home_state,
                    exec_results=[],
                )
            return plan_doc

        dispatch_out = await self._sup.dispatch_governed_actions(
            actions,
            server_origin=server_origin,
            summary=goal,
            reason=reason or goal,
            plan_id=plan_id,
            trace_id=eff_trace_id,
            ai_meta=ai_meta,
            home_state=home_state,
        )
        exec_res = dispatch_out["exec_results"]
        pending = dispatch_out["pending_approval"]
        exec_dicts = [r.to_dict() for r in exec_res]

        if pending is not None and not exec_res:
            status = "pending_approval"
        elif pending is not None and exec_res:
            status = "partial_pending_approval"
        elif exec_res and all(r.allowed and r.executed for r in exec_res):
            status = "completed"
        elif exec_res and any(r.allowed and r.executed for r in exec_res):
            status = "partial_completed"
        else:
            status = "blocked"

        plan_doc["status"] = status
        plan_doc["results"] = exec_dicts
        plan_doc["approval_id"] = pending["id"] if pending else None
        plan_doc["pending_approval"] = pending
        await self._save_plan(plan_doc)

        if record_trace and hasattr(self._sup, "cognitive_orchestrator"):
            await self._sup.cognitive_orchestrator.record_planning_trace(
                trace_id=eff_trace_id,
                goal=goal,
                status=status,
                home_state=home_state,
                exec_results=exec_res,
            )

        if hasattr(self._sup.memory_engine, "log_episode"):
            await self._sup.memory_engine.log_episode(
                "execution_plan",
                f"Kế hoạch '{goal}' ({len(actions)} lệnh) → {status}",
                outcome=status,
                details={"plan_id": plan_id, "approval_id": plan_doc["approval_id"], "trace_id": eff_trace_id},
                importance=0.7,
            )
        return plan_doc

    async def build_and_run_energy_optimization_plan(
        self,
        *,
        goal: str = "Tối ưu điện năng ngày mưa / pin yếu",
        home_state: dict[str, Any] | None = None,
        execute: bool = True,
        trace_id: str | None = None,
        record_trace: bool = True,
    ) -> dict[str, Any]:
        """Build a transparent 6-step rainy-day/low-SOC energy plan respecting occupant comfort and safety invariants."""
        hs = home_state if home_state is not None else self._sup.get_home_state()
        en = hs.get("energy") or {}
        anom = hs.get("anomalies") or {}
        climates_on = ((hs.get("device_counts") or {}).get("climates") or {}).get("on_entities") or []
        rooms = hs.get("rooms") or {}

        steps: list[dict[str, Any]] = [
            {
                "step": 1,
                "name": "Thu thập PV, SOC pin & tải tiêu thụ",
                "status": "done",
                "summary": (
                    f"PV={en.get('pv_power_kw')} kW, Tải={en.get('load_power_kw')} kW, "
                    f"Pin={en.get('battery_soc_pct')}% ({en.get('battery_flow')})"
                ),
            },
            {
                "step": 2,
                "name": "Kiểm tra điều hòa ở phòng trống",
                "status": "done",
                "summary": f"Phát hiện {len(anom.get('ac_in_empty_rooms') or [])} điều hòa đang bật ở phòng trống",
            },
            {
                "step": 3,
                "name": "Đánh giá tải đang phục vụ sinh hoạt (tránh tắt điều hòa ngay khi có người)",
                "status": "done",
                "summary": f"Tổng {len(climates_on)} điều hòa đang hoạt động; các phòng có người/chưa xác nhận trống sẽ không bị tắt đột ngột",
            },
        ]

        from house_manager.engines.memory_context_adapter import (
            build_memory_context,
            derive_vn_context_dims,
            summarize_memory_context_provenance,
        )

        raw_mem_ctx = hs.get("memory_context") if isinstance(hs, dict) else None
        if raw_mem_ctx is None:
            try:
                mem_eng = getattr(self._sup, "memory_engine", None)
                mem_conn = getattr(mem_eng, "_conn", None)
                if mem_conn is not None:
                    per_now, dt_now = derive_vn_context_dims()
                    raw_mem_ctx = await build_memory_context(
                        mem_conn,
                        domain="climate",
                        period=per_now,
                        day_type=dt_now,
                    )
            except Exception:
                raw_mem_ctx = None
        try:
            prov_view = summarize_memory_context_provenance(raw_mem_ctx)
        except Exception:
            prov_view = summarize_memory_context_provenance(None)

        protected_ac_entities = set(prov_view.get("protected_entities") or []) | set(
            prov_view.get("conflicted_entities") or []
        )
        steps.append(
            {
                "step": 3.2,
                "name": "Kiểm tra provenance bộ nhớ & xung đột chủ nhà",
                "status": "done",
                "summary": (
                    f"assertions={len(prov_view['active_owner_assertions'])}, "
                    f"verified={len(prov_view['verified_habits_and_lessons'])}, "
                    f"behavioral={len(prov_view['behavioral_clean_evidence'])}, "
                    f"stale={len(prov_view['stale_memories'])}, "
                    f"open_conflicts={len(prov_view['open_conflicts'])}"
                ),
                "memory_provenance": prov_view,
            }
        )

        actions: list[ProposedAction] = []
        empty_ac_ids = {a["entity_id"] for a in (anom.get("ac_in_empty_rooms") or [])}

        # 1. Turn off ACs confirmed in empty rooms
        for ac in anom.get("ac_in_empty_rooms") or []:
            actions.append(
                ProposedAction(
                    domain="climate",
                    service="turn_off",
                    entity_id=ac["entity_id"],
                    reason=f"Tắt điều hòa phòng trống ({ac.get('room')}) để tiết kiệm pin",
                    manager="ai_proactive",
                    expected_state="off",
                )
            )

        # 2. For ACs running in occupied/unknown rooms during low SOC/low PV:
        #    NEVER blindly turn off AC on people, NEVER shed when telemetry is stale/disconnected,
        #    and NEVER panic-shed when battery is already charging from rising PV!
        fresh = hs.get("data_freshness") or {}
        pred = en.get("prediction") or {}
        telemetry_trustworthy = (
            fresh.get("ha_connected") is not False
            and not fresh.get("is_stale_snapshot", False)
            and bool(pred.get("soc_fresh", True))
        )
        is_charging_from_pv = en.get("battery_flow") == "charging"
        soc = en.get("battery_soc_pct")
        if not telemetry_trustworthy:
            steps.append(
                {
                    "step": 3.5,
                    "name": "Kiểm tra độ tươi dữ liệu cảm biến",
                    "status": "skipped_unsafe",
                    "summary": "Dữ liệu SOC/HA chưa đủ tin cậy hoặc đang stale — không tự động cắt/điều chỉnh tải điều hòa.",
                }
            )
            actions = []
        elif is_charging_from_pv:
            steps.append(
                {
                    "step": 3.5,
                    "name": "Đánh giá xu hướng PV đang sạc bù pin",
                    "status": "done",
                    "summary": (
                        f"Pin đang được sạc từ điện mặt trời (PV={en.get('pv_power_kw')} kW, "
                        f"dòng pin={en.get('battery_power_kw')} kW) — giữ ổn định điều hòa phòng có người."
                    ),
                }
            )
        elif soc is not None and soc <= 45.0:
            for ac in climates_on:
                eid = ac["entity_id"]
                if eid in empty_ac_ids or eid in protected_ac_entities:
                    continue
                sp = ac.get("setpoint")
                rm_info = rooms.get(ac.get("room_id") or "") or {}
                if ac.get("hvac_mode") == "cool" and sp is not None and float(sp) <= 27.0:
                    target_t = min(28.0, float(sp) + 1.0)
                    actions.append(
                        ProposedAction(
                            domain="climate",
                            service="set_temperature",
                            entity_id=eid,
                            data={"temperature": target_t, "_sensitive_confirm": True},
                            reason=(
                                f"Đề xuất tăng nhẹ {ac.get('name')} từ {sp:g}°C lên {target_t:g}°C "
                                f"(pin {soc:g}%, phòng {rm_info.get('occupancy_status', 'unknown')}) — giữ thoải mái sinh hoạt"
                            ),
                            manager="ai_proactive",
                        )
                    )

        steps.append(
            {
                "step": 4,
                "name": "Tổng hợp phương án điều chỉnh an toàn (0 lệnh Modbus/Inverter)",
                "status": "done",
                "summary": f"Đề xuất {len(actions)} hành động tiết kiệm điện hợp lệ",
            }
        )

        if not execute:
            return {"plan_id": None, "goal": goal, "status": "preview", "steps": steps, "actions": actions}

        return await self.execute_multi_step_plan(
            goal=goal,
            steps=steps,
            actions=actions,
            server_origin="ai_proactive",
            reason=goal,
            home_state=hs,
            trace_id=trace_id,
            record_trace=record_trace,
        )

    async def rollback_plan(self, plan_id: str) -> dict[str, Any]:
        """Roll back all executed actions associated with `plan_id` via SingleAutonomyGate."""
        res = await self._sup.autonomy_gate.execute_rollback(plan_id=plan_id, mode=self._sup.current_mode)
        res_list = res if isinstance(res, list) else ([res] if res is not None else [])
        return {
            "plan_id": plan_id,
            "rolled_back_count": sum(1 for r in res_list if r.allowed and r.executed),
            "results": [r.to_dict() for r in res_list],
        }
