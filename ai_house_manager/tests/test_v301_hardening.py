"""v3.0.1 Hardening Regression Tests:
- ApprovalQueue atomic SQLite lock (12 concurrent approves -> strictly 1 executes; approve vs reject race; restart recovery without re-execution; all statuses)
- LearningEngine Asia/Ho_Chi_Minh TZ, midnight same-night dedup, invalid ts, source filtering, user CRUD API
- Security: HTTP API rate limiter (429), anti-spoofing, autonomy gate on managers & custom utilities, no RemoteProtocolError retry on call_service
- Real-House Safety: unavailable switch/pump/heater blocked, unsynced HA blocked, occupied/unknown AC auto-off blocked, ModelRouter concurrent isolation
- 24/7 Operational Resilience: WS callback exception survival, EventEngine overflow cap, Supervisor bg-task exception tracking, SQLite integrity & pruning
"""

from __future__ import annotations

import asyncio
import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.api.routes import router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.learning_engine import LearningEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.model_router import ModelRouter
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.ha.ws_client import HAWebSocketClient
from house_manager.main import _APIRateLimiter, create_app


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _build_mock_ha(
    states: dict[str, dict[str, Any]],
    *,
    service_delay_sec: float = 0.0,
    service_error: Exception | None = None,
) -> tuple[HARestClient, list[tuple[str, str, dict[str, Any]]]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            calls.append((dom, srv, body))
            if service_delay_sec > 0:
                await asyncio.sleep(service_delay_sec)
            if service_error is not None:
                raise service_error
            eid = body.get("entity_id")
            if eid in states:
                if srv == "turn_off":
                    states[eid] = {**states[eid], "state": "off"}
                elif srv == "turn_on":
                    states[eid] = {**states[eid], "state": "on"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    return ha, calls


@pytest.mark.asyncio
async def test_approval_queue_12_concurrent_approves_executes_strictly_once(tmp_path: Path) -> None:
    """P1: 12 concurrent approve() calls for the same approval ID MUST execute HA service strictly ONCE."""
    states = {"light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn khách"}}}
    ha, calls = _build_mock_ha(states, service_delay_sec=0.08)

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(list(states.values()))
    from tests.helpers_gate import bind_test_gate

    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gate = bind_test_gate(gw)
    mem = MemoryEngine(tmp_path / "race_approve.db")
    await mem.initialize()
    aq = ApprovalQueue(mem, gw, ctx, autonomy_gate=gate)

    try:
        item = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn khách",
        )
        aid = item["id"]

        # Launch 12 concurrent approve calls simultaneously
        results = await asyncio.gather(
            *[aq.approve(aid, mode="stage2_basic", resolved_by=f"client_{i}") for i in range(12)]
        )

        winners = [r for r in results if r.get("ok") is True]
        losers = [r for r in results if r.get("ok") is False]
        assert len(winners) == 1
        assert len(losers) == 11
        assert winners[0]["status"] == "approved"
        assert all(r["status"] in ("processing", "approved") for r in losers)
        # Crucially: HA received STRICTLY 1 service call!
        assert len(calls) == 1
        final_row = await aq.get_item(aid)
        assert final_row is not None and final_row["status"] == "approved"
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_approval_queue_concurrent_approve_vs_reject_and_restart_recovery(tmp_path: Path) -> None:
    """P1: Concurrent Approve vs Reject has strictly 1 deterministic winner; restart recovery NEVER re-executes processing rows."""
    db_path = tmp_path / "race_and_recover.db"
    states = {
        "light.r1": {"entity_id": "light.r1", "state": "on", "attributes": {}},
        "light.r2": {"entity_id": "light.r2", "state": "on", "attributes": {}},
    }
    ha, calls = _build_mock_ha(states, service_delay_sec=0.05)

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states(list(states.values()))
    from tests.helpers_gate import bind_test_gate

    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gate = bind_test_gate(gw)
    mem = MemoryEngine(db_path)
    await mem.initialize()
    aq = ApprovalQueue(mem, gw, ctx, autonomy_gate=gate)

    try:
        # 1. Concurrent Approve + Reject storm on same ID
        item = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.r1", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn r1",
        )
        aid = item["id"]
        tasks = [
            *[aq.approve(aid, mode="stage2_basic", resolved_by=f"app_{i}") for i in range(5)],
            *[aq.reject(aid, reason="Hủy", resolved_by=f"rej_{i}") for i in range(5)],
        ]
        outcomes = await asyncio.gather(*tasks)
        ok_outcomes = [o for o in outcomes if o.get("ok") is True]
        assert len(ok_outcomes) == 1
        final_row = await aq.get_item(aid)
        assert final_row is not None
        assert final_row["status"] in ("approved", "rejected")
        assert final_row["status"] == ok_outcomes[0]["status"]
        if final_row["status"] == "approved":
            assert len(calls) == 1
        else:
            assert len(calls) == 0

        # 2. Simulate process crash mid-execution (row left in status='processing')
        calls.clear()
        item2 = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.r2", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Tắt đèn r2 (bị crash giữa chừng)",
        )
        aid2 = item2["id"]
        assert mem._conn is not None
        async with mem._write_lock:
            await mem._conn.execute(
                "UPDATE pending_approvals SET status = 'processing', started_at = ? WHERE id = ?",
                (time.time() - 10.0, aid2),
            )
            await mem._conn.commit()
        await mem.close()

        # Restart fresh MemoryEngine + ApprovalQueue -> recover_interrupted() MUST mark 'failed' and make 0 HA calls!
        mem2 = MemoryEngine(db_path)
        await mem2.initialize()
        aq2 = ApprovalQueue(mem2, gw, ctx, autonomy_gate=gate)
        recovered = await aq2.recover_interrupted()
        assert recovered == 1
        assert len(calls) == 0  # NEVER auto-re-executed!
        rec_row = await aq2.get_item(aid2)
        assert rec_row is not None and rec_row["status"] == "failed"
        assert "gián đoạn" in str(rec_row.get("resolution_note") or "").lower()

        # Subsequent approve attempt on recovered item must be refused cleanly
        retry_res = await aq2.approve(aid2, mode="stage2_basic")
        assert retry_res["ok"] is False and retry_res["status"] == "failed"
        assert len(calls) == 0

        # 3. Distinct statuses: OBSERVE mode -> 'blocked'; HA error -> 'failed'
        item3 = await aq2.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.r2", manager="butler_chat")],
            command_origin="chat_ai_extracted",
            risk_tier="SAFE_AUTO",
            summary="Thử trong OBSERVE",
        )
        obs_res = await aq2.approve(item3["id"], mode="readonly")
        assert obs_res["ok"] is False and obs_res["status"] == "blocked"
        await mem2.close()
    finally:
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_learning_engine_asia_hcm_tz_midnight_source_filter_and_crud_api(tmp_path: Path, monkeypatch) -> None:
    """P2: Asia/Ho_Chi_Minh TZ, midnight crossing same-night guard, corrupt ts safety, source filter & habit CRUD."""
    mem = MemoryEngine(tmp_path / "learn_v301.db")
    await mem.initialize()
    le = LearningEngine(mem, min_occurrences=3, min_distinct_days=2, timezone_name="Asia/Ho_Chi_Minh")
    await le.initialize()

    try:
        # 1. Midnight crossing check:
        #    2026-12-26 16:30 UTC == 2026-12-26 23:30 ICT (evening, logical night 2026-12-26)
        #    2026-12-26 17:30 UTC == 2026-12-27 00:30 ICT (evening, STILL logical night 2026-12-26!)
        t_night1_a = datetime.datetime(2026, 12, 26, 16, 30, tzinfo=datetime.timezone.utc).timestamp()
        t_night1_b = datetime.datetime(2026, 12, 26, 17, 15, tzinfo=datetime.timezone.utc).timestamp()
        t_night1_c = datetime.datetime(2026, 12, 26, 17, 45, tzinfo=datetime.timezone.utc).timestamp()
        now_ref = t_night1_c + 60.0

        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "Người dùng chỉnh tay", source="user_manual", ts=t_night1_a)
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "Người dùng chỉnh tay", source="user_manual", ts=t_night1_b)
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "Người dùng chỉnh tay", source="user_manual", ts=t_night1_c)

        # 3 occurrences spanning 23:30..00:45 ICT are ONLY 1 logical night -> MUST NOT promote!
        assert await le.distill_multi_day_habits(now_ts=now_ref) == []

        # 2. Non-manual sources (AI, automation, fault) & corrupt timestamps MUST be ignored safely!
        t_night2 = datetime.datetime(2026, 12, 27, 15, 0, tzinfo=datetime.timezone.utc).timestamp()  # 22:00 ICT Dec 27
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "automation chạy", source="automation", ts=t_night2)
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "AI tự điều chỉnh", source="ai", ts=t_night2 + 60)
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "lỗi thiết bị", source="fault", ts=t_night2 + 120)
        # Corrupt/negative timestamp inserted directly
        assert mem._conn is not None
        async with mem._write_lock:
            await mem._conn.execute(
                "INSERT INTO user_overrides (ts, entity_id, ai_state, user_state, note, source) VALUES (?, ?, ?, ?, ?, ?)",
                (-5.0, "climate.ac_nguyen", "26", "27.0°C", "bad ts", "user_manual"),
            )
            await mem._conn.commit()
        assert await le.distill_multi_day_habits(now_ts=t_night2 + 300) == []

        # 3. Genuine manual override on Night 2 (22:10 ICT Dec 27) -> NOW 4 manual occurrences across 2 logical nights -> promotes!
        await mem.log_user_override("climate.ac_nguyen", "26.0°C", "27.0°C", "Người dùng chỉnh tay", source="user_manual", ts=t_night2 + 600)
        promoted = await le.distill_multi_day_habits(now_ts=t_night2 + 700)
        assert len(promoted) == 1
        assert promoted[0]["mem_key"] == "habit:climate.ac_nguyen:evening"
        assert promoted[0]["distinct_days"] == 2
        assert promoted[0]["count"] == 4

        # 4. User Habit Edit & Delete via FastAPI routes
        cfg_dir = tmp_path / "cfg_learn"
        cfg_dir.mkdir()
        for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
            (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
        cfg = AppConfig(base_dir=tmp_path)
        ctx = ContextEngine(house_profile=cfg.house_profile)
        ha, _ = _build_mock_ha({})
        gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx)
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]

        monkeypatch.setenv("API_SECRET_TOKEN", "v301-test-owner-token")
        auth_headers = {"Authorization": "Bearer v301-test-owner-token"}
        app = FastAPI()
        app.include_router(router)
        app.state.supervisor = sup
        with TestClient(app) as client:
            r_upd = client.put(
                "/learning/habits/habit:climate.ac_nguyen:evening",
                json={"preferred_state": "27.5°C", "period": "evening"},
                headers=auth_headers,
            )
            assert r_upd.status_code == 200
            assert "27.5°C" in r_upd.json()["habit"]["content"]

            r_del = client.delete(
                "/learning/habits/habit:climate.ac_nguyen:evening",
                headers=auth_headers,
            )
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True

            summary = client.get("/learning/summary", headers=auth_headers).json()
            assert summary["timezone"] == "Asia/Ho_Chi_Minh"
            assert summary["learned_habits"] == []
        await ha.close()
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_security_api_rate_limit_no_retry_remote_protocol_and_autonomy_gate(
    tmp_path: Path, monkeypatch
) -> None:
    """P1: HTTP API 429 rate limit, anti-spoofing, call_service NO retry on RemoteProtocolError, manager/custom autonomy gate."""
    # 1. HTTP API rate limiter returns 429 through real FastAPI middleware
    app = create_app()
    app.state.api_rate_limiter = _APIRateLimiter(general_per_min=3, mutation_per_min=2, window_sec=60.0)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))

    class _StubSup:
        current_mode = "readonly"

        def get_health(self) -> dict[str, Any]:
            return {"status": "ok"}

    app.state.supervisor = _StubSup()
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for _ in range(3):
            r = await client.get("/health")
            assert r.status_code == 200
        r_429 = await client.get("/health")
        assert r_429.status_code == 429
        assert int(r_429.headers.get("retry-after", "0")) >= 1

    # 2. HARestClient.call_service MUST NOT retry on httpx.RemoteProtocolError (ambiguous outcome!),
    #    but DOES retry once on pre-send httpx.ConnectError!
    remote_attempts = 0

    async def _remote_proto_handler(request: httpx.Request) -> httpx.Response:
        nonlocal remote_attempts
        remote_attempts += 1
        raise httpx.RemoteProtocolError("Server disconnected after receiving body")

    ha_rp = HARestClient("http://ha.local:8123", "tok")
    ha_rp._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_remote_proto_handler))
    with pytest.raises(httpx.RemoteProtocolError):
        await ha_rp.call_service("switch", "turn_on", {"entity_id": "switch.bom_nuoc"})
    assert remote_attempts == 1  # Strictly 0 retries!
    await ha_rp.close()

    conn_attempts = 0

    async def _connect_err_handler(request: httpx.Request) -> httpx.Response:
        nonlocal conn_attempts
        conn_attempts += 1
        if conn_attempts == 1:
            raise httpx.ConnectError("Connection refused pre-send")
        return httpx.Response(200, json=[])

    ha_ce = HARestClient("http://ha.local:8123", "tok")

    async def _get_ce_client() -> httpx.AsyncClient:
        if ha_ce._client is None or ha_ce._client.is_closed:
            ha_ce._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_connect_err_handler))
        return ha_ce._client

    monkeypatch.setattr(ha_ce, "_get_client", _get_ce_client)
    await ha_ce.call_service("light", "turn_off", {"entity_id": "light.pk"})
    assert conn_attempts == 2
    await ha_ce.close()

    # 3. Anti-spoofing in AIBrain._parse_plan: strips '_'-prefixed keys, ignores command_origin & auto_confirm
    spoof_raw = json.dumps(
        {
            "summary": "Thử giả mạo",
            "no_action_needed": False,
            "actions": [
                {
                    "domain": "climate",
                    "service": "turn_off",
                    "entity_id": "climate.ac_1",
                    "command_origin": "user_direct_ui",
                    "auto_confirm": True,
                    "data": {"_sensitive_confirm": False, "temperature": 26},
                }
            ],
        }
    )
    parsed_plan = AIBrain._parse_plan("home_manager", spoof_raw)
    assert len(parsed_plan.actions) == 1
    assert parsed_plan.actions[0].command_origin is None
    assert parsed_plan.actions[0].auto_confirm is False
    assert "_sensitive_confirm" not in parsed_plan.actions[0].data

    # 4. Real-house safety: unavailable water heater switch, unsynced HA, occupied/unknown AC auto-off,
    #    and run_manager_cycle / butler_custom routed through Autonomy Gate!
    cfg_dir = tmp_path / "cfg_sec"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.policies["approved_entities"]["switches"] = ["switch.ct_nuocnong", "switch.bom_nuoc"]
    cfg.house_profile = {
        "house": {"name": "Nhà thực tế", "members": {"person.nguyen": "Nguyễn"}},
        "rooms": {
            "phong_ngu_nguyen": {
                "name": "Phòng Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            }
        },
    }

    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"temperature": 26}},
        "switch.ct_nuocnong": {"entity_id": "switch.ct_nuocnong", "state": "unavailable", "attributes": {}},
        "switch.bom_nuoc": {"entity_id": "switch.bom_nuoc", "state": "on", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
    }
    ha, calls = _build_mock_ha(states)
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    from tests.helpers_gate import bind_test_gate, gate_execute

    # 4a. Unsynced empty ContextEngine -> SingleAutonomyGate + ActionGateway blocks execution!
    gw_empty = ActionGateway(ha, pe, ContextEngine(), verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    gate_empty = bind_test_gate(gw_empty)
    r_unsynced = await gate_execute(
        gate_empty,
        [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert r_unsynced[0].allowed is False and len(calls) == 0

    # 4b. Unavailable water heater switch -> BLOCKED!
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    gate = bind_test_gate(gw)
    r_unavail = await gate_execute(
        gate,
        [ProposedAction(domain="switch", service="turn_off", entity_id="switch.ct_nuocnong", manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert r_unavail[0].allowed is False and "unavailable" in r_unavail[0].policy_reason.lower()

    # 4c. Autonomous ai_proactive climate.turn_off on unknown-occupancy room -> BLOCKED by PolicyEngine & Gate!
    hs = ctx.build_home_state(ha_connected=True)
    assert hs["rooms"]["phong_ngu_nguyen"]["occupancy_status"] == "unknown"
    ac_act = ProposedAction(
        domain="climate",
        service="turn_off",
        entity_id="climate.ac_nguyen",
        manager="ai_proactive",
        command_origin="ai_proactive",
    )
    r_ac_policy = pe.validate_action(
        ac_act,
        mode="full_auto",
        context_snapshot={
            "rooms": hs["rooms"],
            "known_entity_ids": set(states.keys()),
            "require_entity_verification": True,
            "target_entity_state": states["climate.ac_nguyen"],
        },
    )
    assert r_ac_policy.allowed is False and "chưa xác nhận trống" in r_ac_policy.reason.lower()
    r_ac_gate = await gate_execute(
        gate,
        [ac_act],
        mode="full_auto",
        server_origin="ai_proactive",
        context_overrides={"rooms": hs["rooms"]},
    )
    assert r_ac_gate[0].allowed is False and len(calls) == 0

    # 4d. run_manager_cycle in SUGGEST mode MUST enqueue into ApprovalQueue instead of executing directly!
    mem = MemoryEngine(tmp_path / "gate.db")
    await mem.initialize()
    brain = AIBrain()
    gw_sup = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw_sup, mem)  # type: ignore[arg-type]
    sup.set_mode("SUGGEST")

    async def _fake_mgr_eval(_brain, _snap, _evs):
        return AIPlan(
            manager="home_manager",
            summary="Tắt đèn khách",
            risk_level="low",
            no_action_needed=False,
            actions=[ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="home_manager")],
        )

    monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_mgr_eval)
    mgr_out = await sup.run_manager_cycle("home_manager")
    assert mgr_out["pending_approval"] is not None
    assert mgr_out["execution"] == []
    assert len(calls) == 0

    # 4e. butler_custom targeting SENSITIVE_CONFIRM switch.bom_nuoc without auto_confirm MUST queue in ApprovalQueue!
    sup.set_mode("AUTO")
    custom_item = {
        "id": "cu_pump",
        "type": "schedule_action",
        "name": "Tắt máy bơm",
        "time": "22:00",
        "entity_id": "switch.bom_nuoc",
        "service": "turn_off",
        "notify_channel": "none",
    }
    await sup.utilities._execute_custom_item(custom_item, datetime.datetime(2026, 12, 27, 22, 0))
    assert len(calls) == 0  # Queued for approval (row A3)!
    pending_items = await sup.approval_queue.list_items(status="pending")
    assert any("máy bơm" in p["summary"].lower() for p in pending_items)

    await sup.stop()
    await mem.close()
    await ha.close()


@pytest.mark.asyncio
async def test_247_resilience_ws_isolation_event_cap_bg_errors_router_concurrency_and_sqlite_integrity(
    tmp_path: Path, monkeypatch
) -> None:
    """P2: 24/7 operational hardening checks across WS, EventEngine, ModelRouter, Supervisor & SQLite."""
    # 1. WS client survives exception inside _on_event callback
    seen_events: list[str] = []

    async def _flaky_cb(ev: dict[str, Any]) -> None:
        seen_events.append(ev.get("id", ""))
        if ev.get("id") == "boom":
            raise RuntimeError("transient callback crash")

    ws = HAWebSocketClient("http://ha.local:8123", "tok", on_event=_flaky_cb)
    await ws._handle_message(json.dumps({"type": "event", "event": {"id": "boom"}}))
    await ws._handle_message(json.dumps({"type": "event", "event": {"id": "after_boom"}}))
    assert seen_events == ["boom", "after_boom"]

    # 2. EventEngine caps _pending_batch during storm while preserving critical events
    ee = EventEngine(dedup_window_sec=0.0, batch_window_sec=5.0, max_pending_batch=15)
    flushed: list[list[Any]] = []

    async def _on_batch(b: list[Any]) -> None:
        flushed.append(b)

    ee.on_batch(_on_batch)
    for i in range(40):
        await ee.process_raw_event(
            {
                "event_type": "state_changed",
                "data": {
                    "entity_id": f"binary_sensor.door_{i}",
                    "old_state": {"state": "off", "attributes": {}},
                    "new_state": {"state": "on", "attributes": {}},
                },
            }
        )
    assert len(ee._pending_batch) == 15
    assert ee.stats["batch_overflow_dropped"] == 25
    # Critical event still gets admitted & flushes immediately
    await ee.process_raw_event(
        {
            "event_type": "state_changed",
            "data": {
                "entity_id": "lock.main_door",
                "old_state": {"state": "locked", "attributes": {}},
                "new_state": {"state": "unlocked", "attributes": {}},
            },
        }
    )
    assert len(flushed) == 1
    assert any(e.entity_id == "lock.main_door" for e in flushed[0])
    ee.stop()

    # 3. ModelRouter concurrent fast + reasoning calls NEVER mutate shared ai_brain.ai_proxy_model
    brain = AIBrain(
        provider="ai_proxy_router",
        ai_proxy_base_url="http://proxy:1236/v1",
        ai_proxy_model="auto-ai",
        ollama_base_url="",
    )
    observed_models: list[str] = []

    async def _concurrent_call(provider: str, sys_p: str, usr_m: str, *, model_override: str = "") -> tuple[str, str]:
        await asyncio.sleep(0.03)
        observed_models.append(model_override or brain.ai_proxy_model)
        return '{"ok": true}', (model_override or brain.ai_proxy_model)

    monkeypatch.setattr(brain, "_call_provider", _concurrent_call)
    mr = ModelRouter(brain)
    r_fast, r_reason = await asyncio.gather(
        mr.complete_json(tier="fast", system_prompt="s", user_payload="u"),
        mr.complete_json(tier="reasoning", system_prompt="s", user_payload="u"),
    )
    assert r_fast["model_used"] == "auto-fast"
    assert r_reason["model_used"] == "auto-smart"
    assert brain.ai_proxy_model == "auto-ai"  # Untouched!

    # 4. SQLite integrity check + pruning of resolved approvals & old plans (while preserving active pending!)
    mem = MemoryEngine(tmp_path / "integrity.db")
    await mem.initialize()
    try:
        integ = await mem.check_integrity()
        assert integ["ok"] is True and integ["result"] == "ok"

        ctx = ContextEngine()
        ha, _ = _build_mock_ha({})
        gw = ActionGateway(ha, PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml")), ctx)
        aq = ApprovalQueue(mem, gw, ctx)
        old_ts = time.time() - (40 * 86400.0)
        old_item = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.a")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Old expired",
            ttl_sec=60,
            now_ts=old_ts,
        )
        await aq.expire_stale()
        active_item = await aq.enqueue(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.b")],
            command_origin="ai_proactive",
            risk_tier="SAFE_AUTO",
            summary="Active pending",
            ttl_sec=3600,
        )
        pruned = await mem.prune_old_records(keep_days=30, max_rows=500)
        assert pruned >= 1
        assert await aq.get_item(old_item["id"]) is None
        assert await aq.get_item(active_item["id"]) is not None

        # 5. Supervisor background task exception is tracked cleanly (never silently lost)
        cfg = AppConfig(base_dir=tmp_path)
        gw_sup = ActionGateway(ha, PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml")), ctx)
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw_sup, mem)  # type: ignore[arg-type]

        async def _crashing_batch(_b):
            raise ValueError("simulated bg crash")

        monkeypatch.setattr(sup, "handle_event_batch", _crashing_batch)
        await sup._dispatch_event_batch([])
        await asyncio.sleep(0.05)
        assert sup._bg_task_errors == 1
        assert len(sup._bg_tasks) == 0
        await sup.stop()
        await ha.close()
    finally:
        await mem.close()
