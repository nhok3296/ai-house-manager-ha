"""Tests for Stage 4: 3-level Autonomy Matrix (OBSERVE/SUGGEST/AUTO × 4 risks × 4 origins incl. A3) & ApprovalQueue."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction, normalize_autonomy_mode
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


def test_autonomy_matrix_3x4x4_including_a3_and_origin_anti_spoofing() -> None:
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["approved_entities"]["switches"] = ["switch.ct_nuocnong"]
    pe = PolicyEngine(policies)

    light_act = ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="home_manager")
    deterrent_act = ProposedAction(domain="light", service="turn_on", entity_id="light.den_cong", manager="security_vision_deterrent")
    away_act = ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_away")
    chat_act = ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")
    preset_sensitive_default = ProposedAction(domain="switch", service="turn_on", entity_id="switch.ct_nuocnong", manager="butler_custom", auto_confirm=False)
    preset_sensitive_optin = ProposedAction(domain="switch", service="turn_on", entity_id="switch.ct_nuocnong", manager="butler_custom", auto_confirm=True)
    ai_sensitive = ProposedAction(domain="switch", service="turn_off", entity_id="switch.ct_nuocnong", manager="energy_manager")
    forbidden_act = ProposedAction(domain="lock", service="unlock", entity_id="lock.main_door", manager="api_gateway")

    # Mode alias mapping
    assert normalize_autonomy_mode("readonly") == "OBSERVE"
    assert normalize_autonomy_mode("stage2_basic") == "SUGGEST"
    assert normalize_autonomy_mode("full_auto") == "AUTO"

    # OBSERVE denies ALL device actions regardless of origin
    for act in (light_act, deterrent_act, away_act, chat_act, preset_sensitive_optin):
        assert pe.evaluate_autonomy(act, mode="OBSERVE").outcome == "deny"

    # FORBIDDEN denied in ALL modes including AUTO
    for m in ("OBSERVE", "SUGGEST", "AUTO"):
        assert pe.evaluate_autonomy(forbidden_act, mode=m, server_origin="user_direct_ui").outcome == "deny"

    # SUGGEST: A1 preset rules (deterrent light & away shutoff) & direct UI SAFE_AUTO run immediately;
    #          A3 preset SENSITIVE_CONFIRM, B1 chat_ai_extracted, and B2/B3 ai_proactive MUST require approval!
    assert pe.evaluate_autonomy(deterrent_act, mode="SUGGEST").outcome == "execute"
    assert pe.evaluate_autonomy(away_act, mode="SUGGEST").outcome == "execute"
    assert pe.evaluate_autonomy(light_act, mode="SUGGEST", server_origin="user_direct_ui").outcome == "execute"
    assert pe.evaluate_autonomy(chat_act, mode="SUGGEST").outcome == "require_approval"
    assert pe.evaluate_autonomy(light_act, mode="SUGGEST").outcome == "require_approval"
    assert pe.evaluate_autonomy(preset_sensitive_default, mode="SUGGEST").outcome == "require_approval"
    assert pe.evaluate_autonomy(preset_sensitive_optin, mode="SUGGEST").outcome == "require_approval"

    # Spoofing attempt: LLM sets untrusted action.command_origin = "user_direct_ui" on manager="butler_chat" -> IGNORED!
    spoofed = ProposedAction(
        domain="light",
        service="turn_off",
        entity_id="light.pk",
        manager="butler_chat",
        command_origin="user_direct_ui",
    )
    dec_spoof = pe.evaluate_autonomy(spoofed, mode="SUGGEST")
    assert dec_spoof.command_origin == "chat_ai_extracted"
    assert dec_spoof.outcome == "require_approval"

    # AUTO: A1/B1/B2 run, A3 requires approval unless explicit auto_confirm=True, B3 AI SENSITIVE_CONFIRM ALWAYS requires approval!
    assert pe.evaluate_autonomy(chat_act, mode="AUTO").outcome == "execute"
    assert pe.evaluate_autonomy(light_act, mode="AUTO").outcome == "execute"
    assert pe.evaluate_autonomy(preset_sensitive_default, mode="AUTO").outcome == "require_approval"
    assert pe.evaluate_autonomy(preset_sensitive_optin, mode="AUTO").outcome == "execute"
    assert pe.evaluate_autonomy(ai_sensitive, mode="AUTO").outcome == "require_approval"


@pytest.mark.asyncio
async def test_approval_queue_ttl_expiry_live_revalidation_kill_switch_and_reject(tmp_path: Path, monkeypatch) -> None:
    ha_states: dict[str, dict[str, Any]] = {
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "light.bep": {"entity_id": "light.bep", "state": "on", "attributes": {"friendly_name": "Đèn bếp"}},
    }
    service_calls: list[tuple[str, str, str | None]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            eid = json.loads(request.content.decode("utf-8") or "{}").get("entity_id")
            service_calls.append((dom, srv, eid))
            if eid in ha_states:
                ha_states[eid] = {**ha_states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states[eid])
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))

    cfg_dir = tmp_path / "cfg_apr"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine(house_profile={})
    ctx.load_all_states(list(ha_states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "apr.db")
    await mem.initialize()

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    brain = AIBrain()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem)  # type: ignore[arg-type]
    sup.set_mode("SUGGEST")  # maps cleanly to stage2_basic!
    assert sup.current_mode == "stage2_basic" and sup.autonomy_mode == "SUGGEST"

    try:
        # 1. In SUGGEST mode, Chat command queues into ApprovalQueue instead of executing immediately!
        async def _fake_chat(msg, hctx, history=None):
            return {
                "reply": "Em tắt đèn phòng khách nhé!",
                "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
                "verify_camera": None,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": False,
                "latency_ms": 10,
                "error": None,
            }

        monkeypatch.setattr(brain, "chat_butler", _fake_chat)
        chat_res = await sup.chat_with_butler("Tắt đèn phòng khách")
        assert chat_res["pending_approval"] is not None
        assert ha_states["light.pk"]["state"] == "on"
        assert len(service_calls) == 0
        apr_id = chat_res["pending_approval"]["id"]

        # 2. Turning ON Kill Switch BEFORE user clicks Approve -> MANDATORY live re-validation BLOCKS execution!
        await sup.set_kill_switch(True, reason="Sự cố điện")
        blk = await sup.approval_queue.approve(apr_id, mode=sup.current_mode)
        assert blk["ok"] is False and blk["status"] == "blocked"
        assert ha_states["light.pk"]["state"] == "on"
        assert len(service_calls) == 0

        # 3. Turn OFF Kill Switch, enqueue fresh item -> Approve executes & verifies cleanly!
        await sup.set_kill_switch(False)
        item2 = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="ai_proactive")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn phòng khách đang trống",
            ttl_sec=1800,
        )
        ok_res = await sup.approval_queue.approve(item2["id"], mode=sup.current_mode)
        assert ok_res["ok"] is True and ok_res["status"] == "approved"
        assert ha_states["light.pk"]["state"] == "off"

        # 4. Expired item (past TTL) -> refused & marked 'expired'!
        now = time.time()
        item_exp = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="ai_proactive")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Đề xuất cũ",
            ttl_sec=60,
            now_ts=now - 120.0,
        )
        exp_res = await sup.approval_queue.approve(item_exp["id"], mode=sup.current_mode, now_ts=now)
        assert exp_res["ok"] is False and exp_res["status"] == "expired"
        assert ha_states["light.bep"]["state"] == "on"

        # 5. Reject item records rejection cleanly
        item_rej = await sup.approval_queue.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.bep", manager="ai_proactive")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn bếp",
        )
        rej_res = await sup.approval_queue.reject(item_rej["id"], reason="Đang nấu ăn")
        assert rej_res["ok"] is True and rej_res["status"] == "rejected"
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
