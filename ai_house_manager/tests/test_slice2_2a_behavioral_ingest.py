"""Slice 2.2A regression suite: behavioral ingestion, provenance, audit FSM, lock contention & quarantine."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path

import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.engines.behavioral_ingest import (
    BehavioralEvent,
    BehavioralIngestEngine,
    InvalidBehavioralEventError,
    ProvenanceRejectedError,
    has_valid_final_state,
    make_mismatch_sig,
    record_sealed_quarantine_isolated,
)
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ, open_governed_sqlite_connection
from house_manager.engines.stage2_schema import compute_month_rollup_checksum, compute_source_daily_checksum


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


def _human_owner_principal() -> AuthPrincipal:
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
async def test_22a_provenance_verification_blocks_service_and_automation(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "prov.db"))
    await mem.initialize()
    try:
        eng = BehavioralIngestEngine(
            mem._conn,
            asyncio.Lock(),
            owner_ha_user_ids=frozenset({"owner_ha_1"}),
        )
        ts = datetime.datetime(2026, 7, 5, 22, 0, 0, tzinfo=VN_TZ).timestamp()

        # 1. Service Principal cannot submit behavioral evidence
        with pytest.raises(ProvenanceRejectedError):
            await eng.ingest_event(
                BehavioralEvent(
                    entity_id="climate.ac_master",
                    domain="climate",
                    ts=ts,
                    from_state="off",
                    to_state="26.0",
                    channel="human_api",
                    actor_id="ha_ingress_service",
                ),
                caller_principal=_service_principal(),
            )

        # 2. Automation channel / actor / ha_parent_id rejected
        for bad_ev in (
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="26.0",
                channel="automation",
                actor_id="automation.night_ac",
            ),
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="26.0",
                channel="ha_physical",
                actor_id="automation.night_ac",
            ),
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="26.0",
                channel="ha_physical",
                actor_id="remote_1",
                ha_parent_id="parent_ctx_1",
            ),
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="26.0",
                channel="ha_ui",
                actor_id="intruder",
                ha_user_id="non_owner_user",
            ),
        ):
            with pytest.raises(ProvenanceRejectedError):
                await eng.ingest_event(bad_ev)

        # 3. Verified human owner via ha_ui succeeds
        res = await eng.ingest_event(
            BehavioralEvent(
                entity_id="climate.ac_master",
                domain="climate",
                ts=ts,
                from_state="off",
                to_state="26.0",
                channel="ha_ui",
                actor_id="owner_ha_1",
                ha_user_id="owner_ha_1",
                ha_context_id="ctx_ok_1",
                season="summer_hot",
            ),
            caller_principal=_human_owner_principal(),
        )
        assert res["status"] == "ingested"
        assert res["day_category"] == "clean_vote"
        assert res["independent_day_vote"] == 1
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22a_idempotency_replay_and_chain_audit_fsm(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "fsm22a.db"))
    await mem.initialize()
    try:
        eng = BehavioralIngestEngine(mem._conn, asyncio.Lock())
        t1 = datetime.datetime(2026, 7, 10, 21, 10, 0, tzinfo=VN_TZ).timestamp()
        t2 = datetime.datetime(2026, 7, 10, 21, 20, 0, tzinfo=VN_TZ).timestamp()
        t3 = datetime.datetime(2026, 7, 10, 21, 15, 0, tzinfo=VN_TZ).timestamp()

        ev1 = BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=t1,
            from_state="off",
            to_state="cool",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="c1",
            season="summer_hot",
        )
        r1 = await eng.ingest_event(ev1)
        assert r1["status"] == "ingested"
        assert r1["independent_day_vote"] == 1

        # Exact replay -> duplicate_ignored, no extra row
        r1_dup = await eng.ingest_event(ev1)
        assert r1_dup["status"] == "duplicate_ignored"

        # Discontinuous transition at t2 (expects 'cool', got 'heat') -> audit created (still_active=1), vote=0
        ev2 = BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=t2,
            from_state="heat",
            to_state="26.0",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="c2",
            season="summer_hot",
        )
        r2 = await eng.ingest_event(ev2)
        assert r2["status"] == "ingested"
        assert r2["current_chain_mismatch_count"] == 1
        assert r2["chain_mismatch_total"] == 1
        assert r2["independent_day_vote"] == 0
        assert r2["day_category"] == "unsettled"

        # Late-arriving intermediate event at t3 bridges 'cool' -> 'heat' -> resolves mismatch (1->0) & restores clean_vote
        ev3 = BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=t3,
            from_state="cool",
            to_state="heat",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="c3",
            season="summer_hot",
        )
        r3 = await eng.ingest_event(ev3)
        assert r3["status"] == "ingested"
        assert r3["current_chain_mismatch_count"] == 0
        assert r3["chain_mismatch_total"] == 1
        assert r3["independent_day_vote"] == 1
        assert r3["day_category"] == "clean_vote"
    finally:
        await mem.close()


def test_22a_empty_transitions_and_final_state_validation() -> None:
    assert has_valid_final_state([], "26.0") is False
    assert has_valid_final_state([{"to_state": "26.0"}], None) is False
    assert has_valid_final_state([{"to_state": "26.0"}], "   ") is False
    assert has_valid_final_state([{"to_state": "26.0"}], "unknown") is False
    assert has_valid_final_state([{"to_state": "26.0"}], "unavailable") is False
    # Valid falsey-looking string like "0" is accepted
    assert has_valid_final_state([{"to_state": "0"}], "0") is True

    assert make_mismatch_sig(None, "tr_1", "MISSING_INITIAL_FROM_STATE") == "START|tr_1|MISSING_INITIAL_FROM_STATE"
    with pytest.raises(InvalidBehavioralEventError):
        make_mismatch_sig("tr_0", "tr_1", "MISSING_INITIAL_FROM_STATE")
    with pytest.raises(InvalidBehavioralEventError):
        make_mismatch_sig("tr_1", "tr_1", "STATE_CHAIN_DISCONTINUITY")
    with pytest.raises(InvalidBehavioralEventError):
        make_mismatch_sig("tr_0", "tr|bad", "STATE_CHAIN_DISCONTINUITY")


@pytest.mark.asyncio
async def test_22a_sealed_month_quarantine_and_failure_semantics(tmp_path: Path) -> None:
    db_path = tmp_path / "quar22a.db"
    mem = MemoryEngine(db_path=str(db_path))
    await mem.initialize()
    conn2 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    try:
        conn = mem._conn
        assert conn is not None
        # Seal 2026-06 cleanly
        src_cs = await compute_source_daily_checksum(conn, "2026-06")
        rol_cs = await compute_month_rollup_checksum(conn, "2026-06")
        await conn.execute(
            """
            INSERT INTO behavioral_rollup_months (
                year_month, status, dirty, schema_version, canonicalizer_version,
                source_daily_row_count, total_clean_votes_verified,
                source_daily_checksum, rollup_checksum, last_rollup_at, sealed_at
            ) VALUES ('2026-06', 'open', 0, 'stage2_rollup_v1', 'state_canon_v1', 0, 0, ?, ?, 1782864000.0, NULL)
            """,
            (src_cs, rol_cs),
        )
        await conn.execute(
            """
            UPDATE behavioral_rollup_months
            SET status = 'sealed', sealed_at = 1782864000.0
            WHERE year_month = '2026-06'
            """
        )
        await conn.commit()

        eng = BehavioralIngestEngine(conn, asyncio.Lock())
        ev_sealed = BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=datetime.datetime(2026, 6, 15, 22, 0, 0, tzinfo=VN_TZ).timestamp(),
            from_state="off",
            to_state="26.0",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="sealed_ctx_1",
            season="summer_hot",
        )
        # 1. Ingest into sealed month -> rollback ingest + commit quarantine independently
        res1 = await eng.ingest_event(ev_sealed)
        assert res1["status"] == "quarantined"
        assert res1["quarantined"] is True
        assert res1["duplicate_quarantine"] is False
        assert not conn.in_transaction

        # Sealed month observations remain empty
        async with conn.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 0

        # 2. Replay same event -> no duplicate quarantine row
        res2 = await eng.ingest_event(ev_sealed)
        assert res2["status"] == "quarantined"
        assert res2["quarantined"] is True
        assert res2["duplicate_quarantine"] is True
        async with conn.execute("SELECT COUNT(*) FROM behavioral_sealed_quarantine") as cur:
            assert int((await cur.fetchone())[0]) == 1

        # 3. Quarantine SQLITE_BUSY -> returns quarantined=False (never fake success!)
        await conn2.execute("BEGIN IMMEDIATE")
        q_busy = await record_sealed_quarantine_isolated(
            conn,
            asyncio.Lock(),
            dedup_event_key="busy_key_1",
            entity_id="climate.ac_master",
            domain="climate",
            derived_logical_day="2026-06-15",
            year_month="2026-06",
            event_ts=1781520000.0,
            raw_from_state="off",
            raw_to_state="26.0",
            provenance_source="user_manual_confirmed",
            recorded_at=1782864100.0,
        )
        assert q_busy["quarantined"] is False
        assert q_busy["status"] == "quarantine_failed"
        await conn2.execute("ROLLBACK")

        # 4. Quarantine DB constraint failure (year_month mismatch) -> returns quarantined=False
        q_err = await record_sealed_quarantine_isolated(
            conn,
            asyncio.Lock(),
            dedup_event_key="bad_ym_key",
            entity_id="climate.ac_master",
            domain="climate",
            derived_logical_day="2026-06-15",
            year_month="2026-05",
            event_ts=1781520000.0,
            raw_from_state="off",
            raw_to_state="26.0",
            provenance_source="user_manual_confirmed",
            recorded_at=1782864100.0,
        )
        assert q_err["quarantined"] is False
        assert q_err["status"] == "quarantine_failed"
        assert "quarantine_db_error" in q_err["error_code"]
    finally:
        await conn2.close()
        await mem.close()


@pytest.mark.asyncio
async def test_22a_lock_contention_no_partial_write_and_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "busy22a.db"
    mem = MemoryEngine(db_path=str(db_path))
    await mem.initialize()
    await mem.close()
    c1 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    c2 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    try:
        eng = BehavioralIngestEngine(c1, asyncio.Lock())
        ev = BehavioralEvent(
            entity_id="climate.ac_master",
            domain="climate",
            ts=datetime.datetime(2026, 7, 12, 22, 0, 0, tzinfo=VN_TZ).timestamp(),
            from_state="off",
            to_state="26.0",
            channel="ha_physical",
            actor_id="wall_switch",
            ha_context_id="lock_ctx_1",
            season="summer_hot",
        )

        # Hold write lock on c2 -> ingest exhausts retries with zero partial writes
        await c2.execute("BEGIN IMMEDIATE")
        res_fail = await eng.ingest_event(ev)
        assert res_fail["status"] == "ingest_failed"
        assert res_fail["quarantined"] is False
        assert res_fail["error_code"] == "sqlite_lock_contention"
        assert not c1.in_transaction

        async with c1.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 0

        # Release lock on c2 -> ingest succeeds
        await c2.execute("ROLLBACK")
        res_ok = await eng.ingest_event(ev)
        assert res_ok["status"] == "ingested"
        async with c1.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 1
    finally:
        await c2.close()
        await c1.close()
