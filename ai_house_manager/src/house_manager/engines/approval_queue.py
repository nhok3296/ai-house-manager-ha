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
                    started_at REAL,
                    resolved_at REAL,
                    resolved_by TEXT,
                    resolution_note TEXT,
                    execution_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status_exp ON pending_approvals(status, expires_at);
                """
            )
            async with conn.execute("PRAGMA table_info(pending_approvals)") as cur:
                cols = {row["name"] for row in await cur.fetchall()}
            if "started_at" not in cols:
                await conn.execute("ALTER TABLE pending_approvals ADD COLUMN started_at REAL")
            await conn.commit()

    async def recover_interrupted(self, now_ts: float | None = None) -> int:
        """Recover rows stuck in 'processing' after an unexpected crash or Add-on restart.

        NEVER re-executes commands that may have already been transmitted to Home Assistant;
        transitions orphaned 'processing' rows cleanly to 'failed' with manual verification advice.
        """
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return 0
        now = float(now_ts) if now_ts is not None else time.time()
        note = (
            "Bị gián đoạn khi Add-on khởi động lại lúc đang thực thi (processing) — "
            "không tự chạy lại để tránh gửi lặp lệnh tới Home Assistant; vui lòng kiểm tra thiết bị thủ công."
        )
        async with self._memory._write_lock:
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'failed', resolved_at = ?, resolution_note = ?
                WHERE status = 'processing'
                """,
                (now, note),
            )
            count = max(0, cur.rowcount or 0)
            if count > 0:
                await conn.commit()
                logger.warning(
                    "ApprovalQueue recovered %d interrupted 'processing' item(s) as 'failed' (no auto-retry).",
                    count,
                )
            return count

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
        """Atomically claim `pending -> processing` in SQLite, re-validate Kill Switch/mode/Policy live,
        and guarantee strictly at most ONE concurrent request executes the actions."""
        await self.initialize()
        now = float(now_ts) if now_ts is not None else time.time()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return {"ok": False, "error": "Bộ nhớ SQLite chưa sẵn sàng"}

        # Step 1: Atomic expire + conditional pending -> processing claim under single SQLite write lock
        claimed_item: dict[str, Any] | None = None
        existing_status: str | None = None
        async with self._memory._write_lock:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'expired', resolved_at = ?, resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE id = ? AND status = 'pending' AND expires_at < ?
                """,
                (now, approval_id, now),
            )
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'processing', started_at = ?, resolved_by = ?,
                    resolution_note = 'Đang kiểm tra an toàn và thực thi...'
                WHERE id = ? AND status = 'pending' AND expires_at >= ?
                """,
                (now, resolved_by, approval_id, now),
            )
            won_claim = (cur.rowcount or 0) == 1
            await conn.commit()

            async with conn.execute("SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)) as rcur:
                row = await rcur.fetchone()
            if row is None:
                return {"ok": False, "error": f"Không tìm thấy đề xuất '{approval_id}'"}
            row_dict = self._row_to_dict(dict(row))
            if won_claim:
                claimed_item = row_dict
            else:
                existing_status = str(row_dict.get("status") or "unknown")

        if claimed_item is None:
            if existing_status == "expired":
                return {
                    "ok": False,
                    "status": "expired",
                    "error": "Đề xuất đã hết hạn (TTL), từ chối thực thi để bảo đảm an toàn",
                }
            if existing_status == "processing":
                return {
                    "ok": False,
                    "status": "processing",
                    "error": "Đề xuất đang được xử lý bởi một yêu cầu khác, từ chối chạy trùng lặp",
                }
            return {
                "ok": False,
                "status": existing_status,
                "error": f"Đề xuất đã ở trạng thái '{existing_status}'",
            }

        item = claimed_item
        # Step 2: Mandatory live Kill Switch & OBSERVE mode re-check AFTER winning exclusive claim
        policy = self._gateway._policy
        finish_ts = float(now_ts) if now_ts is not None else time.time()
        if policy.kill_switch_active:
            err = "Kill Switch khẩn cấp đang BẬT — từ chối thực thi đề xuất đã duyệt"
            await self._finalize_from_processing(approval_id, "blocked", resolved_by, err, [], finish_ts)
            updated = await self.get_item(approval_id, now_ts=finish_ts) or item
            return {"ok": False, "status": "blocked", "error": err, "item": updated, "execution": []}

        # Step 3: Execute actions with guaranteed terminal state transition (never stuck in 'processing')
        actions = [
            ProposedAction(
                domain=str(a["domain"]),
                service=str(a["service"]),
                entity_id=a.get("entity_id"),
                data={k: v for k, v in dict(a.get("data") or {}).items() if not str(k).startswith("_")},
                reason=str(a.get("reason") or item["summary"]),
                manager=str(a.get("manager") or "api_gateway"),
                expected_state=a.get("expected_state"),
                command_origin=str(item.get("command_origin") or infer_server_command_origin(a.get("manager", ""))),
            )
            for a in (item.get("actions") or [])
        ]

        ai_meta = item.get("ai_meta") or {}
        exec_res: list[Any] = []
        exec_dicts: list[dict[str, Any]] = []
        try:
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
            if all_blocked:
                note = exec_res[0].policy_reason
            elif any_executed or not exec_res:
                note = "Đã duyệt và thực thi thành công"
            else:
                first_err = next((r.error for r in exec_res if r.error), None)
                note = f"Duyệt nhưng thực thi thất bại{f': {first_err}' if first_err else ''}"
        except Exception as exc:
            logger.exception("Unexpected error executing approved item %s", approval_id)
            final_status = "failed"
            note = f"Lỗi hệ thống khi thực thi sau duyệt: {type(exc).__name__}: {exc}"
            any_executed = False
            all_blocked = False

        finish_ts = float(now_ts) if now_ts is not None else time.time()
        await self._finalize_from_processing(approval_id, final_status, resolved_by, note, exec_dicts, finish_ts)

        updated = await self.get_item(approval_id, now_ts=finish_ts) or item
        if hasattr(self._memory, "log_episode"):
            await self._memory.log_episode(
                "approval_decision",
                f"Người dùng duyệt đề xuất: {item['summary']}",
                outcome=final_status,
                details={"approval_id": approval_id, "execution": exec_dicts},
                importance=0.75,
                ts=finish_ts,
            )
        await self._notify_callbacks(updated)
        return {
            "ok": (final_status == "approved"),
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
        """Atomically transition `pending -> rejected` so concurrent Approve & Reject never race."""
        await self.initialize()
        now = float(now_ts) if now_ts is not None else time.time()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return {"ok": False, "error": "Bộ nhớ SQLite chưa sẵn sàng"}

        note = reason.strip() or "Người dùng từ chối đề xuất"
        won_reject = False
        row_dict: dict[str, Any] | None = None
        async with self._memory._write_lock:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'expired', resolved_at = ?, resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE id = ? AND status = 'pending' AND expires_at < ?
                """,
                (now, approval_id, now),
            )
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'rejected', resolved_at = ?, resolved_by = ?, resolution_note = ?, execution_json = '[]'
                WHERE id = ? AND status = 'pending' AND expires_at >= ?
                """,
                (now, resolved_by, note, approval_id, now),
            )
            won_reject = (cur.rowcount or 0) == 1
            await conn.commit()

            async with conn.execute("SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)) as rcur:
                row = await rcur.fetchone()
            if row is not None:
                row_dict = self._row_to_dict(dict(row))

        if row_dict is None:
            return {"ok": False, "error": f"Không tìm thấy đề xuất '{approval_id}'"}
        if not won_reject:
            cur_st = str(row_dict.get("status") or "unknown")
            return {"ok": False, "status": cur_st, "error": f"Đề xuất đã ở trạng thái '{cur_st}'"}

        if hasattr(self._memory, "log_episode"):
            await self._memory.log_episode(
                "approval_decision",
                f"Người dùng từ chối đề xuất: {row_dict['summary']}",
                outcome="rejected",
                details={"approval_id": approval_id, "reason": note},
                importance=0.8,
                ts=now,
            )
        await self._notify_callbacks(row_dict)
        return {"ok": True, "status": "rejected", "note": note, "item": row_dict}

    async def _finalize_from_processing(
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
                WHERE id = ? AND status = 'processing'
                """,
                (status, ts, resolved_by, note, json.dumps(execution, ensure_ascii=False), approval_id),
            )
            await conn.commit()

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
