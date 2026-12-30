"""Approval Queue: SQLite-backed pending approvals with immutable SHA-256 payload,
safe nullable migration, TTL expiration, and mandatory SingleAutonomyGate re-validation.

Phase 1.2 architectural guarantees (V3.1.2):
1. ApprovalQueue NEVER calls ActionGateway directly; approved executions MUST return to
   SingleAutonomyGate.execute_approved(claimed_record, mode=..., resolved_by=...).
2. Every enqueue() persists an immutable canonical `approved_payload_json` + SHA-256 `payload_hash`
   + `context_digest_json`. Tampering with payload or hash mismatch blocks execution (0 HA calls).
3. Safe nullable SQLite migration handles v3.5.0 databases with live rows: legacy active
   `pending`/`processing` rows lacking payload/hash are immediately expired/failed with
   `resolution_code='legacy_missing_hash'`; NEVER forges synthetic hashes.
4. `recover_interrupted()` in Phase 1.2 operates STRICTLY on `pending_approvals` ONLY
   (idempotent, `status='failed'`, `resolution_code='interrupted_unknown'`, 0 auto-retries,
   0 references to Phase 1.3 tables).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)


def build_canonical_approval_payload(
    actions_ser: list[dict[str, Any]],
    *,
    command_origin: str,
    risk_tier: str,
    summary: str,
    plan_id: str | None = None,
) -> tuple[str, str]:
    """Build canonical deterministic JSON payload and its SHA-256 hex digest."""
    payload_obj = {
        "version": 1,
        "command_origin": command_origin,
        "risk_tier": risk_tier,
        "summary": summary,
        "plan_id": plan_id,
        "actions": actions_ser,
    }
    raw = json.dumps(payload_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return raw, digest


class ApprovalQueue:
    """Manages pending action/plan approvals with strict TTL, immutable SHA-256 payload,
    and mandatory return through SingleAutonomyGate."""

    def __init__(
        self,
        memory_engine: Any,
        action_gateway: Any,
        context_engine: Any,
        notifier: Any | None = None,
        autonomy_gate: Any | None = None,
    ) -> None:
        self._memory = memory_engine
        self._gateway = action_gateway
        self._context = context_engine
        self._notifier = notifier
        self._autonomy_gate = autonomy_gate
        self._on_resolution_callbacks: list[Callable[[dict[str, Any]], Awaitable[None]]] = []

    def attach_autonomy_gate(self, gate: Any) -> None:
        self._autonomy_gate = gate

    def _resolve_autonomy_gate(self) -> Any | None:
        if self._autonomy_gate is not None:
            return self._autonomy_gate
        return getattr(self._gateway, "_bound_gate", None)

    def on_resolution(self, cb: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self._on_resolution_callbacks.append(cb)

    async def initialize(self) -> None:
        """Create/migrate `pending_approvals` safely (nullable columns) and invalidate legacy hashless rows."""
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        now = time.time()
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
                    execution_json TEXT,
                    approved_payload_json TEXT,
                    payload_hash TEXT,
                    approval_record_json TEXT,
                    context_digest_json TEXT,
                    resolution_code TEXT,
                    trace_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status_exp ON pending_approvals(status, expires_at);
                """
            )
            async with conn.execute("PRAGMA table_info(pending_approvals)") as cur:
                cols = {row["name"] for row in await cur.fetchall()}

            # Safe nullable ALTER TABLE migrations for v3.5.0 databases containing live rows
            for col_name, col_type in (
                ("started_at", "REAL"),
                ("approved_payload_json", "TEXT"),
                ("payload_hash", "TEXT"),
                ("approval_record_json", "TEXT"),
                ("context_digest_json", "TEXT"),
                ("resolution_code", "TEXT"),
                ("trace_id", "TEXT"),
            ):
                if col_name not in cols:
                    await conn.execute(f"ALTER TABLE pending_approvals ADD COLUMN {col_name} {col_type}")

            # Immediately invalidate legacy active rows missing payload/hash — NEVER forge synthetic hashes!
            legacy_pending_note = (
                "Đề xuất cũ từ phiên bản trước thiếu approved_payload_json/payload_hash hợp lệ — "
                "tự động hết hiệu lực để bảo đảm bất biến payload (không tạo hash giả)."
            )
            legacy_proc_note = (
                "Đề xuất cũ ở trạng thái processing thiếu approved_payload_json/payload_hash hợp lệ — "
                "chuyển sang failed, tuyệt đối không tự chạy lại."
            )
            cur_p = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'expired',
                    resolution_code = 'legacy_missing_hash',
                    resolved_at = COALESCE(resolved_at, ?),
                    resolution_note = ?
                WHERE status = 'pending'
                  AND (
                      approved_payload_json IS NULL OR TRIM(approved_payload_json) = ''
                      OR payload_hash IS NULL OR TRIM(payload_hash) = ''
                  )
                """,
                (now, legacy_pending_note),
            )
            cur_pr = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'failed',
                    resolution_code = 'legacy_missing_hash',
                    resolved_at = COALESCE(resolved_at, ?),
                    resolution_note = ?
                WHERE status = 'processing'
                  AND (
                      approved_payload_json IS NULL OR TRIM(approved_payload_json) = ''
                      OR payload_hash IS NULL OR TRIM(payload_hash) = ''
                  )
                """,
                (now, legacy_proc_note),
            )
            await conn.commit()
            inv_total = max(0, cur_p.rowcount or 0) + max(0, cur_pr.rowcount or 0)
            if inv_total > 0:
                logger.warning(
                    "ApprovalQueue migration invalidated %d legacy row(s) missing payload/hash (0 synthetic hashes created).",
                    inv_total,
                )

    async def recover_interrupted(self, now_ts: float | None = None) -> int:
        """Recover rows stuck in 'processing' after an unexpected crash or Add-on restart.

        Phase 1.2 scope (V3.1.2): operates STRICTLY on `pending_approvals` ONLY (idempotent).
        NEVER re-executes commands that may have already been transmitted to Home Assistant;
        transitions orphaned 'processing' rows cleanly to status='failed' with
        resolution_code='interrupted_unknown' and manual verification advice.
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
                SET status = 'failed',
                    resolution_code = 'interrupted_unknown',
                    resolved_at = ?,
                    resolution_note = ?
                WHERE status = 'processing'
                """,
                (now, note),
            )
            count = max(0, cur.rowcount or 0)
            await conn.commit()
            if count > 0:
                logger.warning(
                    "ApprovalQueue recovered %d interrupted 'processing' item(s) as 'failed' "
                    "(resolution_code='interrupted_unknown', no auto-retry).",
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
                SET status = 'expired',
                    resolution_code = 'expired_ttl',
                    resolved_at = ?,
                    resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE status = 'pending' AND expires_at < ?
                """,
                (now, now),
            )
            count = max(0, cur.rowcount or 0)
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
        context_digest: dict[str, Any] | None = None,
        trace_id: str | None = None,
        action_ids: list[str] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Queue actions for user confirmation with strict TTL and immutable SHA-256 payload."""
        await self.initialize()
        if not actions:
            raise ValueError("ApprovalQueue.enqueue yêu cầu ít nhất 1 hành động.")
        now = float(now_ts) if now_ts is not None else time.time()
        eff_ttl = float(ttl_sec) if ttl_sec is not None else (3600.0 if (plan_id or len(actions) > 1) else 1800.0)
        item_id = f"apr_{uuid.uuid4().hex[:10]}"
        eff_trace_id = str(trace_id or f"trc_{uuid.uuid4().hex[:12]}").strip()
        actions_ser = [
            {
                "action_id": (
                    action_ids[i]
                    if (action_ids is not None and i < len(action_ids) and action_ids[i])
                    else f"act_{uuid.uuid4().hex[:10]}"
                ),
                "domain": a.domain,
                "service": a.service,
                "entity_id": a.entity_id,
                "data": {k: v for k, v in dict(a.data or {}).items() if not str(k).startswith("_")},
                "reason": a.reason,
                "manager": a.manager,
                "expected_state": a.expected_state,
                "command_origin": command_origin,
            }
            for i, a in enumerate(actions)
        ]
        approved_payload_json, payload_hash = build_canonical_approval_payload(
            actions_ser,
            command_origin=command_origin,
            risk_tier=risk_tier,
            summary=summary,
            plan_id=plan_id,
        )
        if not approved_payload_json.strip() or not payload_hash.strip():
            raise ValueError("Không thể tạo approved_payload_json/payload_hash hợp lệ cho đề xuất duyệt.")
        context_digest_json = json.dumps(context_digest or {}, ensure_ascii=False)

        conn = getattr(self._memory, "_conn", None)
        if conn is not None:
            async with self._memory._write_lock:
                await conn.execute(
                    """
                    INSERT INTO pending_approvals (
                        id, created_at, expires_at, status, command_origin, risk_tier,
                        summary, reason, actions_json, plan_id, ai_meta_json,
                        approved_payload_json, payload_hash, context_digest_json, trace_id
                    ) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        approved_payload_json,
                        payload_hash,
                        context_digest_json,
                        eff_trace_id,
                    ),
                )
                await conn.commit()

        item: dict[str, Any] = {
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
            "payload_hash": payload_hash,
            "context_digest": dict(context_digest or {}),
            "trace_id": eff_trace_id,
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

        # 5a: Send actionable Mobile App push notification with ID + payload hash prefix
        ha_client = getattr(self._gateway, "_ha", None) or getattr(self._notifier, "_ha", None)
        if ha_client is not None and hasattr(ha_client, "get_services") and hasattr(ha_client, "call_service"):
            try:
                services = await ha_client.get_services()
                mobile_srvs: list[str] = []
                for svc_entry in services or []:
                    if isinstance(svc_entry, dict) and str(svc_entry.get("domain") or "").lower() == "notify":
                        srvs = svc_entry.get("services")
                        if isinstance(srvs, dict):
                            for sname in srvs.keys():
                                s = str(sname or "").strip()
                                if s.startswith("mobile_app_") and s not in mobile_srvs:
                                    mobile_srvs.append(s)
                hash_prefix = payload_hash[:12]
                for msrv in mobile_srvs:
                    await ha_client.call_service(
                        "notify",
                        msrv,
                        {
                            "title": "🟡 Quản gia có đề xuất chờ duyệt",
                            "message": f"{summary} ({risk_tier})",
                            "data": {
                                "tag": f"approval_{item_id}",
                                "actions": [
                                    {"action": f"APPROVE_{item_id}_{hash_prefix}", "title": "Duyệt"},
                                    {"action": f"REJECT_{item_id}_{hash_prefix}", "title": "Từ chối"},
                                ],
                            },
                        },
                    )
            except Exception as exc:
                logger.debug("Could not send mobile_app approval push for %s: %s", item_id, exc)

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
        expected_payload_hash: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Atomically claim `pending -> processing`, verify immutable SHA-256 payload,
        and route strictly back through `SingleAutonomyGate.execute_approved()`."""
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
                SET status = 'expired',
                    resolution_code = 'expired_ttl',
                    resolved_at = ?,
                    resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE id = ? AND status = 'pending' AND expires_at < ?
                """,
                (now, approval_id, now),
            )
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'processing',
                    started_at = ?,
                    resolved_by = ?,
                    resolution_note = 'Đang xác minh payload và kiểm tra lại qua SingleAutonomyGate...'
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
        finish_ts = float(now_ts) if now_ts is not None else time.time()

        # Step 2: Verify immutable payload & SHA-256 hash BEFORE delegating to Gate
        raw_payload = item.get("approved_payload_json")
        stored_hash = item.get("payload_hash")
        if (
            not isinstance(raw_payload, str)
            or not raw_payload.strip()
            or not isinstance(stored_hash, str)
            or not stored_hash.strip()
        ):
            err = "Từ chối thực thi: bản ghi duyệt thiếu approved_payload_json hoặc payload_hash hợp lệ."
            await self._finalize_from_processing(
                approval_id,
                "blocked",
                resolved_by,
                err,
                [],
                finish_ts,
                resolution_code="legacy_missing_hash",
            )
            updated = await self.get_item(approval_id, now_ts=finish_ts) or item
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "legacy_missing_hash",
                "error": err,
                "note": err,
                "item": updated,
                "execution": [],
            }

        computed_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(computed_hash, stored_hash.strip()):
            err = "Từ chối thực thi: mã băm SHA-256 của payload duyệt không khớp (phát hiện thay đổi trái phép)."
            await self._finalize_from_processing(
                approval_id,
                "blocked",
                resolved_by,
                err,
                [],
                finish_ts,
                resolution_code="blocked_hash_mismatch",
            )
            updated = await self.get_item(approval_id, now_ts=finish_ts) or item
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "error": err,
                "note": err,
                "item": updated,
                "execution": [],
            }

        if expected_payload_hash is not None and not hmac.compare_digest(
            str(expected_payload_hash).strip(), stored_hash.strip()
        ):
            err = "Từ chối thực thi: expected_payload_hash người dùng gửi không khớp bản ghi trong cơ sở dữ liệu."
            await self._finalize_from_processing(
                approval_id,
                "blocked",
                resolved_by,
                err,
                [],
                finish_ts,
                resolution_code="blocked_hash_mismatch",
            )
            updated = await self.get_item(approval_id, now_ts=finish_ts) or item
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "error": err,
                "note": err,
                "item": updated,
                "execution": [],
            }

        # Record immutable approval provenance on the claimed row before execution
        approval_record_meta = {
            "approval_id": approval_id,
            "approved_by": resolved_by,
            "approved_at": now,
            "verified_payload_hash": stored_hash.strip(),
        }
        async with self._memory._write_lock:
            await conn.execute(
                "UPDATE pending_approvals SET approval_record_json = ? WHERE id = ? AND status = 'processing'",
                (json.dumps(approval_record_meta, ensure_ascii=False), approval_id),
            )
            await conn.commit()

        # Step 3: Route STRICTLY back through SingleAutonomyGate (fail-closed if unbound!)
        gate = self._resolve_autonomy_gate()
        if gate is None or not hasattr(gate, "execute_approved"):
            err = "Từ chối thực thi: SingleAutonomyGate chưa được gắn kết với ActionGateway (fail-closed)."
            await self._finalize_from_processing(
                approval_id,
                "blocked",
                resolved_by,
                err,
                [],
                finish_ts,
                resolution_code="blocked_live_gate",
            )
            updated = await self.get_item(approval_id, now_ts=finish_ts) or item
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_live_gate",
                "error": err,
                "note": err,
                "item": updated,
                "execution": [],
            }

        exec_dicts: list[dict[str, Any]] = []
        final_status = "failed"
        res_code = "execution_failed"
        note = ""
        try:
            gate_out = await gate.execute_approved(
                item,
                mode=mode,
                resolved_by=resolved_by,
            )
            final_status = str(gate_out.get("status") or "failed")
            res_code = str(gate_out.get("resolution_code") or ("approved_ok" if final_status == "approved" else "blocked_live_gate"))
            note = str(gate_out.get("note") or "")
            exec_dicts = list(gate_out.get("execution") or [])
        except Exception as exc:
            logger.exception("Unexpected error executing approved item %s via SingleAutonomyGate", approval_id)
            final_status = "failed"
            res_code = "execution_failed"
            note = f"Lỗi hệ thống khi thực thi sau duyệt: {type(exc).__name__}: {exc}"

        finish_ts = float(now_ts) if now_ts is not None else time.time()
        await self._finalize_from_processing(
            approval_id,
            final_status,
            resolved_by,
            note,
            exec_dicts,
            finish_ts,
            resolution_code=res_code,
        )

        updated = await self.get_item(approval_id, now_ts=finish_ts) or item
        if hasattr(self._memory, "log_episode"):
            await self._memory.log_episode(
                "approval_decision",
                f"Người dùng duyệt đề xuất: {item['summary']}",
                outcome=final_status,
                details={
                    "approval_id": approval_id,
                    "resolution_code": res_code,
                    "payload_hash": stored_hash.strip(),
                    "execution": exec_dicts,
                },
                importance=0.75,
                ts=finish_ts,
            )
        await self._notify_callbacks(updated)
        out: dict[str, Any] = {
            "ok": (final_status == "approved"),
            "status": final_status,
            "resolution_code": res_code,
            "note": note,
            "item": updated,
            "execution": exec_dicts,
        }
        if final_status != "approved":
            out["error"] = note
        return out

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
                SET status = 'expired',
                    resolution_code = 'expired_ttl',
                    resolved_at = ?,
                    resolution_note = 'Quá thời hạn chờ duyệt (TTL)'
                WHERE id = ? AND status = 'pending' AND expires_at < ?
                """,
                (now, approval_id, now),
            )
            cur = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'rejected',
                    resolution_code = 'rejected_by_user',
                    resolved_at = ?,
                    resolved_by = ?,
                    resolution_note = ?,
                    execution_json = '[]'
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
        return {"ok": True, "status": "rejected", "resolution_code": "rejected_by_user", "note": note, "item": row_dict}

    async def _finalize_from_processing(
        self,
        approval_id: str,
        status: str,
        resolved_by: str,
        note: str,
        execution: list[dict[str, Any]],
        ts: float,
        *,
        resolution_code: str | None = None,
    ) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?,
                    resolution_code = COALESCE(?, resolution_code),
                    resolved_at = ?,
                    resolved_by = ?,
                    resolution_note = ?,
                    execution_json = ?
                WHERE id = ? AND status = 'processing'
                """,
                (status, resolution_code, ts, resolved_by, note, json.dumps(execution, ensure_ascii=False), approval_id),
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
        *,
        resolution_code: str | None = None,
    ) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        async with self._memory._write_lock:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?,
                    resolution_code = COALESCE(?, resolution_code),
                    resolved_at = ?,
                    resolved_by = ?,
                    resolution_note = ?,
                    execution_json = ?
                WHERE id = ?
                """,
                (status, resolution_code, ts, resolved_by, note, json.dumps(execution, ensure_ascii=False), approval_id),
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
            ("approval_record_json", "approval_record", None),
            ("context_digest_json", "context_digest", {}),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        return row
