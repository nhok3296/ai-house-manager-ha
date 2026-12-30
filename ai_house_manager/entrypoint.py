"""Home Assistant Add-on entrypoint: loads /data/options.json, seeds /data/config, starts uvicorn."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path


def _load_options(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[entrypoint] Warning: could not parse {path}: {exc}", file=sys.stderr)
        return {}


def _seed_persistent_config(default_dir: Path, data_cfg_dir: Path) -> None:
    data_cfg_dir.mkdir(parents=True, exist_ok=True)
    if not default_dir.exists():
        return
    for src in default_dir.glob("*.yaml"):
        dst = data_cfg_dir / src.name
        if not dst.exists():
            shutil.copy2(src, dst)
            print(f"[entrypoint] Seeded default config: {dst}")


def main() -> None:
    data_dir = Path(os.getenv("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir = data_dir / "config"
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    _seed_persistent_config(Path("/app/default_config"), cfg_dir)

    opts = _load_options(data_dir / "options.json")

    tz = str(opts.get("timezone") or os.getenv("TZ") or "Asia/Ho_Chi_Minh").strip()
    os.environ["TZ"] = tz
    try:
        import time as _time

        if hasattr(_time, "tzset"):
            _time.tzset()
    except Exception:
        pass

    os.environ["HA_ADDON"] = "1"
    os.environ["CONFIG_DIR"] = str(cfg_dir)
    os.environ["LOG_DIR"] = str(log_dir)
    os.environ["DB_PATH"] = str(data_dir / "house_manager.db")
    os.environ["APP_HOST"] = "0.0.0.0"
    os.environ["APP_PORT"] = "8765"

    # Home Assistant connection: prefer Supervisor internal proxy unless overridden
    ha_url_override = str(opts.get("ha_url_override") or "").strip()
    ha_token_override = str(opts.get("ha_token_override") or "").strip()
    if ha_url_override:
        os.environ["HA_URL"] = ha_url_override
    elif os.getenv("SUPERVISOR_TOKEN"):
        os.environ["HA_URL"] = "http://supervisor/core"

    if ha_token_override:
        os.environ["HA_TOKEN"] = ha_token_override
    elif os.getenv("SUPERVISOR_TOKEN"):
        os.environ["HA_TOKEN"] = os.environ["SUPERVISOR_TOKEN"]

    def _set_opt(env_key: str, opt_key: str, default: str = "") -> None:
        val = opts.get(opt_key)
        if val is None:
            if default and not os.getenv(env_key):
                os.environ[env_key] = default
            return
        if isinstance(val, bool):
            os.environ[env_key] = "true" if val else "false"
        else:
            s = str(val).strip()
            if s or env_key not in os.environ:
                os.environ[env_key] = s

    _set_opt("ORCHESTRATOR_MODE", "mode", "readonly")
    _set_opt("LLM_PROVIDER", "llm_provider", "9router")
    fb = str(opts.get("llm_fallback_provider") or "").strip()
    os.environ["LLM_FALLBACK_PROVIDER"] = "" if fb.lower() in ("none", "off", "false") else fb

    _set_opt("NINEROUTER_BASE_URL", "ninerouter_base_url", "http://homeassistant.local:20128/v1")
    _set_opt("NINEROUTER_API_KEY", "ninerouter_api_key", "")
    _set_opt("NINEROUTER_MODEL", "ninerouter_model", "auto")
    _set_opt("NINEROUTER_VISION_MODEL", "ninerouter_vision_model", "auto")

    _set_opt("AI_PROXY_BASE_URL", "ai_proxy_base_url", "http://homeassistant.local:1236/v1")
    _set_opt("AI_PROXY_API_KEY", "ai_proxy_api_key", "")
    _set_opt("AI_PROXY_MODEL", "ai_proxy_model", "auto-ai")
    _set_opt("AI_PROXY_VISION_MODEL", "ai_proxy_vision_model", "auto-vision")

    _set_opt("OLLAMA_BASE_URL", "ollama_base_url", "")
    _set_opt("OLLAMA_MODEL", "ollama_model", "qwen2.5:7b")
    _set_opt("OLLAMA_VISION_MODEL", "ollama_vision_model", "")

    _set_opt("ZALO_ENABLED", "zalo_enabled", "true")
    for env_k, opt_k in (
        ("OWNER_HA_USER_IDS", "owner_ha_user_ids"),
        ("ZALO_ALLOWED_CHAT_IDS", "zalo_allowed_chat_ids"),
        ("ZALO_OWNER_CHAT_IDS", "zalo_owner_chat_ids"),
    ):
        raw_list = opts.get(opt_k)
        if isinstance(raw_list, list):
            clean_list = [str(x).strip() for x in raw_list if isinstance(x, str) and str(x).strip()]
            os.environ[env_k] = json.dumps(clean_list)
    _set_opt("API_SECRET_TOKEN", "api_secret_token", "")
    _set_opt("LOG_LEVEL", "log_level", "INFO")

    # Validate required configs & HA authentication before starting uvicorn
    missing_cfg = [f for f in ("settings.yaml", "policies.yaml") if not (cfg_dir / f).exists()]
    if missing_cfg:
        print(f"[entrypoint] ERROR: Missing required config files in {cfg_dir}: {missing_cfg}", file=sys.stderr, flush=True)
        sys.exit(1)
    if not os.environ.get("HA_TOKEN") or not os.environ.get("HA_URL"):
        print(
            "[entrypoint] ERROR: Missing HA authentication (SUPERVISOR_TOKEN or ha_url_override/ha_token_override).",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)

    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
        from house_manager.version import APP_VERSION, get_build_commit

        ver_str, commit_str = APP_VERSION, get_build_commit()
    except Exception:
        ver_str, commit_str = "4.2.7", "unknown"

    print(
        f"[entrypoint] Starting AI House Manager v{ver_str} (commit={commit_str}, pid={os.getpid()}, "
        f"mode={os.environ.get('ORCHESTRATOR_MODE')}, db={os.environ.get('DB_PATH')}, "
        f"config_dir={os.environ.get('CONFIG_DIR')}, ha={os.environ.get('HA_URL')}, "
        f"llm={os.environ.get('LLM_PROVIDER')}, fallback={os.environ.get('LLM_FALLBACK_PROVIDER') or 'none'}, tz={tz})",
        flush=True,
    )

    import uvicorn

    uvicorn.run(
        "house_manager.main:app",
        host="0.0.0.0",
        port=8765,
        proxy_headers=False,
        log_level=os.environ.get("LOG_LEVEL", "INFO").lower(),
    )


if __name__ == "__main__":
    main()
