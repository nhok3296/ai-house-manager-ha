"""Single source of truth for running application version and build commit provenance."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

APP_VERSION = "4.3.11"
_FALLBACK_COMMIT = "unknown"
_CACHED_COMMIT: str | None = None
_CACHED_BUILD_SOURCE: str | None = None
_CACHED_BUILD_TIME: str | None = None


def _is_valid_commit_value(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return False
    low = s.lower()
    if low in ("unknown", "none", f"v{APP_VERSION.lower()}", APP_VERSION.lower()):
        return False
    if re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+].+)?", low):
        return False
    return True


def _resolve_build_commit_and_source(*, use_cache: bool = True) -> tuple[str, str]:
    """Resolve exact running build commit SHA and its source without ever faking a version tag as SHA."""
    global _CACHED_COMMIT, _CACHED_BUILD_SOURCE
    if use_cache and _CACHED_COMMIT is not None and _CACHED_BUILD_SOURCE is not None:
        return _CACHED_COMMIT, _CACHED_BUILD_SOURCE

    for env_key in ("APP_BUILD_COMMIT", "BUILD_COMMIT", "GIT_COMMIT"):
        val = os.getenv(env_key, "").strip()
        if _is_valid_commit_value(val):
            _CACHED_COMMIT = val[:12]
            _CACHED_BUILD_SOURCE = os.getenv("APP_BUILD_SOURCE", "").strip() or f"env:{env_key}"
            return _CACHED_COMMIT, _CACHED_BUILD_SOURCE

    for candidate in (
        Path("/app/.build_commit"),
        Path(__file__).resolve().parents[2] / ".build_commit",
    ):
        try:
            if candidate.exists():
                txt = candidate.read_text(encoding="utf-8").strip()
                if _is_valid_commit_value(txt):
                    _CACHED_COMMIT = txt[:12]
                    _CACHED_BUILD_SOURCE = os.getenv("APP_BUILD_SOURCE", "").strip() or f"file:{candidate.name}"
                    return _CACHED_COMMIT, _CACHED_BUILD_SOURCE
        except Exception:
            pass

    try:
        repo_root = Path(__file__).resolve().parents[3]
        if (repo_root / ".git").exists():
            out = subprocess.check_output(
                ["git", "-C", str(repo_root), "rev-parse", "--short=12", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            if _is_valid_commit_value(out):
                _CACHED_COMMIT = out
                _CACHED_BUILD_SOURCE = "git_repo"
                return _CACHED_COMMIT, _CACHED_BUILD_SOURCE
    except Exception:
        pass

    explicit_src = os.getenv("APP_BUILD_SOURCE", "").strip() or os.getenv("BUILD_SOURCE", "").strip()
    if not explicit_src:
        for src_cand in (
            Path("/app/.build_source"),
            Path(__file__).resolve().parents[2] / ".build_source",
        ):
            try:
                if src_cand.exists():
                    s_txt = src_cand.read_text(encoding="utf-8").strip()
                    if s_txt and s_txt.lower() not in ("unknown", "none"):
                        explicit_src = s_txt
                        break
            except Exception:
                pass
    if not explicit_src and (os.getenv("SUPERVISOR_TOKEN") or os.getenv("HA_ADDON")):
        explicit_src = "ha_addon_local_build"

    _CACHED_COMMIT = _FALLBACK_COMMIT
    _CACHED_BUILD_SOURCE = explicit_src or "unknown"
    return _CACHED_COMMIT, _CACHED_BUILD_SOURCE


def get_build_commit() -> str:
    """Resolve exact running build commit SHA from env, baked /app/.build_commit, or live git metadata."""
    commit, _ = _resolve_build_commit_and_source()
    return commit


def get_build_source() -> str:
    """Return where the running build originated (e.g. git_repo, env:BUILD_COMMIT, ha_addon_local_build, unknown)."""
    _, src = _resolve_build_commit_and_source()
    return src


def get_build_time() -> str:
    """Return UTC build timestamp from env or baked /app/.build_time, else 'unknown'."""
    global _CACHED_BUILD_TIME
    if _CACHED_BUILD_TIME is not None:
        return _CACHED_BUILD_TIME

    for env_key in ("APP_BUILD_TIME", "BUILD_TIME"):
        val = os.getenv(env_key, "").strip()
        if val and val.lower() not in ("unknown", "none"):
            _CACHED_BUILD_TIME = val
            return _CACHED_BUILD_TIME

    for candidate in (
        Path("/app/.build_time"),
        Path(__file__).resolve().parents[2] / ".build_time",
    ):
        try:
            if candidate.exists():
                txt = candidate.read_text(encoding="utf-8").strip()
                if txt and txt.lower() not in ("unknown", "none"):
                    _CACHED_BUILD_TIME = txt
                    return _CACHED_BUILD_TIME
        except Exception:
            pass

    _CACHED_BUILD_TIME = "unknown"
    return _CACHED_BUILD_TIME


def get_build_info(
    *,
    db_path: str | Path | None = None,
    config_dir: str | Path | None = None,
    is_ha_addon: bool | None = None,
) -> dict[str, Any]:
    """Return runtime provenance metadata to prove which exact version & database are running."""
    commit_sha, build_source = _resolve_build_commit_and_source()
    info: dict[str, Any] = {
        "version": APP_VERSION,
        "commit_sha": commit_sha,
        "build_time": get_build_time(),
        "build_source": build_source,
        "pid": os.getpid(),
        "is_ha_addon": bool(
            is_ha_addon
            if is_ha_addon is not None
            else (os.getenv("SUPERVISOR_TOKEN") or os.getenv("HA_ADDON"))
        ),
    }
    if db_path is not None:
        info["db_path"] = str(db_path)
    if config_dir is not None:
        info["config_dir"] = str(config_dir)
    return info
