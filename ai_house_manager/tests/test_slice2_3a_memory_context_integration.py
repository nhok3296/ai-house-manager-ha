"""Slice 2.3A regression suite: MemoryContextAdapter, ChatContextBuilder & ToolRegistry integration."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import Any

import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.config import AppConfig
from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.chat_context_builder import ChatContextBuilder
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.memory_context_adapter import build_memory_context
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.owner_assertions import OwnerAssertionEngine, OwnerAssertionInput
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ
from house_manager.engines.tool_registry import ToolRegistry

ADDON_ROOT = Path(__file__).resolve().parent.parent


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


async def _seed_all_tiers(mem: MemoryEngine, now_ts: float, *, assertion_season: str | None = "summer_hot") -> None:
    conn = mem._conn
    assert conn is not None
    lock = asyncio.Lock()

    # Tier 4: legacy NULL provenance (with secret) + stale_review lesson + deactivated lesson
    await mem.upsert_semantic(
        key="habit:climate.ac_master:legacy",
        category="learned_habit",
        subject="climate.ac_master",
        content="Legacy ac_master Bearer supersecrettoken999",
        source="behavioral_distill",
        metadata={"preferred_state": "24.0", "period": "evening"},
    )
    await mem.upsert_reusable_lesson(
        lesson_key="climate:climate.ac_master:stale",
        domain="climate",
        entity_id="climate.ac_master",
        decision_type="climate_adjust",
        context_signature="evening",
        lesson_text="Stale lesson",
        status="stale_review",
        confidence=0.7,
    )
    await mem.upsert_reusable_lesson(
        lesson_key="climate:climate.ac_master:deact",
        domain="climate",
        entity_id="climate.ac_master",
        decision_type="climate_adjust",
        context_signature="evening",
        lesson_text="Deactivated lesson",
        status="deactivated",
        confidence=0.9,
    )

    # Tier 3: behavioral clean_vote
    ingest = BehavioralIngestEngine(conn, lock)
    rollup = BehavioralRollupEngine(conn, lock)
    await ingest.ingest_event(
        BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=datetime.datetime(2026, 7, 8, 22, 0, 0, tzinfo=VN_TZ).timestamp(),
            from_state="off",
            to_state="25.0",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="s23a_c1",
            season="summer_hot",
        )
    )
    await rollup.rebuild_open_month_rollup("2026-07", now_ts=now_ts)

    # Tier 2: user_edited_habit (conflicts with owner assertion '27.0' -> opens conflict!) + confirmed lesson
    await mem.upsert_semantic(
        key="habit:climate.ac_master:evening",
        category="learned_habit",
        subject="climate.ac_master",
        content="User pinned 26.5",
        source="user_edited_habit",
        metadata={"preferred_state": "26.5", "period": "evening", "user_edited": True},
    )
    await mem.upsert_reusable_lesson(
        lesson_key="climate:climate.ac_master:conf",
        domain="climate",
        entity_id="climate.ac_master",
        decision_type="climate_adjust",
        context_signature="evening",
        lesson_text="Confirmed 26.5",
        status="confirmed",
        confidence=0.9,
    )

    # Tier 1: active durable assertion + expired temp + revoked
    oas = OwnerAssertionEngine(conn, lock)
    await oas.create_assertion(
        OwnerAssertionInput(
            assertion_key="ac_master:evening",
            assertion_kind="durable_preference",
            desired_value="27.0",
            entity_id="climate.ac_master",
            period="evening",
            day_type="weekday",
            season=assertion_season,
        ),
        caller_principal=_owner_principal(),
        now_ts=now_ts - 100.0,
    )
    await oas.create_assertion(
        OwnerAssertionInput(
            assertion_key="ac_master:exp",
            assertion_kind="temporary_preference",
            desired_value="22.5",
            entity_id="climate.ac_master",
            period="evening",
            ttl_sec=10.0,
        ),
        caller_principal=_owner_principal(),
        now_ts=now_ts - 50.0,
    )
    r_rev = await oas.create_assertion(
        OwnerAssertionInput(
            assertion_key="ac_master:rev",
            assertion_kind="durable_preference",
            desired_value="21.0",
            entity_id="climate.ac_master",
            period="evening",
        ),
        caller_principal=_owner_principal(),
        now_ts=now_ts - 40.0,
    )
    await oas.revoke_assertion(r_rev["assertion_id"], caller_principal=_owner_principal(), now_ts=now_ts - 20.0)


@pytest.mark.asyncio
async def test_23a_memory_context_adapter_tiers_conflicts_stale_and_redaction(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "ctx23a.db"))
    await mem.initialize()
    try:
        now_ts = datetime.datetime(2026, 7, 10, 22, 0, 0, tzinfo=VN_TZ).timestamp()
        await _seed_all_tiers(mem, now_ts)

        mctx = await build_memory_context(
            mem._conn,
            query="ac_master",
            entity_id="climate.ac_master",
            domain="climate",
            period="evening",
            day_type="weekday",
            season="summer_hot",
            now_ts=now_ts,
        )

        # 1. Exact 4-tier separation + open_conflicts
        assert len(mctx["active_owner_assertions"]) == 1
        assert mctx["active_owner_assertions"][0]["value"] == "27.0"
        assert mctx["active_owner_assertions"][0]["provenance_tier"] == 1

        assert len(mctx["verified_habits_and_lessons"]) == 2
        assert all(x["provenance_tier"] == 2 for x in mctx["verified_habits_and_lessons"])

        assert len(mctx["behavioral_clean_evidence"]) == 1
        assert mctx["behavioral_clean_evidence"][0]["value"] == "25.0"
        assert mctx["behavioral_clean_evidence"][0]["provenance_tier"] == 3

        assert len(mctx["legacy_memories"]) >= 2
        assert all(x["provenance_tier"] == 4 for x in mctx["legacy_memories"])

        # 2. Stale lesson explicitly flagged, NOT in verified_habits_and_lessons
        stale_items = [x for x in mctx["legacy_memories"] if x.get("freshness") == "stale_review"]
        assert len(stale_items) == 1 and stale_items[0]["is_stale"] is True

        # 3. Open conflict surfaced transparently
        assert len(mctx["open_conflicts"]) >= 1
        assert any(c["left_value"] == "26.5" and c["right_value"] == "27.0" for c in mctx["open_conflicts"])

        # 4. Expired/revoked/deactivated excluded and secret redacted
        serialized = str(mctx)
        assert "22.5" not in serialized
        assert "21.0" not in serialized
        assert "Deactivated lesson" not in serialized
        assert "supersecrettoken999" not in serialized
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_23a_chat_context_builder_and_tool_registry_integration(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    ctx_eng = ContextEngine(house_profile=cfg.house_profile)
    mem = MemoryEngine(db_path=str(tmp_path / "cb23a.db"))
    await mem.initialize()
    try:
        now_ts = datetime.datetime(2026, 7, 10, 22, 0, 0, tzinfo=VN_TZ).timestamp()
        await _seed_all_tiers(mem, now_ts, assertion_season=None)
        monkeypatch.setattr(
            "house_manager.engines.chat_context_builder.derive_vn_context_dims",
            lambda: ("evening", "weekday"),
        )
        monkeypatch.setattr(
            "house_manager.engines.memory_context_adapter.derive_vn_context_dims",
            lambda: ("evening", "weekday"),
        )

        class _StubUtil:
            def get_status(self) -> dict[str, Any]:
                return {"house_name": "Test House", "open_exterior_doors": [], "rain_level_vi": "Không mưa", "maintenance": []}

        class _StubSup:
            config = cfg
            context_engine = ctx_eng
            memory_engine = mem
            utilities = _StubUtil()
            notifier = None
            current_mode = "readonly"

        sup = _StubSup()
        builder = ChatContextBuilder(sup)
        chat_ctx = await builder.build_chat_context(
            "ac_master",
            home_state={"entities": {}, "presence": {}, "climate": {}, "fans": {}, "lights": {}, "energy": {}, "security": {}, "weather": {}},
        )
        assert "memory_context" in chat_ctx
        assert "learned_preferences" in chat_ctx
        assert len(chat_ctx["epistemic_context"]["confirmed_lessons"]) == 1
        assert len(chat_ctx["memory_context"]["active_owner_assertions"]) == 1
        assert len(chat_ctx["memory_context"]["open_conflicts"]) >= 1

        # ToolRegistry._tool_search_memory returns tiered memory_context & ordered results
        tools = ToolRegistry(sup)
        t_res = await tools._tool_search_memory({"query": "ac_master", "entity_id": "climate.ac_master", "limit": 8})
        assert t_res["count"] >= 3
        assert "memory_context" in t_res
        assert t_res["results"][0]["provenance_tier"] == 1
        assert t_res["results"][0]["value"] == "27.0"
    finally:
        await mem.close()
