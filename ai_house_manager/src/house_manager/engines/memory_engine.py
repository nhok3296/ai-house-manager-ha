"""Memory Engine: 5-layer SQLite + FTS5 (with fallback) operational & long-term memory."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

import aiosqlite

from house_manager.engines.cognitive_storage import CognitiveStorageMixin
from house_manager.engines.sqlite_conn import (
    configure_database_wal_mode,
    open_governed_sqlite_connection,
    run_tx_retry,
)
from house_manager.engines.stage2_schema import (
    apply_stage2_schema_and_migrations,
    gc_fts5_orphans as _gc_fts5_orphans_in_tx,
)

logger = logging.getLogger(__name__)

_FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


class MemoryEngine(CognitiveStorageMixin):
    """5-layer persistent memory using SQLite + FTS5 (graceful LIKE fallback if FTS5 unavailable):
    1. Short-term memory (in-memory TTL ring buffer)
    2. Conversation memory (`chat_messages`)
    3. Episodic memory (`episodic_memories`, `decisions`, `action_results`, `anomalies`)
    4. Semantic memory (`semantic_memories` — deduplicated facts/preferences with expiry)
    5. Procedural memory (`procedural_memories` — multi-day validated playbooks)
    Plus persistent `rollback_snapshots` surviving Add-on restarts.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._fts5_enabled: bool = False
        self._short_term: deque[dict[str, Any]] = deque(maxlen=80)

    @property
    def fts5_enabled(self) -> bool:
        return self._fts5_enabled

    async def initialize(self) -> None:
        self._conn = await open_governed_sqlite_connection(self._db_path)
        await configure_database_wal_mode(self._conn)
        await self._create_tables()

    async def close(self) -> None:
        async with self._write_lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    async def _create_tables(self) -> None:
        assert self._conn is not None
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS house_profile (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                entity_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                old_state TEXT,
                new_state TEXT,
                severity TEXT NOT NULL,
                category TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                manager TEXT NOT NULL,
                summary TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                no_action_needed INTEGER NOT NULL,
                plan_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS action_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                manager TEXT,
                entity_id TEXT,
                service TEXT NOT NULL,
                allowed INTEGER NOT NULL,
                executed INTEGER NOT NULL,
                verified INTEGER NOT NULL,
                policy_reason TEXT NOT NULL,
                before_state TEXT,
                after_state TEXT,
                error TEXT,
                data_json TEXT,
                reason TEXT,
                ai_provider TEXT,
                ai_model TEXT,
                ai_used_fallback INTEGER
            );
            CREATE TABLE IF NOT EXISTS user_overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                entity_id TEXT NOT NULL,
                ai_state TEXT,
                user_state TEXT,
                note TEXT,
                source TEXT NOT NULL DEFAULT 'user_manual'
            );
            CREATE TABLE IF NOT EXISTS anomalies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                source TEXT NOT NULL,
                severity TEXT NOT NULL,
                description TEXT NOT NULL,
                details_json TEXT NOT NULL
            );

            -- Layer 2: Persistent Conversation Memory
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT 'default',
                ts REAL NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                actions_json TEXT,
                metadata_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_chat_messages_session_ts ON chat_messages(session_id, ts);

            -- Layer 3: Episodic Memory
            CREATE TABLE IF NOT EXISTS episodic_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                event_type TEXT NOT NULL,
                entity_id TEXT,
                room_id TEXT,
                summary TEXT NOT NULL,
                outcome TEXT,
                details_json TEXT NOT NULL,
                importance REAL NOT NULL DEFAULT 0.5
            );
            CREATE INDEX IF NOT EXISTS idx_episodic_ts ON episodic_memories(ts);

            -- Layer 4: Semantic Memory (deduplicated by key, supports confidence & expiry)
            CREATE TABLE IF NOT EXISTS semantic_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mem_key TEXT UNIQUE NOT NULL,
                category TEXT NOT NULL,
                subject TEXT NOT NULL,
                content TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.8,
                source TEXT NOT NULL DEFAULT 'system',
                updated_at REAL NOT NULL,
                expires_at REAL,
                active INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_semantic_cat_active ON semantic_memories(category, active);

            -- Layer 5: Procedural Memory (validated recurring habits/playbooks)
            CREATE TABLE IF NOT EXISTS procedural_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern_key TEXT UNIQUE NOT NULL,
                trigger_condition TEXT NOT NULL,
                recommended_action TEXT NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 0,
                reject_count INTEGER NOT NULL DEFAULT 0,
                confidence REAL NOT NULL DEFAULT 0.5,
                last_used_at REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );

            -- Persistent Rollback Snapshots (survives Add-on restarts)
            CREATE TABLE IF NOT EXISTS rollback_snapshots (
                entity_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                service TEXT NOT NULL,
                before_state TEXT,
                after_state TEXT,
                plan_id TEXT,
                ts REAL NOT NULL,
                executed INTEGER,
                verified INTEGER
            );
            """
        )
        await self._conn.commit()

        # Safe backwards-compatible schema migrations for existing HA Add-on SQLite DBs
        async with self._conn.execute("PRAGMA table_info(action_results)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        migrated = False
        for col_name, col_type in (
            ("data_json", "TEXT"),
            ("reason", "TEXT"),
            ("ai_provider", "TEXT"),
            ("ai_model", "TEXT"),
            ("ai_used_fallback", "INTEGER"),
        ):
            if col_name not in cols:
                await self._conn.execute(f"ALTER TABLE action_results ADD COLUMN {col_name} {col_type}")
                migrated = True
        if migrated:
            await self._conn.commit()

        async with self._conn.execute("PRAGMA table_info(user_overrides)") as cur:
            ov_cols = {row["name"] for row in await cur.fetchall()}
        if "source" not in ov_cols:
            await self._conn.execute(
                "ALTER TABLE user_overrides ADD COLUMN source TEXT NOT NULL DEFAULT 'user_manual'"
            )
            await self._conn.commit()

        # Phase 1.2: Safe nullable migration for rollback_snapshots execution verification status
        async with self._conn.execute("PRAGMA table_info(rollback_snapshots)") as cur:
            rb_cols = {row["name"] for row in await cur.fetchall()}
        rb_migrated = False
        for col_name, col_type in (("executed", "INTEGER"), ("verified", "INTEGER")):
            if col_name not in rb_cols:
                await self._conn.execute(f"ALTER TABLE rollback_snapshots ADD COLUMN {col_name} {col_type}")
                rb_migrated = True
        if rb_migrated:
            await self._conn.commit()

        # Phase 1.3: Create cognitive_traces, decision_evaluations, execution_attempts,
        # reusable_lessons, storage_retention_events + nullable linkage columns
        await self._create_cognitive_tables_and_migrations()

        # Phase 2.1: Stage 2 tables, 25 immutability/FSM triggers & safe nullable migrations (0 legacy backfill)
        await apply_stage2_schema_and_migrations(self._conn)

        # Remove legacy Device Monitoring tables/config completely (v3.3.0) without touching any other history
        await self._conn.executescript(
            """
            DROP TABLE IF EXISTS monitoring_incidents;
            DROP TABLE IF EXISTS monitoring_notification_log;
            DELETE FROM house_profile WHERE key = 'monitoring_config';
            """
        )
        await self._conn.commit()

        # Optional FTS5 unified full-text index (graceful fallback if SQLite compiled without FTS5)
        try:
            await self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    memory_ref UNINDEXED,
                    layer,
                    entity_id,
                    room_id,
                    ts UNINDEXED,
                    text,
                    tokenize='unicode61'
                )
                """
            )
            await self._conn.commit()
            self._fts5_enabled = True
        except Exception as exc:
            self._fts5_enabled = False
            logger.info("SQLite FTS5 unavailable (%s); using LIKE fallback for memory search.", exc)

    async def _index_fts_locked(
        self,
        memory_ref: str,
        layer: str,
        text: str,
        *,
        entity_id: str | None = None,
        room_id: str | None = None,
        ts: float | None = None,
    ) -> None:
        if not self._fts5_enabled or self._conn is None or not text.strip():
            return
        try:
            await self._conn.execute("DELETE FROM memory_fts WHERE memory_ref = ?", (memory_ref,))
            await self._conn.execute(
                "INSERT INTO memory_fts (memory_ref, layer, entity_id, room_id, ts, text) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    memory_ref,
                    layer,
                    str(entity_id or ""),
                    str(room_id or ""),
                    float(ts if ts is not None else time.time()),
                    text.strip(),
                ),
            )
        except Exception as exc:
            logger.debug("FTS5 index update skipped for %s: %s", memory_ref, exc)

    async def gc_fts5_orphans(self) -> int:
        """Delete orphan rows from memory_fts whose underlying memory record no longer exists."""
        if not self._fts5_enabled or self._conn is None:
            return 0

        async def _tx(conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            deleted = await _gc_fts5_orphans_in_tx(conn)
            return "commit", {"deleted": deleted}

        res = await run_tx_retry(self._conn, self._write_lock, _tx)
        if res["outcome"] != "committed":
            return 0
        return int((res.get("payload") or {}).get("deleted") or 0)

    async def _delete_fts_locked(self, memory_ref: str) -> None:
        if not self._fts5_enabled or self._conn is None:
            return
        try:
            await self._conn.execute("DELETE FROM memory_fts WHERE memory_ref = ?", (memory_ref,))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Layer 1: Short-term working memory (in-memory TTL ring buffer)
    # ------------------------------------------------------------------
    def record_short_term(
        self,
        kind: str,
        summary: str,
        *,
        data: dict[str, Any] | None = None,
        entity_id: str | None = None,
        room_id: str | None = None,
        ttl_sec: float = 1800.0,
    ) -> dict[str, Any]:
        now = time.time()
        entry = {
            "kind": str(kind),
            "summary": str(summary),
            "entity_id": entity_id,
            "room_id": room_id,
            "data": dict(data or {}),
            "ts": now,
            "expires_at": now + max(10.0, float(ttl_sec)),
        }
        self._short_term.append(entry)
        return entry

    def get_short_term(self, limit: int = 20, kind: str | None = None) -> list[dict[str, Any]]:
        now = time.time()
        valid = [e for e in self._short_term if float(e.get("expires_at", 0.0)) >= now]
        if kind:
            valid = [e for e in valid if e.get("kind") == kind]
        return list(reversed(valid))[: max(1, limit)]

    # ------------------------------------------------------------------
    # Layer 2: Persistent Conversation Memory
    # ------------------------------------------------------------------
    async def log_chat_message(
        self,
        role: str,
        content: str,
        *,
        session_id: str = "default",
        actions: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
        ts: float | None = None,
    ) -> int | None:
        msg_ts = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return None
            cur = await self._conn.execute(
                """
                INSERT INTO chat_messages (session_id, ts, role, content, actions_json, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id or "default",
                    msg_ts,
                    role,
                    content,
                    json.dumps(actions, ensure_ascii=False) if actions else None,
                    json.dumps(metadata, ensure_ascii=False) if metadata else None,
                ),
            )
            row_id = cur.lastrowid
            await self._index_fts_locked(
                f"chat:{row_id}",
                "conversation",
                f"{role}: {content}",
                ts=msg_ts,
            )
            await self._conn.commit()
            return int(row_id) if row_id is not None else None

    async def get_chat_history(self, session_id: str = "default", limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id or "default", max(1, limit)),
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in reversed(rows):
            item = dict(r)
            try:
                item["actions"] = json.loads(item["actions_json"]) if item.get("actions_json") else []
            except (TypeError, ValueError):
                item["actions"] = []
            try:
                item["metadata"] = json.loads(item["metadata_json"]) if item.get("metadata_json") else {}
            except (TypeError, ValueError):
                item["metadata"] = {}
            out.append(item)
        return out

    async def clear_chat_history(self, session_id: str = "default") -> int:
        async with self._write_lock:
            if self._conn is None:
                return 0
            async with self._conn.execute(
                "SELECT id FROM chat_messages WHERE session_id = ?", (session_id or "default",)
            ) as cur:
                ids = [r["id"] for r in await cur.fetchall()]
            for rid in ids:
                await self._delete_fts_locked(f"chat:{rid}")
            cur = await self._conn.execute(
                "DELETE FROM chat_messages WHERE session_id = ?", (session_id or "default",)
            )
            await self._conn.commit()
            return max(0, cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Layer 3: Episodic Memory (with anti-duplicate guard)
    # ------------------------------------------------------------------
    async def log_episode(
        self,
        event_type: str,
        summary: str,
        *,
        entity_id: str | None = None,
        room_id: str | None = None,
        outcome: str | None = None,
        details: dict[str, Any] | None = None,
        importance: float = 0.5,
        ts: float | None = None,
        dedup_window_sec: float = 60.0,
    ) -> int | None:
        ep_ts = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return None
            if dedup_window_sec > 0:
                async with self._conn.execute(
                    """
                    SELECT id FROM episodic_memories
                    WHERE event_type = ? AND COALESCE(entity_id, '') = ? AND summary = ?
                      AND ts >= ? AND ts <= ?
                    LIMIT 1
                    """,
                    (event_type, str(entity_id or ""), summary, ep_ts - dedup_window_sec, ep_ts + dedup_window_sec),
                ) as cur:
                    existing = await cur.fetchone()
                if existing is not None:
                    return int(existing["id"])

            cur = await self._conn.execute(
                """
                INSERT INTO episodic_memories (ts, event_type, entity_id, room_id, summary, outcome, details_json, importance)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep_ts,
                    event_type,
                    entity_id,
                    room_id,
                    summary,
                    outcome,
                    json.dumps(details or {}, ensure_ascii=False),
                    max(0.0, min(1.0, float(importance))),
                ),
            )
            row_id = cur.lastrowid
            fts_text = " ".join(p for p in (event_type, entity_id or "", room_id or "", summary, outcome or "") if p)
            await self._index_fts_locked(
                f"episodic:{row_id}",
                "episodic",
                fts_text,
                entity_id=entity_id,
                room_id=room_id,
                ts=ep_ts,
            )
            await self._conn.commit()
            return int(row_id) if row_id is not None else None

    async def get_recent_episodes(
        self,
        *,
        limit: int = 30,
        event_type: str | None = None,
        start_ts: float | None = None,
        end_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(float(end_ts))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, limit))
        async with self._conn.execute(
            f"SELECT * FROM episodic_memories {where} ORDER BY ts DESC, id DESC LIMIT ?",
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item.get("details_json") or "{}")
            except (TypeError, ValueError):
                item["details"] = {}
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # Layer 4: Semantic Memory (deduplicated preferences, house rules & facts)
    # ------------------------------------------------------------------
    async def upsert_semantic(
        self,
        key: str,
        category: str,
        subject: str,
        content: str,
        *,
        confidence: float = 0.85,
        source: str = "explicit_user",
        expires_at: float | None = None,
        metadata: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now_ts) if now_ts is not None else time.time()
        clean_key = str(key).strip().lower()
        conf = max(0.0, min(1.0, float(confidence)))
        async with self._write_lock:
            if self._conn is None:
                return {}
            await self._conn.execute(
                """
                INSERT INTO semantic_memories (
                    mem_key, category, subject, content, confidence, source, updated_at, expires_at, active, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(mem_key) DO UPDATE SET
                    category=excluded.category,
                    subject=excluded.subject,
                    content=excluded.content,
                    confidence=excluded.confidence,
                    source=excluded.source,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at,
                    active=1,
                    metadata_json=excluded.metadata_json
                """,
                (
                    clean_key,
                    category,
                    subject,
                    content,
                    conf,
                    source,
                    ts,
                    expires_at,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
            await self._index_fts_locked(
                f"semantic:{clean_key}",
                "semantic",
                f"{category} {subject} {content}",
                entity_id=subject if "." in subject else None,
                ts=ts,
            )
            await self._conn.commit()
        return {
            "mem_key": clean_key,
            "category": category,
            "subject": subject,
            "content": content,
            "confidence": conf,
            "source": source,
            "updated_at": ts,
            "expires_at": expires_at,
            "active": True,
        }

    async def forget_semantic(self, key: str) -> bool:
        clean_key = str(key).strip().lower()
        async with self._write_lock:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                "UPDATE semantic_memories SET active = 0 WHERE mem_key = ?", (clean_key,)
            )
            await self._delete_fts_locked(f"semantic:{clean_key}")
            await self._conn.commit()
            return (cur.rowcount or 0) > 0

    async def get_semantic_memories(
        self,
        *,
        category: str | None = None,
        subject: str | None = None,
        active_only: bool = True,
        limit: int = 50,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        now = float(now_ts) if now_ts is not None else time.time()
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
            clauses.append("(expires_at IS NULL OR expires_at >= ?)")
            params.append(now)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, limit))
        async with self._conn.execute(
            f"SELECT * FROM semantic_memories {where} ORDER BY confidence DESC, updated_at DESC LIMIT ?",
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["active"] = bool(item.get("active"))
            try:
                item["metadata"] = json.loads(item.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                item["metadata"] = {}
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # Layer 5: Procedural Memory (validated routines/playbooks)
    # ------------------------------------------------------------------
    async def upsert_procedural(
        self,
        pattern_key: str,
        trigger_condition: str,
        recommended_action: str,
        *,
        success_delta: int = 0,
        reject_delta: int = 0,
        confidence: float | None = None,
        metadata: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now_ts) if now_ts is not None else time.time()
        clean_key = str(pattern_key).strip().lower()
        async with self._write_lock:
            if self._conn is None:
                return {}
            async with self._conn.execute(
                "SELECT success_count, reject_count, confidence FROM procedural_memories WHERE pattern_key = ?",
                (clean_key,),
            ) as cur:
                row = await cur.fetchone()
            prev_s = int(row["success_count"]) if row else 0
            prev_r = int(row["reject_count"]) if row else 0
            new_s = max(0, prev_s + int(success_delta))
            new_r = max(0, prev_r + int(reject_delta))
            total = new_s + new_r
            calc_conf = (
                max(0.0, min(1.0, float(confidence)))
                if confidence is not None
                else (round(new_s / total, 3) if total > 0 else 0.5)
            )
            is_active = 0 if (new_r >= 3 and new_r > new_s) else 1
            await self._conn.execute(
                """
                INSERT INTO procedural_memories (
                    pattern_key, trigger_condition, recommended_action, success_count,
                    reject_count, confidence, last_used_at, active, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pattern_key) DO UPDATE SET
                    trigger_condition=excluded.trigger_condition,
                    recommended_action=excluded.recommended_action,
                    success_count=excluded.success_count,
                    reject_count=excluded.reject_count,
                    confidence=excluded.confidence,
                    last_used_at=excluded.last_used_at,
                    active=excluded.active,
                    metadata_json=excluded.metadata_json
                """,
                (
                    clean_key,
                    trigger_condition,
                    recommended_action,
                    new_s,
                    new_r,
                    calc_conf,
                    ts,
                    is_active,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )
            if is_active:
                await self._index_fts_locked(
                    f"procedural:{clean_key}",
                    "procedural",
                    f"{trigger_condition} -> {recommended_action}",
                    ts=ts,
                )
            else:
                await self._delete_fts_locked(f"procedural:{clean_key}")
            await self._conn.commit()
        return {
            "pattern_key": clean_key,
            "trigger_condition": trigger_condition,
            "recommended_action": recommended_action,
            "success_count": new_s,
            "reject_count": new_r,
            "confidence": calc_conf,
            "active": bool(is_active),
            "last_used_at": ts,
        }

    async def deactivate_procedural(self, pattern_key: str) -> bool:
        clean_key = str(pattern_key).strip().lower()
        async with self._write_lock:
            if self._conn is None:
                return False
            cur = await self._conn.execute(
                "UPDATE procedural_memories SET active = 0 WHERE pattern_key = ?", (clean_key,)
            )
            await self._delete_fts_locked(f"procedural:{clean_key}")
            await self._conn.commit()
            return (cur.rowcount or 0) > 0

    async def get_procedural_memories(self, *, active_only: bool = True, limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        where = "WHERE active = 1" if active_only else ""
        async with self._conn.execute(
            f"SELECT * FROM procedural_memories {where} ORDER BY confidence DESC, success_count DESC LIMIT ?",
            (max(1, limit),),
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["active"] = bool(item.get("active"))
            try:
                item["metadata"] = json.loads(item.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                item["metadata"] = {}
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # Persistent Rollback Snapshots (survive Add-on restarts)
    # ------------------------------------------------------------------
    async def save_rollback_snapshot(
        self,
        entity_id: str,
        domain: str,
        service: str,
        before_state: str | None,
        after_state: str | None,
        *,
        plan_id: str | None = None,
        ts: float | None = None,
        executed: bool | None = True,
        verified: bool | None = True,
        trace_id: str | None = None,
        action_id: str | None = None,
        attempt_id: str | None = None,
    ) -> None:
        snap_ts = float(ts) if ts is not None else time.time()
        exec_int = None if executed is None else (1 if executed else 0)
        ver_int = None if verified is None else (1 if verified else 0)
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO rollback_snapshots (
                    entity_id, domain, service, before_state, after_state, plan_id, ts,
                    executed, verified, trace_id, action_id, attempt_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    domain=excluded.domain,
                    service=excluded.service,
                    before_state=excluded.before_state,
                    after_state=excluded.after_state,
                    plan_id=excluded.plan_id,
                    ts=excluded.ts,
                    executed=excluded.executed,
                    verified=excluded.verified,
                    trace_id=excluded.trace_id,
                    action_id=excluded.action_id,
                    attempt_id=excluded.attempt_id
                """,
                (
                    entity_id,
                    domain,
                    service,
                    before_state,
                    after_state,
                    plan_id,
                    snap_ts,
                    exec_int,
                    ver_int,
                    trace_id,
                    action_id,
                    attempt_id,
                ),
            )
            await self._conn.commit()

    async def has_newer_manual_override(self, entity_id: str, since_ts: float) -> bool:
        """Return True if the user manually overrode `entity_id` strictly after `since_ts`."""
        if self._conn is None:
            return False
        async with self._conn.execute(
            """
            SELECT 1 FROM user_overrides
            WHERE entity_id = ? AND ts > ?
              AND COALESCE(source, 'user_manual') IN ('user_manual', 'user_manual_confirmed')
            LIMIT 1
            """,
            (entity_id, float(since_ts)),
        ) as cur:
            row = await cur.fetchone()
        return row is not None

    async def get_rollback_snapshot(
        self,
        entity_id: str,
        *,
        max_age_sec: float = 3600.0,
    ) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT * FROM rollback_snapshots WHERE entity_id = ?", (entity_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        item = dict(row)
        if max_age_sec > 0 and (time.time() - float(item.get("ts") or 0.0)) > max_age_sec:
            return None
        return item

    async def get_plan_rollback_snapshots(self, plan_id: str) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM rollback_snapshots WHERE plan_id = ? ORDER BY ts DESC", (plan_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_rollback_snapshot(self, entity_id: str) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute("DELETE FROM rollback_snapshots WHERE entity_id = ?", (entity_id,))
            await self._conn.commit()

    # ------------------------------------------------------------------
    # Unified Search across all memory layers (FTS5 + graceful LIKE fallback)
    # ------------------------------------------------------------------
    async def search_memories(
        self,
        query: str = "",
        *,
        layers: list[str] | None = None,
        entity_id: str | None = None,
        room_id: str | None = None,
        start_ts: float | None = None,
        end_ts: float | None = None,
        days_back: float | None = None,
        limit: int = 12,
        force_like_fallback: bool = False,
    ) -> list[dict[str, Any]]:
        """Search memory by semantic/keyword text, time window, entity, room, and layer."""
        if self._conn is None:
            return []
        now = time.time()
        eff_start = start_ts
        if eff_start is None and days_back is not None:
            eff_start = now - (max(0.01, float(days_back)) * 86400.0)
        eff_end = end_ts
        target_layers = {str(l).strip().lower() for l in (layers or []) if str(l).strip()}
        tokens = [t.lower() for t in _FTS_TOKEN_RE.findall(query or "") if len(t) >= 2]

        hits: list[dict[str, Any]] = []
        seen_refs: set[str] = set()

        def _add_hit(ref: str, layer: str, ts_val: float, text: str, *, eid: str | None = None, rid: str | None = None, base_score: float = 1.0, details: dict[str, Any] | None = None) -> None:
            if ref in seen_refs:
                return
            if target_layers and layer not in target_layers:
                return
            if entity_id and str(eid or "").lower() != entity_id.lower() and entity_id.lower() not in text.lower():
                return
            if room_id and str(rid or "").lower() != room_id.lower() and room_id.lower() not in text.lower():
                return
            if eff_start is not None and ts_val < eff_start:
                return
            if eff_end is not None and ts_val > eff_end:
                return
            age_days = max(0.0, (now - ts_val) / 86400.0)
            recency_boost = 1.0 / (1.0 + (age_days * 0.15))
            seen_refs.add(ref)
            hits.append(
                {
                    "ref": ref,
                    "layer": layer,
                    "ts": ts_val,
                    "entity_id": eid or None,
                    "room_id": rid or None,
                    "summary": text,
                    "score": round(base_score * (0.65 + 0.35 * recency_boost), 4),
                    "details": details or {},
                }
            )

        # 1. FTS5 fast path when query tokens exist and FTS5 is available
        if self._fts5_enabled and tokens and not force_like_fallback:
            fts_q = " OR ".join(f'"{t}"*' for t in tokens[:8])
            try:
                async with self._conn.execute(
                    "SELECT memory_ref, layer, entity_id, room_id, ts, text, bm25(memory_fts) AS rank "
                    "FROM memory_fts WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_q, max(limit * 4, 40)),
                ) as cur:
                    rows = await cur.fetchall()
                for r in rows:
                    text_l = str(r["text"] or "").lower()
                    matched = sum(1 for t in tokens if t in text_l)
                    coverage = matched / max(1, len(tokens))
                    _add_hit(
                        str(r["memory_ref"]),
                        str(r["layer"]),
                        float(r["ts"] or 0.0),
                        str(r["text"]),
                        eid=str(r["entity_id"] or "") or None,
                        rid=str(r["room_id"] or "") or None,
                        base_score=1.0 + coverage,
                    )
            except Exception as exc:
                logger.debug("FTS5 search fell back to LIKE: %s", exc)

        # 2. Structured table scan (handles LIKE fallback, time-only queries, & legacy decisions/actions/anomalies)
        def _matches_tokens(text: str) -> tuple[bool, float]:
            if not tokens:
                return True, 1.0
            tl = text.lower()
            matched = sum(1 for t in tokens if t in tl)
            if matched == 0:
                return False, 0.0
            return True, 0.8 + (matched / len(tokens))

        if not target_layers or "semantic" in target_layers:
            for item in await self.get_semantic_memories(active_only=True, limit=100, now_ts=now):
                txt = f"[{item['category']}] {item['subject']}: {item['content']}"
                ok, sc = _matches_tokens(txt)
                if ok:
                    _add_hit(
                        f"semantic:{item['mem_key']}",
                        "semantic",
                        float(item["updated_at"]),
                        txt,
                        eid=item["subject"] if "." in str(item["subject"]) else None,
                        base_score=sc * (0.8 + 0.4 * float(item.get("confidence", 0.8))),
                        details=item,
                    )

        if not target_layers or "procedural" in target_layers:
            for item in await self.get_procedural_memories(active_only=True, limit=60):
                txt = f"Khi {item['trigger_condition']} -> {item['recommended_action']}"
                ok, sc = _matches_tokens(txt)
                if ok:
                    _add_hit(
                        f"procedural:{item['pattern_key']}",
                        "procedural",
                        float(item["last_used_at"]),
                        txt,
                        base_score=sc * (0.8 + 0.4 * float(item.get("confidence", 0.5))),
                        details=item,
                    )

        if not target_layers or "episodic" in target_layers:
            for item in await self.get_recent_episodes(limit=150, start_ts=eff_start, end_ts=eff_end):
                txt = f"[{item['event_type']}] {item['summary']}" + (f" ({item['outcome']})" if item.get("outcome") else "")
                ok, sc = _matches_tokens(txt)
                if ok:
                    _add_hit(
                        f"episodic:{item['id']}",
                        "episodic",
                        float(item["ts"]),
                        txt,
                        eid=item.get("entity_id"),
                        rid=item.get("room_id"),
                        base_score=sc * (0.7 + 0.5 * float(item.get("importance", 0.5))),
                        details=item,
                    )
            # Also scan decisions & anomalies so historical operational records are always recallable!
            dec_clauses: list[str] = []
            dec_params: list[Any] = []
            if eff_start is not None:
                dec_clauses.append("ts >= ?")
                dec_params.append(eff_start)
            if eff_end is not None:
                dec_clauses.append("ts <= ?")
                dec_params.append(eff_end)
            dec_where = f"WHERE {' AND '.join(dec_clauses)}" if dec_clauses else ""
            async with self._conn.execute(
                f"SELECT id, ts, manager, summary, risk_level, plan_json FROM decisions {dec_where} ORDER BY ts DESC LIMIT 120",
                tuple(dec_params),
            ) as cur:
                for r in await cur.fetchall():
                    txt = f"[decision:{r['manager']}] {r['summary']}"
                    ok, sc = _matches_tokens(txt + " " + str(r["plan_json"] or ""))
                    if ok:
                        _add_hit(
                            f"decision:{r['id']}",
                            "episodic",
                            float(r["ts"]),
                            txt,
                            base_score=sc,
                            details={"manager": r["manager"], "risk_level": r["risk_level"]},
                        )
            async with self._conn.execute(
                f"SELECT id, ts, source, severity, description, details_json FROM anomalies {dec_where} ORDER BY ts DESC LIMIT 120",
                tuple(dec_params),
            ) as cur:
                for r in await cur.fetchall():
                    txt = f"[anomaly:{r['source']}/{r['severity']}] {r['description']}"
                    ok, sc = _matches_tokens(txt + " " + str(r["details_json"] or ""))
                    if ok:
                        _add_hit(
                            f"anomaly:{r['id']}",
                            "episodic",
                            float(r["ts"]),
                            txt,
                            base_score=sc,
                            details={"source": r["source"], "severity": r["severity"]},
                        )

        if not target_layers or "conversation" in target_layers:
            chat_clauses: list[str] = []
            chat_params: list[Any] = []
            if eff_start is not None:
                chat_clauses.append("ts >= ?")
                chat_params.append(eff_start)
            if eff_end is not None:
                chat_clauses.append("ts <= ?")
                chat_params.append(eff_end)
            chat_where = f"WHERE {' AND '.join(chat_clauses)}" if chat_clauses else ""
            async with self._conn.execute(
                f"SELECT id, ts, role, content FROM chat_messages {chat_where} ORDER BY ts DESC LIMIT 80",
                tuple(chat_params),
            ) as cur:
                for r in await cur.fetchall():
                    txt = f"{r['role']}: {r['content']}"
                    ok, sc = _matches_tokens(txt)
                    if ok:
                        _add_hit(f"chat:{r['id']}", "conversation", float(r["ts"]), txt, base_score=sc * 0.9)

        hits.sort(key=lambda h: (h["score"], h["ts"]), reverse=True)
        return hits[: max(1, limit)]

    # ------------------------------------------------------------------
    # Existing operational logging & queries (100% backward compatible)
    # ------------------------------------------------------------------
    async def log_event(self, event: dict[str, Any]) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO events (ts, entity_id, domain, old_state, new_state, severity, category, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.get("timestamp", time.time()),
                    event.get("entity_id", ""),
                    event.get("domain", ""),
                    event.get("old_state"),
                    event.get("new_state"),
                    event.get("severity", "normal"),
                    event.get("category", "system"),
                    json.dumps(event, ensure_ascii=False),
                ),
            )
            await self._conn.commit()

    async def log_decision(self, plan_dict: dict[str, Any], *, ts: float | None = None) -> None:
        dec_ts = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return
            cur = await self._conn.execute(
                """
                INSERT INTO decisions (ts, manager, summary, risk_level, no_action_needed, plan_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    dec_ts,
                    plan_dict.get("manager", "unknown"),
                    plan_dict.get("summary", ""),
                    plan_dict.get("risk_level", "low"),
                    1 if plan_dict.get("no_action_needed", True) else 0,
                    json.dumps(plan_dict, ensure_ascii=False),
                ),
            )
            row_id = cur.lastrowid
            summary = str(plan_dict.get("summary") or "").strip()
            if summary:
                await self._index_fts_locked(
                    f"decision:{row_id}",
                    "episodic",
                    f"[decision:{plan_dict.get('manager', 'unknown')}] {summary}",
                    ts=dec_ts,
                )
            await self._conn.commit()

    async def log_action(self, rec: dict[str, Any]) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            raw_data = rec.get("data")
            data_json = (
                json.dumps(raw_data, ensure_ascii=False)
                if isinstance(raw_data, dict) and raw_data
                else None
            )
            used_fb_raw = rec.get("ai_used_fallback")
            used_fb_val = None if used_fb_raw is None else (1 if bool(used_fb_raw) else 0)
            await self._conn.execute(
                """
                INSERT INTO action_results (
                    ts, manager, entity_id, service, allowed, executed, verified,
                    policy_reason, before_state, after_state, error, data_json, reason,
                    ai_provider, ai_model, ai_used_fallback, trace_id, action_id, attempt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.get("timestamp", time.time()),
                    rec.get("manager"),
                    rec.get("entity_id"),
                    rec.get("service", ""),
                    1 if rec.get("allowed") else 0,
                    1 if rec.get("executed") else 0,
                    1 if rec.get("verified") else 0,
                    rec.get("policy_reason", ""),
                    rec.get("before_state"),
                    rec.get("after_state"),
                    rec.get("error"),
                    data_json,
                    str(rec.get("reason") or "") or None,
                    str(rec.get("ai_provider") or "") or None,
                    str(rec.get("ai_model") or "") or None,
                    used_fb_val,
                    rec.get("trace_id"),
                    rec.get("action_id"),
                    rec.get("attempt_id"),
                ),
            )
            await self._conn.commit()

    async def log_anomaly(
        self,
        source: str,
        severity: str,
        description: str,
        details: dict[str, Any] | None = None,
        *,
        ts: float | None = None,
    ) -> None:
        anom_ts = float(ts) if ts is not None else time.time()
        async with self._write_lock:
            if self._conn is None:
                return
            cur = await self._conn.execute(
                """
                INSERT INTO anomalies (ts, source, severity, description, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (anom_ts, source, severity, description, json.dumps(details or {}, ensure_ascii=False)),
            )
            row_id = cur.lastrowid
            await self._index_fts_locked(
                f"anomaly:{row_id}",
                "episodic",
                f"[anomaly:{source}/{severity}] {description}",
                ts=anom_ts,
            )
            await self._conn.commit()

    async def log_user_override(
        self,
        entity_id: str,
        ai_state: str | None,
        user_state: str | None,
        note: str = "",
        *,
        source: str = "user_manual",
        ts: float | None = None,
    ) -> None:
        ov_ts = float(ts) if ts is not None else time.time()
        src_clean = str(source or "user_manual").strip().lower() or "user_manual"
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO user_overrides (ts, entity_id, ai_state, user_state, note, source)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ov_ts, entity_id, ai_state, user_state, note, src_clean),
            )
            await self._conn.commit()

    async def check_integrity(self) -> dict[str, Any]:
        """Run SQLite PRAGMA quick_check for 24/7 database integrity health."""
        if self._conn is None:
            return {"ok": False, "result": "disconnected", "db_size_bytes": 0}
        try:
            async with self._conn.execute("PRAGMA quick_check") as cur:
                rows = await cur.fetchall()
            results = [str(r[0]) for r in rows] if rows else []
            ok = results == ["ok"]
            size_bytes = self._db_path.stat().st_size if self._db_path.exists() else 0
            return {"ok": ok, "result": ", ".join(results) or "empty", "db_size_bytes": size_bytes}
        except Exception as exc:
            logger.error("SQLite integrity check failed: %s", exc)
            return {"ok": False, "result": f"{type(exc).__name__}: {exc}", "db_size_bytes": 0}

    async def prune_old_records(self, keep_days: int = 30, max_rows: int = 5000) -> int:
        """Keep SQLite DB compact for 24/7 HA Add-on operation on SD/eMMC storage."""
        async with self._write_lock:
            if self._conn is None:
                return 0
            now = time.time()
            cutoff = now - (max(1, keep_days) * 86400.0)
            deleted = 0
            for table in ("events", "decisions", "action_results", "user_overrides", "anomalies", "episodic_memories", "chat_messages"):
                cur = await self._conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                deleted += max(0, cur.rowcount or 0)
                cur2 = await self._conn.execute(
                    f"DELETE FROM {table} WHERE id NOT IN (SELECT id FROM {table} ORDER BY id DESC LIMIT ?)",
                    (max(100, max_rows),),
                )
                deleted += max(0, cur2.rowcount or 0)
            # Prune old resolved/expired pending_approvals & old execution_plans if tables exist
            for tbl, col, extra_where in (
                ("pending_approvals", "created_at", "AND status NOT IN ('pending', 'processing')"),
                ("execution_plans", "created_at", ""),
            ):
                async with self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (tbl,)
                ) as tcur:
                    if await tcur.fetchone() is not None:
                        cur_p = await self._conn.execute(
                            f"DELETE FROM {tbl} WHERE {col} < ? {extra_where}", (cutoff,)
                        )
                        deleted += max(0, cur_p.rowcount or 0)
            # Expire stale semantic memories
            cur_exp = await self._conn.execute(
                "UPDATE semantic_memories SET active = 0 WHERE active = 1 AND expires_at IS NOT NULL AND expires_at < ?",
                (now,),
            )
            deleted += max(0, cur_exp.rowcount or 0)
            # Clean old rollback snapshots (> 24h)
            cur_rb = await self._conn.execute("DELETE FROM rollback_snapshots WHERE ts < ?", (now - 86400.0,))
            deleted += max(0, cur_rb.rowcount or 0)
            if deleted > 0:
                await self._conn.commit()
        cog_ret = await self.enforce_cognitive_retention()
        deleted += sum(int(v) for v in (cog_ret.get("deleted") or {}).values())
        return deleted

    async def get_recent_decisions(self, limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            actions_parsed: list[dict[str, Any]] = []
            execution_parsed: list[dict[str, Any]] = []
            try:
                plan_obj = json.loads(item.get("plan_json") or "{}")
            except (TypeError, ValueError):
                plan_obj = {}
            if isinstance(plan_obj, dict):
                raw_acts = plan_obj.get("actions") or []
                if isinstance(raw_acts, list):
                    for a in raw_acts:
                        if isinstance(a, dict):
                            dom = str(a.get("domain") or "").strip()
                            srv = str(a.get("service") or "").strip()
                            full_srv = srv if "." in srv else (f"{dom}.{srv}" if dom and srv else srv or dom)
                            actions_parsed.append(
                                {
                                    "domain": dom or (full_srv.split(".", 1)[0] if "." in full_srv else ""),
                                    "service": full_srv,
                                    "entity_id": a.get("entity_id"),
                                    "data": a.get("data") if isinstance(a.get("data"), dict) else {},
                                    "reason": str(a.get("reason") or ""),
                                    "expected_state": a.get("expected_state"),
                                }
                            )
                        elif isinstance(a, str) and a.strip():
                            actions_parsed.append(
                                {
                                    "domain": a.split(".", 1)[0] if "." in a else "",
                                    "service": "",
                                    "entity_id": a.strip(),
                                    "data": {},
                                    "reason": "",
                                    "expected_state": None,
                                }
                            )
                raw_exec = plan_obj.get("execution") or []
                if isinstance(raw_exec, list):
                    execution_parsed = [e for e in raw_exec if isinstance(e, dict)]
                vis_obj = plan_obj.get("vision") if isinstance(plan_obj.get("vision"), dict) else {}
                prov = str(plan_obj.get("provider_used") or vis_obj.get("provider_used") or "").strip()
                mod = str(plan_obj.get("model_used") or vis_obj.get("model_used") or "").strip()
                if "used_fallback" in plan_obj and plan_obj.get("used_fallback") is not None:
                    ufb: bool | None = bool(plan_obj.get("used_fallback"))
                elif "used_fallback" in vis_obj and vis_obj.get("used_fallback") is not None:
                    ufb = bool(vis_obj.get("used_fallback"))
                elif prov:
                    ufb = False
                else:
                    ufb = None
                item["ai_provider"] = prov
                item["ai_model"] = mod
                item["ai_used_fallback"] = ufb
            else:
                item["ai_provider"] = ""
                item["ai_model"] = ""
                item["ai_used_fallback"] = None
            item["actions"] = actions_parsed
            item["execution"] = execution_parsed
            out.append(item)
        return out

    async def get_recent_actions(self, limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM action_results ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            raw_dj = item.get("data_json")
            parsed_data: dict[str, Any] = {}
            if raw_dj:
                try:
                    d = json.loads(raw_dj)
                    if isinstance(d, dict):
                        parsed_data = d
                except (TypeError, ValueError):
                    pass
            item["data"] = parsed_data
            item["reason"] = str(item.get("reason") or "")
            item["ai_provider"] = str(item.get("ai_provider") or "")
            item["ai_model"] = str(item.get("ai_model") or "")
            raw_fb = item.get("ai_used_fallback")
            item["ai_used_fallback"] = None if raw_fb is None else bool(raw_fb)
            out.append(item)
        return out

    async def save_house_profile(self, key: str, value: dict[str, Any]) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO house_profile (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )
            await self._conn.commit()

    async def get_house_profile(self, key: str) -> dict[str, Any] | None:
        if self._conn is None:
            return None
        async with self._conn.execute(
            "SELECT value_json, updated_at FROM house_profile WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["value_json"])
            return data if isinstance(data, dict) else None
        except (TypeError, ValueError):
            return None

    async def get_recent_overrides(self, limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM user_overrides ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_recent_anomalies(self, limit: int = 30) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        async with self._conn.execute(
            "SELECT * FROM anomalies ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_learned_preferences(self, days: int = 30, limit: int = 12) -> list[dict[str, Any]]:
        """Distill recurring manual user adjustments in explicit Asia/Ho_Chi_Minh timezone into household habits."""
        if self._conn is None:
            return []
        import datetime
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ict_tz: datetime.tzinfo = ZoneInfo("Asia/Ho_Chi_Minh")
        except ZoneInfoNotFoundError:
            ict_tz = datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")

        cutoff = time.time() - (max(1, days) * 86400.0)
        async with self._conn.execute(
            "SELECT ts, entity_id, user_state, note, source FROM user_overrides "
            "WHERE ts IS NOT NULL AND ts >= ? "
            "AND COALESCE(source, 'user_manual') IN ('user_manual', 'user_manual_confirmed') "
            "ORDER BY id DESC LIMIT 400",
            (cutoff,),
        ) as cur:
            rows = await cur.fetchall()

        buckets: dict[tuple[str, str], dict[str, int]] = {}
        for r in rows:
            eid = str(r["entity_id"] or "").strip()
            ust = str(r["user_state"] or "").strip()
            if not eid or not ust or ust.lower() in ("unknown", "unavailable", "none"):
                continue
            try:
                ts_val = float(r["ts"])
                if ts_val <= 0:
                    continue
                hr = datetime.datetime.fromtimestamp(ts_val, tz=ict_tz).hour
            except Exception:
                continue
            period = "ban đêm (21h-06h)" if (hr >= 21 or hr < 6) else "ban ngày (06h-21h)"
            key = (eid, period)
            counts = buckets.setdefault(key, {})
            counts[ust] = counts.get(ust, 0) + 1

        learned: list[dict[str, Any]] = []
        for (eid, period), counts in buckets.items():
            best_val, freq = max(counts.items(), key=lambda kv: kv[1])
            if freq >= 2:
                learned.append(
                    {
                        "entity_id": eid,
                        "period": period,
                        "preferred_state": best_val,
                        "count": freq,
                        "summary": f"Thường chỉnh về {best_val} vào {period} ({freq} lần)",
                    }
                )
        learned.sort(key=lambda x: x["count"], reverse=True)
        return learned[:limit]
