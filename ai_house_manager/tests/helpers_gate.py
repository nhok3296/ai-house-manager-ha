"""Shared Phase 1.2 test helpers for binding and executing via SingleAutonomyGate.

All tests MUST execute ActionGateway through a real bound SingleAutonomyGate and authentic
one-shot OriginGrants — NEVER forging tokens or spoofing server_origin privileges.
"""

from __future__ import annotations

from typing import Any
from weakref import WeakKeyDictionary

from house_manager.engines.action_gateway import ActionExecutionResult, ActionGateway
from house_manager.engines.autonomy_gate import OriginGrant, SingleAutonomyGate
from house_manager.engines.policy_engine import ProposedAction

# Store one-shot OriginGrants minted for standalone unit-test gates (when no Supervisor exists)
_STANDALONE_GRANTS: WeakKeyDictionary[SingleAutonomyGate, dict[str, OriginGrant]] = WeakKeyDictionary()


def bind_test_gate(gateway: ActionGateway, supervisor: Any | None = None) -> SingleAutonomyGate:
    """Bind a real SingleAutonomyGate and mint its one-shot OriginGrants for standalone unit tests."""
    gate = SingleAutonomyGate.bind_to_gateway(supervisor, gateway)
    if supervisor is None:
        _STANDALONE_GRANTS[gate] = gate.issue_origin_grants()
    return gate


def _resolve_test_grant(gate: SingleAutonomyGate, server_origin: str) -> OriginGrant | None:
    if server_origin == "ai_proactive":
        return None
    grants = _STANDALONE_GRANTS.get(gate)
    if grants is not None:
        return grants.get(server_origin)
    sup = getattr(gate, "_sup", None)
    if sup is not None:
        return {
            "user_direct_ui": getattr(sup, "_ui_origin_grant", None),
            "user_preset_rule": getattr(sup, "_preset_origin_grant", None),
            "chat_ai_extracted": getattr(sup, "_chat_origin_grant", None),
            "ai_proactive": getattr(sup, "_ai_origin_grant", None),
        }.get(server_origin)
    return None


async def gate_execute(
    gate: SingleAutonomyGate,
    actions: list[ProposedAction],
    *,
    mode: str,
    server_origin: str = "user_direct_ui",
    summary: str = "test_action",
    context_overrides: dict[str, Any] | None = None,
    ai_meta: dict[str, Any] | None = None,
    plan_id: str | None = None,
    skip_context_guard: bool = True,
) -> list[ActionExecutionResult]:
    """Dispatch actions through a bound SingleAutonomyGate using its authentic OriginGrant."""
    grant = _resolve_test_grant(gate, server_origin)
    out = await gate.dispatch(
        actions,
        server_origin=server_origin,
        origin_grant=grant,
        summary=summary,
        mode=mode,
        context_overrides=context_overrides,
        ai_meta=ai_meta,
        plan_id=plan_id,
        skip_context_guard=skip_context_guard,
    )
    return list(out["exec_results"])
