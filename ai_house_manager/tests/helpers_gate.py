"""Shared Phase 1.2 test helpers for binding and executing via SingleAutonomyGate.

All tests MUST execute ActionGateway through a real bound SingleAutonomyGate —
NEVER forging tokens and NEVER bypassing ActionGateway capability identity checks.
"""

from __future__ import annotations

from typing import Any

from house_manager.engines.action_gateway import ActionExecutionResult, ActionGateway
from house_manager.engines.autonomy_gate import SingleAutonomyGate
from house_manager.engines.policy_engine import ProposedAction


def bind_test_gate(gateway: ActionGateway, supervisor: Any | None = None) -> SingleAutonomyGate:
    """Bind a real SingleAutonomyGate to a standalone ActionGateway in unit tests."""
    return SingleAutonomyGate.bind_to_gateway(supervisor, gateway)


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
    """Dispatch actions through a bound SingleAutonomyGate and return ActionExecutionResult list."""
    out = await gate.dispatch(
        actions,
        server_origin=server_origin,
        summary=summary,
        mode=mode,
        context_overrides=context_overrides,
        ai_meta=ai_meta,
        plan_id=plan_id,
        skip_context_guard=skip_context_guard,
    )
    return list(out["exec_results"])
