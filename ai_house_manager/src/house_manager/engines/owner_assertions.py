"""Slice 2.2C — 0-LLM Owner Assertions & Conflict/Supersession Ledger."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import AuthPrincipal, SCOPE_ASSERT, SCOPE_LESSONS_ADMIN
from house_manager.engines.sqlite_conn import require_active_tx, run_tx_retry, validate_and_normalize_ts

ALLOWED_ASSERTION_KINDS: frozenset[str] = frozenset(
    {
        "temporary_preference",
        "durable_preference",
        "manual_lesson_confirmation",
        "habit_edit",
        "baseline_protection",
    }
)
ALLOWED_PROVENANCE_SOURCES: frozenset[str] = frozenset({"explicit_user_chat", "manual_owner_api"})
MAX_TEMPORARY_TTL_SEC: float = 86400.0
MERGED_NOTE_ENVELOPE_VERSION: int = 1


def parse_conflict_resolution_note(
    raw_note: str | None, *, status: str | None = None
) -> tuple[str | None, str | None]:
    """Extract (merged_value, resolution_note) from versioned envelope; preserve legacy plain text."""
    if raw_note is None:
        return None, None
    if status == "resolved_merged" and isinstance(raw_note, str) and raw_note.startswith("{"):
        try:
            obj = json.loads(raw_note)
        except Exception:
            return None, raw_note
        if (
            isinstance(obj, dict)
            and obj.get("v") == MERGED_NOTE_ENVELOPE_VERSION
            and isinstance(obj.get("merged_value"), str)
            and isinstance(obj.get("resolution_note"), str)
        ):
            return obj["merged_value"], obj["resolution_note"]
    return None, raw_note


class OwnerAssertionAuthError(PermissionError):
    """Raised when a non-human or unverified principal attempts to create/revoke owner assertions."""


class InvalidOwnerAssertionError(ValueError):
    """Raised when an owner assertion has invalid kind, TTL, or missing required fields."""


@dataclass(frozen=True)
class OwnerAssertionInput:
    """Server-validated input for creating an owner assertion."""

    assertion_key: str
    assertion_kind: str
    desired_value: str
    entity_id: str | None = None
    room_id: str | None = None
    period: str | None = None
    day_type: str | None = None
    season: str | None = None
    reason: str = ""
    raw_utterance_summary: str | None = None
    ttl_sec: float | None = None
    target_ref_type: str | None = None
    target_ref_id: str | None = None


def verify_owner_assertion_principal(
    principal: AuthPrincipal | None,
    *,
    assertion_kind: str | None = None,
) -> tuple[str, str]:
    """Fail-closed check: only human_verified principals may create/revoke owner assertions."""
    if principal is None:
        raise OwnerAssertionAuthError("missing_authenticated_principal")
    if principal.principal_kind == "service" or not principal.human_verified or not (principal.human_id or "").strip():
        raise OwnerAssertionAuthError("service_or_unverified_principal_cannot_mutate_owner_assertions")

    auth_map = {
        "primary_bearer": "primary_bearer",
        "scoped_bearer": "scoped_bearer",
        "trusted_ingress_hybrid": "verified_ingress_human",
    }
    mapped_auth = auth_map.get(principal.auth_method)
    if mapped_auth is None:
        raise OwnerAssertionAuthError(f"unsupported_auth_method_for_owner_assertion:{principal.auth_method}")

    if assertion_kind == "temporary_preference":
        if not (principal.has_scope(SCOPE_ASSERT) or principal.has_scope(SCOPE_LESSONS_ADMIN)):
            raise OwnerAssertionAuthError("missing_scope_for_temporary_preference")
    elif assertion_kind is not None:
        if not principal.has_scope(SCOPE_LESSONS_ADMIN):
            raise OwnerAssertionAuthError("missing_admin_scope_for_durable_assertion")
    else:
        if not (principal.has_scope(SCOPE_ASSERT) or principal.has_scope(SCOPE_LESSONS_ADMIN)):
            raise OwnerAssertionAuthError("missing_scope_for_owner_assertion")

    return str(principal.human_id).strip(), mapped_auth


class OwnerAssertionEngine:
    """0-LLM Owner Assertion & Conflict/Supersession Ledger Engine (Slice 2.2C)."""

    def __init__(self, conn: aiosqlite.Connection, lock: asyncio.Lock) -> None:
        self._conn = conn
        self._lock = lock

    async def create_assertion(
        self,
        item: OwnerAssertionInput,
        *,
        caller_principal: AuthPrincipal | None,
        provenance_source: str = "manual_owner_api",
        now_ts: Any,
    ) -> dict[str, Any]:
        """Create an active owner assertion, superseding prior active assertions and logging conflicts."""
        kind = (item.assertion_kind or "").strip()
        if kind not in ALLOWED_ASSERTION_KINDS:
            raise InvalidOwnerAssertionError(f"invalid_assertion_kind:{item.assertion_kind!r}")
        prov = (provenance_source or "").strip()
        if prov not in ALLOWED_PROVENANCE_SOURCES:
            raise InvalidOwnerAssertionError(f"invalid_provenance_source:{provenance_source!r}")
        key = (item.assertion_key or "").strip()
        val = (item.desired_value or "").strip()
        if not key or not val:
            raise InvalidOwnerAssertionError("assertion_key_and_desired_value_required")

        asserted_by, auth_method = verify_owner_assertion_principal(caller_principal, assertion_kind=kind)
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        if kind == "temporary_preference":
            if item.ttl_sec is None or float(item.ttl_sec) <= 0.0 or float(item.ttl_sec) > MAX_TEMPORARY_TTL_SEC:
                raise InvalidOwnerAssertionError(f"temporary_preference_ttl_must_be_in_(0,86400]:{item.ttl_sec!r}")
            ttl_val: float | None = float(item.ttl_sec)
            expires_at: float | None = now_ep + ttl_val
        else:
            if item.ttl_sec is not None:
                raise InvalidOwnerAssertionError(f"non_temporary_assertion_forbids_ttl:{kind}")
            ttl_val = None
            expires_at = None

        assertion_id = f"oas_{uuid.uuid4().hex[:16]}"

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)

            # 1. Auto-expire any stale temporary preferences first
            await tx_conn.execute(
                """
                UPDATE owner_assertions
                SET status = 'expired', updated_at = ?
                WHERE assertion_kind = 'temporary_preference' AND status = 'active' AND expires_at <= ?
                """,
                (now_ep, now_ep),
            )

            # 2. Supersede any active assertions sharing assertion_key and record conflict history
            async with tx_conn.execute(
                """
                SELECT assertion_id, assertion_kind, desired_value, provenance_source
                FROM owner_assertions
                WHERE assertion_key = ? AND status = 'active'
                ORDER BY asserted_at ASC
                """,
                (key,),
            ) as cur:
                prior_rows = [dict(r) for r in await cur.fetchall()]

            if kind != "baseline_protection" and any(
                str(old["assertion_kind"]) == "baseline_protection" for old in prior_rows
            ):
                return "commit", {
                    "status": "baseline_protection_active",
                    "assertion_key": key,
                    "created": False,
                }

            superseded_ids: list[str] = []
            conflicts_logged: list[str] = []
            for old in prior_rows:
                old_id = str(old["assertion_id"])
                superseded_ids.append(old_id)
                await tx_conn.execute(
                    """
                    UPDATE owner_assertions
                    SET status = 'superseded', superseded_by = ?, updated_at = ?
                    WHERE assertion_id = ?
                    """,
                    (assertion_id, now_ep, old_id),
                )
                if str(old["desired_value"]).strip() != val:
                    cid = f"cnf_{uuid.uuid4().hex[:16]}"
                    await tx_conn.execute(
                        """
                        INSERT INTO memory_conflicts (
                            conflict_id, conflict_key, entity_id, subject, period, day_type,
                            left_layer, left_id, left_value, left_provenance,
                            right_layer, right_id, right_value, right_provenance,
                            status, resolution_note, resolved_by, detected_at, updated_at, resolved_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'owner_assertion', ?, ?, ?, 'owner_assertion', ?, ?, ?,
                                  'resolved_keep_right', 'superseded_by_newer_owner_assertion', ?, ?, ?, ?)
                        """,
                        (
                            cid,
                            f"assertion:{key}:{old_id}->{assertion_id}",
                            item.entity_id,
                            key,
                            item.period,
                            item.day_type,
                            old_id,
                            str(old["desired_value"]),
                            str(old["provenance_source"]),
                            assertion_id,
                            val,
                            prov,
                            asserted_by,
                            now_ep,
                            now_ep,
                            now_ep,
                        ),
                    )
                    conflicts_logged.append(cid)

            # 3. Check if an active learned habit in semantic_memories conflicts with this owner assertion
            if item.entity_id:
                async with tx_conn.execute(
                    """
                    SELECT mem_key, content, source, metadata_json
                    FROM semantic_memories
                    WHERE active = 1 AND category = 'learned_habit' AND subject = ?
                    """,
                    (item.entity_id,),
                ) as cur:
                    habit_rows = [dict(r) for r in await cur.fetchall()]
                for hr in habit_rows:
                    try:
                        meta = json.loads(hr.get("metadata_json") or "{}")
                    except Exception:
                        meta = {}
                    pref_st = str(meta.get("preferred_state") or "").strip()
                    h_period = str(meta.get("period") or "").strip()
                    if item.period and h_period and item.period != h_period:
                        continue
                    if pref_st and pref_st != val:
                        ckey = f"assertion_vs_habit:{key}:{hr['mem_key']}"
                        cid = f"cnf_{uuid.uuid4().hex[:16]}"
                        await tx_conn.execute(
                            """
                            INSERT INTO memory_conflicts (
                                conflict_id, conflict_key, entity_id, subject, period, day_type,
                                left_layer, left_id, left_value, left_provenance,
                                right_layer, right_id, right_value, right_provenance,
                                status, resolution_note, resolved_by, detected_at, updated_at, resolved_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'semantic_habit', ?, ?, ?, 'owner_assertion', ?, ?, ?,
                                      'open', NULL, NULL, ?, ?, NULL)
                            ON CONFLICT(conflict_key) WHERE status = 'open' DO UPDATE SET
                                right_id = excluded.right_id,
                                right_value = excluded.right_value,
                                right_provenance = excluded.right_provenance,
                                updated_at = excluded.updated_at
                            """,
                            (
                                cid,
                                ckey,
                                item.entity_id,
                                key,
                                item.period,
                                item.day_type,
                                str(hr["mem_key"]),
                                pref_st,
                                str(hr.get("source") or "behavioral_distill"),
                                assertion_id,
                                val,
                                prov,
                                now_ep,
                                now_ep,
                            ),
                        )
                        conflicts_logged.append(cid)

            # 4. Insert the new active owner assertion
            await tx_conn.execute(
                """
                INSERT INTO owner_assertions (
                    assertion_id, assertion_key, assertion_kind, entity_id, room_id, period, day_type, season,
                    desired_value, provenance_source, asserted_by, auth_method, asserted_at,
                    reason, raw_utterance_summary, ttl_sec, expires_at, status,
                    target_ref_type, target_ref_id, superseded_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, NULL, ?)
                """,
                (
                    assertion_id,
                    key,
                    kind,
                    item.entity_id,
                    item.room_id,
                    item.period,
                    item.day_type,
                    item.season,
                    val,
                    prov,
                    asserted_by,
                    auth_method,
                    now_ep,
                    item.reason or "",
                    item.raw_utterance_summary,
                    ttl_val,
                    expires_at,
                    item.target_ref_type,
                    item.target_ref_id,
                    now_ep,
                ),
            )
            return "commit", {
                "status": "created",
                "assertion_id": assertion_id,
                "assertion_key": key,
                "assertion_kind": kind,
                "superseded_ids": superseded_ids,
                "conflicts_logged": conflicts_logged,
                "expires_at": expires_at,
            }

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "assertion_failed", "error_code": str(res.get("error_code") or res["outcome"])}

    async def revoke_assertion(
        self,
        assertion_id: str,
        *,
        caller_principal: AuthPrincipal | None,
        now_ts: Any,
        reason: str = "",
    ) -> dict[str, Any]:
        """Revoke an active owner assertion without deleting its audit record."""
        revoked_by, _ = verify_owner_assertion_principal(caller_principal, assertion_kind=None)
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            cur = await tx_conn.execute(
                """
                UPDATE owner_assertions
                SET status = 'revoked',
                    reason = CASE WHEN length(trim(?)) > 0 THEN ? ELSE reason END,
                    updated_at = ?
                WHERE assertion_id = ? AND status = 'active'
                """,
                (reason, reason, now_ep, assertion_id),
            )
            if int(cur.rowcount or 0) == 0:
                return "commit", {"status": "not_found_or_inactive", "assertion_id": assertion_id, "revoked": False}
            return "commit", {"status": "revoked", "assertion_id": assertion_id, "revoked_by": revoked_by, "revoked": True}

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "revoke_failed", "revoked": False, "error_code": str(res.get("error_code") or res["outcome"])}

    async def revoke_assertion_by_key(
        self,
        assertion_key: str,
        *,
        caller_principal: AuthPrincipal | None,
        now_ts: Any,
        reason: str = "",
    ) -> dict[str, Any]:
        """Revoke the active owner assertion matching assertion_key without deleting history."""
        key = (assertion_key or "").strip()
        if not key:
            raise InvalidOwnerAssertionError("assertion_key_required")
        revoked_by, _ = verify_owner_assertion_principal(caller_principal, assertion_kind="habit_edit")
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                """
                SELECT assertion_id, status
                FROM owner_assertions
                WHERE assertion_key = ?
                ORDER BY asserted_at DESC, assertion_id DESC
                """,
                (key,),
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
            if not rows:
                return "commit", {"status": "not_found", "assertion_key": key, "revoked": False}

            active_row = next((r for r in rows if str(r["status"]) == "active"), None)
            if active_row is None:
                return "commit", {
                    "status": "already_inactive",
                    "assertion_key": key,
                    "current_status": str(rows[0]["status"]),
                    "revoked": False,
                }

            aid = str(active_row["assertion_id"])
            cur = await tx_conn.execute(
                """
                UPDATE owner_assertions
                SET status = 'revoked',
                    reason = CASE WHEN length(trim(?)) > 0 THEN ? ELSE reason END,
                    updated_at = ?
                WHERE assertion_id = ? AND status = 'active'
                """,
                (reason, reason, now_ep, aid),
            )
            if int(cur.rowcount or 0) == 0:
                return "commit", {"status": "already_inactive", "assertion_key": key, "revoked": False}
            return "commit", {
                "status": "revoked",
                "assertion_id": aid,
                "assertion_key": key,
                "revoked_by": revoked_by,
                "revoked_at": now_ep,
                "revoked": True,
            }

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "revoke_failed", "revoked": False, "error_code": str(res.get("error_code") or res["outcome"])}

    async def resolve_conflict(
        self,
        conflict_id: str,
        *,
        resolution: str,
        caller_principal: AuthPrincipal | None,
        now_ts: Any,
        resolution_note: str = "",
        merged_value: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an open memory_conflicts row with Human Principal verification inside a transaction."""
        res_choice = (resolution or "").strip()
        allowed_resolutions = {"resolved_keep_left", "resolved_keep_right", "resolved_merged", "dismissed"}
        if res_choice not in allowed_resolutions:
            raise InvalidOwnerAssertionError(f"invalid_conflict_resolution:{resolution!r}")

        mv_clean: str | None = None
        if res_choice == "resolved_merged":
            mv_clean = (merged_value or "").strip()
            if not mv_clean or len(mv_clean) > 512:
                raise InvalidOwnerAssertionError("merged_value_required_for_resolved_merged")
        elif merged_value is not None:
            raise InvalidOwnerAssertionError("merged_value_only_allowed_for_resolved_merged")

        resolved_by, _ = verify_owner_assertion_principal(caller_principal, assertion_kind="habit_edit")
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        note_clean = (resolution_note or "").strip()[:500]
        if res_choice == "resolved_merged" and mv_clean is not None:
            persisted_note = json.dumps(
                {
                    "v": MERGED_NOTE_ENVELOPE_VERSION,
                    "merged_value": mv_clean,
                    "resolution_note": note_clean,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            persisted_note = note_clean

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                "SELECT conflict_id, status FROM memory_conflicts WHERE conflict_id = ?",
                (conflict_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return "commit", {"status": "not_found", "conflict_id": conflict_id, "resolved": False}
            if str(row["status"]) != "open":
                return "commit", {
                    "status": "already_resolved",
                    "conflict_id": conflict_id,
                    "current_status": str(row["status"]),
                    "resolved": False,
                }

            cur = await tx_conn.execute(
                """
                UPDATE memory_conflicts
                SET status = ?,
                    resolution_note = ?,
                    resolved_by = ?,
                    resolved_at = ?,
                    updated_at = ?
                WHERE conflict_id = ? AND status = 'open'
                """,
                (res_choice, persisted_note, resolved_by, now_ep, now_ep, conflict_id),
            )
            if int(cur.rowcount or 0) == 0:
                return "commit", {
                    "status": "already_resolved",
                    "conflict_id": conflict_id,
                    "resolved": False,
                }
            payload: dict[str, Any] = {
                "status": res_choice,
                "conflict_id": conflict_id,
                "resolved": True,
                "resolved_by": resolved_by,
                "resolved_at": now_ep,
                "resolution_note": note_clean,
            }
            if mv_clean is not None:
                payload["merged_value"] = mv_clean
            return "commit", payload

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "resolve_failed", "resolved": False, "error_code": str(res.get("error_code") or res["outcome"])}

    async def expire_stale_temporary_assertions(self, *, now_ts: Any) -> dict[str, Any]:
        """Mark expired temporary_preference assertions as status='expired'."""
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            cur = await tx_conn.execute(
                """
                UPDATE owner_assertions
                SET status = 'expired', updated_at = ?
                WHERE assertion_kind = 'temporary_preference' AND status = 'active' AND expires_at <= ?
                """,
                (now_ep, now_ep),
            )
            return "commit", {"status": "expired_swept", "expired_count": int(cur.rowcount or 0)}

        res = await run_tx_retry(self._conn, self._lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "expire_failed", "error_code": str(res.get("error_code") or res["outcome"])}

    async def get_active_assertions(
        self,
        *,
        now_ts: Any,
        entity_id: str | None = None,
        assertion_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return currently effective owner assertions (excludes expired/revoked/superseded)."""
        now_ep, _ = validate_and_normalize_ts(now_ts, label="now_ts")
        sql = """
            SELECT * FROM owner_assertions
            WHERE status = 'active' AND (expires_at IS NULL OR expires_at > ?)
        """
        params: list[Any] = [now_ep]
        if entity_id is not None:
            sql += " AND entity_id = ?"
            params.append(entity_id)
        if assertion_key is not None:
            sql += " AND assertion_key = ?"
            params.append(assertion_key)
        sql += " ORDER BY asserted_at DESC"
        async with self._conn.execute(sql, tuple(params)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_supersession_chain(self, assertion_key: str) -> list[dict[str, Any]]:
        """Return the full historical supersession chain for assertion_key."""
        async with self._conn.execute(
            """
            SELECT assertion_id, assertion_kind, desired_value, status, superseded_by, asserted_by, asserted_at, expires_at
            FROM owner_assertions
            WHERE assertion_key = ?
            ORDER BY asserted_at ASC
            """,
            (assertion_key,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def list_conflicts(self, *, status: str | None = None) -> list[dict[str, Any]]:
        """Return conflict ledger rows (never deleted)."""
        if status is not None:
            async with self._conn.execute(
                "SELECT * FROM memory_conflicts WHERE status = ? ORDER BY detected_at DESC",
                (status,),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        async with self._conn.execute("SELECT * FROM memory_conflicts ORDER BY detected_at DESC") as cur:
            return [dict(r) for r in await cur.fetchall()]
