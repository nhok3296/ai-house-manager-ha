"""Slice 2.3A — Read-Only Memory Context Adapter bridging SelectiveMemoryRetriever & Conflicts."""

from __future__ import annotations

import asyncio
import datetime
from typing import Any, Mapping

import aiosqlite

from house_manager.api.cognitive_routes import redact_sensitive_payload
from house_manager.engines.memory_retriever import RetrievalContext, SelectiveMemoryRetriever
from house_manager.engines.owner_assertions import OwnerAssertionEngine
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ

_VALID_SEASONS = frozenset({"summer_hot", "rainy_humid", "cool_winter", "unknown"})


def derive_vn_context_dims(now_ts: float | None = None) -> tuple[str, str]:
    """Return (period, day_type) in Asia/Ho_Chi_Minh without mutating any state."""
    dt = (
        datetime.datetime.fromtimestamp(float(now_ts), tz=datetime.timezone.utc).astimezone(LOGICAL_DAY_TZ)
        if now_ts is not None
        else datetime.datetime.now(tz=LOGICAL_DAY_TZ)
    )
    period = "daytime" if 6 <= dt.hour < 21 else "evening"
    day_type = "weekend" if dt.weekday() >= 5 else "weekday"
    return period, day_type


def normalize_season_hint(raw_season: str | None) -> str | None:
    s = (raw_season or "").strip().lower()
    if s in _VALID_SEASONS:
        return s
    if "nóng" in s or "hè" in s or "summer" in s:
        return "summer_hot"
    if "mưa" in s or "ẩm" in s or "rain" in s:
        return "rainy_humid"
    if "lạnh" in s or "đông" in s or "winter" in s:
        return "cool_winter"
    return None


async def build_memory_context(
    conn: aiosqlite.Connection,
    *,
    query: str = "",
    entity_id: str | None = None,
    domain: str | None = None,
    period: str | None = None,
    day_type: str | None = None,
    season: str | None = None,
    now_ts: Any = None,
    per_tier_limit: int = 6,
    total_limit: int = 20,
) -> dict[str, Any]:
    """Build strictly tiered, redacted, read-only memory context + open_conflicts."""
    eff_per_tier = max(1, min(int(per_tier_limit), 12))
    eff_total = max(1, min(int(total_limit), 50))

    retriever = SelectiveMemoryRetriever(conn)
    items = await retriever.retrieve(
        RetrievalContext(
            query=query,
            entity_id=entity_id,
            domain=domain,
            period=period,
            day_type=day_type,
            season=normalize_season_hint(season),
            limit=eff_total,
            now_ts=now_ts,
        )
    )

    active_owner_assertions: list[dict[str, Any]] = []
    verified_habits_and_lessons: list[dict[str, Any]] = []
    behavioral_clean_evidence: list[dict[str, Any]] = []
    legacy_memories: list[dict[str, Any]] = []

    for item in items:
        tier = int(item.get("provenance_tier") or 4)
        fresh = str(item.get("freshness") or "").strip().lower()
        enriched = {
            **item,
            "is_stale": fresh == "stale_review",
        }
        if tier == 1 and len(active_owner_assertions) < eff_per_tier:
            active_owner_assertions.append(enriched)
        elif tier == 2 and len(verified_habits_and_lessons) < eff_per_tier:
            verified_habits_and_lessons.append(enriched)
        elif tier == 3 and len(behavioral_clean_evidence) < eff_per_tier:
            behavioral_clean_evidence.append(enriched)
        elif tier >= 4 and len(legacy_memories) < eff_per_tier:
            legacy_memories.append(enriched)

    active_oas_ids = {
        str(x["memory_id"]).split(":", 1)[1]
        for x in active_owner_assertions
        if ":" in str(x.get("memory_id") or "")
    }
    oas_engine = OwnerAssertionEngine(conn, asyncio.Lock())
    raw_conflicts = await oas_engine.list_conflicts(status="open")
    open_conflicts: list[dict[str, Any]] = []
    for cf in raw_conflicts:
        if entity_id and cf.get("entity_id") and str(cf["entity_id"]) != entity_id:
            continue
        if str(cf.get("right_layer") or "") == "owner_assertion" and str(cf.get("right_id") or "") not in active_oas_ids:
            continue
        open_conflicts.append(
            redact_sensitive_payload(
                {
                    "conflict_id": cf.get("conflict_id"),
                    "conflict_key": cf.get("conflict_key"),
                    "entity_id": cf.get("entity_id"),
                    "period": cf.get("period"),
                    "left_layer": cf.get("left_layer"),
                    "left_value": cf.get("left_value"),
                    "left_provenance": cf.get("left_provenance"),
                    "right_layer": cf.get("right_layer"),
                    "right_value": cf.get("right_value"),
                    "right_provenance": cf.get("right_provenance"),
                    "status": cf.get("status"),
                    "detected_at": cf.get("detected_at"),
                }
            )
        )
        if len(open_conflicts) >= eff_per_tier:
            break

    return {
        "active_owner_assertions": active_owner_assertions,
        "verified_habits_and_lessons": verified_habits_and_lessons,
        "behavioral_clean_evidence": behavioral_clean_evidence,
        "legacy_memories": legacy_memories,
        "open_conflicts": open_conflicts,
        "counts": {
            "active_owner_assertions": len(active_owner_assertions),
            "verified_habits_and_lessons": len(verified_habits_and_lessons),
            "behavioral_clean_evidence": len(behavioral_clean_evidence),
            "legacy_memories": len(legacy_memories),
            "open_conflicts": len(open_conflicts),
        },
    }


_INACTIVE_MEM_MARKERS = frozenset({"expired", "revoked", "deactivated", "superseded"})


def summarize_memory_context_provenance(memory_ctx: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pure fail-safe provenance classifier for AIBrain, ReasoningEngine & PlanningEngine."""
    empty: dict[str, Any] = {
        "active_owner_assertions": [],
        "verified_habits_and_lessons": [],
        "behavioral_clean_evidence": [],
        "stale_memories": [],
        "legacy_memories": [],
        "open_conflicts": [],
        "protected_entities": [],
        "conflicted_entities": [],
    }
    if not isinstance(memory_ctx, Mapping):
        return empty

    def _is_inactive(item: Mapping[str, Any]) -> bool:
        st = str(item.get("status") or "").strip().lower()
        fr = str(item.get("freshness") or "").strip().lower()
        return st in _INACTIVE_MEM_MARKERS or fr in _INACTIVE_MEM_MARKERS

    def _is_stale(item: Mapping[str, Any]) -> bool:
        return bool(item.get("is_stale")) or str(item.get("freshness") or "").strip().lower() == "stale_review"

    active_oas: list[dict[str, Any]] = []
    verified: list[dict[str, Any]] = []
    behavioral: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    legacy: list[dict[str, Any]] = []
    protected_entities: set[str] = set()

    for raw in memory_ctx.get("active_owner_assertions") or []:
        if not isinstance(raw, Mapping) or _is_inactive(raw):
            continue
        item = redact_sensitive_payload(dict(raw))
        active_oas.append(item)
        eid = str(item.get("entity_id") or "").strip()
        if eid:
            protected_entities.add(eid)

    for raw in memory_ctx.get("verified_habits_and_lessons") or []:
        if not isinstance(raw, Mapping) or _is_inactive(raw):
            continue
        item = redact_sensitive_payload(dict(raw))
        if _is_stale(item):
            stale.append({**item, "is_stale": True, "stale_do_not_treat_as_current_fact": True})
        else:
            verified.append(item)

    for raw in memory_ctx.get("behavioral_clean_evidence") or []:
        if not isinstance(raw, Mapping) or _is_inactive(raw):
            continue
        item = redact_sensitive_payload(dict(raw))
        behavioral.append({**item, "is_owner_preference": False})

    for raw in memory_ctx.get("legacy_memories") or []:
        if not isinstance(raw, Mapping) or _is_inactive(raw):
            continue
        item = redact_sensitive_payload(dict(raw))
        if _is_stale(item):
            stale.append({**item, "is_stale": True, "stale_do_not_treat_as_current_fact": True})
        else:
            legacy.append({**item, "unverified_legacy": True})

    conflicts: list[dict[str, Any]] = []
    conflicted_entities: set[str] = set()
    for raw in memory_ctx.get("open_conflicts") or []:
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("status") or "open").strip().lower() != "open":
            continue
        cf = redact_sensitive_payload({**dict(raw), "unresolved": True})
        conflicts.append(cf)
        eid = str(cf.get("entity_id") or "").strip()
        if eid:
            conflicted_entities.add(eid)

    return {
        "active_owner_assertions": active_oas,
        "verified_habits_and_lessons": verified,
        "behavioral_clean_evidence": behavioral,
        "stale_memories": stale,
        "legacy_memories": legacy,
        "open_conflicts": conflicts,
        "protected_entities": sorted(protected_entities),
        "conflicted_entities": sorted(conflicted_entities),
    }


async def get_6layer_memory_summary(
    conn: aiosqlite.Connection,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Read-only 6-layer epistemic memory summary (fact vs inference vs prediction; 0-LLM, 0-HA)."""
    now_ep = float(now_ts) if now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()

    async def _count(sql: str, params: tuple[Any, ...] = ()) -> int:
        try:
            async with conn.execute(sql, params) as cur:
                r = await cur.fetchone()
            return int(r[0] or 0) if r is not None else 0
        except Exception:
            return 0

    ep_cnt = await _count("SELECT COUNT(*) FROM episodic_memories")
    sem_verified = await _count(
        "SELECT COUNT(*) FROM semantic_memories WHERE active = 1 AND source = 'user_edited_habit'"
    )
    sem_inferred = await _count(
        "SELECT COUNT(*) FROM semantic_memories WHERE active = 1 AND provenance_source IS NOT NULL AND source != 'user_edited_habit'"
    )
    sem_legacy_null = await _count(
        "SELECT COUNT(*) FROM semantic_memories WHERE active = 1 AND provenance_source IS NULL"
    )
    proc_cnt = await _count("SELECT COUNT(*) FROM procedural_memories WHERE active = 1")
    les_confirmed = await _count("SELECT COUNT(*) FROM reusable_lessons WHERE status = 'confirmed'")
    les_candidate = await _count("SELECT COUNT(*) FROM reusable_lessons WHERE status IN ('candidate', 'stale_review')")
    pref_active = await _count(
        "SELECT COUNT(*) FROM owner_assertions WHERE status = 'active' AND (expires_at IS NULL OR expires_at > ?)",
        (now_ep,),
    )
    temp_daily = await _count("SELECT COUNT(*) FROM behavioral_daily_observations")
    temp_agg = await _count("SELECT COUNT(*) FROM behavioral_seasonal_aggregates")
    causal_cnt = await _count("SELECT COUNT(*) FROM causal_observations")
    eval_cnt = await _count("SELECT COUNT(*) FROM decision_evaluations")
    interrupted_cnt = await _count(
        "SELECT COUNT(*) FROM execution_attempts WHERE attempt_status = 'interrupted_unknown'"
    )
    open_conflicts = await _count("SELECT COUNT(*) FROM memory_conflicts WHERE status = 'open'")
    pending_drift = await _count(
        "SELECT COUNT(*) FROM habit_drift_events WHERE status = 'pending_owner_review'"
    )

    return redact_sensitive_payload(
        {
            "layers": {
                "episodic": {
                    "epistemic_kind": "fact",
                    "count": ep_cnt,
                    "status": "ready" if ep_cnt > 0 else "insufficient_data",
                },
                "semantic": {
                    "epistemic_kind": "mixed_fact_and_inference",
                    "verified_count": sem_verified,
                    "inferred_count": sem_inferred,
                    "legacy_null_provenance_count": sem_legacy_null,
                    "status": "ready" if (sem_verified + sem_inferred + sem_legacy_null) > 0 else "insufficient_data",
                },
                "procedural": {
                    "epistemic_kind": "fact_and_governed_lesson",
                    "playbooks_count": proc_cnt,
                    "confirmed_lessons_count": les_confirmed,
                    "candidate_or_stale_lessons_count": les_candidate,
                    "status": "ready" if (proc_cnt + les_confirmed + les_candidate) > 0 else "insufficient_data",
                },
                "preference": {
                    "epistemic_kind": "fact",
                    "active_owner_assertions_count": pref_active,
                    "status": "ready" if pref_active > 0 else "insufficient_data",
                },
                "temporal": {
                    "epistemic_kind": "inference",
                    "daily_observations_count": temp_daily,
                    "seasonal_aggregates_count": temp_agg,
                    "status": "ready" if (temp_daily + temp_agg) > 0 else "insufficient_data",
                },
                "causal": {
                    "epistemic_kind": "inference",
                    "causal_observations_count": causal_cnt,
                    "decision_evaluations_count": eval_cnt,
                    "interrupted_unknown_count": interrupted_cnt,
                    "status": "ready" if (causal_cnt + eval_cnt) > 0 else "insufficient_data",
                },
            },
            "governance": {
                "open_conflicts": open_conflicts,
                "pending_owner_drift_reviews": pending_drift,
            },
        }
    )
