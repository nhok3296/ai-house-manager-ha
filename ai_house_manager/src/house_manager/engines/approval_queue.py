"""Approval Queue: SQLite-backed pending approvals with TTL expiration and mandatory live PolicyEngine re-validation."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

from house_manager.engines.policy_engine import ProposedAction, infer_server_command_origin

logger = logging.getLogger(__name__)


class ApprovalQueue:
    """Manages pending action/plan approvals with strict TTL and mandatory live PolicyEngine re-validation."""

    def __init__(
        self,
        memory_engine: Any,
        action_gateway: Any,
        context_engine: Any,
        notifier: Any | None = None,
    ) -> None:
        self._memory = memory_engine
        self._gateway = action_gateway
        self._context = context_engine
        self._notifier = notifier
        self._on_resolution_callbacks: list[Callable[[dict[str, Any]], Awaitable[None]]] = []

    def on_resolution(self, cb: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self._on_resolution_callbacks.append(cb)

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_approvals (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    command_origin TEXT NOT NULL,
                    risk_tier TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    actions_json TEXT NOT NULL,
                    plan_id TEXT,
                    ai_meta_json TEXT,
                    resolved_at REAL,
                    resolved_by TEXT,
                    resolution_note TEXT,
                    execution_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status_exp ON pending_approvals(status, expires_at);
                """
            )
            await conn.commit()

    async def expire_stale(self, now_ts: float | None = None) -> int:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return 0
        now = float(now_ts) if now_ts is not None else time.time()
        async with self._memory._write_lock:
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'expired', resolved_at = ?, resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE status = 'pending' AND expires_at < ?
                """,
                (now, now),
            )
            count = max(0, cur.rowcount or 0)
            if count > 0:
                await conn.commit()
            return count

    async def enqueue(
        self,
        actions: list[ProposedAction],
        *,
        command_origin: str,
        risk_tier: str,
        summary: str,
        reason: str = "",
        plan_id: str | None = None,
        ttl_sec: float | None = None,
        ai_meta: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Queue actions for user confirmation with strict TTL (30m single / 60m multi-step plan)."""
        await self.initialize()
        now = float(now_ts) if now_ts is not None else time.time()
        eff_ttl = float(ttl_sec) if ttl_sec is not None else (3600.0 if (plan_id or len(actions) > 1) else 1800.0)
        item_id = f"apr_{uuid.uuid4().hex[:10]}"
        actions_ser = [
            {
                "domain": a.domain,
                "service": a.service,
                "entity_id": a.entity_id,
                "data": dict(a.data or {}),
                "reason": a.reason,
                "manager": a.manager,
                "expected_state": a.expected_state,
                "command_origin": command_origin,
            }
            for a in actions
        ]

        conn = getattr(self._memory, "_conn", None)
        if conn is not None:
            async with self._memory._write_lock:
                await conn.execute(
                    """
                    INSERT INTO pending_approvals (
                        id, created_at, expires_at, status, command_origin, risk_tier,
                        summary, reason, actions_json, plan_id, ai_meta_json
                    ) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        now,
                        now + eff_ttl,
                        command_origin,
                        risk_tier,
                        summary,
                        reason,
                        json.dumps(actions_ser, ensure_ascii=False),
                        plan_id,
                        json.dumps(ai_meta or {}, ensure_ascii=False),
                    ),
                )
                await conn.commit()

        item = {
            "id": item_id,
            "created_at": now,
            "expires_at": now + eff_ttl,
            "ttl_sec": int(eff_ttl),
            "status": "pending",
            "command_origin": command_origin,
            "risk_tier": risk_tier,
            "summary": summary,
            "reason": reason,
            "actions": actions_ser,
            "plan_id": plan_id,
        }

        if self._notifier is not None and getattr(self._notifier, "enabled", False):
            try:
                await self._notifier.send(
                    title="🟡 Quản gia có đề xuất chờ duyệt",
                    message=(
                        f"{summary}\n"
                        f"• Mức rủi ro: {risk_tier} | Hiệu lực: {int(eff_ttl // 60)} phút.\n"
                        f"Mở giao diện Quản gia AI để bấm Duyệt hoặc Từ chối ạ."
                    ),
                    scenario="approval_pending",
                )
            except Exception as exc:
                logger.debug("Could not send Zalo reminder for approval %s: %s", item_id, exc)

        return item

    async def get_item(self, approval_id: str, *, now_ts: float | None = None) -> dict[str, Any] | None:
        await self.initialize()
        await self.expire_stale(now_ts=now_ts)
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return None
        async with conn.execute("SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_dict(dict(row))

    async def list_items(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        await self.initialize()
        await self.expire_stale(now_ts=now_ts)
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return []
        if status:
            sql = "SELECT * FROM pending_approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?"
            params: tuple[Any, ...] = (status, max(1, limit))
        else:
            sql = "SELECT * FROM pending_approvals ORDER BY created_at DESC LIMIT ?"
            params = (max(1, limit),)
        async with conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(dict(r)) for r in rows]

    async def approve(
        self,
        approval_id: str,
        *,
        mode: str,
        resolved_by: str = "user",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Approve a pending item — MANDATORILY re-validates TTL, Kill Switch & PolicyEngine on LIVE state!"""
        now = float(now_ts) if now_ts is not None else time.time()
        item = await self.get_item(approval_id, now_ts=now)
        if item is None:
            return {"ok": False, "error": f"Không tìm thấy đề xuất '{approval_id}'"}
        if item["status"] == "expired" or now > float(item["expires_at"]):
            await self._update_status(approval_id, "expired", resolved_by, "Đề xuất đã quá hạn (TTL)", [], now)
            return {"ok": False, "status": "expired", "error": "Đề xuất đã hết hạn (TTL), từ chối thực thi để bảo đảm an toàn"}
        if item["status"] != "pending":
            return {"ok": False, "status": item["status"], "error": f"Đề xuất đã ở trạng thái '{item['status']}'"}

        # Mandatory Kill Switch & PolicyEngine live re-validation BEFORE execution!
        policy = self._gateway._policy
        if policy.kill_switch_active:
            err = "Kill Switch khẩn cấp đang BẬT — từ chối thực thi đề xuất đã duyệt"
            await self._update_status(approval_id, "blocked", resolved_by, err, [], now)
            return {"ok": False, "status": "blocked", "error": err, "execution": []}

        actions = [
            ProposedAction(
                domain=str(a["domain"]),
                service=str(a["service"]),
                entity_id=a.get("entity_id"),
                data=dict(a.get("data") or {}),
                reason=str(a.get("reason") or item["summary"]),
                manager=str(a.get("manager") or "api_gateway"),
                expected_state=a.get("expected_state"),
                command_origin=str(item.get("command_origin") or infer_server_command_origin(a.get("manager", ""))),
            )
            for a in (item.get("actions") or [])
        ]

        ai_meta = item.get("ai_meta") or {}
        if len(actions) > 5:
            exec_res = await self._gateway.execute_plan_paced(
                actions,
                mode=mode,
                batch_size=5,
                ai_meta=ai_meta,
                is_user_approved=True,
                plan_id=item.get("plan_id"),
            )
        else:
            exec_res = await self._gateway.execute_plan(
                actions,
                mode=mode,
                ai_meta=ai_meta,
                is_user_approved=True,
                plan_id=item.get("plan_id"),
            )
        exec_dicts = [r.to_dict() for r in exec_res]
        any_executed = any(r.allowed and r.executed for r in exec_res)
        all_blocked = bool(exec_res) and all(not r.allowed for r in exec_res)
        final_status = "blocked" if all_blocked else ("approved" if any_executed or not exec_res else "failed")
        note = (
            exec_res[0].policy_reason
            if all_blocked
            else ("Đã duyệt và thực thi thành công" if any_executed else "Duyệt nhưng thực thi thất bại")
        )
        await self._update_status(approval_id, final_status, resolved_by, note, exec_dicts, now)

        updated = await self.get_item(approval_id, now_ts=now) or item
        if hasattr(self._memory, "log_episode"):
            await self._memory.log_episode(
                "approval_decision",
                f"Người dùng duyệt đề xuất: {item['summary']}",
                outcome=final_status,
                details={"approval_id": approval_id, "execution": exec_dicts},
                importance=0.75,
                ts=now,
            )
        await self._notify_callbacks(updated)
        return {
            "ok": not all_blocked and any_executed,
            "status": final_status,
            "note": note,
            "item": updated,
            "execution": exec_dicts,
        }

    async def reject(
        self,
        approval_id: str,
        *,
        reason: str = "",
        resolved_by: str = "user",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        now = float(now_ts) if now_ts is not None else time.time()
        item = await self.get_item(approval_id, now_ts=now)
        if item is None:
            return {"ok": False, "error": f"Không tìm thấy đề xuất '{approval_id}'"}
        if item["status"] != "pending":
            return {"ok": False, "status": item["status"], "error": f"Đề xuất đã ở trạng thái '{item['status']}'"}

        note = reason.strip() or "Người dùng từ chối đề xuất"
        await self._update_status(approval_id, "rejected", resolved_by, note, [], now)
        updated = await self.get_item(approval_id, now_ts=now) or item
        if hasattr(self._memory, "log_episode"):
            await self._memory.log_episode(
                "approval_decision",
                f"Người dùng từ chối đề xuất: {item['summary']}",
                outcome="rejected",
                details={"approval_id": approval_id, "reason": note},
                importance=0.8,
                ts=now,
            )
        await self._notify_callbacks(updated)
        return {"ok": True, "status": "rejected", "note": note, "item": updated}

    async def _update_status(
        self,
        approval_id: str,
        status: str,
        resolved_by: str,
        note: str,
        execution: list[dict[str, Any]],
        ts: float,
    ) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?, resolved_at = ?, resolved_by = ?, resolution_note = ?, execution_json = ?
                WHERE id = ?
                """,
                (status, ts, resolved_by, note, json.dumps(execution, ensure_ascii=False), approval_id),
            )
            await conn.commit()

    async def _notify_callbacks(self, item: dict[str, Any]) -> None:
        for cb in self._on_resolution_callbacks:
            try:
                await cb(item)
            except Exception as exc:
                logger.debug("ApprovalQueue resolution callback error: %s", exc)

    @staticmethod
    def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst, default in (
            ("actions_json", "actions", []),
            ("ai_meta_json", "ai_meta", {}),
            ("execution_json", "execution", []),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        return row
