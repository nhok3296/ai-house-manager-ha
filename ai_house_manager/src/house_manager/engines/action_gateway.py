"""Action Gateway: executes policy-approved actions and verifies resulting state."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.ha.rest_client import HARestClient

logger = logging.getLogger(__name__)

# Private module-internal sentinel: prevents external code from forging a GateExecutionToken.
_GATE_TOKEN_MINT_KEY = object()


class GateBypassError(PermissionError):
    """Raised when ActionGateway is invoked outside its bound SingleAutonomyGate."""


class _GateExecutionToken:
    """Non-serializable, non-copyable capability token minted strictly by ActionGateway."""

    __slots__ = ("_secret",)

    def __init__(self, _mint_key: object = None) -> None:
        if _mint_key is not _GATE_TOKEN_MINT_KEY:
            raise TypeError("_GateExecutionToken chỉ được cấp phát nội bộ bởi ActionGateway.")
        self._secret = object()

    def __repr__(self) -> str:
        return "<GateExecutionToken [REDACTED]>"

    def __str__(self) -> str:
        return "<GateExecutionToken [REDACTED]>"

    def __reduce__(self) -> Any:
        raise TypeError("GateExecutionToken không được phép serialize")

    def __copy__(self) -> Any:
        raise TypeError("GateExecutionToken không được phép sao chép")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("GateExecutionToken không được phép sao chép")


GateExecutionToken = _GateExecutionToken


@dataclass
class ActionExecutionResult:
    """Outcome of a single action execution through the gateway."""

    allowed: bool
    executed: bool
    verified: bool
    policy_reason: str
    error: str | None
    entity_id: str | None
    service: str
    before_state: str | None
    after_state: str | None
    timestamp: float
    data: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    ai_provider: str = ""
    ai_model: str = ""
    ai_used_fallback: bool | None = None
    trace_id: str | None = None
    action_id: str | None = None
    attempt_id: str | None = None
    evaluation_id: str | None = None
    ha_context_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "allowed": self.allowed,
            "executed": self.executed,
            "verified": self.verified,
            "policy_reason": self.policy_reason,
            "error": self.error,
            "entity_id": self.entity_id,
            "service": self.service,
            "before_state": self.before_state,
            "after_state": self.after_state,
            "timestamp": self.timestamp,
            "data": dict(self.data or {}),
            "reason": self.reason,
            "ai_provider": self.ai_provider,
            "ai_model": self.ai_model,
            "ai_used_fallback": self.ai_used_fallback,
        }
        if self.trace_id is not None:
            out["trace_id"] = self.trace_id
        if self.action_id is not None:
            out["action_id"] = self.action_id
        if self.attempt_id is not None:
            out["attempt_id"] = self.attempt_id
        if self.evaluation_id is not None:
            out["evaluation_id"] = self.evaluation_id
        if self.ha_context_id is not None:
            out["ha_context_id"] = self.ha_context_id
        return out


class ActionGateway:
    """Executes approved Home Assistant service calls, verifies state, and logs outcomes."""

    def __init__(
        self,
        ha_client: HARestClient,
        policy_engine: PolicyEngine,
        context_engine: ContextEngine,
        verify_timeout_sec: float = 6.0,
        verify_poll_interval_sec: float = 1.0,
        verify_cover_timeout_sec: float | None = None,
    ) -> None:
        self._ha = ha_client
        self._policy = policy_engine
        self._context = context_engine
        self._verify_timeout = verify_timeout_sec
        self._verify_poll = verify_poll_interval_sec
        # Motorized curtains (Zigbee/Tuya) often jump straight closed->open after 10-22s of travel
        self._verify_cover_timeout = (
            verify_cover_timeout_sec
            if verify_cover_timeout_sec is not None
            else (max(verify_timeout_sec, 25.0) if verify_timeout_sec >= 1.0 else verify_timeout_sec)
        )
        # Template fans with delayed switch-off scripts (e.g. ~10s+) need longer verification window
        self._verify_fan_timeout = (
            max(verify_timeout_sec, 18.0) if verify_timeout_sec >= 1.0 else verify_timeout_sec
        )
        self._memory: Any = None
        self._notifier: Any = None
        self._audit_logger: Any = None
        # Track recent AI actions for user-override detection & rollback:
        # entity_id -> {"before": str|None, "after": str|None, "domain": str, "ts": float}
        self._recent_ai_targets: dict[str, dict[str, Any]] = {}
        # Phase 1.4: bounded cache of HA context.id values produced by AI service calls (`ai_self` provenance)
        self._recent_ai_context_ids: dict[str, float] = {}
        # Per-entity locks to prevent race conditions when concurrent flows target the same device
        self._entity_locks: dict[str, asyncio.Lock] = {}
        # Phase 1.2: strict 1-to-1 capability identity binding with SingleAutonomyGate (zero fallback!)
        self._gate_token: _GateExecutionToken = _GateExecutionToken(_GATE_TOKEN_MINT_KEY)
        self._bound_gate: Any | None = None

    def attach_audit_logger(self, audit_logger: Any) -> None:
        self._audit_logger = audit_logger

    def _emit_audit(self, action: ProposedAction, *, stage: str, verification_status: str, trace_id: str | None = None, policy_decision: str | None = None, ha_result: dict[str, Any] | None = None, exception: BaseException | str | None = None, timeout: bool = False) -> None:
        if self._audit_logger is None:
            return
        self._audit_logger.emit(
            event_type="action_gateway",
            engine="ActionGateway",
            stage=stage,
            trace_id=trace_id,
            principal=action.command_origin or action.manager,
            trigger_source=action.manager,
            policy_decision=policy_decision,
            action={"domain": action.domain, "service": action.full_service, "entity_id": action.entity_id, "data": dict(action.data or {})},
            ha_result=ha_result,
            verification_status=verification_status,
            timeout=timeout,
            exception=exception,
        )

    @property
    def is_gate_bound(self) -> bool:
        return self._bound_gate is not None

    def bind_single_gate(self, gate_factory: Callable[[_GateExecutionToken], Any]) -> Any:
        """Bind strictly ONE SingleAutonomyGate instance via object-identity capability.

        Can only succeed ONCE per ActionGateway instance. If binding fails or is never called,
        ActionGateway fails closed (raises GateBypassError on every control call).
        """
        if self._bound_gate is not None:
            raise RuntimeError(
                "ActionGateway đã được bind SingleAutonomyGate trước đó — từ chối bind lần thứ hai."
            )
        if not callable(gate_factory):
            raise TypeError("gate_factory phải là callable nhận capability token.")
        gate = gate_factory(self._gate_token)
        if gate is None:
            raise RuntimeError("Khởi tạo SingleAutonomyGate thất bại (trả về None) — fail-closed.")
        self._bound_gate = gate
        return gate

    def _assert_valid_gate(self, _gate_token: Any, _caller_gate: Any) -> None:
        """Enforce both token object identity AND bound gate instance identity (zero string checks, zero fallback)."""
        if self._bound_gate is None:
            raise GateBypassError(
                "ActionGateway chưa được gắn kết với SingleAutonomyGate (fail-closed)."
            )
        if _gate_token is not self._gate_token or _caller_gate is not self._bound_gate:
            raise GateBypassError(
                "Bị chặn: mọi lệnh ActionGateway bắt buộc thực thi qua SingleAutonomyGate đã gắn kết."
            )

    def _get_entity_lock(self, entity_id: str | None) -> asyncio.Lock:
        key = (entity_id or "__system__").strip().lower()
        # Keep lock table bounded over 24/7 uptime by pruning unlocked entries if > 512
        if len(self._entity_locks) > 512:
            for k in [k for k, lk in self._entity_locks.items() if k != key and not lk.locked()]:
                self._entity_locks.pop(k, None)
        lock = self._entity_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._entity_locks[key] = lock
        return lock

    def _prune_recent_ai_targets(self, max_age_sec: float = 1800.0) -> None:
        now = time.time()
        if len(self._recent_ai_targets) > 64:
            expired = [
                eid
                for eid, info in self._recent_ai_targets.items()
                if not info.get("in_flight") and (now - float(info.get("ts") or 0.0)) > max_age_sec
            ]
            for eid in expired:
                self._recent_ai_targets.pop(eid, None)
        if len(self._recent_ai_context_ids) > 256:
            cutoff = now - max(max_age_sec, 3600.0)
            self._recent_ai_context_ids = {
                cid: ts for cid, ts in self._recent_ai_context_ids.items() if ts >= cutoff
            }

    def record_ai_context_id(self, ctx_id: str | None, *, ts: float | None = None) -> None:
        cid = str(ctx_id or "").strip()
        if not cid:
            return
        self._recent_ai_context_ids[cid] = float(ts) if ts is not None else time.time()
        self._prune_recent_ai_targets()

    def get_known_ai_context_ids(self, max_age_sec: float = 3600.0) -> set[str]:
        cutoff = time.time() - max(1.0, float(max_age_sec))
        return {cid for cid, ts in self._recent_ai_context_ids.items() if ts >= cutoff}

    def is_known_ai_context_id(self, ctx_id: str | None, max_age_sec: float = 3600.0) -> bool:
        cid = str(ctx_id or "").strip()
        if not cid:
            return False
        ts = self._recent_ai_context_ids.get(cid)
        return ts is not None and (time.time() - ts) <= max(1.0, float(max_age_sec))

    def attach_memory(self, memory_engine: Any) -> None:
        self._memory = memory_engine

    def attach_notifier(self, notifier: Any) -> None:
        self._notifier = notifier

    def get_recent_ai_target(self, entity_id: str, window_sec: float = 300.0) -> dict[str, Any] | None:
        info = self._recent_ai_targets.get(entity_id)
        if not info:
            return None
        if not info.get("in_flight") and (time.time() - float(info["ts"])) > window_sec:
            self._recent_ai_targets.pop(entity_id, None)
            return None
        return info

    def is_ai_action_in_flight(self, entity_id: str, grace_sec: float = 12.0) -> bool:
        """Return True while an AI call for entity_id is in-flight or just completed within grace_sec."""
        info = self._recent_ai_targets.get(entity_id)
        if not info:
            return False
        if info.get("in_flight"):
            return True
        return (time.time() - float(info["ts"])) < grace_sec

    def clear_ai_target(self, entity_id: str) -> None:
        self._recent_ai_targets.pop(entity_id, None)

    @staticmethod
    def _states_match_for_rollback(current_display: str | None, expected_after: str | None) -> bool:
        """Return True if live entity state still matches the AI action's recorded after_state."""
        if expected_after is None or not str(expected_after).strip():
            return True
        if current_display is None or not str(current_display).strip():
            return False
        cur = str(current_display).strip().lower()
        exp = str(expected_after).strip().lower()
        if cur == exp:
            return True
        # Cover after_state may include position like "open (20%)" while live state is "open"
        if exp.startswith("open (") and cur in ("open", "opening"):
            return True
        if exp.startswith("closed (") and cur in ("closed", "closing"):
            return True
        # Numeric temperature comparison ("26°c" vs "26.0°c")
        if cur.endswith("°c") and exp.endswith("°c"):
            try:
                return abs(float(cur[:-2].strip()) - float(exp[:-2].strip())) <= 0.15
            except ValueError:
                return False
        return False

    async def rollback_entity(
        self,
        entity_id: str,
        mode: str,
        *,
        _gate_token: Any = None,
        _caller_gate: Any = None,
        verify_unchanged: bool = True,
        max_age_sec: float | None = 3600.0,
        trace_id: str | None = None,
    ) -> ActionExecutionResult | None:
        """Safely roll back an entity to its pre-action state (supports SQLite persistence across restarts)."""
        self._assert_valid_gate(_gate_token, _caller_gate)
        info = self._recent_ai_targets.get(entity_id)
        if (not info or not info.get("before")) and self._memory is not None and hasattr(self._memory, "get_rollback_snapshot"):
            persisted = await self._memory.get_rollback_snapshot(entity_id, max_age_sec=0)
            if persisted and persisted.get("before_state"):
                info = {
                    "before": persisted.get("before_state"),
                    "after": persisted.get("after_state"),
                    "domain": persisted.get("domain"),
                    "ts": persisted.get("ts"),
                    "executed": persisted.get("executed"),
                    "verified": persisted.get("verified"),
                    "in_flight": False,
                }
        if not info or not info.get("before"):
            return None
        domain = str(info.get("domain") or "")
        before = str(info["before"])
        expected_after = info.get("after")

        # Strict V3.1.2 verification check: rollback ONLY permitted for a verified_ok execution record!
        in_flight = bool(info.get("in_flight", False))
        executed_raw = info.get("executed", True)
        verified_raw = info.get("verified")
        if in_flight or verified_raw is None or executed_raw is None:
            return ActionExecutionResult(
                allowed=False,
                executed=False,
                verified=False,
                policy_reason=(
                    f"Từ chối rollback: bản ghi thực thi của {entity_id} chưa xác định kết quả xác minh "
                    f"(verified=NULL / in_flight={in_flight})."
                ),
                error=None,
                entity_id=entity_id,
                service=f"{domain}.rollback" if domain else "rollback",
                before_state=None,
                after_state=None,
                timestamp=time.time(),
                reason="Rollback bị chặn vì execution record chưa xác minh (verified=NULL)",
                trace_id=trace_id,
            )
        if executed_raw not in (True, 1) or verified_raw not in (True, 1):
            return ActionExecutionResult(
                allowed=False,
                executed=False,
                verified=False,
                policy_reason=(
                    f"Từ chối rollback: bản ghi thực thi của {entity_id} chưa được xác minh thành công "
                    f"(executed={executed_raw}, verified={verified_raw})."
                ),
                error=None,
                entity_id=entity_id,
                service=f"{domain}.rollback" if domain else "rollback",
                before_state=None,
                after_state=None,
                timestamp=time.time(),
                reason="Rollback bị chặn vì execution record không đạt verified_ok (verified=0)",
                trace_id=trace_id,
            )

        # Reject stale rollback records beyond max_age_sec (default 60 min)
        if max_age_sec is not None and info.get("ts") is not None:
            try:
                age = time.time() - float(info["ts"])
            except (TypeError, ValueError):
                age = 0.0
            if age > float(max_age_sec):
                res_exp = ActionExecutionResult(
                    allowed=False,
                    executed=False,
                    verified=False,
                    policy_reason=(
                        f"Từ chối rollback: bản ghi thực thi của {entity_id} đã quá hạn "
                        f"({int(age // 60)} phút > {int(float(max_age_sec) // 60)} phút)."
                    ),
                    error=None,
                    entity_id=entity_id,
                    service=f"{domain}.rollback",
                    before_state=None,
                    after_state=None,
                    timestamp=time.time(),
                    reason="Rollback quá hạn thời gian cho phép",
                    trace_id=trace_id,
                )
                return res_exp

        # Reject rollback if a newer manual user override was recorded after the AI action
        if (
            info.get("ts") is not None
            and self._memory is not None
            and hasattr(self._memory, "has_newer_manual_override")
        ):
            try:
                exec_ts = float(info["ts"])
            except (TypeError, ValueError):
                exec_ts = 0.0
            if exec_ts > 0.0 and await self._memory.has_newer_manual_override(entity_id, exec_ts):
                return ActionExecutionResult(
                    allowed=False,
                    executed=False,
                    verified=False,
                    policy_reason=(
                        f"Từ chối rollback: chủ nhà đã thao tác thủ công mới hơn trên {entity_id} "
                        f"sau thời điểm AI thực thi."
                    ),
                    error=None,
                    entity_id=entity_id,
                    service=f"{domain}.rollback" if domain else "rollback",
                    before_state=None,
                    after_state=None,
                    timestamp=time.time(),
                    reason="Rollback bị chặn do có thay đổi thủ công mới hơn của chủ nhà",
                    trace_id=trace_id,
                )

        service: str | None = None
        data: dict[str, Any] = {}
        expected_state: str | None = before

        if domain in ("light", "switch"):
            service = "turn_on" if before == "on" else "turn_off" if before == "off" else None
        elif domain == "fan":
            if before in ("on", "off"):
                service = "turn_on" if before == "on" else "turn_off"
            elif "%" in before:
                # Parse "mức 2 (33%)" -> 33
                import re

                m = re.search(r"(\d+)\s*%", before)
                if m:
                    service = "set_percentage"
                    data = {"percentage": int(m.group(1))}
                    expected_state = None
        elif domain == "climate":
            if before.endswith("°C"):
                try:
                    service = "set_temperature"
                    data = {"temperature": float(before.replace("°C", "").strip())}
                    expected_state = None
                except ValueError:
                    pass
            elif before in ("off", "cool", "dry", "fan_only"):
                service = "set_hvac_mode"
                data = {"hvac_mode": before}
        elif domain == "cover":
            service = "open_cover" if before == "open" else "close_cover" if before == "closed" else None

        if not service:
            return None
        action = ProposedAction(
            domain=domain,
            service=service,
            entity_id=entity_id,
            data=data,
            reason=f"Rollback về trạng thái trước đó ({before})",
            manager="rollback",
            expected_state=expected_state,
            command_origin="user_direct_ui",
        )

        # Verify live current state has NOT already been changed manually by the user
        if verify_unchanged and expected_after:
            cur_obj = self._context.get_state(entity_id)
            if cur_obj is not None:
                cur_disp = self._extract_display_state(action, cur_obj)
                if not self._states_match_for_rollback(cur_disp, str(expected_after)):
                    res_changed = ActionExecutionResult(
                        allowed=False,
                        executed=False,
                        verified=False,
                        policy_reason=(
                            f"Từ chối rollback mù: trạng thái hiện tại của {entity_id} ({cur_disp}) "
                            f"đã thay đổi so với sau lệnh AI ({expected_after})."
                        ),
                        error=None,
                        entity_id=entity_id,
                        service=action.full_service,
                        before_state=cur_disp,
                        after_state=cur_disp,
                        timestamp=time.time(),
                        data=dict(action.data or {}),
                        reason=action.reason,
                        trace_id=trace_id,
                    )
                    await self._record_result(action, res_changed)
                    return res_changed

        # Clear cooldown for rollback of the exact entity so safe restoration succeeds
        self._policy.clear_cooldown(entity_id)
        rb_trace_id = trace_id or f"trc_{uuid.uuid4().hex[:12]}"
        rb_action_id = f"act_{uuid.uuid4().hex[:10]}"
        rb_eval_id: str | None = None
        if self._memory is not None and hasattr(self._memory, "create_decision_evaluation"):
            rb_eval_id = await self._memory.create_decision_evaluation(
                {
                    "trace_id": rb_trace_id,
                    "action_id": rb_action_id,
                    "entity_id": entity_id,
                    "action_service": action.full_service,
                    "decision_type": "rollback",
                    "command_origin": "user_direct_ui",
                    "trigger_source": "rollback",
                    "lifecycle_kind": "executed",
                    "expected_state": expected_state,
                    "rationale": action.reason,
                    "action_success": None,
                    "verified": None,
                    "verdict": "in_progress",
                }
            )
        results = await self.execute_plan(
            [action],
            mode=mode,
            _gate_token=_gate_token,
            _caller_gate=_caller_gate,
            trace_id=rb_trace_id,
            action_ids=[rb_action_id],
            evaluation_ids=[rb_eval_id],
            attempt_kind="rollback",
        )
        first_res = results[0] if results else None
        if first_res is not None and first_res.allowed and first_res.executed:
            self._recent_ai_targets.pop(entity_id, None)
            if self._memory is not None and hasattr(self._memory, "delete_rollback_snapshot"):
                await self._memory.delete_rollback_snapshot(entity_id)
        return first_res

    async def rollback_plan(
        self,
        plan_id: str,
        mode: str,
        *,
        _gate_token: Any = None,
        _caller_gate: Any = None,
        verify_unchanged: bool = True,
        max_age_sec: float | None = 3600.0,
        trace_id: str | None = None,
    ) -> list[ActionExecutionResult]:
        """Roll back all entities executed under a given multi-step plan_id."""
        self._assert_valid_gate(_gate_token, _caller_gate)
        if self._memory is None or not hasattr(self._memory, "get_plan_rollback_snapshots"):
            return []
        snaps = await self._memory.get_plan_rollback_snapshots(plan_id)
        results: list[ActionExecutionResult] = []
        for snap in snaps:
            eid = snap.get("entity_id")
            if not eid:
                continue
            res = await self.rollback_entity(
                str(eid),
                mode=mode,
                _gate_token=_gate_token,
                _caller_gate=_caller_gate,
                verify_unchanged=verify_unchanged,
                max_age_sec=max_age_sec,
                trace_id=trace_id,
            )
            if res is not None:
                results.append(res)
        return results

    async def execute_plan(
        self,
        actions: list[ProposedAction],
        mode: str,
        context_overrides: dict[str, Any] | None = None,
        ai_meta: dict[str, Any] | None = None,
        plan_id: str | None = None,
        is_user_approved: bool = False,
        *,
        _gate_token: Any = None,
        _caller_gate: Any = None,
        trace_id: str | None = None,
        action_ids: list[str] | None = None,
        evaluation_ids: list[str | None] | None = None,
        attempt_kind: str = "direct_execute",
        approval_id: str | None = None,
        payload_hash: str | None = None,
    ) -> list[ActionExecutionResult]:
        self._assert_valid_gate(_gate_token, _caller_gate)
        results: list[ActionExecutionResult] = []
        meta = ai_meta if isinstance(ai_meta, dict) else {}
        ai_prov = str(meta.get("provider") or meta.get("provider_used") or "").strip()
        ai_mod = str(meta.get("model") or meta.get("model_used") or "").strip()
        ai_fb: bool | None = (
            bool(meta["used_fallback"])
            if "used_fallback" in meta and meta.get("used_fallback") is not None
            else (False if ai_prov else None)
        )
        max_actions = int((self._policy._policies.get("limits") or {}).get("max_actions_per_plan", 5))

        for idx, action in enumerate(actions):
            act_id = action_ids[idx] if (action_ids is not None and idx < len(action_ids)) else None
            eval_id = evaluation_ids[idx] if (evaluation_ids is not None and idx < len(evaluation_ids)) else None
            self._prune_recent_ai_targets()
            lock = self._get_entity_lock(action.entity_id)
            async with lock:
                snapshot = self._context.build_snapshot()
                all_states = self._context.get_all_states()
                snapshot["known_entity_ids"] = set(all_states.keys())
                snapshot["require_entity_verification"] = True
                before_obj = self._context.get_state(action.entity_id) if action.entity_id else None
                if before_obj is not None:
                    snapshot["target_entity_state"] = before_obj
                if context_overrides:
                    snapshot.update(context_overrides)

                before_state = self._extract_display_state(action, before_obj)

                rate_limit_reserved = False
                if idx >= max_actions:
                    decision_allowed = False
                    decision_reason = f"Vượt quá giới hạn số hành động trong 1 kế hoạch ({max_actions})"
                else:
                    decision = self._policy.validate_action(
                        action,
                        mode=mode,
                        context_snapshot=snapshot,
                        reserve_rate_limit=True,
                        is_user_approved=is_user_approved,
                    )
                    decision_allowed = decision.allowed
                    decision_reason = decision.reason
                    rate_limit_reserved = decision.rate_limit_reserved

                if not decision_allowed:
                    logger.warning(
                        "Action BLOCKED by PolicyEngine [%s -> %s]: %s",
                        action.full_service,
                        action.entity_id,
                        decision_reason,
                    )
                    self._emit_audit(action, stage="GATE", verification_status="BLOCKED_SAFE", trace_id=trace_id, policy_decision=decision_reason)
                    res = ActionExecutionResult(
                        allowed=False,
                        executed=False,
                        verified=False,
                        policy_reason=decision_reason,
                        error=None,
                        entity_id=action.entity_id,
                        service=action.full_service,
                        before_state=before_state,
                        after_state=before_state,
                        timestamp=time.time(),
                        data=dict(action.data or {}),
                        reason=action.reason,
                        ai_provider=ai_prov,
                        ai_model=ai_mod,
                        ai_used_fallback=ai_fb,
                        trace_id=trace_id,
                        action_id=act_id,
                        evaluation_id=eval_id,
                    )
                    if (
                        eval_id
                        and self._memory is not None
                        and hasattr(self._memory, "update_decision_evaluation_lifecycle")
                    ):
                        await self._memory.update_decision_evaluation_lifecycle(
                            eval_id,
                            verdict="blocked_safe",
                            action_success=False,
                            verified=False,
                            lifecycle_kind="blocked_before_exec",
                            note=decision_reason,
                        )
                    await self._record_result(action, res)
                    results.append(res)
                    continue

                res = await self._execute_single(
                    action,
                    before_state,
                    decision_reason,
                    before_obj=before_obj,
                    rate_limit_already_reserved=rate_limit_reserved,
                    plan_id=plan_id,
                    trace_id=trace_id,
                    action_id=act_id,
                    evaluation_id=eval_id,
                    attempt_kind=attempt_kind,
                    approval_id=approval_id,
                    payload_hash=payload_hash,
                )
                res.ai_provider = ai_prov
                res.ai_model = ai_mod
                res.ai_used_fallback = ai_fb
                res.trace_id = trace_id
                res.action_id = act_id
                res.evaluation_id = eval_id
                await self._record_result(action, res)
                results.append(res)

        return results

    async def execute_plan_paced(
        self,
        actions: list[ProposedAction],
        mode: str,
        *,
        batch_size: int = 5,
        context_overrides: dict[str, Any] | None = None,
        ai_meta: dict[str, Any] | None = None,
        plan_id: str | None = None,
        is_user_approved: bool = False,
        _gate_token: Any = None,
        _caller_gate: Any = None,
        trace_id: str | None = None,
        action_ids: list[str] | None = None,
        evaluation_ids: list[str | None] | None = None,
        attempt_kind: str = "direct_execute",
        approval_id: str | None = None,
        payload_hash: str | None = None,
    ) -> list[ActionExecutionResult]:
        """Queue bulk shutoff actions (e.g. away_mode / room_away with >15 devices) across rate-limit windows
        instead of dropping remaining devices mid-way, while stopping immediately if Kill Switch is toggled ON."""
        self._assert_valid_gate(_gate_token, _caller_gate)
        all_results: list[ActionExecutionResult] = []
        step = max(1, min(int(batch_size), 5))
        for i in range(0, len(actions), step):
            chunk = actions[i : i + step]
            chunk_ids = action_ids[i : i + step] if action_ids is not None else None
            chunk_evals = evaluation_ids[i : i + step] if evaluation_ids is not None else None
            if self._policy.kill_switch_active:
                # Let execute_plan record the clean Kill Switch refusal and stop bulk shutoff immediately
                chunk_res = await self.execute_plan(
                    chunk,
                    mode=mode,
                    context_overrides=context_overrides,
                    ai_meta=ai_meta,
                    plan_id=plan_id,
                    is_user_approved=is_user_approved,
                    _gate_token=_gate_token,
                    _caller_gate=_caller_gate,
                    trace_id=trace_id,
                    action_ids=chunk_ids,
                    evaluation_ids=chunk_evals,
                    attempt_kind=attempt_kind,
                    approval_id=approval_id,
                    payload_hash=payload_hash,
                )
                all_results.extend(chunk_res)
                break
            for local_idx, act in enumerate(chunk):
                single_ids = [chunk_ids[local_idx]] if (chunk_ids is not None and local_idx < len(chunk_ids)) else None
                single_evals = [chunk_evals[local_idx]] if (chunk_evals is not None and local_idx < len(chunk_evals)) else None
                for _attempt in range(6):
                    if self._policy.kill_switch_active:
                        res_list = await self.execute_plan(
                            [act],
                            mode=mode,
                            context_overrides=context_overrides,
                            ai_meta=ai_meta,
                            plan_id=plan_id,
                            is_user_approved=is_user_approved,
                            _gate_token=_gate_token,
                            _caller_gate=_caller_gate,
                            trace_id=trace_id,
                            action_ids=single_ids,
                            evaluation_ids=single_evals,
                            attempt_kind=attempt_kind,
                            approval_id=approval_id,
                            payload_hash=payload_hash,
                        )
                        all_results.extend(res_list)
                        return all_results
                    wait_sec = self._policy.seconds_until_rate_limit_slot(act)
                    if wait_sec > 0.0:
                        logger.info(
                            "Pacing bulk shutoff (%s -> %s): waiting %.2fs for rate-limit slot",
                            act.full_service,
                            act.entity_id,
                            wait_sec,
                        )
                        await asyncio.sleep(wait_sec + 0.02)
                        continue
                    res_list = await self.execute_plan(
                        [act],
                        mode=mode,
                        context_overrides=context_overrides,
                        ai_meta=ai_meta,
                        plan_id=plan_id,
                        is_user_approved=is_user_approved,
                        _gate_token=_gate_token,
                        _caller_gate=_caller_gate,
                        trace_id=trace_id,
                        action_ids=single_ids,
                        evaluation_ids=single_evals,
                        attempt_kind=attempt_kind,
                        approval_id=approval_id,
                        payload_hash=payload_hash,
                    )
                    if (
                        res_list
                        and not res_list[0].allowed
                        and "tốc độ" in res_list[0].policy_reason.lower()
                        and not self._policy.kill_switch_active
                        and _attempt < 5
                    ):
                        retry_wait = self._policy.seconds_until_rate_limit_slot(act)
                        await asyncio.sleep(max(0.02, retry_wait + 0.02))
                        continue
                    all_results.extend(res_list)
                    break
        return all_results

    async def _execute_single(
        self,
        action: ProposedAction,
        before_state: str | None,
        policy_reason: str,
        before_obj: dict[str, Any] | None = None,
        rate_limit_already_reserved: bool = False,
        plan_id: str | None = None,
        *,
        trace_id: str | None = None,
        action_id: str | None = None,
        evaluation_id: str | None = None,
        attempt_kind: str = "direct_execute",
        approval_id: str | None = None,
        payload_hash: str | None = None,
    ) -> ActionExecutionResult:
        service_data = {k: v for k, v in dict(action.data).items() if not str(k).startswith("_")}
        if action.entity_id:
            service_data["entity_id"] = action.entity_id
            # Mark in-flight BEFORE calling HA so fast WebSocket state_changed echoes
            # are never mistaken for a manual user override.
            self._recent_ai_targets[action.entity_id] = {
                "before": before_state,
                "after": action.expected_state or before_state,
                "domain": action.domain,
                "ts": time.time(),
                "in_flight": True,
                "executed": None,
                "verified": None,
            }

        # Phase 1.3 Write-Once-Start: record execution_attempts(attempt_status='started', executed=NULL, verified=NULL)
        # BEFORE calling HA so any mid-flight crash is cleanly recovered as 'interrupted_unknown' on restart.
        attempt_id: str | None = None
        if self._memory is not None and hasattr(self._memory, "start_execution_attempt"):
            eff_trace = trace_id or f"trc_{uuid.uuid4().hex[:12]}"
            eff_action = action_id or f"act_{uuid.uuid4().hex[:10]}"
            eff_eval = evaluation_id or f"eval_{uuid.uuid4().hex[:10]}"
            started = await self._memory.start_execution_attempt(
                evaluation_id=eff_eval,
                trace_id=eff_trace,
                action_id=eff_action,
                service=action.full_service,
                attempt_kind=attempt_kind,
                entity_id=action.entity_id,
                approval_id=approval_id,
                payload_hash=payload_hash,
                before_state=before_state,
                policy_reason=policy_reason,
            )
            attempt_id = str(started.get("attempt_id") or "") or None

        timed_out_but_sent = False
        ha_context_id: str | None = None
        before_ctx_id = HARestClient.extract_context_meta(before_obj).get("id")
        try:
            changed_states = await self._ha.call_service(action.domain, action.service, service_data)
            ha_context_id = HARestClient.extract_context_id(changed_states, action.entity_id)
            if ha_context_id:
                self.record_ai_context_id(ha_context_id)
            self._policy.mark_executed(action, rate_limit_already_reserved=rate_limit_already_reserved)
        except Exception as exc:
            err_msg = self._format_exc(exc)
            # If HA accepted the command (e.g. slow IR/RF/Tuya fan script) and only the HTTP read timed out,
            # verify the actual entity state before declaring failure to prevent false alarms.
            if isinstance(exc, (httpx.ReadTimeout, asyncio.TimeoutError)) and action.entity_id and action.domain not in ("notify", "zalo_bot", "tts", "script"):
                logger.warning(
                    "HA call_service %s (%s) timed out (%s) — checking live entity state before failing",
                    action.full_service,
                    action.entity_id,
                    err_msg,
                )
                verified_after_to, after_after_to = await self._verify_entity_state(action, before_obj=before_obj)
                if verified_after_to:
                    post_obj_to = self._context.get_state(action.entity_id)
                    post_ctx_to = HARestClient.extract_context_meta(post_obj_to).get("id")
                    if post_ctx_to and post_ctx_to != before_ctx_id:
                        ha_context_id = post_ctx_to
                        self.record_ai_context_id(ha_context_id)
                    self._policy.mark_executed(action, rate_limit_already_reserved=rate_limit_already_reserved)
                    self._recent_ai_targets[action.entity_id] = {
                        "before": before_state,
                        "after": after_after_to,
                        "domain": action.domain,
                        "service": action.full_service,
                        "command_origin": action.command_origin,
                        "ha_context_id": ha_context_id,
                        "trace_id": trace_id,
                        "action_id": action_id,
                        "attempt_id": attempt_id,
                        "evaluation_id": evaluation_id,
                        "ts": time.time(),
                        "in_flight": False,
                        "executed": True,
                        "verified": True,
                    }
                    if (
                        before_state
                        and action.manager != "rollback"
                        and self._memory is not None
                        and hasattr(self._memory, "save_rollback_snapshot")
                    ):
                        await self._memory.save_rollback_snapshot(
                            entity_id=action.entity_id,
                            domain=action.domain,
                            service=action.full_service,
                            before_state=before_state,
                            after_state=after_after_to,
                            plan_id=plan_id,
                            executed=True,
                            verified=True,
                            trace_id=trace_id,
                            action_id=action_id,
                            attempt_id=attempt_id,
                        )
                    if attempt_id and self._memory is not None and hasattr(self._memory, "finalize_execution_attempt"):
                        await self._memory.finalize_execution_attempt(
                            attempt_id,
                            attempt_status="verified_ok",
                            executed=True,
                            verified=True,
                            after_state=after_after_to,
                            ha_context_id=ha_context_id,
                        )
                    if evaluation_id and self._memory is not None and hasattr(self._memory, "update_decision_evaluation_lifecycle"):
                        await self._memory.update_decision_evaluation_lifecycle(
                            evaluation_id,
                            verdict="success",
                            action_success=True,
                            verified=True,
                            latest_attempt_id=attempt_id,
                            lifecycle_kind="executed",
                            note="Thực thi và xác minh thành công sau chậm phản hồi HTTP",
                        )
                    logger.info(
                        "Action [%s -> %s] succeeded despite slow HA response | before=%s after=%s",
                        action.full_service,
                        action.entity_id,
                        before_state,
                        after_after_to,
                    )
                    return ActionExecutionResult(
                        allowed=True,
                        executed=True,
                        verified=True,
                        policy_reason=policy_reason,
                        error=None,
                        entity_id=action.entity_id,
                        service=action.full_service,
                        before_state=before_state,
                        after_state=after_after_to,
                        timestamp=time.time(),
                        data=dict(action.data or {}),
                        reason=action.reason,
                        trace_id=trace_id,
                        action_id=action_id,
                        attempt_id=attempt_id,
                        evaluation_id=evaluation_id,
                        ha_context_id=ha_context_id,
                    )
                timed_out_but_sent = True

            if action.entity_id:
                self._recent_ai_targets.pop(action.entity_id, None)
            full_err = f"{err_msg} (thiết bị chưa đổi trạng thái)" if timed_out_but_sent else err_msg
            if attempt_id and self._memory is not None and hasattr(self._memory, "finalize_execution_attempt"):
                await self._memory.finalize_execution_attempt(
                    attempt_id,
                    attempt_status="ha_error",
                    executed=False,
                    verified=False,
                    error=full_err,
                )
            if evaluation_id and self._memory is not None and hasattr(self._memory, "update_decision_evaluation_lifecycle"):
                await self._memory.update_decision_evaluation_lifecycle(
                    evaluation_id,
                    verdict="failed",
                    action_success=False,
                    verified=False,
                    latest_attempt_id=attempt_id,
                    lifecycle_kind="executed",
                    note=full_err,
                )
            logger.error(
                "Failed HA call_service %s (%s): %s",
                action.full_service,
                action.entity_id,
                err_msg,
            )
            is_to = isinstance(exc, (httpx.ReadTimeout, asyncio.TimeoutError))
            self._emit_audit(action, stage="ACT", verification_status="TIMEOUT" if is_to else "FAILED", trace_id=trace_id, policy_decision=policy_reason, exception=exc, timeout=is_to)
            return ActionExecutionResult(
                allowed=True,
                executed=False,
                verified=False,
                policy_reason=policy_reason,
                error=full_err,
                entity_id=action.entity_id,
                service=action.full_service,
                before_state=before_state,
                after_state=before_state,
                timestamp=time.time(),
                data=dict(action.data or {}),
                reason=action.reason,
                trace_id=trace_id,
                action_id=action_id,
                attempt_id=attempt_id,
                evaluation_id=evaluation_id,
            )

        # Verify state after execution
        verified = True
        after_state = before_state
        if action.entity_id and action.domain not in ("notify", "zalo_bot", "tts", "script"):
            verified, after_state = await self._verify_entity_state(action, before_obj=before_obj)
            if ha_context_id is None:
                post_obj = self._context.get_state(action.entity_id)
                post_ctx_id = HARestClient.extract_context_meta(post_obj).get("id")
                if post_ctx_id and post_ctx_id != before_ctx_id:
                    ha_context_id = post_ctx_id
                    self.record_ai_context_id(ha_context_id)

        if action.entity_id:
            # Keep grace-window target even when verified=False so slow IR/Tuya echoes arriving
            # right after verify_timeout aren't misclassified as manual user overrides.
            self._recent_ai_targets[action.entity_id] = {
                "before": before_state,
                "after": after_state if verified else (action.expected_state or after_state),
                "domain": action.domain,
                "service": action.full_service,
                "command_origin": action.command_origin,
                "ha_context_id": ha_context_id,
                "trace_id": trace_id,
                "action_id": action_id,
                "attempt_id": attempt_id,
                "evaluation_id": evaluation_id,
                "ts": time.time(),
                "in_flight": False,
                "executed": True,
                "verified": bool(verified),
            }
            if (
                before_state
                and action.manager != "rollback"
                and self._memory is not None
                and hasattr(self._memory, "save_rollback_snapshot")
            ):
                await self._memory.save_rollback_snapshot(
                    entity_id=action.entity_id,
                    domain=action.domain,
                    service=action.full_service,
                    before_state=before_state,
                    after_state=after_state if verified else (action.expected_state or after_state),
                    plan_id=plan_id,
                    executed=True,
                    verified=bool(verified),
                    trace_id=trace_id,
                    action_id=action_id,
                    attempt_id=attempt_id,
                )

        if attempt_id and self._memory is not None and hasattr(self._memory, "finalize_execution_attempt"):
            await self._memory.finalize_execution_attempt(
                attempt_id,
                attempt_status="verified_ok" if verified else "unverified",
                executed=True,
                verified=bool(verified),
                after_state=after_state,
                ha_context_id=ha_context_id,
                error=None if verified else "Trạng thái sau thực thi chưa khớp kỳ vọng",
            )
        if evaluation_id and self._memory is not None and hasattr(self._memory, "update_decision_evaluation_lifecycle"):
            await self._memory.update_decision_evaluation_lifecycle(
                evaluation_id,
                verdict="success" if verified else "unverified",
                action_success=True,
                verified=bool(verified),
                latest_attempt_id=attempt_id,
                lifecycle_kind="executed",
                note="Xác minh trạng thái khớp kỳ vọng" if verified else "Trạng thái sau thực thi chưa khớp kỳ vọng",
            )

        logger.info(
            "Action executed [%s -> %s] | before=%s after=%s verified=%s",
            action.full_service,
            action.entity_id,
            before_state,
            after_state,
            verified,
        )
        self._emit_audit(
            action,
            stage="VERIFY",
            verification_status="VERIFIED" if verified else "UNVERIFIED",
            trace_id=trace_id,
            policy_decision=policy_reason,
            ha_result={"before_state": before_state, "after_state": after_state, "ha_context_id": ha_context_id},
        )
        return ActionExecutionResult(
            allowed=True,
            executed=True,
            verified=verified,
            policy_reason=policy_reason,
            error=None if verified else "Trạng thái sau thực thi chưa khớp kỳ vọng",
            entity_id=action.entity_id,
            service=action.full_service,
            before_state=before_state,
            after_state=after_state,
            timestamp=time.time(),
            data=dict(action.data or {}),
            reason=action.reason,
            trace_id=trace_id,
            action_id=action_id,
            attempt_id=attempt_id,
            evaluation_id=evaluation_id,
            ha_context_id=ha_context_id,
        )

    async def _verify_entity_state(
        self,
        action: ProposedAction,
        before_obj: dict[str, Any] | None = None,
    ) -> tuple[bool, str | None]:
        assert action.entity_id is not None
        if action.domain == "cover":
            timeout = self._verify_cover_timeout
        elif action.domain == "fan":
            timeout = self._verify_fan_timeout
        else:
            timeout = self._verify_timeout
        poll_interval = max(self._verify_poll, 1.0) if (action.domain in ("cover", "fan") and self._verify_timeout >= 1.0) else self._verify_poll
        deadline = time.time() + timeout
        last_state: str | None = None

        # Special verification for cover.open_cover / close_cover:
        # Motorized curtains may take 10-25s to flip state directly closed<->open OR update current_position first.
        if action.domain == "cover" and action.service in ("open_cover", "close_cover"):
            acceptable_states = {"open", "opening"} if action.service == "open_cover" else {"closed", "closing"}
            before_pos_raw = ((before_obj or {}).get("attributes") or {}).get("current_position")
            try:
                before_pos = float(before_pos_raw) if before_pos_raw is not None else None
            except (TypeError, ValueError):
                before_pos = None

            while time.time() <= deadline:
                try:
                    st = await self._ha.get_state(action.entity_id)
                    await self._context.update_state(action.entity_id, st)
                    last_state = st.get("state")
                    if last_state in acceptable_states:
                        return True, last_state
                    pos_raw = (st.get("attributes") or {}).get("current_position")
                    if pos_raw is not None:
                        try:
                            pos = float(pos_raw)
                            if action.service == "open_cover" and (
                                pos >= 95.0 or (before_pos is not None and pos >= before_pos + 5.0)
                            ):
                                return True, f"open ({int(round(pos))}%)"
                            if action.service == "close_cover" and (
                                pos <= 5.0 or (before_pos is not None and pos <= before_pos - 5.0)
                            ):
                                return True, f"closed ({int(round(pos))}%)"
                        except (TypeError, ValueError):
                            pass
                except Exception as exc:
                    logger.debug("Verify cover poll error for %s: %s", action.entity_id, exc)
                await asyncio.sleep(poll_interval)
            return False, last_state

        # Special verification for climate.set_temperature: verify attributes.temperature
        if action.domain == "climate" and action.service == "set_temperature" and "temperature" in action.data:
            target_temp = float(action.data["temperature"])
            while time.time() <= deadline:
                try:
                    st = await self._ha.get_state(action.entity_id)
                    await self._context.update_state(action.entity_id, st)
                    actual = (st.get("attributes") or {}).get("temperature")
                    last_state = f"{actual}°C" if actual is not None else st.get("state")
                    if actual is not None and abs(float(actual) - target_temp) <= 0.15:
                        return True, f"{float(actual):.1f}°C"
                except Exception as exc:
                    logger.debug("Verify temp poll error for %s: %s", action.entity_id, exc)
                await asyncio.sleep(self._verify_poll)
            return False, last_state

        # Special verification for fan.set_percentage: verify attributes.percentage (6-speed step rounding)
        if action.domain == "fan" and action.service == "set_percentage" and "percentage" in action.data:
            target_pct = float(action.data["percentage"])
            while time.time() <= deadline:
                try:
                    st = await self._ha.get_state(action.entity_id)
                    await self._context.update_state(action.entity_id, st)
                    attrs = st.get("attributes") or {}
                    actual = attrs.get("percentage")
                    step = float(attrs.get("percentage_step") or 16.6667)
                    if actual is not None:
                        lvl = int(round(float(actual) / step))
                        last_state = f"mức {lvl} ({int(round(float(actual)))}%)"
                        if abs(float(actual) - target_pct) <= 10.0:
                            return True, last_state
                except Exception as exc:
                    logger.debug("Verify fan speed poll error for %s: %s", action.entity_id, exc)
                await asyncio.sleep(self._verify_poll)
            return False, last_state

        # Special verification for vacuum.*: Xiaomi/Viomi/Roborock vacuums may take 8-18s to wake
        # from dock and transition through starting/sweeping/cleaning or returning/docked.
        if action.domain == "vacuum":
            vac_timeout = max(self._verify_timeout, 20.0) if self._verify_timeout >= 1.0 else self._verify_timeout
            vac_poll = max(self._verify_poll, 1.0) if self._verify_timeout >= 1.0 else self._verify_poll
            vac_deadline = time.time() + vac_timeout
            if action.service in ("start", "clean_spot", "resume"):
                acceptable = {"cleaning", "starting", "sweeping", "mopping", "on"}
            elif action.service == "return_to_base":
                acceptable = {"returning", "docked"}
            elif action.service in ("pause", "stop"):
                acceptable = {"paused", "idle", "docked"}
            else:
                acceptable = set()
            while time.time() <= vac_deadline:
                try:
                    st = await self._ha.get_state(action.entity_id)
                    if not isinstance(st, dict):
                        last_state = None
                    else:
                        await self._context.update_state(action.entity_id, st)
                        last_state = str(st.get("state") or "").strip().lower() or None
                        if last_state in ("unavailable", "unknown"):
                            return False, last_state
                        if last_state is not None and (not acceptable or last_state in acceptable):
                            return True, last_state
                except Exception as exc:
                    logger.debug("Verify vacuum poll error for %s: %s", action.entity_id, exc)
                await asyncio.sleep(vac_poll)
            return False, last_state

        expected = action.expected_state or self._infer_expected_state(action)
        while time.time() <= deadline:
            try:
                st = await self._ha.get_state(action.entity_id)
                await self._context.update_state(action.entity_id, st)
                last_state = st.get("state")
                if expected is None or last_state == expected:
                    return True, last_state
            except Exception as exc:
                logger.debug("Verify poll error for %s: %s", action.entity_id, exc)
            await asyncio.sleep(self._verify_poll)

        return (expected is None), last_state

    @staticmethod
    def _format_exc(exc: Exception) -> str:
        """Return a non-empty, diagnostic error string even for silent httpx timeout exceptions."""
        name = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            body = (exc.response.text or "").strip().replace("\n", " ")[:180]
            return f"HTTP {exc.response.status_code} ({name}): {body}" if body else f"HTTP {exc.response.status_code} ({name})"
        msg = str(exc).strip()
        return f"{name}: {msg}" if msg else name

    @staticmethod
    def _extract_display_state(action: ProposedAction, state_obj: dict[str, Any] | None) -> str | None:
        if not state_obj:
            return None
        if action.domain == "climate" and action.service == "set_temperature":
            temp = (state_obj.get("attributes") or {}).get("temperature")
            if temp is not None:
                try:
                    return f"{float(temp):.1f}°C"
                except (TypeError, ValueError):
                    pass
        if action.domain == "fan" and action.service == "set_percentage":
            attrs = state_obj.get("attributes") or {}
            pct = attrs.get("percentage")
            if pct is not None:
                try:
                    pct_f = float(pct)
                    step = float(attrs.get("percentage_step") or 16.6667)
                    lvl = int(round(pct_f / step)) if step > 0 else 0
                    return f"mức {lvl} ({int(round(pct_f))}%)"
                except (TypeError, ValueError):
                    pass
        return state_obj.get("state")

    @staticmethod
    def _infer_expected_state(action: ProposedAction) -> str | None:
        if action.service == "turn_on":
            return "on"
        if action.service == "turn_off":
            return "off"
        if action.service == "open_cover":
            return "open"
        if action.service == "close_cover":
            return "closed"
        if action.domain == "climate" and action.service == "set_hvac_mode":
            return action.data.get("hvac_mode")
        return None

    async def _record_result(self, action: ProposedAction, res: ActionExecutionResult) -> None:
        rec = res.to_dict()
        rec["manager"] = action.manager
        rec["reason"] = action.reason
        if not rec.get("data") and action.data:
            rec["data"] = dict(action.data)
        self._context.record_action(rec)
        if self._memory is not None:
            await self._memory.log_action(rec)
        if self._notifier is not None:
            await self._notifier.report_action(rec)
