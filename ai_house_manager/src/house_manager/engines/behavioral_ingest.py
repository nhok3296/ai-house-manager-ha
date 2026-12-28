"""Slice 2.2A — 0-LLM Behavioral Ingestion, Chain Mismatch Audit FSM & Isolated Sealed Quarantine."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import AuthPrincipal
from house_manager.engines.sqlite_conn import (
    LOGICAL_DAY_TZ,
    TxResult,
    derive_logical_day_and_period,
    require_active_tx,
    run_tx_retry,
)
from house_manager.engines.stage2_schema import CURRENT_CANONICALIZER_VERSION

ALLOWED_BEHAVIORAL_DOMAINS: frozenset[str] = frozenset({"climate", "fan", "light", "switch", "cover"})
ALLOWED_SEASONS: frozenset[str] = frozenset({"summer_hot", "rainy_humid", "cool_winter", "unknown"})
ALLOWED_CONFOUNDER_STATUS: frozenset[str] = frozenset({"true", "false", "unknown"})
ALLOWED_MISMATCH_CODES: frozenset[str] = frozenset(
    {"MISSING_INITIAL_FROM_STATE", "MISSING_MID_SESSION_FROM_STATE", "STATE_CHAIN_DISCONTINUITY"}
)
_DISALLOWED_CHANNELS: frozenset[str] = frozenset({"automation", "service", "ai_self", "system", "script"})
_DISALLOWED_FINAL_STATES: frozenset[str] = frozenset({"unknown", "unavailable", "none"})
_MAX_QUARANTINE_RAW_LEN: int = 128


class ProvenanceRejectedError(PermissionError):
    """Raised when an event fails server-side owner/physical provenance verification."""


class InvalidBehavioralEventError(ValueError):
    """Raised when a behavioral event has invalid domain, state, season, or mismatch metadata."""


@dataclass(frozen=True)
class BehavioralEvent:
    """Normalized behavioral event input (provenance_source is NEVER caller-supplied)."""

    entity_id: str
    domain: str
    ts: Any
    to_state: str
    from_state: str | None = None
    channel: str = "ha_physical"
    actor_id: str = ""
    ha_context_id: str | None = None
    ha_parent_id: str | None = None
    ha_user_id: str | None = None
    season: str = "unknown"
    confounder_status: str = "false"
    confounder_details: dict[str, Any] = field(default_factory=dict)
    settled: bool = True


def _sha256_prefix(text: str, length: int = 24) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def compute_dedup_event_key(ev: BehavioralEvent, ep_utc: float) -> str:
    """Compute deterministic dedup_event_key for idempotent ingest & sealed quarantine."""
    payload = {
        "entity_id": ev.entity_id.strip(),
        "ep_utc": round(float(ep_utc), 6),
        "to_state": ev.to_state.strip(),
        "from_state": ev.from_state.strip() if isinstance(ev.from_state, str) else None,
        "ha_context_id": (ev.ha_context_id or "").strip(),
        "channel": ev.channel.strip().lower(),
        "actor_id": ev.actor_id.strip(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_mismatch_sig(prev_transition_id: str | None, cur_transition_id: str, mismatch_code: str) -> str:
    """Canonical mismatch signature builder (only valid source-derived signatures allowed)."""
    if mismatch_code not in ALLOWED_MISMATCH_CODES:
        raise InvalidBehavioralEventError(f"invalid_mismatch_code:{mismatch_code}")
    cur = (cur_transition_id or "").strip()
    if not cur or cur == "START" or "|" in cur:
        raise InvalidBehavioralEventError(f"invalid_cur_transition_id:{cur_transition_id!r}")
    if mismatch_code == "MISSING_INITIAL_FROM_STATE":
        if prev_transition_id is not None:
            raise InvalidBehavioralEventError("MISSING_INITIAL_FROM_STATE_requires_prev_None")
        return f"START|{cur}|{mismatch_code}"
    prev = (prev_transition_id or "").strip()
    if not prev or prev == "START" or "|" in prev or prev == cur:
        raise InvalidBehavioralEventError(f"invalid_prev_transition_id:{prev_transition_id!r}")
    return f"{prev}|{cur}|{mismatch_code}"


def has_valid_final_state(transitions: list[dict[str, Any]], session_final_state: str | None) -> bool:
    """Explicit final-state check: never indexes empty transitions and never uses truthy/falsy heuristics."""
    if not transitions:
        return False
    if session_final_state is None or not isinstance(session_final_state, str):
        return False
    cleaned = session_final_state.strip()
    if len(cleaned) == 0:
        return False
    return cleaned.lower() not in _DISALLOWED_FINAL_STATES


def verify_behavioral_provenance(
    ev: BehavioralEvent,
    *,
    caller_principal: AuthPrincipal | None = None,
    owner_ha_user_ids: frozenset[str] = frozenset(),
) -> str:
    """Verify server-side physical/owner provenance; reject Service Principal and automation spoofing."""
    if caller_principal is not None:
        if caller_principal.principal_kind == "service" or not caller_principal.human_verified:
            raise ProvenanceRejectedError("service_principal_cannot_submit_behavioral_evidence")

    if (ev.ha_parent_id or "").strip():
        raise ProvenanceRejectedError("parent_context_indicates_automation_or_script")

    channel = (ev.channel or "").strip().lower()
    actor = (ev.actor_id or "").strip()
    actor_lower = actor.lower()
    if channel in _DISALLOWED_CHANNELS or actor_lower.startswith(("automation.", "script.", "service:", "ai_")):
        raise ProvenanceRejectedError(f"non_owner_channel_or_actor:{channel}:{actor}")

    if channel == "ha_physical":
        if not actor:
            raise ProvenanceRejectedError("ha_physical_requires_actor_id")
        return "user_manual_confirmed"

    if channel == "ha_ui":
        uid = (ev.ha_user_id or "").strip()
        if not uid:
            raise ProvenanceRejectedError("ha_ui_requires_ha_user_id")
        if owner_ha_user_ids and uid not in owner_ha_user_ids:
            raise ProvenanceRejectedError(f"ha_user_id_not_owner:{uid}")
        return "user_manual_confirmed"

    if channel == "human_api":
        if caller_principal is None or not caller_principal.human_verified:
            raise ProvenanceRejectedError("human_api_requires_verified_human_principal")
        return "user_manual_confirmed"

    raise ProvenanceRejectedError(f"unsupported_provenance_channel:{channel}")


def _truncate_quarantine_state(val: str | None) -> tuple[str | None, bool]:
    if val is None:
        return None, False
    s = str(val)
    if len(s) <= _MAX_QUARANTINE_RAW_LEN:
        return s, False
    return s[:_MAX_QUARANTINE_RAW_LEN], True


def _compute_session_metrics(
    transitions: list[dict[str, Any]],
    *,
    confounder_status: str,
    confounder_details: dict[str, Any],
    season: str,
    settled: bool,
) -> dict[str, Any]:
    """Compute 0-LLM daily session metrics and mismatch list from ordered transitions."""
    if not transitions:
        return {
            "raw_event_count": 0,
            "multi_period_day": 0,
            "period": "daytime",
            "session_final_state": None,
            "oscillation_count": 0,
            "direction_reversals": 0,
            "distinct_states_in_session": 0,
            "reverted_same_session": 0,
            "intra_period_session_conflict": 0,
            "session_unstable": 0,
            "day_category": "unsettled",
            "independent_day_vote": 0,
            "mismatches": [],
            "first_ts": 0.0,
            "last_ts": 0.0,
        }

    periods = {str(t["period"]) for t in transitions}
    multi_period_day = 1 if len(periods) > 1 else 0
    eff_period = "ambiguous_multi_period" if multi_period_day else str(transitions[0]["period"])

    states = [str(t["to_state"]).strip() for t in transitions]
    distinct_states = len(set(states))
    reverted = 1 if (len(states) >= 3 and states[0] == states[-1] and distinct_states > 1) else 0

    reversals = 0
    for idx in range(2, len(states)):
        if states[idx] == states[idx - 2] and states[idx] != states[idx - 1]:
            reversals += 1

    oscillation_count = reversals
    intra_conflict = 1 if (multi_period_day == 0 and distinct_states > 1 and reverted == 1) else 0
    session_unstable = 1 if (reversals >= 2 or reverted == 1 or distinct_states >= 4) else 0
    session_final_state = states[-1]
    valid_final = has_valid_final_state(transitions, session_final_state)

    mismatches: list[dict[str, Any]] = []
    for idx, tr in enumerate(transitions):
        tid = str(tr["transition_id"])
        f_st = tr["from_state"]
        f_clean = f_st.strip() if isinstance(f_st, str) else ""
        if idx == 0:
            if not f_clean:
                mismatches.append(
                    {
                        "prev_transition_id": None,
                        "cur_transition_id": tid,
                        "mismatch_code": "MISSING_INITIAL_FROM_STATE",
                        "mismatch_sig": make_mismatch_sig(None, tid, "MISSING_INITIAL_FROM_STATE"),
                        "reason": "initial_transition_missing_from_state",
                    }
                )
        else:
            prev_tr = transitions[idx - 1]
            prev_tid = str(prev_tr["transition_id"])
            prev_to = str(prev_tr["to_state"]).strip()
            if not f_clean:
                mismatches.append(
                    {
                        "prev_transition_id": prev_tid,
                        "cur_transition_id": tid,
                        "mismatch_code": "MISSING_MID_SESSION_FROM_STATE",
                        "mismatch_sig": make_mismatch_sig(prev_tid, tid, "MISSING_MID_SESSION_FROM_STATE"),
                        "reason": "mid_session_transition_missing_from_state",
                    }
                )
            elif f_clean != prev_to:
                mismatches.append(
                    {
                        "prev_transition_id": prev_tid,
                        "cur_transition_id": tid,
                        "mismatch_code": "STATE_CHAIN_DISCONTINUITY",
                        "mismatch_sig": make_mismatch_sig(prev_tid, tid, "STATE_CHAIN_DISCONTINUITY"),
                        "reason": f"expected_from={prev_to}_got={f_clean}",
                    }
                )

    cur_mismatch_count = len(mismatches)
    if confounder_status == "true":
        day_category = "confounded"
    elif confounder_status == "unknown":
        day_category = "unknown_confounder"
    elif season == "unknown":
        day_category = "invalid_season"
    elif session_unstable == 1 or multi_period_day == 1:
        day_category = "unstable"
    elif (not settled) or cur_mismatch_count > 0 or not valid_final:
        day_category = "unsettled"
    else:
        day_category = "clean_vote"

    vote = 1 if day_category == "clean_vote" else 0
    return {
        "raw_event_count": len(transitions),
        "multi_period_day": multi_period_day,
        "period": eff_period,
        "session_final_state": session_final_state,
        "oscillation_count": oscillation_count,
        "direction_reversals": reversals,
        "distinct_states_in_session": distinct_states,
        "reverted_same_session": reverted,
        "intra_period_session_conflict": intra_conflict,
        "session_unstable": session_unstable,
        "day_category": day_category,
        "independent_day_vote": vote,
        "mismatches": mismatches,
        "first_ts": float(transitions[0]["ts"]),
        "last_ts": float(transitions[-1]["ts"]),
        "confounder_details_json": json.dumps(confounder_details, sort_keys=True, separators=(",", ":")),
    }


async def _reconcile_mismatch_audit_in_tx(
    conn: aiosqlite.Connection,
    *,
    daily_obs_id: str,
    mismatches: list[dict[str, Any]],
    event_ts: float,
    canonicalizer_version: str,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Reconcile mismatch audit rows using the strict 4-branch FSM (1->1, 1->0, 0->1, 0->0)."""
    require_active_tx(conn)
    async with conn.execute(
        """
        SELECT id, mismatch_sig, still_active, reopened_count, first_detected_at, last_seen_at, resolved_at,
               first_canonicalizer_version, last_canonicalizer_version, reason
        FROM behavioral_chain_mismatch_audit
        WHERE daily_obs_id = ?
        """,
        (daily_obs_id,),
    ) as cur:
        existing_rows = {str(r["mismatch_sig"]): dict(r) for r in await cur.fetchall()}

    current_by_sig = {str(m["mismatch_sig"]): m for m in mismatches}

    # 1. Process currently detected mismatches (new, 1->1, 0->1)
    for sig, mm in current_by_sig.items():
        ex = existing_rows.get(sig)
        if ex is None:
            await conn.execute(
                """
                INSERT INTO behavioral_chain_mismatch_audit (
                    daily_obs_id, prev_transition_id, cur_transition_id, mismatch_code, mismatch_sig,
                    reason, first_canonicalizer_version, last_canonicalizer_version,
                    first_detected_at, last_seen_at, resolved_at, reopened_count, still_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 1)
                """,
                (
                    daily_obs_id,
                    mm["prev_transition_id"],
                    mm["cur_transition_id"],
                    mm["mismatch_code"],
                    sig,
                    mm["reason"],
                    canonicalizer_version,
                    canonicalizer_version,
                    event_ts,
                    event_ts,
                ),
            )
        elif int(ex["still_active"]) == 1:
            # 1 -> 1 replay: keep first_detected_at, first_canonicalizer_version, reopened_count immutable
            new_last_seen = max(float(ex["last_seen_at"]), event_ts)
            await conn.execute(
                """
                UPDATE behavioral_chain_mismatch_audit
                SET last_seen_at = ?, last_canonicalizer_version = ?, reason = ?
                WHERE id = ?
                """,
                (new_last_seen, canonicalizer_version, mm["reason"], int(ex["id"])),
            )
        else:
            # 0 -> 1 reopen: increment reopened_count by exactly 1, clear resolved_at
            new_last_seen = max(float(ex["resolved_at"] or ex["last_seen_at"]), event_ts)
            await conn.execute(
                """
                UPDATE behavioral_chain_mismatch_audit
                SET still_active = 1, resolved_at = NULL, reopened_count = ?,
                    last_seen_at = ?, last_canonicalizer_version = ?, reason = ?
                WHERE id = ?
                """,
                (
                    int(ex["reopened_count"]) + 1,
                    new_last_seen,
                    canonicalizer_version,
                    mm["reason"],
                    int(ex["id"]),
                ),
            )

    # 2. Resolve previously active mismatches no longer present (1 -> 0); 0 -> 0 is a no-op
    for sig, ex in existing_rows.items():
        if sig not in current_by_sig and int(ex["still_active"]) == 1:
            res_ts = max(float(ex["last_seen_at"]), event_ts)
            await conn.execute(
                """
                UPDATE behavioral_chain_mismatch_audit
                SET still_active = 0, resolved_at = ?
                WHERE id = ?
                """,
                (res_ts, int(ex["id"])),
            )

    async with conn.execute(
        """
        SELECT mismatch_code, mismatch_sig, still_active, reopened_count, first_detected_at, last_seen_at, resolved_at
        FROM behavioral_chain_mismatch_audit
        WHERE daily_obs_id = ?
        ORDER BY first_detected_at ASC, id ASC
        """,
        (daily_obs_id,),
    ) as cur:
        all_rows = [dict(r) for r in await cur.fetchall()]

    total_count = len(all_rows)
    active_count = sum(1 for r in all_rows if int(r["still_active"]) == 1)
    return total_count, active_count, all_rows


async def record_sealed_quarantine_isolated(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    *,
    dedup_event_key: str,
    entity_id: str,
    domain: str,
    derived_logical_day: str,
    year_month: str,
    event_ts: float,
    raw_from_state: str | None,
    raw_to_state: str,
    provenance_source: str,
    recorded_at: float,
) -> dict[str, Any]:
    """Record a sealed-month rejection in an independent transaction; quarantined=True ONLY after COMMIT."""
    if conn.in_transaction:
        raise RuntimeError("ingest_transaction_must_be_rolled_back_before_quarantine")

    q_from, trunc_from = _truncate_quarantine_state(raw_from_state)
    q_to, trunc_to = _truncate_quarantine_state(raw_to_state)
    raw_truncated = 1 if (trunc_from or trunc_to) else 0
    quarantine_id = f"qr_{_sha256_prefix(dedup_event_key, 24)}"

    async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
        require_active_tx(tx_conn)
        cur = await tx_conn.execute(
            """
            INSERT INTO behavioral_sealed_quarantine (
                quarantine_id, dedup_event_key, entity_id, domain, derived_logical_day, year_month,
                event_ts, raw_from_state, raw_to_state, raw_truncated, provenance_source,
                reason, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected_sealed_month', ?)
            ON CONFLICT(dedup_event_key) DO NOTHING
            """,
            (
                quarantine_id,
                dedup_event_key,
                entity_id[:128],
                domain[:32],
                derived_logical_day,
                year_month,
                float(event_ts),
                q_from,
                q_to or "",
                raw_truncated,
                provenance_source[:64],
                float(recorded_at),
            ),
        )
        return "commit", {"quarantine_id": quarantine_id, "inserted": int(cur.rowcount or 0) > 0}

    try:
        res: TxResult = await run_tx_retry(conn, lock, _tx, lock_err="quarantine_sqlite_lock_contention")
    except sqlite3.Error as exc:
        return {
            "status": "quarantine_failed",
            "quarantined": False,
            "error_code": f"quarantine_db_error:{type(exc).__name__}",
        }

    if res["outcome"] == "committed":
        payload = res.get("payload") or {}
        return {
            "status": "quarantined",
            "quarantined": True,
            "year_month": year_month,
            "derived_logical_day": derived_logical_day,
            "quarantine_id": payload.get("quarantine_id", quarantine_id),
            "dedup_event_key": dedup_event_key,
            "duplicate_quarantine": not bool(payload.get("inserted", True)),
        }

    return {
        "status": "quarantine_failed",
        "quarantined": False,
        "year_month": year_month,
        "error_code": str(res.get("error_code") or res["outcome"]),
    }


class BehavioralIngestEngine:
    """0-LLM Behavioral Ingestion Engine for Slice 2.2A."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        *,
        owner_ha_user_ids: frozenset[str] = frozenset(),
        canonicalizer_version: str = CURRENT_CANONICALIZER_VERSION,
    ) -> None:
        self._conn = conn
        self._lock = lock
        self._owner_ha_user_ids = owner_ha_user_ids
        self._canonicalizer_version = canonicalizer_version

    async def ingest_event(
        self,
        ev: BehavioralEvent,
        *,
        caller_principal: AuthPrincipal | None = None,
    ) -> dict[str, Any]:
        """Validate provenance & timestamp, ingest atomically, or quarantine if month is sealed."""
        domain = (ev.domain or "").strip().lower()
        if domain not in ALLOWED_BEHAVIORAL_DOMAINS:
            raise InvalidBehavioralEventError(f"unsupported_domain:{ev.domain!r}")
        entity_id = (ev.entity_id or "").strip()
        if not entity_id:
            raise InvalidBehavioralEventError("empty_entity_id")
        to_state = (ev.to_state or "").strip()
        if not to_state:
            raise InvalidBehavioralEventError("empty_to_state")
        season = (ev.season or "unknown").strip()
        if season not in ALLOWED_SEASONS:
            raise InvalidBehavioralEventError(f"invalid_season:{ev.season!r}")
        conf_status = (ev.confounder_status or "false").strip()
        if conf_status not in ALLOWED_CONFOUNDER_STATUS:
            raise InvalidBehavioralEventError(f"invalid_confounder_status:{ev.confounder_status!r}")

        provenance_source = verify_behavioral_provenance(
            ev,
            caller_principal=caller_principal,
            owner_ha_user_ids=self._owner_ha_user_ids,
        )
        logical_day, period, ep_utc = derive_logical_day_and_period(ev.ts)
        year_month = logical_day[:7]
        ld_date = datetime.date.fromisoformat(logical_day)
        day_type = "weekend" if ld_date.weekday() >= 5 else "weekday"
        dedup_key = compute_dedup_event_key(ev, ep_utc)
        daily_obs_id = f"obs_{_sha256_prefix(f'{entity_id}|{logical_day}|{provenance_source}', 24)}"
        transition_id = f"tr_{_sha256_prefix(dedup_key, 24)}"

        async def _ingest_tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)

            async with tx_conn.execute(
                "SELECT status FROM behavioral_rollup_months WHERE year_month = ?",
                (year_month,),
            ) as cur:
                wm_row = await cur.fetchone()
            if wm_row is not None and str(wm_row["status"]) == "sealed":
                return "rollback", {"sealed": True}

            async with tx_conn.execute(
                "SELECT transition_id, daily_obs_id FROM behavioral_session_transitions WHERE dedup_event_key = ?",
                (dedup_key,),
            ) as cur:
                dup_row = await cur.fetchone()
            if dup_row is not None:
                return "commit", {
                    "status": "duplicate_ignored",
                    "quarantined": False,
                    "daily_obs_id": str(dup_row["daily_obs_id"]),
                    "transition_id": str(dup_row["transition_id"]),
                }

            await tx_conn.execute(
                """
                INSERT INTO behavioral_daily_observations (
                    daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season,
                    multi_period_day, confounder_status, day_category, raw_event_count, first_ts, last_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'unsettled', 0, ?, ?, ?)
                ON CONFLICT(entity_id, logical_day, provenance_source) DO NOTHING
                """,
                (
                    daily_obs_id,
                    entity_id,
                    domain,
                    logical_day,
                    provenance_source,
                    period,
                    day_type,
                    season,
                    conf_status,
                    ep_utc,
                    ep_utc,
                    ep_utc,
                ),
            )

            async with tx_conn.execute(
                "SELECT daily_obs_id FROM behavioral_daily_observations WHERE entity_id = ? AND logical_day = ? AND provenance_source = ?",
                (entity_id, logical_day, provenance_source),
            ) as cur:
                obs_row = await cur.fetchone()
            eff_obs_id = str(obs_row["daily_obs_id"])

            await tx_conn.execute(
                """
                INSERT INTO behavioral_session_transitions (
                    transition_id, daily_obs_id, dedup_event_key, entity_id, logical_day, ts, period,
                    from_state, to_state, raw_from_state, raw_to_state, channel, actor_id, ha_context_id,
                    confounder_status, confounder_details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transition_id,
                    eff_obs_id,
                    dedup_key,
                    entity_id,
                    logical_day,
                    ep_utc,
                    period,
                    ev.from_state.strip() if isinstance(ev.from_state, str) else None,
                    to_state,
                    ev.from_state,
                    ev.to_state,
                    ev.channel.strip().lower(),
                    ev.actor_id.strip(),
                    ev.ha_context_id,
                    conf_status,
                    json.dumps(ev.confounder_details or {}, sort_keys=True, separators=(",", ":")),
                ),
            )

            async with tx_conn.execute(
                """
                SELECT transition_id, ts, period, from_state, to_state
                FROM behavioral_session_transitions
                WHERE daily_obs_id = ?
                ORDER BY ts ASC, transition_id ASC
                """,
                (eff_obs_id,),
            ) as cur:
                transitions = [dict(r) for r in await cur.fetchall()]

            metrics = _compute_session_metrics(
                transitions,
                confounder_status=conf_status,
                confounder_details=ev.confounder_details or {},
                season=season,
                settled=bool(ev.settled),
            )
            mm_total, mm_active, mm_hist = await _reconcile_mismatch_audit_in_tx(
                tx_conn,
                daily_obs_id=eff_obs_id,
                mismatches=metrics["mismatches"],
                event_ts=ep_utc,
                canonicalizer_version=self._canonicalizer_version,
            )

            day_category = metrics["day_category"]
            vote = metrics["independent_day_vote"]
            if mm_active > 0 and day_category == "clean_vote":
                day_category = "unsettled"
                vote = 0

            await tx_conn.execute(
                """
                UPDATE behavioral_daily_observations
                SET period = ?, season = ?, multi_period_day = ?, session_final_state = ?,
                    raw_event_count = ?, chain_mismatch_total = ?, current_chain_mismatch_count = ?,
                    chain_mismatch_history_json = ?, confounder_status = ?, confounder_details_json = ?,
                    oscillation_count = ?, direction_reversals = ?, distinct_states_in_session = ?,
                    reverted_same_session = ?, intra_period_session_conflict = ?, session_unstable = ?,
                    settled = ?, day_category = ?, independent_day_vote = ?,
                    first_ts = ?, last_ts = ?, updated_at = ?
                WHERE daily_obs_id = ?
                """,
                (
                    metrics["period"],
                    season,
                    metrics["multi_period_day"],
                    metrics["session_final_state"],
                    metrics["raw_event_count"],
                    mm_total,
                    mm_active,
                    json.dumps(mm_hist, sort_keys=True, separators=(",", ":")),
                    conf_status,
                    metrics["confounder_details_json"],
                    metrics["oscillation_count"],
                    metrics["direction_reversals"],
                    metrics["distinct_states_in_session"],
                    metrics["reverted_same_session"],
                    metrics["intra_period_session_conflict"],
                    metrics["session_unstable"],
                    1 if ev.settled else 0,
                    day_category,
                    vote,
                    metrics["first_ts"],
                    metrics["last_ts"],
                    ep_utc,
                    eff_obs_id,
                ),
            )

            return "commit", {
                "status": "ingested",
                "quarantined": False,
                "daily_obs_id": eff_obs_id,
                "transition_id": transition_id,
                "logical_day": logical_day,
                "period": metrics["period"],
                "day_category": day_category,
                "independent_day_vote": vote,
                "chain_mismatch_total": mm_total,
                "current_chain_mismatch_count": mm_active,
            }

        res = await run_tx_retry(self._conn, self._lock, _ingest_tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})

        if res["outcome"] == "rolled_back" and (res.get("payload") or {}).get("sealed"):
            # Explicit verification that ingest transaction rolled back before opening quarantine tx
            if self._conn.in_transaction:
                raise RuntimeError("ingest_transaction_still_active_after_sealed_rollback")
            now_ep = datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
            return await record_sealed_quarantine_isolated(
                self._conn,
                self._lock,
                dedup_event_key=dedup_key,
                entity_id=entity_id,
                domain=domain,
                derived_logical_day=logical_day,
                year_month=year_month,
                event_ts=ep_utc,
                raw_from_state=ev.from_state,
                raw_to_state=ev.to_state,
                provenance_source=provenance_source,
                recorded_at=now_ep,
            )

        return {
            "status": "ingest_failed",
            "quarantined": False,
            "error_code": str(res.get("error_code") or res["outcome"]),
        }
