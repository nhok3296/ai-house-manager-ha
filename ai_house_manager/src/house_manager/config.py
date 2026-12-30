"""Configuration loader combining .env, HA Add-on Supervisor env, and YAML files."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parents[2]


class EnvSettings(BaseSettings):
    """Environment-backed secrets and runtime overrides."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ha_url: str = Field(default="", alias="HA_URL")
    ha_token: str = Field(default="", alias="HA_TOKEN")

    llm_provider: str = Field(default="9router", alias="LLM_PROVIDER")
    llm_fallback_provider: str = Field(default="ollama", alias="LLM_FALLBACK_PROVIDER")

    ninerouter_base_url: str = Field(default="http://127.0.0.1:20128/v1", alias="NINEROUTER_BASE_URL")
    ninerouter_api_key: str = Field(default="", alias="NINEROUTER_API_KEY")
    ninerouter_model: str = Field(default="", alias="NINEROUTER_MODEL")
    ninerouter_vision_model: str = Field(default="", alias="NINEROUTER_VISION_MODEL")

    ai_proxy_base_url: str = Field(default="http://homeassistant.local:1236/v1", alias="AI_PROXY_BASE_URL")
    ai_proxy_api_key: str = Field(default="", alias="AI_PROXY_API_KEY")
    ai_proxy_model: str = Field(default="auto-ai", alias="AI_PROXY_MODEL")
    ai_proxy_vision_model: str = Field(default="auto-vision", alias="AI_PROXY_VISION_MODEL")

    ollama_base_url: str = Field(default="http://127.0.0.1:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen2.5:7b", alias="OLLAMA_MODEL")
    ollama_vision_model: str = Field(default="", alias="OLLAMA_VISION_MODEL")

    app_host: str = Field(default="127.0.0.1", alias="APP_HOST")
    app_port: int = Field(default=8765, alias="APP_PORT")
    api_secret_token: str = Field(default="", alias="API_SECRET_TOKEN")
    orchestrator_mode: str = Field(default="", alias="ORCHESTRATOR_MODE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    db_path: str = Field(default="data/house_manager.db", alias="DB_PATH")
    config_dir: str = Field(default="", alias="CONFIG_DIR")
    log_dir: str = Field(default="", alias="LOG_DIR")
    zalo_enabled: str = Field(default="", alias="ZALO_ENABLED")


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML file safely, returning an empty dict if missing."""
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


class AppConfig:
    """Unified configuration object for the orchestrator (Windows Desktop & HA Add-on)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or BASE_DIR
        self.env = EnvSettings()
        # Automatic Home Assistant Add-on Supervisor integration when HA_TOKEN is omitted
        sup_token = os.getenv("SUPERVISOR_TOKEN", "").strip()
        if sup_token and not self.env.ha_token:
            self.env.ha_token = sup_token
        if not self.env.ha_url:
            self.env.ha_url = "http://supervisor/core" if sup_token else "http://homeassistant.local:8123"
        if self.env.llm_fallback_provider.strip().lower() in ("none", "off", "false"):
            self.env.llm_fallback_provider = ""

        cfg_dir = self.config_dir
        self.settings = load_yaml(cfg_dir / "settings.yaml")
        self._merge_owner_ha_user_ids_env()
        self._merge_zalo_chat_ids_env()
        self.policies = load_yaml(cfg_dir / "policies.yaml")
        self.entities = load_yaml(cfg_dir / "entities.yaml")
        self.house_profile = load_yaml(cfg_dir / "house_profile.yaml")

    def _merge_owner_ha_user_ids_env(self) -> None:
        raw_env = os.getenv("OWNER_HA_USER_IDS", "").strip()
        prov = self.settings.get("provenance")
        if not isinstance(prov, dict):
            prov = {}
            self.settings["provenance"] = prov
        if self.is_ha_addon and "trust_ingress_user_header" not in prov:
            prov["trust_ingress_user_header"] = True
        if not raw_env:
            return
        parsed: list[str] = []
        try:
            loaded = json.loads(raw_env) if raw_env.startswith("[") else raw_env.split(",")
            if isinstance(loaded, list):
                parsed = [str(x).strip() for x in loaded if isinstance(x, str) and str(x).strip()]
        except Exception:
            parsed = [x.strip() for x in raw_env.split(",") if x.strip()]
        if not parsed:
            return
        existing = prov.get("owner_ha_user_ids")
        merged = [str(x).strip() for x in existing if isinstance(x, str) and str(x).strip()] if isinstance(existing, list) else []
        for uid in parsed:
            if uid not in merged:
                merged.append(uid)
        prov["owner_ha_user_ids"] = merged
        prov["trust_ingress_user_header"] = True

    def _merge_zalo_chat_ids_env(self) -> None:
        notif = self.settings.get("notifications")
        if not isinstance(notif, dict):
            notif = {}
            self.settings["notifications"] = notif
        for env_key, cfg_key in (
            ("ZALO_ALLOWED_CHAT_IDS", "zalo_allowed_chat_ids"),
            ("ZALO_OWNER_CHAT_IDS", "zalo_owner_chat_ids"),
        ):
            raw_env = os.getenv(env_key, "").strip()
            if not raw_env:
                continue
            try:
                loaded = json.loads(raw_env) if raw_env.startswith("[") else raw_env.split(",")
                parsed = [str(x).strip() for x in loaded if isinstance(x, str) and str(x).strip()] if isinstance(loaded, list) else []
            except Exception:
                parsed = [x.strip() for x in raw_env.split(",") if x.strip()]
            if not parsed:
                continue
            existing = notif.get(cfg_key)
            merged = [str(x).strip() for x in existing if isinstance(x, str) and str(x).strip()] if isinstance(existing, list) else []
            for cid in parsed:
                if cid not in merged:
                    merged.append(cid)
            notif[cfg_key] = merged

    @property
    def is_ha_addon(self) -> bool:
        return bool(os.getenv("SUPERVISOR_TOKEN") or os.getenv("HA_ADDON"))

    @property
    def config_dir(self) -> Path:
        if self.env.config_dir:
            p = Path(self.env.config_dir)
            return p if p.is_absolute() else (self.base_dir / p)
        return self.base_dir / "config"

    @property
    def log_dir(self) -> Path:
        if self.env.log_dir:
            p = Path(self.env.log_dir)
            return p if p.is_absolute() else (self.base_dir / p)
        return self.base_dir / "logs"

    @property
    def db_file(self) -> Path:
        p = Path(self.env.db_path)
        return p if p.is_absolute() else (self.base_dir / p)

    @property
    def mode(self) -> str:
        return self.env.orchestrator_mode or self.settings.get("app", {}).get("default_mode", "readonly")

    def reload_policies(self) -> None:
        self.policies = load_yaml(self.config_dir / "policies.yaml")

    def reload_entities(self) -> None:
        self.entities = load_yaml(self.config_dir / "entities.yaml")
