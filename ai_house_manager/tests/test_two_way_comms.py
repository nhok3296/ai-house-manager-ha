"""Tests for Việc 5: Two-way communication (5a Mobile Approval, 5b Zalo 2-way, 5c Assist Voice)."""

from __future__ import annotations

import json
import sys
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
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.ha.ws_client import HAWebSocketClient


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _build_comms_supervisor(
    tmp_path: Path,
    monkeypatch,
    *,
    owner_ids: list[str] | None = None,
    zalo_allowed: list[str] | None = None,
    zalo_owners: list[str] | None = None,
) -> tuple[Supervisor, list[tuple[str, str, dict[str, Any]]], list[tuple[str, dict[str, Any]]]]:
    cfg_dir = tmp_path / "cfg_comms"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HA_TOKEN", "test_token_123")

    cfg = AppConfig(base_dir=tmp_path)
    cfg.env.ha_token = "test_token_123"
    cfg.settings["provenance"]["owner_ha_user_ids"] = owner_ids if owner_ids is not None else ["owner_1"]
    cfg.settings["notifications"]["zalo_enabled"] = True
    cfg.settings["notifications"]["zalo_allowed_chat_ids"] = zalo_allowed if zalo_allowed is not None else []
    cfg.settings["notifications"]["zalo_owner_chat_ids"] = zalo_owners if zalo_owners is not None else []
    cfg.policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")

    states = [
        {"entity_id": "cover.cong_chinh", "state": "closed", "attributes": {"friendly_name": "Cổng chính"}},
        {"entity_id": "light.pk", "state": "off", "attributes": {"friendly_name": "Đèn phòng khách"}},
    ]
    service_calls: list[tuple[str, str, dict[str, Any]]] = []
    fired_events: list[tuple[str, dict[str, Any]]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/states":
            return httpx.Response(200, json=states)
        if request.method == "GET" and path == "/api/services":
            return httpx.Response(
                200,
                json=[
                    {"domain": "notify", "services": {"mobile_app_iphone_nguyen": {}}},
                    {"domain": "zalo_bot", "services": {"send_message": {}}},
                ],
            )
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            service_calls.append((dom, srv, body))
            if dom == "light" and srv == "turn_on":
                states[1]["state"] = "on"
            elif dom == "cover" and srv == "open_cover":
                states[0]["state"] = "open"
            return httpx.Response(200, json=[{"entity_id": body.get("entity_id", ""), "state": "on"}])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            for st in states:
                if st["entity_id"] == eid:
                    return httpx.Response(200, json=st)
            return httpx.Response(404, json={})
        if request.method == "POST" and path.startswith("/api/events/"):
            ev_type = path[len("/api/events/") :]
            body = json.loads(request.content.decode("utf-8") or "{}")
            fired_events.append((ev_type, body))
            return httpx.Response(200, json={"message": f"Event {ev_type} fired."})
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "test_token_123")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(states)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.2, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "comms_test.db")
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)
    brain = AIBrain()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")
    return sup, service_calls, fired_events


def test_ws_client_subscribes_to_multi_events() -> None:
    ws = HAWebSocketClient("http://ha.local:8123", "tok", on_event=lambda _e: None)  # type: ignore[arg-type]
    for ev in (
        "state_changed",
        "mobile_app_notification_action",
        "zalo_bot_message",
        "zalo_bot_message_received",
        "ai_house_manager_command",
    ):
        assert ev in ws._event_types
    assert ws._event_types[-1] == "state_changed"

    ws_reordered = HAWebSocketClient(
        "http://ha.local:8123",
        "tok",
        on_event=lambda _e: None,  # type: ignore[arg-type]
        event_types=["state_changed", "zalo_bot_message"],
    )
    assert ws_reordered._event_types == ("zalo_bot_message", "state_changed")


@pytest.mark.asyncio
async def test_5a_mobile_app_approval_owner_only_and_hash_verified(tmp_path: Path, monkeypatch) -> None:
    sup, calls, _ = _build_comms_supervisor(tmp_path, monkeypatch, owner_ids=["owner_1"])
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.two_way_comms._zalo_rate_limit = 50

    item = await sup.approval_queue.enqueue(
        [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", reason="Mở cổng")],
        command_origin="chat_ai_extracted",
        risk_tier="SENSITIVE_CONFIRM",
        summary="Mở cổng chính",
    )
    # Mobile notification sent with Approve/Reject actions containing id + hash prefix
    mobile_pushes = [c for c in calls if c[0] == "notify" and c[1] == "mobile_app_iphone_nguyen"]
    assert len(mobile_pushes) == 1
    actions_meta = mobile_pushes[0][2]["data"]["actions"]
    approve_act = next(a["action"] for a in actions_meta if "APPROVE" in a["action"])
    assert item["id"] in approve_act
    assert item["payload_hash"][:12] in approve_act

    # 1. Missing user_id -> denied
    await sup.event_engine.process_raw_event(
        {
            "event_type": "mobile_app_notification_action",
            "data": {"action": approve_act},
            "context": {},
        }
    )
    assert (await sup.approval_queue.get_item(item["id"]))["status"] == "pending"

    # 2. Non-owner user_id -> denied
    await sup.event_engine.process_raw_event(
        {
            "event_type": "mobile_app_notification_action",
            "data": {"action": approve_act},
            "context": {"user_id": "guest_999"},
        }
    )
    assert (await sup.approval_queue.get_item(item["id"]))["status"] == "pending"

    # 3. Bad hash -> denied
    await sup.event_engine.process_raw_event(
        {
            "event_type": "mobile_app_notification_action",
            "data": {"action": f"APPROVE_{item['id']}_deadbeef0000"},
            "context": {"user_id": "owner_1"},
        }
    )
    assert (await sup.approval_queue.get_item(item["id"]))["status"] == "pending"

    # 4. Valid owner + valid hash -> approved and executed once
    await sup.event_engine.process_raw_event(
        {
            "event_type": "mobile_app_notification_action",
            "data": {"action": approve_act},
            "context": {"user_id": "owner_1"},
        }
    )
    updated = await sup.approval_queue.get_item(item["id"])
    assert updated["status"] == "approved"
    assert any(c[0] == "cover" and c[1] == "open_cover" for c in calls)

    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_5b_zalo_two_way_allowlist_dedup_and_owner_only_approve(tmp_path: Path, monkeypatch) -> None:
    # Empty allowlist -> denies all
    sup_empty, calls_empty, _ = _build_comms_supervisor(tmp_path / "e", monkeypatch, zalo_allowed=[], zalo_owners=[])
    await sup_empty.memory_engine.initialize()
    await sup_empty.approval_queue.initialize()
    await sup_empty.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_stranger", "message_id": "m1", "text": "bật đèn phòng khách"},
        }
    )
    assert calls_empty == []
    await sup_empty.ha_rest.close()
    await sup_empty.memory_engine.close()

    # Allowlisted guest + owner
    sup, calls, _ = _build_comms_supervisor(
        tmp_path / "a",
        monkeypatch,
        zalo_allowed=["chat_owner", "chat_guest"],
        zalo_owners=["chat_owner"],
    )
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.two_way_comms._zalo_rate_limit = 50

    async def _fake_chat(msg: str, house_ctx: Any, history: Any = None) -> dict[str, Any]:
        return {
            "reply": "Đã xử lý yêu cầu: " + msg,
            "actions": [ProposedAction(domain="light", service="turn_on", entity_id="light.pk", reason="Bật đèn")],
            "provider_used": "mock",
            "model_used": "mock",
        }

    monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat)

    # Guest sends normal chat -> goes through chat_with_butler & replies to chat_guest
    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_guest", "message_id": "m2", "text": "bật đèn phòng khách"},
        }
    )
    assert any(c[0] == "zalo_bot" and c[2].get("chat_id") == "chat_guest" for c in calls)

    # Duplicate message_id -> ignored
    prev_zalo_count = len([c for c in calls if c[0] == "zalo_bot"])
    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_guest", "message_id": "m2", "text": "bật đèn phòng khách"},
        }
    )
    assert len([c for c in calls if c[0] == "zalo_bot"]) == prev_zalo_count

    # Pending approval: guest cannot approve via Zalo, owner CAN approve via Zalo
    item = await sup.approval_queue.enqueue(
        [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", reason="Mở cổng")],
        command_origin="chat_ai_extracted",
        risk_tier="SENSITIVE_CONFIRM",
        summary="Mở cổng chính",
    )
    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_guest", "message_id": "m3", "text": f"duyệt {item['id']}"},
        }
    )
    assert (await sup.approval_queue.get_item(item["id"]))["status"] == "pending"

    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_owner", "message_id": "m4", "text": f"duyệt {item['id']}"},
        }
    )
    assert (await sup.approval_queue.get_item(item["id"]))["status"] == "approved"

    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_5c_assist_voice_command_anonymous_queues_sensitive_and_replies_with_request_id(
    tmp_path: Path, monkeypatch
) -> None:
    sup, calls, fired = _build_comms_supervisor(tmp_path, monkeypatch)
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.two_way_comms._zalo_rate_limit = 50

    async def _fake_chat(msg: str, house_ctx: Any, history: Any = None) -> dict[str, Any]:
        return {
            "reply": "Đề xuất mở cổng đã được đưa vào hàng đợi duyệt.",
            "actions": [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", reason="Mở cổng")],
            "provider_used": "mock",
            "model_used": "mock",
        }

    monkeypatch.setattr(sup.ai_brain, "chat_butler", _fake_chat)

    await sup.event_engine.process_raw_event(
        {
            "event_type": "ai_house_manager_command",
            "data": {"request_id": "req_voice_123", "text": "mở cổng chính"},
        }
    )

    # Sensitive cover action MUST NOT execute directly; must queue!
    assert not any(c[0] == "cover" and c[1] == "open_cover" for c in calls)
    pending = await sup.approval_queue.list_items(status="pending")
    assert len(pending) == 1

    # Reply event fired with matching request_id
    replies = [e for e in fired if e[0] == "ai_house_manager_reply"]
    assert len(replies) == 1
    assert replies[0][1]["request_id"] == "req_voice_123"
    assert "hàng đợi" in replies[0][1]["reply"].lower() or pending[0]["id"] in str(replies[0][1])

    await sup.ha_rest.close()
    await sup.memory_engine.close()


@pytest.mark.asyncio
async def test_ws_subscribe_events_waits_for_matching_id_beyond_5_messages_and_times_out() -> None:
    import asyncio as _asyncio

    class _FakeWS:
        def __init__(self, frames: list[str], *, hang: bool = False) -> None:
            self.sent: list[dict[str, Any]] = []
            self._frames = list(frames)
            self._hang = hang

        async def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

        async def recv(self) -> str:
            if self._frames:
                return self._frames.pop(0)
            if self._hang:
                await _asyncio.sleep(5.0)
            raise RuntimeError("eof")

    ws = HAWebSocketClient("http://ha.local:8123", "tok", on_event=lambda _e: None)  # type: ignore[arg-type]
    frames = [json.dumps({"type": "event", "event": {"i": i}}) for i in range(7)]
    frames.append(json.dumps({"id": 999, "type": "result", "success": False}))
    frames.append(json.dumps({"id": 1, "type": "result", "success": True}))
    fake_ws = _FakeWS(frames)
    await ws._subscribe_events(fake_ws, "zalo_bot_message", timeout_sec=1.0)
    assert fake_ws.sent[0]["event_type"] == "zalo_bot_message"

    fake_hang = _FakeWS([], hang=True)
    with pytest.raises(RuntimeError, match="Timed out"):
        await ws._subscribe_events(fake_hang, "state_changed", timeout_sec=0.05)


@pytest.mark.asyncio
async def test_5b_zalo_strict_approve_vs_reject_variants(tmp_path: Path, monkeypatch) -> None:
    sup, _calls, _ = _build_comms_supervisor(
        tmp_path,
        monkeypatch,
        zalo_allowed=["chat_owner"],
        zalo_owners=["chat_owner"],
    )
    await sup.memory_engine.initialize()
    await sup.approval_queue.initialize()
    sup.two_way_comms._zalo_rate_limit = 50

    async def _no_chat(msg: str, house_ctx: Any, history: Any = None) -> dict[str, Any]:
        return {"reply": "ok", "actions": [], "provider_used": "mock", "model_used": "mock"}

    monkeypatch.setattr(sup.ai_brain, "chat_butler", _no_chat)

    for idx, reject_txt in enumerate(("từchối", "tuchoi", "từ chối", "/reject")):
        item = await sup.approval_queue.enqueue(
            [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", reason="Mở cổng")],
            command_origin="chat_ai_extracted",
            risk_tier="SENSITIVE_CONFIRM",
            summary=f"Mở cổng {idx}",
        )
        await sup.event_engine.process_raw_event(
            {
                "event_type": "zalo_bot_message",
                "data": {"chat_id": "chat_owner", "message_id": f"rej_{idx}", "text": f"{reject_txt} {item['id']}"},
            }
        )
        assert (await sup.approval_queue.get_item(item["id"]))["status"] == "rejected"

    item_amb = await sup.approval_queue.enqueue(
        [ProposedAction(domain="cover", service="open_cover", entity_id="cover.cong_chinh", reason="Mở cổng")],
        command_origin="chat_ai_extracted",
        risk_tier="SENSITIVE_CONFIRM",
        summary="Mở cổng mơ hồ",
    )
    for idx, amb_txt in enumerate(
        (f"duyệt {item_amb['id']} nhưng chờ chút", f"không duyệt {item_amb['id']}", f"ok {item_amb['id']}")
    ):
        await sup.event_engine.process_raw_event(
            {
                "event_type": "zalo_bot_message",
                "data": {"chat_id": "chat_owner", "message_id": f"amb_{idx}", "text": amb_txt},
            }
        )
        assert (await sup.approval_queue.get_item(item_amb["id"]))["status"] == "pending"

    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_owner", "message_id": "ok_1", "text": f"duyet {item_amb['id']}"},
        }
    )
    assert (await sup.approval_queue.get_item(item_amb["id"]))["status"] == "approved"

    item_app = await sup.approval_queue.enqueue(
        [ProposedAction(domain="cover", service="close_cover", entity_id="cover.cong_chinh", reason="Đóng cổng")],
        command_origin="chat_ai_extracted",
        risk_tier="SENSITIVE_CONFIRM",
        summary="Đóng cổng approve",
    )
    await sup.event_engine.process_raw_event(
        {
            "event_type": "zalo_bot_message",
            "data": {"chat_id": "chat_owner", "message_id": "ok_2", "text": f"approve {item_app['id']}"},
        }
    )
    assert (await sup.approval_queue.get_item(item_app["id"]))["status"] == "approved"

    await sup.ha_rest.close()
    await sup.memory_engine.close()
