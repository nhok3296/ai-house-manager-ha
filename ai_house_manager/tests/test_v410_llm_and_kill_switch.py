"""v4.1.0 Regression Suite: LLM Quota/503/Cooldown/Failover/Degraded & Kill Switch Fail-Safe."""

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

from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.policy_engine import ProposedAction
from house_manager.engines.supervisor import Supervisor
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


def _http_err(status_code: int, body_text: str, url: str = "http://127.0.0.1:20128/v1/chat/completions") -> httpx.HTTPStatusError:
    req = httpx.Request("POST", url)
    resp = httpx.Response(status_code=status_code, text=body_text, request=req)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)


@pytest.mark.asyncio
async def test_llm_429_402_503_normal_vs_503_quota_timeout_and_auth() -> None:
    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_api_key="bad-key",
        ninerouter_pool_cfg={"quota_cooldown_sec": 900, "error_cooldown_sec": 300, "text_models": ["m1", "m2", "m3"]},
    )

    # 1. HTTP 429 -> RATE_LIMIT (900s)
    brain._mark_provider_failed("9router", _http_err(429, "rate_limit exceeded"))
    assert brain._provider_cooldowns["9router"][1] == "RATE_LIMIT"
    assert brain._provider_cooldowns["9router"][0] > time.time() + 800

    # 2. HTTP 402 -> QUOTA_EXHAUSTED (900s)
    brain.reset_fallback()
    brain._mark_provider_failed("9router", _http_err(402, "payment required"))
    assert brain._provider_cooldowns["9router"][1] == "QUOTA_EXHAUSTED"

    # 3. HTTP 503 normal upstream -> PROVIDER_UNAVAILABLE (300s, NOT quota)
    brain.reset_fallback()
    brain._mark_provider_failed("9router", _http_err(503, "upstream gateway temporarily unavailable"))
    assert brain._provider_cooldowns["9router"][1] == "PROVIDER_UNAVAILABLE"
    assert brain._provider_cooldowns["9router"][0] <= time.time() + 310

    # 4. HTTP 503 containing [402] / MONTHLY_REQUEST_LIMIT / You have reached the limit -> QUOTA_EXHAUSTED (900s)
    brain.reset_fallback()
    kiro_body = '{"error":{"message":"[kiro/claude-haiku-4.5] [402]: {\\"message\\":\\"You have reached the limit.\\",\\"reason\\":\\"MONTHLY_REQUEST_LIMIT\\"}"}}'
    brain._mark_model_failed("kr/claude-haiku-4.5", _http_err(503, kiro_body))
    assert brain._model_cooldowns["kr/claude-haiku-4.5"][0] > time.time() + 800
    brain._mark_provider_failed("9router", _http_err(503, kiro_body))
    assert brain._provider_cooldowns["9router"][1] == "QUOTA_EXHAUSTED"
    assert brain._provider_cooldowns["9router"][0] > time.time() + 800

    # 5. Timeout -> TIMEOUT cooldown
    brain.reset_fallback()
    brain._mark_provider_failed("9router", httpx.ReadTimeout("timed out"))
    assert brain._provider_cooldowns["9router"][1] == "TIMEOUT"

    # 6. Auth 401 on 9router stops rotating models immediately (only 1 call, not 3)
    brain.reset_fallback()
    calls: list[str] = []

    async def _mock_catalog() -> set[str]:
        return {"m1", "m2", "m3"}

    async def _mock_compat(*, model: str, **kw: Any) -> str:
        calls.append(model)
        raise _http_err(401, "invalid api key")

    brain._get_9r_catalog = _mock_catalog  # type: ignore[method-assign]
    brain._call_openai_compat = _mock_compat  # type: ignore[method-assign]
    with pytest.raises(httpx.HTTPStatusError):
        await brain._call_provider("9router", "sys", "usr")
    assert len(calls) == 1
    await brain.close()


@pytest.mark.asyncio
async def test_llm_cooldown_prevents_retry_fallback_degraded_unavailable_and_recovery(tmp_path: Path, monkeypatch: Any) -> None:
    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_pool_cfg={"quota_cooldown_sec": 900, "error_cooldown_sec": 300, "text_models": ["m1"]},
        fallback_cooldown_sec=300.0,
    )
    primary_calls = 0
    backup_calls = 0
    backup_should_fail = False

    async def _mock_call(prov: str, sys_p: str, usr_p: str, **kw: Any) -> tuple[str, str]:
        nonlocal primary_calls, backup_calls
        if prov == "9router":
            primary_calls += 1
            raise _http_err(429, "quota exceeded")
        backup_calls += 1
        if backup_should_fail:
            raise httpx.ConnectError("ollama down")
        return json.dumps({"reply": "Dạ em đã kiểm tra ạ.", "actions": []}), "qwen2.5:7b"

    brain._call_provider = _mock_call  # type: ignore[method-assign]

    # Call 1: primary hits 429 -> fails over to ollama -> DEGRADED
    r1 = await brain.chat_butler("Xin chào", {})
    assert r1["error"] is None
    assert r1["used_fallback"] is True
    assert primary_calls == 1 and backup_calls == 1
    assert brain.get_status()["llm_state"] == "DEGRADED"

    # Call 2: primary is in cooldown -> goes straight to ollama (no repeated 429 retry!)
    r2 = await brain.chat_butler("Kiểm tra tiếp", {})
    assert r2["used_fallback"] is True
    assert primary_calls == 1 and backup_calls == 2

    # Call 3: backup also fails -> UNAVAILABLE
    backup_should_fail = True
    r3 = await brain.chat_butler("Thử lại", {})
    assert r3["error"] is not None
    assert brain.get_status()["llm_state"] == "UNAVAILABLE"

    # Call 4: both cooling -> skips retries altogether
    prev_p, prev_b = primary_calls, backup_calls
    r4 = await brain.chat_butler("Thử nữa", {})
    assert r4["error"] is not None
    assert primary_calls == prev_p and backup_calls == prev_b

    # Recovery after cooldown expires -> READY again
    brain._provider_cooldowns.clear()
    brain._fallback_until = 0.0

    async def _mock_recovered(prov: str, sys_p: str, usr_p: str, **kw: Any) -> tuple[str, str]:
        return json.dumps({"reply": "Dạ đã phục hồi ạ.", "actions": []}), "m1"

    brain._call_provider = _mock_recovered  # type: ignore[method-assign]
    r5 = await brain.chat_butler("Phục hồi chưa", {})
    assert r5["error"] is None and r5["used_fallback"] is False
    assert brain.get_status()["llm_state"] == "READY"
    await brain.close()

    # Non-LLM proactive automation still works when LLM is UNAVAILABLE
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        hs = {
            "local_hour": 23,
            "anomalies": {"ac_in_empty_rooms": []},
            "energy": {},
            "presence": {"family_home": False, "people_away_count": 1},
            "device_counts": {"locks": {"unlocked_entities": [{"entity_id": "lock.front", "name": "Khóa chính"}]}},
            "data_freshness": {"ha_connected": True},
        }
        scan = await sup.proactive_engine.scan_and_act(home_state=hs, allow_llm_reasoning=False)
        assert scan["detected_count"] >= 1
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_kill_switch_persistence_restart_and_fail_closed_on_errors(tmp_path: Path, monkeypatch: Any) -> None:
    # 1. ACTIVE before restart -> remains ACTIVE after restart
    sup1, mem1, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        st = await sup1.set_kill_switch(True, reason="owner_emergency")
        assert st["enabled"] is True and st["verified"] is True and st["source"] == "sqlite_persisted"
    finally:
        await mem1.close()

    sup2, mem2, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        await sup2.restore_runtime_overrides()
        assert sup2.kill_switch_active is True
        st2 = sup2.get_kill_switch_state()
        assert st2["enabled"] is True and st2["verified"] is True and st2["source"] == "sqlite_persisted"

        # ActionGateway MUST refuse device control when Kill Switch ACTIVE
        sup2._runtime_mode = "full_auto"
        sup2.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]
        res = await sup2.autonomy_gate.dispatch(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.kitchen", manager="ai_proactive")],
            server_origin="ai_proactive",
            origin_grant=sup2._ai_origin_grant,
            summary="blocked by kill switch",
            trace_id="trc_ks_1",
            mode="full_auto",
        )
        assert res["exec_results"][0].allowed is False

        # 2. DEACTIVATED before restart -> remains DEACTIVATED after restart
        await sup2.set_kill_switch(False, reason="cleared")
    finally:
        await mem2.close()

    sup3, mem3, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        await sup3.restore_runtime_overrides()
        assert sup3.kill_switch_active is False
        assert sup3.get_kill_switch_state()["verified"] is True

        # 3. DB read error -> FAIL-CLOSED
        async def _broken_get(_key: str) -> Any:
            raise RuntimeError("sqlite disk I/O error")

        sup3.memory_engine.get_house_profile = _broken_get  # type: ignore[method-assign]
        await sup3.restore_runtime_overrides()
        assert sup3.kill_switch_active is True
        assert sup3.get_kill_switch_state()["verified"] is False
        assert sup3.get_kill_switch_state()["source"] == "fail_closed_db_error"

        # 4. Corrupted / invalid kill_switch record -> FAIL-CLOSED
        sup3.action_gateway._policy.set_kill_switch(False)

        async def _corrupt_get(_key: str) -> Any:
            return {"kill_switch": {"enabled": "invalid_not_bool"}}

        sup3.memory_engine.get_house_profile = _corrupt_get  # type: ignore[method-assign]
        await sup3.restore_runtime_overrides()
        assert sup3.kill_switch_active is True
        assert sup3.get_kill_switch_state()["verified"] is False

        # 5. Unreadable persistence (missing get_house_profile) -> FAIL-CLOSED
        sup3.action_gateway._policy.set_kill_switch(False)
        orig_mem = sup3.memory_engine
        sup3.memory_engine = object()  # type: ignore[assignment]
        await sup3.restore_runtime_overrides()
        assert sup3.kill_switch_active is True
        assert sup3.get_kill_switch_state()["verified"] is False
        sup3.memory_engine = orig_mem
    finally:
        await mem3.close()


@pytest.mark.asyncio
async def test_vacuum_start_verification_accepts_starting_and_cleaning_states(tmp_path: Path, monkeypatch: Any) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        class _MockVacuumHA:
            def __init__(self) -> None:
                self.polls = 0
                self.state = "docked"

            async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
                return {"ok": True}

            async def get_state(self, entity_id: str) -> dict[str, Any]:
                self.polls += 1
                if self.polls >= 2:
                    self.state = "starting"
                return {"entity_id": entity_id, "state": self.state, "attributes": {}}

        ha = _MockVacuumHA()
        sup.action_gateway._ha = ha
        sup.action_gateway._verify_timeout = 0.5
        sup.action_gateway._verify_poll = 0.05
        sup._runtime_mode = "full_auto"
        sup.context_engine.load_all_states([{"entity_id": "vacuum.viomi_v7_2699_robot_cleaner", "state": "docked", "attributes": {}}])
        sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]

        act = ProposedAction(
            domain="vacuum",
            service="start",
            entity_id="vacuum.viomi_v7_2699_robot_cleaner",
            reason="Đến giờ dọn nhà định kỳ (16:20).",
            manager="butler_robot",
            expected_state="cleaning",
        )
        res = await sup.autonomy_gate.dispatch(
            [act],
            server_origin="user_preset_rule",
            origin_grant=sup._preset_origin_grant,
            summary="Cho robot bắt đầu dọn",
            trace_id="trc_vac_1",
            mode="full_auto",
        )
        r0 = res["exec_results"][0]
        assert r0.allowed is True
        assert r0.executed is True
        assert r0.verified is True
        assert r0.after_state == "starting"
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_vacuum_unverified_unavailable_timeout_and_interrupted_no_retry(tmp_path: Path, monkeypatch: Any) -> None:
    from house_manager.engines.self_evaluation import SelfEvaluator

    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.action_gateway._verify_timeout = 0.2
        sup.action_gateway._verify_poll = 0.05
        sup._runtime_mode = "full_auto"
        sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]
        eid = "vacuum.viomi_v7_2699_robot_cleaner"
        sup.context_engine.load_all_states([{"entity_id": eid, "state": "docked", "attributes": {}}])

        class _StaticVacHA:
            def __init__(self, post_state: str | None, *, raise_timeout: bool = False) -> None:
                self.post_state = post_state
                self.raise_timeout = raise_timeout
                self.calls = 0

            async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
                self.calls += 1
                return {"ok": True}

            async def get_state(self, _eid: str) -> dict[str, Any] | None:
                if self.raise_timeout:
                    raise httpx.ReadTimeout("poll timeout")
                if self.post_state is None:
                    return None
                return {"entity_id": _eid, "state": self.post_state, "attributes": {}}

        act = ProposedAction(domain="vacuum", service="start", entity_id=eid, manager="butler_robot", expected_state="cleaning")

        # 1. State stays unchanged ("docked") -> executed=True, verified=False
        sup.action_gateway._ha = _StaticVacHA("docked")
        r_unchanged = (await sup.autonomy_gate.dispatch([act], server_origin="user_preset_rule", origin_grant=sup._preset_origin_grant, summary="vac unchanged", mode="full_auto"))["exec_results"][0]
        assert r_unchanged.executed is True and r_unchanged.verified is False

        # 2. Entity unavailable -> executed=True, verified=False
        sup.action_gateway._policy._cooldowns.clear()
        sup.action_gateway._ha = _StaticVacHA("unavailable")
        r_unavail = (await sup.autonomy_gate.dispatch([act], server_origin="user_preset_rule", origin_grant=sup._preset_origin_grant, summary="vac unavail", mode="full_auto"))["exec_results"][0]
        assert r_unavail.executed is True and r_unavail.verified is False

        # 3. Poll timeout -> executed=True, verified=False
        sup.action_gateway._policy._cooldowns.clear()
        sup.context_engine.load_all_states([{"entity_id": eid, "state": "docked", "attributes": {}}])
        sup.action_gateway._ha = _StaticVacHA(None, raise_timeout=True)
        r_timeout = (await sup.autonomy_gate.dispatch([act], server_origin="user_preset_rule", origin_grant=sup._preset_origin_grant, summary="vac timeout", mode="full_auto"))["exec_results"][0]
        assert r_timeout.executed is True and r_timeout.verified is False

        # 4. interrupted_unknown -> auto_retry_allowed is False
        ev = SelfEvaluator().evaluate_execution({"allowed": True, "executed": None, "verified": None, "attempt_status": "interrupted_unknown", "entity_id": eid, "service": "vacuum.start"})
        assert ev.verdict == "interrupted_unknown" and ev.auto_retry_allowed is False
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_cover_and_climate_unverified_never_marked_verified_and_health_filter_stats(tmp_path: Path, monkeypatch: Any) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.action_gateway._verify_timeout = 0.2
        sup.action_gateway._verify_poll = 0.05
        sup.action_gateway._verify_cover_timeout = 0.2
        sup._runtime_mode = "full_auto"
        sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]

        class _MockUnverifiedHA:
            async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
                return {"ok": True}

            async def get_state(self, entity_id: str) -> dict[str, Any] | None:
                if entity_id == "cover.rem_nguyen":
                    return {"entity_id": entity_id, "state": "closed", "attributes": {}}
                return None  # climate.daikin_ac_bep returns None after execution

        sup.action_gateway._ha = _MockUnverifiedHA()
        sup.context_engine.load_all_states(
            [
                {"entity_id": "cover.rem_nguyen", "state": "closed", "attributes": {"device_class": "curtain"}},
                {"entity_id": "climate.daikin_ac_bep", "state": "cool", "attributes": {}},
                {"entity_id": "sensor.ignored_noise", "state": "1", "attributes": {}},
            ]
        )

        # Cover stays closed -> executed=True, verified=False
        r_cov = (await sup.autonomy_gate.dispatch([ProposedAction(domain="cover", service="open_cover", entity_id="cover.rem_nguyen", manager="butler_curtain", expected_state="open")], server_origin="user_preset_rule", origin_grant=sup._preset_origin_grant, summary="open cover", mode="full_auto"))["exec_results"][0]
        assert r_cov.executed is True and r_cov.verified is False and r_cov.after_state == "closed"

        # Climate get_state returns None -> executed=True, verified=False
        sup.context_engine.update_house_profile({"energy": {"enabled": True, "battery_soc": "sensor.soc", "pv_power": "sensor.pv"}})
        sup.context_engine.load_all_states(
            [
                {"entity_id": "cover.rem_nguyen", "state": "closed", "attributes": {"device_class": "curtain"}},
                {"entity_id": "climate.daikin_ac_bep", "state": "cool", "attributes": {}},
                {"entity_id": "sensor.soc", "state": "80", "attributes": {"unit_of_measurement": "%"}},
                {"entity_id": "sensor.pv", "state": "1000", "attributes": {"unit_of_measurement": "W"}},
                {"entity_id": "sensor.ignored_noise", "state": "1", "attributes": {}},
            ]
        )
        r_cli = (await sup.autonomy_gate.dispatch([ProposedAction(domain="climate", service="turn_off", entity_id="climate.daikin_ac_bep", manager="user_direct_ui", expected_state="off", auto_confirm=True)], server_origin="user_direct_ui", origin_grant=sup._ui_origin_grant, summary="turn off ac", mode="full_auto", home_state={"energy": {"enabled": True, "battery_soc_pct": 80.0, "pv_power_w": 1000.0}, "data_freshness": {"ha_connected": True, "is_stale_snapshot": False}}))["exec_results"][0]
        assert r_cli.executed is True and r_cli.verified is False

        # Observability: EntityFilter excludes sensor.* when configured, active_bg_tasks == 0 when idle
        sup.context_engine.configure_entity_filter({"mode": "exclude_list", "excluded_domains": ["sensor"]})
        h = sup.get_health()
        assert h["total_ha_entity_count"] == 5
        assert h["entity_count"] == 2
        assert h["entity_filter_stats"]["excluded_count"] == 3
        assert h["active_bg_tasks"] == 0
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_provenance_audit_episodic_vs_five_groups_and_build_identity(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify Task A (episodic facts stay separate from 5 provenance groups) and Task B (build identity never fakes v4.1.0 as SHA)."""
    from house_manager import version as ver_mod
    from house_manager.engines.memory_context_adapter import build_memory_context, get_6layer_memory_summary

    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # Task A: Insert episodic memories without touching owner_assertions/semantic/behavioral/conflicts
        for i in range(5):
            await mem._conn.execute(
                "INSERT INTO episodic_memories (ts, event_type, entity_id, room_id, summary, outcome, details_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (1798500000.0 + i, "ha_event", "light.test", "living", f"Sự kiện test {i}", "ok", "{}"),
            )
        await mem._conn.commit()

        layers = await get_6layer_memory_summary(mem._conn)
        assert layers["layers"]["episodic"]["count"] == 5
        assert layers["layers"]["episodic"]["status"] == "ready"
        assert layers["layers"]["preference"]["active_owner_assertions_count"] == 0
        assert layers["layers"]["semantic"]["legacy_null_provenance_count"] == 0

        ctx = await build_memory_context(mem._conn, per_tier_limit=6, total_limit=24)
        assert ctx["counts"] == {
            "active_owner_assertions": 0,
            "verified_habits_and_lessons": 0,
            "behavioral_clean_evidence": 0,
            "legacy_memories": 0,
            "open_conflicts": 0,
        }

        # Task B: Build identity must expose version, commit_sha, build_time, build_source and NEVER return v4.1.0 as commit_sha
        monkeypatch.setattr(ver_mod, "_CACHED_COMMIT", None)
        monkeypatch.setattr(ver_mod, "_CACHED_BUILD_SOURCE", None)
        monkeypatch.setattr(ver_mod, "_CACHED_BUILD_TIME", None)
        monkeypatch.setenv("APP_BUILD_COMMIT", "v4.1.0")
        monkeypatch.setenv("APP_BUILD_TIME", "2026-12-29T05:00:00Z")
        monkeypatch.setenv("APP_BUILD_SOURCE", "docker_build")
        # With .git present in repo, invalid APP_BUILD_COMMIT='v4.1.0' is ignored and real git SHA (or unknown) is resolved
        resolved_commit = ver_mod.get_build_commit()
        assert resolved_commit != "v4.1.0"
        assert resolved_commit != ver_mod.APP_VERSION

        # When no env, no file, and no .git exist -> must return "unknown", never "v4.1.0"
        monkeypatch.setattr(ver_mod, "_CACHED_COMMIT", None)
        monkeypatch.setattr(ver_mod, "_CACHED_BUILD_SOURCE", None)
        monkeypatch.delenv("APP_BUILD_COMMIT", raising=False)
        monkeypatch.delenv("BUILD_COMMIT", raising=False)
        monkeypatch.delenv("GIT_COMMIT", raising=False)
        monkeypatch.setattr(ver_mod.Path, "exists", lambda _self: False)
        assert ver_mod.get_build_commit() == "unknown"

        # Restore cache cleanly and verify Supervisor.get_health() fields
        monkeypatch.undo()
        monkeypatch.setattr(ver_mod, "_CACHED_COMMIT", None)
        monkeypatch.setattr(ver_mod, "_CACHED_BUILD_SOURCE", None)
        monkeypatch.setattr(ver_mod, "_CACHED_BUILD_TIME", None)
        h = sup.get_health()
        for key in ("version", "commit_sha", "build_time", "build_source", "build_info"):
            assert key in h
        assert h["commit_sha"] != "v4.1.0"
        assert h["build_info"]["build_time"] == h["build_time"]
        assert h["build_info"]["build_source"] == h["build_source"]
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_live_ws_keeps_snapshot_fresh_and_disconnected_marks_stale(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify live WebSocket updates/messages prevent false stale-snapshot blocks while real disconnect/silence still fails closed."""
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup._last_ha_sync_ok = True
        sup.context_engine.load_all_states([{"entity_id": "light.den_wc_nguyen", "state": "on", "attributes": {}}])
        # Simulate 500s uptime without a full REST re-sync
        sup.context_engine._last_full_sync = time.time() - 500.0

        # 1. With live WS connected and recent message (2s ago) -> NOT stale
        monkeypatch.setattr(type(sup.ha_ws), "connected", property(lambda _s: True))
        monkeypatch.setattr(type(sup.ha_ws), "last_message_age_sec", property(lambda _s: 2.0))
        hs_live = sup.get_home_state()
        assert hs_live["data_freshness"]["is_stale_snapshot"] is False

        # 2. With WS silent for 400s (> 300s) -> stale (fail-closed)
        monkeypatch.setattr(type(sup.ha_ws), "last_message_age_sec", property(lambda _s: 400.0))
        hs_silent = sup.get_home_state()
        assert hs_silent["data_freshness"]["is_stale_snapshot"] is True

        # 3. Live ContextEngine.update_state refreshes _last_full_sync
        await sup.context_engine.update_state("light.den_wc_nguyen", {"entity_id": "light.den_wc_nguyen", "state": "off", "attributes": {}})
        hs_updated = sup.get_home_state()
        assert hs_updated["data_freshness"]["is_stale_snapshot"] is False

        # 4. Disconnected WS -> always stale
        monkeypatch.setattr(type(sup.ha_ws), "connected", property(lambda _s: False))
        hs_disc = sup.get_home_state()
        assert hs_disc["data_freshness"]["is_stale_snapshot"] is True
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_ninerouter_auto_uses_all_live_catalog_models(monkeypatch: pytest.MonkeyPatch) -> None:
    brain = AIBrain(provider="9router", ninerouter_model="auto")

    async def _fake_catalog() -> set[str]:
        return {
            "auto",
            "gemini/gemini-3.1-flash-lite",
            "custom/new-fast-model",
            "if/qwen3-coder",
            "tts-1",
            "whisper-large",
            "agnes/agnes-image-2.0-flash",
            "agnes/agnes-video-2.5",
            "agnes/agnes-sys1-1.0",
            "agnes/agnes-2.5-flash",
            "cf/@cf/meta/llama-3.1-8b-instruct-awq",
            "bpm/deepseek-v4-flash-260425",
            "af/kimi-k2.7-code",
        }

    monkeypatch.setattr(brain, "_get_9r_catalog", _fake_catalog)
    cands = await brain._pick_ninerouter_candidates("text")
    assert cands[0] == "auto"
    assert "custom/new-fast-model" in cands
    assert "gemini/gemini-3.1-flash-lite" in cands
    for bad in (
        "tts-1",
        "whisper-large",
        "agnes/agnes-image-2.0-flash",
        "agnes/agnes-video-2.5",
        "agnes/agnes-sys1-1.0",
        "agnes/agnes-2.5-flash",
        "cf/@cf/meta/llama-3.1-8b-instruct-awq",
        "bpm/deepseek-v4-flash-260425",
        "af/kimi-k2.7-code",
    ):
        assert bad not in cands


@pytest.mark.asyncio
async def test_primary_remote_timeout_configurable_via_api_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from house_manager.api.routes import router

    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.config.settings["cognitive_api_tokens"] = {"adm": {"token": "adm-tok", "role": "admin"}}
        app = FastAPI()
        app.include_router(router)
        app.state.supervisor = sup
        client = TestClient(app)

        r = client.post(
            "/model/config",
            headers={"Authorization": "Bearer adm-tok"},
            json={"provider": "9router", "primary_remote_timeout_sec": 60},
        )
        assert r.status_code == 200
        assert r.json()["primary_remote_timeout_sec"] == 60.0
        assert sup.ai_brain.primary_remote_timeout_sec == 60.0

        # Reset in-memory value and verify restore_runtime_overrides() restores 60.0
        sup.ai_brain.primary_remote_timeout_sec = 30.0
        await sup.restore_runtime_overrides()
        assert sup.ai_brain.primary_remote_timeout_sec == 60.0
    finally:
        await mem.close()


def test_foreign_script_and_english_rejected_by_voice_and_vision() -> None:
    from house_manager.engines.butler_voice import ButlerVoiceEngine

    ve = ButlerVoiceEngine()
    base = "Dạ cả nhà đi vắng nên em tắt đèn giúp cho tiết kiệm điện ạ."
    assert ve._validate_candidate("เดินอยู่ในบ้านครับ", base, "zalo") is False
    assert ve._validate_candidate("Turned off the kitchen light for you.", base, "zalo") is False
    assert ve._validate_candidate("Dạ em vừa tắt đèn bếp giúp cả nhà rồi ạ.", base, "zalo") is True

    vis = AIBrain._parse_vision_result(
        "phong_khach",
        '{"has_real_person": true, "suspicious": false, "confidence": 0.9, "activity": "เดินอยู่ในบ้าน", "reason": "Person walking inside"}',
        "9router",
        "mock",
        False,
    )
    assert vis.activity == "Đã kiểm tra hình ảnh camera"
    assert vis.reason == "Đã phân tích khung hình camera thực tế."


@pytest.mark.asyncio
async def test_night_bedroom_sleep_protection_blocks_autonomous_fan_turn_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.config.house_profile["rooms"] = {
            "phong_ngu_bo_me": {
                "name": "Phòng ngủ Bố Mẹ",
                "members": ["person.thuan"],
                "fans": ["fan.phongbome_fan"],
                "sensors": ["binary_sensor.cd_wcbome_presence"],
            }
        }
        sup.context_engine.load_all_states(
            [
                {"entity_id": "person.thuan", "state": "home", "attributes": {"friendly_name": "Mẹ Thuận"}},
                {"entity_id": "fan.phongbome_fan", "state": "on", "attributes": {"friendly_name": "Quạt phòng Bố Mẹ"}},
                {"entity_id": "binary_sensor.cd_wcbome_presence", "state": "off", "attributes": {"device_class": "occupancy"}},
            ]
        )
        act = ProposedAction(
            domain="fan",
            service="turn_off",
            entity_id="fan.phongbome_fan",
            reason="Phòng ngủ Bố Mẹ hiện không có người ở và đã quá khuya",
            manager="home_manager",
        )
        sit_ctx = {"observed_facts": {"local_hour": 1, "energy": {"offgrid_shed": False}}, "inferred_context": {"room_situations": {}}}
        verdict = sup.context_model.evaluate_action_context(act, sit_ctx, server_origin="ai_autonomous")
        assert verdict.allowed is False
        assert "night_bedroom_sleep_protection" in verdict.block_reasons

        # Explicit user chat / UI command is still allowed
        verdict_user = sup.context_model.evaluate_action_context(act, sit_ctx, server_origin="chat_ai_extracted")
        assert verdict_user.allowed is True
    finally:
        await mem.close()


def test_action_gateway_fan_verify_timeout_allows_10s_template_delay() -> None:
    from house_manager.engines.action_gateway import ActionGateway
    from house_manager.engines.context_engine import ContextEngine
    from house_manager.engines.policy_engine import PolicyEngine
    from house_manager.ha.rest_client import HARestClient

    gw = ActionGateway(
        HARestClient("http://ha.local:8123", "tok"),
        PolicyEngine({}),
        ContextEngine(),
        verify_timeout_sec=6.0,
    )
    assert gw._verify_fan_timeout >= 18.0
