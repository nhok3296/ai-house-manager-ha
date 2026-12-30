"""Phase 1.2 — Single Autonomy Gate (Sole Authorized Execution Gate).

Strict architectural guarantees (V3.1.2):
1. Sole entry point for ALL Home Assistant control executions, approved actions, and rollbacks.
2. Bound 1-to-1 to ActionGateway via object-identity capability token (`bind_to_gateway`).
   Token is NEVER exposed via logs, status dicts, ToolRegistry, context, serialization, or API.
3. Enforces server-stamped `command_origin`, PolicyEngine 3x4x4 autonomy matrix,
   Action-Demand DataQualityEvaluator, and Contextual Protection Guards before any HA call.
4. `execute_approved()` executes ONLY the immutable SQLite `approved_payload_json` after
   re-verifying SHA-256 hash AND re-checking live Kill Switch, Mode, Policy, DataQuality,
   and Context Drift at approval time (zero replacement payload allowed).
5. `execute_rollback()` re-checks live Kill Switch, Mode, Policy, and live state integrity
   before calling `ActionGateway.rollback_entity()` / `rollback_plan()`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Mapping

from house_manager.engines.action_gateway import (
    ActionExecutionResult,
    ActionGateway,
    _GateExecutionToken,
)
from house_manager.engines.context_model import DataQualityEvaluator
from house_manager.engines.policy_engine import (
    NOTIFICATION_ONLY_DOMAINS,
    VALID_COMMAND_ORIGINS,
    ProposedAction,
    infer_server_command_origin,
    normalize_autonomy_mode,
)

logger = logging.getLogger(__name__)

_RISK_RANK: dict[str, int] = {
    "SAFE_AUTO": 1,
    "COMFORT_CONDITIONAL": 2,
    "SENSITIVE_CONFIRM": 3,
    "FORBIDDEN": 4,
}

# Private module-internal sentinel: prevents callers from forging OriginGrant capabilities.
_ORIGIN_GRANT_MINT_KEY = object()

# Strict allowlists binding each elevated origin to ONLY its authorized internal manager tags.
DIRECT_UI_ALLOWED_MANAGERS: frozenset[str] = frozenset({"api_gateway", "user_direct_ui", "rollback"})
PRESET_RULE_ALLOWED_MANAGERS: frozenset[str] = frozenset(
    {
        "security_vision_deterrent",
        "security_deterrent_auto_off",
        "butler_room_away",
        "butler_camera_occupancy",
        "butler_away",
        "butler_curtain",
        "butler_morning_ac",
        "butler_robot",
        "butler_custom",
    }
)
CHAT_ALLOWED_MANAGERS: frozenset[str] = frozenset({"butler_chat"})
ELEVATED_ORIGINS: frozenset[str] = frozenset({"user_direct_ui", "user_preset_rule", "chat_ai_extracted"})


class OriginSpoofingError(PermissionError):
    """Raised when a caller attempts to forge or escalate server_origin without a valid OriginGrant."""


class OriginGrant:
    """Non-forgeable, non-serializable capability token binding a trusted subsystem to ONE exact
    server_origin and its allowlisted manager tags on a specific SingleAutonomyGate instance."""

    __slots__ = ("_gate_ref", "_origin", "_allowed_managers", "_label")

    def __init__(
        self,
        _mint_key: object = None,
        *,
        gate: Any = None,
        origin: str = "",
        allowed_managers: frozenset[str] | None = None,
        label: str = "",
    ) -> None:
        if _mint_key is not _ORIGIN_GRANT_MINT_KEY:
            raise TypeError("OriginGrant chỉ được cấp phát nội bộ bởi SingleAutonomyGate.")
        if origin not in VALID_COMMAND_ORIGINS:
            raise ValueError(f"OriginGrant origin không hợp lệ: {origin!r}")
        self._gate_ref = gate
        self._origin = origin
        self._allowed_managers = allowed_managers
        self._label = label or origin

    @property
    def origin(self) -> str:
        return self._origin

    @property
    def allowed_managers(self) -> frozenset[str] | None:
        return self._allowed_managers

    def __repr__(self) -> str:
        return f"<OriginGrant origin={self._origin!r} [REDACTED]>"

    def __str__(self) -> str:
        return f"<OriginGrant origin={self._origin!r} [REDACTED]>"

    def __reduce__(self) -> Any:
        raise TypeError("OriginGrant không được phép serialize")

    def __copy__(self) -> Any:
        raise TypeError("OriginGrant không được phép sao chép")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("OriginGrant không được phép sao chép")


class SingleAutonomyGate:
    """Sole authorized capability-bound gate controlling all ActionGateway executions."""

    def __init__(
        self,
        supervisor: Any | None,
        action_gateway: ActionGateway,
        *,
        _token: _GateExecutionToken,
    ) -> None:
        if not isinstance(_token, _GateExecutionToken):
            raise TypeError(
                "SingleAutonomyGate chỉ được khởi tạo qua SingleAutonomyGate.bind_to_gateway()."
            )
        self._sup = supervisor
        self._gateway = action_gateway
        self._token = _token  # Private capability; NEVER log, serialize, or return!
        self._origin_grants_issued: bool = False
        self._stats: dict[str, int] = {
            "dispatch_calls": 0,
            "approved_calls": 0,
            "rollback_calls": 0,
            "executed_actions": 0,
            "queued_approvals": 0,
            "blocked_by_policy": 0,
            "blocked_by_data_quality": 0,
            "blocked_by_context": 0,
            "blocked_by_hash_mismatch": 0,
            "blocked_origin_spoofing": 0,
            "rollback_blocked": 0,
        }
        self._origin_counts: dict[str, int] = {}
        self._manager_counts: dict[str, int] = {}

    def issue_origin_grants(self) -> dict[str, OriginGrant]:
        """One-shot issuance of capability-bound OriginGrant tokens for trusted wiring (Supervisor.__init__)."""
        if self._origin_grants_issued:
            raise RuntimeError(
                "OriginGrant đã được cấp phát trước đó cho SingleAutonomyGate này — từ chối cấp lần hai."
            )
        self._origin_grants_issued = True
        return {
            "user_direct_ui": OriginGrant(
                _ORIGIN_GRANT_MINT_KEY,
                gate=self,
                origin="user_direct_ui",
                allowed_managers=DIRECT_UI_ALLOWED_MANAGERS,
                label="trusted_ui_direct",
            ),
            "user_preset_rule": OriginGrant(
                _ORIGIN_GRANT_MINT_KEY,
                gate=self,
                origin="user_preset_rule",
                allowed_managers=PRESET_RULE_ALLOWED_MANAGERS,
                label="trusted_preset_rule",
            ),
            "chat_ai_extracted": OriginGrant(
                _ORIGIN_GRANT_MINT_KEY,
                gate=self,
                origin="chat_ai_extracted",
                allowed_managers=CHAT_ALLOWED_MANAGERS,
                label="trusted_chat_ai",
            ),
            "ai_proactive": OriginGrant(
                _ORIGIN_GRANT_MINT_KEY,
                gate=self,
                origin="ai_proactive",
                allowed_managers=None,
                label="ai_proactive_floor",
            ),
        }

    def _validate_origin_authority(
        self,
        server_origin: str,
        origin_grant: OriginGrant | None,
        actions: list[ProposedAction],
    ) -> str:
        """Strictly prevent callers from spoofing elevated server_origin strings or smuggling unauthorized managers."""
        if server_origin not in VALID_COMMAND_ORIGINS:
            self._stats["blocked_origin_spoofing"] += 1
            raise OriginSpoofingError(f"server_origin không hợp lệ: {server_origin!r}")

        if origin_grant is not None:
            if not isinstance(origin_grant, OriginGrant) or origin_grant._gate_ref is not self:
                self._stats["blocked_origin_spoofing"] += 1
                raise OriginSpoofingError(
                    "Bị chặn: OriginGrant giả mạo hoặc không thuộc SingleAutonomyGate này."
                )
            if origin_grant._origin != server_origin:
                self._stats["blocked_origin_spoofing"] += 1
                raise OriginSpoofingError(
                    f"Bị chặn nâng quyền: OriginGrant '{origin_grant._origin}' không khớp server_origin='{server_origin}'."
                )

        if server_origin in ELEVATED_ORIGINS:
            if origin_grant is None:
                self._stats["blocked_origin_spoofing"] += 1
                raise OriginSpoofingError(
                    f"Bị chặn giả mạo quyền: server_origin='{server_origin}' bắt buộc có OriginGrant hợp lệ từ hệ thống tin cậy."
                )
            allowed_mgrs = origin_grant._allowed_managers
            if allowed_mgrs is not None:
                for act in actions:
                    mgr = (act.manager or "").strip().lower()
                    if mgr not in allowed_mgrs:
                        self._stats["blocked_origin_spoofing"] += 1
                        raise OriginSpoofingError(
                            f"Bị chặn giả mạo quyền: manager='{act.manager}' không được phép sử dụng "
                            f"server_origin='{server_origin}'."
                        )

        return server_origin

    @classmethod
    def bind_to_gateway(
        cls,
        supervisor: Any | None,
        action_gateway: ActionGateway,
    ) -> "SingleAutonomyGate":
        """Bind strictly ONE SingleAutonomyGate to ActionGateway via one-shot capability identity."""
        return action_gateway.bind_single_gate(
            lambda tok: cls(supervisor, action_gateway, _token=tok)
        )

    def __repr__(self) -> str:
        return f"<SingleAutonomyGate bound={self._gateway.is_gate_bound}>"

    def get_stats(self) -> dict[str, Any]:
        """Return redacted runtime statistics proving all executions traverse SingleAutonomyGate."""
        return {
            "bound": self._gateway.is_gate_bound,
            "counts": dict(self._stats),
            "by_origin": dict(self._origin_counts),
            "by_manager": dict(self._manager_counts),
        }

    # ------------------------------------------------------------------
    # Internal Helpers (Never Leak _token)
    # ------------------------------------------------------------------
    def _is_ha_transport_connected(
        self,
        context_overrides: dict[str, Any] | None = None,
    ) -> bool:
        if isinstance(context_overrides, dict) and context_overrides.get("ha_connected") is False:
            return False
        if self._sup is None:
            return True
        if bool(getattr(self._sup, "_ha_sync_failed", False)):
            return False
        ws = getattr(self._sup, "ha_ws", None)
        if ws is not None and not bool(getattr(ws, "connected", True)):
            return False
        lfs = getattr(self._gateway._context, "last_full_sync", 0.0)
        lfs_val = float(lfs() if callable(lfs) else lfs)
        return bool(
            getattr(self._sup, "_last_ha_sync_ok", False)
            or lfs_val > 0.0
        )

    def _live_home_state(
        self,
        home_state: dict[str, Any] | None = None,
        *,
        context_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ha_conn = self._is_ha_transport_connected(context_overrides=context_overrides)
        if home_state is not None:
            if (home_state.get("data_freshness") or {}).get("ha_connected") is ha_conn:
                return home_state
            hs_copy = dict(home_state)
            fresh = dict(home_state.get("data_freshness") or {})
            fresh["ha_connected"] = ha_conn
            hs_copy["data_freshness"] = fresh
            return hs_copy
        if self._sup is not None:
            return self._gateway._context.build_home_state(
                room_guests=getattr(getattr(self._sup, "utilities", None), "_room_guests", None),
                ha_connected=ha_conn,
                energy_limits=(getattr(getattr(self._sup, "config", None), "settings", None) or {}).get("energy_limits"),
            )
        return self._gateway._context.build_home_state(ha_connected=ha_conn)

    def _live_situational_context(self, hs: dict[str, Any]) -> dict[str, Any] | None:
        cm = getattr(self._sup, "context_model", None) if self._sup is not None else None
        if cm is not None and hasattr(cm, "build_context"):
            return cm.build_context(home_state=hs)
        return None

    def _evaluate_data_quality(
        self,
        action: ProposedAction,
        hs: dict[str, Any],
        sit_ctx: dict[str, Any] | None,
        *,
        server_origin: str,
        decision_type: str = "",
    ) -> Any:
        cm = getattr(self._sup, "context_model", None) if self._sup is not None else None
        if cm is not None and sit_ctx is not None:
            return cm.evaluate_action_data_quality(
                action,
                sit_ctx,
                server_origin=server_origin,
                decision_type=decision_type,
            )
        dq = DataQualityEvaluator.evaluate(hs, self._gateway._context.build_snapshot())
        return DataQualityEvaluator.evaluate_for_action(
            action,
            dq,
            sit_ctx or {},
            all_states=self._gateway._context.get_all_states(),
            server_origin=server_origin,
            decision_type=decision_type,
        )

    def _build_context_digest(
        self,
        actions: list[ProposedAction],
        hs: dict[str, Any],
        sit_ctx: dict[str, Any] | None,
        decision_type: str = "",
    ) -> dict[str, Any]:
        inf = (sit_ctx or {}).get("inferred_context") or {}
        room_sits = inf.get("room_situations") or {}
        cm = getattr(self._sup, "context_model", None) if self._sup is not None else None
        target_rooms: dict[str, Any] = {}
        for act in actions:
            if not act.entity_id:
                continue
            rid = cm._entity_to_room_id(act.entity_id) if (cm is not None and hasattr(cm, "_entity_to_room_id")) else None
            if rid and rid in room_sits:
                rs = room_sits[rid]
                target_rooms[rid] = {
                    "occupancy_status": rs.get("occupancy_status"),
                    "guest_protected": bool(rs.get("guest_protected")),
                    "likely_returning": bool(rs.get("likely_returning")),
                }
        return {
            "captured_at": time.time(),
            "decision_type": decision_type,
            "ha_connected": bool((hs.get("data_freshness") or {}).get("ha_connected", True)),
            "household_mode": inf.get("household_mode"),
            "sleeping_state": inf.get("sleeping_state"),
            "guest_present": bool(inf.get("guest_present", False)),
            "guest_rooms": list(inf.get("guest_rooms") or []),
            "target_rooms": target_rooms,
        }

    def _make_blocked_result(
        self,
        action: ProposedAction,
        reason: str,
        *,
        trace_id: str | None = None,
        action_id: str | None = None,
        ai_meta: dict[str, Any] | None = None,
    ) -> ActionExecutionResult:
        before_obj = self._gateway._context.get_state(action.entity_id) if action.entity_id else None
        before_state = ActionGateway._extract_display_state(action, before_obj)
        meta = ai_meta if isinstance(ai_meta, dict) else {}
        ai_prov = str(meta.get("provider") or meta.get("provider_used") or "").strip()
        ai_mod = str(meta.get("model") or meta.get("model_used") or "").strip()
        ai_fb: bool | None = (
            bool(meta["used_fallback"])
            if "used_fallback" in meta and meta.get("used_fallback") is not None
            else (False if ai_prov else None)
        )
        return ActionExecutionResult(
            allowed=False,
            executed=False,
            verified=False,
            policy_reason=reason,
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
            action_id=action_id,
        )

    # ------------------------------------------------------------------
    # 1. Governed Dispatch (ALL Direct/AI/Chat/Manager/Utility Flows)
    # ------------------------------------------------------------------
    async def dispatch(
        self,
        actions: list[ProposedAction],
        *,
        server_origin: str = "ai_proactive",
        origin_grant: OriginGrant | None = None,
        summary: str,
        reason: str = "",
        plan_id: str | None = None,
        trace_id: str | None = None,
        ai_meta: dict[str, Any] | None = None,
        context_overrides: dict[str, Any] | None = None,
        home_state: dict[str, Any] | None = None,
        decision_type: str = "",
        mode: str | None = None,
        skip_context_guard: bool = False,
    ) -> dict[str, Any]:
        """Single Autonomy Gate dispatch: verifies OriginGrant anti-spoofing, stamps server_origin,
        and checks Policy + Action-Demand DataQuality + Context."""
        eff_origin = self._validate_origin_authority(server_origin, origin_grant, actions)

        eff_trace_id = trace_id or f"trc_{uuid.uuid4().hex[:12]}"
        eff_mode = mode if mode is not None else (self._sup.current_mode if self._sup is not None else "readonly")
        self._stats["dispatch_calls"] += 1
        self._origin_counts[eff_origin] = self._origin_counts.get(eff_origin, 0) + 1

        hs = self._live_home_state(home_state, context_overrides=context_overrides)
        ctx_eng = getattr(self._gateway, "_context", None) or getattr(self._gateway, "_ctx", None)
        if ctx_eng is not None and any((a.domain or "").strip().lower() == "cover" for a in actions):
            cdc = hs.setdefault("cover_device_classes", {})
            if isinstance(cdc, dict):
                for a in actions:
                    if (a.domain or "").strip().lower() == "cover" and a.entity_id:
                        st_obj = ctx_eng.get_state(a.entity_id)
                        if isinstance(st_obj, dict):
                            dc = (st_obj.get("attributes") or {}).get("device_class")
                            if dc is not None:
                                cdc[a.entity_id] = str(dc).strip().lower()
        sit_ctx = self._live_situational_context(hs)
        cm = getattr(self._sup, "context_model", None) if self._sup is not None else None
        policy = self._gateway._policy

        to_execute: list[tuple[ProposedAction, str, str | None]] = []
        to_approve: list[tuple[ProposedAction, str]] = []
        to_deny_policy: list[tuple[ProposedAction, str, str | None]] = []
        pre_blocked: list[ActionExecutionResult] = []
        highest_approval_risk = "SAFE_AUTO"
        mem = getattr(self._gateway, "_memory", None)
        can_eval = mem is not None and hasattr(mem, "create_decision_evaluation")

        async def _create_eval(
            action_obj: ProposedAction,
            act_id_val: str,
            *,
            lifecycle_kind: str,
            verdict: str,
            action_success: bool | None,
            verified: bool | None,
            rationale_text: str,
        ) -> str | None:
            if not can_eval:
                return None
            return await mem.create_decision_evaluation(
                {
                    "trace_id": eff_trace_id,
                    "action_id": act_id_val,
                    "entity_id": action_obj.entity_id,
                    "action_service": action_obj.full_service,
                    "decision_type": decision_type or (action_obj.manager or "general"),
                    "command_origin": eff_origin,
                    "trigger_source": action_obj.manager or eff_origin,
                    "lifecycle_kind": lifecycle_kind,
                    "expected_state": action_obj.expected_state,
                    "rationale": rationale_text or action_obj.reason or summary,
                    "action_success": action_success,
                    "verified": verified,
                    "verdict": verdict,
                }
            )

        for act in actions:
            act_id = f"act_{uuid.uuid4().hex[:10]}"
            mgr = (act.manager or "unknown").strip().lower()
            self._manager_counts[mgr] = self._manager_counts.get(mgr, 0) + 1

            # Stamp server_origin strictly in Python server code (never trusting LLM/client origin!)
            act.command_origin = eff_origin
            aut = policy.evaluate_autonomy(
                act,
                mode=eff_mode,
                context_snapshot=hs,
                server_origin=eff_origin,
            )
            if aut.outcome == "deny":
                self._stats["blocked_by_policy"] += 1
                ev_id = await _create_eval(
                    act,
                    act_id,
                    lifecycle_kind="blocked_before_exec",
                    verdict="blocked_safe",
                    action_success=False,
                    verified=False,
                    rationale_text=aut.reason,
                )
                to_deny_policy.append((act, act_id, ev_id))
                continue

            dom = act.domain.strip().lower()
            if dom not in NOTIFICATION_ONLY_DOMAINS:
                # Action-Demand DataQuality check (ONLY for domains required by THIS action)
                dq_verdict = self._evaluate_data_quality(
                    act,
                    hs,
                    sit_ctx,
                    server_origin=eff_origin,
                    decision_type=decision_type,
                )
                if not dq_verdict.allowed:
                    # Preserve canonical PolicyEngine message for missing/unavailable targets when executing
                    missing_tags = set(dq_verdict.missing_data or ())
                    if any(
                        t.startswith("missing_target:") or t.startswith("unreadable_target:")
                        for t in missing_tags
                    ):
                        self._stats["blocked_by_data_quality"] += 1
                        ev_id = await _create_eval(
                            act,
                            act_id,
                            lifecycle_kind="blocked_before_exec",
                            verdict="blocked_safe",
                            action_success=False,
                            verified=False,
                            rationale_text=dq_verdict.reason,
                        )
                        to_deny_policy.append((act, act_id, ev_id))
                        continue
                    self._stats["blocked_by_data_quality"] += 1
                    ev_id = await _create_eval(
                        act,
                        act_id,
                        lifecycle_kind="blocked_before_exec",
                        verdict="blocked_safe",
                        action_success=False,
                        verified=False,
                        rationale_text=dq_verdict.reason,
                    )
                    res_dq = self._make_blocked_result(
                        act,
                        dq_verdict.reason,
                        trace_id=eff_trace_id,
                        action_id=act_id,
                        ai_meta=ai_meta,
                    )
                    res_dq.evaluation_id = ev_id
                    await self._gateway._record_result(act, res_dq)
                    pre_blocked.append(res_dq)
                    continue

                # Contextual Guard check (guest protection, likely returning, OFF != turn_on)
                if not skip_context_guard and cm is not None and sit_ctx is not None:
                    ctx_verdict = cm.evaluate_action_context(act, sit_ctx, server_origin=eff_origin)
                    if not ctx_verdict.allowed:
                        self._stats["blocked_by_context"] += 1
                        ev_id = await _create_eval(
                            act,
                            act_id,
                            lifecycle_kind="blocked_before_exec",
                            verdict="blocked_safe",
                            action_success=False,
                            verified=False,
                            rationale_text=ctx_verdict.reason_vi,
                        )
                        res_ctx = self._make_blocked_result(
                            act,
                            ctx_verdict.reason_vi,
                            trace_id=eff_trace_id,
                            action_id=act_id,
                            ai_meta=ai_meta,
                        )
                        res_ctx.evaluation_id = ev_id
                        await self._gateway._record_result(act, res_ctx)
                        pre_blocked.append(res_ctx)
                        continue

            if aut.outcome == "execute":
                ev_id = await _create_eval(
                    act,
                    act_id,
                    lifecycle_kind="executed",
                    verdict="in_progress",
                    action_success=None,
                    verified=None,
                    rationale_text=act.reason or summary,
                )
                to_execute.append((act, act_id, ev_id))
            else:
                await _create_eval(
                    act,
                    act_id,
                    lifecycle_kind="pending_approval",
                    verdict="pending_approval",
                    action_success=None,
                    verified=None,
                    rationale_text=act.reason or summary,
                )
                to_approve.append((act, act_id))
                if _RISK_RANK.get(aut.risk_tier, 1) > _RISK_RANK.get(highest_approval_risk, 1):
                    highest_approval_risk = aut.risk_tier

        gateway_results: list[ActionExecutionResult] = []
        run_triples = to_execute + to_deny_policy
        merged_overrides = dict(context_overrides or {})
        if self._sup is not None and getattr(self._sup, "_ha_sync_failed", False):
            merged_overrides["ha_connected"] = False
        if isinstance(hs.get("rooms"), dict):
            merged_overrides.setdefault("rooms", hs["rooms"])

        if run_triples:
            run_actions = [a for a, _, _ in run_triples]
            run_ids = [aid for _, aid, _ in run_triples]
            run_eval_ids = [eid for _, _, eid in run_triples]
            if len(run_actions) > 5:
                gateway_results = await self._gateway.execute_plan_paced(
                    run_actions,
                    mode=eff_mode,
                    batch_size=5,
                    context_overrides=merged_overrides,
                    ai_meta=ai_meta,
                    plan_id=plan_id,
                    _gate_token=self._token,
                    _caller_gate=self,
                    trace_id=eff_trace_id,
                    action_ids=run_ids,
                    evaluation_ids=run_eval_ids,
                    attempt_kind="direct_execute",
                )
            else:
                gateway_results = await self._gateway.execute_plan(
                    run_actions,
                    mode=eff_mode,
                    context_overrides=merged_overrides,
                    ai_meta=ai_meta,
                    plan_id=plan_id,
                    _gate_token=self._token,
                    _caller_gate=self,
                    trace_id=eff_trace_id,
                    action_ids=run_ids,
                    evaluation_ids=run_eval_ids,
                    attempt_kind="direct_execute",
                )
            self._stats["executed_actions"] += sum(1 for r in gateway_results if r.allowed and r.executed)

        exec_results = pre_blocked + gateway_results

        pending_approval: dict[str, Any] | None = None
        if to_approve:
            approve_actions = [a for a, _ in to_approve]
            approve_action_ids = [aid for _, aid in to_approve]
            aq = getattr(self._sup, "approval_queue", None) if self._sup is not None else None
            if aq is None:
                # Fail closed if ApprovalQueue is missing
                for act, aid in to_approve:
                    res_no_aq = self._make_blocked_result(
                        act,
                        "Hành động cần người dùng duyệt nhưng ApprovalQueue chưa khả dụng (fail-closed).",
                        trace_id=eff_trace_id,
                        action_id=aid,
                        ai_meta=ai_meta,
                    )
                    await self._gateway._record_result(act, res_no_aq)
                    exec_results.append(res_no_aq)
            else:
                ctx_digest = self._build_context_digest(approve_actions, hs, sit_ctx, decision_type=decision_type)
                pending_approval = await aq.enqueue(
                    approve_actions,
                    command_origin=eff_origin,
                    risk_tier=highest_approval_risk,
                    summary=summary,
                    reason=reason,
                    plan_id=plan_id,
                    ai_meta=ai_meta,
                    context_digest=ctx_digest,
                    trace_id=eff_trace_id,
                    action_ids=approve_action_ids,
                )
                self._stats["queued_approvals"] += 1

        return {
            "trace_id": eff_trace_id,
            "exec_results": exec_results,
            "pending_approval": pending_approval,
        }

    # ------------------------------------------------------------------
    # 2. Approved Execution (ONLY Immutable SQLite Payload, Live Re-Check)
    # ------------------------------------------------------------------
    async def execute_approved(
        self,
        approval_record: Mapping[str, Any],
        *,
        mode: str,
        resolved_by: str = "user",
    ) -> dict[str, Any]:
        """Re-verify immutable SHA-256 payload and live Kill Switch/Mode/Policy/DataQuality/Context,
        then execute strictly via capability-bound ActionGateway. NEVER accepts replacement actions."""
        self._stats["approved_calls"] += 1
        trace_id = str(approval_record.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}")

        # 2a. Verify immutable payload JSON & SHA-256 hash INSIDE Gate
        raw_payload = approval_record.get("approved_payload_json")
        stored_hash = approval_record.get("payload_hash")
        if (
            not isinstance(raw_payload, str)
            or not raw_payload.strip()
            or not isinstance(stored_hash, str)
            or not stored_hash.strip()
        ):
            self._stats["blocked_by_hash_mismatch"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "legacy_missing_hash",
                "note": "Từ chối thực thi: bản ghi duyệt thiếu approved_payload_json hoặc payload_hash hợp lệ.",
                "execution": [],
                "trace_id": trace_id,
            }

        computed_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(computed_hash, stored_hash.strip()):
            self._stats["blocked_by_hash_mismatch"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "note": "Từ chối thực thi: mã băm SHA-256 của payload duyệt không khớp (phát hiện thay đổi trái phép).",
                "execution": [],
                "trace_id": trace_id,
            }

        try:
            payload_obj = json.loads(raw_payload)
        except (TypeError, ValueError):
            self._stats["blocked_by_hash_mismatch"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "note": "Từ chối thực thi: approved_payload_json không phải JSON hợp lệ.",
                "execution": [],
                "trace_id": trace_id,
            }

        raw_actions = payload_obj.get("actions") if isinstance(payload_obj, dict) else None
        if not isinstance(raw_actions, list) or not raw_actions:
            self._stats["blocked_by_hash_mismatch"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "note": "Từ chối thực thi: danh sách hành động trong payload đã duyệt rỗng hoặc không hợp lệ.",
                "execution": [],
                "trace_id": trace_id,
            }

        payload_origin = str(payload_obj.get("command_origin") or "").strip()
        row_origin = str(approval_record.get("command_origin") or "").strip()
        if payload_origin and row_origin and payload_origin != row_origin:
            self._stats["blocked_by_hash_mismatch"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_hash_mismatch",
                "note": "Từ chối thực thi: command_origin trong bản ghi không khớp payload đã duyệt.",
                "execution": [],
                "trace_id": trace_id,
            }
        eff_origin = payload_origin or row_origin

        # Reconstruct ProposedAction objects + preserved action_ids STRICTLY from verified immutable payload
        actions_with_ids: list[tuple[ProposedAction, str]] = []
        for a in raw_actions:
            if not isinstance(a, dict) or not a.get("domain") or not a.get("service"):
                self._stats["blocked_by_hash_mismatch"] += 1
                return {
                    "ok": False,
                    "status": "blocked",
                    "resolution_code": "blocked_hash_mismatch",
                    "note": "Từ chối thực thi: phần tử hành động trong payload duyệt bị lỗi định dạng.",
                    "execution": [],
                    "trace_id": trace_id,
                }
            act_origin = eff_origin or infer_server_command_origin(str(a.get("manager") or ""))
            preserved_aid = str(a.get("action_id") or f"act_{uuid.uuid4().hex[:10]}").strip()
            actions_with_ids.append(
                (
                    ProposedAction(
                        domain=str(a["domain"]),
                        service=str(a["service"]),
                        entity_id=a.get("entity_id"),
                        data={k: v for k, v in dict(a.get("data") or {}).items() if not str(k).startswith("_")},
                        reason=str(a.get("reason") or payload_obj.get("summary") or approval_record.get("summary") or ""),
                        manager=str(a.get("manager") or "api_gateway"),
                        expected_state=a.get("expected_state"),
                        command_origin=act_origin,
                    ),
                    preserved_aid,
                )
            )

        # 2b. Mandatory LIVE Kill Switch & OBSERVE mode re-check at approval time
        policy = self._gateway._policy
        if policy.kill_switch_active:
            self._stats["blocked_by_policy"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_live_gate",
                "note": "Kill Switch khẩn cấp đang BẬT — từ chối thực thi đề xuất đã duyệt",
                "execution": [],
                "trace_id": trace_id,
            }
        if normalize_autonomy_mode(mode) == "OBSERVE":
            self._stats["blocked_by_policy"] += 1
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_live_gate",
                "note": "Chế độ Quan sát (OBSERVE) không cho phép thực thi đề xuất đã duyệt",
                "execution": [],
                "trace_id": trace_id,
            }

        # 2c. Live HomeState, DataQuality, Context Drift & Policy re-validation at approval time
        hs = self._live_home_state()
        sit_ctx = self._live_situational_context(hs)
        cm = getattr(self._sup, "context_model", None) if self._sup is not None else None
        ctx_digest = approval_record.get("context_digest") or {}
        decision_type = str(ctx_digest.get("decision_type") or "") if isinstance(ctx_digest, dict) else ""
        ai_meta = approval_record.get("ai_meta") if isinstance(approval_record.get("ai_meta"), dict) else {}

        approved_to_run: list[tuple[ProposedAction, str, str | None]] = []
        blocked_live: list[ActionExecutionResult] = []
        inf = (sit_ctx or {}).get("inferred_context") or {}
        room_sits = inf.get("room_situations") or {}
        mem = getattr(self._gateway, "_memory", None)
        can_eval = mem is not None and hasattr(mem, "get_evaluation_by_action") and hasattr(mem, "create_decision_evaluation")

        async def _resolve_or_create_eval(action_obj: ProposedAction, act_id_val: str, act_origin_val: str) -> str | None:
            if not can_eval:
                return None
            existing_ev = await mem.get_evaluation_by_action(act_id_val)
            if existing_ev is not None:
                return str(existing_ev["evaluation_id"])
            return await mem.create_decision_evaluation(
                {
                    "trace_id": trace_id,
                    "action_id": act_id_val,
                    "entity_id": action_obj.entity_id,
                    "action_service": action_obj.full_service,
                    "decision_type": decision_type or (action_obj.manager or "approval"),
                    "command_origin": act_origin_val,
                    "trigger_source": "approval_queue",
                    "lifecycle_kind": "pending_approval",
                    "expected_state": action_obj.expected_state,
                    "rationale": action_obj.reason or str(approval_record.get("summary") or ""),
                    "action_success": None,
                    "verified": None,
                    "verdict": "pending_approval",
                }
            )

        for act, act_id in actions_with_ids:
            mgr = (act.manager or "unknown").strip().lower()
            self._manager_counts[mgr] = self._manager_counts.get(mgr, 0) + 1
            act_origin = act.command_origin or infer_server_command_origin(mgr)
            ev_id = await _resolve_or_create_eval(act, act_id, act_origin)

            # Re-check FORBIDDEN invariants / Kill Switch / Mode
            aut = policy.evaluate_autonomy(
                act,
                mode=mode,
                context_snapshot=hs,
                server_origin=act_origin,
                is_user_approved=True,
            )
            if aut.outcome == "deny":
                self._stats["blocked_by_policy"] += 1
                res_b = self._make_blocked_result(act, aut.reason, trace_id=trace_id, action_id=act_id, ai_meta=ai_meta)
                res_b.evaluation_id = ev_id
                if ev_id and hasattr(mem, "update_decision_evaluation_lifecycle"):
                    await mem.update_decision_evaluation_lifecycle(
                        ev_id, verdict="blocked_safe", action_success=False, verified=False, note=aut.reason
                    )
                await self._gateway._record_result(act, res_b)
                blocked_live.append(res_b)
                continue

            dom = act.domain.strip().lower()
            if dom not in NOTIFICATION_ONLY_DOMAINS:
                # Live Action-Demand DataQuality re-check at approval time:
                # Since the user explicitly approved, verify transport + readable target entity
                # (and energy domain for energy_load_shed), while live Context Drift below still
                # protects against guest arrival / newly occupied rooms for ai_proactive proposals!
                dq_origin = "user_direct_ui" if decision_type != "energy_load_shed" else act_origin
                dq_verdict = self._evaluate_data_quality(
                    act,
                    hs,
                    sit_ctx,
                    server_origin=dq_origin,
                    decision_type=decision_type,
                )
                if not dq_verdict.allowed:
                    self._stats["blocked_by_data_quality"] += 1
                    dq_note = f"Kiểm tra lại lúc duyệt: {dq_verdict.reason}"
                    res_dq = self._make_blocked_result(
                        act,
                        dq_note,
                        trace_id=trace_id,
                        action_id=act_id,
                        ai_meta=ai_meta,
                    )
                    res_dq.evaluation_id = ev_id
                    if ev_id and hasattr(mem, "update_decision_evaluation_lifecycle"):
                        await mem.update_decision_evaluation_lifecycle(
                            ev_id, verdict="blocked_safe", action_success=False, verified=False, note=dq_note
                        )
                    await self._gateway._record_result(act, res_dq)
                    blocked_live.append(res_dq)
                    continue

                # Live Context Drift re-check for AI-proposed actions (e.g. guest arrived or room now occupied!)
                if act_origin == "ai_proactive" and cm is not None and sit_ctx is not None:
                    ctx_verdict = cm.evaluate_action_context(act, sit_ctx, server_origin=act_origin)
                    if not ctx_verdict.allowed:
                        self._stats["blocked_by_context"] += 1
                        ctx_note = f"Ngữ cảnh đã thay đổi lúc duyệt: {ctx_verdict.reason_vi}"
                        res_ctx = self._make_blocked_result(
                            act,
                            ctx_note,
                            trace_id=trace_id,
                            action_id=act_id,
                            ai_meta=ai_meta,
                        )
                        res_ctx.evaluation_id = ev_id
                        if ev_id and hasattr(mem, "update_decision_evaluation_lifecycle"):
                            await mem.update_decision_evaluation_lifecycle(
                                ev_id, verdict="blocked_safe", action_success=False, verified=False, note=ctx_note
                            )
                        await self._gateway._record_result(act, res_ctx)
                        blocked_live.append(res_ctx)
                        continue
                    if act.domain in ("climate", "fan", "light") and act.service == "turn_off" and act.entity_id:
                        rid = cm._entity_to_room_id(act.entity_id)
                        rs = room_sits.get(rid) if rid else None
                        if isinstance(rs, dict) and rs.get("occupancy_status") == "occupied":
                            self._stats["blocked_by_context"] += 1
                            occ_note = (
                                f"Ngữ cảnh đã thay đổi lúc duyệt: phòng {rs.get('name')} hiện đã có người, "
                                f"từ chối tắt {act.entity_id}."
                            )
                            res_occ = self._make_blocked_result(
                                act,
                                occ_note,
                                trace_id=trace_id,
                                action_id=act_id,
                                ai_meta=ai_meta,
                            )
                            res_occ.evaluation_id = ev_id
                            if ev_id and hasattr(mem, "update_decision_evaluation_lifecycle"):
                                await mem.update_decision_evaluation_lifecycle(
                                    ev_id, verdict="blocked_safe", action_success=False, verified=False, note=occ_note
                                )
                            await self._gateway._record_result(act, res_occ)
                            blocked_live.append(res_occ)
                            continue

            approved_to_run.append((act, act_id, ev_id))

        if not approved_to_run:
            exec_dicts = [r.to_dict() for r in blocked_live]
            note = blocked_live[0].policy_reason if blocked_live else "Đề xuất bị chặn khi kiểm tra lại qua Gate."
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_live_gate",
                "note": note,
                "execution": exec_dicts,
                "trace_id": trace_id,
            }

        # 2d. Execute strictly through capability-bound ActionGateway
        run_actions = [a for a, _, _ in approved_to_run]
        run_ids = [aid for _, aid, _ in approved_to_run]
        run_eval_ids = [eid for _, _, eid in approved_to_run]
        plan_id = payload_obj.get("plan_id") or approval_record.get("plan_id")
        approval_id_val = str(approval_record.get("id") or "") or None
        merged_overrides: dict[str, Any] = {}
        if self._sup is not None and getattr(self._sup, "_ha_sync_failed", False):
            merged_overrides["ha_connected"] = False
        if isinstance(hs.get("rooms"), dict):
            merged_overrides["rooms"] = hs["rooms"]

        if len(run_actions) > 5:
            gw_res = await self._gateway.execute_plan_paced(
                run_actions,
                mode=mode,
                batch_size=5,
                context_overrides=merged_overrides or None,
                ai_meta=ai_meta,
                is_user_approved=True,
                plan_id=plan_id,
                _gate_token=self._token,
                _caller_gate=self,
                trace_id=trace_id,
                action_ids=run_ids,
                evaluation_ids=run_eval_ids,
                attempt_kind="approved_execute",
                approval_id=approval_id_val,
                payload_hash=stored_hash.strip(),
            )
        else:
            gw_res = await self._gateway.execute_plan(
                run_actions,
                mode=mode,
                context_overrides=merged_overrides or None,
                ai_meta=ai_meta,
                is_user_approved=True,
                plan_id=plan_id,
                _gate_token=self._token,
                _caller_gate=self,
                trace_id=trace_id,
                action_ids=run_ids,
                evaluation_ids=run_eval_ids,
                attempt_kind="approved_execute",
                approval_id=approval_id_val,
                payload_hash=stored_hash.strip(),
            )

        all_res = blocked_live + gw_res
        self._stats["executed_actions"] += sum(1 for r in gw_res if r.allowed and r.executed)
        exec_dicts = [r.to_dict() for r in all_res]
        any_executed = any(r.allowed and r.executed for r in all_res)
        all_blocked = bool(all_res) and all(not r.allowed for r in all_res)

        if all_blocked:
            return {
                "ok": False,
                "status": "blocked",
                "resolution_code": "blocked_live_gate",
                "note": all_res[0].policy_reason,
                "execution": exec_dicts,
                "trace_id": trace_id,
            }
        if any_executed or not all_res:
            return {
                "ok": True,
                "status": "approved",
                "resolution_code": "approved_ok",
                "note": "Đã duyệt, kiểm tra lại qua SingleAutonomyGate và thực thi thành công",
                "execution": exec_dicts,
                "trace_id": trace_id,
            }
        first_err = next((r.error for r in all_res if r.error), None)
        return {
            "ok": False,
            "status": "failed",
            "resolution_code": "execution_failed",
            "note": f"Duyệt nhưng thực thi thất bại{f': {first_err}' if first_err else ''}",
            "execution": exec_dicts,
            "trace_id": trace_id,
        }

    # ------------------------------------------------------------------
    # 3. Governed Rollback (Re-checks Kill Switch, Mode, Policy & Live State)
    # ------------------------------------------------------------------
    async def execute_rollback(
        self,
        entity_id: str | None = None,
        *,
        plan_id: str | None = None,
        mode: str | None = None,
        verify_unchanged: bool = True,
        max_age_sec: float | None = 3600.0,
        trace_id: str | None = None,
    ) -> ActionExecutionResult | list[ActionExecutionResult] | None:
        """Governed rollback for a single entity or multi-step plan through capability-bound ActionGateway."""
        self._stats["rollback_calls"] += 1
        eff_mode = mode if mode is not None else (self._sup.current_mode if self._sup is not None else "readonly")
        eff_trace_id = trace_id or f"trc_{uuid.uuid4().hex[:12]}"
        policy = self._gateway._policy

        if entity_id is None and plan_id is None:
            raise ValueError("execute_rollback yêu cầu entity_id hoặc plan_id.")

        # Re-check Kill Switch & OBSERVE mode live before any rollback
        if policy.kill_switch_active:
            self._stats["rollback_blocked"] += 1
            blocked_res = ActionExecutionResult(
                allowed=False,
                executed=False,
                verified=False,
                policy_reason="Kill Switch khẩn cấp đang BẬT — từ chối thực hiện rollback.",
                error=None,
                entity_id=entity_id,
                service="rollback",
                before_state=None,
                after_state=None,
                timestamp=time.time(),
                reason="Rollback bị chặn bởi Kill Switch",
                trace_id=eff_trace_id,
            )
            return [blocked_res] if plan_id is not None and entity_id is None else blocked_res

        if normalize_autonomy_mode(eff_mode) == "OBSERVE":
            self._stats["rollback_blocked"] += 1
            blocked_res = ActionExecutionResult(
                allowed=False,
                executed=False,
                verified=False,
                policy_reason="Chế độ Quan sát (OBSERVE) không cho phép thực hiện rollback.",
                error=None,
                entity_id=entity_id,
                service="rollback",
                before_state=None,
                after_state=None,
                timestamp=time.time(),
                reason="Rollback bị chặn trong chế độ OBSERVE",
                trace_id=eff_trace_id,
            )
            return [blocked_res] if plan_id is not None and entity_id is None else blocked_res

        if plan_id is not None and entity_id is None:
            results = await self._gateway.rollback_plan(
                plan_id,
                mode=eff_mode,
                _gate_token=self._token,
                _caller_gate=self,
                verify_unchanged=verify_unchanged,
                max_age_sec=max_age_sec,
                trace_id=eff_trace_id,
            )
            self._stats["executed_actions"] += sum(1 for r in results if r.allowed and r.executed)
            self._stats["rollback_blocked"] += sum(1 for r in results if not r.allowed)
            return results

        assert entity_id is not None
        res = await self._gateway.rollback_entity(
            entity_id,
            mode=eff_mode,
            _gate_token=self._token,
            _caller_gate=self,
            verify_unchanged=verify_unchanged,
            max_age_sec=max_age_sec,
            trace_id=eff_trace_id,
        )
        if res is not None:
            if res.allowed and res.executed:
                self._stats["executed_actions"] += 1
            elif not res.allowed:
                self._stats["rollback_blocked"] += 1
        return res
