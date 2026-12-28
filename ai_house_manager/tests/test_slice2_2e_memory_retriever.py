"""Slice 2.2E regression suite: selective memory retriever, provenance priority, redaction & RBAC."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path

import httpx
import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.memory_retriever import RetrievalContext, SelectiveMemoryRetriever
from house_manager.engines.owner_assertions import OwnerAssertionEngine, OwnerAssertionInput
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ
from house_manager.main import create_app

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


@pytest.mark.asyncio
async def test_22e_provenance_priority_exclusion_fts_and_redaction(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "ret22e.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        now_ts = datetime.datetime(2026, 7, 10, 22, 0, 0, tzinfo=VN_TZ).timestamp()

        # Tier 4: legacy semantic (NULL provenance) + candidate lesson + deactivated lesson (excluded)
        await mem.upsert_semantic(
            key="habit:climate.ac_master:legacy",
            category="learned_habit",
            subject="climate.ac_master",
            content="Legacy ac_master Bearer supersecrettoken999",
            source="behavioral_distill",
            metadata={"preferred_state": "24.0", "period": "evening"},
        )
        await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_master:cand",
            domain="climate",
            entity_id="climate.ac_master",
            decision_type="climate_adjust",
            context_signature="evening",
            lesson_text="Candidate 24.5",
            status="candidate",
            confidence=0.6,
        )
        await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_master:deact",
            domain="climate",
            entity_id="climate.ac_master",
            decision_type="climate_adjust",
            context_signature="evening",
            lesson_text="Deactivated old",
            status="deactivated",
            confidence=0.9,
        )

        # Tier 3: behavioral clean_vote aggregate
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
                ha_context_id="ret_c1",
                season="summer_hot",
            )
        )
        await rollup.rebuild_open_month_rollup("2026-07", now_ts=now_ts)

        # Tier 2: user_edited_habit + confirmed lesson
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

        # Tier 1: active durable owner assertion + expired temporary assertion (excluded) + revoked (excluded)
        oas = OwnerAssertionEngine(conn, lock)
        await oas.create_assertion(
            OwnerAssertionInput(
                assertion_key="ac_master:evening",
                assertion_kind="durable_preference",
                desired_value="27.0",
                entity_id="climate.ac_master",
                period="evening",
                day_type="weekday",
                season="summer_hot",
            ),
            caller_principal=_owner_principal(),
            now_ts=now_ts - 100.0,
        )
        await oas.create_assertion(
            OwnerAssertionInput(
                assertion_key="ac_master:expired_tmp",
                assertion_kind="temporary_preference",
                desired_value="23.0",
                entity_id="climate.ac_master",
                period="evening",
                ttl_sec=10.0,
            ),
            caller_principal=_owner_principal(),
            now_ts=now_ts - 50.0,  # already expired at now_ts!
        )
        r_rev = await oas.create_assertion(
            OwnerAssertionInput(
                assertion_key="ac_master:revoked",
                assertion_kind="durable_preference",
                desired_value="22.0",
                entity_id="climate.ac_master",
                period="evening",
            ),
            caller_principal=_owner_principal(),
            now_ts=now_ts - 40.0,
        )
        await oas.revoke_assertion(r_rev["assertion_id"], caller_principal=_owner_principal(), now_ts=now_ts - 20.0)

        retriever = SelectiveMemoryRetriever(conn)
        # Even with an FTS query targeting 'Legacy', Tier 1 owner assertion stays #1 and tiers stay strictly ordered
        results = await retriever.retrieve(
            RetrievalContext(
                query="Legacy",
                entity_id="climate.ac_master",
                domain="climate",
                period="evening",
                day_type="weekday",
                season="summer_hot",
                now_ts=now_ts,
                limit=20,
            )
        )

        tiers = [r["provenance_tier"] for r in results]
        assert tiers == sorted(tiers)
        assert results[0]["layer"] == "owner_assertion"
        assert results[0]["value"] == "27.0"
        assert 2 in tiers and 3 in tiers and 4 in tiers

        # Excluded statuses never appear
        all_vals = {str(r["value"]) for r in results}
        assert "23.0" not in all_vals  # expired temporary
        assert "22.0" not in all_vals  # revoked
        assert "Deactivated old" not in all_vals  # deactivated

        # Secret redaction applied
        for r in results:
            assert "supersecrettoken999" not in str(r)
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22e_selective_api_rbac_read_only(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")

    mem = MemoryEngine(db_path=str(tmp_path / "api22e.db"))
    await mem.initialize()
    try:
        app = create_app()
        app.state.cognitive_api_tokens = {"reader-tok": {"role": "reader", "principal_id": "ha_reader"}}

        class _Sup:
            memory_engine = mem

        app.state.supervisor = _Sup()

        # LAN peer without Bearer -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            assert (await lan_client.get("/memory/selective?entity_id=climate.ac_master")).status_code == 401

        # Ingress Service Principal (SCOPE_READ) & reader Bearer -> 200
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            r1 = await ing_client.get("/memory/selective?entity_id=climate.ac_master")
            assert r1.status_code == 200 and r1.json()["count"] == 0
            r2 = await ing_client.get("/memory/selective", headers={"Authorization": "Bearer reader-tok"})
            assert r2.status_code == 200
    finally:
        await mem.close()
