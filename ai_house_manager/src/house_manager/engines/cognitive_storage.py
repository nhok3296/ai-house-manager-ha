"""Phase 1.3 — Cognitive Trace, Decision Evaluation, Execution Attempts, Reusable Lessons & Retention Storage.

Mixed into `MemoryEngine` so all Phase 1.3 tables share the single SQLite connection
and single `_write_lock` with strict V3.1.2 guarantees:
1. Five dedicated tables: `cognitive_traces`, `decision_evaluations`, `execution_attempts`,
   `reusable_lessons`, `storage_retention_events`.
2. Write-Once-Start, Finalize-Once-Terminal lifecycle for `execution_attempts` with strict
   NULL semantics (`executed=NULL`, `verified=NULL` for `started` and `interrupted_unknown`).
3. Single-transaction atomic, idempotent `recover_interrupted_executions()` that recovers
   ALL orphaned `execution_attempts.attempt_status='started'` (independent of `pending_approvals`)
   and NEVER overwrites already-verified terminal `decision_evaluations`.
4. Time-first retention (14d traces / 90d evaluations / 90d attempts), soft warning thresholds
   (3,000 / 5,000 / 8,000 rows — never silently deleting unexpired data), and explicit
   `storage_retention_events` audit logs for TTL or emergency disk cap pruning.
5. `reusable_lessons` 5-step capacity rule (max 200 active): NEVER sacrifices `confirmed`
   lessons to admit new `candidate` lessons; bounds `evidence_digest_json` (10) and
   `distinct_days_json` (60) with rollup metadata; excludes `stale_review` from auto-use.
"""

from __future__ import annotations

from pathlib import Path

import datetime
import json
import logging
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

# V3.1.2 Retention & Capacity Constants
COGNITIVE_TRACES_RETENTION_DAYS: int = 14
COGNITIVE_TRACES_SOFT_WARN_ROWS: int = 3000

DECISION_EVALUATIONS_RETENTION_DAYS: int = 90
DECISION_EVALUATIONS_SOFT_WARN_ROWS: int = 5000

EXECUTION_ATTEMPTS_RETENTION_DAYS: int = 90
EXECUTION_ATTEMPTS_SOFT_WARN_ROWS: int = 8000

EMERGENCY_DB_CAP_BYTES: int = 100 * 1024 * 1024  # 100 MB emergency ceiling

MAX_ACTIVE_LESSONS: int = 200
MAX_LESSON_EVIDENCE_DIGEST: int = 10
MAX_LESSON_DISTINCT_DAYS: int = 60
CANDIDATE_LESSON_EXPIRY_DAYS: int = 45
INACTIVE_LESSON_PURGE_DAYS: int = 30
STALE_LESSON_AGE_DAYS: int = 90
MAX_VERDICT_HISTORY: int = 12

VALID_ATTEMPT_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"verified_ok", "unverified", "ha_error", "blocked", "interrupted_unknown"}
)
VALID_ATTEMPT_KINDS: frozenset[str] = frozenset({"direct_execute", "approved_execute", "rollback"})
VALID_LESSON_STATUSES: frozenset[str] = frozenset(
    {"candidate", "confirmed", "stale_review", "deactivated", "superseded", "archived"}
)
CONFIRMATION_SOURCE_CAUSAL: str = "causal_evidence"
CONFIRMATION_SOURCE_MANUAL: str = "manual_owner_api"
CONFIRMATION_SOURCE_BOTH: str = "manual_owner_and_causal_evidence"
VALID_CONFIRMATION_SOURCES: frozenset[str] = frozenset(
    {
        CONFIRMATION_SOURCE_CAUSAL,
        CONFIRMATION_SOURCE_MANUAL,
        CONFIRMATION_SOURCE_BOTH,
    }
)
# Terminal evaluation verdicts that MUST NOT be overwritten by crash recovery
_PROTECTED_TERMINAL_VERDICTS: frozenset[str] = frozenset(
    {"success", "blocked_safe", "overridden_by_user", "advisory", "needs_clarification"}
)


def _bool_or_none_to_int(val: bool | int | None) -> int | None:
    if val is None:
        return None
    return 1 if bool(val) else 0


class CognitiveStorageMixin:
    """Mixin adding Phase 1.3 Trace, Evaluation, Execution Attempt, Lesson & Retention storage to MemoryEngine."""

    async def _create_cognitive_tables_and_migrations(self) -> None:
        """Create the 5 Phase 1.3 tables and apply safe migrations for both v3.5.0 and pre-V3.1.2 draft DBs."""
        assert self._conn is not None

        # Upgrade pre-V3.1.2 draft `cognitive_traces` (which had legacy `route TEXT NOT NULL` instead of `pipeline_profile`)
        async with self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='cognitive_traces'"
        ) as cur:
            has_ct = (await cur.fetchone()) is not None
        legacy_ct_migrated = False
        if has_ct:
            async with self._conn.execute("PRAGMA table_info(cognitive_traces)") as cur:
                ct_cols = {row["name"] for row in await cur.fetchall()}
            if "route" in ct_cols or "pipeline_profile" not in ct_cols:
                await self._conn.execute("DROP TABLE IF EXISTS cognitive_traces_legacy_v1")
                await self._conn.execute(
                    "ALTER TABLE cognitive_traces RENAME TO cognitive_traces_legacy_v1"
                )
                await self._conn.commit()
                legacy_ct_migrated = True

        # Upgrade pre-V3.1.2 draft `decision_evaluations` (which lacked `evaluation_id` PK / `action_id`)
        async with self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='decision_evaluations'"
        ) as cur:
            has_de = (await cur.fetchone()) is not None
        if has_de:
            async with self._conn.execute("PRAGMA table_info(decision_evaluations)") as cur:
                de_cols = {row["name"] for row in await cur.fetchall()}
            if "evaluation_id" not in de_cols:
                await self._conn.execute("DROP TABLE IF EXISTS decision_evaluations_legacy_v1")
                await self._conn.execute(
                    "ALTER TABLE decision_evaluations RENAME TO decision_evaluations_legacy_v1"
                )
                await self._conn.commit()
                legacy_de_migrated = True
            else:
                legacy_de_migrated = False
        else:
            legacy_de_migrated = False

        await self._conn.executescript(
            """
            -- Phase 1.3 Table 1: cognitive_traces (Retention: 14 days, soft warning: 3,000 rows)
            CREATE TABLE IF NOT EXISTS cognitive_traces (
                trace_id TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                trigger_source TEXT NOT NULL,
                pipeline_profile TEXT NOT NULL,
                input_summary TEXT NOT NULL,
                complexity TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                confidence REAL NOT NULL,
                outcome TEXT NOT NULL,
                estimated_tokens INTEGER NOT NULL DEFAULT 0,
                total_latency_ms INTEGER NOT NULL DEFAULT 0,
                explanation_json TEXT NOT NULL,
                trace_json TEXT NOT NULL
            );

            -- Phase 1.3 Table 2: decision_evaluations (Retention: 90 days, soft warning: 5,000 rows)
            CREATE TABLE IF NOT EXISTS decision_evaluations (
                evaluation_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL,
                action_id TEXT,
                entity_id TEXT,
                action_service TEXT,
                decision_type TEXT NOT NULL,
                command_origin TEXT NOT NULL,
                trigger_source TEXT NOT NULL,
                lifecycle_kind TEXT NOT NULL,
                latest_attempt_id TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                expected_state TEXT,
                rationale TEXT NOT NULL,
                data_used_json TEXT NOT NULL DEFAULT '[]',
                sufficient_evidence INTEGER NOT NULL DEFAULT 1,
                confidence REAL NOT NULL DEFAULT 0.75,
                action_success INTEGER,
                verified INTEGER,
                goal_alignment REAL NOT NULL DEFAULT 0.8,
                side_effects_json TEXT NOT NULL DEFAULT '[]',
                should_decide_differently INTEGER NOT NULL DEFAULT 0,
                causal_override_status TEXT NOT NULL DEFAULT 'none',
                override_source TEXT,
                lesson_id TEXT,
                verdict TEXT NOT NULL,
                verdict_history_json TEXT NOT NULL DEFAULT '[]',
                compact_explanation_json TEXT NOT NULL,
                score REAL NOT NULL DEFAULT 0.8,
                ts REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            -- Phase 1.3 Table 3: execution_attempts (Retention: 90 days, soft warning: 8,000 rows)
            -- Write-Once-Start, Finalize-Once-Terminal; executed/verified MUST be NULL for started & interrupted_unknown
            CREATE TABLE IF NOT EXISTS execution_attempts (
                attempt_id TEXT PRIMARY KEY,
                evaluation_id TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                action_id TEXT NOT NULL,
                approval_id TEXT,
                entity_id TEXT,
                service TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                attempt_kind TEXT NOT NULL,
                payload_hash TEXT,
                ha_context_id TEXT,
                before_state TEXT,
                after_state TEXT,
                allowed INTEGER NOT NULL,
                executed INTEGER,
                verified INTEGER,
                attempt_status TEXT NOT NULL,
                policy_reason TEXT NOT NULL DEFAULT '',
                error TEXT,
                started_at REAL NOT NULL,
                finished_at REAL
            );

            -- Phase 1.3 Table 4: reusable_lessons (Max 200 active; confirmed never sacrificed)
            CREATE TABLE IF NOT EXISTS reusable_lessons (
                lesson_id TEXT PRIMARY KEY,
                lesson_key TEXT UNIQUE NOT NULL,
                domain TEXT NOT NULL,
                entity_id TEXT,
                decision_type TEXT NOT NULL,
                context_signature TEXT NOT NULL,
                lesson_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'candidate',
                confidence REAL NOT NULL DEFAULT 0.55,
                evidence_count INTEGER NOT NULL DEFAULT 1,
                contradiction_count INTEGER NOT NULL DEFAULT 0,
                total_distinct_days INTEGER NOT NULL DEFAULT 1,
                distinct_days_json TEXT NOT NULL DEFAULT '[]',
                evidence_digest_json TEXT NOT NULL DEFAULT '[]',
                historical_rollup_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                last_confirmed_at REAL NOT NULL,
                last_used_at REAL,
                updated_at REAL NOT NULL,
                expires_at REAL,
                deactivated_reason TEXT,
                superseded_by TEXT,
                confirmation_source TEXT,
                confirmed_by TEXT,
                manual_confirmed_at REAL,
                confirmation_reason TEXT,
                evidence_threshold_met INTEGER
            );

            -- Phase 1.3 Table 5: storage_retention_events (honest pruning audit trail)
            CREATE TABLE IF NOT EXISTS storage_retention_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                table_name TEXT NOT NULL,
                deleted_count INTEGER NOT NULL,
                reason TEXT NOT NULL,
                oldest_remaining_ts REAL
            );
            """
        )

        # Backfill any rows from legacy V1 cognitive_traces table before dropping it
        if legacy_ct_migrated:
            async with self._conn.execute("SELECT * FROM cognitive_traces_legacy_v1") as cur:
                old_ct_rows = [dict(r) for r in await cur.fetchall()]
            for r in old_ct_rows:
                tid = str(r.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}")
                await self._conn.execute(
                    """
                    INSERT OR IGNORE INTO cognitive_traces (
                        trace_id, ts, trigger_source, pipeline_profile, input_summary,
                        complexity, risk_level, confidence, outcome,
                        estimated_tokens, total_latency_ms, explanation_json, trace_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        float(r.get("ts") or time.time()),
                        str(r.get("trigger_source") or "legacy"),
                        str(r.get("pipeline_profile") or r.get("route") or "UNKNOWN"),
                        str(r.get("input_summary") or "")[:500],
                        str(r.get("complexity") or "simple"),
                        str(r.get("risk_level") or "low"),
                        float(r.get("confidence") if r.get("confidence") is not None else 0.75),
                        str(r.get("outcome") or "completed"),
                        int(r.get("estimated_tokens") or 0),
                        int(r.get("total_latency_ms") or 0),
                        str(r.get("explanation_json") or "{}"),
                        str(r.get("trace_json") or "{}"),
                    ),
                )
            await self._conn.execute("DROP TABLE IF EXISTS cognitive_traces_legacy_v1")

        # Backfill any rows from legacy V1 decision_evaluations table before dropping it
        if legacy_de_migrated:
            async with self._conn.execute("SELECT * FROM decision_evaluations_legacy_v1") as cur:
                old_rows = [dict(r) for r in await cur.fetchall()]
            for r in old_rows:
                tid = str(r.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}")
                ts_v = float(r.get("ts") or time.time())
                upd_v = float(r.get("updated_at") or ts_v)
                verdict_v = str(r.get("verdict") or "advisory")
                rat_v = str(r.get("rationale") or "")
                await self._conn.execute(
                    """
                    INSERT OR IGNORE INTO decision_evaluations (
                        evaluation_id, trace_id, action_id, entity_id, action_service,
                        decision_type, command_origin, trigger_source, lifecycle_kind,
                        latest_attempt_id, attempt_count, expected_state, rationale,
                        data_used_json, sufficient_evidence, confidence,
                        action_success, verified, goal_alignment, side_effects_json,
                        should_decide_differently, causal_override_status, override_source,
                        lesson_id, verdict, verdict_history_json, compact_explanation_json,
                        score, ts, updated_at
                    ) VALUES (?, ?, NULL, NULL, NULL, 'legacy', 'ai_proactive', ?, 'advisory',
                              NULL, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', NULL, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"eval_leg_{tid}",
                        tid,
                        str(r.get("trigger_source") or "legacy"),
                        rat_v,
                        str(r.get("data_used_json") or "[]"),
                        int(r.get("sufficient_evidence") if r.get("sufficient_evidence") is not None else 1),
                        float(r.get("confidence") if r.get("confidence") is not None else 0.75),
                        r.get("action_success"),
                        r.get("verified_all"),
                        float(r.get("goal_alignment") if r.get("goal_alignment") is not None else 0.8),
                        str(r.get("side_effects_json") or "[]"),
                        int(r.get("should_decide_differently") or 0),
                        verdict_v,
                        json.dumps([{"verdict": verdict_v, "ts": ts_v, "note": "migrated_from_legacy"}], ensure_ascii=False),
                        json.dumps({"trace_id": tid, "rationale": rat_v, "verdict": verdict_v}, ensure_ascii=False),
                        float(r.get("score") if r.get("score") is not None else 0.8),
                        ts_v,
                        upd_v,
                    ),
                )
            await self._conn.execute("DROP TABLE IF EXISTS decision_evaluations_legacy_v1")

        # Safe nullable/default column migrations for pre-V3.1.2 `cognitive_traces` & existing tables
        for tbl_name, new_cols in (
            (
                "cognitive_traces",
                (
                    ("pipeline_profile", "TEXT NOT NULL DEFAULT 'UNKNOWN'"),
                    ("explanation_json", "TEXT NOT NULL DEFAULT '{}'"),
                ),
            ),
            ("action_results", (("trace_id", "TEXT"), ("action_id", "TEXT"), ("attempt_id", "TEXT"))),
            ("rollback_snapshots", (("trace_id", "TEXT"), ("action_id", "TEXT"), ("attempt_id", "TEXT"))),
            (
                "reusable_lessons",
                (
                    ("confirmation_source", "TEXT"),
                    ("confirmed_by", "TEXT"),
                    ("manual_confirmed_at", "REAL"),
                    ("confirmation_reason", "TEXT"),
                    ("evidence_threshold_met", "INTEGER"),
                ),
            ),
        ):
            async with self._conn.execute(f"PRAGMA table_info({tbl_name})") as cur:
                existing_cols = {row["name"] for row in await cur.fetchall()}
            for col_name, col_type in new_cols:
                if col_name not in existing_cols:
                    await self._conn.execute(f"ALTER TABLE {tbl_name} ADD COLUMN {col_name} {col_type}")

        # Create indexes strictly AFTER column/table migrations have completed
        await self._conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_cognitive_traces_ts ON cognitive_traces(ts);
            CREATE INDEX IF NOT EXISTS idx_evals_trace ON decision_evaluations(trace_id);
            CREATE INDEX IF NOT EXISTS idx_evals_action ON decision_evaluations(action_id);
            CREATE INDEX IF NOT EXISTS idx_evals_entity_ts ON decision_evaluations(entity_id, ts);
            CREATE INDEX IF NOT EXISTS idx_evals_ts ON decision_evaluations(ts);
            CREATE INDEX IF NOT EXISTS idx_attempts_eval ON execution_attempts(evaluation_id, attempt_number);
            CREATE INDEX IF NOT EXISTS idx_attempts_trace ON execution_attempts(trace_id);
            CREATE INDEX IF NOT EXISTS idx_attempts_status ON execution_attempts(attempt_status);
            CREATE INDEX IF NOT EXISTS idx_attempts_ha_ctx ON execution_attempts(ha_context_id);
            CREATE INDEX IF NOT EXISTS idx_lessons_status_domain ON reusable_lessons(status, domain);
            CREATE INDEX IF NOT EXISTS idx_lessons_entity ON reusable_lessons(entity_id);
            CREATE INDEX IF NOT EXISTS idx_lessons_conf_source ON reusable_lessons(confirmation_source);
            CREATE INDEX IF NOT EXISTS idx_retention_events_tbl_ts ON storage_retention_events(table_name, ts);
            """
        )
        await self._conn.commit()

    # ------------------------------------------------------------------
    # 1. cognitive_traces CRUD
    # ------------------------------------------------------------------
    async def save_cognitive_trace(self, trace: dict[str, Any]) -> str:
        """Persist a structured cognitive pipeline trace (14-day retention)."""
        trace_id = str(trace.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}").strip()
        ts = float(trace.get("ts") if trace.get("ts") is not None else time.time())
        explanation_json = (
            trace["explanation_json"]
            if isinstance(trace.get("explanation_json"), str)
            else json.dumps(trace.get("explanation") or {}, ensure_ascii=False)
        )
        trace_json = (
            trace["trace_json"]
            if isinstance(trace.get("trace_json"), str)
            else json.dumps(trace.get("trace") or trace, ensure_ascii=False)
        )
        async with self._write_lock:
            if self._conn is None:
                return trace_id
            await self._conn.execute(
                """
                INSERT INTO cognitive_traces (
                    trace_id, ts, trigger_source, pipeline_profile, input_summary,
                    complexity, risk_level, confidence, outcome,
                    estimated_tokens, total_latency_ms, explanation_json, trace_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trace_id) DO UPDATE SET
                    outcome=excluded.outcome,
                    confidence=excluded.confidence,
                    estimated_tokens=excluded.estimated_tokens,
                    total_latency_ms=excluded.total_latency_ms,
                    explanation_json=excluded.explanation_json,
                    trace_json=excluded.trace_json
                """,
                (
                    trace_id,
                    ts,
                    str(trace.get("trigger_source") or "unknown"),
                    str(trace.get("pipeline_profile") or "UNKNOWN"),
                    str(trace.get("input_summary") or "")[:500],
                    str(trace.get("complexity") or "simple"),
                    str(trace.get("risk_level") or "low"),
                    float(trace.get("confidence") if trace.get("confidence") is not None else 0.75),
                    str(trace.get("outcome") or "completed"),
                    int(trace.get("estimated_tokens") or 0),
                    int(trace.get("total_latency_ms") or 0),
                    explanation_json,
                    trace_json,
                ),
            )
            await self._conn.commit()
        return trace_id

    async def get_cognitive_trace(self, trace_id: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM cognitive_traces WHERE trace_id = ?", (trace_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._decode_trace_row(dict(row))

    async def list_cognitive_traces(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        trigger_source: str | None = None,
        pipeline_profile: str | None = None,
        outcome: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if trigger_source:
            clauses.append("trigger_source = ?")
            params.append(trigger_source)
        if pipeline_profile:
            clauses.append("pipeline_profile = ?")
            params.append(pipeline_profile)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, limit), max(0, int(offset))])
        async with self._conn.execute(
            f"SELECT * FROM cognitive_traces {where_sql} ORDER BY ts DESC LIMIT ? OFFSET ?",
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        return [self._decode_trace_row(dict(r)) for r in rows]

    async def count_cognitive_traces(
        self,
        *,
        trigger_source: str | None = None,
        pipeline_profile: str | None = None,
        outcome: str | None = None,
    ) -> int:
        if self._conn is None:
            return 0
        clauses: list[str] = []
        params: list[Any] = []
        if trigger_source:
            clauses.append("trigger_source = ?")
            params.append(trigger_source)
        if pipeline_profile:
            clauses.append("pipeline_profile = ?")
            params.append(pipeline_profile)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._conn.execute(
            f"SELECT COUNT(*) AS cnt FROM cognitive_traces {where_sql}", tuple(params)
        ) as cur:
            row = await cur.fetchone()
        return int(row["cnt"] or 0) if row is not None else 0

    async def tag_trace_owner(self, trace_id: str, owner_id: str) -> None:
        """Stamp server-verified principal `owner_id` onto linked decision_evaluations compact_explanation."""
        clean_owner = str(owner_id or "").strip()
        if self._conn is None or not trace_id or not clean_owner:
            return
        async with self._write_lock:
            async with self._conn.execute(
                "SELECT evaluation_id, compact_explanation_json FROM decision_evaluations WHERE trace_id = ?",
                (trace_id,),
            ) as cur:
                rows = await cur.fetchall()
            for r in rows:
                try:
                    compact = json.loads(r["compact_explanation_json"] or "{}")
                    if not isinstance(compact, dict):
                        compact = {}
                except (TypeError, ValueError):
                    compact = {}
                if compact.get("owner_id") != clean_owner:
                    compact["owner_id"] = clean_owner
                    await self._conn.execute(
                        "UPDATE decision_evaluations SET compact_explanation_json = ? WHERE evaluation_id = ?",
                        (json.dumps(compact, ensure_ascii=False), r["evaluation_id"]),
                    )
            if rows:
                await self._conn.commit()

    @staticmethod
    def _decode_trace_row(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst, default in (
            ("explanation_json", "explanation", {}),
            ("trace_json", "trace", {}),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        return row

    # ------------------------------------------------------------------
    # 2. decision_evaluations CRUD & Lifecycle
    # ------------------------------------------------------------------
    async def create_decision_evaluation(self, eval_doc: dict[str, Any]) -> str:
        """Insert a decision evaluation (supports multiple evaluations per trace_id; 90-day retention)."""
        evaluation_id = str(eval_doc.get("evaluation_id") or f"eval_{uuid.uuid4().hex[:10]}").strip()
        trace_id = str(eval_doc.get("trace_id") or f"trc_{uuid.uuid4().hex[:12]}").strip()
        now = float(eval_doc.get("ts") if eval_doc.get("ts") is not None else time.time())
        updated_at = float(eval_doc.get("updated_at") if eval_doc.get("updated_at") is not None else now)
        verdict = str(eval_doc.get("verdict") or "pending_approval")

        history = eval_doc.get("verdict_history")
        if not isinstance(history, list) or not history:
            history = [{"verdict": verdict, "ts": now, "note": str(eval_doc.get("rationale") or "")[:200]}]
        history = history[-MAX_VERDICT_HISTORY:]

        compact_expl = eval_doc.get("compact_explanation")
        if compact_expl is None:
            compact_expl = {
                "trace_id": trace_id,
                "evaluation_id": evaluation_id,
                "action_id": eval_doc.get("action_id"),
                "entity_id": eval_doc.get("entity_id"),
                "action_service": eval_doc.get("action_service"),
                "command_origin": eval_doc.get("command_origin") or "ai_proactive",
                "rationale": str(eval_doc.get("rationale") or ""),
                "verdict": verdict,
                "captured_at": now,
            }

        async with self._write_lock:
            if self._conn is None:
                return evaluation_id
            await self._conn.execute(
                """
                INSERT INTO decision_evaluations (
                    evaluation_id, trace_id, action_id, entity_id, action_service,
                    decision_type, command_origin, trigger_source, lifecycle_kind,
                    latest_attempt_id, attempt_count, expected_state, rationale,
                    data_used_json, sufficient_evidence, confidence,
                    action_success, verified, goal_alignment, side_effects_json,
                    should_decide_differently, causal_override_status, override_source,
                    lesson_id, verdict, verdict_history_json, compact_explanation_json,
                    score, ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evaluation_id,
                    trace_id,
                    eval_doc.get("action_id"),
                    eval_doc.get("entity_id"),
                    eval_doc.get("action_service"),
                    str(eval_doc.get("decision_type") or "general"),
                    str(eval_doc.get("command_origin") or "ai_proactive"),
                    str(eval_doc.get("trigger_source") or "single_autonomy_gate"),
                    str(eval_doc.get("lifecycle_kind") or "executed"),
                    eval_doc.get("latest_attempt_id"),
                    int(eval_doc.get("attempt_count") or 0),
                    eval_doc.get("expected_state"),
                    str(eval_doc.get("rationale") or ""),
                    json.dumps(eval_doc.get("data_used") or [], ensure_ascii=False),
                    1 if eval_doc.get("sufficient_evidence", True) else 0,
                    float(eval_doc.get("confidence") if eval_doc.get("confidence") is not None else 0.75),
                    _bool_or_none_to_int(eval_doc.get("action_success")),
                    _bool_or_none_to_int(eval_doc.get("verified")),
                    float(eval_doc.get("goal_alignment") if eval_doc.get("goal_alignment") is not None else 0.8),
                    json.dumps(eval_doc.get("side_effects") or [], ensure_ascii=False),
                    1 if eval_doc.get("should_decide_differently", False) else 0,
                    str(eval_doc.get("causal_override_status") or "none"),
                    eval_doc.get("override_source"),
                    eval_doc.get("lesson_id"),
                    verdict,
                    json.dumps(history, ensure_ascii=False),
                    json.dumps(compact_expl, ensure_ascii=False),
                    float(eval_doc.get("score") if eval_doc.get("score") is not None else 0.8),
                    now,
                    updated_at,
                ),
            )
            await self._conn.commit()
        return evaluation_id

    async def update_decision_evaluation_lifecycle(
        self,
        evaluation_id: str,
        *,
        verdict: str,
        action_success: bool | int | None = None,
        verified: bool | int | None = None,
        latest_attempt_id: str | None = None,
        lifecycle_kind: str | None = None,
        note: str = "",
        score: float | None = None,
        ts: float | None = None,
    ) -> bool:
        """Advance an evaluation's lifecycle while preserving full verdict history & exact NULL semantics."""
        now = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return False
            async with self._conn.execute(
                "SELECT verdict_history_json, compact_explanation_json, latest_attempt_id, lifecycle_kind, score "
                "FROM decision_evaluations WHERE evaluation_id = ?",
                (evaluation_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return False

            try:
                hist = json.loads(row["verdict_history_json"] or "[]")
                if not isinstance(hist, list):
                    hist = []
            except (TypeError, ValueError):
                hist = []
            hist.append(
                {
                    "verdict": verdict,
                    "ts": now,
                    "attempt_id": latest_attempt_id or row["latest_attempt_id"],
                    "note": str(note or "")[:200],
                }
            )
            hist = hist[-MAX_VERDICT_HISTORY:]

            try:
                compact = json.loads(row["compact_explanation_json"] or "{}")
                if not isinstance(compact, dict):
                    compact = {}
            except (TypeError, ValueError):
                compact = {}
            compact["verdict"] = verdict
            compact["updated_at"] = now
            if latest_attempt_id:
                compact["latest_attempt_id"] = latest_attempt_id
            if note:
                compact["latest_note"] = str(note)[:240]

            eff_attempt = latest_attempt_id if latest_attempt_id is not None else row["latest_attempt_id"]
            eff_kind = lifecycle_kind if lifecycle_kind is not None else row["lifecycle_kind"]
            eff_score = float(score) if score is not None else float(row["score"])

            cur_u = await self._conn.execute(
                """
                UPDATE decision_evaluations
                SET verdict = ?,
                    action_success = ?,
                    verified = ?,
                    latest_attempt_id = ?,
                    lifecycle_kind = ?,
                    verdict_history_json = ?,
                    compact_explanation_json = ?,
                    score = ?,
                    updated_at = ?
                WHERE evaluation_id = ?
                """,
                (
                    verdict,
                    _bool_or_none_to_int(action_success),
                    _bool_or_none_to_int(verified),
                    eff_attempt,
                    eff_kind,
                    json.dumps(hist, ensure_ascii=False),
                    json.dumps(compact, ensure_ascii=False),
                    eff_score,
                    now,
                    evaluation_id,
                ),
            )
            await self._conn.commit()
            return (cur_u.rowcount or 0) == 1

    async def update_evaluation_reflection(
        self,
        evaluation_id: str,
        *,
        data_used: list[Any] | None = None,
        sufficient_evidence: bool | None = None,
        confidence: float | None = None,
        goal_alignment: float | None = None,
        side_effects: list[str] | None = None,
        should_decide_differently: bool | None = None,
        causal_override_status: str | None = None,
        override_source: str | None = None,
        lesson_id: str | None = None,
        compact_explanation_patch: dict[str, Any] | None = None,
        score: float | None = None,
        new_verdict: str | None = None,
        note: str = "",
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Update Phase 1.4 reflection/causal fields while strictly protecting verified terminal states.

        Protection rules:
        - NEVER overwrites `action_success` or `verified` on an existing evaluation.
        - `new_verdict='overridden_by_user'` is permitted ONLY from `verdict='success'` with `verified=1`
          (appends to `verdict_history_json` without erasing the prior `success` milestone).
        - NEVER overwrites `blocked_safe`, `failed`, `interrupted_unknown`, `unverified`,
          `pending_approval`, `advisory`, or `needs_clarification` with `overridden_by_user`
          or another conflicting terminal verdict.
        """
        now = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return {"updated": False, "verdict_changed": False, "reason": "SQLite chưa sẵn sàng"}
            async with self._conn.execute(
                "SELECT * FROM decision_evaluations WHERE evaluation_id = ?",
                (evaluation_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return {"updated": False, "verdict_changed": False, "reason": "Không tìm thấy evaluation"}

            ex = dict(row)
            cur_verdict = str(ex.get("verdict") or "").strip()
            cur_verified = ex.get("verified")
            eff_verdict = cur_verdict
            verdict_changed = False

            if new_verdict is not None and new_verdict != cur_verdict:
                if new_verdict == "overridden_by_user":
                    # Only a verified successful execution may transition to delayed overridden_by_user
                    if cur_verdict == "success" and cur_verified == 1:
                        eff_verdict = "overridden_by_user"
                        verdict_changed = True
                    else:
                        return {
                            "updated": False,
                            "verdict_changed": False,
                            "protected_terminal": True,
                            "reason": (
                                f"Từ chối ghi đè verdict '{cur_verdict}' (verified={cur_verified}) "
                                "bằng 'overridden_by_user'"
                            ),
                        }
                elif cur_verdict in _PROTECTED_TERMINAL_VERDICTS or cur_verdict in (
                    "failed",
                    "interrupted_unknown",
                    "unverified",
                ):
                    return {
                        "updated": False,
                        "verdict_changed": False,
                        "protected_terminal": True,
                        "reason": f"Bảo vệ trạng thái terminal đã chốt '{cur_verdict}' — không ghi đè sang '{new_verdict}'",
                    }
                else:
                    eff_verdict = new_verdict
                    verdict_changed = True

            try:
                hist = json.loads(ex.get("verdict_history_json") or "[]")
                if not isinstance(hist, list):
                    hist = []
            except (TypeError, ValueError):
                hist = []
            if verdict_changed:
                hist.append(
                    {
                        "verdict": eff_verdict,
                        "ts": now,
                        "attempt_id": ex.get("latest_attempt_id"),
                        "note": str(note or "")[:240],
                    }
                )
                hist = hist[-MAX_VERDICT_HISTORY:]

            try:
                compact = json.loads(ex.get("compact_explanation_json") or "{}")
                if not isinstance(compact, dict):
                    compact = {}
            except (TypeError, ValueError):
                compact = {}
            if isinstance(compact_explanation_patch, dict) and compact_explanation_patch:
                compact.update(compact_explanation_patch)
            compact["verdict"] = eff_verdict
            compact["updated_at"] = now
            if causal_override_status is not None:
                compact["causal_override_status"] = causal_override_status
            if override_source is not None:
                compact["override_source"] = override_source
            if lesson_id is not None:
                compact["lesson_id"] = lesson_id
            if note:
                compact["reflection_note"] = str(note)[:240]

            eff_data_used_json = (
                json.dumps(data_used, ensure_ascii=False)
                if data_used is not None
                else str(ex.get("data_used_json") or "[]")
            )
            eff_suff = (
                (1 if sufficient_evidence else 0)
                if sufficient_evidence is not None
                else int(ex.get("sufficient_evidence") if ex.get("sufficient_evidence") is not None else 1)
            )
            eff_conf = (
                max(0.0, min(1.0, float(confidence)))
                if confidence is not None
                else float(ex.get("confidence") if ex.get("confidence") is not None else 0.75)
            )
            eff_goal = (
                max(0.0, min(1.0, float(goal_alignment)))
                if goal_alignment is not None
                else float(ex.get("goal_alignment") if ex.get("goal_alignment") is not None else 0.8)
            )
            eff_side_json = (
                json.dumps(side_effects, ensure_ascii=False)
                if side_effects is not None
                else str(ex.get("side_effects_json") or "[]")
            )
            eff_diff = (
                (1 if should_decide_differently else 0)
                if should_decide_differently is not None
                else int(ex.get("should_decide_differently") or 0)
            )
            eff_causal = (
                str(causal_override_status)
                if causal_override_status is not None
                else str(ex.get("causal_override_status") or "none")
            )
            eff_ov_src = override_source if override_source is not None else ex.get("override_source")
            eff_lesson = lesson_id if lesson_id is not None else ex.get("lesson_id")
            eff_score = (
                max(0.0, min(1.0, float(score)))
                if score is not None
                else float(ex.get("score") if ex.get("score") is not None else 0.8)
            )

            await self._conn.execute(
                """
                UPDATE decision_evaluations
                SET data_used_json = ?,
                    sufficient_evidence = ?,
                    confidence = ?,
                    goal_alignment = ?,
                    side_effects_json = ?,
                    should_decide_differently = ?,
                    causal_override_status = ?,
                    override_source = ?,
                    lesson_id = ?,
                    verdict = ?,
                    verdict_history_json = ?,
                    compact_explanation_json = ?,
                    score = ?,
                    updated_at = ?
                WHERE evaluation_id = ?
                """,
                (
                    eff_data_used_json,
                    eff_suff,
                    eff_conf,
                    eff_goal,
                    eff_side_json,
                    eff_diff,
                    eff_causal,
                    eff_ov_src,
                    eff_lesson,
                    eff_verdict,
                    json.dumps(hist, ensure_ascii=False),
                    json.dumps(compact, ensure_ascii=False),
                    eff_score,
                    now,
                    evaluation_id,
                ),
            )
            await self._conn.commit()
            return {
                "updated": True,
                "verdict_changed": verdict_changed,
                "verdict": eff_verdict,
                "protected_terminal": False,
            }

    async def get_latest_evaluation_for_entity(
        self,
        entity_id: str,
        *,
        within_sec: float = 1800.0,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        if self._conn is None or not entity_id:
            return None
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - max(1.0, float(within_sec))
        async with self._conn.execute(
            """
            SELECT * FROM decision_evaluations
            WHERE entity_id = ? AND ts >= ?
            ORDER BY ts DESC, updated_at DESC
            LIMIT 1
            """,
            (entity_id, cutoff),
        ) as cur:
            row = await cur.fetchone()
        return self._decode_eval_row(dict(row)) if row is not None else None

    async def has_ai_context_id(self, ha_context_id: str) -> bool:
        cid = str(ha_context_id or "").strip()
        if self._conn is None or not cid:
            return False
        async with self._conn.execute(
            "SELECT 1 FROM execution_attempts WHERE ha_context_id = ? LIMIT 1",
            (cid,),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def get_reusable_lesson_by_key(self, lesson_key: str) -> dict[str, Any] | None:
        clean_key = str(lesson_key or "").strip()
        if self._conn is None or not clean_key:
            return None
        async with self._conn.execute(
            "SELECT * FROM reusable_lessons WHERE lesson_key = ?", (clean_key,)
        ) as cur:
            row = await cur.fetchone()
        return self._decode_lesson_row(dict(row)) if row is not None else None

    async def get_pending_approvals_by_trace(self, trace_id: str) -> list[dict[str, Any]]:
        if self._conn is None or not trace_id:
            return []
        try:
            async with self._conn.execute(
                "SELECT id, created_at, expires_at, status, command_origin, risk_tier, summary, "
                "reason, resolved_at, resolved_by, resolution_note, resolution_code, trace_id "
                "FROM pending_approvals WHERE trace_id = ? ORDER BY created_at ASC",
                (trace_id,),
            ) as cur:
                rows = await cur.fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    async def get_decision_evaluation(self, evaluation_id: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM decision_evaluations WHERE evaluation_id = ?", (evaluation_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._decode_eval_row(dict(row)) if row is not None else None

    async def get_evaluations_by_trace(self, trace_id: str) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM decision_evaluations WHERE trace_id = ? ORDER BY ts ASC, evaluation_id ASC",
            (trace_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._decode_eval_row(dict(r)) for r in rows]

    async def get_evaluation_by_action(self, action_id: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM decision_evaluations WHERE action_id = ? ORDER BY ts DESC LIMIT 1",
            (action_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._decode_eval_row(dict(row)) if row is not None else None

    async def list_decision_evaluations(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        trace_id: str | None = None,
        entity_id: str | None = None,
        verdict: str | None = None,
        decision_type: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if trace_id:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if verdict:
            clauses.append("verdict = ?")
            params.append(verdict)
        if decision_type:
            clauses.append("decision_type = ?")
            params.append(decision_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, limit), max(0, int(offset))])
        async with self._conn.execute(
            f"SELECT * FROM decision_evaluations {where_sql} ORDER BY ts DESC LIMIT ? OFFSET ?",
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        return [self._decode_eval_row(dict(r)) for r in rows]

    async def count_decision_evaluations(
        self,
        *,
        trace_id: str | None = None,
        entity_id: str | None = None,
        verdict: str | None = None,
        decision_type: str | None = None,
    ) -> int:
        if self._conn is None:
            return 0
        clauses: list[str] = []
        params: list[Any] = []
        if trace_id:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if verdict:
            clauses.append("verdict = ?")
            params.append(verdict)
        if decision_type:
            clauses.append("decision_type = ?")
            params.append(decision_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._conn.execute(
            f"SELECT COUNT(*) AS cnt FROM decision_evaluations {where_sql}", tuple(params)
        ) as cur:
            row = await cur.fetchone()
        return int(row["cnt"] or 0) if row is not None else 0

    @staticmethod
    def _decode_eval_row(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst, default in (
            ("data_used_json", "data_used", []),
            ("side_effects_json", "side_effects", []),
            ("verdict_history_json", "verdict_history", []),
            ("compact_explanation_json", "compact_explanation", {}),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        return row

    # ------------------------------------------------------------------
    # 3. execution_attempts — Write-Once-Start, Finalize-Once-Terminal
    # ------------------------------------------------------------------
    async def start_execution_attempt(
        self,
        *,
        evaluation_id: str,
        trace_id: str,
        action_id: str,
        service: str,
        attempt_kind: str = "direct_execute",
        entity_id: str | None = None,
        approval_id: str | None = None,
        payload_hash: str | None = None,
        before_state: str | None = None,
        policy_reason: str = "",
        attempt_id: str | None = None,
        started_at: float | None = None,
    ) -> dict[str, Any]:
        """Insert a brand-new `execution_attempts` row in state `started` with strict NULL semantics:
        `executed=NULL`, `verified=NULL`, `finished_at=NULL`. Never overwrites prior attempts."""
        if attempt_kind not in VALID_ATTEMPT_KINDS:
            raise ValueError(f"attempt_kind không hợp lệ: {attempt_kind!r}")
        att_id = str(attempt_id or f"att_{uuid.uuid4().hex[:10]}").strip()
        ts = float(started_at) if started_at is not None else time.time()

        async with self._write_lock:
            if self._conn is None:
                return {
                    "attempt_id": att_id,
                    "evaluation_id": evaluation_id,
                    "trace_id": trace_id,
                    "action_id": action_id,
                    "attempt_number": 1,
                    "attempt_status": "started",
                    "executed": None,
                    "verified": None,
                    "finished_at": None,
                }
            async with self._conn.execute(
                "SELECT COALESCE(MAX(attempt_number), 0) AS max_n FROM execution_attempts WHERE evaluation_id = ?",
                (evaluation_id,),
            ) as cur:
                row = await cur.fetchone()
                attempt_number = int(row["max_n"] or 0) + 1

            await self._conn.execute(
                """
                INSERT INTO execution_attempts (
                    attempt_id, evaluation_id, trace_id, action_id, approval_id,
                    entity_id, service, attempt_number, attempt_kind, payload_hash,
                    ha_context_id, before_state, after_state, allowed,
                    executed, verified, attempt_status, policy_reason, error,
                    started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, 1, NULL, NULL, 'started', ?, NULL, ?, NULL)
                """,
                (
                    att_id,
                    evaluation_id,
                    trace_id,
                    action_id,
                    approval_id,
                    entity_id,
                    service,
                    attempt_number,
                    attempt_kind,
                    payload_hash,
                    before_state,
                    policy_reason,
                    ts,
                ),
            )
            # Link latest_attempt_id & increment attempt_count on parent evaluation if present
            await self._conn.execute(
                """
                UPDATE decision_evaluations
                SET latest_attempt_id = ?,
                    attempt_count = attempt_count + 1,
                    updated_at = ?
                WHERE evaluation_id = ?
                """,
                (att_id, ts, evaluation_id),
            )
            await self._conn.commit()

        return {
            "attempt_id": att_id,
            "evaluation_id": evaluation_id,
            "trace_id": trace_id,
            "action_id": action_id,
            "approval_id": approval_id,
            "entity_id": entity_id,
            "service": service,
            "attempt_number": attempt_number,
            "attempt_kind": attempt_kind,
            "payload_hash": payload_hash,
            "before_state": before_state,
            "after_state": None,
            "allowed": 1,
            "executed": None,
            "verified": None,
            "attempt_status": "started",
            "policy_reason": policy_reason,
            "error": None,
            "started_at": ts,
            "finished_at": None,
        }

    async def finalize_execution_attempt(
        self,
        attempt_id: str,
        *,
        attempt_status: str,
        executed: bool | int | None,
        verified: bool | int | None,
        after_state: str | None = None,
        ha_context_id: str | None = None,
        policy_reason: str | None = None,
        error: str | None = None,
        finished_at: float | None = None,
    ) -> bool:
        """Finalize an execution attempt STRICTLY ONCE (`WHERE attempt_id=? AND attempt_status='started'`).
        Enforces V3.1.2 NULL semantics: `interrupted_unknown` MUST keep executed=NULL, verified=NULL."""
        if attempt_status not in VALID_ATTEMPT_TERMINAL_STATUSES:
            raise ValueError(f"attempt_status kết thúc không hợp lệ: {attempt_status!r}")

        if attempt_status == "interrupted_unknown":
            exec_val: int | None = None
            ver_val: int | None = None
        else:
            exec_val = _bool_or_none_to_int(executed)
            ver_val = _bool_or_none_to_int(verified)
            if attempt_status == "verified_ok" and (exec_val != 1 or ver_val != 1):
                raise ValueError("attempt_status='verified_ok' yêu cầu executed=1 và verified=1.")

        fin_ts = float(finished_at) if finished_at is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                """
                UPDATE execution_attempts
                SET attempt_status = ?,
                    executed = ?,
                    verified = ?,
                    after_state = COALESCE(?, after_state),
                    ha_context_id = COALESCE(?, ha_context_id),
                    policy_reason = COALESCE(?, policy_reason),
                    error = ?,
                    finished_at = ?
                WHERE attempt_id = ? AND attempt_status = 'started'
                """,
                (
                    attempt_status,
                    exec_val,
                    ver_val,
                    after_state,
                    ha_context_id,
                    policy_reason,
                    error,
                    fin_ts,
                    attempt_id,
                ),
            )
            updated = (cur.rowcount or 0) == 1
            await self._conn.commit()
            return updated

    async def get_execution_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM execution_attempts WHERE attempt_id = ?", (attempt_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def get_attempts_by_evaluation(self, evaluation_id: str) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM execution_attempts WHERE evaluation_id = ? ORDER BY attempt_number ASC",
            (evaluation_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_attempts_by_trace(self, trace_id: str) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM execution_attempts WHERE trace_id = ? ORDER BY started_at ASC, attempt_number ASC",
            (trace_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 4. Atomic & Idempotent Startup Recovery (V3.1.2 Phase 1.3)
    # ------------------------------------------------------------------
    async def recover_interrupted_executions(self, now_ts: float | None = None) -> dict[str, Any]:
        """Atomically recover ALL orphaned `execution_attempts` stuck in `started` inside ONE SQLite
        transaction (completely independent of `pending_approvals`).

        Guarantees:
        - Single SQLite transaction (`BEGIN IMMEDIATE` ... `COMMIT`, `ROLLBACK` on any error).
        - Transitions `started -> interrupted_unknown` with `executed=NULL, verified=NULL`.
        - Updates linked `decision_evaluations` ONLY when not already in a verified/protected terminal state.
        - 100% idempotent: repeated calls produce 0 changes, 0 new attempts, 0 HA calls.
        """
        now = float(now_ts) if now_ts is not None else time.time()
        note = (
            "Bị gián đoạn khi hệ thống khởi động lại lúc đang thực thi (started) — "
            "không xác định được HA đã nhận lệnh hay chưa; giữ executed=NULL, verified=NULL và không tự chạy lại."
        )
        recovered_attempts = 0
        updated_evaluations = 0
        skipped_terminal_evals = 0

        async with self._write_lock:
            if self._conn is None:
                return {
                    "recovered_attempts": 0,
                    "updated_evaluations": 0,
                    "skipped_terminal_evaluations": 0,
                }

            # Ensure clean transaction boundary for single-transaction atomicity
            if self._conn.in_transaction:
                await self._conn.commit()

            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                async with self._conn.execute(
                    "SELECT attempt_id, evaluation_id FROM execution_attempts WHERE attempt_status = 'started' ORDER BY started_at ASC"
                ) as cur:
                    orphans = [dict(r) for r in await cur.fetchall()]

                for orph in orphans:
                    att_id = str(orph["attempt_id"])
                    eval_id = str(orph["evaluation_id"])

                    u_att = await self._conn.execute(
                        """
                        UPDATE execution_attempts
                        SET attempt_status = 'interrupted_unknown',
                            executed = NULL,
                            verified = NULL,
                            error = COALESCE(error, ?),
                            finished_at = ?
                        WHERE attempt_id = ? AND attempt_status = 'started'
                        """,
                        (note, now, att_id),
                    )
                    if (u_att.rowcount or 0) != 1:
                        continue
                    recovered_attempts += 1

                    # Update linked decision_evaluations ONLY if not already a verified/protected terminal state!
                    async with self._conn.execute(
                        "SELECT verdict, verified, verdict_history_json, compact_explanation_json "
                        "FROM decision_evaluations WHERE evaluation_id = ?",
                        (eval_id,),
                    ) as ecur:
                        erow = await ecur.fetchone()
                    if erow is None:
                        continue

                    cur_verdict = str(erow["verdict"] or "").strip()
                    cur_verified = erow["verified"]
                    if cur_verdict in _PROTECTED_TERMINAL_VERDICTS or cur_verified == 1:
                        skipped_terminal_evals += 1
                        continue
                    if cur_verdict == "interrupted_unknown":
                        continue

                    try:
                        hist = json.loads(erow["verdict_history_json"] or "[]")
                        if not isinstance(hist, list):
                            hist = []
                    except (TypeError, ValueError):
                        hist = []
                    hist.append(
                        {
                            "verdict": "interrupted_unknown",
                            "ts": now,
                            "attempt_id": att_id,
                            "note": "Phục hồi sau gián đoạn (started -> interrupted_unknown, không tự chạy lại)",
                        }
                    )
                    hist = hist[-MAX_VERDICT_HISTORY:]

                    try:
                        compact = json.loads(erow["compact_explanation_json"] or "{}")
                        if not isinstance(compact, dict):
                            compact = {}
                    except (TypeError, ValueError):
                        compact = {}
                    compact["verdict"] = "interrupted_unknown"
                    compact["updated_at"] = now
                    compact["latest_attempt_id"] = att_id

                    u_ev = await self._conn.execute(
                        """
                        UPDATE decision_evaluations
                        SET verdict = 'interrupted_unknown',
                            action_success = NULL,
                            verified = NULL,
                            latest_attempt_id = ?,
                            verdict_history_json = ?,
                            compact_explanation_json = ?,
                            updated_at = ?
                        WHERE evaluation_id = ?
                        """,
                        (
                            att_id,
                            json.dumps(hist, ensure_ascii=False),
                            json.dumps(compact, ensure_ascii=False),
                            now,
                            eval_id,
                        ),
                    )
                    if (u_ev.rowcount or 0) == 1:
                        updated_evaluations += 1

                await self._conn.commit()
            except Exception:
                await self._conn.rollback()
                raise

        if recovered_attempts > 0:
            logger.warning(
                "Recovered %d interrupted execution_attempt(s) -> 'interrupted_unknown' "
                "(updated_evaluations=%d, preserved_terminal=%d, 0 auto-retries).",
                recovered_attempts,
                updated_evaluations,
                skipped_terminal_evals,
            )

        return {
            "recovered_attempts": recovered_attempts,
            "updated_evaluations": updated_evaluations,
            "skipped_terminal_evaluations": skipped_terminal_evals,
        }

    # ------------------------------------------------------------------
    # 5. reusable_lessons — Bounded Metadata, Stale Review & 5-Step Cap 200
    # ------------------------------------------------------------------
    async def upsert_reusable_lesson(
        self,
        *,
        lesson_key: str,
        domain: str,
        decision_type: str,
        context_signature: str,
        lesson_text: str,
        entity_id: str | None = None,
        status: str = "candidate",
        confidence: float = 0.55,
        evidence_item: dict[str, Any] | None = None,
        logical_day: str | None = None,
        now_ts: float | None = None,
        max_active_lessons: int = MAX_ACTIVE_LESSONS,
        confirmation_source: str | None = None,
        confirmed_by: str | None = None,
        manual_confirmed_at: float | None = None,
        confirmation_reason: str | None = None,
        evidence_threshold_met: bool | int | None = None,
    ) -> dict[str, Any]:
        """Insert or merge a reusable lesson strictly enforcing the V3.1.2 5-step capacity rule
        AND Phase 1.6 hardening provenance protection.

        Provenance preservation rules on merge:
        - NEVER overwrites `confirmed_by`, `manual_confirmed_at`, or `confirmation_reason` of a
          manually confirmed lesson when new causal evidence arrives.
        - Upgrades `manual_owner_api` -> `manual_owner_and_causal_evidence` ONLY when the causal
          threshold (`evidence_threshold_met=True`) is genuinely met.
        - NEVER fabricates confirmation provenance for legacy confirmed rows (`confirmation_source=NULL`).
        """
        clean_key = str(lesson_key or "").strip()
        if not clean_key:
            raise ValueError("lesson_key không được để trống")
        if status not in VALID_LESSON_STATUSES:
            raise ValueError(f"lesson status không hợp lệ: {status!r}")
        if confirmation_source is not None and confirmation_source not in VALID_CONFIRMATION_SOURCES:
            raise ValueError(f"confirmation_source không hợp lệ: {confirmation_source!r}")

        now = float(now_ts) if now_ts is not None else time.time()
        day_str = logical_day or datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        eff_conf = max(0.0, min(1.0, float(confidence)))
        in_thresh = _bool_or_none_to_int(evidence_threshold_met)

        async with self._write_lock:
            if self._conn is None:
                return {"ok": False, "created": False, "merged": False, "error": "SQLite chưa sẵn sàng"}

            # Step 1: Merge if lesson_key already exists
            async with self._conn.execute(
                "SELECT * FROM reusable_lessons WHERE lesson_key = ?", (clean_key,)
            ) as cur:
                existing = await cur.fetchone()

            if existing is not None:
                ex = dict(existing)
                ev_count = int(ex.get("evidence_count") or 0) + 1
                try:
                    days_list = json.loads(ex.get("distinct_days_json") or "[]")
                    if not isinstance(days_list, list):
                        days_list = []
                except (TypeError, ValueError):
                    days_list = []
                total_days = int(ex.get("total_distinct_days") or len(days_list))
                if day_str not in days_list:
                    days_list.append(day_str)
                    days_list = sorted(set(str(d) for d in days_list))[-MAX_LESSON_DISTINCT_DAYS:]
                    total_days += 1

                try:
                    digest = json.loads(ex.get("evidence_digest_json") or "[]")
                    if not isinstance(digest, list):
                        digest = []
                except (TypeError, ValueError):
                    digest = []
                try:
                    rollup = json.loads(ex.get("historical_rollup_json") or "{}")
                    if not isinstance(rollup, dict):
                        rollup = {}
                except (TypeError, ValueError):
                    rollup = {}

                if evidence_item is not None:
                    digest.append(dict(evidence_item))
                    if len(digest) > MAX_LESSON_EVIDENCE_DIGEST:
                        overflow = len(digest) - MAX_LESSON_EVIDENCE_DIGEST
                        oldest_ev = digest[0]
                        rollup["older_count"] = int(rollup.get("older_count") or 0) + overflow
                        rollup.setdefault("first_seen_ts", oldest_ev.get("ts") or ex.get("created_at") or now)
                        rollup["last_rollup_ts"] = now
                        digest = digest[-MAX_LESSON_EVIDENCE_DIGEST:]

                # Preserve 'confirmed' if already confirmed; allow candidate -> confirmed promotion
                cur_status = str(ex.get("status") or "candidate")
                new_status = "confirmed" if (cur_status == "confirmed" or status == "confirmed") else status
                new_expires = None if new_status == "confirmed" else (now + CANDIDATE_LESSON_EXPIRY_DAYS * 86400.0)
                new_conf = max(float(ex.get("confidence") or 0.5), eff_conf)

                # Phase 1.6 Hardening: Two-way confirmation provenance preservation
                ex_src = ex.get("confirmation_source")
                ex_by = ex.get("confirmed_by")
                ex_man_at = ex.get("manual_confirmed_at")
                ex_reason = ex.get("confirmation_reason")
                ex_thresh = ex.get("evidence_threshold_met")

                had_manual = (
                    ex_src in (CONFIRMATION_SOURCE_MANUAL, CONFIRMATION_SOURCE_BOTH)
                    or ex_man_at is not None
                )
                causal_met_now = (in_thresh == 1) or (confirmation_source == CONFIRMATION_SOURCE_CAUSAL)

                if ex_thresh == 1 or causal_met_now:
                    new_thresh: int | None = 1
                elif in_thresh is not None:
                    new_thresh = in_thresh
                else:
                    new_thresh = ex_thresh

                if had_manual:
                    # Direction A: Manual first -> upgrade to BOTH ONLY when causal threshold truly met!
                    new_src = CONFIRMATION_SOURCE_BOTH if new_thresh == 1 else CONFIRMATION_SOURCE_MANUAL
                    # STRICTLY preserve manual confirmation audit fields!
                    new_by = ex_by
                    new_man_at = ex_man_at
                    new_reason = ex_reason
                elif causal_met_now and new_status == "confirmed":
                    new_src = CONFIRMATION_SOURCE_CAUSAL
                    new_by = ex_by or confirmed_by
                    new_man_at = ex_man_at
                    new_reason = ex_reason or confirmation_reason
                else:
                    # Preserve legacy NULL provenance (NEVER fabricate causal_evidence!)
                    new_src = ex_src if ex_src is not None else confirmation_source
                    new_by = ex_by if ex_by is not None else confirmed_by
                    new_man_at = ex_man_at if ex_man_at is not None else manual_confirmed_at
                    new_reason = ex_reason if ex_reason is not None else confirmation_reason

                await self._conn.execute(
                    """
                    UPDATE reusable_lessons
                    SET lesson_text = ?,
                        status = ?,
                        confidence = ?,
                        evidence_count = ?,
                        total_distinct_days = ?,
                        distinct_days_json = ?,
                        evidence_digest_json = ?,
                        historical_rollup_json = ?,
                        last_confirmed_at = ?,
                        updated_at = ?,
                        expires_at = ?,
                        confirmation_source = ?,
                        confirmed_by = ?,
                        manual_confirmed_at = ?,
                        confirmation_reason = ?,
                        evidence_threshold_met = ?
                    WHERE lesson_id = ?
                    """,
                    (
                        lesson_text,
                        new_status,
                        new_conf,
                        ev_count,
                        total_days,
                        json.dumps(days_list, ensure_ascii=False),
                        json.dumps(digest, ensure_ascii=False),
                        json.dumps(rollup, ensure_ascii=False),
                        now,
                        now,
                        new_expires,
                        new_src,
                        new_by,
                        new_man_at,
                        new_reason,
                        new_thresh,
                        ex["lesson_id"],
                    ),
                )
                await self._conn.commit()
                return {
                    "ok": True,
                    "created": False,
                    "merged": True,
                    "lesson_id": ex["lesson_id"],
                    "status": new_status,
                    "confirmation_source": new_src,
                    "evidence_threshold_met": new_thresh,
                    "capacity_warning": False,
                }

            # Check active capacity (candidate + confirmed + stale_review)
            async def _count_active() -> int:
                assert self._conn is not None
                async with self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM reusable_lessons WHERE status IN ('candidate', 'confirmed', 'stale_review')"
                ) as c:
                    return int((await c.fetchone())["cnt"] or 0)

            active_cnt = await _count_active()
            if active_cnt >= max_active_lessons:
                # Step 2: Purge expired candidates (>45d) & expired deactivated/superseded (>30d)
                cand_cutoff = now - (CANDIDATE_LESSON_EXPIRY_DAYS * 86400.0)
                inact_cutoff = now - (INACTIVE_LESSON_PURGE_DAYS * 86400.0)
                await self._conn.execute(
                    """
                    DELETE FROM reusable_lessons
                    WHERE (status = 'candidate' AND ((expires_at IS NOT NULL AND expires_at < ?) OR updated_at < ?))
                       OR (status IN ('deactivated', 'superseded') AND updated_at < ?)
                    """,
                    (now, cand_cutoff, inact_cutoff),
                )
                active_cnt = await _count_active()

            if active_cnt >= max_active_lessons:
                # Step 3: Archive oldest / lowest-confidence stale_review lessons
                need = (active_cnt - max_active_lessons) + 1
                async with self._conn.execute(
                    """
                    SELECT lesson_id FROM reusable_lessons
                    WHERE status = 'stale_review'
                    ORDER BY confidence ASC, last_confirmed_at ASC
                    LIMIT ?
                    """,
                    (need,),
                ) as scur:
                    stale_ids = [r["lesson_id"] for r in await scur.fetchall()]
                for sid in stale_ids:
                    await self._conn.execute(
                        "UPDATE reusable_lessons SET status = 'archived', updated_at = ? WHERE lesson_id = ?",
                        (now, sid),
                    )
                active_cnt = await _count_active()

            if active_cnt >= max_active_lessons:
                # Step 4: NEVER sacrifice confirmed lessons! Commit any Step 2/3 cleanup and reject new candidate.
                await self._conn.commit()
                logger.warning(
                    "reusable_lessons capacity ceiling reached (%d/%d active, preserving 100%% confirmed); "
                    "rejected new lesson '%s'.",
                    active_cnt,
                    max_active_lessons,
                    clean_key,
                )
                return {
                    "ok": False,
                    "created": False,
                    "merged": False,
                    "rejected_capacity": True,
                    "capacity_warning": True,
                    "active_count": active_cnt,
                    "max_active_lessons": max_active_lessons,
                    "reason": (
                        f"Kho bài học đã đạt trần {active_cnt}/{max_active_lessons} (bảo toàn 100% bài học confirmed) — "
                        "từ chối tạo bài học mới; cần chủ nhà xác nhận dọn hoặc thay thế bài học cũ."
                    ),
                }

            # Insert new lesson
            lesson_id = f"lsn_{uuid.uuid4().hex[:10]}"
            digest_init = [dict(evidence_item)] if evidence_item is not None else []
            expires_at = None if status == "confirmed" else (now + CANDIDATE_LESSON_EXPIRY_DAYS * 86400.0)
            await self._conn.execute(
                """
                INSERT INTO reusable_lessons (
                    lesson_id, lesson_key, domain, entity_id, decision_type, context_signature,
                    lesson_text, status, confidence, evidence_count, contradiction_count,
                    total_distinct_days, distinct_days_json, evidence_digest_json, historical_rollup_json,
                    created_at, last_confirmed_at, last_used_at, updated_at, expires_at,
                    deactivated_reason, superseded_by,
                    confirmation_source, confirmed_by, manual_confirmed_at, confirmation_reason, evidence_threshold_met
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 1, ?, ?, '{}', ?, ?, NULL, ?, ?, NULL, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    lesson_id,
                    clean_key,
                    str(domain or "general"),
                    entity_id,
                    str(decision_type or "general"),
                    str(context_signature or "default"),
                    lesson_text,
                    status,
                    eff_conf,
                    json.dumps([day_str], ensure_ascii=False),
                    json.dumps(digest_init, ensure_ascii=False),
                    now,
                    now,
                    now,
                    expires_at,
                    confirmation_source,
                    confirmed_by,
                    manual_confirmed_at,
                    confirmation_reason,
                    in_thresh,
                ),
            )
            await self._conn.commit()
            return {
                "ok": True,
                "created": True,
                "merged": False,
                "lesson_id": lesson_id,
                "status": status,
                "confirmation_source": confirmation_source,
                "evidence_threshold_met": in_thresh,
                "capacity_warning": False,
            }

    async def get_reusable_lesson(self, lesson_id: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM reusable_lessons WHERE lesson_id = ?", (lesson_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._decode_lesson_row(dict(row)) if row is not None else None

    async def get_usable_lessons(
        self,
        *,
        domain: str | None = None,
        entity_id: str | None = None,
        include_candidates: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return ONLY lessons authorized for automatic guidance (`confirmed` only by default).
        STRICTLY excludes `stale_review`, `deactivated`, `superseded`, and `archived`."""
        if self._conn is None:
            return []
        allowed_statuses = ("confirmed", "candidate") if include_candidates else ("confirmed",)
        placeholders = ",".join("?" for _ in allowed_statuses)
        clauses = [f"status IN ({placeholders})"]
        params: list[Any] = list(allowed_statuses)
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        if entity_id:
            clauses.append("(entity_id = ? OR entity_id IS NULL)")
            params.append(entity_id)
        params.append(max(1, limit))
        async with self._conn.execute(
            f"SELECT * FROM reusable_lessons WHERE {' AND '.join(clauses)} ORDER BY confidence DESC, last_confirmed_at DESC LIMIT ?",
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        return [self._decode_lesson_row(dict(r)) for r in rows]

    async def confirm_reusable_lesson(
        self,
        lesson_id: str,
        *,
        confirmed_by: str | None = None,
        reason: str | None = None,
        now_ts: float | None = None,
    ) -> bool:
        """Manually confirm a `candidate`, `stale_review`, or already-`confirmed` lesson by the homeowner.

        Two-way provenance guarantees:
        - Direction B (Causal first -> Manual later): if `confirmation_source` is already
          `causal_evidence` / `manual_owner_and_causal_evidence` OR `evidence_threshold_met == 1`,
          immediately sets `confirmation_source = 'manual_owner_and_causal_evidence'` & keeps `evidence_threshold_met = 1`.
        - Manual before threshold (or legacy NULL): sets `confirmation_source = 'manual_owner_api'`;
          keeps `evidence_threshold_met` as `0` (or preserves legacy `NULL` if previously `NULL` on confirmed? No:
          if candidate before threshold -> `0`; if legacy confirmed with `NULL` -> preserves `NULL` so we never
          fabricate threshold state, while recording manual confirmation provenance!).
        - Always stamps `confirmed_by`, `manual_confirmed_at`, and `confirmation_reason`.
        - Rejects `deactivated`, `superseded`, and `archived` lessons.
        """
        now = float(now_ts) if now_ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return False
            async with self._conn.execute(
                "SELECT * FROM reusable_lessons WHERE lesson_id = ?", (lesson_id,)
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return False
            ex = dict(row)
            cur_status = str(ex.get("status") or "")
            if cur_status not in ("candidate", "stale_review", "confirmed"):
                return False

            ex_src = ex.get("confirmation_source")
            ex_thresh = ex.get("evidence_threshold_met")
            already_causal = (
                ex_src in (CONFIRMATION_SOURCE_CAUSAL, CONFIRMATION_SOURCE_BOTH)
                or ex_thresh == 1
            )
            if already_causal:
                new_src = CONFIRMATION_SOURCE_BOTH
                new_thresh: int | None = 1
            else:
                new_src = CONFIRMATION_SOURCE_MANUAL
                new_thresh = ex_thresh if ex_thresh is not None else (0 if cur_status != "confirmed" else None)

            eff_by = str(confirmed_by or "").strip() or str(ex.get("confirmed_by") or "owner")
            clean_reason = str(reason).strip() if reason is not None else ""
            eff_reason = clean_reason or str(ex.get("confirmation_reason") or "Chủ nhà xác nhận thủ công qua API")

            cur_u = await self._conn.execute(
                """
                UPDATE reusable_lessons
                SET status = 'confirmed',
                    contradiction_count = 0,
                    last_confirmed_at = ?,
                    updated_at = ?,
                    expires_at = NULL,
                    deactivated_reason = NULL,
                    confirmation_source = ?,
                    confirmed_by = ?,
                    manual_confirmed_at = ?,
                    confirmation_reason = ?,
                    evidence_threshold_met = ?
                WHERE lesson_id = ? AND status IN ('candidate', 'stale_review', 'confirmed')
                """,
                (
                    now,
                    now,
                    new_src,
                    eff_by,
                    now,
                    eff_reason,
                    new_thresh,
                    lesson_id,
                ),
            )
            await self._conn.commit()
            return (cur_u.rowcount or 0) == 1

    async def deactivate_reusable_lesson(
        self,
        lesson_id: str,
        *,
        reason: str = "",
        now_ts: float | None = None,
    ) -> bool:
        now = float(now_ts) if now_ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                """
                UPDATE reusable_lessons
                SET status = 'deactivated',
                    deactivated_reason = ?,
                    updated_at = ?
                WHERE lesson_id = ?
                """,
                (reason.strip() or "Vô hiệu hóa bởi chủ nhà", now, lesson_id),
            )
            await self._conn.commit()
            return (cur.rowcount or 0) == 1

    async def touch_lesson_used(self, lesson_id: str, *, now_ts: float | None = None) -> bool:
        now = float(now_ts) if now_ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                "UPDATE reusable_lessons SET last_used_at = ?, updated_at = ? WHERE lesson_id = ?",
                (now, now, lesson_id),
            )
            await self._conn.commit()
            return (cur.rowcount or 0) == 1

    async def record_lesson_contradiction(
        self,
        lesson_key: str,
        *,
        evidence_item: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Record counter-evidence; transition `confirmed -> stale_review` ONLY when `contradiction_count >= 2`."""
        now = float(now_ts) if now_ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return None
            async with self._conn.execute(
                "SELECT * FROM reusable_lessons WHERE lesson_key = ?", (lesson_key,)
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            ex = dict(row)
            new_contra = int(ex.get("contradiction_count") or 0) + 1
            cur_status = str(ex.get("status") or "candidate")
            new_status = "stale_review" if (cur_status == "confirmed" and new_contra >= 2) else cur_status

            try:
                digest = json.loads(ex.get("evidence_digest_json") or "[]")
                if not isinstance(digest, list):
                    digest = []
            except (TypeError, ValueError):
                digest = []
            if evidence_item is not None:
                digest.append({**dict(evidence_item), "contradiction": True})
                digest = digest[-MAX_LESSON_EVIDENCE_DIGEST:]

            await self._conn.execute(
                """
                UPDATE reusable_lessons
                SET contradiction_count = ?,
                    status = ?,
                    evidence_digest_json = ?,
                    updated_at = ?
                WHERE lesson_id = ?
                """,
                (new_contra, new_status, json.dumps(digest, ensure_ascii=False), now, ex["lesson_id"]),
            )
            await self._conn.commit()
            return {"lesson_id": ex["lesson_id"], "status": new_status, "contradiction_count": new_contra}

    async def mark_stale_lessons(
        self,
        *,
        now_ts: float | None = None,
        stale_days: int = STALE_LESSON_AGE_DAYS,
    ) -> int:
        """Transition unrefreshed `confirmed` lessons older than `stale_days` into `stale_review` (never deleted)."""
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - (max(1, stale_days) * 86400.0)
        async with self._write_lock:
            if self._conn is None:
                return 0
            cur = await self._conn.execute(
                """
                UPDATE reusable_lessons
                SET status = 'stale_review', updated_at = ?
                WHERE status = 'confirmed'
                  AND COALESCE(last_used_at, last_confirmed_at) < ?
                  AND last_confirmed_at < ?
                """,
                (now, cutoff, cutoff),
            )
            cnt = max(0, cur.rowcount or 0)
            if cnt > 0:
                await self._conn.commit()
            return cnt

    async def list_reusable_lessons(
        self,
        *,
        status: str | None = None,
        confirmation_source: str | None = None,
        domain: str | None = None,
        entity_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Paginated reusable lessons listing distinguishing status & confirmation_source."""
        if self._conn is None:
            return [], 0
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if confirmation_source is not None:
            cs_clean = confirmation_source.strip().lower()
            if cs_clean in ("null", "unknown", "none"):
                clauses.append("confirmation_source IS NULL")
            else:
                clauses.append("confirmation_source = ?")
                params.append(cs_clean)
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._conn.execute(
            f"SELECT COUNT(*) AS cnt FROM reusable_lessons {where_sql}", tuple(params)
        ) as ccur:
            total = int((await ccur.fetchone())["cnt"] or 0)
        q_params = [*params, max(1, limit), max(0, int(offset))]
        async with self._conn.execute(
            f"SELECT * FROM reusable_lessons {where_sql} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            tuple(q_params),
        ) as cur:
            rows = await cur.fetchall()
        return [self._decode_lesson_row(dict(r)) for r in rows], total

    async def get_lesson_status_counts(self) -> dict[str, int]:
        counts = {s: 0 for s in ("candidate", "confirmed", "stale_review", "deactivated", "superseded", "archived")}
        if self._conn is None:
            return counts
        async with self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM reusable_lessons GROUP BY status"
        ) as cur:
            for r in await cur.fetchall():
                st = str(r["status"] or "")
                if st in counts:
                    counts[st] = int(r["cnt"] or 0)
        return counts

    async def get_lesson_confirmation_source_counts(self) -> dict[str, int]:
        counts = {
            CONFIRMATION_SOURCE_CAUSAL: 0,
            CONFIRMATION_SOURCE_MANUAL: 0,
            CONFIRMATION_SOURCE_BOTH: 0,
            "unknown": 0,
        }
        if self._conn is None:
            return counts
        async with self._conn.execute(
            "SELECT confirmation_source, COUNT(*) AS cnt FROM reusable_lessons GROUP BY confirmation_source"
        ) as cur:
            for r in await cur.fetchall():
                cs = r["confirmation_source"]
                key = str(cs) if cs in counts else "unknown"
                counts[key] += int(r["cnt"] or 0)
        return counts

    async def export_reusable_lessons(self, *, status: str | None = None) -> list[dict[str, Any]]:
        """Export reusable lessons in clean, token-free structured JSON format."""
        if self._conn is None:
            return []
        if status:
            sql = "SELECT * FROM reusable_lessons WHERE status = ? ORDER BY updated_at DESC"
            params: tuple[Any, ...] = (status,)
        else:
            sql = "SELECT * FROM reusable_lessons ORDER BY updated_at DESC"
            params = ()
        async with self._conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._decode_lesson_row(dict(r)) for r in rows]

    @staticmethod
    def _decode_lesson_row(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst, default in (
            ("distinct_days_json", "distinct_days", []),
            ("evidence_digest_json", "evidence_digest", []),
            ("historical_rollup_json", "historical_rollup", {}),
        ):
            try:
                row[dst] = json.loads(row.get(src) or "") if row.get(src) else default
            except (TypeError, ValueError):
                row[dst] = default
        return row

    # ------------------------------------------------------------------
    # 6. Time-First Retention (14d / 90d), Soft Warnings & Audit Events
    # ------------------------------------------------------------------
    async def enforce_cognitive_retention(
        self,
        *,
        now_ts: float | None = None,
        trace_days: int = COGNITIVE_TRACES_RETENTION_DAYS,
        eval_days: int = DECISION_EVALUATIONS_RETENTION_DAYS,
        attempt_days: int = EXECUTION_ATTEMPTS_RETENTION_DAYS,
        trace_soft_warn: int = COGNITIVE_TRACES_SOFT_WARN_ROWS,
        eval_soft_warn: int = DECISION_EVALUATIONS_SOFT_WARN_ROWS,
        attempt_soft_warn: int = EXECUTION_ATTEMPTS_SOFT_WARN_ROWS,
        emergency_db_cap_bytes: int = EMERGENCY_DB_CAP_BYTES,
        emergency_prune_fraction: float = 0.2,
    ) -> dict[str, Any]:
        """Enforce V3.1.2 time-first retention policy:
        - `cognitive_traces`: 14 days (soft warning at 3,000 rows — NEVER silently deletes unexpired rows).
        - `decision_evaluations`: 90 days (soft warning at 5,000 rows — NEVER silently deletes unexpired rows).
        - `execution_attempts`: 90 days (soft warning at 8,000 rows — NEVER deletes active `started` rows).
        - `reusable_lessons`: NEVER deletes `confirmed`; purges expired `candidate` (>45d) & inactive (>30d).
        - Emergency disk cap (>100 MB): logs every early deletion honestly into `storage_retention_events`.
        """
        now = float(now_ts) if now_ts is not None else time.time()
        deleted_by_table: dict[str, int] = {
            "cognitive_traces": 0,
            "decision_evaluations": 0,
            "execution_attempts": 0,
            "reusable_lessons": 0,
        }
        soft_warnings: list[dict[str, Any]] = []
        emergency_triggered = False

        async with self._write_lock:
            if self._conn is None:
                return {
                    "deleted": deleted_by_table,
                    "soft_warnings": soft_warnings,
                    "emergency_triggered": False,
                }

            async def _record_event(tbl: str, del_cnt: int, reason: str, ts_col: str) -> None:
                assert self._conn is not None
                if del_cnt <= 0:
                    return
                async with self._conn.execute(f"SELECT MIN({ts_col}) AS oldest FROM {tbl}") as mcur:
                    mrow = await mcur.fetchone()
                    oldest = mrow["oldest"] if mrow is not None else None
                await self._conn.execute(
                    """
                    INSERT INTO storage_retention_events (ts, table_name, deleted_count, reason, oldest_remaining_ts)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (now, tbl, int(del_cnt), reason, oldest),
                )

            # 1. Scheduled time-based TTL pruning ONLY
            for tbl, ts_col, keep_d, extra_where in (
                ("cognitive_traces", "ts", max(1, trace_days), ""),
                ("decision_evaluations", "ts", max(1, eval_days), ""),
                ("execution_attempts", "started_at", max(1, attempt_days), "AND attempt_status != 'started'"),
            ):
                cutoff = now - (keep_d * 86400.0)
                cur = await self._conn.execute(
                    f"DELETE FROM {tbl} WHERE {ts_col} < ? {extra_where}",
                    (cutoff,),
                )
                d_cnt = max(0, cur.rowcount or 0)
                deleted_by_table[tbl] += d_cnt
                await _record_event(tbl, d_cnt, "scheduled_ttl", ts_col)

            # Prune ONLY expired candidate (>45d) and deactivated/superseded (>30d) lessons — NEVER confirmed!
            cand_cutoff = now - (CANDIDATE_LESSON_EXPIRY_DAYS * 86400.0)
            inact_cutoff = now - (INACTIVE_LESSON_PURGE_DAYS * 86400.0)
            cur_lsn = await self._conn.execute(
                """
                DELETE FROM reusable_lessons
                WHERE (status = 'candidate' AND ((expires_at IS NOT NULL AND expires_at < ?) OR updated_at < ?))
                   OR (status IN ('deactivated', 'superseded') AND updated_at < ?)
                """,
                (now, cand_cutoff, inact_cutoff),
            )
            lsn_del = max(0, cur_lsn.rowcount or 0)
            deleted_by_table["reusable_lessons"] += lsn_del
            await _record_event("reusable_lessons", lsn_del, "scheduled_ttl", "created_at")

            # 2. Soft row-count warnings (NEVER silently prune unexpired rows!)
            row_counts: dict[str, int] = {}
            for tbl, threshold in (
                ("cognitive_traces", trace_soft_warn),
                ("decision_evaluations", eval_soft_warn),
                ("execution_attempts", attempt_soft_warn),
            ):
                async with self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}") as ccur:
                    cnt = int((await ccur.fetchone())["cnt"] or 0)
                row_counts[tbl] = cnt
                if cnt > threshold:
                    soft_warnings.append(
                        {"table": tbl, "row_count": cnt, "soft_threshold": threshold}
                    )
                    logger.warning(
                        "Soft storage warning: %s has %d rows (> soft threshold %d); preserving unexpired data per retention policy.",
                        tbl,
                        cnt,
                        threshold,
                    )

            # 3. Emergency disk cap (>100 MB) — early pruning logged explicitly into storage_retention_events
            db_p = Path(self._db_path)
            db_size = db_p.stat().st_size if db_p.exists() else 0
            if emergency_db_cap_bytes > 0 and db_size > emergency_db_cap_bytes:
                emergency_triggered = True
                frac = max(0.05, min(0.5, float(emergency_prune_fraction)))
                for tbl, pk_col, ts_col, extra_where in (
                    ("cognitive_traces", "trace_id", "ts", ""),
                    ("execution_attempts", "attempt_id", "started_at", "WHERE attempt_status != 'started'"),
                    ("decision_evaluations", "evaluation_id", "ts", ""),
                ):
                    cnt = row_counts.get(tbl, 0)
                    to_del = max(1, int(cnt * frac)) if cnt > 0 else 0
                    if to_del <= 0:
                        continue
                    cur_em = await self._conn.execute(
                        f"DELETE FROM {tbl} WHERE {pk_col} IN ("
                        f"SELECT {pk_col} FROM {tbl} {extra_where} ORDER BY {ts_col} ASC LIMIT ?"
                        f")",
                        (to_del,),
                    )
                    em_del = max(0, cur_em.rowcount or 0)
                    deleted_by_table[tbl] += em_del
                    await _record_event(tbl, em_del, "emergency_disk_cap", ts_col)

            await self._conn.commit()

        return {
            "deleted": deleted_by_table,
            "row_counts": row_counts,
            "soft_warnings": soft_warnings,
            "emergency_triggered": emergency_triggered,
        }

    async def get_retention_events(
        self,
        *,
        table_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        if table_name:
            sql = "SELECT * FROM storage_retention_events WHERE table_name = ? ORDER BY ts DESC, id DESC LIMIT ?"
            params: tuple[Any, ...] = (table_name, max(1, limit))
        else:
            sql = "SELECT * FROM storage_retention_events ORDER BY ts DESC, id DESC LIMIT ?"
            params = (max(1, limit),)
        async with self._conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
