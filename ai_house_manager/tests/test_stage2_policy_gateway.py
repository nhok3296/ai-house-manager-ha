"""Stage 2 tests: PolicyEngine safety invariants, mode gating, limits, and ActionGateway verification."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from house_manager.config import load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from tests.helpers_gate import bind_test_gate, gate_execute


class FakeHAClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.states: dict[str, dict[str, Any]] = {
            "light.phong_khach": {"entity_id": "light.phong_khach", "state": "off", "attributes": {}},
        }

    async def call_service(self, domain: str, service: str, service_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        data = service_data or {}
        self.calls.append((domain, service, data))
        eid = data.get("entity_id")
        if eid and eid in self.states:
            if service == "turn_on":
                self.states[eid]["state"] = "on"
            elif service == "turn_off":
                self.states[eid]["state"] = "off"
        return []

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        return self.states[entity_id]


def _load_policies() -> dict[str, Any]:
    return load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")


def test_policy_blocks_forbidden_domains_and_protected_entities() -> None:
    pe = PolicyEngine(_load_policies(), {"min_safe_soc_pct": 15})

    # Forbidden modbus write
    d1 = pe.validate_action(
        ProposedAction(domain="modbus", service="write_register", data={"address": 8474, "value": 0}),
        mode="full_auto",
    )
    assert not d1.allowed

    # Forbidden lock unlock
    d2 = pe.validate_action(
        ProposedAction(domain="lock", service="unlock", entity_id="lock.cua_chinh"),
        mode="full_auto",
    )
    assert not d2.allowed

    # Forbidden automation disable
    d3 = pe.validate_action(
        ProposedAction(domain="automation", service="turn_off", entity_id="automation.giam_dong_xa"),
        mode="full_auto",
    )
    assert not d3.allowed

    # Readonly blocks everything
    d4 = pe.validate_action(
        ProposedAction(domain="light", service="turn_on", entity_id="light.phong_khach"),
        mode="readonly",
    )
    assert not d4.allowed


def test_policy_enforces_climate_limits_and_energy_stress() -> None:
    pe = PolicyEngine(_load_policies(), {"min_safe_soc_pct": 15})

    # Temperature below 23°C blocked
    d_cold = pe.validate_action(
        ProposedAction(domain="climate", service="set_temperature", entity_id="climate.phong_ngu", data={"temperature": 18}),
        mode="full_auto",
    )
    assert not d_cold.allowed

    # Temperature 26°C allowed
    d_ok = pe.validate_action(
        ProposedAction(domain="climate", service="set_temperature", entity_id="climate.phong_ngu", data={"temperature": 26}),
        mode="full_auto",
    )
    assert d_ok.allowed

    # Energy stressed blocks turning on climate
    stressed_ctx = {"energy": [{"entity_id": "sensor.inverter_battery", "state": "12"}]}
    d_stress = pe.validate_action(
        ProposedAction(domain="climate", service="turn_on", entity_id="climate.phong_ngu"),
        mode="full_auto",
        context_snapshot=stressed_ctx,
    )
    assert not d_stress.allowed


@pytest.mark.asyncio
async def test_action_gateway_executes_and_verifies_light_in_stage2() -> None:
    pe = PolicyEngine(_load_policies(), {"min_safe_soc_pct": 15})
    ctx = ContextEngine()
    ctx.load_all_states([{"entity_id": "light.phong_khach", "state": "off", "attributes": {}}])
    fake_ha = FakeHAClient()
    gw = ActionGateway(fake_ha, pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)
    gate = bind_test_gate(gw)

    results = await gate_execute(
        gate,
        [
            ProposedAction(domain="light", service="turn_on", entity_id="light.phong_khach", reason="Test", manager="api_gateway"),
            ProposedAction(domain="modbus", service="write_register", data={"address": 8474, "value": 0}, manager="api_gateway"),
        ],
        mode="stage2_basic",
        server_origin="user_direct_ui",
    )
    assert len(results) == 2
    assert results[0].allowed and results[0].executed and results[0].verified
    assert results[0].after_state == "on"
    assert not results[1].allowed and not results[1].executed
    assert len(fake_ha.calls) == 1
