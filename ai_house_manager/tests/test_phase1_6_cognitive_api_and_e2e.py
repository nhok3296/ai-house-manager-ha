"""Phase 1.6 Tests — Cognitive HTTP APIs, Fail-Closed AuthZ, Per-Endpoint Rate Limits,
Direct Manager-Cycle Trace Linkage, Repeated Migration & Full End-to-End Regression."""

from __future__ import annotations

import ast
import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.api.cognitive_routes import (
    SCOPE_ASSERT,
    SCOPE_LESSONS_ADMIN,
    SCOPE_PROCESS,
    SCOPE_READ,
    redact_sensitive_payload,
)
from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.cognitive_router import (
    PROFILE_CHAT_DIRECT_CONTROL,
    PROFILE_DIAGNOSTIC_REASONING,
    PROFILE_FAST_EXPLAIN,
    PROFILE_FULL_PLANNING,
    PROFILE_UI_DIRECT_CONTROL,
)
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine, NormalizedEvent
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.main import _APIRateLimiter, create_app

ADDON_ROOT = Path(__file__).resolve().parents[1]


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà Phase 1.6",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn"},
            "friendly_names": {
                "light.pk": "Đèn phòng khách",
                "light.bep": "Đèn bếp",
                "climate.ac_khach": "Điều hòa phòng khách",
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "lock.main_door": "Khóa cửa chính",
                "sensor.inverter_battery": "Pin lưu trữ",
                "sensor.inverter_pv_total_power": "Công suất PV",
                "sensor.inverter_load_power": "Công suất tải",
                "sensor.inverter_battery_power": "Công suất pin",
                "sensor.inverter_fault_code": "Mã lỗi Inverter",
            },
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "pv_peak_w": 8680,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "inverter_fault": "sensor.inverter_fault_code",
                },
            },
            "doors": {"main_lock": "lock.main_door"},
        },
        "rooms": {
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk"],
                "climates": ["climate.ac_khach"],
                "presence_sensors": ["binary_sensor.cd_khach"],
            },
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
            "bep": {
                "name": "Bếp",
                "lights": ["light.bep"],
            },
        },
    }


def _default_states() -> dict[str, dict[str, Any]]:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    return {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}, "last_updated": now_iso},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}, "last_updated": now_iso},
        "light.bep": {"entity_id": "light.bep", "state": "on", "attributes": {"friendly_name": "Đèn bếp"}, "last_updated": now_iso},
        "climate.ac_khach": {"entity_id": "climate.ac_khach", "state": "cool", "attributes": {"friendly_name": "Điều hòa phòng khách", "temperature": 26.0}, "last_updated": now_iso},
        "climate.ac_nguyen": {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"friendly_name": "Điều hòa phòng Nguyễn", "temperature": 26.0}, "last_updated": now_iso},
        "binary_sensor.cd_khach": {"entity_id": "binary_sensor.cd_khach", "state": "off", "attributes": {"device_class": "occupancy"}, "last_updated": now_iso},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {"friendly_name": "Khóa cửa chính"}, "last_updated": now_iso},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "34", "attributes": {"unit_of_measurement": "%"}, "last_updated": now_iso},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "300", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "2400", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "2100", "attributes": {"unit_of_measurement": "W"}, "last_updated": now_iso},
        "sensor.inverter_fault_code": {"entity_id": "sensor.inverter_fault_code", "state": "0", "attributes": {}, "last_updated": now_iso},
    }


def _make_mock_ha(states: dict[str, dict[str, Any]]) -> tuple[HARestClient, list[tuple[str, str, dict[str, Any]]], dict[str, Any]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    flags: dict[str, Any] = {"timeout": False, "error": False}

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            if flags["timeout"]:
                raise httpx.ReadTimeout("Simulated HA read timeout")
            if flags["error"]:
                raise httpx.ConnectError("Simulated HA connect error")
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            calls.append((dom, srv, dict(body)))
            eid = body.get("entity_id")
            if eid and eid in states:
                cur = dict(states[eid])
                if srv == "turn_on":
                    cur["state"] = "on"
                elif srv == "turn_off":
                    cur["state"] = "off"
                cur["context"] = {"id": f"ctx_p16_{len(calls)}", "parent_id": None, "user_id": "uid_addon"}
                states[eid] = cur
                return httpx.Response(200, json=[cur])
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok_secret_ha_12345")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    return ha, calls, flags


async def _build_app_and_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    states: dict[str, dict[str, Any]] | None = None,
    api_token: str = "",
    scoped_tokens: list[dict[str, Any]] | None = None,
    rate_limiter: _APIRateLimiter | None = None,
) -> tuple[Any, Supervisor, HARestClient, list[tuple[str, str, dict[str, Any]]], dict[str, Any], MemoryEngine]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p16.db"))
    monkeypatch.setenv("API_SECRET_TOKEN", api_token)

    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _make_profile()
    cfg.policies.setdefault("limits", {})["action_cooldown_sec"] = 0

    st_map = states if states is not None else _default_states()
    ha, calls, flags = _make_mock_ha(st_map)
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(st_map.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "p16.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=False)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    await sup.approval_queue.initialize()

    app = create_app()
    app.state.supervisor = sup
    if scoped_tokens is not None:
        app.state.cognitive_api_tokens = scoped_tokens
    if rate_limiter is not None:
        app.state.api_rate_limiter = rate_limiter
    return app, sup, ha, calls, flags, mem


def _client_for(
    app: Any,
    client_ip: str = "127.0.0.1",
    bearer_token: str | None = None,
) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else {}
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(client_ip, 50000)),
        base_url="http://testserver",
        headers=headers,
    )


# ----------------------------------------------------------------------
# 1. Fail-Closed Authentication & Anti-Header-Spoofing Across /cognitive/*
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_fail_closed_auth_and_anti_header_spoofing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, _, _, _ = await _build_app_and_supervisor(tmp_path, monkeypatch, api_token="")
    try:
        # LAN peer with NO API_SECRET_TOKEN configured -> 403 fail-closed on ALL cognitive routes!
        spoof_headers = {
            "X-Ingress-Path": "/api/hassio_ingress/fake",
            "X-Forwarded-For": "127.0.0.1",
            "X-Role": "owner",
            "X-User-Id": "local_owner",
            "X-Scopes": "cognitive:read_all,cognitive:lessons_admin",
        }
        async with _client_for(app, "192.168.1.88") as lan:
            for method, path, body in (
                ("GET", "/cognitive/context", None),
                ("GET", "/cognitive/traces", None),
                ("GET", "/cognitive/traces/trc_1/explain", None),
                ("GET", "/cognitive/evaluations", None),
                ("GET", "/cognitive/lessons", None),
                ("GET", "/cognitive/lessons/export", None),
                ("POST", "/cognitive/process", {"mode": "chat", "message": "Xin chào"}),
                ("POST", "/cognitive/context/assertion", {"kind": "guest_present", "value": True}),
                ("POST", "/cognitive/lessons/lsn_1/confirm", None),
                ("POST", "/cognitive/lessons/lsn_1/deactivate", {"reason": "test"}),
            ):
                r = await lan.request(method, path, json=body, headers=spoof_headers)
                assert r.status_code == 403, f"Expected 403 for {method} {path}, got {r.status_code}"

        # With API_SECRET_TOKEN configured: LAN missing/wrong -> 401, valid primary Bearer -> 200
        monkeypatch.setenv("API_SECRET_TOKEN", "owner_secret_tok_999")
        async with _client_for(app, "192.168.1.88") as lan:
            assert (await lan.get("/cognitive/traces")).status_code == 401
            assert (await lan.get("/cognitive/traces", headers={"Authorization": "Bearer wrong_tok"})).status_code == 401
            assert (await lan.get("/cognitive/traces", headers={"Authorization": "Bearer owner_secret_tok_999"})).status_code == 200

        # Trusted HA Ingress TCP peer (172.30.32.2) & loopback (127.0.0.1) -> 200
        async with _client_for(app, "172.30.32.2") as ingress:
            assert (await ingress.get("/cognitive/context")).status_code == 200
        async with _client_for(app, "127.0.0.1") as local:
            assert (await local.get("/cognitive/context")).status_code == 200
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 2. Role/Scope Authorization & Cross-Principal Trace/Evaluation Isolation
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_rbac_scopes_and_cross_principal_trace_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scoped = [
        {"token": "tok_reader_only", "principal_id": "reader_1", "role": "reader"},
        {"token": "tok_op_alice", "principal_id": "user_alice", "role": "operator"},
        {"token": "tok_op_bob", "principal_id": "user_bob", "role": "operator"},
    ]
    app, sup, ha, _, _, mem = await _build_app_and_supervisor(
        tmp_path, monkeypatch, api_token="tok_owner_master", scoped_tokens=scoped
    )
    try:
        # Seed a candidate lesson to test admin-only lesson endpoints
        lsn_res = await mem.upsert_reusable_lesson(
            lesson_key="light:light.pk:lighting_or_fan_off:day:c1",
            domain="light",
            entity_id="light.pk",
            decision_type="lighting_or_fan_off",
            context_signature="day:c1",
            lesson_text="Candidate lesson",
            status="candidate",
            confidence=0.6,
        )
        lsn_id = lsn_res["lesson_id"]

        async with _client_for(app, "192.168.1.50") as lan:
            h_read = {"Authorization": "Bearer tok_reader_only"}
            h_alice = {"Authorization": "Bearer tok_op_alice"}
            h_bob = {"Authorization": "Bearer tok_op_bob"}
            h_owner = {"Authorization": "Bearer tok_owner_master"}

            # 1) Reader: CAN read context/traces/evaluations/lessons; DENIED (403) on process, assert, lessons admin
            assert (await lan.get("/cognitive/context", headers=h_read)).status_code == 200
            assert (await lan.get("/cognitive/traces", headers=h_read)).status_code == 200
            assert (await lan.get("/cognitive/evaluations", headers=h_read)).status_code == 200
            assert (await lan.get("/cognitive/lessons", headers=h_read)).status_code == 200
            assert (await lan.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn"}, headers=h_read)).status_code == 403
            assert (await lan.post("/cognitive/context/assertion", json={"kind": "guest_present", "value": True}, headers=h_read)).status_code == 403
            assert (await lan.post(f"/cognitive/lessons/{lsn_id}/confirm", headers=h_read)).status_code == 403
            assert (await lan.post(f"/cognitive/lessons/{lsn_id}/deactivate", json={"reason": "no"}, headers=h_read)).status_code == 403
            assert (await lan.get("/cognitive/lessons/export", headers=h_read)).status_code == 403

            # 2) Operator Alice creates her own trace (0-LLM FAST_CLARIFY); Bob creates his own trace
            r_a = await lan.post("/cognitive/process", json={"mode": "chat", "message": "Tắt điều hòa giúp tôi"}, headers=h_alice)
            assert r_a.status_code == 200
            trace_a = r_a.json()["trace_id"]
            evals_a = await mem.get_evaluations_by_trace(trace_a)
            assert len(evals_a) == 1
            eval_a = evals_a[0]["evaluation_id"]

            r_b = await lan.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn giúp tôi"}, headers=h_bob)
            assert r_b.status_code == 200
            trace_b = r_b.json()["trace_id"]

            # Operators DENIED (403) on lessons admin endpoints
            assert (await lan.post(f"/cognitive/lessons/{lsn_id}/confirm", headers=h_alice)).status_code == 403
            assert (await lan.get("/cognitive/lessons/export", headers=h_alice)).status_code == 403

            # 3) Cross-principal isolation: Bob MUST NOT see or explain Alice's trace/evaluation!
            bob_traces = (await lan.get("/cognitive/traces", headers=h_bob)).json()
            bob_tids = {it["trace_id"] for it in bob_traces["items"]}
            assert trace_b in bob_tids and trace_a not in bob_tids

            bob_evals = (await lan.get("/cognitive/evaluations", headers=h_bob)).json()
            bob_eids = {it["evaluation_id"] for it in bob_evals["items"]}
            assert eval_a not in bob_eids

            assert (await lan.get(f"/cognitive/traces/{trace_a}/explain", headers=h_bob)).status_code == 403
            assert (await lan.get(f"/cognitive/evaluations/{eval_a}/explain", headers=h_bob)).status_code == 403
            # Even indirect side-channel via POST /cognitive/process FAST_EXPLAIN MUST return 403!
            r_side = await lan.post(
                "/cognitive/process",
                json={"mode": "chat", "message": f"Giải thích quyết định {trace_a}"},
                headers=h_bob,
            )
            assert r_side.status_code == 403

            # Alice CAN explain her own trace; Owner CAN see and explain BOTH Alice's and Bob's traces!
            assert (await lan.get(f"/cognitive/traces/{trace_a}/explain", headers=h_alice)).status_code == 200
            assert (await lan.get(f"/cognitive/traces/{trace_a}/explain", headers=h_owner)).status_code == 200
            assert (await lan.get(f"/cognitive/traces/{trace_b}/explain", headers=h_owner)).status_code == 200
            owner_tids = {it["trace_id"] for it in (await lan.get("/cognitive/traces", headers=h_owner)).json()["items"]}
            assert trace_a in owner_tids and trace_b in owner_tids
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 3. Per-Endpoint Rate Limiting (429 + Retry-After)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_per_endpoint_rate_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limiter = _APIRateLimiter(
        general_per_min=3,
        mutation_per_min=2,
        cognitive_process_per_min=2,
        cognitive_assert_per_min=2,
        window_sec=60.0,
    )
    app, sup, ha, _, _, _ = await _build_app_and_supervisor(
        tmp_path, monkeypatch, api_token="p16-owner-token", rate_limiter=limiter
    )
    try:
        async with _client_for(app, "127.0.0.1", bearer_token="p16-owner-token") as client:
            # POST /cognitive/process -> bucket cognitive_process (limit 2)
            for _ in range(2):
                r = await client.post("/cognitive/process", json={"mode": "chat", "message": "Mở khóa cửa chính"})
                assert r.status_code == 200
            r_proc_429 = await client.post("/cognitive/process", json={"mode": "chat", "message": "Mở khóa cửa chính"})
            assert r_proc_429.status_code == 429 and int(r_proc_429.headers.get("retry-after", "0")) >= 1

            # POST /cognitive/context/assertion -> separate bucket cognitive_assert (limit 2)
            for _ in range(2):
                r = await client.post("/cognitive/context/assertion", json={"kind": "quiet_mode", "value": True})
                assert r.status_code == 200
            r_assert_429 = await client.post("/cognitive/context/assertion", json={"kind": "quiet_mode", "value": True})
            assert r_assert_429.status_code == 429 and int(r_assert_429.headers.get("retry-after", "0")) >= 1

            # GET /cognitive/traces -> general bucket (limit 3)
            for _ in range(3):
                assert (await client.get("/cognitive/traces")).status_code == 200
            r_get_429 = await client.get("/cognitive/traces")
            assert r_get_429.status_code == 429
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 4. Context Assertion Allowlist, Anti-Provenance-Spoofing & Process Anti-Spoofing
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_assertion_and_process_anti_spoofing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, calls, _, _ = await _build_app_and_supervisor(tmp_path, monkeypatch, api_token="p16-owner-token")
    try:
        async with _client_for(app, "127.0.0.1", bearer_token="p16-owner-token") as client:
            # 1) Valid assertion -> strictly source='user_api', fact_type='inferred_context', never mutates observed_facts!
            r_ok = await client.post(
                "/cognitive/context/assertion",
                json={"kind": "guest_present", "value": True, "room_id": "phong_khach", "ttl_sec": 1800, "note": "Có khách chơi"},
            )
            assert r_ok.status_code == 200
            body_ok = r_ok.json()
            assert body_ok["mutates_observed_facts"] is False
            assert body_ok["assertion"]["source"] == "user_api"
            assert body_ok["assertion"]["fact_type"] == "inferred_context"

            ctx_after = (await client.get("/cognitive/context")).json()
            assert ctx_after["inferred_context"]["guest_present"] is True
            assert ctx_after["observed_facts"]["presence"]["people_home_count"] == 1

            # 2) Client attempting to spoof provenance/fact_type/origin on assertion -> 422 rejected!
            for bad_payload in (
                {"kind": "guest_present", "value": True, "source": "explicit_user_chat"},
                {"kind": "guest_present", "value": True, "fact_type": "observed_fact"},
                {"kind": "guest_present", "value": True, "provenance": "user_manual_confirmed"},
                {"kind": "guest_present", "value": True, "server_origin": "user_direct_ui"},
                {"kind": "guest_present", "value": True, "ai_self": True},
                {"kind": "disallowed_kind", "value": True},
                {"kind": "guest_present", "value": True, "ttl_sec": 10},
                {"kind": "guest_present", "value": True, "ttl_sec": 999999},
            ):
                r_bad = await client.post("/cognitive/context/assertion", json=bad_payload)
                assert r_bad.status_code == 422, f"Expected 422 for {bad_payload}, got {r_bad.status_code}"

            # 3) Client attempting to spoof server_origin / bypass Gate / direct HA service on /cognitive/process -> 422!
            for bad_proc in (
                {"mode": "chat", "message": "Tắt đèn", "server_origin": "user_direct_ui"},
                {"mode": "chat", "message": "Tắt đèn", "command_origin": "user_manual_confirmed"},
                {"mode": "chat", "message": "Tắt đèn", "user_manual_confirmed": True},
                {"mode": "chat", "message": "Tắt đèn", "ai_self": True},
                {"mode": "chat", "message": "Tắt đèn", "auto_confirm": True},
                {"mode": "chat", "message": "Tắt đèn", "bypass_gate": True},
                {"mode": "direct_ha", "message": "lock.unlock"},
            ):
                r_bp = await client.post("/cognitive/process", json=bad_proc)
                assert r_bp.status_code == 422, f"Expected 422 for {bad_proc}, got {r_bp.status_code}"
            assert len(calls) == 0
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 5. Lessons API Lifecycle, Confirmed Protection, Pagination & Secret Redaction
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_lessons_api_confirmed_protection_pagination_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, _, _, mem = await _build_app_and_supervisor(tmp_path, monkeypatch, api_token="p16-owner-token")
    try:
        # Seed lessons across all distinct statuses
        now = time.time()
        ids: dict[str, str] = {}
        for st, key in (
            ("candidate", "light:light.pk:lighting_or_fan_off:day:c"),
            ("confirmed", "climate:climate.ac_nguyen:climate_adjust:evening:27c"),
            ("stale_review", "cover:cover.rem:cover_schedule:morning:s"),
            ("deactivated", "fan:fan.pk:lighting_or_fan_off:day:d"),
            ("superseded", "climate:climate.ac_khach:climate_adjust:day:sup"),
        ):
            r = await mem.upsert_reusable_lesson(
                lesson_key=key,
                domain=key.split(":")[0],
                entity_id=key.split(":")[1],
                decision_type=key.split(":")[2],
                context_signature="sig",
                lesson_text=f"Lesson status={st}",
                status=st,
                confidence=0.85 if st == "confirmed" else 0.55,
                now_ts=now,
            )
            ids[st] = r["lesson_id"]

        async with _client_for(app, "127.0.0.1", bearer_token="p16-owner-token") as client:
            # Listing distinguishes all statuses + supports pagination & filtering
            r_all = await client.get("/cognitive/lessons?limit=2&offset=0")
            assert r_all.status_code == 200
            d_all = r_all.json()
            assert d_all["total"] == 5 and len(d_all["items"]) == 2 and d_all["has_more"] is True
            for st in ("candidate", "confirmed", "stale_review", "deactivated", "superseded"):
                assert d_all["by_status"][st] == 1

            assert (await client.get("/cognitive/lessons?status=invalid_status")).status_code == 400
            assert (await client.get("/cognitive/lessons?limit=999")).status_code == 400

            # Confirm candidate lesson -> transitions to confirmed
            r_conf = await client.post(f"/cognitive/lessons/{ids['candidate']}/confirm")
            assert r_conf.status_code == 200 and r_conf.json()["lesson"]["status"] == "confirmed"
            # Confirming deactivated lesson -> 409 Conflict
            assert (await client.post(f"/cognitive/lessons/{ids['deactivated']}/confirm")).status_code == 409

            # Deactivating a CONFIRMED lesson WITHOUT confirm_override=True -> 409 Conflict (protected!)
            r_prot = await client.post(
                f"/cognitive/lessons/{ids['confirmed']}/deactivate",
                json={"reason": "Không muốn dùng nữa"},
            )
            assert r_prot.status_code == 409
            still_conf = await mem.get_reusable_lesson(ids["confirmed"])
            assert still_conf is not None and still_conf["status"] == "confirmed"

            # Deactivating WITH confirm_override=True + reason -> status='deactivated' (audit preserved, NOT deleted!)
            r_deact = await client.post(
                f"/cognitive/lessons/{ids['confirmed']}/deactivate",
                json={"reason": "Chủ nhà đổi thói quen mùa đông", "confirm_override": True},
            )
            assert r_deact.status_code == 200 and r_deact.json()["lesson"]["status"] == "deactivated"
            kept_row = await mem.get_reusable_lesson(ids["confirmed"])
            assert kept_row is not None and kept_row["status"] == "deactivated"

            # Export clean JSON with zero secret leakage
            r_exp = await client.get("/cognitive/lessons/export")
            assert r_exp.status_code == 200 and r_exp.json()["count"] == 5

        # Verify recursive redaction strips every secret pattern
        dirty = {
            "api_key": "sk-live-secret-1234567890",
            "ha_token": "eyJhbGciOiJIUzI1NiJ9.secretpayload",
            "nested": {"_gate_token": "secret", "note": "Header was Bearer supersecrettoken999"},
            "safe": "Đèn phòng khách",
        }
        clean = redact_sensitive_payload(dirty)
        assert clean["api_key"] == "[REDACTED]"
        assert clean["ha_token"] == "[REDACTED]"
        assert clean["nested"]["_gate_token"] == "[REDACTED]"
        assert "supersecrettoken999" not in clean["nested"]["note"]
        assert clean["safe"] == "Đèn phòng khách"
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 6. Direct `run_manager_cycle()` Trace Linkage (Zero Orphan Execution Records!)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_direct_run_manager_cycle_trace_linkage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    st_away = _default_states()
    st_away["person.nguyen"]["state"] = "not_home"
    app, sup, ha, calls, _, mem = await _build_app_and_supervisor(
        tmp_path, monkeypatch, states=st_away, api_token="p16-owner-token"
    )
    sup.set_mode("full_auto")
    try:
        async def _fake_eval_exec(brain: Any, snap: dict[str, Any], evs: list[Any]) -> AIPlan:
            return AIPlan(
                manager="home_manager",
                summary="Tắt đèn bếp đang bật không cần thiết",
                actions=[
                    ProposedAction(
                        domain="light",
                        service="turn_off",
                        entity_id="light.bep",
                        reason="Tiết kiệm điện",
                        manager="home_manager",
                        expected_state="off",
                    )
                ],
                risk_level="low",
                no_action_needed=False,
            )

        monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_eval_exec)

        # Call via HTTP POST /managers/home_manager/evaluate (direct standalone run_manager_cycle!)
        async with _client_for(app, "127.0.0.1", bearer_token="p16-owner-token") as client:
            r_eval = await client.post("/managers/home_manager/evaluate")
            assert r_eval.status_code == 200
            body = r_eval.json()
            assert "_raw_exec_results" not in body
            tid = body["trace_id"]
            assert tid and tid.startswith("trc_")

            # Parent cognitive_traces record MUST exist with trigger_source='manager_cycle'!
            tr = await mem.get_cognitive_trace(tid)
            assert tr is not None and tr["trigger_source"] == "manager_cycle"
            evals = await mem.get_evaluations_by_trace(tid)
            atts = await mem.get_attempts_by_trace(tid)
            assert len(evals) == 1 and evals[0]["trace_id"] == tid
            assert len(atts) == 1 and atts[0]["trace_id"] == tid and atts[0]["evaluation_id"] == evals[0]["evaluation_id"]
            assert evals[0]["evaluation_id"] in tr["trace"]["linked"]["evaluation_ids"]
            assert atts[0]["attempt_id"] in tr["trace"]["linked"]["attempt_ids"]

            # 0-LLM DecisionExplainer explains the direct manager cycle cleanly over HTTP!
            exp = (await client.get(f"/cognitive/traces/{tid}/explain")).json()
            assert exp["found"] is True and exp["llm_used"] is False
            assert exp["verdict"] == "success"
            assert exp["execution_attempts"][0]["attempt_id"] == atts[0]["attempt_id"]

        # Also verify direct run_manager_cycle on no_action_needed creates a linked cognitive_traces row
        async def _fake_eval_noop(brain: Any, snap: dict[str, Any], evs: list[Any]) -> AIPlan:
            return AIPlan(manager="home_manager", summary="Mọi thứ ổn định", actions=[], risk_level="low", no_action_needed=True)

        monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_eval_noop)
        out_noop = await sup.run_manager_cycle("home_manager")
        tr_noop = await mem.get_cognitive_trace(out_noop["trace_id"])
        assert tr_noop is not None and tr_noop["outcome"] == "no_action_needed"
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 7. Full End-to-End Regression Across All Pipelines + Timeouts + Gate Refusals
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_full_e2e_all_pipelines_timeouts_and_0_llm_explain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, calls, flags, mem = await _build_app_and_supervisor(tmp_path, monkeypatch, api_token="p16-owner-token")
    sup.set_mode("full_auto")
    try:
        async with _client_for(app, "127.0.0.1", bearer_token="p16-owner-token") as client:
            # 1) Chat -> CognitiveRouter -> CognitiveOrchestrator -> Gate -> Verify -> Reflect
            async def _fake_chat_ok(msg: str, hctx: dict[str, Any], history: Any = None) -> dict[str, Any]:
                return {
                    "reply": "Dạ em đã tắt đèn phòng khách rồi ạ!",
                    "actions": [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
                    "verify_camera": None,
                    "provider_used": "test",
                    "model_used": "v1",
                    "used_fallback": False,
                    "latency_ms": 8,
                    "error": None,
                }

            monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat_ok)
            r_chat = await client.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn phòng khách"})
            assert r_chat.status_code == 200
            chat_d = r_chat.json()
            assert chat_d["pipeline_profile"] == PROFILE_CHAT_DIRECT_CONTROL
            assert chat_d["actions"][0]["verified"] is True
            tid_chat = chat_d["trace_id"]

            # 2) Direct UI (POST /actions/execute) -> Gate -> Verify
            r_ui = await client.post(
                "/actions/execute",
                json={"domain": "light", "service": "turn_on", "entity_id": "light.pk", "reason": "UI test"},
            )
            assert r_ui.status_code == 200 and r_ui.json()["result"]["verified"] is True
            tid_ui = r_ui.json()["result"]["trace_id"]

            # 3) EventBatch -> Context -> Cognitive trace
            async def _fake_hm(brain: Any, snap: dict[str, Any], evs: list[Any]) -> AIPlan:
                return AIPlan(manager="home_manager", summary="Đã kiểm tra sự kiện", actions=[], risk_level="low", no_action_needed=True)

            monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_hm)
            await sup.handle_event_batch(
                [
                    NormalizedEvent(
                        timestamp=time.time(),
                        entity_id="binary_sensor.cd_khach",
                        domain="binary_sensor",
                        old_state="on",
                        new_state="off",
                        friendly_name="CD khách",
                        severity="important",
                        category="home",
                    )
                ]
            )
            r_eb = await client.get("/cognitive/traces?trigger_source=event_batch&limit=5")
            assert r_eb.status_code == 200 and r_eb.json()["total"] >= 1

            # 4) Proactive -> CognitiveRouter -> Gate (real inverter fault preserved!)
            sup.context_engine._states["sensor.inverter_fault_code"] = {
                "entity_id": "sensor.inverter_fault_code",
                "state": "F12_OVERLOAD",
                "attributes": {},
            }
            r_pro = await client.post("/proactive/scan?allow_llm=false")
            assert r_pro.status_code == 200
            pro_topics = {i["topic_key"] for i in r_pro.json()["incidents"]}
            assert "proactive_inverter_fault" in pro_topics
            r_pro_tr = await client.get("/cognitive/traces?trigger_source=proactive_scan&limit=10")
            assert r_pro_tr.status_code == 200 and r_pro_tr.json()["total"] >= 1

            # 5) Planning -> CognitiveOrchestrator -> Gate
            r_plan = await client.post(
                "/cognitive/process",
                json={"mode": "planning", "goal": "Tối ưu pin tối nay", "execute": True},
            )
            assert r_plan.status_code == 200 and r_plan.json()["pipeline_profile"] == PROFILE_FULL_PLANNING
            tid_plan = r_plan.json()["trace_id"]

            # 6) Timeout & Refusal resilience: LLM timeout, HA ReadTimeout, and Gate Kill Switch refusal
            async def _timeout_chat(*args: Any, **kwargs: Any) -> Any:
                raise asyncio.TimeoutError("LLM request timed out")

            monkeypatch.setattr(sup.ai_brain, "chat_butler", _timeout_chat)
            r_llm_to = await client.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn bếp"})
            assert r_llm_to.status_code == 200 and r_llm_to.json()["actions"] == []
            assert (await mem.get_cognitive_trace(r_llm_to.json()["trace_id"]))["outcome"] == "error_fail_closed"

            # HA ReadTimeout during execution -> fails honestly, never claims success!
            monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat_ok)
            flags["timeout"] = True
            r_ha_to = await client.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn phòng khách"})
            assert r_ha_to.status_code == 200
            assert r_ha_to.json()["actions"][0]["executed"] is False
            assert "đã tắt" not in r_ha_to.json()["reply"].lower()
            flags["timeout"] = False

            # Gate Kill Switch refusal
            await sup.set_kill_switch(True, reason="E2E test")
            r_ks = await client.post("/cognitive/process", json={"mode": "chat", "message": "Tắt đèn bếp"})
            assert r_ks.status_code == 200 and r_ks.json()["actions"] == []
            assert "kill switch" in r_ks.json()["reply"].lower()
            await sup.set_kill_switch(False)

            # 7) Explain traces & evaluations strictly 0-LLM (forbid AIBrain calls!)
            async def _forbid_llm(*args: Any, **kwargs: Any) -> Any:
                raise AssertionError("Explain endpoint MUST be strictly 0-LLM!")

            monkeypatch.setattr(sup.ai_brain, "chat_butler", _forbid_llm)
            monkeypatch.setattr(sup.ai_brain, "_call_provider", _forbid_llm)
            for tid in (tid_chat, tid_ui, tid_plan):
                r_ex = await client.get(f"/cognitive/traces/{tid}/explain")
                assert r_ex.status_code == 200
                ex_d = r_ex.json()
                assert ex_d["found"] is True and ex_d["llm_used"] is False

            # Verify pagination across traces & evaluations
            r_pg1 = (await client.get("/cognitive/traces?limit=2&offset=0")).json()
            r_pg2 = (await client.get("/cognitive/traces?limit=2&offset=2")).json()
            assert r_pg1["total"] >= 4 and len(r_pg1["items"]) == 2 and r_pg1["has_more"] is True
            assert {x["trace_id"] for x in r_pg1["items"]}.isdisjoint({x["trace_id"] for x in r_pg2["items"]})
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# 8. Repeated Idempotent Migration on Real Backup DB Copy
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phase1_6_repeated_idempotent_migration_on_backup_db_copy(tmp_path: Path) -> None:
    from tests.test_phase1_5_selective_orchestrator import _seed_legacy_baseline_db

    copy_db = tmp_path / "backup_p16_copy.db"
    _seed_legacy_baseline_db(copy_db)

    # Run full initialization + recovery 3 times consecutively (idempotency proof)
    for run_idx in range(3):
        mem = MemoryEngine(copy_db)
        await mem.initialize()
        aq = ApprovalQueue(mem, None, None)
        await aq.initialize()
        rec_a = await aq.recover_interrupted()
        rec_e = await mem.recover_interrupted_executions()
        if run_idx > 0:
            assert rec_a == 0 and rec_e["recovered_attempts"] == 0
        if run_idx == 0:
            await mem.save_cognitive_trace(
                {
                    "trace_id": "trc_p16_idem",
                    "trigger_source": "api_cognitive",
                    "pipeline_profile": PROFILE_FAST_EXPLAIN,
                    "input_summary": "Idempotency check",
                    "complexity": "simple",
                    "risk_level": "low",
                    "confidence": 0.95,
                    "outcome": "explained_0_llm",
                    "explanation": {"observed_facts": [], "inferred_context": [], "unknowns_and_gaps": []},
                    "trace": {"owner_id": "local_owner", "stages": ["OBSERVE", "DECIDE", "REFLECT"]},
                }
            )
        assert mem._conn is not None
        async with mem._conn.execute("SELECT summary FROM episodic_memories WHERE event_type = 'climate_adjust'") as cur:
            ep_row = await cur.fetchone()
        assert ep_row is not None and ep_row[0] == "Legacy episode"
        integ = await mem.check_integrity()
        assert integ["ok"] is True
        got = await mem.get_cognitive_trace("trc_p16_idem")
        assert got is not None and got["pipeline_profile"] == PROFILE_FAST_EXPLAIN
        await mem.close()


# ----------------------------------------------------------------------
# 9. AST Security, Zero Bypass, Thin Orchestrator & Zero Device Monitoring
# ----------------------------------------------------------------------
def test_phase1_6_ast_security_zero_bypass_and_zero_monitoring() -> None:
    api_dir = ADDON_ROOT / "src" / "house_manager" / "api"
    engines_dir = ADDON_ROOT / "src" / "house_manager" / "engines"

    orch_lines = (engines_dir / "cognitive_orchestrator.py").read_text(encoding="utf-8").splitlines()
    assert len(orch_lines) <= 260, f"CognitiveOrchestrator exceeded <=260 LOC: {len(orch_lines)}"

    cog_api_text = (api_dir / "cognitive_routes.py").read_text(encoding="utf-8")
    tree = ast.parse(cog_api_text)
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                called.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                called.add(node.func.id)
    forbidden = {
        "execute_plan",
        "execute_plan_paced",
        "rollback_entity",
        "rollback_plan",
        "bind_single_gate",
        "call_service",
        "set_kill_switch",
        "set_mode",
        "chat_butler",
        "complete_json",
    }
    assert called.isdisjoint(forbidden), f"cognitive_routes.py has forbidden calls: {called & forbidden}"
    low = cog_api_text.lower()
    assert "device_health" not in low and "offline_monitor" not in low and "stale_monitor" not in low
