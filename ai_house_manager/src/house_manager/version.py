"""Single source of truth for running application version and build commit provenance."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

APP_VERSION = "3.1.1"
_FALLBACK_COMMIT = "v3.1.1"
_CACHED_COMMIT: str | None = None


def get_build_commit() -> str:
    """Resolve exact running build commit SHA from env, baked /app/.build_commit, or live git metadata."""
    global _CACHED_COMMIT
    if _CACHED_COMMIT:
        return _CACHED_COMMIT

    for env_key in ("APP_BUILD_COMMIT", "BUILD_COMMIT", "GIT_COMMIT"):
        val = os.getenv(env_key, "").strip()
        if val and val.lower() not in ("unknown", "none"):
            _CACHED_COMMIT = val[:12]
            return _CACHED_COMMIT

    for candidate in (
        Path("/app/.build_commit"),
        Path(__file__).resolve().parents[2] / ".build_commit",
    ):
        try:
            if candidate.exists():
                txt = candidate.read_text(encoding="utf-8").strip()
                if txt and txt.lower() not in ("unknown", "none"):
                    _CACHED_COMMIT = txt[:12]
                    return _CACHED_COMMIT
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
            if out:
                _CACHED_COMMIT = out
                return _CACHED_COMMIT
    except Exception:
        pass

    _CACHED_COMMIT = _FALLBACK_COMMIT
    return _CACHED_COMMIT


def get_build_info(
    *,
    db_path: str | Path | None = None,
    config_dir: str | Path | None = None,
    is_ha_addon: bool | None = None,
) -> dict[str, Any]:
    """Return runtime provenance metadata to prove which exact version & database are running."""
    info: dict[str, Any] = {
        "version": APP_VERSION,
        "commit_sha": get_build_commit(),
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
