"""Phase E — Family Intelligence & Strict Personal/Shared Permission Isolation."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from house_manager.engines.sqlite_conn import run_tx_retry

logger = logging.getLogger(__name__)

VALID_VISIBILITY = frozenset({"shared_family", "personal"})
VALID_CATEGORIES = frozenset({"schedule", "preference", "chore", "note", "health_reminder"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class FamilyIntelligenceEngine:
    """Manages family shared items vs strict personal member isolation.

    Security invariants:
    - Service Principals can ONLY read `shared_family` items; they NEVER see
      `personal` items and CANNOT create or modify any family/personal item.
    - Human Principals (human_verified=True) can read `shared_family` items plus
      ONLY their own `personal` items (`member_id == principal.subject`).
    - When creating `personal` items, `member_id` is always derived server-side
      from `principal.subject`; caller-supplied `member_id` cannot override it.
    """

    def __init__(self, memory_engine: Any) -> None:
        self.memory_engine = memory_engine
        self._initialized = False

    async def initialize(self) -> None:
        if self._initialized:
            return
        conn = getattr(self.memory_engine, "_conn", None)
        lock = getattr(self.memory_engine, "_write_lock", None)
        if conn is None or lock is None:
            return
        async with lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS family_items (
                    item_id TEXT PRIMARY KEY,
                    member_id TEXT,
                    visibility TEXT NOT NULL CHECK(visibility IN ('shared_family', 'personal')),
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_by_principal TEXT NOT NULL,
                    created_by_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_family_items_vis_member
                    ON family_items(visibility, member_id, updated_at);
                """
            )
            await conn.commit()
        self._initialized = True

    @staticmethod
    def _is_verified_human(principal: Any) -> bool:
        if principal is None:
            return False
        kind = str(getattr(principal, "principal_kind", getattr(principal, "principal_type", "")) or "").lower()
        ident = str(getattr(principal, "human_id", None) or getattr(principal, "principal_id", None) or getattr(principal, "subject", "") or "").strip()
        return kind == "human" and bool(getattr(principal, "human_verified", False)) and bool(ident)

    @staticmethod
    def _principal_subject(principal: Any) -> str:
        return str(
            getattr(principal, "human_id", None)
            or getattr(principal, "principal_id", None)
            or getattr(principal, "subject", "")
            or ""
        ).strip()

    async def create_item(
        self,
        principal: Any,
        *,
        visibility: str,
        category: str,
        title: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a shared_family or personal item (Human Principal only)."""
        await self.initialize()
        if not self._is_verified_human(principal):
            raise PermissionError("human_principal_required")
        vis = str(visibility or "").strip().lower()
        if vis not in VALID_VISIBILITY:
            raise ValueError(f"Invalid visibility: {visibility!r}")
        cat = str(category or "").strip().lower()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category: {category!r}")
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title must not be empty")

        subject = self._principal_subject(principal)
        member_id = subject if vis == "personal" else None
        item_id = f"fam_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        payload_dict = dict(payload or {})

        conn = getattr(self.memory_engine, "_conn", None)
        lock = getattr(self.memory_engine, "_write_lock", None)
        if conn is None or lock is None:
            raise RuntimeError("memory_engine_not_initialized")

        async def _tx(c: Any) -> tuple[str, dict[str, Any]]:
            await c.execute(
                """
                INSERT INTO family_items (
                    item_id, member_id, visibility, category, title,
                    payload_json, created_by_principal, created_by_type,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    member_id,
                    vis,
                    cat,
                    clean_title[:240],
                    json.dumps(payload_dict, ensure_ascii=False),
                    subject,
                    "human",
                    now,
                    now,
                ),
            )
            return ("commit", {"item_id": item_id})

        res = await run_tx_retry(conn, lock, _tx)
        if res.get("outcome") != "committed":
            raise RuntimeError(f"Failed to persist family item: {res.get('error_code')}")

        return {
            "item_id": item_id,
            "member_id": member_id,
            "visibility": vis,
            "category": cat,
            "title": clean_title[:240],
            "payload": payload_dict,
            "created_by_principal": subject,
            "created_by_type": "human",
            "created_at": now,
            "updated_at": now,
        }

    async def list_items(
        self,
        principal: Any,
        *,
        category: str | None = None,
        visibility: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List items visible to the authenticated principal without cross-member leakage."""
        await self.initialize()
        if principal is None:
            raise PermissionError("authentication_required")
        is_human = self._is_verified_human(principal)
        subject = self._principal_subject(principal)

        eff_limit = max(1, min(int(limit or 50), 100))
        where = []
        params: list[Any] = []

        if is_human:
            if visibility == "personal":
                where.append("(visibility = 'personal' AND member_id = ?)")
                params.append(subject)
            elif visibility == "shared_family":
                where.append("visibility = 'shared_family'")
            else:
                where.append("(visibility = 'shared_family' OR (visibility = 'personal' AND member_id = ?))")
                params.append(subject)
        else:
            if visibility == "personal":
                return {
                    "items": [],
                    "count": 0,
                    "scope_applied": "shared_family_only",
                    "isolation_enforced": True,
                }
            where.append("visibility = 'shared_family'")

        if category:
            cat = str(category).strip().lower()
            if cat not in VALID_CATEGORIES:
                raise ValueError(f"Invalid category: {category!r}")
            where.append("category = ?")
            params.append(cat)

        sql = (
            "SELECT item_id, member_id, visibility, category, title, payload_json, "
            "created_by_principal, created_by_type, created_at, updated_at "
            "FROM family_items WHERE " + " AND ".join(where) +
            " ORDER BY updated_at DESC LIMIT ?"
        )
        params.append(eff_limit)

        conn = getattr(self.memory_engine, "_conn", None)
        if conn is None:
            raise RuntimeError("memory_engine_not_initialized")
        async with conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()

        items = []
        for r in rows:
            try:
                payload_obj = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload_obj = {}
            items.append(
                {
                    "item_id": r["item_id"],
                    "member_id": r["member_id"],
                    "visibility": r["visibility"],
                    "category": r["category"],
                    "title": r["title"],
                    "payload": payload_obj,
                    "created_by_type": r["created_by_type"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )

        return {
            "items": items,
            "count": len(items),
            "scope_applied": "human_self_plus_shared" if is_human else "shared_family_only",
            "isolation_enforced": True,
        }
