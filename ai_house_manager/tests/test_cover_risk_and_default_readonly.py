"""Việc 3 — Cover Risk Classification (Gates/Garages vs Curtains) & Default Readonly Mode Tests."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


def test_default_mode_is_readonly_in_manifests() -> None:
    cfg = yaml.safe_load((ADDON_ROOT / "config.yaml").read_text(encoding="utf-8"))
    settings = yaml.safe_load((ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["mode"] == "readonly"
    assert settings["app"]["default_mode"] == "readonly"


@pytest.mark.asyncio
async def test_cover_gate_requires_approval_while_curtain_and_approved_curtains_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policies = yaml.safe_load((ADDON_ROOT / "config" / "policies.yaml").read_text(encoding="utf-8"))
    policies.setdefault("approved_entities", {})["curtains"] = ["cover.rem_khai_bao_tay"]

    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "cover.cong_chinh", "state": "closed", "attributes": {"friendly_name": "Cổng chính"}},
            {
                "entity_id": "cover.cua_cuon",
                "state": "closed",
                "attributes": {"friendly_name": "Cửa cuốn", "device_class": "garage"},
            },
            {
                "entity_id": "cover.rem_nguyen",
                "state": "closed",
                "attributes": {"friendly_name": "Rèm Nguyễn", "device_class": "curtain"},
            },
            {
                "entity_id": "cover.rem_khai_bao_tay",
                "state": "closed",
                "attributes": {"friendly_name": "Rèm khai báo tay"},
            },
        ]
    )
    snap = ctx.build_snapshot()
    pe = PolicyEngine(policies)

    # 1. Gate & garage & unknown device_class -> SENSITIVE_CONFIRM
    assert pe.classify_action_risk(ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh"), snap) == "SENSITIVE_CONFIRM"
    assert pe.classify_action_risk(ProposedAction(domain="cover", service="open_cover", entity_id="cover.cua_cuon"), snap) == "SENSITIVE_CONFIRM"

    # 2. Curtain device_class & approved_entities.curtains -> COMFORT_CONDITIONAL
    assert pe.classify_action_risk(ProposedAction(domain="cover", service="open_cover", entity_id="cover.rem_nguyen"), snap) == "COMFORT_CONDITIONAL"
    assert pe.classify_action_risk(ProposedAction(domain="cover", service="close_cover", entity_id="cover.rem_khai_bao_tay"), snap) == "COMFORT_CONDITIONAL"

    # 3. Full Auto mode: chat/AI opening cover.cong_chinh -> MUST enter ApprovalQueue (0 HA calls)
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class _DummyHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None):
            calls.append((domain, service, dict(data or {})))
            return []

        async def get_state(self, entity_id: str):
            return {"entity_id": entity_id, "state": "open", "attributes": {}}

    try:
        sup.set_mode("full_auto")
        sup.action_gateway._ha = _DummyHA()  # type: ignore[assignment]
        sup.context_engine.load_all_states(
            [
                {"entity_id": "cover.cong_chinh", "state": "closed", "attributes": {"friendly_name": "Cổng chính"}},
                {
                    "entity_id": "cover.rem_nguyen",
                    "state": "closed",
                    "attributes": {"friendly_name": "Rèm Nguyễn", "device_class": "curtain"},
                },
            ]
        )
        sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]

        out_gate = await sup.autonomy_gate.dispatch(
            [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", manager="butler_chat")],
            mode="full_auto",
            server_origin="chat_ai_extracted",
            origin_grant=sup._chat_origin_grant,
            summary="Mở cổng chính",
        )
        assert out_gate["pending_approval"] is not None
        assert out_gate["exec_results"] == []
        assert len(calls) == 0

        # 4. Scheduled curtain routine (user_preset_rule) on curtain -> runs immediately!
        out_curtain = await sup.autonomy_gate.dispatch(
            [ProposedAction(domain="cover", service="open_cover", entity_id="cover.rem_nguyen", manager="butler_curtain")],
            mode="full_auto",
            server_origin="user_preset_rule",
            origin_grant=sup._preset_origin_grant,
            summary="Mở rèm sáng",
        )
        assert out_curtain["pending_approval"] is None
        assert len(calls) == 1
        assert calls[0][0] == "cover" and calls[0][1] == "open_cover"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
