"""Tests for Stage 3 – Commit 2: 5-layer MemoryEngine, FTS5 + LIKE fallback, chat persistence, and persistent rollback."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.ha.rest_client import HARestClient


@pytest.mark.asyncio
async def test_memory_5_layers_fts5_fallback_dedup_expiry_and_restart_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "mem5.db"
    mem = MemoryEngine(db_path)
    await mem.initialize()
    try:
        # 1. Short-term memory with TTL
        mem.record_short_term("observation", "Pin giảm nhanh lúc trưa", entity_id="sensor.inverter_battery", ttl_sec=60)
        st = mem.get_short_term(limit=5)
        assert len(st) == 1 and "Pin giảm" in st[0]["summary"]

        # 2. Conversation memory
        await mem.log_chat_message("user", "Buổi tối đặt điều hòa phòng Nguyễn 27°C nhé")
        await mem.log_chat_message("assistant", "Dạ em đã ghi nhớ sở thích 27°C buổi tối phòng Nguyễn ạ.")
        hist = await mem.get_chat_history(limit=10)
        assert len(hist) == 2 and hist[0]["role"] == "user" and hist[1]["role"] == "assistant"

        # 3. Episodic memory + dedup + multi-day decision/anomaly recall
        now = time.time()
        two_days_ago = now - (2 * 86400.0)
        five_days_ago = now - (5 * 86400.0)
        ep1 = await mem.log_episode(
            "action_outcome",
            "Tăng điều hòa phòng Nguyễn lên 27°C để tiết kiệm điện",
            entity_id="climate.ac_nguyen",
            room_id="phong_ngu_nguyen",
            outcome="verified",
            ts=two_days_ago,
        )
        # Identical episode within 60s dedup window -> returns same id, no duplicate!
        ep_dup = await mem.log_episode(
            "action_outcome",
            "Tăng điều hòa phòng Nguyễn lên 27°C để tiết kiệm điện",
            entity_id="climate.ac_nguyen",
            room_id="phong_ngu_nguyen",
            outcome="verified",
            ts=two_days_ago + 10.0,
        )
        assert ep1 == ep_dup

        await mem.log_decision(
            {"manager": "home_manager", "summary": "Hôm kia đã tăng điều hòa phòng Nguyễn từ 25°C lên 27°C", "risk_level": "low", "no_action_needed": False},
            ts=two_days_ago,
        )
        await mem.log_anomaly("energy", "high", "Mất điện lưới đột ngột buổi chiều", ts=five_days_ago)

        # 4. Semantic memory: upsert deduplication, update, and expiry/forgetting
        await mem.upsert_semantic(
            "pref:phong_ngu_nguyen:evening:climate_temp",
            "user_preference",
            "phong_ngu_nguyen",
            "Buổi tối đặt điều hòa phòng Nguyễn 26°C",
            confidence=0.8,
        )
        await mem.upsert_semantic(
            "pref:phong_ngu_nguyen:evening:climate_temp",
            "user_preference",
            "phong_ngu_nguyen",
            "Buổi tối đặt điều hòa phòng Nguyễn 27°C",
            confidence=0.95,
        )
        await mem.upsert_semantic(
            "temp:expired_fact",
            "temporary",
            "house",
            "Khách tới chơi hôm qua",
            expires_at=now - 100.0,
        )
        sems = await mem.get_semantic_memories(active_only=True)
        assert len(sems) == 1
        assert "27°C" in sems[0]["content"] and sems[0]["confidence"] == 0.95

        # 5. Procedural memory: tracks success/reject and auto-disables repeatedly rejected rules
        await mem.upsert_procedural("rule:rain_close_window", "Trời mưa to", "Nhắc đóng cửa sổ tầng 2", success_delta=3)
        await mem.upsert_procedural("rule:bad_habit", "Buổi tối", "Tắt quạt khi có người", reject_delta=3)
        procs = await mem.get_procedural_memories(active_only=True)
        assert [p["pattern_key"] for p in procs] == ["rule:rain_close_window"]

        # 6. FTS5 search & LIKE fallback search BOTH recall multi-day decisions & semantic prefs!
        hits_fts = await mem.search_memories("phòng Nguyễn điều hòa 27", limit=10)
        assert len(hits_fts) >= 2
        assert any(h["layer"] == "semantic" and "27°C" in h["summary"] for h in hits_fts)
        assert any(h["layer"] == "episodic" and "Nguyễn" in h["summary"] for h in hits_fts)

        hits_like = await mem.search_memories("phòng Nguyễn 27", limit=10, force_like_fallback=True)
        assert any(h["layer"] == "semantic" and "27°C" in h["summary"] for h in hits_like)
        assert any(h["layer"] == "episodic" and "Nguyễn" in h["summary"] for h in hits_like)

        # Time-windowed query for "hôm kia" (between -2.5d and -1.5d)
        hits_2d = await mem.search_memories(
            "phòng Nguyễn",
            layers=["episodic"],
            start_ts=now - (2.5 * 86400.0),
            end_ts=now - (1.5 * 86400.0),
            limit=5,
        )
        assert len(hits_2d) >= 1 and all("Mất điện" not in h["summary"] for h in hits_2d)
    finally:
        await mem.close()

    # 7. Simulate full restart -> conversation history & semantic memory persist cleanly!
    mem2 = MemoryEngine(db_path)
    await mem2.initialize()
    try:
        hist2 = await mem2.get_chat_history(limit=10)
        assert len(hist2) == 2
        sems2 = await mem2.get_semantic_memories(active_only=True)
        assert len(sems2) == 1 and "27°C" in sems2[0]["content"]
        assert await mem2.forget_semantic("pref:phong_ngu_nguyen:evening:climate_temp") is True
        assert await mem2.get_semantic_memories(active_only=True) == []
    finally:
        await mem2.close()


@pytest.mark.asyncio
async def test_persistent_rollback_snapshot_survives_restart(tmp_path: Path) -> None:
    import json

    db_path = tmp_path / "rb.db"
    ha_states: dict[str, dict[str, Any]] = {
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
    }

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            eid = json.loads(request.content.decode("utf-8") or "{}").get("entity_id")
            if eid in ha_states:
                ha_states[eid] = {**ha_states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states[eid])
        return httpx.Response(404, json={})

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0

    mem1 = MemoryEngine(db_path)
    await mem1.initialize()
    ha1 = HARestClient("http://ha.local:8123", "tok")
    ha1._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    ctx1 = ContextEngine(house_profile={})
    ctx1.load_all_states(list(ha_states.values()))
    from tests.helpers_gate import bind_test_gate, gate_execute

    gw1 = ActionGateway(ha1, PolicyEngine(policies), ctx1, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gw1.attach_memory(mem1)
    gate1 = bind_test_gate(gw1)
    try:
        res = await gate_execute(
            gate1,
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            mode="full_auto",
            server_origin="chat_ai_extracted",
            plan_id="plan_abc",
        )
        assert res[0].executed and ha_states["light.pk"]["state"] == "off"
    finally:
        await ha1.close()
        await mem1.close()

    # Restart: brand-new ActionGateway with EMPTY RAM _recent_ai_targets rolls back from SQLite via SingleAutonomyGate!
    mem2 = MemoryEngine(db_path)
    await mem2.initialize()
    ha2 = HARestClient("http://ha.local:8123", "tok")
    ha2._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    ctx2 = ContextEngine(house_profile={})
    ctx2.load_all_states(list(ha_states.values()))
    gw2 = ActionGateway(ha2, PolicyEngine(policies), ctx2, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gw2.attach_memory(mem2)
    gate2 = bind_test_gate(gw2)
    try:
        assert gw2._recent_ai_targets == {}
        rb_res = await gate2.execute_rollback(plan_id="plan_abc", mode="full_auto")
        assert isinstance(rb_res, list) and len(rb_res) == 1 and rb_res[0].executed and ha_states["light.pk"]["state"] == "on"
    finally:
        await ha2.close()
        await mem2.close()
