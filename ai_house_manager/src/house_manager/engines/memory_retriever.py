"""Slice 2.2E — 0-LLM Read-Only Selective Memory Retriever with Strict Provenance Priority."""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import redact_sensitive_payload
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, validate_and_normalize_ts

_EXCLUDED_STATUSES: frozenset[str] = frozenset({"expired", "revoked", "deactivated", "superseded"})
_FTS_SAFE_TOKEN_RE = re.compile(r"[0-9A-Za-z_À-ỹ]+")


@dataclass(frozen=True)
class RetrievalContext:
    """Read-only context filter for selective memory retrieval."""

    query: str = ""
    entity_id: str | None = None
    domain: str | None = None
    period: str | None = None
    day_type: str | None = None
    season: str | None = None
    limit: int = 12
    now_ts: Any = None


def _build_fts_match_expr(query: str) -> str | None:
    tokens = _FTS_SAFE_TOKEN_RE.findall((query or "").strip())
    if not tokens:
        return None
    return " OR ".join(f'"{tok}"' for tok in tokens[:8])


def _ctx_matches(row_val: str | None, target_val: str | None) -> bool:
    if not target_val or not row_val:
        return True
    return str(row_val).strip().lower() == str(target_val).strip().lower()


class SelectiveMemoryRetriever:
    """0-LLM, strictly read-only selective memory retriever (Slice 2.2E)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def retrieve(self, ctx: RetrievalContext) -> list[dict[str, Any]]:
        """Retrieve active memories ranked strictly by provenance tier and context match."""
        now_arg = ctx.now_ts if ctx.now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        now_ep, _ = validate_and_normalize_ts(now_arg, label="now_ts")
        eff_limit = max(1, min(int(ctx.limit or 12), 50))

        candidates: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        # ------------------------------------------------------------------
        # Tier 1: Active Owner Assertions (never dropped by FTS5)
        # ------------------------------------------------------------------
        sql_oas = """
            SELECT assertion_id, assertion_key, assertion_kind, entity_id, period, day_type, season,
                   desired_value, provenance_source, asserted_by, asserted_at, expires_at, reason
            FROM owner_assertions
            WHERE status = 'active' AND (expires_at IS NULL OR expires_at > ?)
        """
        params_oas: list[Any] = [now_ep]
        if ctx.entity_id:
            sql_oas += " AND (entity_id IS NULL OR entity_id = ?)"
            params_oas.append(ctx.entity_id)
        sql_oas += " ORDER BY asserted_at DESC LIMIT 30"

        async with self._conn.execute(sql_oas, tuple(params_oas)) as cur:
            for r in await cur.fetchall():
                if not (_ctx_matches(r["period"], ctx.period) and _ctx_matches(r["day_type"], ctx.day_type) and _ctx_matches(r["season"], ctx.season)):
                    continue
                if ctx.domain and r["entity_id"] and not str(r["entity_id"]).startswith(f"{ctx.domain}."):
                    continue
                uid = f"oas:{r['assertion_id']}"
                if uid in seen_keys:
                    continue
                seen_keys.add(uid)
                candidates.append(
                    {
                        "memory_id": uid,
                        "layer": "owner_assertion",
                        "provenance_tier": 1,
                        "priority_score": 100,
                        "entity_id": r["entity_id"],
                        "domain": str(r["entity_id"]).split(".")[0] if r["entity_id"] and "." in str(r["entity_id"]) else ctx.domain,
                        "period": r["period"],
                        "day_type": r["day_type"],
                        "season": r["season"],
                        "value": r["desired_value"],
                        "provenance_source": r["provenance_source"],
                        "freshness": "active_temporary" if r["expires_at"] is not None else "active_durable",
                        "evidence": {
                            "table": "owner_assertions",
                            "assertion_kind": r["assertion_kind"],
                            "asserted_at": r["asserted_at"],
                            "expires_at": r["expires_at"],
                        },
                    }
                )

        # Optional FTS5 lookup for semantic/lesson boost
        fts_refs: set[str] = set()
        fts_expr = _build_fts_match_expr(ctx.query)
        if fts_expr:
            try:
                async with self._conn.execute(
                    "SELECT memory_ref FROM memory_fts WHERE memory_fts MATCH ? LIMIT 40",
                    (fts_expr,),
                ) as cur:
                    fts_refs = {str(r[0]) for r in await cur.fetchall()}
            except Exception:
                fts_refs = set()

        # ------------------------------------------------------------------
        # Tier 2 & Tier 4a: Active Semantic Memories (user_edited_habit vs behavioral/legacy)
        # ------------------------------------------------------------------
        sql_sem = """
            SELECT mem_key, category, subject, content, source, confidence, metadata_json,
                   provenance_source, epistemic_type, status, version, last_verified_at, updated_at
            FROM semantic_memories
            WHERE active = 1
        """
        params_sem: list[Any] = []
        if ctx.entity_id:
            sql_sem += " AND (subject = ? OR subject IS NULL OR subject = '')"
            params_sem.append(ctx.entity_id)
        sql_sem += " ORDER BY updated_at DESC LIMIT 60"

        async with self._conn.execute(sql_sem, tuple(params_sem)) as cur:
            for r in await cur.fetchall():
                st = str(r["status"] or "active").strip().lower()
                if st in _EXCLUDED_STATUSES:
                    continue
                try:
                    meta = json.loads(r["metadata_json"] or "{}")
                except Exception:
                    meta = {}
                m_period = meta.get("period")
                if not _ctx_matches(m_period, ctx.period):
                    continue
                if ctx.domain and r["subject"] and not str(r["subject"]).startswith(f"{ctx.domain}."):
                    continue

                is_user_edited = str(r["source"] or "").strip().lower() == "user_edited_habit" or bool(meta.get("user_edited"))
                tier = 2 if is_user_edited else 4
                base_score = 85 if is_user_edited else 45
                ref = f"sem:{r['mem_key']}"
                if ref in fts_refs:
                    base_score += 5
                elif fts_expr and not is_user_edited:
                    # When caller specifies a text query, non-matching Tier 4 legacy rows get slight penalty
                    base_score -= 5

                if ref in seen_keys:
                    continue
                seen_keys.add(ref)
                candidates.append(
                    {
                        "memory_id": ref,
                        "layer": "semantic",
                        "provenance_tier": tier,
                        "priority_score": base_score,
                        "entity_id": r["subject"],
                        "domain": str(r["subject"]).split(".")[0] if r["subject"] and "." in str(r["subject"]) else ctx.domain,
                        "period": m_period,
                        "day_type": meta.get("day_type"),
                        "season": meta.get("season"),
                        "value": meta.get("preferred_state") or r["content"],
                        "content": r["content"],
                        "provenance_source": r["provenance_source"] or r["source"],
                        "freshness": "owner_verified" if is_user_edited else ("legacy_unverified" if r["provenance_source"] is None else "active"),
                        "evidence": {
                            "table": "semantic_memories",
                            "version": int(r["version"] or 1),
                            "confidence": r["confidence"],
                            "last_verified_at": r["last_verified_at"],
                            "fts_matched": ref in fts_refs,
                        },
                    }
                )

        # ------------------------------------------------------------------
        # Tier 2b & Tier 4b: Reusable Lessons (confirmed vs candidate; exclude deactivated/superseded)
        # ------------------------------------------------------------------
        sql_lsn = """
            SELECT lesson_id, lesson_key, domain, entity_id, decision_type, context_signature,
                   lesson_text, status, confidence, causal_freshness_status, last_verified_at, updated_at
            FROM reusable_lessons
            WHERE status NOT IN ('deactivated', 'superseded')
        """
        params_lsn: list[Any] = []
        if ctx.entity_id:
            sql_lsn += " AND entity_id = ?"
            params_lsn.append(ctx.entity_id)
        if ctx.domain:
            sql_lsn += " AND domain = ?"
            params_lsn.append(ctx.domain)
        sql_lsn += " ORDER BY confidence DESC, updated_at DESC LIMIT 40"

        async with self._conn.execute(sql_lsn, tuple(params_lsn)) as cur:
            for r in await cur.fetchall():
                st = str(r["status"] or "").strip().lower()
                if st in _EXCLUDED_STATUSES:
                    continue
                is_confirmed = st == "confirmed"
                tier = 2 if is_confirmed else 4
                base_score = 80 if is_confirmed else 40
                ref = f"lsn:{r['lesson_id']}"
                if ref in fts_refs:
                    base_score += 5
                if ref in seen_keys:
                    continue
                seen_keys.add(ref)
                candidates.append(
                    {
                        "memory_id": ref,
                        "layer": "lesson",
                        "provenance_tier": tier,
                        "priority_score": base_score,
                        "entity_id": r["entity_id"],
                        "domain": r["domain"],
                        "period": ctx.period,
                        "day_type": ctx.day_type,
                        "season": ctx.season,
                        "value": r["lesson_text"],
                        "provenance_source": "confirmed_lesson" if is_confirmed else st,
                        "freshness": r["causal_freshness_status"] or st,
                        "evidence": {
                            "table": "reusable_lessons",
                            "status": st,
                            "confidence": r["confidence"],
                            "last_verified_at": r["last_verified_at"],
                            "fts_matched": ref in fts_refs,
                        },
                    }
                )

        # ------------------------------------------------------------------
        # Tier 3: Behavioral Clean-Vote Seasonal Aggregates
        # ------------------------------------------------------------------
        sql_agg = """
            SELECT entity_id, domain, period, day_type, season, state_value, provenance_source,
                   SUM(independent_days_count) AS days_cnt,
                   SUM(raw_events_count) AS events_cnt,
                   MAX(last_logical_day) AS last_day
            FROM behavioral_seasonal_aggregates
            WHERE provenance_source = 'user_manual_confirmed'
        """
        params_agg: list[Any] = []
        if ctx.entity_id:
            sql_agg += " AND entity_id = ?"
            params_agg.append(ctx.entity_id)
        if ctx.domain:
            sql_agg += " AND domain = ?"
            params_agg.append(ctx.domain)
        if ctx.period:
            sql_agg += " AND period = ?"
            params_agg.append(ctx.period)
        if ctx.day_type:
            sql_agg += " AND day_type = ?"
            params_agg.append(ctx.day_type)
        if ctx.season:
            sql_agg += " AND season = ?"
            params_agg.append(ctx.season)
        sql_agg += " GROUP BY entity_id, domain, period, day_type, season, state_value, provenance_source ORDER BY days_cnt DESC LIMIT 30"

        async with self._conn.execute(sql_agg, tuple(params_agg)) as cur:
            for r in await cur.fetchall():
                days_cnt = int(r["days_cnt"] or 0)
                if days_cnt <= 0:
                    continue
                uid = f"agg:{r['entity_id']}:{r['period']}:{r['day_type']}:{r['season']}:{r['state_value']}"
                if uid in seen_keys:
                    continue
                seen_keys.add(uid)
                candidates.append(
                    {
                        "memory_id": uid,
                        "layer": "behavioral_clean_vote",
                        "provenance_tier": 3,
                        "priority_score": 60 + min(15, days_cnt),
                        "entity_id": r["entity_id"],
                        "domain": r["domain"],
                        "period": r["period"],
                        "day_type": r["day_type"],
                        "season": r["season"],
                        "value": r["state_value"],
                        "provenance_source": r["provenance_source"],
                        "freshness": "clean_vote",
                        "evidence": {
                            "table": "behavioral_seasonal_aggregates",
                            "independent_days_count": days_cnt,
                            "raw_events_count": int(r["events_cnt"] or 0),
                            "last_logical_day": r["last_day"],
                        },
                    }
                )

        candidates.sort(key=lambda x: (-int(x["priority_score"]), int(x["provenance_tier"]), str(x["memory_id"])))
        redacted = [redact_sensitive_payload(item) for item in candidates[:eff_limit]]
        return redacted
