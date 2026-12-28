"""Governed SQLite connection factory, WAL configuration, transaction ownership & cutoff helpers."""

from __future__ import annotations

import asyncio
import datetime
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

DEFAULT_BUSY_TIMEOUT_MS: int = 5000
MAX_LOCK_ATTEMPTS: int = 3
LOCK_RETRY_BACKOFFS_SEC: tuple[float, ...] = (0.15, 0.40)

MIN_SUPPORTED_EPOCH_UTC: float = 1577836800.0  # 2020-01-01T00:00:00Z
MAX_SUPPORTED_EPOCH_UTC: float = 4102444800.0  # 2100-01-01T00:00:00Z
SEASONAL_RETENTION_MONTHS: int = 16


def _get_vn_tz() -> datetime.tzinfo:
    try:
        return ZoneInfo("Asia/Ho_Chi_Minh")
    except ZoneInfoNotFoundError:
        return datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")


LOGICAL_DAY_TZ: datetime.tzinfo = _get_vn_tz()


class InvalidTimestampError(ValueError):
    """Fail-closed error for invalid, non-finite, naive, or out-of-range timestamps."""


class ForeignTransactionActiveError(RuntimeError):
    """Raised when run_tx_retry() is called on a connection already inside a caller-owned transaction."""


class TransactionOwnershipError(RuntimeError):
    """Raised when an *_in_tx() helper is called without an active caller-owned transaction."""


class TransactionRollbackFailedError(RuntimeError):
    """Raised when rolling back an owned transaction fails or leaves the connection in_transaction."""


class ProductionDatabaseGuardError(RuntimeError):
    """Raised when a test environment attempts to open the production Live DB."""


_PRODUCTION_LIVE_DB_PATH: Path = (Path(__file__).resolve().parents[3] / "data" / "house_manager.db").resolve()


def guard_production_db_path(db_path: str | Path) -> None:
    """Fail-closed guard preventing pytest runs from opening the production Live DB."""
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("AIHM_ALLOW_PROD_DB_IN_TEST") != "1":
        resolved = Path(str(db_path)).resolve()
        if resolved == _PRODUCTION_LIVE_DB_PATH:
            raise ProductionDatabaseGuardError(
                f"Refusing to open production Live DB '{resolved}' during pytest! "
                "Use tmp_path or an isolated DB_PATH."
            )


TxOutcome = Literal["committed", "rolled_back", "retryable_failure"]


class TxResult(TypedDict, total=False):
    outcome: TxOutcome
    attempts: int
    payload: dict[str, Any]
    error_code: str


async def _fetch_pragma_int(conn: aiosqlite.Connection, pragma_name: str) -> int:
    async with conn.execute(f"PRAGMA {pragma_name}") as cur:
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError(f"PRAGMA {pragma_name} returned no row")
    return int(row[0])


async def open_governed_sqlite_connection(
    db_path: str | Path,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    read_only: bool = False,
) -> aiosqlite.Connection:
    """Open an aiosqlite connection with mandatory per-connection PRAGMA verification (fail-closed)."""
    guard_production_db_path(db_path)
    timeout_val = max(1, int(busy_timeout_ms))
    path_str = str(db_path)
    if read_only:
        resolved = Path(path_str).resolve()
        uri = f"file:{resolved.as_posix()}?mode=ro"
        conn = await aiosqlite.connect(uri, uri=True)
    else:
        Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(path_str)

    try:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        if await _fetch_pragma_int(conn, "foreign_keys") != 1:
            raise RuntimeError("PRAGMA foreign_keys verification failed (!= 1)")

        await conn.execute("PRAGMA recursive_triggers = ON")
        if await _fetch_pragma_int(conn, "recursive_triggers") != 1:
            raise RuntimeError("PRAGMA recursive_triggers verification failed (!= 1)")

        await conn.execute(f"PRAGMA busy_timeout = {timeout_val}")
        if await _fetch_pragma_int(conn, "busy_timeout") != timeout_val:
            raise RuntimeError(f"PRAGMA busy_timeout verification failed (!= {timeout_val})")

        if not read_only:
            await conn.execute("PRAGMA synchronous = NORMAL")
        return conn
    except Exception:
        await conn.close()
        raise


async def configure_database_wal_mode(conn: aiosqlite.Connection) -> str:
    """Configure database-file-level WAL journal mode (separated from per-connection PRAGMAs)."""
    async with conn.execute("PRAGMA journal_mode = WAL") as cur:
        row = await cur.fetchone()
    return str(row[0] if row is not None else "")


def is_sqlite_lock_contention(exc: sqlite3.OperationalError) -> bool:
    """Return True ONLY for SQLITE_BUSY (5) and SQLITE_LOCKED (6) (including extended codes)."""
    code = getattr(exc, "sqlite_errorcode", None)
    if type(code) is int:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    msg = str(exc).strip().lower()
    return msg in ("database is locked", "database table is locked", "database schema is locked")


def require_active_tx(conn: aiosqlite.Connection) -> None:
    """Enforce that *_in_tx() helpers are called only inside an active caller-owned transaction."""
    if not conn.in_transaction:
        raise TransactionOwnershipError("in_tx_helper_requires_caller_owned_transaction")


async def run_tx_retry(
    conn: aiosqlite.Connection,
    lock: asyncio.Lock,
    fn: Callable[[aiosqlite.Connection], Awaitable[tuple[Literal["commit", "rollback"], dict[str, Any]]]],
    *,
    lock_err: str = "sqlite_lock_contention",
) -> TxResult:
    """Execute a top-level atomic transaction with bounded lock-contention retry and strict ownership.

    - Never rolls back a pre-existing foreign transaction (`ForeignTransactionActiveError`).
    - Never holds `lock` during backoff `asyncio.sleep`.
    - Only retries `SQLITE_BUSY` / `SQLITE_LOCKED` (up to `MAX_LOCK_ATTEMPTS = 3`).
    - Distinguishes `committed`, `rolled_back`, and `retryable_failure` explicitly.
    """
    for attempt in range(1, MAX_LOCK_ATTEMPTS + 1):
        backoff: float | None = None
        async with lock:
            if conn.in_transaction:
                raise ForeignTransactionActiveError("connection_already_has_foreign_transaction")
            owned_tx = False
            try:
                await conn.execute("BEGIN IMMEDIATE")
                owned_tx = True
                act, payload = await fn(conn)
                if act == "rollback":
                    await conn.execute("ROLLBACK")
                    owned_tx = False
                    return {"outcome": "rolled_back", "attempts": attempt, "payload": payload}
                await conn.execute("COMMIT")
                owned_tx = False
                return {"outcome": "committed", "attempts": attempt, "payload": payload}
            except sqlite3.OperationalError as exc:
                if owned_tx:
                    try:
                        if conn.in_transaction:
                            await conn.execute("ROLLBACK")
                    except Exception as rb_exc:
                        raise TransactionRollbackFailedError("owned_tx_rollback_failed") from rb_exc
                    finally:
                        owned_tx = False
                    if conn.in_transaction:
                        raise TransactionRollbackFailedError("tx_still_active_after_rollback")
                if not is_sqlite_lock_contention(exc):
                    raise
                if attempt < MAX_LOCK_ATTEMPTS:
                    backoff = LOCK_RETRY_BACKOFFS_SEC[attempt - 1]
                else:
                    return {"outcome": "retryable_failure", "attempts": attempt, "error_code": lock_err}
            except Exception:
                if owned_tx:
                    try:
                        if conn.in_transaction:
                            await conn.execute("ROLLBACK")
                    except Exception as rb_exc:
                        raise TransactionRollbackFailedError("owned_tx_rollback_failed") from rb_exc
                    finally:
                        owned_tx = False
                raise
        if backoff is not None:
            await asyncio.sleep(backoff)

    return {"outcome": "retryable_failure", "attempts": MAX_LOCK_ATTEMPTS, "error_code": lock_err}


def validate_and_normalize_ts(ts: object, *, label: str = "ev.ts") -> tuple[float, datetime.datetime]:
    """Accept only finite int/float (excluding bool) or timezone-aware datetime; convert to Asia/Ho_Chi_Minh."""
    if ts is None or isinstance(ts, bool):
        raise InvalidTimestampError(f"{label}_invalid_type:{type(ts).__name__}")
    if type(ts) in (int, float):
        ep = float(ts)
        if not math.isfinite(ep) or not (MIN_SUPPORTED_EPOCH_UTC <= ep <= MAX_SUPPORTED_EPOCH_UTC):
            raise InvalidTimestampError(f"{label}_non_finite_or_out_of_range:{ts!r}")
        dt_vn = datetime.datetime.fromtimestamp(ep, tz=datetime.timezone.utc).astimezone(LOGICAL_DAY_TZ)
        return ep, dt_vn
    if type(ts) is datetime.datetime:
        if ts.tzinfo is None or ts.utcoffset() is None:
            raise InvalidTimestampError(f"{label}_naive_datetime_forbidden")
        ep = ts.astimezone(datetime.timezone.utc).timestamp()
        if not math.isfinite(ep) or not (MIN_SUPPORTED_EPOCH_UTC <= ep <= MAX_SUPPORTED_EPOCH_UTC):
            raise InvalidTimestampError(f"{label}_out_of_range:{ep}")
        return ep, ts.astimezone(LOGICAL_DAY_TZ)
    raise InvalidTimestampError(f"{label}_unsupported_type:{type(ts).__name__}")


def derive_logical_day_and_period(ts: object) -> tuple[str, str, float]:
    """Derive (logical_day YYYY-MM-DD, period, epoch_utc) strictly in Asia/Ho_Chi_Minh (06:00 boundary)."""
    ep, dt_vn = validate_and_normalize_ts(ts, label="ev.ts")
    if dt_vn.hour < 6:
        return (dt_vn.date() - datetime.timedelta(days=1)).isoformat(), "evening", ep
    if dt_vn.hour < 21:
        return dt_vn.date().isoformat(), "daytime", ep
    return dt_vn.date().isoformat(), "evening", ep


def compute_cutoff_ym_py(ts: object, retention_months: int = SEASONAL_RETENTION_MONTHS) -> tuple[str, str]:
    """Unified 16-month cutoff matching SQLite integer-month arithmetic (floor UTC sec -> +7h -> 06:00)."""
    ep, _ = validate_and_normalize_ts(ts, label="now_ts")
    sec_utc = math.floor(ep)
    dt_vn = datetime.datetime.fromtimestamp(sec_utc, tz=datetime.timezone.utc).astimezone(LOGICAL_DAY_TZ)
    ld = (dt_vn.date() - datetime.timedelta(days=1)) if dt_vn.hour < 6 else dt_vn.date()
    tot = ld.year * 12 + (ld.month - 1) - retention_months
    cy, cm = divmod(tot, 12)
    return ld.isoformat(), f"{cy:04d}-{cm + 1:02d}"
