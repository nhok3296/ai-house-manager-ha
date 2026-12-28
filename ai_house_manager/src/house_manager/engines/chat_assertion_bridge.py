"""Slice 2.3C — Chat-to-Assertion Safe Bridge (0-LLM Intent Classification & Fail-Closed AuthZ)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import re
from dataclasses import dataclass
from typing import Any, Iterator

import aiosqlite

from house_manager.api.cognitive_routes import AuthPrincipal
from house_manager.engines.owner_assertions import (
    MAX_TEMPORARY_TTL_SEC,
    OwnerAssertionAuthError,
    OwnerAssertionEngine,
    OwnerAssertionInput,
    verify_owner_assertion_principal,
)
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ

_QUOTE_OR_EXAMPLE_RE = re.compile(
    r'(["“”\'`]|^\s*(?:ví dụ|giả sử|nếu như|thử tưởng tượng|người ta nói|trích dẫn)\b)',
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(
    r"(\?\s*$|^(?:có phải|tại sao|vì sao|vì lẽ gì|như thế nào|bao nhiêu|ở đâu|khi nào|ai|làm sao)\b|\b(?:phải không|không nhỉ|được không|sao vậy)\b)",
    re.IGNORECASE,
)
_REVOKE_RE = re.compile(
    r"\b(?:hủy sở thích|xóa sở thích|bỏ quy tắc|thu hồi|không cần nhớ nữa|xóa ghi nhớ)\b",
    re.IGNORECASE,
)
_TEMPORARY_RE = re.compile(
    r"\b(?:tạm thời|hôm nay|tối nay|đêm nay|sáng nay|chiều nay|trong\s+(\d+(?:\.\d+)?)\s*(giờ|tiếng|phút|h|m))\b",
    re.IGNORECASE,
)
_DURABLE_RE = re.compile(
    r"\b(?:từ nay|luôn luôn|mặc định|lần sau nhớ|hãy nhớ|lưu sở thích|lưu thói quen|nhớ giúp|ghi nhớ)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_REMEMBER_RE = re.compile(r"\b(?:nhớ|lưu|thói quen|sở thích)\b", re.IGNORECASE)
_TEMP_VALUE_RE = re.compile(r"(\d{2}(?:\.\d+)?)\s*(?:°\s*c|độ\s*c|độ|c\b)", re.IGNORECASE)
_PERIOD_EVENING_RE = re.compile(r"\b(?:buổi tối|tối|ban đêm|đêm|khuya)\b", re.IGNORECASE)
_PERIOD_DAY_RE = re.compile(r"\b(?:ban ngày|buổi sáng|buổi trưa|buổi chiều|sáng|trưa|chiều)\b", re.IGNORECASE)
_CONFIRM_OVERWRITE_RE = re.compile(r"\b(?:xác nhận ghi đè|xác nhận thay đổi|đồng ý thay thế|chắc chắn đổi)\b", re.IGNORECASE)

_ROOM_ENTITY_HINTS: tuple[tuple[str, str], ...] = (
    ("phòng ngủ", "climate.ac_master"),
    ("master", "climate.ac_master"),
    ("phòng khách", "climate.ac_living"),
    ("bếp", "climate.ac_kitchen"),
)


@dataclass(frozen=True)
class ChatAssertionIntent:
    """Deterministic 0-LLM intent classification for a chat message."""

    intent: str  # "none" | "needs_confirmation" | "temporary_preference" | "durable_preference" | "revoke_request"
    assertion_key: str | None = None
    desired_value: str | None = None
    entity_id: str | None = None
    period: str | None = None
    ttl_sec: float | None = None
    explicit_confirm_overwrite: bool = False
    reason: str = ""


def _extract_entity_and_period(msg: str) -> tuple[str | None, str | None]:
    low = msg.lower()
    entity_id: str | None = None
    for kw, eid in _ROOM_ENTITY_HINTS:
        if kw in low:
            entity_id = eid
            break
    if entity_id is None and ("điều hòa" in low or "máy lạnh" in low):
        entity_id = "climate.ac_master"
    period: str | None = None
    if _PERIOD_EVENING_RE.search(low):
        period = "evening"
    elif _PERIOD_DAY_RE.search(low):
        period = "daytime"
    return entity_id, period


def _extract_ttl_sec(msg: str) -> float:
    m = re.search(r"\btrong\s+(\d+(?:\.\d+)?)\s*(giờ|tiếng|phút|h|m)\b", msg, re.IGNORECASE)
    if m:
        num = float(m.group(1))
        unit = m.group(2).lower()
        sec = num * (3600.0 if unit in ("giờ", "tiếng", "h") else 60.0)
        if sec <= 0.0:
            return 1800.0
        return min(sec, MAX_TEMPORARY_TTL_SEC)
    return 14400.0  # Default 4h for "hôm nay" / "tối nay" / "tạm thời"


def classify_chat_assertion_intent(message: str) -> ChatAssertionIntent:
    """Strictly separate questions, quotes, one-off commands, temporary instructions & durable assertions."""
    msg = (message or "").strip()
    if not msg:
        return ChatAssertionIntent(intent="none", reason="empty_message")

    # 1. Questions, quotes, examples, hypotheticals NEVER create assertions
    if _QUOTE_OR_EXAMPLE_RE.search(msg) or _QUESTION_RE.search(msg):
        return ChatAssertionIntent(intent="none", reason="question_quote_or_hypothetical")

    entity_id, period = _extract_entity_and_period(msg)
    eff_period = period or "evening"
    key = f"{entity_id or 'house'}:{eff_period}"
    explicit_overwrite = bool(_CONFIRM_OVERWRITE_RE.search(msg))

    # 2. Explicit revoke request
    if _REVOKE_RE.search(msg):
        return ChatAssertionIntent(
            intent="revoke_request",
            assertion_key=key,
            entity_id=entity_id,
            period=period,
            reason="explicit_revoke_request",
        )

    temp_match = _TEMP_VALUE_RE.search(msg)
    desired_val = f"{temp_match.group(1)}°C" if temp_match else None

    # 3. Temporary preference (bounded TTL <= 86400s)
    if _TEMPORARY_RE.search(msg):
        if desired_val is None:
            return ChatAssertionIntent(
                intent="needs_confirmation",
                assertion_key=key,
                entity_id=entity_id,
                period=period,
                reason="missing_desired_value_for_temporary_preference",
            )
        ttl_sec = _extract_ttl_sec(msg)
        return ChatAssertionIntent(
            intent="temporary_preference",
            assertion_key=key,
            desired_value=desired_val,
            entity_id=entity_id,
            period=period,
            ttl_sec=ttl_sec,
            explicit_confirm_overwrite=explicit_overwrite,
            reason="explicit_temporary_instruction",
        )

    # 4. Explicit durable preference (requires explicit durable marker + concrete desired value)
    if _DURABLE_RE.search(msg):
        if desired_val is None:
            return ChatAssertionIntent(
                intent="needs_confirmation",
                assertion_key=key,
                entity_id=entity_id,
                period=period,
                reason="missing_desired_value_for_durable_preference",
            )
        return ChatAssertionIntent(
            intent="durable_preference",
            assertion_key=key,
            desired_value=desired_val,
            entity_id=entity_id,
            period=period,
            explicit_confirm_overwrite=explicit_overwrite,
            reason="explicit_durable_preference",
        )

    # 5. Ambiguous "nhớ/lưu" without clear durable/temporary commitment -> ask confirmation, 0 DB write
    if _AMBIGUOUS_REMEMBER_RE.search(msg):
        return ChatAssertionIntent(
            intent="needs_confirmation",
            assertion_key=key,
            desired_value=desired_val,
            entity_id=entity_id,
            period=period,
            reason="ambiguous_assertion_intent",
        )

    # 6. Immediate command or single override -> NEVER creates a durable preference
    return ChatAssertionIntent(intent="none", reason="ordinary_chat_or_single_command")


_CURRENT_CALLER_PRINCIPAL: contextvars.ContextVar[AuthPrincipal | None] = contextvars.ContextVar(
    "chat_assertion_caller_principal", default=None
)


@contextlib.contextmanager
def use_caller_principal(principal: AuthPrincipal | None) -> Iterator[None]:
    """Bind server-verified AuthPrincipal to current async context for chat-to-assertion bridge."""
    token = _CURRENT_CALLER_PRINCIPAL.set(principal)
    try:
        yield
    finally:
        _CURRENT_CALLER_PRINCIPAL.reset(token)


async def run_chat_bridge_for_supervisor(
    sup: Any,
    message: str,
    caller_principal: AuthPrincipal | None = None,
) -> dict[str, Any]:
    """Fail-closed helper invoked by CognitiveOrchestrator without bloating orchestrator LOC."""
    eff_principal = caller_principal if caller_principal is not None else _CURRENT_CALLER_PRINCIPAL.get()
    mem = getattr(sup, "memory_engine", None)
    return await process_chat_assertion_bridge(
        getattr(mem, "_conn", None),
        getattr(mem, "_write_lock", None),
        message=message,
        caller_principal=eff_principal,
    )


async def process_chat_assertion_bridge(
    conn: aiosqlite.Connection | None,
    lock: asyncio.Lock | None,
    *,
    message: str,
    caller_principal: AuthPrincipal | None,
    now_ts: Any = None,
) -> dict[str, Any]:
    """Fail-closed bridge from chat message to OwnerAssertionEngine (never elevates Service Principal)."""
    classified = classify_chat_assertion_intent(message)
    if classified.intent == "none":
        return {"captured": False, "intent": "none", "reason": classified.reason}

    if classified.intent == "needs_confirmation":
        return {
            "captured": False,
            "intent": "needs_confirmation",
            "clarification_required": True,
            "reason": classified.reason,
        }

    # Verify Human Principal + required scope server-side BEFORE any DB access
    req_kind = None if classified.intent == "revoke_request" else classified.intent
    try:
        verify_owner_assertion_principal(caller_principal, assertion_kind=req_kind)
    except OwnerAssertionAuthError as exc:
        return {
            "captured": False,
            "rejected": True,
            "intent": classified.intent,
            "reason": str(exc),
        }

    if conn is None or lock is None:
        return {
            "captured": False,
            "rejected": True,
            "intent": classified.intent,
            "reason": "memory_db_unavailable",
        }

    eff_now = now_ts if now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
    engine = OwnerAssertionEngine(conn, lock)

    try:
        if classified.intent == "revoke_request":
            active = await engine.get_active_assertions(
                now_ts=eff_now,
                assertion_key=classified.assertion_key,
            )
            if not active:
                return {"captured": False, "intent": "revoke_request", "reason": "no_active_assertion_found"}
            rev = await engine.revoke_assertion(
                str(active[0]["assertion_id"]),
                caller_principal=caller_principal,
                now_ts=eff_now,
                reason="Revoked via verified owner chat",
            )
            return {"captured": bool(rev.get("revoked")), "intent": "revoke_request", **rev}

        # Protect baseline_protection / confirmed / user_edited_habit against silent overwrite
        if classified.intent == "durable_preference" and not classified.explicit_confirm_overwrite:
            active = await engine.get_active_assertions(
                now_ts=eff_now,
                assertion_key=classified.assertion_key,
            )
            if any(str(a.get("assertion_kind")) == "baseline_protection" for a in active):
                return {
                    "captured": False,
                    "confirmation_required": True,
                    "intent": "durable_preference",
                    "reason": "protected_baseline_requires_explicit_confirmation",
                }
            if classified.entity_id:
                async with conn.execute(
                    """
                    SELECT source, metadata_json FROM semantic_memories
                    WHERE active = 1 AND subject = ? AND category = 'learned_habit'
                    """,
                    (classified.entity_id,),
                ) as cur:
                    for r in await cur.fetchall():
                        if str(r["source"] or "").lower() == "user_edited_habit":
                            return {
                                "captured": False,
                                "confirmation_required": True,
                                "intent": "durable_preference",
                                "reason": "user_edited_habit_requires_explicit_confirmation",
                            }

        res = await engine.create_assertion(
            OwnerAssertionInput(
                assertion_key=str(classified.assertion_key or "house:evening"),
                assertion_kind=classified.intent,
                desired_value=str(classified.desired_value),
                entity_id=classified.entity_id,
                period=classified.period,
                ttl_sec=classified.ttl_sec,
                reason=classified.reason,
                raw_utterance_summary=message[:160],
            ),
            caller_principal=caller_principal,
            provenance_source="explicit_user_chat",
            now_ts=eff_now,
        )
        return {
            "captured": res.get("status") == "created",
            "intent": classified.intent,
            **res,
        }
    except Exception as exc:
        return {
            "captured": False,
            "rejected": True,
            "intent": classified.intent,
            "reason": f"bridge_fail_closed:{type(exc).__name__}",
        }
