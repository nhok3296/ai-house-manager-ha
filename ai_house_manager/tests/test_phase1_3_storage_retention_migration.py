"""Phase 1.3 — Trace & Storage Foundation Test Suite (V3.1.2).

Verifies all mandatory Phase 1.3 requirements:
1. Safe migration on an isolated v3.5.0 DB copy in `tmp_path` (all 5 new tables + nullable linkage columns,
   existing rows preserved, zero impact on live DB).
2. Write-Once-Start, Finalize-Once-Terminal lifecycle for `execution_attempts` with strict NULL semantics
   (`executed=NULL`, `verified=NULL` for `started` and `interrupted_unknown`).
3. Single-transaction atomic & idempotent `recover_interrupted_executions()` handling orphaned `started`
   attempts (even without matching `pending_approvals`), never auto-retrying, never overwriting verified
   terminal evaluations, and rolling back cleanly on mid-transaction failure.
4. End-to-end `trace_id` / `action_id` / `evaluation_id` / `attempt_id` linkage across direct multi-action
   dispatch, blocked actions, `pending_approval -> approved_execute`, and governed rollback.
5. Time-first retention (14d traces / 90d evaluations / 90d attempts), soft thresholds without silent early
   deletion, emergency disk cap audit in `storage_retention_events`, and 100% protection of `confirmed` lessons.
6. `reusable_lessons` deduplication, bounded metadata (`evidence_digest <= 10`, `distinct_days <= 60` + rollup),
   strict exclusion of `stale_review`, contradiction handling, and the 5-step 200-lesson capacity rule.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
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
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.autonomy_gate import SingleAutonomyGate
from house_manager.engines.cognitive_storage import (
    MAX_ACTIVE_LESSONS,
    MAX_LESSON_DISTINCT_DAYS,
    MAX_LESSON_EVIDENCE_DIGEST,
)
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_mock_ha(states: dict[str, dict[str, Any]]) -> tuple[HARestClient, list[tuple[str, str, dict[str, Any]]]]:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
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
                states[eid] = cur
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    return ha, calls


# =====================================================================
# 1. Safe Migration on Isolated v3.5.0 DB Copy
# =====================================================================
@pytest.mark.asyncio
async def test_phase1_3_v350_db_copy_migration_all_5_tables_and_nullable_columns(tmp_path: Path) -> None:
    """Seeds an isolated v3.5.0 DB copy with live legacy rows, runs MemoryEngine + ApprovalQueue migrations,
    and confirms all 5 new tables + nullable linkage columns exist with 0 data loss."""
    db_copy = tmp_path / "v350_phase13_copy.db"
    now = time.time()

    raw = sqlite3.connect(db_copy)
    try:
        raw.executescript(
            """
            CREATE TABLE action_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                manager TEXT,
                entity_id TEXT,
                service TEXT NOT NULL,
                allowed INTEGER NOT NULL,
                executed INTEGER NOT NULL,
                verified INTEGER NOT NULL,
                policy_reason TEXT,
                before_state TEXT,
                after_state TEXT,
                error TEXT
            );
            CREATE TABLE rollback_snapshots (
                entity_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                service TEXT NOT NULL,
                before_state TEXT,
                after_state TEXT,
                plan_id TEXT,
                ts REAL NOT NULL
            );
            CREATE TABLE pending_approvals (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL,
                command_origin TEXT NOT NULL,
                risk_tier TEXT NOT NULL,
                summary TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                actions_json TEXT NOT NULL,
                plan_id TEXT,
                ai_meta_json TEXT,
                started_at REAL,
                resolved_at REAL,
                resolved_by TEXT,
                resolution_note TEXT,
                execution_json TEXT
            );
            """
        )
        raw.execute(
            "INSERT INTO action_results (ts, manager, entity_id, service, allowed, executed, verified, policy_reason, before_state, after_state) "
            "VALUES (?, 'butler_chat', 'light.pk', 'light.turn_off', 1, 1, 1, 'ok', 'on', 'off')",
            (now - 300,),
        )
        raw.execute(
            "INSERT INTO rollback_snapshots (entity_id, domain, service, before_state, after_state, plan_id, ts) "
            "VALUES ('light.pk', 'light', 'light.turn_off', 'on', 'off', 'p0', ?)",
            (now - 300,),
        )
        raw.execute(
            "INSERT INTO pending_approvals (id, created_at, expires_at, status, command_origin, risk_tier, summary, actions_json, resolved_at) "
            "VALUES ('apr_old_done', ?, ?, 'approved', 'chat_ai_extracted', 'SAFE_AUTO', 'Old done', '[]', ?)",
            (now - 500, now - 100, now - 400),
        )
        raw.commit()
    finally:
        raw.close()

    mem = MemoryEngine(db_copy)
    await mem.initialize()
    aq = ApprovalQueue(mem, None, None)
    await aq.initialize()

    try:
        assert mem._conn is not None
        async with mem._conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            tables = {r["name"] for r in await cur.fetchall()}
        for tbl in (
            "cognitive_traces",
            "decision_evaluations",
            "execution_attempts",
            "reusable_lessons",
            "storage_retention_events",
        ):
            assert tbl in tables, f"Missing Phase 1.3 table: {tbl}"

        # Nullable linkage columns added cleanly to existing tables
        for tbl, expected_cols in (
            ("action_results", {"trace_id", "action_id", "attempt_id"}),
            ("rollback_snapshots", {"executed", "verified", "trace_id", "action_id", "attempt_id"}),
            ("pending_approvals", {"approved_payload_json", "payload_hash", "resolution_code", "trace_id"}),
        ):
            async with mem._conn.execute(f"PRAGMA table_info({tbl})") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            assert expected_cols.issubset(cols), f"{tbl} missing columns: {expected_cols - cols}"

        # Existing legacy rows preserved with NULL new columns (zero corruption)
        async with mem._conn.execute("SELECT entity_id, trace_id, action_id, attempt_id FROM action_results") as cur:
            ar_rows = [dict(r) for r in await cur.fetchall()]
        assert len(ar_rows) == 1 and ar_rows[0]["entity_id"] == "light.pk"
        assert ar_rows[0]["trace_id"] is None and ar_rows[0]["attempt_id"] is None

        old_appr = await aq.get_item("apr_old_done")
        assert old_appr is not None and old_appr["status"] == "approved" and old_appr.get("trace_id") is None

        # Quick integrity check passes
        integ = await mem.check_integrity()
        assert integ["ok"] is True
    finally:
        await mem.close()


# =====================================================================
# 2. Write-Once-Start, Finalize-Once-Terminal & Strict NULL Semantics
# =====================================================================
@pytest.mark.asyncio
async def test_execution_attempts_write_once_start_finalize_once_terminal_and_null_semantics(
    tmp_path: Path,
) -> None:
    mem = MemoryEngine(tmp_path / "attempts_null.db")
    await mem.initialize()
    try:
        ev_id = await mem.create_decision_evaluation(
            {
                "trace_id": "trc_null01",
                "action_id": "act_null01",
                "entity_id": "light.pk",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "user_direct_ui",
                "trigger_source": "api_gateway",
                "lifecycle_kind": "executed",
                "rationale": "Tắt đèn khách",
                "action_success": None,
                "verified": None,
                "verdict": "in_progress",
            }
        )

        # 2a. start_execution_attempt MUST persist executed=NULL, verified=NULL, finished_at=NULL
        att1 = await mem.start_execution_attempt(
            evaluation_id=ev_id,
            trace_id="trc_null01",
            action_id="act_null01",
            service="light.turn_off",
            attempt_kind="direct_execute",
            entity_id="light.pk",
            before_state="on",
        )
        assert att1["attempt_number"] == 1
        assert att1["attempt_status"] == "started"
        assert att1["executed"] is None and att1["verified"] is None and att1["finished_at"] is None

        # Confirm raw SQLite NULLs (not 0!)
        assert mem._conn is not None
        async with mem._conn.execute(
            "SELECT executed, verified, finished_at, attempt_status FROM execution_attempts WHERE attempt_id = ?",
            (att1["attempt_id"],),
        ) as cur:
            raw_row = dict(await cur.fetchone())  # type: ignore[arg-type]
        assert raw_row["executed"] is None
        assert raw_row["verified"] is None
        assert raw_row["finished_at"] is None
        assert raw_row["attempt_status"] == "started"

        # 2b. verified_ok rejects invalid executed/verified values
        with pytest.raises(ValueError):
            await mem.finalize_execution_attempt(
                att1["attempt_id"], attempt_status="verified_ok", executed=1, verified=0
            )

        # 2c. Finalize once -> succeeds; second finalize attempt on same terminal row -> returns False & preserves original!
        ok_first = await mem.finalize_execution_attempt(
            att1["attempt_id"],
            attempt_status="verified_ok",
            executed=True,
            verified=True,
            after_state="off",
        )
        assert ok_first is True
        ok_second = await mem.finalize_execution_attempt(
            att1["attempt_id"],
            attempt_status="ha_error",
            executed=False,
            verified=False,
            error="Attempted overwrite",
        )
        assert ok_second is False
        persisted_att1 = await mem.get_execution_attempt(att1["attempt_id"])
        assert persisted_att1 is not None
        assert persisted_att1["attempt_status"] == "verified_ok"
        assert persisted_att1["executed"] == 1 and persisted_att1["verified"] == 1
        assert persisted_att1["error"] is None

        # 2d. Second attempt on same evaluation_id creates attempt_number=2 (NEVER overwrites attempt 1!)
        att2 = await mem.start_execution_attempt(
            evaluation_id=ev_id,
            trace_id="trc_null01",
            action_id="act_null01",
            service="light.turn_off",
            attempt_kind="direct_execute",
            entity_id="light.pk",
            before_state="on",
        )
        assert att2["attempt_id"] != att1["attempt_id"]
        assert att2["attempt_number"] == 2

        # Finalizing as interrupted_unknown MUST force executed=NULL, verified=NULL even if caller passes 0/False!
        ok_int = await mem.finalize_execution_attempt(
            att2["attempt_id"],
            attempt_status="interrupted_unknown",
            executed=0,
            verified=0,
        )
        assert ok_int is True
        persisted_att2 = await mem.get_execution_attempt(att2["attempt_id"])
        assert persisted_att2 is not None
        assert persisted_att2["attempt_status"] == "interrupted_unknown"
        assert persisted_att2["executed"] is None
        assert persisted_att2["verified"] is None
        assert persisted_att2["finished_at"] is not None

        all_attempts = await mem.get_attempts_by_evaluation(ev_id)
        assert [a["attempt_number"] for a in all_attempts] == [1, 2]
        ev_after = await mem.get_decision_evaluation(ev_id)
        assert ev_after is not None and ev_after["attempt_count"] == 2
    finally:
        await mem.close()


# =====================================================================
# 3. Single-Transaction Atomic & Idempotent Recovery
# =====================================================================
@pytest.mark.asyncio
async def test_atomic_idempotent_recovery_orphans_without_approval_and_preserves_verified_terminals(
    tmp_path: Path,
) -> None:
    """Covers V3.1.2 recovery guarantees:
    - Recovers orphaned `started` attempts with NO matching `pending_approvals` row.
    - Recovers orphaned `started` attempts even after `pending_approvals` already changed status.
    - Keeps executed=NULL, verified=NULL on both `execution_attempts` and updated `decision_evaluations`.
    - NEVER overwrites already-verified terminal evaluations (`success` / `verified=1`).
    - Strictly idempotent across repeated restarts.
    - Single SQLite transaction rolls back completely if a mid-recovery error occurs.
    """
    mem = MemoryEngine(tmp_path / "recovery_atomic.db")
    await mem.initialize()
    try:
        # Scenario A: Direct execution orphaned in 'started' (zero pending_approvals row)
        ev_a = await mem.create_decision_evaluation(
            {
                "trace_id": "trc_rec_a",
                "action_id": "act_rec_a",
                "entity_id": "light.a",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "user_direct_ui",
                "trigger_source": "api_gateway",
                "lifecycle_kind": "executed",
                "rationale": "Direct crash",
                "action_success": None,
                "verified": None,
                "verdict": "in_progress",
            }
        )
        att_a = await mem.start_execution_attempt(
            evaluation_id=ev_a,
            trace_id="trc_rec_a",
            action_id="act_rec_a",
            service="light.turn_off",
            attempt_kind="direct_execute",
            entity_id="light.a",
        )

        # Scenario B: Approved execution orphaned in 'started' where approval already finalized earlier
        ev_b = await mem.create_decision_evaluation(
            {
                "trace_id": "trc_rec_b",
                "action_id": "act_rec_b",
                "entity_id": "light.b",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "ai_proactive",
                "trigger_source": "approval_queue",
                "lifecycle_kind": "pending_approval",
                "rationale": "Approved crash",
                "action_success": None,
                "verified": None,
                "verdict": "pending_approval",
            }
        )
        att_b = await mem.start_execution_attempt(
            evaluation_id=ev_b,
            trace_id="trc_rec_b",
            action_id="act_rec_b",
            service="light.turn_off",
            attempt_kind="approved_execute",
            approval_id="apr_already_failed",
            entity_id="light.b",
        )

        # Scenario C: Orphaned retry attempt linked to an ALREADY verified terminal evaluation (verdict='success', verified=1)
        ev_c = await mem.create_decision_evaluation(
            {
                "trace_id": "trc_rec_c",
                "action_id": "act_rec_c",
                "entity_id": "light.c",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "user_direct_ui",
                "trigger_source": "api_gateway",
                "lifecycle_kind": "executed",
                "rationale": "Already verified success",
                "action_success": True,
                "verified": True,
                "verdict": "success",
            }
        )
        att_c = await mem.start_execution_attempt(
            evaluation_id=ev_c,
            trace_id="trc_rec_c",
            action_id="act_rec_c",
            service="light.turn_off",
            attempt_kind="direct_execute",
            entity_id="light.c",
        )

        # Scenario D: Already finalized terminal attempt (`verified_ok`) -> untouched!
        ev_d = await mem.create_decision_evaluation(
            {
                "trace_id": "trc_rec_d",
                "action_id": "act_rec_d",
                "entity_id": "light.d",
                "action_service": "light.turn_off",
                "decision_type": "lighting_or_fan_off",
                "command_origin": "user_direct_ui",
                "trigger_source": "api_gateway",
                "lifecycle_kind": "executed",
                "rationale": "Healthy done",
                "action_success": True,
                "verified": True,
                "verdict": "success",
            }
        )
        att_d = await mem.start_execution_attempt(
            evaluation_id=ev_d,
            trace_id="trc_rec_d",
            action_id="act_rec_d",
            service="light.turn_off",
            attempt_kind="direct_execute",
            entity_id="light.d",
        )
        assert await mem.finalize_execution_attempt(
            att_d["attempt_id"], attempt_status="verified_ok", executed=True, verified=True, after_state="off"
        )

        # 3a. Prove single-transaction atomicity via temporary failing SQLite trigger on decision_evaluations
        assert mem._conn is not None
        await mem._conn.execute(
            """
            CREATE TEMP TRIGGER fail_eval_update_once
            BEFORE UPDATE ON decision_evaluations
            BEGIN
                SELECT RAISE(ABORT, 'simulated_mid_tx_failure');
            END;
            """
        )
        await mem._conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="simulated_mid_tx_failure"):
            await mem.recover_interrupted_executions(now_ts=1000.0)

        # Rollback guaranteed: att_a, att_b, att_c MUST STILL be 'started' (zero partial commit!)
        for aid in (att_a["attempt_id"], att_b["attempt_id"], att_c["attempt_id"]):
            row = await mem.get_execution_attempt(aid)
            assert row is not None and row["attempt_status"] == "started"

        await mem._conn.execute("DROP TRIGGER temp.fail_eval_update_once")
        await mem._conn.commit()

        # 3b. Run real recovery once
        rec1 = await mem.recover_interrupted_executions(now_ts=2000.0)
        assert rec1["recovered_attempts"] == 3
        assert rec1["updated_evaluations"] == 2
        assert rec1["skipped_terminal_evaluations"] == 1

        # Verify A & B attempts + evaluations transitioned cleanly with NULL semantics
        for aid, eid in ((att_a["attempt_id"], ev_a), (att_b["attempt_id"], ev_b)):
            ar = await mem.get_execution_attempt(aid)
            assert ar is not None
            assert ar["attempt_status"] == "interrupted_unknown"
            assert ar["executed"] is None and ar["verified"] is None
            assert ar["finished_at"] == 2000.0

            er = await mem.get_decision_evaluation(eid)
            assert er is not None
            assert er["verdict"] == "interrupted_unknown"
            assert er["action_success"] is None and er["verified"] is None
            assert er["verdict_history"][-1]["verdict"] == "interrupted_unknown"

        # Verify C attempt became interrupted_unknown, while C's VERIFIED terminal evaluation was NOT overwritten!
        ar_c = await mem.get_execution_attempt(att_c["attempt_id"])
        assert ar_c is not None and ar_c["attempt_status"] == "interrupted_unknown"
        assert ar_c["executed"] is None and ar_c["verified"] is None
        er_c = await mem.get_decision_evaluation(ev_c)
        assert er_c is not None and er_c["verdict"] == "success" and er_c["verified"] == 1 and er_c["action_success"] == 1

        # Verify D remained verified_ok untouched
        ar_d = await mem.get_execution_attempt(att_d["attempt_id"])
        assert ar_d is not None and ar_d["attempt_status"] == "verified_ok" and ar_d["executed"] == 1 and ar_d["verified"] == 1

        # 3c. Idempotency: repeated recovery runs make ZERO changes and create ZERO new attempts
        rec2 = await mem.recover_interrupted_executions(now_ts=2500.0)
        rec3 = await mem.recover_interrupted_executions(now_ts=3000.0)
        assert rec2 == {"recovered_attempts": 0, "updated_evaluations": 0, "skipped_terminal_evaluations": 0}
        assert rec3 == {"recovered_attempts": 0, "updated_evaluations": 0, "skipped_terminal_evaluations": 0}
        ar_a_after = await mem.get_execution_attempt(att_a["attempt_id"])
        assert ar_a_after is not None and ar_a_after["finished_at"] == 2000.0
    finally:
        await mem.close()


# =====================================================================
# 4. End-to-End trace_id / action_id / attempt_id Linkage
# =====================================================================
@pytest.mark.asyncio
async def test_end_to_end_trace_action_attempt_linkage_direct_approval_blocked_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies trace_id, action_id, evaluation_id & attempt_id stay connected across:
    - Multi-action direct execution (1 trace -> 2 distinct evaluations + 2 attempts + action_results + rollback_snapshots).
    - Blocked-before-exec action (evaluation verdict='blocked_safe', latest_attempt_id=NULL, 0 attempts).
    - ApprovalQueue flow (`pending_approvals.trace_id` -> `pending_approval -> success` on SAME evaluation_id).
    - Governed rollback (`attempt_kind='rollback'`, `attempt_status='verified_ok'`).
    """
    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "light.l1": {"entity_id": "light.l1", "state": "on", "attributes": {}},
        "light.l2": {"entity_id": "light.l2", "state": "on", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {}},
    }
    cfg_dir = tmp_path / "cfg_link"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = {"house": {"name": "Link Test", "members": {"person.nguyen": "Nguyễn"}}, "rooms": {}}
    cfg.policies.setdefault("limits", {})["action_cooldown_sec"] = 0

    ha, calls = _make_mock_ha(states)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx, verify_timeout_sec=0.4, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "linkage.db")
    await mem.initialize()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=ZaloNotifier(ha, enabled=False))  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    sup.set_mode("full_auto")

    try:
        # 4a. Multi-action direct execution under ONE shared trace_id + cognitive_traces row
        trace_multi = "trc_multi_001"
        await mem.save_cognitive_trace(
            {
                "trace_id": trace_multi,
                "trigger_source": "direct_ui",
                "pipeline_profile": "UI_DIRECT_CONTROL",
                "input_summary": "Tắt 2 đèn l1 & l2 và chặn modbus",
                "complexity": "simple",
                "risk_level": "low",
                "confidence": 0.95,
                "outcome": "partial",
                "explanation": {"trace_id": trace_multi, "summary": "Test multi-action trace"},
            }
        )
        out_multi = await sup.autonomy_gate.dispatch(
            [
                ProposedAction(domain="light", service="turn_off", entity_id="light.l1", manager="api_gateway"),
                ProposedAction(domain="light", service="turn_off", entity_id="light.l2", manager="api_gateway"),
                ProposedAction(domain="modbus", service="write_register", data={"address": 1, "value": 0}, manager="api_gateway"),
            ],
            server_origin="user_direct_ui",
            origin_grant=sup._ui_origin_grant,
            summary="Tắt 2 đèn + thử modbus",
            trace_id=trace_multi,
        )
        assert out_multi["trace_id"] == trace_multi
        res_list = out_multi["exec_results"]
        assert len(res_list) == 3
        assert res_list[0].verified and res_list[0].attempt_id is not None and res_list[0].evaluation_id is not None
        assert res_list[1].verified and res_list[1].attempt_id is not None and res_list[1].evaluation_id is not None
        assert res_list[2].allowed is False and res_list[2].attempt_id is None

        # Verify 1 trace_id -> 3 distinct evaluations (2 success + 1 blocked_safe with NULL latest_attempt_id)
        evals = await mem.get_evaluations_by_trace(trace_multi)
        assert len(evals) == 3
        assert len({e["evaluation_id"] for e in evals}) == 3
        by_srv = {e["entity_id"] or e["action_service"]: e for e in evals}
        assert by_srv["light.l1"]["verdict"] == "success" and by_srv["light.l1"]["latest_attempt_id"] == res_list[0].attempt_id
        assert by_srv["light.l2"]["verdict"] == "success" and by_srv["light.l2"]["latest_attempt_id"] == res_list[1].attempt_id
        assert by_srv["modbus.write_register"]["verdict"] == "blocked_safe"
        assert by_srv["modbus.write_register"]["lifecycle_kind"] == "blocked_before_exec"
        assert by_srv["modbus.write_register"]["latest_attempt_id"] is None

        # Verify 2 attempts (only the 2 allowed actions!) and matching action_results & rollback_snapshots
        attempts = await mem.get_attempts_by_trace(trace_multi)
        assert len(attempts) == 2
        assert all(a["attempt_kind"] == "direct_execute" and a["attempt_status"] == "verified_ok" for a in attempts)
        assert all(a["executed"] == 1 and a["verified"] == 1 for a in attempts)

        assert mem._conn is not None
        async with mem._conn.execute(
            "SELECT entity_id, trace_id, action_id, attempt_id FROM action_results WHERE trace_id = ?",
            (trace_multi,),
        ) as cur:
            ar_rows = {r["entity_id"] or "modbus": dict(r) for r in await cur.fetchall()}
        assert ar_rows["light.l1"]["action_id"] == res_list[0].action_id
        assert ar_rows["light.l1"]["attempt_id"] == res_list[0].attempt_id

        snap_l1 = await mem.get_rollback_snapshot("light.l1")
        assert snap_l1 is not None
        assert snap_l1["trace_id"] == trace_multi
        assert snap_l1["action_id"] == res_list[0].action_id
        assert snap_l1["attempt_id"] == res_list[0].attempt_id

        # 4b. ApprovalQueue flow preserves trace_id & transitions SAME evaluation_id pending_approval -> success
        sup.set_mode("SUGGEST")
        trace_apr = "trc_apr_001"
        disp_apr = await sup.dispatch_governed_actions(
            [ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="butler_chat")],
            server_origin="chat_ai_extracted",
            origin_grant=sup._chat_origin_grant,
            summary="Chat đề xuất tắt đèn khách",
            trace_id=trace_apr,
        )
        assert disp_apr["pending_approval"] is not None
        apr_id = disp_apr["pending_approval"]["id"]
        persisted_apr = await sup.approval_queue.get_item(apr_id)
        assert persisted_apr is not None and persisted_apr["trace_id"] == trace_apr

        ev_before_apr = await mem.get_evaluations_by_trace(trace_apr)
        assert len(ev_before_apr) == 1
        eval_apr_id = ev_before_apr[0]["evaluation_id"]
        assert ev_before_apr[0]["verdict"] == "pending_approval"
        assert ev_before_apr[0]["action_success"] is None and ev_before_apr[0]["verified"] is None
        assert ev_before_apr[0]["latest_attempt_id"] is None

        apr_res = await sup.approval_queue.approve(apr_id, mode=sup.current_mode)
        assert apr_res["ok"] is True and apr_res["status"] == "approved"

        # SAME evaluation_id updated with full verdict_history ['pending_approval', 'success']!
        ev_after_apr = await mem.get_evaluations_by_trace(trace_apr)
        assert len(ev_after_apr) == 1 and ev_after_apr[0]["evaluation_id"] == eval_apr_id
        assert ev_after_apr[0]["verdict"] == "success"
        assert ev_after_apr[0]["action_success"] == 1 and ev_after_apr[0]["verified"] == 1
        assert [h["verdict"] for h in ev_after_apr[0]["verdict_history"]] == ["pending_approval", "success"]

        apr_attempts = await mem.get_attempts_by_trace(trace_apr)
        assert len(apr_attempts) == 1
        assert apr_attempts[0]["attempt_kind"] == "approved_execute"
        assert apr_attempts[0]["approval_id"] == apr_id
        assert apr_attempts[0]["payload_hash"] == persisted_apr["payload_hash"]
        assert apr_attempts[0]["attempt_status"] == "verified_ok"
        assert ev_after_apr[0]["latest_attempt_id"] == apr_attempts[0]["attempt_id"]

        # 4c. Governed rollback records execution_attempts(attempt_kind='rollback') linked to trace_rb
        sup.set_mode("full_auto")
        trace_rb = "trc_rb_001"
        rb_res = await sup.autonomy_gate.execute_rollback(entity_id="light.pk", mode="full_auto", trace_id=trace_rb)
        assert rb_res is not None and not isinstance(rb_res, list)
        assert rb_res.verified is True and rb_res.attempt_id is not None
        rb_attempts = await mem.get_attempts_by_trace(trace_rb)
        assert len(rb_attempts) == 1
        assert rb_attempts[0]["attempt_kind"] == "rollback"
        assert rb_attempts[0]["attempt_status"] == "verified_ok"
        assert rb_attempts[0]["executed"] == 1 and rb_attempts[0]["verified"] == 1
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


# =====================================================================
# 5. Retention 14d / 90d, Soft Thresholds & Emergency Disk Cap Audit
# =====================================================================
@pytest.mark.asyncio
async def test_retention_14d_90d_soft_thresholds_and_emergency_disk_cap_audit(tmp_path: Path) -> None:
    mem = MemoryEngine(tmp_path / "retention.db")
    await mem.initialize()
    try:
        now = 1_800_000_000.0
        day = 86400.0

        # Seed traces: 1 old (20d > 14d) + 4 fresh (5d <= 14d)
        await mem.save_cognitive_trace({"trace_id": "trc_old_20d", "ts": now - 20 * day, "input_summary": "old"})
        for i in range(4):
            await mem.save_cognitive_trace({"trace_id": f"trc_fresh_{i}", "ts": now - 5 * day + i, "input_summary": f"f{i}"})

        # Seed evaluations: 1 old (95d > 90d) + 5 mid-age (30d: trace already gone at 14d, eval MUST survive 90d!)
        await mem.create_decision_evaluation(
            {
                "evaluation_id": "eval_old_95d",
                "trace_id": "trc_gone_95d",
                "decision_type": "climate_adjust",
                "command_origin": "ai_proactive",
                "trigger_source": "home_manager",
                "lifecycle_kind": "executed",
                "rationale": "Expired eval",
                "verdict": "success",
                "ts": now - 95 * day,
            }
        )
        for i in range(5):
            await mem.create_decision_evaluation(
                {
                    "evaluation_id": f"eval_30d_{i}",
                    "trace_id": "trc_old_20d",
                    "decision_type": "climate_adjust",
                    "command_origin": "ai_proactive",
                    "trigger_source": "home_manager",
                    "lifecycle_kind": "executed",
                    "rationale": f"Still valid at 30d #{i}",
                    "verdict": "success",
                    "ts": now - 30 * day + i,
                }
            )

        # Seed execution_attempts: 1 terminal > 90d (pruned), 1 active 'started' > 90d (NEVER pruned!), 1 fresh 30d (kept)
        att_old_done = await mem.start_execution_attempt(
            evaluation_id="eval_old_95d",
            trace_id="trc_gone_95d",
            action_id="act_95d",
            service="light.turn_off",
            started_at=now - 95 * day,
        )
        await mem.finalize_execution_attempt(
            att_old_done["attempt_id"], attempt_status="verified_ok", executed=1, verified=1, finished_at=now - 95 * day + 2
        )
        att_old_started = await mem.start_execution_attempt(
            evaluation_id="eval_30d_0",
            trace_id="trc_old_20d",
            action_id="act_started_95d",
            service="light.turn_off",
            started_at=now - 95 * day,
        )
        att_fresh = await mem.start_execution_attempt(
            evaluation_id="eval_30d_1",
            trace_id="trc_old_20d",
            action_id="act_30d",
            service="light.turn_off",
            started_at=now - 30 * day,
        )
        await mem.finalize_execution_attempt(
            att_fresh["attempt_id"], attempt_status="verified_ok", executed=1, verified=1, finished_at=now - 30 * day + 2
        )

        # Seed lessons: 1 confirmed 200d old (NEVER deleted!) + 1 expired candidate 50d old (pruned) + 1 deactivated 35d old (pruned)
        lsn_conf = await mem.upsert_reusable_lesson(
            lesson_key="climate:ac_nguyen:night",
            domain="climate",
            decision_type="climate_adjust",
            context_signature="night",
            lesson_text="Ngủ đặt 27°C",
            status="confirmed",
            confidence=0.92,
            now_ts=now - 200 * day,
        )
        lsn_exp_cand = await mem.upsert_reusable_lesson(
            lesson_key="light:cand_old",
            domain="light",
            decision_type="lighting_or_fan_off",
            context_signature="day",
            lesson_text="Candidate quá hạn",
            status="candidate",
            now_ts=now - 50 * day,
        )
        lsn_deact = await mem.upsert_reusable_lesson(
            lesson_key="fan:deact_old",
            domain="fan",
            decision_type="lighting_or_fan_off",
            context_signature="night",
            lesson_text="Deactivated cũ",
            status="candidate",
            now_ts=now - 40 * day,
        )
        await mem.deactivate_reusable_lesson(lsn_deact["lesson_id"], reason="Không dùng nữa", now_ts=now - 35 * day)

        # 5a. Run retention with low soft thresholds (trace_soft_warn=2, eval_soft_warn=3):
        #     MUST warn WITHOUT deleting ANY unexpired rows!
        report = await mem.enforce_cognitive_retention(
            now_ts=now,
            trace_soft_warn=2,
            eval_soft_warn=3,
            attempt_soft_warn=100,
        )
        assert report["emergency_triggered"] is False
        assert report["deleted"]["cognitive_traces"] == 1
        assert report["deleted"]["decision_evaluations"] == 1
        assert report["deleted"]["execution_attempts"] == 1
        assert report["deleted"]["reusable_lessons"] == 2

        # Soft warnings fired for traces (4 > 2) & evaluations (5 > 3), yet ALL 4 traces & ALL 5 evaluations survived!
        warn_tables = {w["table"] for w in report["soft_warnings"]}
        assert {"cognitive_traces", "decision_evaluations"}.issubset(warn_tables)
        assert await mem.get_cognitive_trace("trc_old_20d") is None
        assert len(await mem.list_cognitive_traces(limit=20)) == 4
        assert await mem.get_decision_evaluation("eval_old_95d") is None
        kept_evals = await mem.list_decision_evaluations(limit=20)
        assert len(kept_evals) == 5
        # Independent compact_explanation still readable at day 30 even though trc_old_20d expired at day 14!
        assert kept_evals[0]["compact_explanation"]["trace_id"] == "trc_old_20d"

        # Active 'started' attempt & fresh 30d attempt both preserved; confirmed 200d lesson preserved!
        assert await mem.get_execution_attempt(att_old_done["attempt_id"]) is None
        assert await mem.get_execution_attempt(att_old_started["attempt_id"]) is not None
        assert await mem.get_execution_attempt(att_fresh["attempt_id"]) is not None
        assert await mem.get_reusable_lesson(lsn_conf["lesson_id"]) is not None
        assert await mem.get_reusable_lesson(lsn_exp_cand["lesson_id"]) is None
        assert await mem.get_reusable_lesson(lsn_deact["lesson_id"]) is None

        # Retention events recorded honestly in storage_retention_events
        events_ttl = await mem.get_retention_events(limit=20)
        assert len(events_ttl) >= 4
        assert all(ev["reason"] == "scheduled_ttl" and ev["deleted_count"] >= 1 for ev in events_ttl)

        # 5b. Emergency disk cap triggers explicit early pruning AND logs 'emergency_disk_cap' in storage_retention_events!
        em_report = await mem.enforce_cognitive_retention(
            now_ts=now + 10.0,
            emergency_db_cap_bytes=1024,  # Force emergency cap on this test DB
            emergency_prune_fraction=0.4,
        )
        assert em_report["emergency_triggered"] is True
        em_events = [e for e in await mem.get_retention_events(limit=30) if e["reason"] == "emergency_disk_cap"]
        assert len(em_events) >= 2
        assert any(e["table_name"] == "decision_evaluations" and e["deleted_count"] >= 1 for e in em_events)
        # Confirmed lesson STILL untouched even under emergency cap!
        assert await mem.get_reusable_lesson(lsn_conf["lesson_id"]) is not None
    finally:
        await mem.close()


# =====================================================================
# 6. reusable_lessons — Dedup, Bounded Metadata, Stale Exclusion & Cap 200
# =====================================================================
@pytest.mark.asyncio
async def test_reusable_lessons_dedup_bounded_metadata_stale_exclusion_and_5step_cap_200(
    tmp_path: Path,
) -> None:
    mem = MemoryEngine(tmp_path / "lessons.db")
    await mem.initialize()
    try:
        base_ts = 1_800_000_000.0
        day = 86400.0

        # 6a. Dedup + bounded evidence_digest (max 10 + rollup) + bounded distinct_days (max 60)
        lsn_id = ""
        for i in range(70):
            res = await mem.upsert_reusable_lesson(
                lesson_key="climate:ac_nguyen:evening_cool",
                domain="climate",
                entity_id="climate.ac_nguyen",
                decision_type="climate_adjust",
                context_signature="evening_hot",
                lesson_text="Chủ nhà thích 26°C buổi tối",
                status="confirmed" if i >= 3 else "candidate",
                confidence=0.6 + min(0.35, i * 0.01),
                evidence_item={"eval_id": f"eval_{i}", "ts": base_ts + i * day, "note": f"day {i}"},
                logical_day=f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
                now_ts=base_ts + i * day,
            )
            assert res["ok"] is True
            if i == 0:
                assert res["created"] is True and res["merged"] is False
                lsn_id = res["lesson_id"]
            else:
                assert res["created"] is False and res["merged"] is True

        lsn = await mem.get_reusable_lesson(lsn_id)
        assert lsn is not None
        assert lsn["status"] == "confirmed"
        assert lsn["evidence_count"] == 70
        assert lsn["total_distinct_days"] == 70
        assert len(lsn["evidence_digest"]) == MAX_LESSON_EVIDENCE_DIGEST
        assert lsn["historical_rollup"]["older_count"] == 70 - MAX_LESSON_EVIDENCE_DIGEST
        assert len(lsn["distinct_days"]) == MAX_LESSON_DISTINCT_DAYS

        # 6b. Stale review exclusion + contradiction threshold (>=2)
        stale_cnt = await mem.mark_stale_lessons(now_ts=base_ts + 200 * day, stale_days=90)
        assert stale_cnt == 1
        assert await mem.get_usable_lessons(domain="climate") == []  # stale_review MUST NOT be used automatically!

        # Re-confirm restores usability
        assert await mem.confirm_reusable_lesson(lsn_id, now_ts=base_ts + 201 * day) is True
        usable = await mem.get_usable_lessons(domain="climate")
        assert len(usable) == 1 and usable[0]["lesson_id"] == lsn_id

        # 1 contradiction keeps confirmed; 2nd contradiction moves confirmed -> stale_review!
        c1 = await mem.record_lesson_contradiction(
            "climate:ac_nguyen:evening_cool", evidence_item={"note": "contra 1"}, now_ts=base_ts + 202 * day
        )
        assert c1 is not None and c1["status"] == "confirmed" and c1["contradiction_count"] == 1
        c2 = await mem.record_lesson_contradiction(
            "climate:ac_nguyen:evening_cool", evidence_item={"note": "contra 2"}, now_ts=base_ts + 203 * day
        )
        assert c2 is not None and c2["status"] == "stale_review" and c2["contradiction_count"] == 2
        assert await mem.get_usable_lessons(domain="climate") == []
    finally:
        await mem.close()

    # 6c. Exact 5-step capacity rule at ceiling 200 (fresh DB)
    mem_cap = MemoryEngine(tmp_path / "lessons_cap200.db")
    await mem_cap.initialize()
    try:
        now = 1_850_000_000.0
        day = 86400.0

        # Seed 198 confirmed + 1 expired candidate (>45d) + 1 stale_review = 200 active lessons
        for i in range(198):
            r = await mem_cap.upsert_reusable_lesson(
                lesson_key=f"confirmed:key_{i:03d}",
                domain="climate",
                decision_type="climate_adjust",
                context_signature=f"sig_{i}",
                lesson_text=f"Confirmed lesson {i}",
                status="confirmed",
                confidence=0.9,
                now_ts=now - 10 * day,
            )
            assert r["ok"] is True

        r_exp_cand = await mem_cap.upsert_reusable_lesson(
            lesson_key="candidate:expired_slot",
            domain="light",
            decision_type="lighting_or_fan_off",
            context_signature="old",
            lesson_text="Expired candidate",
            status="candidate",
            now_ts=now - 60 * day,
        )
        assert r_exp_cand["ok"] is True

        r_stale = await mem_cap.upsert_reusable_lesson(
            lesson_key="stale:archivable_slot",
            domain="fan",
            decision_type="lighting_or_fan_off",
            context_signature="stale",
            lesson_text="Stale review lesson",
            status="stale_review",
            confidence=0.5,
            now_ts=now - 100 * day,
        )
        assert r_stale["ok"] is True

        # Step 2: 201st lesson evicts expired candidate -> admitted as confirmed (#199)
        r_199 = await mem_cap.upsert_reusable_lesson(
            lesson_key="confirmed:key_198",
            domain="climate",
            decision_type="climate_adjust",
            context_signature="sig_198",
            lesson_text="Confirmed lesson 198",
            status="confirmed",
            confidence=0.9,
            now_ts=now,
        )
        assert r_199["ok"] is True and r_199["created"] is True
        assert await mem_cap.get_reusable_lesson(r_exp_cand["lesson_id"]) is None

        # Step 3: 202nd lesson archives stale_review -> admitted as confirmed (#200)
        r_200 = await mem_cap.upsert_reusable_lesson(
            lesson_key="confirmed:key_199",
            domain="climate",
            decision_type="climate_adjust",
            context_signature="sig_199",
            lesson_text="Confirmed lesson 199",
            status="confirmed",
            confidence=0.9,
            now_ts=now,
        )
        assert r_200["ok"] is True and r_200["created"] is True
        archived_stale = await mem_cap.get_reusable_lesson(r_stale["lesson_id"])
        assert archived_stale is not None and archived_stale["status"] == "archived"

        # Now ALL 200/200 active lessons are CONFIRMED!
        confirmed_all = await mem_cap.get_usable_lessons(limit=250)
        assert len(confirmed_all) == MAX_ACTIVE_LESSONS

        # Step 1 STILL merges an existing lesson_key cleanly even when 200/200 full!
        r_merge = await mem_cap.upsert_reusable_lesson(
            lesson_key="confirmed:key_000",
            domain="climate",
            decision_type="climate_adjust",
            context_signature="sig_0",
            lesson_text="Confirmed lesson 0 updated",
            status="confirmed",
            now_ts=now + 60,
        )
        assert r_merge["ok"] is True and r_merge["merged"] is True and r_merge["capacity_warning"] is False

        # Step 4: Brand-new candidate MUST BE REJECTED; 100% of 200 confirmed lessons preserved untouched!
        r_rejected = await mem_cap.upsert_reusable_lesson(
            lesson_key="candidate:overflow_201",
            domain="light",
            decision_type="lighting_or_fan_off",
            context_signature="overflow",
            lesson_text="Should not evict any confirmed lesson",
            status="candidate",
            now_ts=now + 120,
        )
        assert r_rejected["ok"] is False
        assert r_rejected["created"] is False
        assert r_rejected["rejected_capacity"] is True
        assert r_rejected["capacity_warning"] is True
        assert len(await mem_cap.get_usable_lessons(limit=250)) == MAX_ACTIVE_LESSONS
    finally:
        await mem_cap.close()


# =====================================================================
# 7. Safe Upgrade From Pre-V3.1.2 Draft Schema (Legacy decision_evaluations & cognitive_traces)
# =====================================================================
@pytest.mark.asyncio
async def test_phase1_3_safe_upgrade_from_pre_v312_draft_tables_without_data_loss(tmp_path: Path) -> None:
    """Ensures DBs containing an earlier V1 draft `cognitive_traces` / `decision_evaluations` schema
    migrate cleanly to V3.1.2 without OperationalError and preserve existing rows."""
    db_path = tmp_path / "pre_v312_draft_copy.db"
    now = time.time()
    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(
            """
            CREATE TABLE cognitive_traces (
                trace_id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                trigger_source TEXT NOT NULL,
                input_summary TEXT NOT NULL,
                route TEXT,
                complexity TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                confidence REAL NOT NULL,
                outcome TEXT NOT NULL,
                estimated_tokens INTEGER NOT NULL DEFAULT 0,
                total_latency_ms INTEGER NOT NULL DEFAULT 0,
                trace_json TEXT NOT NULL
            );
            CREATE TABLE decision_evaluations (
                trace_id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                trigger_source TEXT NOT NULL,
                entity_ids_json TEXT,
                rationale TEXT NOT NULL,
                data_used_json TEXT,
                sufficient_evidence INTEGER,
                confidence REAL,
                action_success INTEGER,
                verified_all INTEGER,
                goal_alignment REAL,
                side_effects_json TEXT,
                should_decide_differently INTEGER,
                reusable_lesson TEXT,
                verdict TEXT NOT NULL,
                score REAL,
                updated_at REAL NOT NULL
            );
            """
        )
        raw.execute(
            "INSERT INTO cognitive_traces (trace_id, ts, trigger_source, input_summary, complexity, risk_level, confidence, outcome, trace_json) "
            "VALUES ('trc_leg_1', ?, 'chat', 'Old trace', 'simple', 'low', 0.9, 'ok', '{}')",
            (now - 60,),
        )
        raw.execute(
            "INSERT INTO decision_evaluations (trace_id, ts, trigger_source, rationale, verdict, updated_at) "
            "VALUES ('trc_leg_1', ?, 'chat', 'Old rationale', 'success', ?)",
            (now - 60, now - 60),
        )
        raw.commit()
    finally:
        raw.close()

    mem = MemoryEngine(db_path)
    await mem.initialize()
    try:
        tr = await mem.get_cognitive_trace("trc_leg_1")
        assert tr is not None and tr["pipeline_profile"] == "UNKNOWN" and tr["explanation"] == {}
        evs = await mem.get_evaluations_by_trace("trc_leg_1")
        assert len(evs) == 1
        assert evs[0]["evaluation_id"] == "eval_leg_trc_leg_1"
        assert evs[0]["rationale"] == "Old rationale"
        assert evs[0]["verdict"] == "success"
    finally:
        await mem.close()
