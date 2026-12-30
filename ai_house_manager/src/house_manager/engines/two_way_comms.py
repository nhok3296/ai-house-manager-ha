"""Two-way communication handlers (5a Mobile App Approval, 5b Zalo 2-way, 5c Assist Voice).

Security invariants:
- 5a Mobile App actions require `context.user_id` matching `owner_ha_user_ids` AND matching
  approval ID + payload_hash prefix; always executes via `approval_queue.approve(...)`.
- 5b Zalo incoming messages deny all when `zalo_allowed_chat_ids` is empty; dedup + rate limit;
  approval commands via Zalo are restricted to `zalo_owner_chat_ids`; regular messages go through
  `chat_with_butler` (`chat_ai_extracted`, `owner_id=None`).
- 5c Assist voice commands are anonymous (`owner_id=None`, `chat_ai_extracted`), cannot approve
  pending items, and reply via `ai_house_manager_reply` with matching `request_id`.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)

_MOBILE_ACTION_RE = re.compile(r"^(APPROVE|REJECT)_(apr_[a-f0-9]+)_([a-f0-9]{8,64})$")
_HAZARD_ACK_RE = re.compile(r"^ACK_HAZARD_(binary_sensor\.[a-z0-9_]+)$")
_ZALO_APPROVE_RE = re.compile(
    r"^/?(?P<verb>approve|reject|duyệt|duyet|từ\s*chối|tu\s*choi)\s+(?P<id>apr_[a-f0-9]+)\s*$",
    re.IGNORECASE,
)


class TwoWayCommsEngine:
    """Handles interactive HA WebSocket events for Mobile App, Zalo Bot, and Assist Voice."""

    def __init__(self, supervisor: Any) -> None:
        self._sup = supervisor
        self._zalo_seen_ids: dict[str, float] = {}
        self._zalo_rate_hits: dict[str, deque[float]] = {}
        self._zalo_dedup_sec: float = 15.0
        self._zalo_rate_limit: int = 6
        self._zalo_rate_window_sec: float = 60.0

        ee = getattr(supervisor, "event_engine", None)
        if ee is not None and hasattr(ee, "register_event_handler"):
            ee.register_event_handler("mobile_app_notification_action", self.handle_mobile_action)
            ee.register_event_handler("zalo_bot_message", self.handle_zalo_message)
            ee.register_event_handler("zalo_bot_message_received", self.handle_zalo_message)
            ee.register_event_handler("ai_house_manager_command", self.handle_assist_command)

    def _owner_ha_user_ids(self) -> set[str]:
        prov = (self._sup.config.settings or {}).get("provenance") or {}
        raw = prov.get("owner_ha_user_ids") or []
        if not isinstance(raw, list):
            return set()
        return {str(x).strip() for x in raw if str(x).strip()}

    def _zalo_lists(self) -> tuple[set[str], set[str]]:
        notif = (self._sup.config.settings or {}).get("notifications") or {}
        allowed_raw = notif.get("zalo_allowed_chat_ids") or []
        owner_raw = notif.get("zalo_owner_chat_ids") or []
        allowed = {str(x).strip() for x in allowed_raw if str(x).strip()} if isinstance(allowed_raw, list) else set()
        owners = {str(x).strip() for x in owner_raw if str(x).strip()} if isinstance(owner_raw, list) else set()
        return allowed, owners

    # --- 5a: Mobile App Notification Actions ---
    async def handle_mobile_action(self, ha_event: dict[str, Any]) -> None:
        ctx = ha_event.get("context") or {}
        user_id = str(ctx.get("user_id") or "").strip() if isinstance(ctx, dict) else ""
        owners = self._owner_ha_user_ids()
        if not user_id or user_id not in owners:
            logger.warning(
                "Rejected mobile_app_notification_action: missing or non-owner context.user_id=%r",
                user_id or None,
            )
            return

        data = ha_event.get("data") or {}
        action_str = str(data.get("action") or "").strip() if isinstance(data, dict) else ""

        m_haz = _HAZARD_ACK_RE.match(action_str)
        if m_haz:
            hazard_eid = m_haz.group(1)
            if hasattr(self._sup, "hazard_monitor"):
                res = await self._sup.hazard_monitor.acknowledge(hazard_eid, actor=f"mobile_app:{user_id}")
                logger.info("Mobile hazard ack on %s by %s -> %s", hazard_eid, user_id, res)
            return

        m = _MOBILE_ACTION_RE.match(action_str)
        if not m:
            return
        verb, approval_id, hash_prefix = m.groups()

        aq = self._sup.approval_queue
        item = await aq.get_item(approval_id)
        if item is None:
            logger.warning("Mobile action for unknown/expired approval %s ignored.", approval_id)
            return
        stored_hash = str(item.get("payload_hash") or "")
        if not stored_hash.startswith(hash_prefix):
            logger.warning(
                "Rejected mobile action for %s: payload hash prefix mismatch (%s).",
                approval_id,
                hash_prefix,
            )
            return

        actor = f"mobile_app:{user_id}"
        if verb == "APPROVE":
            res = await aq.approve(approval_id, mode=self._sup.current_mode, resolved_by=actor)
        else:
            res = await aq.reject(approval_id, resolved_by=actor, reason="Từ chối từ điện thoại")
        logger.info("Mobile action %s on %s by %s -> ok=%s", verb, approval_id, actor, res.get("ok"))

    # --- 5b: Two-way Zalo Messages ---
    def _is_zalo_duplicate(self, chat_id: str, message_id: str, text: str, now_ts: float) -> bool:
        if len(self._zalo_seen_ids) > 256:
            cutoff = now_ts - 300.0
            self._zalo_seen_ids = {k: ts for k, ts in self._zalo_seen_ids.items() if ts >= cutoff}
        fp = f"id:{chat_id}:{message_id}" if message_id else f"txt:{chat_id}:{text}"
        prev = self._zalo_seen_ids.get(fp)
        if prev is not None and (now_ts - prev) < self._zalo_dedup_sec:
            return True
        self._zalo_seen_ids[fp] = now_ts
        return False

    def _is_zalo_rate_limited(self, chat_id: str, now_ts: float) -> bool:
        dq = self._zalo_rate_hits.setdefault(chat_id, deque())
        while dq and (now_ts - dq[0]) > self._zalo_rate_window_sec:
            dq.popleft()
        if len(dq) >= self._zalo_rate_limit:
            return True
        dq.append(now_ts)
        return False

    async def _send_zalo_reply(self, chat_id: str, text: str) -> None:
        try:
            await self._sup.ha_rest.call_service(
                "zalo_bot",
                "send_message",
                {"chat_id": chat_id, "message": text},
            )
        except Exception as exc:
            logger.warning("Failed sending Zalo reply to %s: %s", chat_id, exc)

    async def handle_zalo_message(self, ha_event: dict[str, Any]) -> None:
        data = ha_event.get("data") or {}
        if not isinstance(data, dict):
            return
        chat_id = str(data.get("chat_id") or "").strip()
        text = str(data.get("text") or "").strip()
        message_id = str(data.get("message_id") or "").strip()
        if not chat_id or not text:
            return

        allowed, owners = self._zalo_lists()
        if not allowed or chat_id not in allowed:
            logger.warning("Denied Zalo message from unauthorized chat_id=%r", chat_id)
            return

        now_ts = time.time()
        if self._is_zalo_duplicate(chat_id, message_id, text, now_ts):
            logger.debug("Dropped duplicate Zalo message from %s", chat_id)
            return
        if self._is_zalo_rate_limited(chat_id, now_ts):
            logger.warning("Rate-limited Zalo messages from %s", chat_id)
            await self._send_zalo_reply(chat_id, "Bạn nhắn hơi nhanh, vui lòng chờ một lát rồi thử lại ạ.")
            return

        # Check explicit approval/rejection command
        m_apr = _ZALO_APPROVE_RE.match(text)
        if m_apr:
            verb_norm = re.sub(r"\s+", "", m_apr.group("verb")).lower()
            approval_id = m_apr.group("id")
            if verb_norm in ("duyệt", "duyet", "approve"):
                is_reject = False
            elif verb_norm in ("reject", "từchối", "tuchoi"):
                is_reject = True
            else:
                return
            if chat_id not in owners:
                logger.warning("Non-owner Zalo chat_id=%s attempted approval %s", chat_id, approval_id)
                await self._send_zalo_reply(chat_id, "Chỉ chủ nhà mới có quyền duyệt hoặc từ chối đề xuất ạ.")
                return
            actor = f"zalo:{chat_id}"
            if is_reject:
                res = await self._sup.approval_queue.reject(approval_id, resolved_by=actor, reason="Từ chối qua Zalo")
                msg = f"Đã từ chối đề xuất {approval_id}." if res.get("ok") else f"Không thể từ chối {approval_id}: {res.get('error', '')}"
            else:
                res = await self._sup.approval_queue.approve(approval_id, mode=self._sup.current_mode, resolved_by=actor)
                msg = f"Đã duyệt và thực thi {approval_id}." if res.get("ok") else f"Không thể duyệt {approval_id}: {res.get('error', '')}"
            await self._send_zalo_reply(chat_id, msg)
            return

        # Regular command/chat -> goes through chat_with_butler (chat_ai_extracted, no owner_id)
        try:
            res = await self._sup.chat_with_butler(text, session_id=f"zalo:{chat_id}")
            reply = str(res.get("reply") or "Đã nhận yêu cầu của bạn ạ.")
            pend = res.get("pending_approval")
            if isinstance(pend, dict) and pend.get("id"):
                reply = f"{reply}\n(Mã chờ duyệt: {pend['id']})"
        except Exception as exc:
            logger.error("Error handling Zalo chat from %s: %s", chat_id, exc)
            reply = f"Xin lỗi, quản gia gặp lỗi khi xử lý yêu cầu ({exc})."
        await self._send_zalo_reply(chat_id, reply)

    # --- 5c: Assist Voice Commands ---
    async def handle_assist_command(self, ha_event: dict[str, Any]) -> None:
        data = ha_event.get("data") or {}
        if not isinstance(data, dict):
            return
        request_id = str(data.get("request_id") or "").strip()
        text = str(data.get("text") or data.get("command") or data.get("message") or "").strip()
        if not request_id or not text:
            return

        pending_id: str | None = None
        ok = True
        try:
            # Voice is anonymous: never grant owner_id or approval authority
            res = await self._sup.chat_with_butler(text, session_id="assist_voice")
            reply = str(res.get("reply") or "Đã tiếp nhận yêu cầu ạ.")
            pend = res.get("pending_approval")
            if isinstance(pend, dict) and pend.get("id"):
                pending_id = str(pend["id"])
            ok = not bool(res.get("error"))
        except Exception as exc:
            logger.error("Error handling Assist voice command (%s): %s", request_id, exc)
            reply = f"Quản gia gặp lỗi khi xử lý lệnh giọng nói: {exc}"
            ok = False

        try:
            await self._sup.ha_rest.fire_event(
                "ai_house_manager_reply",
                {
                    "request_id": request_id,
                    "reply": reply,
                    "ok": ok,
                    "pending_approval_id": pending_id,
                },
            )
        except Exception as exc:
            logger.warning("Failed firing ai_house_manager_reply (%s): %s", request_id, exc)
