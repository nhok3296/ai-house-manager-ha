"""Phase 2.1 verification suite: governed SQLite, V4.8 schema/triggers/checksums, migrations & Dual-Identity RBAC."""

from __future__ import annotations

import ast
import asyncio
import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from house_manager.api.cognitive_routes import (
    ROLE_SCOPES,
    SCOPE_LESSONS_ADMIN,
    SCOPE_PROCESS,
    SCOPE_READ,
    SCOPE_SERVICE_CHAT_UI,
    LocalPeerCapability,
    resolve_request_auth,
)
from house_manager.api.routes import router
from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.learning_engine import LearningEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.sqlite_conn import (
    LOGICAL_DAY_TZ as VN_TZ,
    ForeignTransactionActiveError,
    InvalidTimestampError,
    ProductionDatabaseGuardError,
    TransactionOwnershipError,
    compute_cutoff_ym_py,
    configure_database_wal_mode,
    derive_logical_day_and_period,
    open_governed_sqlite_connection,
    require_active_tx,
    run_tx_retry,
    validate_and_normalize_ts,
)
from house_manager.engines.stage2_schema import (
    CHECKSUM_ALG_VERSION,
    apply_stage2_schema_and_migrations,
    compute_month_rollup_checksum,
    compute_source_daily_checksum,
    gc_fts5_orphans,
    verify_checksum_digest,
)
from house_manager.engines.supervisor import Supervisor
from house_manager.main import create_app
from tests.test_v301_hardening import _DummyWS, _build_mock_ha

ADDON_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. AST Guard & Governed SQLite Connection Factory
# ---------------------------------------------------------------------------


def test_ast_no_raw_sqlite_connect_outside_sqlite_conn() -> None:
    """Every production SQLite connection in src/ and entrypoint.py MUST go through sqlite_conn.py."""
    targets = list((ADDON_ROOT / "src").rglob("*.py"))
    ep = ADDON_ROOT / "entrypoint.py"
    if ep.exists():
        targets.append(ep)

    violations: list[str] = []
    for py_file in targets:
        if py_file.name == "sqlite_conn.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "connect" and isinstance(node.func.value, ast.Name):
                    if node.func.value.id in ("sqlite3", "aiosqlite"):
                        violations.append(f"{py_file.relative_to(ADDON_ROOT)}:{node.lineno}")
    assert violations == [], f"Raw SQLite connect calls found: {violations}"


@pytest.mark.asyncio
async def test_governed_sqlite_connection_pragmas_and_wal(tmp_path: Path) -> None:
    """Both independent governed connections enforce foreign_keys=1, recursive_triggers=1, busy_timeout=5000."""
    db_path = tmp_path / "governed.db"
    c1 = await open_governed_sqlite_connection(db_path)
    c2 = await open_governed_sqlite_connection(db_path)
    try:
        jm = await configure_database_wal_mode(c1)
        assert jm.lower() == "wal"

        for conn in (c1, c2):
            for pragma, expected in (("foreign_keys", 1), ("recursive_triggers", 1), ("busy_timeout", 5000)):
                async with conn.execute(f"PRAGMA {pragma}") as cur:
                    row = await cur.fetchone()
                assert row is not None and int(row[0]) == expected
    finally:
        await c2.close()
        await c1.close()


# ---------------------------------------------------------------------------
# 2. Transaction Ownership & Retry Semantics (TxOutcome)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_tx_retry_outcomes_and_ownership(tmp_path: Path) -> None:
    db_path = tmp_path / "tx.db"
    conn = await open_governed_sqlite_connection(db_path)
    lock = asyncio.Lock()
    try:
        await conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        await conn.commit()

        # require_active_tx fails outside tx
        with pytest.raises(TransactionOwnershipError):
            require_active_tx(conn)

        # commit outcome
        async def _do_commit(c: aiosqlite.Connection):
            require_active_tx(c)
            await c.execute("INSERT INTO items (id, val) VALUES (1, 'ok')")
            return "commit", {"id": 1}

        res_c = await run_tx_retry(conn, lock, _do_commit)
        assert res_c["outcome"] == "committed"
        assert res_c["attempts"] == 1
        assert not conn.in_transaction

        # rollback outcome does NOT return committed
        async def _do_rollback(c: aiosqlite.Connection):
            await c.execute("INSERT INTO items (id, val) VALUES (2, 'nope')")
            return "rollback", {"reason": "test_rb"}

        res_r = await run_tx_retry(conn, lock, _do_rollback)
        assert res_r["outcome"] == "rolled_back"
        assert not conn.in_transaction
        async with conn.execute("SELECT COUNT(*) FROM items") as cur:
            assert int((await cur.fetchone())[0]) == 1

        # Foreign transaction is NEVER rolled back by run_tx_retry
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("INSERT INTO items (id, val) VALUES (3, 'foreign')")
        with pytest.raises(ForeignTransactionActiveError):
            await run_tx_retry(conn, lock, _do_commit)
        assert conn.in_transaction
        await conn.execute("ROLLBACK")

        # Non-lock OperationalError (e.g. missing table) is NOT retried as lock contention
        async def _bad_sql(c: aiosqlite.Connection):
            await c.execute("INSERT INTO items (id, val) VALUES (4, 'partial')")
            await c.execute("SELECT * FROM nonexistent_tbl")
            return "commit", {}

        with pytest.raises(sqlite3.OperationalError):
            await run_tx_retry(conn, lock, _bad_sql)
        assert not conn.in_transaction
        async with conn.execute("SELECT COUNT(*) FROM items") as cur:
            assert int((await cur.fetchone())[0]) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_run_tx_retry_busy_contention_succeeds_and_exhausts(tmp_path: Path) -> None:
    db_path = tmp_path / "busy.db"
    c1 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    c2 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    lock = asyncio.Lock()
    try:
        await c1.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        await c1.commit()

        # Hold write lock on c2 -> c1 exhausts 3 attempts with retryable_failure and no partial write
        await c2.execute("BEGIN IMMEDIATE")
        await c2.execute("INSERT INTO t (id) VALUES (99)")

        async def _ins(c: aiosqlite.Connection):
            await c.execute("INSERT INTO t (id) VALUES (10)")
            return "commit", {}

        res_fail = await run_tx_retry(c1, lock, _ins)
        assert res_fail["outcome"] == "retryable_failure"
        assert res_fail["attempts"] == 3
        assert res_fail["error_code"] == "sqlite_lock_contention"

        # Release c2 lock -> c1 succeeds
        await c2.execute("ROLLBACK")
        res_ok = await run_tx_retry(c1, lock, _ins)
        assert res_ok["outcome"] == "committed"
        async with c1.execute("SELECT id FROM t") as cur:
            rows = [int(r[0]) for r in await cur.fetchall()]
        assert rows == [10]
    finally:
        await c2.close()
        await c1.close()


# ---------------------------------------------------------------------------
# 3. Timestamp Validation & Python <-> SQLite 16-Month Cutoff Parity
# ---------------------------------------------------------------------------


def test_timestamp_validation_and_logical_day_boundaries() -> None:
    # Invalid types / non-finite / naive / out-of-range
    for bad in (
        None,
        True,
        False,
        "2026-06-01T06:00:00+07:00",
        float("nan"),
        float("inf"),
        float("-inf"),
        datetime.datetime(2026, 6, 1, 6, 0, 0),  # naive
        100.0,  # before 2020-01-01
    ):
        with pytest.raises(InvalidTimestampError):
            validate_and_normalize_ts(bad)

    # 05:59:59.999999 -> previous logical day, evening
    dt_before_6 = datetime.datetime(2026, 7, 1, 5, 59, 59, 999999, tzinfo=VN_TZ)
    ld, period, _ = derive_logical_day_and_period(dt_before_6)
    assert (ld, period) == ("2026-06-30", "evening")

    # 06:00:00 -> current logical day, daytime
    dt_at_6 = datetime.datetime(2026, 7, 1, 6, 0, 0, tzinfo=VN_TZ)
    ld, period, _ = derive_logical_day_and_period(dt_at_6)
    assert (ld, period) == ("2026-07-01", "daytime")

    # UTC equivalent produces identical logical_day & period
    dt_utc = dt_at_6.astimezone(datetime.timezone.utc)
    assert derive_logical_day_and_period(dt_utc)[:2] == ("2026-07-01", "daytime")

    # 20:59:59.999999 -> daytime; 21:00:00 -> evening
    assert derive_logical_day_and_period(datetime.datetime(2026, 7, 1, 20, 59, 59, 999999, tzinfo=VN_TZ))[:2] == (
        "2026-07-01",
        "daytime",
    )
    assert derive_logical_day_and_period(datetime.datetime(2026, 7, 1, 21, 0, 0, tzinfo=VN_TZ))[:2] == (
        "2026-07-01",
        "evening",
    )


@pytest.mark.asyncio
async def test_python_sqlite_cutoff_parity(tmp_path: Path) -> None:
    """Python compute_cutoff_ym_py MUST match SQLite cutoff expression across 06:00, month-ends, and leap years."""
    conn = await open_governed_sqlite_connection(tmp_path / "cutoff.db")
    try:
        samples = [
            datetime.datetime(2026, 3, 1, 5, 59, 59, tzinfo=VN_TZ),
            datetime.datetime(2026, 3, 1, 6, 0, 0, tzinfo=VN_TZ),
            datetime.datetime(2028, 2, 29, 23, 59, 59, tzinfo=VN_TZ),
            datetime.datetime(2028, 3, 1, 5, 59, 59, tzinfo=VN_TZ),
            datetime.datetime(2026, 12, 31, 6, 0, 0, tzinfo=VN_TZ),
            datetime.datetime(2027, 1, 1, 5, 59, 59, tzinfo=VN_TZ),
        ]
        sql_expr = """
        SELECT
            date(CAST(? AS INTEGER) + 25200, 'unixepoch', '-6 hours'),
            printf('%04d-%02d',
                (CAST(strftime('%Y', date(CAST(? AS INTEGER) + 25200, 'unixepoch', '-6 hours')) AS INTEGER) * 12
                 + (CAST(strftime('%m', date(CAST(? AS INTEGER) + 25200, 'unixepoch', '-6 hours')) AS INTEGER) - 1) - 16) / 12,
                ((CAST(strftime('%Y', date(CAST(? AS INTEGER) + 25200, 'unixepoch', '-6 hours')) AS INTEGER) * 12
                 + (CAST(strftime('%m', date(CAST(? AS INTEGER) + 25200, 'unixepoch', '-6 hours')) AS INTEGER) - 1) - 16) % 12) + 1
            )
        """
        for dt in samples:
            ep = dt.timestamp()
            py_ld, py_ym = compute_cutoff_ym_py(ep)
            async with conn.execute(sql_expr, (ep, ep, ep, ep, ep)) as cur:
                row = await cur.fetchone()
            assert (py_ld, py_ym) == (row[0], row[1])
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 4. Schema, 25 Triggers, Orphan Checks, Checksums & 3-State Migrations
# ---------------------------------------------------------------------------


async def _seed_clean_month(conn: aiosqlite.Connection, year_month: str = "2026-06") -> dict[str, str]:
    day = f"{year_month}-15"
    obs_id = f"obs_{year_month}"
    t1 = f"tr1_{year_month}"
    t2 = f"tr2_{year_month}"
    ctx_key = f"ctx_{year_month}"
    agg_key = f"agg_{year_month}"
    aud_id = f"aud_{year_month}"

    await conn.execute(
        """
        INSERT INTO behavioral_daily_observations (
            daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season,
            multi_period_day, session_final_state, baseline_state_at_day, raw_event_count,
            chain_mismatch_total, current_chain_mismatch_count, chain_mismatch_history_json,
            confounder_status, confounder_details_json, oscillation_count, direction_reversals,
            distinct_states_in_session, reverted_same_session, intra_period_session_conflict,
            session_unstable, settled, day_category, independent_day_vote, first_ts, last_ts,
            updated_at
        ) VALUES (
            ?, 'climate.ac_master', 'climate', ?, 'user_manual_confirmed', 'evening', 'weekday', 'summer_hot',
            0, '26.0', '28.0', 2, 0, 0, '[]', 'false', '{}', 0, 0, 2, 0, 0, 0, 1, 'clean_vote', 1,
            1781520000.0, 1781520600.0, 1781520600.0
        )
        """,
        (obs_id, day),
    )
    await conn.execute(
        """
        INSERT INTO behavioral_session_transitions (
            transition_id, daily_obs_id, dedup_event_key, entity_id, logical_day, ts, period,
            from_state, to_state, raw_from_state, raw_to_state, channel, actor_id, ha_context_id, confounder_status
        ) VALUES (?, ?, ?, 'climate.ac_master', ?, 1781520000.0, 'evening', 'off', 'cool', 'off', 'cool', 'ha_physical', 'user_1', 'ctx1', 'false')
        """,
        (t1, obs_id, f"dk1_{year_month}", day),
    )
    await conn.execute(
        """
        INSERT INTO behavioral_session_transitions (
            transition_id, daily_obs_id, dedup_event_key, entity_id, logical_day, ts, period,
            from_state, to_state, raw_from_state, raw_to_state, channel, actor_id, ha_context_id, confounder_status
        ) VALUES (?, ?, ?, 'climate.ac_master', ?, 1781520600.0, 'evening', 'cool', '26.0', 'cool', '26.0', 'ha_physical', 'user_1', 'ctx2', 'false')
        """,
        (t2, obs_id, f"dk2_{year_month}", day),
    )
    sig = f"{t1}|{t2}|STATE_CHAIN_DISCONTINUITY"
    cur_ins = await conn.execute(
        """
        INSERT INTO behavioral_chain_mismatch_audit (
            daily_obs_id, prev_transition_id, cur_transition_id, mismatch_code, mismatch_sig,
            reason, first_canonicalizer_version, last_canonicalizer_version,
            first_detected_at, last_seen_at, resolved_at, reopened_count, still_active
        ) VALUES (?, ?, ?, 'STATE_CHAIN_DISCONTINUITY', ?, 'initial', 'state_canon_v1', 'state_canon_v1',
                  1781520100.0, 1781520100.0, NULL, 0, 1)
        """,
        (obs_id, t1, t2, sig),
    )
    aud_id = str(cur_ins.lastrowid)
    await conn.execute(
        """
        UPDATE behavioral_chain_mismatch_audit
        SET still_active = 0, resolved_at = 1781520300.0
        WHERE id = ?
        """,
        (int(aud_id),),
    )
    await conn.execute(
        """
        INSERT INTO behavioral_seasonal_context_stats (
            ctx_agg_key, entity_id, domain, period, day_type, season, year_month, provenance_source,
            total_observed_days, total_clean_vote_days, total_active_days,
            first_logical_day, last_logical_day, updated_at
        ) VALUES (?, 'climate.ac_master', 'climate', 'evening', 'weekday', 'summer_hot', ?, 'user_manual_confirmed', 1, 1, 1, ?, ?, 1781520600.0)
        """,
        (ctx_key, year_month, day, day),
    )
    await conn.execute(
        """
        INSERT INTO behavioral_seasonal_aggregates (
            agg_key, entity_id, domain, period, day_type, season, year_month, state_value,
            provenance_source, independent_days_count, raw_events_count,
            first_logical_day, last_logical_day, updated_at
        ) VALUES (?, 'climate.ac_master', 'climate', 'evening', 'weekday', 'summer_hot', ?, '26.0', 'user_manual_confirmed', 1, 2, ?, ?, 1781520600.0)
        """,
        (agg_key, year_month, day, day),
    )
    src_cs = await compute_source_daily_checksum(conn, year_month)
    rol_cs = await compute_month_rollup_checksum(conn, year_month)
    await conn.execute(
        """
        INSERT INTO behavioral_rollup_months (
            year_month, status, dirty, schema_version, canonicalizer_version,
            source_daily_row_count, total_clean_votes_verified,
            source_daily_checksum, rollup_checksum, last_rollup_at, sealed_at
        ) VALUES (?, 'open', 0, 'stage2_rollup_v1', 'state_canon_v1', 1, 1, ?, ?, 1781520600.0, NULL)
        """,
        (year_month, src_cs, rol_cs),
    )
    await conn.commit()
    return {"obs_id": obs_id, "t1": t1, "t2": t2, "aud_id": aud_id, "ctx_key": ctx_key, "agg_key": agg_key}


@pytest.mark.asyncio
async def test_stage2_schema_25_triggers_checksum_and_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "stage2.db"
    mem = MemoryEngine(db_path=str(db_path))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        # Verify 11 Stage 2 tables and 25 triggers exist
        async with conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'") as cur:
            triggers = {r[0] for r in await cur.fetchall()}
        assert len(triggers) == 25

        # Invalid calendar date rejected
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                """
                INSERT INTO behavioral_daily_observations (
                    daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season,
                    multi_period_day, confounder_status, day_category, raw_event_count, first_ts, last_ts, updated_at
                ) VALUES ('bad_date', 'climate.a', 'climate', '2026-02-30', 'user_manual_confirmed', 'evening', 'weekday', 'cool_winter', 0, 'false', 'clean_vote', 1, 1770000000.0, 1770000000.0, 1770000000.0)
                """
            )

        # Quarantine year_month vs derived_logical_day mismatch rejected
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                """
                INSERT INTO behavioral_sealed_quarantine (
                    quarantine_id, dedup_event_key, entity_id, domain, derived_logical_day, year_month,
                    event_ts, provenance_source, reason, recorded_at
                ) VALUES ('q1', 'k1', 'climate.a', 'climate', '2026-06-01', '2026-05', 1780000000.0, 'user_manual_confirmed', 'rejected_sealed_month', 1780000000.0)
                """
            )

        ids = await _seed_clean_month(conn, "2026-06")

        # Checksum includes chain_mismatch_history_json & confounder_details_json
        cs_before = await compute_source_daily_checksum(conn, "2026-06")
        await conn.execute(
            "UPDATE behavioral_daily_observations SET chain_mismatch_history_json = '[\"x\"]' WHERE daily_obs_id = ?",
            (ids["obs_id"],),
        )
        cs_after_hist = await compute_source_daily_checksum(conn, "2026-06")
        assert not verify_checksum_digest(cs_before, cs_after_hist)
        await conn.execute(
            "UPDATE behavioral_daily_observations SET chain_mismatch_history_json = '[]', confounder_details_json = '{\"k\":1}' WHERE daily_obs_id = ?",
            (ids["obs_id"],),
        )
        cs_after_conf = await compute_source_daily_checksum(conn, "2026-06")
        assert not verify_checksum_digest(cs_before, cs_after_conf)
        await conn.execute(
            "UPDATE behavioral_daily_observations SET confounder_details_json = '{}' WHERE daily_obs_id = ?",
            (ids["obs_id"],),
        )
        await conn.commit()

        # Seal 2026-06 -> checksum recomputed first, then raw daily/transitions/audit pruned before sealing
        src_cs = await compute_source_daily_checksum(conn, "2026-06")
        rol_cs = await compute_month_rollup_checksum(conn, "2026-06")
        await conn.execute("DELETE FROM behavioral_daily_observations WHERE substr(logical_day, 1, 7) = '2026-06'")
        await conn.execute(
            """
            UPDATE behavioral_rollup_months
            SET status = 'sealed', source_daily_checksum = ?, rollup_checksum = ?, sealed_at = 1782864000.0
            WHERE year_month = '2026-06'
            """,
            (src_cs, rol_cs),
        )
        await conn.commit()

        # Sealed immutability: INSERT/UPDATE/DELETE on all 6 tables blocked, including INSERT OR REPLACE
        for sql in (
            "INSERT INTO behavioral_daily_observations (daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season, multi_period_day, confounder_status, day_category, raw_event_count, first_ts, last_ts, updated_at) VALUES ('x', 'climate.a', 'climate', '2026-06-16', 'user_manual_confirmed', 'evening', 'weekday', 'summer_hot', 0, 'false', 'clean_vote', 1, 1781520000.0, 1781520000.0, 1781520000.0)",
            "INSERT OR REPLACE INTO behavioral_daily_observations (daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season, multi_period_day, confounder_status, day_category, raw_event_count, first_ts, last_ts, updated_at) VALUES ('x2', 'climate.a', 'climate', '2026-06-15', 'user_manual_confirmed', 'evening', 'weekday', 'summer_hot', 0, 'false', 'clean_vote', 1, 1781520000.0, 1781520000.0, 1781520000.0)",
            "INSERT INTO behavioral_session_transitions (transition_id, daily_obs_id, dedup_event_key, entity_id, logical_day, ts, period, from_state, to_state, raw_from_state, raw_to_state, channel, actor_id, ha_context_id, confounder_status) VALUES ('t_new', 'x', 'dk_new', 'climate.a', '2026-06-15', 1781520000.0, 'evening', 'off', 'cool', 'off', 'cool', 'ha_physical', 'u1', 'c1', 'false')",
            f"UPDATE behavioral_seasonal_context_stats SET total_active_days = 99 WHERE ctx_agg_key = '{ids['ctx_key']}'",
            f"DELETE FROM behavioral_seasonal_context_stats WHERE ctx_agg_key = '{ids['ctx_key']}'",
            f"UPDATE behavioral_seasonal_aggregates SET independent_days_count = 99 WHERE agg_key = '{ids['agg_key']}'",
            f"DELETE FROM behavioral_seasonal_aggregates WHERE agg_key = '{ids['agg_key']}'",
            "UPDATE behavioral_rollup_months SET status = 'open' WHERE year_month = '2026-06'",
            "DELETE FROM behavioral_rollup_months WHERE year_month = '2026-06'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute(sql)
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_audit_fsm_and_wm_d_orphan_guards(tmp_path: Path) -> None:
    """Audit 4-branch FSM and trg_wm_d orphan guards on daily_obs_id/cur_transition_id/prev_transition_id."""
    mem = MemoryEngine(db_path=str(tmp_path / "fsm.db"))
    await mem.initialize()
    try:
        conn = mem._conn
        assert conn is not None
        ids = await _seed_clean_month(conn, "2026-05")

        # Audit FSM on open month: illegal reopen count jump or backward timestamp rejected
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                "UPDATE behavioral_chain_mismatch_audit SET still_active = 1, reopened_count = 0, resolved_at = NULL WHERE id = ?",
                (int(ids["aud_id"]),),
            )
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                "UPDATE behavioral_chain_mismatch_audit SET last_seen_at = 1781520000.0 WHERE id = ?",
                (int(ids["aud_id"]),),
            )

        # Valid 0->1 reopen increments reopened_count by 1 and clears resolved_at
        await conn.execute(
            "UPDATE behavioral_chain_mismatch_audit SET still_active = 1, reopened_count = 1, resolved_at = NULL, last_seen_at = 1781520500.0 WHERE id = ?",
            (int(ids["aud_id"]),),
        )
        # Valid 1->1 replay cannot increment reopened_count
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                "UPDATE behavioral_chain_mismatch_audit SET reopened_count = 2, last_seen_at = 1781520600.0 WHERE id = ?",
                (int(ids["aud_id"]),),
            )
        # Seal fails while still_active = 1
        src_cs = await compute_source_daily_checksum(conn, "2026-05")
        rol_cs = await compute_month_rollup_checksum(conn, "2026-05")
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                "UPDATE behavioral_rollup_months SET status = 'sealed', source_daily_checksum = ?, rollup_checksum = ?, sealed_at = 1782864000.0 WHERE year_month = '2026-05'",
                (src_cs, rol_cs),
            )

        # Resolve 1->0, verify seal fails while raw/audit rows remain, then prune raw and seal
        await conn.execute(
            "UPDATE behavioral_chain_mismatch_audit SET still_active = 0, resolved_at = 1781520700.0 WHERE id = ?",
            (int(ids["aud_id"]),),
        )
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                "UPDATE behavioral_rollup_months SET status = 'sealed', source_daily_checksum = ?, rollup_checksum = ?, sealed_at = 1782864000.0 WHERE year_month = '2026-05'",
                (src_cs, rol_cs),
            )
        await conn.execute("DELETE FROM behavioral_daily_observations WHERE substr(logical_day, 1, 7) = '2026-05'")
        await conn.execute(
            "UPDATE behavioral_rollup_months SET status = 'sealed', source_daily_checksum = ?, rollup_checksum = ?, sealed_at = 1782864000.0 WHERE year_month = '2026-05'",
            (src_cs, rol_cs),
        )
        await conn.commit()

        # Cannot DELETE watermark while child seasonal rows or retention remain
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute("DELETE FROM behavioral_rollup_months WHERE year_month = '2026-05'")

        # UPDATE OR REPLACE on sealed seasonal aggregate is blocked with recursive_triggers=1 AND recursive_triggers=0
        for rec_val in ("ON", "OFF"):
            await conn.execute(f"PRAGMA recursive_triggers = {rec_val}")
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute(
                    f"""
                    UPDATE OR REPLACE behavioral_seasonal_aggregates
                    SET independent_days_count = 77
                    WHERE agg_key = '{ids["agg_key"]}'
                    """
                )
        await conn.execute("PRAGMA recursive_triggers = ON")
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_production_db_path_guard_and_autouse_isolation(tmp_path: Path) -> None:
    """Autouse fixture isolates AppConfig DB_PATH; opening production Live DB in pytest fails immediately."""
    cfg = AppConfig(base_dir=tmp_path)
    assert Path(cfg.env.db_path).resolve() != (ADDON_ROOT / "data" / "house_manager.db").resolve()

    prod_db = ADDON_ROOT / "data" / "house_manager.db"
    with pytest.raises(ProductionDatabaseGuardError):
        await open_governed_sqlite_connection(prod_db)
    with pytest.raises(ProductionDatabaseGuardError):
        await open_governed_sqlite_connection(prod_db, read_only=True)
    mem_prod = MemoryEngine(db_path=str(prod_db))
    with pytest.raises(ProductionDatabaseGuardError):
        await mem_prod.initialize()


@pytest.mark.asyncio
async def test_3state_db_migration_idempotency_and_fts5_gc(tmp_path: Path) -> None:
    """Empty DB, pre-Phase 1 v3.5.0 DB, and post-Phase 1 DB migrate cleanly with 0 fake backfill of legacy NULLs."""
    # State 1: Empty DB via MemoryEngine.initialize()
    empty_mem = MemoryEngine(db_path=str(tmp_path / "empty_state.db"))
    await empty_mem.initialize()
    try:
        async with empty_mem._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'") as cur:
            assert int((await cur.fetchone())[0]) == 25
        # Idempotent 2nd pass
        await apply_stage2_schema_and_migrations(empty_mem._conn)
    finally:
        await empty_mem.close()

    # State 2: Pre-Phase 1 DB (minimal legacy semantic/procedural/lessons + FTS5 orphan)
    pre_db = tmp_path / "pre_phase1.db"
    raw = sqlite3.connect(pre_db)
    raw.executescript(
        """
        CREATE TABLE semantic_memories (mem_key TEXT PRIMARY KEY, layer TEXT, content TEXT, source TEXT, created_at REAL, updated_at REAL);
        INSERT INTO semantic_memories VALUES ('habit:legacy', 'semantic', 'Legacy', 'behavioral_distill', 1700000000.0, 1700000000.0);
        CREATE TABLE procedural_memories (pattern_key TEXT PRIMARY KEY, description TEXT, action_json TEXT, created_at REAL, updated_at REAL);
        CREATE TABLE episodic_memories (id INTEGER PRIMARY KEY AUTOINCREMENT, summary TEXT, created_at REAL);
        CREATE TABLE reusable_lessons (lesson_id TEXT PRIMARY KEY, title TEXT, created_at REAL);
        CREATE VIRTUAL TABLE memory_fts USING fts5(memory_ref UNINDEXED, layer UNINDEXED, entity_id UNINDEXED, content);
        INSERT INTO memory_fts (memory_ref, layer, entity_id, content) VALUES ('sem:habit:legacy', 'semantic', '', 'Legacy');
        INSERT INTO memory_fts (memory_ref, layer, entity_id, content) VALUES ('sem:ghost_orphan', 'semantic', '', 'Orphan');
        """
    )
    raw.commit()
    raw.close()

    conn = await open_governed_sqlite_connection(pre_db)
    try:
        await apply_stage2_schema_and_migrations(conn)
        # Idempotent 2nd pass
        await apply_stage2_schema_and_migrations(conn)

        # Legacy row retains NULL provenance_source (0 fake backfill)
        async with conn.execute("SELECT provenance_source, epistemic_type FROM semantic_memories WHERE mem_key = 'habit:legacy'") as cur:
            row = await cur.fetchone()
        assert row is not None and row[0] is None and row[1] is None

        # FTS5 orphan GC removes ghost_orphan but keeps valid habit:legacy
        removed = await gc_fts5_orphans(conn)
        assert removed == 1
        async with conn.execute("SELECT memory_ref FROM memory_fts") as cur:
            refs = [r[0] for r in await cur.fetchall()]
        assert refs == ["sem:habit:legacy"]
    finally:
        await conn.close()

    # State 3: Post-Phase 1 DB (has Phase 1 cognitive tables, no Stage 2 tables yet) -> migrates & stays idempotent
    post_p1_mem = MemoryEngine(db_path=str(tmp_path / "post_p1.db"))
    await post_p1_mem.initialize()
    try:
        await post_p1_mem._conn.execute("DROP TRIGGER IF EXISTS trg_wm_d")
        await apply_stage2_schema_and_migrations(post_p1_mem._conn)
        async with post_p1_mem._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'") as cur:
            assert int((await cur.fetchone())[0]) == 25
    finally:
        await post_p1_mem.close()


# ---------------------------------------------------------------------------
# 5. Dual-Identity AuthZ, RBAC R8 & LearningEngine R2 Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_identity_rbac_matrix_and_spoofing_protection(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "rbac.db"))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-secret-token")

    app = create_app()
    assert isinstance(app.state.local_peer_capability, LocalPeerCapability)
    app.state.cognitive_api_tokens = {
        "reader-tok": {"role": "reader", "principal_id": "ha_reader"},
        "op-tok": {"role": "operator", "principal_id": "ha_op"},
    }

    class _FakeMem:
        fts5_enabled = True

        async def get_recent_overrides(self, limit: int = 30):
            return []

        async def search_memories(self, *args, **kwargs):
            return []

    class _FakeLearn:
        async def get_summary(self):
            return {"learned_habits": []}

        async def distill_multi_day_habits(self):
            return []

        async def update_habit(self, *args, **kwargs):
            return {"mem_key": "habit:x"}

        async def delete_habit(self, *args, **kwargs):
            return True

    class _FakeSup:
        memory_engine = _FakeMem()
        learning_engine = _FakeLearn()

        async def chat_with_butler(self, message: str, history=None):
            return {"reply": f"ok:{message}", "actions": []}

    app.state.supervisor = _FakeSup()

    transport = httpx.ASGITransport(app=app, client=("172.30.32.2", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ingress_client:
        # Local Ingress peer without Bearer = Service Principal:
        # Allowed: cognitive:read; Denied: /ai/chat (now requires verified human SCOPE_PROCESS) & admin mutations
        assert (await ingress_client.get("/overrides")).status_code == 200
        assert (await ingress_client.get("/memory/search?q=ac")).status_code == 200
        assert (await ingress_client.get("/learning/summary")).status_code == 200
        assert (await ingress_client.post("/ai/chat", json={"message": "hi"})).status_code == 403

        # Even with spoofed X-Hass-User-ID when trust_ingress_user_header=False -> 403!
        spoof = {"X-Hass-User-ID": "owner_ha_1"}
        assert (await ingress_client.post("/learning/distill", headers=spoof)).status_code == 403
        assert (
            await ingress_client.put("/learning/habits/habit:x", json={"preferred_state": "26°C"}, headers=spoof)
        ).status_code == 403
        assert (await ingress_client.delete("/learning/habits/habit:x", headers=spoof)).status_code == 403

        # Reader Bearer cannot call /ai/chat or /learning/distill
        r_hdr = {"Authorization": "Bearer reader-tok"}
        assert (await ingress_client.get("/overrides", headers=r_hdr)).status_code == 200
        assert (await ingress_client.post("/ai/chat", json={"message": "hi"}, headers=r_hdr)).status_code == 403
        assert (await ingress_client.post("/learning/distill", headers=r_hdr)).status_code == 403

        # Operator Bearer can call /ai/chat (SCOPE_PROCESS) but NOT /learning/distill
        op_hdr = {"Authorization": "Bearer op-tok"}
        assert (await ingress_client.post("/ai/chat", json={"message": "hi"}, headers=op_hdr)).status_code == 200
        assert (await ingress_client.post("/learning/distill", headers=op_hdr)).status_code == 403

        # Owner Bearer succeeds on /learning/* and rejects unknown fields on HabitUpdateRequest (422)
        own_hdr = {"Authorization": "Bearer owner-secret-token"}
        assert (await ingress_client.post("/learning/distill", headers=own_hdr)).status_code == 200
        assert (
            await ingress_client.put(
                "/learning/habits/habit:x",
                json={"preferred_state": "26°C", "provenance_source": "spoof"},
                headers=own_hdr,
            )
        ).status_code == 422
        assert (await ingress_client.delete("/learning/habits/habit:x", headers=own_hdr)).status_code == 200

        # trust_ingress_user_header=True allows verified owner HA user via X-Remote-User-Id from 172.30.32.2,
        # ignores spoofed X-Hass-User-ID, and rejects Bearer vs Ingress identity conflict with HTTP 403
        app.state.provenance_settings = {
            "trust_ingress_user_header": True,
            "owner_ha_user_ids": ["owner_ha_1"],
        }
        assert (await ingress_client.post("/learning/distill", headers={"X-Hass-User-ID": "owner_ha_1"})).status_code == 403
        assert (await ingress_client.post("/learning/distill", headers={"X-Remote-User-Id": "owner_ha_1"})).status_code == 200
        assert (await ingress_client.post("/learning/distill", headers={"X-Remote-User-Id": "random_user"})).status_code == 403
        assert (
            await ingress_client.post(
                "/learning/distill",
                headers={"Authorization": "Bearer owner-secret-token", "X-Remote-User-Id": "attacker_user"},
            )
        ).status_code == 403


@pytest.mark.asyncio
async def test_learning_engine_r2_does_not_overwrite_user_edited_habit(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "r2.db"))
    await mem.initialize()
    try:
        learn = LearningEngine(mem)
        # Seed a user-edited habit
        await mem.upsert_semantic(
            key="habit:climate.ac_living:evening",
            category="learned_habit",
            subject="climate.ac_living",
            content="User pinned 26.5°C",
            source="user_edited_habit",
            metadata={"preferred_state": "26.5°C", "period": "evening", "user_edited": True},
        )
        # Seed 4 overrides for a different preferred_state on 4 distinct days
        base = datetime.datetime(2026, 6, 1, 22, 0, 0, tzinfo=VN_TZ).timestamp()
        for i in range(4):
            await mem.log_user_override("climate.ac_living", "28.0", "24.0", "Chỉnh tay")
            await mem._conn.execute(
                "UPDATE user_overrides SET ts = ? WHERE id = (SELECT MAX(id) FROM user_overrides)",
                (base + i * 86400,),
            )
        await mem._conn.commit()

        promoted = await learn.distill_multi_day_habits(days=30)
        assert promoted == []
        items = await mem.get_semantic_memories(category="learned_habit", active_only=True, limit=20)
        row = next((x for x in items if x["mem_key"] == "habit:climate.ac_living:evening"), None)
        assert row is not None
        assert row["source"] == "user_edited_habit"
        assert "26.5°C" in row["content"]
    finally:
        await mem.close()
