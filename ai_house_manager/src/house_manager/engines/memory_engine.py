"""Memory Engine: SQLite-backed persistent storage for events, decisions, actions, and anomalies."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import aiosqlite


class MemoryEngine:
    """Persistent operational memory using SQLite (upgradeable to PostgreSQL)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self._db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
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
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS anomalies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                source TEXT NOT NULL,
                severity TEXT NOT NULL,
                description TEXT NOT NULL,
                details_json TEXT NOT NULL
            );
            """
        )
        await self._conn.commit()
        # Safe backwards-compatible schema migrations for existing HA Add-on SQLite DBs
        async with self._conn.execute("PRAGMA table_info(action_results)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        migrated = False
        if "data_json" not in cols:
            await self._conn.execute("ALTER TABLE action_results ADD COLUMN data_json TEXT")
            migrated = True
        if "reason" not in cols:
            await self._conn.execute("ALTER TABLE action_results ADD COLUMN reason TEXT")
            migrated = True
        if "ai_provider" not in cols:
            await self._conn.execute("ALTER TABLE action_results ADD COLUMN ai_provider TEXT")
            migrated = True
        if "ai_model" not in cols:
            await self._conn.execute("ALTER TABLE action_results ADD COLUMN ai_model TEXT")
            migrated = True
        if "ai_used_fallback" not in cols:
            await self._conn.execute("ALTER TABLE action_results ADD COLUMN ai_used_fallback INTEGER")
            migrated = True
        if migrated:
            await self._conn.commit()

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

    async def log_decision(self, plan_dict: dict[str, Any]) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO decisions (ts, manager, summary, risk_level, no_action_needed, plan_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    plan_dict.get("manager", "unknown"),
                    plan_dict.get("summary", ""),
                    plan_dict.get("risk_level", "low"),
                    1 if plan_dict.get("no_action_needed", True) else 0,
                    json.dumps(plan_dict, ensure_ascii=False),
                ),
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
                    ai_provider, ai_model, ai_used_fallback
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            await self._conn.commit()

    async def log_anomaly(self, source: str, severity: str, description: str, details: dict[str, Any] | None = None) -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO anomalies (ts, source, severity, description, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (time.time(), source, severity, description, json.dumps(details or {}, ensure_ascii=False)),
            )
            await self._conn.commit()

    async def log_user_override(self, entity_id: str, ai_state: str | None, user_state: str | None, note: str = "") -> None:
        async with self._write_lock:
            if self._conn is None:
                return
            await self._conn.execute(
                """
                INSERT INTO user_overrides (ts, entity_id, ai_state, user_state, note)
                VALUES (?, ?, ?, ?, ?)
                """,
                (time.time(), entity_id, ai_state, user_state, note),
            )
            await self._conn.commit()

    async def prune_old_records(self, keep_days: int = 30, max_rows: int = 5000) -> int:
        """Keep SQLite DB compact for 24/7 HA Add-on operation on SD/eMMC storage."""
        async with self._write_lock:
            if self._conn is None:
                return 0
            cutoff = time.time() - (max(1, keep_days) * 86400.0)
            deleted = 0
            for table in ("events", "decisions", "action_results", "user_overrides", "anomalies"):
                cur = await self._conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
                deleted += max(0, cur.rowcount or 0)
                cur2 = await self._conn.execute(
                    f"DELETE FROM {table} WHERE id NOT IN (SELECT id FROM {table} ORDER BY id DESC LIMIT ?)",
                    (max(100, max_rows),),
                )
                deleted += max(0, cur2.rowcount or 0)
            if deleted > 0:
                await self._conn.commit()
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
                            # Legacy butler_chat rows stored plain entity_id strings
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
        """Distill recurring manual user adjustments (climate/fan/etc.) into learned household habits."""
        if self._conn is None:
            return []
        import datetime

        cutoff = time.time() - (max(1, days) * 86400.0)
        async with self._conn.execute(
            "SELECT ts, entity_id, user_state, note FROM user_overrides WHERE ts >= ? ORDER BY id DESC LIMIT 400",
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
                hr = datetime.datetime.fromtimestamp(float(r["ts"])).hour
            except Exception:
                hr = 12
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
