"""Phase 2.1 — Stage 2 Schema, 25 Sealed Immutability Triggers, Checksums & Safe Migrations (V4.8)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import aiosqlite

CHECKSUM_ALG_VERSION: str = "stage2_checksum_v1"
CURRENT_ROLLUP_SCHEMA_VERSION: str = "stage2_rollup_v1"
CURRENT_CANONICALIZER_VERSION: str = "state_canon_v1"

_SEMANTIC_STAGE2_COLS: tuple[tuple[str, str], ...] = (
    ("provenance_source", "TEXT"),
    ("epistemic_type", "TEXT"),
    ("status", "TEXT"),
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("owner_assertion_id", "TEXT"),
    ("superseded_by", "TEXT"),
    ("last_used_at", "REAL"),
    ("last_verified_at", "REAL"),
    ("last_causal_evidence_at", "REAL"),
    ("last_confirmed_at", "REAL"),
)

_PROCEDURAL_STAGE2_COLS: tuple[tuple[str, str], ...] = (
    ("provenance_source", "TEXT"),
    ("epistemic_type", "TEXT"),
    ("status", "TEXT"),
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("verified_by", "TEXT"),
    ("superseded_by", "TEXT"),
    ("last_verified_at", "REAL"),
    ("last_causal_evidence_at", "REAL"),
    ("last_confirmed_at", "REAL"),
)

_LESSONS_STAGE2_COLS: tuple[tuple[str, str], ...] = (
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("last_verified_at", "REAL"),
    ("last_causal_evidence_at", "REAL"),
    ("causal_freshness_status", "TEXT"),
    ("contradiction_days_json", "TEXT NOT NULL DEFAULT '[]'"),
)

STAGE2_TABLES_AND_INDEXES_SQL: str = """
-- 1. owner_assertions (Owner Assertion Flow — 100% isolated from Behavioral Evidence)
CREATE TABLE IF NOT EXISTS owner_assertions (
    assertion_id TEXT PRIMARY KEY,
    assertion_key TEXT NOT NULL,
    assertion_kind TEXT NOT NULL CHECK(
        assertion_kind IN (
            'temporary_preference',
            'durable_preference',
            'manual_lesson_confirmation',
            'habit_edit',
            'baseline_protection'
        )
    ),
    entity_id TEXT,
    room_id TEXT,
    period TEXT,
    day_type TEXT,
    season TEXT,
    desired_value TEXT NOT NULL,
    provenance_source TEXT NOT NULL CHECK(provenance_source IN ('explicit_user_chat', 'manual_owner_api')),
    asserted_by TEXT NOT NULL,
    auth_method TEXT NOT NULL CHECK(auth_method IN ('primary_bearer', 'scoped_bearer', 'verified_ingress_human')),
    asserted_at REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    raw_utterance_summary TEXT,
    ttl_sec REAL,
    expires_at REAL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'superseded', 'revoked', 'expired')),
    target_ref_type TEXT,
    target_ref_id TEXT,
    superseded_by TEXT,
    updated_at REAL NOT NULL,
    CHECK(
        (assertion_kind = 'temporary_preference'
            AND ttl_sec IS NOT NULL AND ttl_sec > 0 AND ttl_sec <= 86400.0
            AND expires_at IS NOT NULL)
        OR
        (assertion_kind != 'temporary_preference'
            AND ttl_sec IS NULL AND expires_at IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_owner_assertions_key_st ON owner_assertions(assertion_key, status);
CREATE INDEX IF NOT EXISTS idx_owner_assertions_entity ON owner_assertions(entity_id, status, expires_at);

-- 2. behavioral_daily_observations
CREATE TABLE IF NOT EXISTS behavioral_daily_observations (
    daily_obs_id TEXT PRIMARY KEY CHECK(length(trim(daily_obs_id)) > 0),
    entity_id TEXT NOT NULL CHECK(length(trim(entity_id)) > 0),
    domain TEXT NOT NULL CHECK(domain IN ('climate', 'fan', 'light', 'switch', 'cover')),
    logical_day TEXT NOT NULL CHECK(
        length(logical_day) = 10
        AND logical_day GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'
        AND date(logical_day) IS logical_day
    ),
    provenance_source TEXT NOT NULL CHECK(provenance_source = 'user_manual_confirmed'),
    period TEXT NOT NULL CHECK(period IN ('daytime', 'evening', 'ambiguous_multi_period')),
    day_type TEXT NOT NULL CHECK(day_type IN ('weekday', 'weekend')),
    season TEXT NOT NULL CHECK(season IN ('summer_hot', 'rainy_humid', 'cool_winter', 'unknown')),
    multi_period_day INTEGER NOT NULL DEFAULT 0 CHECK(multi_period_day IN (0, 1)),
    session_final_state TEXT,
    baseline_state_at_day TEXT,
    raw_event_count INTEGER NOT NULL DEFAULT 0 CHECK(raw_event_count >= 0),
    chain_mismatch_total INTEGER NOT NULL DEFAULT 0 CHECK(chain_mismatch_total >= 0),
    current_chain_mismatch_count INTEGER NOT NULL DEFAULT 0 CHECK(current_chain_mismatch_count >= 0),
    chain_mismatch_history_json TEXT NOT NULL DEFAULT '[]',
    confounder_status TEXT NOT NULL CHECK(confounder_status IN ('true', 'false', 'unknown')),
    confounder_details_json TEXT NOT NULL DEFAULT '{}',
    oscillation_count INTEGER NOT NULL DEFAULT 0 CHECK(oscillation_count >= 0),
    direction_reversals INTEGER NOT NULL DEFAULT 0 CHECK(direction_reversals >= 0),
    distinct_states_in_session INTEGER NOT NULL DEFAULT 0 CHECK(distinct_states_in_session >= 0),
    reverted_same_session INTEGER NOT NULL DEFAULT 0 CHECK(reverted_same_session IN (0, 1)),
    intra_period_session_conflict INTEGER NOT NULL DEFAULT 0 CHECK(intra_period_session_conflict IN (0, 1)),
    session_unstable INTEGER NOT NULL DEFAULT 0 CHECK(session_unstable IN (0, 1)),
    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0, 1)),
    day_category TEXT NOT NULL CHECK(
        day_category IN ('confounded', 'unknown_confounder', 'invalid_season', 'unstable', 'unsettled', 'clean_vote')
    ),
    independent_day_vote INTEGER NOT NULL DEFAULT 0 CHECK(independent_day_vote IN (0, 1)),
    first_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(entity_id, logical_day, provenance_source),
    CHECK(chain_mismatch_total >= current_chain_mismatch_count),
    CHECK(
        (multi_period_day = 1 AND period = 'ambiguous_multi_period')
        OR (multi_period_day = 0 AND period IN ('daytime', 'evening'))
    ),
    CHECK(
        (
            day_category = 'clean_vote' AND independent_day_vote = 1
            AND raw_event_count >= 1 AND confounder_status = 'false' AND season != 'unknown'
            AND multi_period_day = 0 AND period IN ('daytime', 'evening')
            AND session_unstable = 0 AND current_chain_mismatch_count = 0 AND settled = 1
            AND session_final_state IS NOT NULL AND length(trim(session_final_state)) > 0
        )
        OR (day_category != 'clean_vote' AND independent_day_vote = 0)
    )
);
CREATE INDEX IF NOT EXISTS idx_beh_daily_month ON behavioral_daily_observations(substr(logical_day, 1, 7));
CREATE INDEX IF NOT EXISTS idx_beh_daily_ctx ON behavioral_daily_observations(entity_id, period, day_type, season, logical_day);

-- 3. behavioral_session_transitions
CREATE TABLE IF NOT EXISTS behavioral_session_transitions (
    transition_id TEXT PRIMARY KEY CHECK(
        length(trim(transition_id)) > 0 AND transition_id != 'START' AND instr(transition_id, '|') = 0
    ),
    daily_obs_id TEXT NOT NULL REFERENCES behavioral_daily_observations(daily_obs_id) ON DELETE CASCADE,
    dedup_event_key TEXT UNIQUE NOT NULL CHECK(length(trim(dedup_event_key)) > 0),
    entity_id TEXT NOT NULL CHECK(length(trim(entity_id)) > 0),
    logical_day TEXT NOT NULL CHECK(
        length(logical_day) = 10
        AND logical_day GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'
        AND date(logical_day) IS logical_day
    ),
    ts REAL NOT NULL,
    period TEXT NOT NULL CHECK(period IN ('daytime', 'evening')),
    from_state TEXT,
    to_state TEXT NOT NULL CHECK(length(trim(to_state)) > 0),
    raw_from_state TEXT,
    raw_to_state TEXT NOT NULL,
    channel TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    ha_context_id TEXT,
    confounder_status TEXT NOT NULL CHECK(confounder_status IN ('true', 'false', 'unknown')),
    confounder_details_json TEXT NOT NULL DEFAULT '{}',
    chain_valid INTEGER NOT NULL DEFAULT 1 CHECK(chain_valid IN (0, 1)),
    chain_mismatch_reason TEXT,
    ever_had_chain_mismatch INTEGER NOT NULL DEFAULT 0 CHECK(ever_had_chain_mismatch IN (0, 1)),
    initial_mismatch_reason TEXT,
    UNIQUE(daily_obs_id, transition_id)
);
CREATE INDEX IF NOT EXISTS idx_beh_trans_daily_ts ON behavioral_session_transitions(daily_obs_id, ts, transition_id);
CREATE INDEX IF NOT EXISTS idx_beh_trans_month ON behavioral_session_transitions(substr(logical_day, 1, 7));

-- 4. behavioral_chain_mismatch_audit (14 columns)
CREATE TABLE IF NOT EXISTS behavioral_chain_mismatch_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    daily_obs_id TEXT NOT NULL REFERENCES behavioral_daily_observations(daily_obs_id) ON DELETE CASCADE,
    prev_transition_id TEXT,
    cur_transition_id TEXT NOT NULL,
    mismatch_code TEXT NOT NULL CHECK(
        mismatch_code IN ('MISSING_INITIAL_FROM_STATE', 'MISSING_MID_SESSION_FROM_STATE', 'STATE_CHAIN_DISCONTINUITY')
    ),
    mismatch_sig TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
    first_canonicalizer_version TEXT NOT NULL CHECK(length(trim(first_canonicalizer_version)) > 0),
    last_canonicalizer_version TEXT NOT NULL CHECK(length(trim(last_canonicalizer_version)) > 0),
    first_detected_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    resolved_at REAL,
    reopened_count INTEGER NOT NULL DEFAULT 0 CHECK(reopened_count >= 0),
    still_active INTEGER NOT NULL DEFAULT 1 CHECK(still_active IN (0, 1)),
    UNIQUE(daily_obs_id, mismatch_sig),
    FOREIGN KEY(daily_obs_id, cur_transition_id) REFERENCES behavioral_session_transitions(daily_obs_id, transition_id) ON DELETE CASCADE,
    FOREIGN KEY(daily_obs_id, prev_transition_id) REFERENCES behavioral_session_transitions(daily_obs_id, transition_id) ON DELETE CASCADE,
    CHECK(mismatch_sig = COALESCE(prev_transition_id, 'START') || '|' || cur_transition_id || '|' || mismatch_code),
    CHECK((mismatch_code = 'MISSING_INITIAL_FROM_STATE' AND prev_transition_id IS NULL)
       OR (mismatch_code != 'MISSING_INITIAL_FROM_STATE' AND prev_transition_id IS NOT NULL)),
    CHECK(prev_transition_id IS NULL OR prev_transition_id != cur_transition_id),
    CHECK((still_active = 1 AND resolved_at IS NULL) OR (still_active = 0 AND resolved_at IS NOT NULL)),
    CHECK(last_seen_at >= first_detected_at),
    CHECK(resolved_at IS NULL OR resolved_at >= last_seen_at)
);
CREATE INDEX IF NOT EXISTS idx_beh_mismatch_daily ON behavioral_chain_mismatch_audit(daily_obs_id, first_detected_at DESC);

-- 5. behavioral_seasonal_context_stats
CREATE TABLE IF NOT EXISTS behavioral_seasonal_context_stats (
    ctx_agg_key TEXT PRIMARY KEY CHECK(length(trim(ctx_agg_key)) > 0),
    entity_id TEXT NOT NULL,
    domain TEXT NOT NULL CHECK(domain IN ('climate', 'fan', 'light', 'switch', 'cover')),
    period TEXT NOT NULL CHECK(period IN ('daytime', 'evening', 'ambiguous_multi_period')),
    day_type TEXT NOT NULL CHECK(day_type IN ('weekday', 'weekend')),
    season TEXT NOT NULL CHECK(season IN ('summer_hot', 'rainy_humid', 'cool_winter', 'unknown')),
    year_month TEXT NOT NULL CHECK(
        length(year_month) = 7 AND year_month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' AND substr(year_month, 6, 2) BETWEEN '01' AND '12'
    ),
    provenance_source TEXT NOT NULL CHECK(provenance_source = 'user_manual_confirmed'),
    total_observed_days INTEGER NOT NULL DEFAULT 0 CHECK(total_observed_days >= 0),
    confounded_days INTEGER NOT NULL DEFAULT 0 CHECK(confounded_days >= 0),
    unknown_confounder_days INTEGER NOT NULL DEFAULT 0 CHECK(unknown_confounder_days >= 0),
    invalid_season_days INTEGER NOT NULL DEFAULT 0 CHECK(invalid_season_days >= 0),
    unstable_days INTEGER NOT NULL DEFAULT 0 CHECK(unstable_days >= 0),
    unsettled_days INTEGER NOT NULL DEFAULT 0 CHECK(unsettled_days >= 0),
    total_clean_vote_days INTEGER NOT NULL DEFAULT 0 CHECK(total_clean_vote_days >= 0),
    total_active_days INTEGER NOT NULL DEFAULT 0 CHECK(total_active_days >= 0),
    first_logical_day TEXT NOT NULL,
    last_logical_day TEXT NOT NULL,
    updated_at REAL NOT NULL,
    CHECK(substr(first_logical_day, 1, 7) = year_month AND substr(last_logical_day, 1, 7) = year_month),
    CHECK(total_observed_days = confounded_days + unknown_confounder_days + invalid_season_days + unstable_days + unsettled_days + total_clean_vote_days),
    CHECK(total_active_days = total_clean_vote_days + unstable_days)
);
CREATE INDEX IF NOT EXISTS idx_beh_ctx_stats_lookup ON behavioral_seasonal_context_stats(entity_id, period, day_type, season, year_month);
CREATE INDEX IF NOT EXISTS idx_beh_ctx_stats_ym ON behavioral_seasonal_context_stats(year_month);

-- 6. behavioral_seasonal_aggregates
CREATE TABLE IF NOT EXISTS behavioral_seasonal_aggregates (
    agg_key TEXT PRIMARY KEY CHECK(length(trim(agg_key)) > 0),
    entity_id TEXT NOT NULL,
    domain TEXT NOT NULL CHECK(domain IN ('climate', 'fan', 'light', 'switch', 'cover')),
    period TEXT NOT NULL CHECK(period IN ('daytime', 'evening')),
    day_type TEXT NOT NULL CHECK(day_type IN ('weekday', 'weekend')),
    season TEXT NOT NULL CHECK(season IN ('summer_hot', 'rainy_humid', 'cool_winter')),
    year_month TEXT NOT NULL CHECK(
        length(year_month) = 7 AND year_month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' AND substr(year_month, 6, 2) BETWEEN '01' AND '12'
    ),
    state_value TEXT NOT NULL CHECK(length(trim(state_value)) > 0),
    provenance_source TEXT NOT NULL CHECK(provenance_source = 'user_manual_confirmed'),
    independent_days_count INTEGER NOT NULL DEFAULT 0 CHECK(independent_days_count >= 0),
    raw_events_count INTEGER NOT NULL DEFAULT 0 CHECK(raw_events_count >= 0),
    first_logical_day TEXT NOT NULL,
    last_logical_day TEXT NOT NULL,
    updated_at REAL NOT NULL,
    CHECK(substr(first_logical_day, 1, 7) = year_month AND substr(last_logical_day, 1, 7) = year_month)
);
CREATE INDEX IF NOT EXISTS idx_beh_seas_lookup ON behavioral_seasonal_aggregates(entity_id, period, day_type, season, year_month);
CREATE INDEX IF NOT EXISTS idx_beh_seas_ym ON behavioral_seasonal_aggregates(year_month);

-- 7. behavioral_rollup_months
CREATE TABLE IF NOT EXISTS behavioral_rollup_months (
    year_month TEXT PRIMARY KEY CHECK(
        length(year_month) = 7 AND year_month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' AND substr(year_month, 6, 2) BETWEEN '01' AND '12'
    ),
    status TEXT NOT NULL CHECK(status IN ('open', 'sealed')),
    dirty INTEGER NOT NULL DEFAULT 0 CHECK(dirty IN (0, 1)),
    dirty_reason TEXT,
    dirty_since_at REAL,
    schema_version TEXT NOT NULL CHECK(length(trim(schema_version)) > 0),
    canonicalizer_version TEXT NOT NULL CHECK(length(trim(canonicalizer_version)) > 0),
    source_daily_row_count INTEGER NOT NULL DEFAULT 0 CHECK(source_daily_row_count >= 0),
    total_clean_votes_verified INTEGER NOT NULL DEFAULT 0 CHECK(total_clean_votes_verified >= 0),
    source_daily_checksum TEXT NOT NULL,
    rollup_checksum TEXT NOT NULL,
    last_rollup_at REAL NOT NULL,
    sealed_at REAL,
    CHECK(status != 'sealed' OR (dirty = 0 AND sealed_at IS NOT NULL AND length(trim(rollup_checksum)) > 0 AND length(trim(source_daily_checksum)) > 0))
);

-- 8. behavioral_sealed_quarantine (isolated, 0 FK to sealed tables, retention 90d)
CREATE TABLE IF NOT EXISTS behavioral_sealed_quarantine (
    quarantine_id TEXT PRIMARY KEY,
    dedup_event_key TEXT UNIQUE NOT NULL,
    entity_id TEXT NOT NULL CHECK(length(entity_id) <= 128),
    domain TEXT NOT NULL CHECK(length(domain) <= 32),
    derived_logical_day TEXT NOT NULL CHECK(
        length(derived_logical_day) = 10
        AND derived_logical_day GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'
        AND date(derived_logical_day) IS derived_logical_day
    ),
    year_month TEXT NOT NULL CHECK(
        length(year_month) = 7 AND year_month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' AND substr(year_month, 6, 2) BETWEEN '01' AND '12'
    ),
    event_ts REAL NOT NULL,
    raw_from_state TEXT CHECK(raw_from_state IS NULL OR length(raw_from_state) <= 128),
    raw_to_state TEXT CHECK(raw_to_state IS NULL OR length(raw_to_state) <= 128),
    raw_truncated INTEGER NOT NULL DEFAULT 0 CHECK(raw_truncated IN (0, 1)),
    provenance_source TEXT NOT NULL CHECK(length(provenance_source) <= 64),
    reason TEXT NOT NULL DEFAULT 'rejected_sealed_month' CHECK(reason = 'rejected_sealed_month'),
    recorded_at REAL NOT NULL,
    CHECK(substr(derived_logical_day, 1, 7) = year_month)
);
CREATE INDEX IF NOT EXISTS idx_beh_quarantine_ym ON behavioral_sealed_quarantine(year_month, recorded_at);
CREATE INDEX IF NOT EXISTS idx_beh_quarantine_rec ON behavioral_sealed_quarantine(recorded_at);

-- 9. habit_drift_events
CREATE TABLE IF NOT EXISTS habit_drift_events (
    drift_id TEXT PRIMARY KEY,
    drift_key TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    period TEXT NOT NULL,
    day_type TEXT NOT NULL,
    season TEXT NOT NULL,
    baseline_ref_type TEXT NOT NULL,
    baseline_ref_id TEXT NOT NULL,
    baseline_provenance TEXT,
    baseline_state TEXT NOT NULL,
    observed_state TEXT NOT NULL,
    status TEXT NOT NULL CHECK(
        status IN ('candidate', 'pending_owner_review', 'auto_marked_stale', 'accepted', 'dismissed', 'expired')
    ),
    independent_days INTEGER NOT NULL DEFAULT 0,
    sustained_span_days INTEGER NOT NULL DEFAULT 0,
    dominance_ratio REAL NOT NULL DEFAULT 0.0,
    consistency_score REAL NOT NULL DEFAULT 0.0,
    recent_baseline_days_7d INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.0,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    stale_applied_at REAL,
    baseline_version_before_stale INTEGER,
    baseline_version_after_stale INTEGER,
    baseline_restored INTEGER NOT NULL DEFAULT 0 CHECK(baseline_restored IN (0, 1)),
    restore_skipped_reason TEXT,
    dismissed_cooldown_until REAL,
    dismissed_watermark_day TEXT,
    resolution_by TEXT,
    resolution_reason TEXT,
    superseded_lesson_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_drift_open_unique
    ON habit_drift_events(drift_key)
    WHERE status IN ('candidate', 'pending_owner_review', 'auto_marked_stale');
CREATE INDEX IF NOT EXISTS idx_drift_status_entity ON habit_drift_events(status, entity_id);

-- 10. memory_conflicts
CREATE TABLE IF NOT EXISTS memory_conflicts (
    conflict_id TEXT PRIMARY KEY,
    conflict_key TEXT NOT NULL,
    entity_id TEXT,
    subject TEXT NOT NULL,
    period TEXT,
    day_type TEXT,
    left_layer TEXT NOT NULL,
    left_id TEXT NOT NULL,
    left_value TEXT NOT NULL,
    left_provenance TEXT,
    right_layer TEXT NOT NULL,
    right_id TEXT NOT NULL,
    right_value TEXT NOT NULL,
    right_provenance TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK(
        status IN ('open', 'resolved_keep_left', 'resolved_keep_right', 'resolved_merged', 'dismissed')
    ),
    resolution_note TEXT,
    resolved_by TEXT,
    detected_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_conflict_open_unique
    ON memory_conflicts(conflict_key)
    WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_conflicts_status ON memory_conflicts(status, updated_at);

-- 11. memory_consolidation_runs
CREATE TABLE IF NOT EXISTS memory_consolidation_runs (
    run_id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    trigger_source TEXT NOT NULL,
    months_recomputed INTEGER NOT NULL DEFAULT 0,
    months_sealed INTEGER NOT NULL DEFAULT 0,
    temporary_assertions_expired INTEGER NOT NULL DEFAULT 0,
    stale_lessons_marked INTEGER NOT NULL DEFAULT 0,
    causal_freshness_flagged INTEGER NOT NULL DEFAULT 0,
    conflicts_detected INTEGER NOT NULL DEFAULT 0,
    drift_candidates INTEGER NOT NULL DEFAULT 0,
    drift_reviews_opened INTEGER NOT NULL DEFAULT 0,
    fts_orphans_cleaned INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
"""

STAGE2_TRIGGERS_SQL: str = """
CREATE TRIGGER IF NOT EXISTS trg_daily_i BEFORE INSERT ON behavioral_daily_observations
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=substr(NEW.logical_day,1,7) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations o JOIN behavioral_rollup_months m ON m.year_month=substr(o.logical_day,1,7)
            WHERE (o.daily_obs_id=NEW.daily_obs_id OR (o.entity_id=NEW.entity_id AND o.logical_day=NEW.logical_day AND o.provenance_source=NEW.provenance_source)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:daily_i'); END;

CREATE TRIGGER IF NOT EXISTS trg_daily_u BEFORE UPDATE ON behavioral_daily_observations
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month IN(substr(OLD.logical_day,1,7),substr(NEW.logical_day,1,7)) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations o JOIN behavioral_rollup_months m ON m.year_month=substr(o.logical_day,1,7)
            WHERE o.rowid!=OLD.rowid AND (o.daily_obs_id=NEW.daily_obs_id OR (o.entity_id=NEW.entity_id AND o.logical_day=NEW.logical_day AND o.provenance_source=NEW.provenance_source)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:daily_u'); END;

CREATE TRIGGER IF NOT EXISTS trg_daily_d BEFORE DELETE ON behavioral_daily_observations
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=substr(OLD.logical_day,1,7) AND status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:daily_d'); END;

CREATE TRIGGER IF NOT EXISTS trg_trans_i BEFORE INSERT ON behavioral_session_transitions
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=substr(NEW.logical_day,1,7) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id=NEW.daily_obs_id AND m.status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_session_transitions o JOIN behavioral_rollup_months m ON m.year_month=substr(o.logical_day,1,7)
            WHERE (o.transition_id=NEW.transition_id OR o.dedup_event_key=NEW.dedup_event_key OR (o.daily_obs_id=NEW.daily_obs_id AND o.transition_id=NEW.transition_id)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:trans_i'); END;

CREATE TRIGGER IF NOT EXISTS trg_trans_u BEFORE UPDATE ON behavioral_session_transitions
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month IN(substr(OLD.logical_day,1,7),substr(NEW.logical_day,1,7)) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id IN(OLD.daily_obs_id,NEW.daily_obs_id) AND m.status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_session_transitions o JOIN behavioral_rollup_months m ON m.year_month=substr(o.logical_day,1,7)
            WHERE o.rowid!=OLD.rowid AND (o.transition_id=NEW.transition_id OR o.dedup_event_key=NEW.dedup_event_key OR (o.daily_obs_id=NEW.daily_obs_id AND o.transition_id=NEW.transition_id)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:trans_u'); END;

CREATE TRIGGER IF NOT EXISTS trg_trans_d BEFORE DELETE ON behavioral_session_transitions
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=substr(OLD.logical_day,1,7) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id=OLD.daily_obs_id AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:trans_d'); END;

CREATE TRIGGER IF NOT EXISTS trg_trans_day_i BEFORE INSERT ON behavioral_session_transitions
WHEN EXISTS(SELECT 1 FROM behavioral_daily_observations d WHERE d.daily_obs_id=NEW.daily_obs_id AND d.logical_day!=NEW.logical_day)
BEGIN SELECT RAISE(ABORT,'trans_day_mismatch'); END;

CREATE TRIGGER IF NOT EXISTS trg_trans_day_u BEFORE UPDATE ON behavioral_session_transitions
WHEN EXISTS(SELECT 1 FROM behavioral_daily_observations d WHERE d.daily_obs_id=NEW.daily_obs_id AND d.logical_day!=NEW.logical_day)
BEGIN SELECT RAISE(ABORT,'trans_day_mismatch'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_i BEFORE INSERT ON behavioral_chain_mismatch_audit
WHEN EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id=NEW.daily_obs_id AND m.status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit o JOIN behavioral_daily_observations d ON d.daily_obs_id=o.daily_obs_id JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7)
            WHERE (o.id=NEW.id OR (o.daily_obs_id=NEW.daily_obs_id AND o.mismatch_sig=NEW.mismatch_sig)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:audit_i'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_u BEFORE UPDATE ON behavioral_chain_mismatch_audit
WHEN EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id IN(OLD.daily_obs_id,NEW.daily_obs_id) AND m.status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit o JOIN behavioral_daily_observations d ON d.daily_obs_id=o.daily_obs_id JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7)
            WHERE o.rowid!=OLD.rowid AND (o.id=NEW.id OR (o.daily_obs_id=NEW.daily_obs_id AND o.mismatch_sig=NEW.mismatch_sig)) AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:audit_u'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_d BEFORE DELETE ON behavioral_chain_mismatch_audit
WHEN EXISTS(SELECT 1 FROM behavioral_daily_observations d JOIN behavioral_rollup_months m ON m.year_month=substr(d.logical_day,1,7) WHERE d.daily_obs_id=OLD.daily_obs_id AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:audit_d'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_init BEFORE INSERT ON behavioral_chain_mismatch_audit
WHEN NEW.still_active!=1 OR NEW.resolved_at IS NOT NULL OR NEW.reopened_count!=0
  OR NEW.last_seen_at!=NEW.first_detected_at OR NEW.last_canonicalizer_version!=NEW.first_canonicalizer_version
BEGIN SELECT RAISE(ABORT,'audit_invalid_init_state'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_immut BEFORE UPDATE ON behavioral_chain_mismatch_audit
WHEN NEW.id!=OLD.id OR NEW.daily_obs_id!=OLD.daily_obs_id OR NEW.prev_transition_id IS NOT OLD.prev_transition_id
  OR NEW.cur_transition_id!=OLD.cur_transition_id OR NEW.mismatch_code!=OLD.mismatch_code OR NEW.mismatch_sig!=OLD.mismatch_sig
  OR NEW.first_detected_at!=OLD.first_detected_at OR NEW.first_canonicalizer_version!=OLD.first_canonicalizer_version
  OR NEW.last_seen_at<OLD.last_seen_at OR NEW.reopened_count<OLD.reopened_count
BEGIN SELECT RAISE(ABORT,'audit_hist_immut_or_clock_regress'); END;

CREATE TRIGGER IF NOT EXISTS trg_audit_fsm BEFORE UPDATE ON behavioral_chain_mismatch_audit
WHEN (OLD.still_active=1 AND NEW.still_active=1 AND (NEW.reopened_count!=OLD.reopened_count OR NEW.resolved_at IS NOT NULL))
  OR (OLD.still_active=1 AND NEW.still_active=0 AND (NEW.reopened_count!=OLD.reopened_count OR NEW.resolved_at IS NULL OR NEW.resolved_at<OLD.last_seen_at OR NEW.last_seen_at!=OLD.last_seen_at OR NEW.last_canonicalizer_version!=OLD.last_canonicalizer_version OR NEW.reason!=OLD.reason))
  OR (OLD.still_active=0 AND NEW.still_active=1 AND (NEW.reopened_count!=OLD.reopened_count+1 OR NEW.resolved_at IS NOT NULL OR NEW.last_seen_at<OLD.resolved_at))
  OR (OLD.still_active=0 AND NEW.still_active=0)
BEGIN SELECT RAISE(ABORT,'audit_invalid_state_transition'); END;

CREATE TRIGGER IF NOT EXISTS trg_ctx_i BEFORE INSERT ON behavioral_seasonal_context_stats
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=NEW.year_month AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_context_stats o JOIN behavioral_rollup_months m ON m.year_month=o.year_month WHERE o.ctx_agg_key=NEW.ctx_agg_key AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:ctx_i'); END;

CREATE TRIGGER IF NOT EXISTS trg_ctx_u BEFORE UPDATE ON behavioral_seasonal_context_stats
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month IN(OLD.year_month,NEW.year_month) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_context_stats o JOIN behavioral_rollup_months m ON m.year_month=o.year_month WHERE o.rowid!=OLD.rowid AND o.ctx_agg_key=NEW.ctx_agg_key AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:ctx_u'); END;

CREATE TRIGGER IF NOT EXISTS trg_ctx_d BEFORE DELETE ON behavioral_seasonal_context_stats
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=OLD.year_month AND status='sealed')
  AND OLD.year_month>=(
    WITH vn(t) AS (SELECT datetime(CAST(strftime('%s','now') AS INTEGER),'unixepoch','+7 hours')),
         ld(d) AS (SELECT CASE WHEN CAST(strftime('%H',t) AS INTEGER)<6 THEN date(t,'-1 day') ELSE date(t) END FROM vn),
         m(tot) AS (SELECT CAST(substr(d,1,4) AS INTEGER)*12+(CAST(substr(d,6,2) AS INTEGER)-1)-16 FROM ld)
    SELECT printf('%04d-%02d',tot/12,(tot%12)+1) FROM m
  )
BEGIN SELECT RAISE(ABORT,'sealed_ret:ctx_d'); END;

CREATE TRIGGER IF NOT EXISTS trg_agg_i BEFORE INSERT ON behavioral_seasonal_aggregates
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=NEW.year_month AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_aggregates o JOIN behavioral_rollup_months m ON m.year_month=o.year_month WHERE o.agg_key=NEW.agg_key AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:agg_i'); END;

CREATE TRIGGER IF NOT EXISTS trg_agg_u BEFORE UPDATE ON behavioral_seasonal_aggregates
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month IN(OLD.year_month,NEW.year_month) AND status='sealed')
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_aggregates o JOIN behavioral_rollup_months m ON m.year_month=o.year_month WHERE o.rowid!=OLD.rowid AND o.agg_key=NEW.agg_key AND m.status='sealed')
BEGIN SELECT RAISE(ABORT,'sealed:agg_u'); END;

CREATE TRIGGER IF NOT EXISTS trg_agg_d BEFORE DELETE ON behavioral_seasonal_aggregates
WHEN EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=OLD.year_month AND status='sealed')
  AND OLD.year_month>=(
    WITH vn(t) AS (SELECT datetime(CAST(strftime('%s','now') AS INTEGER),'unixepoch','+7 hours')),
         ld(d) AS (SELECT CASE WHEN CAST(strftime('%H',t) AS INTEGER)<6 THEN date(t,'-1 day') ELSE date(t) END FROM vn),
         m(tot) AS (SELECT CAST(substr(d,1,4) AS INTEGER)*12+(CAST(substr(d,6,2) AS INTEGER)-1)-16 FROM ld)
    SELECT printf('%04d-%02d',tot/12,(tot%12)+1) FROM m
  )
BEGIN SELECT RAISE(ABORT,'sealed_ret:agg_d'); END;

CREATE TRIGGER IF NOT EXISTS trg_wm_i BEFORE INSERT ON behavioral_rollup_months
WHEN NEW.status='sealed' OR EXISTS(SELECT 1 FROM behavioral_rollup_months WHERE year_month=NEW.year_month AND status='sealed')
BEGIN SELECT RAISE(ABORT,'wm_ins_sealed_forbidden'); END;

CREATE TRIGGER IF NOT EXISTS trg_wm_u BEFORE UPDATE ON behavioral_rollup_months
WHEN OLD.status='sealed'
BEGIN SELECT RAISE(ABORT,'wm_sealed_immut'); END;

CREATE TRIGGER IF NOT EXISTS trg_wm_ren BEFORE UPDATE ON behavioral_rollup_months
WHEN NEW.year_month!=OLD.year_month
BEGIN SELECT RAISE(ABORT,'wm_ym_immut'); END;

CREATE TRIGGER IF NOT EXISTS trg_wm_seal BEFORE UPDATE ON behavioral_rollup_months
WHEN OLD.status='open' AND NEW.status='sealed' AND (
  NEW.dirty!=0 OR NEW.sealed_at IS NULL OR length(trim(NEW.rollup_checksum))=0 OR length(trim(NEW.source_daily_checksum))=0
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations WHERE substr(logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_session_transitions WHERE substr(logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a JOIN behavioral_daily_observations d ON d.daily_obs_id=a.daily_obs_id WHERE substr(d.logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a JOIN behavioral_session_transitions t ON t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.cur_transition_id WHERE substr(t.logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE NOT EXISTS(SELECT 1 FROM behavioral_daily_observations d WHERE d.daily_obs_id=a.daily_obs_id))
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE NOT EXISTS(SELECT 1 FROM behavioral_session_transitions t WHERE t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.cur_transition_id))
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE a.prev_transition_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM behavioral_session_transitions t WHERE t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.prev_transition_id))
)
BEGIN SELECT RAISE(ABORT,'wm_seal_precond'); END;

CREATE TRIGGER IF NOT EXISTS trg_wm_d BEFORE DELETE ON behavioral_rollup_months
WHEN OLD.status!='sealed'
  OR OLD.year_month>=(
    WITH vn(t) AS (SELECT datetime(CAST(strftime('%s','now') AS INTEGER),'unixepoch','+7 hours')),
         ld(d) AS (SELECT CASE WHEN CAST(strftime('%H',t) AS INTEGER)<6 THEN date(t,'-1 day') ELSE date(t) END FROM vn),
         m(tot) AS (SELECT CAST(substr(d,1,4) AS INTEGER)*12+(CAST(substr(d,6,2) AS INTEGER)-1)-16 FROM ld)
    SELECT printf('%04d-%02d',tot/12,(tot%12)+1) FROM m
  )
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_aggregates WHERE year_month=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_seasonal_context_stats WHERE year_month=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_daily_observations WHERE substr(logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_session_transitions WHERE substr(logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a JOIN behavioral_daily_observations d ON d.daily_obs_id=a.daily_obs_id WHERE substr(d.logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a JOIN behavioral_session_transitions t ON t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.cur_transition_id WHERE substr(t.logical_day,1,7)=OLD.year_month)
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE NOT EXISTS(SELECT 1 FROM behavioral_daily_observations d WHERE d.daily_obs_id=a.daily_obs_id))
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE NOT EXISTS(SELECT 1 FROM behavioral_session_transitions t WHERE t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.cur_transition_id))
  OR EXISTS(SELECT 1 FROM behavioral_chain_mismatch_audit a WHERE a.prev_transition_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM behavioral_session_transitions t WHERE t.daily_obs_id=a.daily_obs_id AND t.transition_id=a.prev_transition_id))
BEGIN SELECT RAISE(ABORT,'wm_del_ret_or_children'); END;
"""


async def _add_missing_columns(conn: aiosqlite.Connection, table_name: str, cols: tuple[tuple[str, str], ...]) -> bool:
    async with conn.execute(f"PRAGMA table_info({table_name})") as cur:
        existing = {row["name"] for row in await cur.fetchall()}
    changed = False
    for col_name, col_def in cols:
        if col_name not in existing:
            await conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
            changed = True
    return changed


async def apply_stage2_schema_and_migrations(conn: aiosqlite.Connection) -> None:
    """Create Stage 2 tables, indexes, 25 triggers, and safe nullable migrations (0 legacy backfill)."""
    changed = False
    changed |= await _add_missing_columns(conn, "semantic_memories", _SEMANTIC_STAGE2_COLS)
    changed |= await _add_missing_columns(conn, "procedural_memories", _PROCEDURAL_STAGE2_COLS)
    changed |= await _add_missing_columns(conn, "reusable_lessons", _LESSONS_STAGE2_COLS)
    if changed:
        await conn.commit()

    await conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_semantic_prov_status
            ON semantic_memories(status, epistemic_type, provenance_source);
        CREATE INDEX IF NOT EXISTS idx_procedural_prov_status
            ON procedural_memories(status, epistemic_type, provenance_source);
        """
        + STAGE2_TABLES_AND_INDEXES_SQL
        + STAGE2_TRIGGERS_SQL
    )
    await conn.commit()


def _normalize_checksum_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, float):
        return 0.0 if val == 0.0 else float(val)
    return val


def _row_to_canonical_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {k: _normalize_checksum_value(row[k]) for k in row.keys()}


def _sha256_canonical_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def compute_source_daily_checksum(conn: aiosqlite.Connection, year_month: str) -> str:
    """Compute stage2_checksum_v1 SHA-256 over all behavioral_daily_observations rows for year_month."""
    async with conn.execute(
        """
        SELECT daily_obs_id, entity_id, domain, logical_day, provenance_source, period, day_type, season,
               multi_period_day, session_final_state, baseline_state_at_day, raw_event_count,
               chain_mismatch_total, current_chain_mismatch_count, chain_mismatch_history_json,
               confounder_status, confounder_details_json, oscillation_count, direction_reversals,
               distinct_states_in_session, reverted_same_session, intra_period_session_conflict,
               session_unstable, settled, day_category, independent_day_vote, first_ts, last_ts
        FROM behavioral_daily_observations
        WHERE substr(logical_day, 1, 7) = ?
        ORDER BY daily_obs_id ASC
        """,
        (year_month,),
    ) as cur:
        rows = [_row_to_canonical_dict(r) for r in await cur.fetchall()]
    return _sha256_canonical_json({"checksum_alg": CHECKSUM_ALG_VERSION, "year_month": year_month, "rows": rows})


async def compute_month_rollup_checksum(
    conn: aiosqlite.Connection,
    year_month: str,
    schema_ver: str = CURRENT_ROLLUP_SCHEMA_VERSION,
    canon_ver: str = CURRENT_CANONICALIZER_VERSION,
) -> str:
    """Compute stage2_checksum_v1 SHA-256 over seasonal context_stats and state_aggregates for year_month."""
    async with conn.execute(
        """
        SELECT ctx_agg_key, entity_id, domain, period, day_type, season, year_month, provenance_source,
               total_observed_days, confounded_days, unknown_confounder_days, invalid_season_days,
               unstable_days, unsettled_days, total_clean_vote_days, total_active_days,
               first_logical_day, last_logical_day
        FROM behavioral_seasonal_context_stats
        WHERE year_month = ?
        ORDER BY ctx_agg_key ASC
        """,
        (year_month,),
    ) as cur:
        ctx_rows = [_row_to_canonical_dict(r) for r in await cur.fetchall()]

    async with conn.execute(
        """
        SELECT agg_key, entity_id, domain, period, day_type, season, year_month, state_value,
               provenance_source, independent_days_count, raw_events_count,
               first_logical_day, last_logical_day
        FROM behavioral_seasonal_aggregates
        WHERE year_month = ?
        ORDER BY agg_key ASC
        """,
        (year_month,),
    ) as cur:
        agg_rows = [_row_to_canonical_dict(r) for r in await cur.fetchall()]

    return _sha256_canonical_json(
        {
            "checksum_alg": CHECKSUM_ALG_VERSION,
            "schema_version": schema_ver,
            "canonicalizer_version": canon_ver,
            "year_month": year_month,
            "context_stats": ctx_rows,
            "state_aggregates": agg_rows,
        }
    )


def verify_checksum_digest(expected: str, actual: str) -> bool:
    return bool(expected and actual and hmac.compare_digest(str(expected), str(actual)))


async def gc_fts5_orphans(conn: aiosqlite.Connection) -> int:
    """Remove orphan rows in memory_fts whose underlying record no longer exists."""
    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memory_fts'"
    ) as cur:
        if (await cur.fetchone()) is None:
            return 0

    async with conn.execute("SELECT memory_ref, layer FROM memory_fts") as cur:
        fts_rows = await cur.fetchall()
    if not fts_rows:
        return 0

    async with conn.execute("SELECT mem_key FROM semantic_memories") as cur:
        sem_refs = {f"sem:{r['mem_key']}" for r in await cur.fetchall()}
    async with conn.execute("SELECT pattern_key FROM procedural_memories") as cur:
        proc_refs = {f"proc:{r['pattern_key']}" for r in await cur.fetchall()}
    async with conn.execute("SELECT id FROM episodic_memories") as cur:
        epi_refs = {f"epi:{r['id']}" for r in await cur.fetchall()}
    async with conn.execute("SELECT lesson_id FROM reusable_lessons") as cur:
        lsn_refs = {f"lsn:{r['lesson_id']}" for r in await cur.fetchall()}

    valid_refs = sem_refs | proc_refs | epi_refs | lsn_refs
    orphans = [r["memory_ref"] for r in fts_rows if r["memory_ref"] not in valid_refs]
    if not orphans:
        return 0

    deleted = 0
    for ref in orphans:
        res = await conn.execute("DELETE FROM memory_fts WHERE memory_ref = ?", (ref,))
        deleted += int(res.rowcount or 0)
    return deleted
