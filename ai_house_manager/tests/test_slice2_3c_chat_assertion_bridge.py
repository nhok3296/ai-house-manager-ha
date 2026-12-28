"""Slice 2.3C regression suite: Chat-to-Assertion Safe Bridge, intent classification & fail-closed AuthZ."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.config import AppConfig
from house_manager.engines.chat_assertion_bridge import (
    classify_chat_assertion_intent,
    process_chat_assertion_bridge,
)
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.owner_assertions import OwnerAssertionEngine, OwnerAssertionInput
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ
from house_manager.main import create_app

ADDON_ROOT = Path(__file__).resolve().parent.parent


def _service_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="ha_ingress_service",
        role="service_reader",
        scopes=ROLE_SCOPES["service_reader"],
        auth_method="trusted_local_peer",
        principal_kind="service",
        service_verified=True,
        human_verified=False,
        human_id="spoofed_user_id",  # user_id != None MUST NOT bypass human_verified!
        human_role=None,
    )


def _operator_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="ha_op",
        role="operator",
        scopes=ROLE_SCOPES["operator"],
        auth_method="scoped_bearer",
        principal_kind="human",
        service_verified=False,
        human_verified=True,
        human_id="ha_op",
        human_role="operator",
    )


def _owner_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="owner_ha_1",
        role="owner",
        scopes=ROLE_SCOPES["owner"],
        auth_method="primary_bearer",
        principal_kind="human",
        service_verified=False,
        human_verified=True,
        human_id="owner_ha_1",
        human_role="owner",
    )


def test_23c_intent_classification_filters_questions_quotes_and_single_overrides() -> None:
    # Questions, quotes, examples, hypotheticals, and single commands -> intent='none'
    for msg in (
        "Từ nay buổi tối đặt điều hòa 26 độ phải không?",
        'Anh nói "từ nay luôn đặt điều hòa 25 độ" là đùa thôi',
        "Ví dụ từ nay luôn đặt điều hòa phòng ngủ 26 độ",
        "Nếu như từ nay luôn đặt điều hòa 24 độ thì sao",
        "Đặt điều hòa phòng ngủ 25 độ",
        "Tắt đèn phòng khách giúp em",
    ):
        res = classify_chat_assertion_intent(msg)
        assert res.intent == "none", f"Expected none for {msg!r}, got {res}"

    # Ambiguous remember without value/commitment -> needs_confirmation
    amb = classify_chat_assertion_intent("Nhớ giúp điều hòa phòng ngủ nhé")
    assert amb.intent == "needs_confirmation"

    # Temporary preference clamps TTL to 86400s
    tmp = classify_chat_assertion_intent("Tạm thời trong 30 giờ đặt điều hòa phòng ngủ 26 độ")
    assert tmp.intent == "temporary_preference"
    assert tmp.ttl_sec == 86400.0
    assert tmp.desired_value == "26°C"

    # Explicit durable preference
    dur = classify_chat_assertion_intent("Từ nay buổi tối luôn đặt điều hòa phòng ngủ 26.5 độ")
    assert dur.intent == "durable_preference"
    assert dur.desired_value == "26.5°C"
    assert dur.entity_id == "climate.ac_master"
    assert dur.period == "evening"


@pytest.mark.asyncio
async def test_23c_bridge_authz_protected_baselines_supersession_and_fail_closed(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "bridge23c.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = mem._write_lock
        now_ts = datetime.datetime(2026, 7, 10, 22, 0, 0, tzinfo=VN_TZ).timestamp()

        # 1. Service Principal (even with non-None human_id) cannot create temporary or durable assertion
        r_svc = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Tạm thời trong 2 giờ đặt điều hòa phòng ngủ 26 độ",
            caller_principal=_service_principal(),
            now_ts=now_ts,
        )
        assert r_svc["captured"] is False and r_svc["rejected"] is True

        # 2. Operator CAN create temporary_preference, CANNOT create durable_preference
        r_op_tmp = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Tạm thời trong 2 giờ đặt điều hòa phòng khách 26 độ",
            caller_principal=_operator_principal(),
            now_ts=now_ts,
        )
        assert r_op_tmp["captured"] is True and r_op_tmp["assertion_kind"] == "temporary_preference"

        r_op_dur = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Từ nay buổi tối luôn đặt điều hòa phòng khách 27 độ",
            caller_principal=_operator_principal(),
            now_ts=now_ts,
        )
        assert r_op_dur["captured"] is False and r_op_dur["rejected"] is True

        # 3. Ambiguous intent -> 0 DB writes
        r_amb = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Nhớ giúp điều hòa phòng ngủ nhé",
            caller_principal=_owner_principal(),
            now_ts=now_ts,
        )
        assert r_amb["captured"] is False and r_amb["clarification_required"] is True

        # 4. Protected user_edited_habit / baseline_protection is NOT silently overwritten
        await mem.upsert_semantic(
            key="habit:climate.ac_master:evening",
            category="learned_habit",
            subject="climate.ac_master",
            content="User pinned 26.5",
            source="user_edited_habit",
            metadata={"preferred_state": "26.5", "period": "evening", "user_edited": True},
        )
        r_prot = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Từ nay buổi tối luôn đặt điều hòa phòng ngủ 27.5 độ",
            caller_principal=_owner_principal(),
            now_ts=now_ts,
        )
        assert r_prot["captured"] is False and r_prot["confirmation_required"] is True

        # 5. With explicit confirmation from Owner, creates assertion & opens conflict without deleting history
        r_conf = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Xác nhận ghi đè từ nay buổi tối luôn đặt điều hòa phòng ngủ 27.5 độ",
            caller_principal=_owner_principal(),
            now_ts=now_ts + 10.0,
        )
        assert r_conf["captured"] is True

        # 6. Superseding with a new owner chat assertion preserves chain
        r_sup = await process_chat_assertion_bridge(
            conn,
            lock,
            message="Xác nhận ghi đè từ nay buổi tối luôn đặt điều hòa phòng ngủ 28 độ",
            caller_principal=_owner_principal(),
            now_ts=now_ts + 20.0,
        )
        assert r_sup["captured"] is True
        assert r_sup["superseded_ids"] == [r_conf["assertion_id"]]

        oas = OwnerAssertionEngine(conn, lock)
        chain = await oas.get_supersession_chain("climate.ac_master:evening")
        assert len(chain) == 2 and chain[0]["status"] == "superseded" and chain[1]["status"] == "active"

        # 7. DB unavailable fail-closed
        r_no_db = await process_chat_assertion_bridge(
            None,
            None,
            message="Từ nay buổi tối luôn đặt điều hòa phòng ngủ 26 độ",
            caller_principal=_owner_principal(),
            now_ts=now_ts,
        )
        assert r_no_db["captured"] is False and r_no_db["rejected"] is True
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_23c_http_chat_service_principal_cannot_create_owner_assertion(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-secret-23c")

    mem = MemoryEngine(db_path=str(tmp_path / "http23c.db"))
    await mem.initialize()
    try:
        app = create_app()

        class _FakeOrch:
            async def process_chat(self, message: str, history=None, session_id="default"):
                from house_manager.engines.chat_assertion_bridge import run_chat_bridge_for_supervisor

                br = await run_chat_bridge_for_supervisor(_FakeSup, message)
                return {"reply": "ok", "actions": [], "assertion_bridge": br}

        class _FakeSup:
            memory_engine = mem
            cognitive_orchestrator = _FakeOrch()

            async def chat_with_butler(self, message: str, history=None):
                return await self.cognitive_orchestrator.process_chat(message, history=history)

        app.state.supervisor = _FakeSup()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # 1. Ingress Service Principal without Bearer -> chat succeeds, assertion_bridge REJECTED!
            r_svc = await client.post(
                "/ai/chat",
                json={"message": "Từ nay buổi tối luôn đặt điều hòa phòng ngủ 26.5 độ"},
            )
            assert r_svc.status_code == 200
            assert r_svc.json()["assertion_bridge"]["captured"] is False
            assert r_svc.json()["assertion_bridge"]["rejected"] is True

            # 2. Owner Bearer -> assertion created in owner_assertions!
            r_own = await client.post(
                "/ai/chat",
                json={"message": "Từ nay buổi tối luôn đặt điều hòa phòng ngủ 26.5 độ"},
                headers={"Authorization": "Bearer owner-secret-23c"},
            )
            assert r_own.status_code == 200
            assert r_own.json()["assertion_bridge"]["captured"] is True
    finally:
        await mem.close()
