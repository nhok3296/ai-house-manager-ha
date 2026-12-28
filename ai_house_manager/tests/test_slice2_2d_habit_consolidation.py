"""Slice 2.2D regression suite: quantitative habit drift, 0-LLM consolidation & protected baselines."""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path

import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.engines.behavioral_ingest import BehavioralEvent, BehavioralIngestEngine
from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.habit_consolidation import HabitConsolidationEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.owner_assertions import OwnerAssertionAuthError
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ


def _service_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="ha_ingress_service",
        role="service_reader",
        scopes=ROLE_SCOPES["service_reader"],
        auth_method="trusted_local_peer",
        principal_kind="service",
        service_verified=True,
        human_verified=False,
        human_id=None,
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


@pytest.mark.asyncio
async def test_22d_single_override_no_drift_and_legacy_null_preserved(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "cons_single.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        ingest = BehavioralIngestEngine(conn, lock)
        rollup = BehavioralRollupEngine(conn, lock)
        cons = HabitConsolidationEngine(conn, lock)

        # Seed legacy NULL-provenance semantic row, user-edited habit, and confirmed lesson
        await mem.upsert_semantic(
            key="habit:legacy:null",
            category="learned_habit",
            subject="climate.legacy",
            content="Legacy habit",
            source="behavioral_distill",
            metadata={"preferred_state": "26.0"},
        )
        await mem.upsert_semantic(
            key="habit:climate.ac_master:evening",
            category="learned_habit",
            subject="climate.ac_master",
            content="Owner pinned 26.5",
            source="user_edited_habit",
            metadata={"preferred_state": "26.5", "period": "evening", "user_edited": True},
        )
        await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_master:climate_adjust:evening:26.5",
            domain="climate",
            entity_id="climate.ac_master",
            decision_type="climate_adjust",
            context_signature="evening",
            lesson_text="Keep 26.5",
            status="confirmed",
            confidence=0.9,
        )

        # Only 1 override day -> must NOT trigger drift
        ts = datetime.datetime(2026, 7, 1, 22, 0, 0, tzinfo=VN_TZ).timestamp()
        await ingest.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="24.0",
                channel="ha_physical",
                actor_id="wall_switch",
                ha_context_id="single_1",
                season="summer_hot",
            )
        )
        now_ts = datetime.datetime(2026, 7, 2, 10, 0, 0, tzinfo=VN_TZ).timestamp()
        await rollup.rebuild_open_month_rollup("2026-07", now_ts=now_ts)
        res = await cons.run_consolidation(now_ts=now_ts)
        assert res["status"] == "consolidated"
        assert res["drift_candidates"] == 0

        # Legacy row retains provenance_source IS NULL (no fake backfill)
        async with conn.execute("SELECT provenance_source FROM semantic_memories WHERE mem_key = 'habit:legacy:null'") as cur:
            assert (await cur.fetchone())[0] is None
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22d_quantitative_drift_preserves_protected_data_until_human_accept(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "cons_drift.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        lock = asyncio.Lock()
        ingest = BehavioralIngestEngine(conn, lock)
        rollup = BehavioralRollupEngine(conn, lock)
        cons = HabitConsolidationEngine(conn, lock)

        await mem.upsert_semantic(
            key="habit:climate.ac_master:evening",
            category="learned_habit",
            subject="climate.ac_master",
            content="Owner pinned 26.5",
            source="user_edited_habit",
            metadata={"preferred_state": "26.5", "period": "evening", "user_edited": True},
        )
        lsn = await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_master:climate_adjust:evening:26.5",
            domain="climate",
            entity_id="climate.ac_master",
            decision_type="climate_adjust",
            context_signature="evening",
            lesson_text="Keep 26.5",
            status="confirmed",
            confidence=0.9,
        )

        # Seed 4 clean_vote days at '24.0' (Wednesday..Saturday: 2026-07-01..2026-07-04 -> 3 weekdays + 1 weekend)
        # Use 4 weekdays (2026-07-06..2026-07-09 Mon..Thu) so all 4 share day_type='weekday'
        for d in (6, 7, 8, 9):
            ts = datetime.datetime(2026, 7, d, 22, 0, 0, tzinfo=VN_TZ).timestamp()
            await ingest.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    ts=ts,
                    from_state="off",
                    to_state="24.0",
                    channel="ha_physical",
                    actor_id="wall_switch",
                    ha_context_id=f"d_{d}",
                    season="summer_hot",
                )
            )
        now_ts = datetime.datetime(2026, 7, 10, 10, 0, 0, tzinfo=VN_TZ).timestamp()
        await rollup.rebuild_open_month_rollup("2026-07", now_ts=now_ts)
        res = await cons.run_consolidation(now_ts=now_ts)
        assert res["drift_candidates"] == 1
        assert res["drift_reviews_opened"] == 1

        # Protected user_edited_habit and confirmed lesson MUST NOT be modified automatically!
        async with conn.execute("SELECT source, metadata_json, version FROM semantic_memories WHERE mem_key = 'habit:climate.ac_master:evening'") as cur:
            sem_row = await cur.fetchone()
        assert sem_row["source"] == "user_edited_habit"
        assert json.loads(sem_row["metadata_json"])["preferred_state"] == "26.5"
        kept_lsn = await mem.get_reusable_lesson(lsn["lesson_id"])
        assert kept_lsn is not None and kept_lsn["status"] == "confirmed"

        async with conn.execute("SELECT drift_id, status, independent_days FROM habit_drift_events") as cur:
            dr = await cur.fetchone()
        assert dr is not None and dr["status"] == "pending_owner_review" and int(dr["independent_days"]) == 4

        # Service Principal and Operator cannot resolve drift (live Human Principal + SCOPE_LESSONS_ADMIN required)
        with pytest.raises(OwnerAssertionAuthError):
            await cons.resolve_drift_event(
                dr["drift_id"],
                action="accept",
                caller_principal=_service_principal(),
                now_ts=now_ts + 60.0,
            )
        with pytest.raises(OwnerAssertionAuthError):
            await cons.resolve_drift_event(
                dr["drift_id"],
                action="accept",
                caller_principal=_operator_principal(),
                now_ts=now_ts + 60.0,
            )

        # Verified Owner accepts drift -> updates semantic habit & increments version
        acc = await cons.resolve_drift_event(
            dr["drift_id"],
            action="accept",
            caller_principal=_owner_principal(),
            now_ts=now_ts + 120.0,
            reason="Confirmed new 24.0 preference",
        )
        assert acc["resolved"] is True and acc["status"] == "accepted"
        async with conn.execute("SELECT metadata_json, version FROM semantic_memories WHERE mem_key = 'habit:climate.ac_master:evening'") as cur:
            sem_after = await cur.fetchone()
        assert json.loads(sem_after["metadata_json"])["preferred_state"] == "24.0"
        assert int(sem_after["version"]) == 2
    finally:
        await mem.close()
