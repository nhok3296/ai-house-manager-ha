"""AI Brain: 9Router + AI Proxy Router + Ollama reasoning & Vision engine."""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from house_manager.engines.policy_engine import ProposedAction

logger = logging.getLogger(__name__)

# Reject/sanitize CJK, Cyrillic, Thai, Arabic, Devanagari, Lao, Khmer, Myanmar leaks from multilingual fallback LLMs
_FOREIGN_SCRIPT_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0e00-\u0e7f\u0e80-\u0eff\u0600-\u06ff\u0900-\u097f\u1780-\u17ff\u1000-\u109f]"
)
_VIETNAMESE_DIACRITIC_RE = re.compile(
    r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)

QUOTA_ERROR_KEYWORDS = (
    "quota",
    "insufficient_quota",
    "rate_limit",
    "rate limit",
    "too many requests",
    "credit",
    "billing",
    "exhausted",
    "resource_exhausted",
    "resource exhausted",
    "out of token",
    "token limit",
    "payment required",
    "usage limit",
    "overloaded",
    "capacity",
    "monthly_request_limit",
    "you have reached the limit",
    "reached the limit",
    "[402]",
    "[429]",
)


@dataclass
class VisionVerificationResult:
    """Structured result from AI Vision verification of camera snapshots."""

    camera_key: str
    verified: bool
    has_real_person: bool
    suspicious: bool
    confidence: float
    activity: str
    reason: str
    provider_used: str = ""
    model_used: str = ""
    used_fallback: bool = False
    error: str | None = None

    def should_alert(self, min_confidence: float = 0.72) -> bool:
        return (
            self.verified
            and self.has_real_person
            and self.suspicious
            and self.confidence >= min_confidence
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_key": self.camera_key,
            "verified": self.verified,
            "has_real_person": self.has_real_person,
            "suspicious": self.suspicious,
            "confidence": self.confidence,
            "activity": self.activity,
            "reason": self.reason,
            "provider_used": self.provider_used,
            "model_used": self.model_used,
            "used_fallback": self.used_fallback,
            "error": self.error,
        }


@dataclass
class AIPlan:
    """Structured output from the AI Brain."""

    manager: str
    summary: str
    risk_level: str = "low"  # low | medium | high | critical
    no_action_needed: bool = True
    conflicts: list[str] = field(default_factory=list)
    actions: list[ProposedAction] = field(default_factory=list)
    raw_response: str = ""
    error: str | None = None
    provider_used: str = ""
    model_used: str = ""
    used_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "manager": self.manager,
            "summary": self.summary,
            "risk_level": self.risk_level,
            "no_action_needed": self.no_action_needed,
            "conflicts": self.conflicts,
            "actions": [
                {
                    "domain": a.domain,
                    "service": a.service,
                    "entity_id": a.entity_id,
                    "data": a.data,
                    "reason": a.reason,
                    "expected_state": a.expected_state,
                }
                for a in self.actions
            ],
            "provider_used": self.provider_used,
            "model_used": self.model_used,
            "used_fallback": self.used_fallback,
            "error": self.error,
        }


AI_PROXY_DEFAULT_ALIASES: tuple[str, ...] = (
    "auto-ai",
    "auto-fast",
    "auto-smart",
    "auto-cheap",
    "auto-free",
    "auto-vision",
)


class AIBrain:
    """Handles LLM inference with 9Router, AI Proxy Router, and automatic backup on quota/error."""

    def __init__(
        self,
        provider: str = "9router",
        fallback_provider: str = "ollama",
        ninerouter_base_url: str = "http://127.0.0.1:20128/v1",
        ninerouter_api_key: str = "",
        ninerouter_model: str = "auto",
        ninerouter_vision_model: str = "auto",
        ninerouter_pool_cfg: dict[str, Any] | None = None,
        ai_proxy_base_url: str = "http://homeassistant.local:1236/v1",
        ai_proxy_api_key: str = "",
        ai_proxy_model: str = "auto-ai",
        ai_proxy_vision_model: str = "auto-vision",
        ollama_base_url: str = "http://127.0.0.1:11434",
        ollama_model: str = "qwen2.5:7b",
        ollama_vision_model: str = "",
        timeout_sec: float = 120.0,
        primary_remote_timeout_sec: float = 35.0,
        temperature: float = 0.1,
        max_tokens: int = 800,
        fallback_cooldown_sec: float = 300.0,
    ) -> None:
        self.provider = provider.lower().strip()
        self.fallback_provider = fallback_provider.lower().strip() if fallback_provider else ""

        self.ninerouter_base_url = ninerouter_base_url.rstrip("/")
        self.ninerouter_api_key = ninerouter_api_key
        self.ninerouter_model = ninerouter_model
        self.ninerouter_vision_model = ninerouter_vision_model
        pool_cfg = ninerouter_pool_cfg or {}
        self.ninerouter_text_pool: list[str] = list(
            pool_cfg.get("text_models")
            or [
                "kr/claude-haiku-4.5",
                "oc/deepseek-v4.1-flash-free",
                "gemini/gemini-3.1-flash-lite",
                "kr/deepseek-3.2",
                "kr/claude-sonnet-4.5",
                "oc/mimo-v2.6-flash-free",
                "kr/MiniMax-M2.5",
            ]
        )
        self.ninerouter_vision_pool: list[str] = list(
            pool_cfg.get("vision_models")
            or [
                "kr/claude-haiku-4.5",
                "kr/claude-sonnet-4.5",
                "gemini/gemini-3.1-flash-lite",
            ]
        )
        self.max_attempts_per_call: int = int(pool_cfg.get("max_attempts_per_call", 8))
        self.quota_cooldown_sec: float = float(pool_cfg.get("quota_cooldown_sec", 900))
        self.error_cooldown_sec: float = float(pool_cfg.get("error_cooldown_sec", 300))
        self.invalid_model_cooldown_sec: float = float(pool_cfg.get("invalid_model_cooldown_sec", 3600))

        self.ai_proxy_base_url = ai_proxy_base_url.rstrip("/")
        self.ai_proxy_api_key = ai_proxy_api_key
        self.ai_proxy_model = ai_proxy_model or "auto-ai"
        self.ai_proxy_vision_model = ai_proxy_vision_model or "auto-vision"

        self.ollama_base_url = ollama_base_url.rstrip("/")
        self.ollama_model = ollama_model
        self.ollama_vision_model = ollama_vision_model

        self.timeout_sec = timeout_sec
        self.primary_remote_timeout_sec = primary_remote_timeout_sec
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.fallback_cooldown_sec = fallback_cooldown_sec

        self.consecutive_failures = 0
        self._last_error: str | None = None
        self._fallback_until: float = 0.0
        self._fallback_reason: str | None = None
        self._last_used_provider: str = self.provider
        self._last_used_model: str = self.get_model_for(self.provider)
        self._primary_healthy: bool = False
        self._fallback_healthy: bool = False
        # Per-model rotation cursors and cooldowns: model_id -> (until_ts, reason)
        self._model_cooldowns: dict[str, tuple[float, str]] = {}
        # Per-provider cooldowns: provider -> (until_ts, category, reason)
        self._provider_cooldowns: dict[str, tuple[float, str, str]] = {}
        self._text_rr_index: int = 0
        self._vision_rr_index: int = 0
        self._cached_9r_catalog: set[str] | None = None
        self._cached_9r_catalog_ts: float = 0.0
        self._cached_9r_fail_ts: float = 0.0
        self._http_client: httpx.AsyncClient | None = None
        # Per-provider latency & reliability telemetry
        self._telemetry: dict[str, dict[str, Any]] = {}
        self._last_success_ts: float = 0.0

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6, keepalive_expiry=60.0),
            )
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    def get_model_for(self, provider: str) -> str:
        p = provider.lower()
        if p == "9router":
            m = self.ninerouter_model.strip()
            return "auto (xoay vòng)" if (not m or m.lower() == "auto") else m
        if p == "ai_proxy_router":
            return self.ai_proxy_model.strip() or "auto-ai"
        return self.ollama_model

    @property
    def using_fallback(self) -> bool:
        return bool(
            self.fallback_provider
            and self.fallback_provider != self.provider
            and time.time() < self._fallback_until
        )

    @property
    def active_provider(self) -> str:
        return self.fallback_provider if self.using_fallback else self.provider

    @property
    def active_model(self) -> str:
        return self.get_model_for(self.active_provider)

    @property
    def fallback_reason(self) -> str | None:
        return self._fallback_reason if self.using_fallback else None

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def has_healthy_provider(self) -> bool:
        return bool(self._primary_healthy or self._fallback_healthy)

    def reset_fallback(self) -> None:
        """Immediately allow retrying the primary provider and clear per-model/provider cooldowns."""
        self._fallback_until = 0.0
        self._fallback_reason = None
        self._model_cooldowns.clear()
        self._provider_cooldowns.clear()

    def reload_pool_config(self, pool_cfg: dict[str, Any] | None) -> None:
        """Hot-reload 9Router model pools and cooldown settings from settings.yaml."""
        if not isinstance(pool_cfg, dict):
            return
        if isinstance(pool_cfg.get("text_models"), list) and pool_cfg["text_models"]:
            self.ninerouter_text_pool = [str(m) for m in pool_cfg["text_models"] if str(m).strip()]
        if isinstance(pool_cfg.get("vision_models"), list) and pool_cfg["vision_models"]:
            self.ninerouter_vision_pool = [str(m) for m in pool_cfg["vision_models"] if str(m).strip()]
        if pool_cfg.get("max_attempts_per_call") is not None:
            self.max_attempts_per_call = int(pool_cfg["max_attempts_per_call"])
        if pool_cfg.get("quota_cooldown_sec") is not None:
            self.quota_cooldown_sec = float(pool_cfg["quota_cooldown_sec"])
        if pool_cfg.get("error_cooldown_sec") is not None:
            self.error_cooldown_sec = float(pool_cfg["error_cooldown_sec"])
        if pool_cfg.get("invalid_model_cooldown_sec") is not None:
            self.invalid_model_cooldown_sec = float(pool_cfg["invalid_model_cooldown_sec"])
        self._cached_9r_catalog = None
        self._cached_9r_catalog_ts = 0.0

    def switch_model(
        self,
        provider: str,
        model: str,
        fallback_provider: str | None = None,
    ) -> None:
        self.provider = provider.lower().strip()
        if fallback_provider is not None:
            self.fallback_provider = fallback_provider.lower().strip()
        if self.provider == "9router":
            self.ninerouter_model = model
        elif self.provider == "ai_proxy_router":
            self.ai_proxy_model = model.strip() or "auto-ai"
        else:
            self.ollama_model = model
        self.reset_fallback()
        logger.info(
            "AI Brain switched to primary=%s model=%s (backup=%s)",
            self.provider,
            model,
            self.fallback_provider or "none",
        )

    @staticmethod
    def _mask_secret(secret: str) -> str:
        s = (secret or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return "*" * len(s)
        return f"{s[:4]}...{s[-4:]}"

    def _record_telemetry(self, provider: str, ok: bool, latency_ms: float) -> None:
        p = provider.lower().strip()
        stat = self._telemetry.setdefault(
            p,
            {"calls_ok": 0, "calls_err": 0, "total_ms": 0.0, "last_ms": 0},
        )
        if ok:
            stat["calls_ok"] += 1
            stat["total_ms"] += max(0.0, latency_ms)
            stat["last_ms"] = int(round(latency_ms))
            self._last_success_ts = time.time()
            self._provider_cooldowns.pop(p, None)
            if p == self.provider.lower():
                self._primary_healthy = True
            elif p == self.fallback_provider.lower():
                self._fallback_healthy = True
        else:
            stat["calls_err"] += 1
            if p == self.provider.lower():
                self._primary_healthy = False
            elif p == self.fallback_provider.lower():
                self._fallback_healthy = False

    def _is_provider_cooling(self, provider: str) -> bool:
        p = provider.lower().strip()
        until = self._provider_cooldowns.get(p, (0.0, "", ""))[0]
        if until > 0.0 and time.time() >= until:
            self._provider_cooldowns.pop(p, None)
            return False
        return until > time.time()

    def _classify_error_class(self, exc: Exception) -> tuple[str, float]:
        """Classify exception into canonical error class and appropriate cooldown seconds."""
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code
            body = (exc.response.text or "").lower()
            if code == 402 or any(
                k in body
                for k in (
                    "monthly_request_limit",
                    "you have reached the limit",
                    "reached the limit",
                    "[402]",
                    "insufficient_quota",
                    "payment required",
                    "billing",
                    "quota",
                    "exhausted",
                )
            ):
                return "QUOTA_EXHAUSTED", self.quota_cooldown_sec
            if code == 429 or any(k in body for k in QUOTA_ERROR_KEYWORDS):
                return "RATE_LIMIT", self.quota_cooldown_sec
            if code in (401, 403):
                return "AUTHENTICATION", self.error_cooldown_sec
            if code in (400, 404) and ("invalid model" in body or "not found" in body):
                return "INVALID_RESPONSE", self.invalid_model_cooldown_sec
            if code in (500, 502, 503, 504):
                return "PROVIDER_UNAVAILABLE", self.error_cooldown_sec
            return "PROVIDER_UNAVAILABLE", self.error_cooldown_sec
        if isinstance(exc, httpx.TimeoutException):
            return "TIMEOUT", self.error_cooldown_sec
        if isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
            return "PROVIDER_UNAVAILABLE", self.error_cooldown_sec
        if isinstance(exc, ValueError):
            return "INVALID_RESPONSE", self.error_cooldown_sec
        text = str(exc).lower()
        if any(k in text for k in QUOTA_ERROR_KEYWORDS):
            return "QUOTA_EXHAUSTED", self.quota_cooldown_sec
        return "PROVIDER_UNAVAILABLE", self.error_cooldown_sec

    def _mark_provider_failed(self, provider: str, exc: Exception) -> str:
        from house_manager.engines.audit_logger import get_correlation_id

        p = provider.lower().strip()
        reason = self._classify_failure_reason(p, exc)
        err_class, cd = self._classify_error_class(exc)
        now = time.time()
        self._provider_cooldowns[p] = (now + cd, err_class, reason)
        if p == self.provider.lower():
            self._primary_healthy = False
        elif p == self.fallback_provider.lower():
            self._fallback_healthy = False
        has_backup = bool(self.fallback_provider and self.fallback_provider.lower() != p)
        failover_dest = self.fallback_provider if (p == self.provider.lower() and has_backup) else "none"
        cid = get_correlation_id() or "-"
        logger.warning(
            "Provider '%s' cooldown=%.0fs error_class=%s failover=%s correlation_id=%s: %s",
            p,
            cd,
            err_class,
            failover_dest,
            cid,
            reason,
        )
        return reason

    def get_llm_health_state(self) -> str:
        """Return canonical LLM health state: READY | DEGRADED | UNAVAILABLE."""
        primary_cool = self._is_provider_cooling(self.provider)
        has_backup = bool(self.fallback_provider and self.fallback_provider != self.provider)
        backup_cool = self._is_provider_cooling(self.fallback_provider) if has_backup else True
        if not primary_cool and (self._primary_healthy or (self.consecutive_failures == 0 and not self._provider_cooldowns)):
            return "READY"
        if has_backup and not backup_cool:
            return "DEGRADED"
        if not primary_cool and self.consecutive_failures > 0:
            return "DEGRADED"
        return "UNAVAILABLE"

    def get_provider_configs(self) -> dict[str, dict[str, Any]]:
        """Return safe (masked-secret) connection configs for all 3 providers for the Web UI."""
        return {
            "9router": {
                "base_url": self.ninerouter_base_url,
                "has_api_key": bool(self.ninerouter_api_key),
                "api_key_masked": self._mask_secret(self.ninerouter_api_key),
                "model": self.ninerouter_model or "auto",
                "vision_model": self.ninerouter_vision_model or "auto",
            },
            "ai_proxy_router": {
                "base_url": self.ai_proxy_base_url,
                "has_api_key": bool(self.ai_proxy_api_key),
                "api_key_masked": self._mask_secret(self.ai_proxy_api_key),
                "model": self.ai_proxy_model or "auto-ai",
                "vision_model": self.ai_proxy_vision_model or "auto-vision",
            },
            "ollama": {
                "base_url": self.ollama_base_url,
                "has_api_key": False,
                "api_key_masked": "",
                "model": self.ollama_model or "qwen2.5:7b",
                "vision_model": self.ollama_vision_model or "",
            },
        }

    def configure_provider(
        self,
        provider: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        clear_api_key: bool = False,
        model: str | None = None,
        vision_model: str | None = None,
        set_as_primary: bool = False,
        fallback_provider: str | None = None,
        primary_remote_timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        p = provider.lower().strip()
        if p not in ("9router", "ai_proxy_router", "ollama"):
            raise ValueError(f"Provider không hợp lệ: {provider}")
        if p == "9router":
            if base_url is not None and base_url.strip():
                self.ninerouter_base_url = base_url.strip().rstrip("/")
            if clear_api_key:
                self.ninerouter_api_key = ""
            elif api_key is not None and api_key.strip():
                self.ninerouter_api_key = api_key.strip()
            if model is not None and model.strip():
                self.ninerouter_model = model.strip()
            if vision_model is not None and vision_model.strip():
                self.ninerouter_vision_model = vision_model.strip()
            self._cached_9r_catalog = None
            self._cached_9r_catalog_ts = 0.0
        elif p == "ai_proxy_router":
            if base_url is not None and base_url.strip():
                self.ai_proxy_base_url = base_url.strip().rstrip("/")
            if clear_api_key:
                self.ai_proxy_api_key = ""
            elif api_key is not None and api_key.strip():
                self.ai_proxy_api_key = api_key.strip()
            if model is not None and model.strip():
                self.ai_proxy_model = model.strip()
            if vision_model is not None and vision_model.strip():
                self.ai_proxy_vision_model = vision_model.strip()
        elif p == "ollama":
            if base_url is not None:
                self.ollama_base_url = base_url.strip().rstrip("/")
            if model is not None and model.strip():
                self.ollama_model = model.strip()
            if vision_model is not None:
                self.ollama_vision_model = vision_model.strip()

        if set_as_primary:
            self.provider = p
        if fallback_provider is not None:
            fb = fallback_provider.lower().strip()
            self.fallback_provider = "" if fb in ("", "none", "off") or fb == self.provider else fb
        if primary_remote_timeout_sec is not None:
            self.primary_remote_timeout_sec = max(10.0, min(180.0, float(primary_remote_timeout_sec)))
        self.reset_fallback()
        return self.get_status()

    async def test_provider_connection(self, provider: str | None = None) -> dict[str, Any]:
        """Run a live connectivity & auth check against a provider and measure latency in ms."""
        target = (provider or self.provider).lower().strip()
        t0 = time.perf_counter()
        ok = False
        detail = ""
        models: list[str] = []
        try:
            client = self._get_http_client()
            if target == "ai_proxy_router":
                if not self.ai_proxy_base_url:
                    raise RuntimeError("Chưa nhập ai_proxy_base_url")
                headers = (
                    {"Authorization": f"Bearer {self.ai_proxy_api_key}"}
                    if self.ai_proxy_api_key
                    else {}
                )
                resp = await client.get(f"{self.ai_proxy_base_url}/models", headers=headers, timeout=6.0)
                if resp.status_code == 200:
                    ok = True
                    live = [str(m["id"]) for m in resp.json().get("data", []) if isinstance(m, dict) and m.get("id")]
                    models = list(AI_PROXY_DEFAULT_ALIASES) + [m for m in live if m not in AI_PROXY_DEFAULT_ALIASES]
                    detail = f"Kết nối thành công ({len(live)} model + 6 alias auto-*)"
                elif resp.status_code == 401:
                    # Check /health to distinguish wrong key vs unreachable host
                    h_ok = False
                    try:
                        h_resp = await client.get(self._ai_proxy_health_url(), timeout=4.0)
                        h_ok = h_resp.status_code == 200
                    except Exception:
                        pass
                    detail = (
                        "Máy chủ AI Proxy Router đang chạy nhưng cần Proxy Key hợp lệ (HTTP 401 — tạo trong AI Proxy Router → Quản lý Proxy Keys)"
                        if h_ok
                        else "Lỗi xác thực Proxy Key (HTTP 401)"
                    )
                else:
                    detail = f"HTTP {resp.status_code}: {(resp.text or '')[:120]}"
            elif target == "9router":
                if not self.ninerouter_base_url:
                    raise RuntimeError("Chưa nhập ninerouter_base_url")
                headers = (
                    {"Authorization": f"Bearer {self.ninerouter_api_key}"}
                    if self.ninerouter_api_key
                    else {}
                )
                resp = await client.get(f"{self.ninerouter_base_url}/models", headers=headers, timeout=6.0)
                if resp.status_code == 200:
                    ok = True
                    models = [str(m["id"]) for m in resp.json().get("data", []) if isinstance(m, dict) and m.get("id")]
                    if models:
                        self._cached_9r_catalog = set(models)
                        self._cached_9r_catalog_ts = time.time()
                        self._cached_9r_fail_ts = 0.0
                    detail = f"Kết nối 9Router thành công ({len(models)} model)"
                else:
                    detail = f"9Router trả về HTTP {resp.status_code}"
            elif target == "ollama":
                if not self.ollama_base_url:
                    raise RuntimeError("Chưa nhập ollama_base_url")
                resp = await client.get(f"{self.ollama_base_url}/api/tags", timeout=6.0)
                if resp.status_code == 200:
                    ok = True
                    models = [m["name"] for m in resp.json().get("models", []) if "name" in m]
                    detail = f"Kết nối Ollama thành công ({len(models)} model)"
                else:
                    detail = f"Ollama trả về HTTP {resp.status_code}"
            else:
                detail = f"Provider không hỗ trợ: {target}"
        except Exception as exc:
            detail = self._classify_failure_reason(target, exc)

        latency_ms = int(round((time.perf_counter() - t0) * 1000.0))
        if target == self.provider:
            self._primary_healthy = ok
        elif target == self.fallback_provider:
            self._fallback_healthy = ok
        return {
            "provider": target,
            "ok": ok,
            "latency_ms": latency_ms,
            "detail": detail,
            "models_count": len(models),
            "models": models[:40],
        }

    def get_status(self) -> dict[str, Any]:
        now = time.time()
        remaining = max(0, int(self._fallback_until - now)) if self.using_fallback else 0
        cooling = {
            m: {"retry_in_sec": max(0, int(until - now)), "reason": reason}
            for m, (until, reason) in self._model_cooldowns.items()
            if until > now
        }
        telemetry_out: dict[str, dict[str, Any]] = {}
        for prov, st in self._telemetry.items():
            ok_cnt = int(st.get("calls_ok", 0))
            err_cnt = int(st.get("calls_err", 0))
            total_cnt = ok_cnt + err_cnt
            telemetry_out[prov] = {
                "calls_ok": ok_cnt,
                "calls_err": err_cnt,
                "success_rate_pct": round((ok_cnt / total_cnt) * 100.0, 1) if total_cnt > 0 else None,
                "avg_latency_ms": int(round(st["total_ms"] / ok_cnt)) if ok_cnt > 0 else 0,
                "last_latency_ms": int(st.get("last_ms", 0)),
            }
        cooling_providers = {
            p: {"retry_in_sec": max(0, int(until - now)), "category": cat, "reason": reason}
            for p, (until, cat, reason) in self._provider_cooldowns.items()
            if until > now
        }
        return {
            "llm_state": self.get_llm_health_state(),
            "primary_provider": self.provider,
            "primary_model": self.get_model_for(self.provider),
            "primary_healthy": self._primary_healthy,
            "fallback_provider": self.fallback_provider or None,
            "fallback_model": self.get_model_for(self.fallback_provider) if self.fallback_provider else None,
            "fallback_healthy": self._fallback_healthy,
            "active_provider": self.active_provider,
            "active_model": self.active_model,
            "using_fallback": self.using_fallback,
            "fallback_reason": self.fallback_reason,
            "fallback_retry_in_sec": remaining,
            "last_used_provider": self._last_used_provider,
            "last_used_model": self._last_used_model,
            "text_pool_size": len(self.ninerouter_text_pool),
            "vision_pool_size": len(self.ninerouter_vision_pool),
            "primary_remote_timeout_sec": self.primary_remote_timeout_sec,
            "cooling_down_models": cooling,
            "cooling_down_providers": cooling_providers,
            "telemetry": telemetry_out,
            "provider_configs": self.get_provider_configs(),
        }

    async def _get_9r_catalog(self) -> set[str]:
        now = time.time()
        if self._cached_9r_catalog is not None and (now - self._cached_9r_catalog_ts) < 1800.0:
            return self._cached_9r_catalog
        if self._cached_9r_fail_ts > 0.0 and (now - self._cached_9r_fail_ts) < 120.0:
            return self._cached_9r_catalog or set()
        models = await self.list_models("9router")
        if models:
            self._cached_9r_catalog = set(models)
            self._cached_9r_catalog_ts = now
            self._cached_9r_fail_ts = 0.0
            return self._cached_9r_catalog
        self._cached_9r_fail_ts = now
        return self._cached_9r_catalog or set()

    async def _pick_ninerouter_candidates(self, kind: str = "text") -> list[str]:
        """Build a round-robin ordered list of healthy 9Router models, skipping cooling-down ones."""
        now = time.time()
        pool = list(self.ninerouter_vision_pool if kind == "vision" else self.ninerouter_text_pool)
        preferred = (self.ninerouter_vision_model if kind == "vision" else self.ninerouter_model).strip()

        catalog = await self._get_9r_catalog()
        is_auto = (not preferred) or preferred.lower() == "auto"
        excluded = (
            "tts",
            "transcribe",
            "lyria",
            "nano-banana",
            "live",
            "genie",
            "computer-use",
            "whisper",
            "embedding",
            "image",
            "video",
            "-sys1",
            "dall-e",
            "flux",
            "sora",
            "veo",
            "imagen",
            "kling",
            "runway",
            "midjourney",
            "audio",
            "speech",
            "rerank",
            "moderation",
            "ocr",
            "voxtral",
            "realtime",
            "search-api",
            "codestral",
            "-code",
            "-coder",
            "safeguard",
            "prompt-guard",
            "orpheus",
            "allam-",
            "ministral-3b",
            "agnes/",
            "bpm/",
            "muse/",
            "cf/",
            "hitem3d",
            "hyper3d",
            "seedream",
            "seedance",
            "sam-",
        )
        if catalog:
            valid_catalog = [m for m in sorted(catalog) if not any(x in m.lower() for x in excluded)]
            if is_auto:
                # Use healthy Vietnamese-capable models exposed by 9Router
                merged: list[str] = []
                for auto_alias in ("auto", "kr/auto"):
                    if auto_alias in catalog and auto_alias not in merged:
                        merged.append(auto_alias)
                for m in pool:
                    if m in valid_catalog and m not in merged:
                        merged.append(m)
                for m in valid_catalog:
                    if m not in merged:
                        merged.append(m)
                if merged:
                    pool = merged
            else:
                filtered = [m for m in pool if m in valid_catalog]
                if filtered:
                    pool = filtered
                elif valid_catalog:
                    pool = valid_catalog

        # Rotate starting position for round-robin quota spreading when in auto mode
        if pool:
            if is_auto:
                cursor = self._vision_rr_index if kind == "vision" else self._text_rr_index
                start = cursor % len(pool)
                ordered = pool[start:] + pool[:start]
            else:
                ordered = [preferred] + [m for m in pool if m != preferred]
        else:
            ordered = [preferred] if (preferred and preferred.lower() != "auto") else []

        # Skip models currently on cooldown (quota/error)
        ready = [m for m in ordered if self._model_cooldowns.get(m, (0.0, ""))[0] <= now]
        return ready

    def _mark_model_failed(self, model: str, exc: Exception) -> str:
        from house_manager.engines.audit_logger import get_correlation_id

        reason = self._classify_failure_reason(f"9router/{model}", exc)
        err_class, cd = self._classify_error_class(exc)
        low_r = reason.lower()
        if any(k in low_r for k in ("is an image", "is a video", "is a system one", "not a chat", "model_not_found")):
            cd = max(cd, self.invalid_model_cooldown_sec)
        now = time.time()
        self._model_cooldowns[model] = (now + cd, reason)
        cid = get_correlation_id() or "-"
        logger.warning(
            "Model '%s' cooldown=%.0fs error_class=%s provider=9router correlation_id=%s: %s",
            model,
            cd,
            err_class,
            cid,
            reason,
        )
        return reason

    def _ai_proxy_headers(self, *, bypass_cache: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            # Smart-home prompts are already compact JSON; bypass heavy Token Saver CPU pipelines & coding-mode rewrites
            "X-AI-Proxy-Token-Saver": "off",
        }
        if self.ai_proxy_api_key:
            headers["Authorization"] = f"Bearer {self.ai_proxy_api_key}"
        if bypass_cache:
            headers["X-AI-Proxy-Cache"] = "bypass"
        return headers

    def _ai_proxy_health_url(self) -> str:
        base = self.ai_proxy_base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base[:-3]}/health"
        return f"{base}/health"

    async def list_models(self, provider: str | None = None) -> list[str]:
        """Discover live available models from 9Router, AI Proxy Router, or Ollama."""
        target = (provider or self.provider).lower()
        try:
            client = self._get_http_client()
            if target == "ollama":
                resp = await client.get(f"{self.ollama_base_url}/api/tags", timeout=5.0)
                resp.raise_for_status()
                return [m["name"] for m in resp.json().get("models", []) if "name" in m]
            if target == "9router":
                headers = (
                    {"Authorization": f"Bearer {self.ninerouter_api_key}"}
                    if self.ninerouter_api_key
                    else {}
                )
                resp = await client.get(f"{self.ninerouter_base_url}/models", headers=headers, timeout=5.0)
                resp.raise_for_status()
                data = resp.json().get("data", [])
                return [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")]
            if target == "ai_proxy_router":
                if not self.ai_proxy_base_url:
                    return list(AI_PROXY_DEFAULT_ALIASES)
                headers = (
                    {"Authorization": f"Bearer {self.ai_proxy_api_key}"}
                    if self.ai_proxy_api_key
                    else {}
                )
                resp = await client.get(f"{self.ai_proxy_base_url}/models", headers=headers, timeout=5.0)
                resp.raise_for_status()
                live = [str(m["id"]) for m in resp.json().get("data", []) if isinstance(m, dict) and m.get("id")]
                merged = list(AI_PROXY_DEFAULT_ALIASES) + [m for m in live if m not in AI_PROXY_DEFAULT_ALIASES]
                return merged
        except Exception as exc:
            logger.debug("list_models(%s) failed: %s", target, exc)
            if target == "ai_proxy_router":
                return list(AI_PROXY_DEFAULT_ALIASES)
        return []

    async def _check_provider_health(self, provider: str) -> bool:
        p = provider.lower()
        try:
            client = self._get_http_client()
            if p == "ollama":
                if not self.ollama_base_url:
                    return False
                resp = await client.get(f"{self.ollama_base_url}/api/tags", timeout=4.0)
                return resp.status_code == 200
            if p == "9router":
                if not self.ninerouter_base_url:
                    return False
                headers = (
                    {"Authorization": f"Bearer {self.ninerouter_api_key}"}
                    if self.ninerouter_api_key
                    else {}
                )
                resp = await client.get(f"{self.ninerouter_base_url}/models", headers=headers, timeout=4.0)
                if resp.status_code == 200:
                    try:
                        live = [str(m["id"]) for m in resp.json().get("data", []) if isinstance(m, dict) and m.get("id")]
                        if live:
                            self._cached_9r_catalog = set(live)
                            self._cached_9r_catalog_ts = time.time()
                            self._cached_9r_fail_ts = 0.0
                    except Exception:
                        pass
                    return True
                return False
            if p == "ai_proxy_router":
                if not self.ai_proxy_base_url:
                    return False
                # Use lightweight /health instead of /v1/models on periodic checks to avoid CPU/auth overhead on AI Proxy Router
                resp = await client.get(self._ai_proxy_health_url(), timeout=4.0)
                return resp.status_code == 200
        except Exception:
            return False
        return False

    async def health_check(self) -> bool:
        self._primary_healthy = await self._check_provider_health(self.provider)
        if self.fallback_provider and self.fallback_provider != self.provider:
            self._fallback_healthy = await self._check_provider_health(self.fallback_provider)
        else:
            self._fallback_healthy = self._primary_healthy
        return self._primary_healthy or self._fallback_healthy

    async def reason(
        self,
        manager_name: str,
        system_prompt: str,
        context_payload: dict[str, Any],
        allowed_tools_desc: list[str],
    ) -> AIPlan:
        """Ask the primary LLM (e.g. 9Router), automatically falling back to Ollama on quota/error."""
        user_msg = json.dumps(
            {
                "manager": manager_name,
                "allowed_services": allowed_tools_desc,
                "context": context_payload,
                "instruction": (
                    "Phân tích dữ liệu thực tế. Chỉ dùng entity_id có trong context và dịch vụ có trong allowed_services. "
                    "Trường 'service' CHỈ ghi tên ngắn (vd: 'turn_on', 'close_cover', 'send_message'), KHÔNG lặp tên domain. "
                    "VĂN PHONG QUẢN GIA: Các trường 'summary', 'reason' và nội dung gửi Zalo BẮT BUỘC viết 100% bằng tiếng Việt (chữ Quốc ngữ) tự nhiên, "
                    "lịch sự như người quản gia báo cáo cho chủ nhà (vd: 'Dạ mọi thiết bị trong nhà hiện hoạt động ổn định, chưa cần điều chỉnh gì ạ'), "
                    "TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự) hay ngoại ngữ khác, KHÔNG viết mã kỹ thuật hay tên entity_id vào trong câu văn lý do/tin nhắn. "
                    "TUYỆT ĐỐI KHÔNG đề xuất hành động cho thiết bị đang tắt hoặc không có trong allowed_services. "
                    "Nếu không cần can thiệp, đặt no_action_needed=true và actions=[]. "
                    "Trả về DUY NHẤT JSON hợp lệ theo schema: "
                    '{"summary": str, "risk_level": "low|medium|high|critical", '
                    '"no_action_needed": bool, "conflicts": [str], '
                    '"actions": [{"domain": str, "service": str, "entity_id": str|null, '
                    '"data": object, "reason": str, "expected_state": str|null}]}'
                ),
            },
            ensure_ascii=False,
        )

        has_backup = bool(self.fallback_provider and self.fallback_provider != self.provider)

        # If primary is on cooldown or currently in fallback cooldown, route straight to backup (if ready)
        if (self.using_fallback or self._is_provider_cooling(self.provider)) and has_backup and not self._is_provider_cooling(self.fallback_provider):
            return await self._execute_on_provider(
                self.fallback_provider,
                manager_name,
                system_prompt,
                user_msg,
                used_fallback=True,
            )

        if self._is_provider_cooling(self.provider) and (not has_backup or self._is_provider_cooling(self.fallback_provider)):
            cd_reason = self._provider_cooldowns.get(self.provider.lower(), (0.0, "", "cooldown"))[2]
            self.consecutive_failures += 1
            self._last_error = cd_reason
            return AIPlan(
                manager=manager_name,
                summary="AI đang tạm nghỉ cooldown sau lỗi quota/kết nối; tạm dừng quyết định tự động.",
                risk_level="low",
                no_action_needed=True,
                actions=[],
                provider_used=self.provider,
                error=cd_reason,
            )

        # Try primary provider first (e.g. 9Router / AI Proxy Router)
        t0 = time.perf_counter()
        try:
            raw, model_used = await self._call_provider(self.provider, system_prompt, user_msg)
            self._record_telemetry(self.provider, True, (time.perf_counter() - t0) * 1000.0)
            self.consecutive_failures = 0
            self._last_error = None
            self._fallback_until = 0.0
            self._fallback_reason = None
            self._last_used_provider = self.provider
            self._last_used_model = model_used
            plan = self._parse_plan(manager_name, raw)
            plan.provider_used = self.provider
            plan.model_used = model_used
            plan.used_fallback = False
            return plan
        except Exception as primary_exc:
            self._record_telemetry(self.provider, False, (time.perf_counter() - t0) * 1000.0)
            reason_str = self._mark_provider_failed(self.provider, primary_exc)
            logger.warning("Primary LLM (%s) failed: %s", self.provider, reason_str)

            if has_backup and not self._is_provider_cooling(self.fallback_provider):
                self._fallback_until = time.time() + self.fallback_cooldown_sec
                self._fallback_reason = reason_str
                logger.warning(
                    "Switching to backup LLM (%s) for %.0fs due to: %s",
                    self.fallback_provider,
                    self.fallback_cooldown_sec,
                    reason_str,
                )
                return await self._execute_on_provider(
                    self.fallback_provider,
                    manager_name,
                    system_prompt,
                    user_msg,
                    used_fallback=True,
                )

            self.consecutive_failures += 1
            self._last_error = reason_str
            return AIPlan(
                manager=manager_name,
                summary="AI không khả dụng; tạm dừng quyết định tự động.",
                risk_level="low",
                no_action_needed=True,
                actions=[],
                provider_used=self.provider,
                error=reason_str,
            )

    async def _execute_on_provider(
        self,
        provider: str,
        manager_name: str,
        system_prompt: str,
        user_msg: str,
        used_fallback: bool,
    ) -> AIPlan:
        t0 = time.perf_counter()
        try:
            raw, model_used = await self._call_provider(provider, system_prompt, user_msg)
            self._record_telemetry(provider, True, (time.perf_counter() - t0) * 1000.0)
            self.consecutive_failures = 0
            self._last_error = None
            self._last_used_provider = provider
            self._last_used_model = model_used
            plan = self._parse_plan(manager_name, raw)
            plan.provider_used = provider
            plan.model_used = model_used
            plan.used_fallback = used_fallback
            return plan
        except Exception as exc:
            self._record_telemetry(provider, False, (time.perf_counter() - t0) * 1000.0)
            err_msg = self._mark_provider_failed(provider, exc)
            self.consecutive_failures += 1
            self._last_error = err_msg
            logger.error("Backup/active LLM (%s) error: %s", provider, err_msg)
            return AIPlan(
                manager=manager_name,
                summary="Cả AI chính và dự phòng đều không khả dụng; tạm dừng quyết định tự động.",
                risk_level="low",
                no_action_needed=True,
                actions=[],
                provider_used=provider,
                used_fallback=used_fallback,
                error=err_msg,
            )

    @staticmethod
    def _classify_failure_reason(provider: str, exc: Exception) -> str:
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code
            body = (exc.response.text or "")[:300].lower()
            if code in (402, 429) or any(k in body for k in QUOTA_ERROR_KEYWORDS):
                return f"{provider} hết token/quota (HTTP {code})"
            if code in (401, 403):
                return f"{provider} lỗi xác thực API Key (HTTP {code})"
            return f"{provider} lỗi HTTP {code}: {(exc.response.text or '')[:120]}"
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return f"{provider} không kết nối được (chưa bật hoặc mất mạng)"
        if isinstance(exc, httpx.TimeoutException):
            return f"{provider} quá thời gian phản hồi (Timeout)"
        text = str(exc)
        if any(k in text.lower() for k in QUOTA_ERROR_KEYWORDS):
            return f"{provider} hết token/quota: {text}"
        return f"{provider} lỗi {type(exc).__name__}: {text}" if text else f"{provider} lỗi {type(exc).__name__}"

    @staticmethod
    def _try_parse_json_object(raw: str) -> dict[str, Any] | None:
        """Parse a JSON object from raw LLM output (tolerating markdown fences or <think> blocks)."""
        text = (raw or "").strip()
        if not text:
            return None
        # Strip <think>...</think> reasoning blocks if present
        if "</think>" in text:
            text = text.split("</think>", 1)[1].strip()
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(text[start : end + 1])
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                return None
        return None

    async def _call_provider(
        self,
        provider: str,
        system_prompt: str,
        user_msg: str,
        *,
        model_override: str = "",
    ) -> tuple[str, str]:
        p = provider.lower()
        if p == "ollama":
            eff_model = model_override.strip() or self.ollama_model
            client = self._get_http_client()
            resp = await client.post(
                f"{self.ollama_base_url}/api/chat",
                json={
                    "model": eff_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_msg},
                    ],
                    "format": "json",
                    "stream": False,
                    "options": {
                        "temperature": self.temperature,
                        "num_predict": self.max_tokens,
                    },
                },
                timeout=self.timeout_sec,
            )
            resp.raise_for_status()
            data = resp.json()
            return str(data.get("message", {}).get("content", "{}")), eff_model

        if p == "9router":
            candidates = await self._pick_ninerouter_candidates(kind="text")
            if not candidates:
                raise RuntimeError("Toàn bộ model 9router đang hết quota hoặc tạm nghỉ cooldown")
            headers = {"Content-Type": "application/json"}
            if self.ninerouter_api_key:
                headers["Authorization"] = f"Bearer {self.ninerouter_api_key}"

            last_exc: Exception | None = None
            for model in candidates[: self.max_attempts_per_call]:
                try:
                    content = await self._call_openai_compat(
                        base_url=self.ninerouter_base_url,
                        headers=headers,
                        model=model,
                        system_prompt=system_prompt,
                        user_msg=user_msg,
                        timeout=self.primary_remote_timeout_sec,
                    )
                    if self._try_parse_json_object(content) is None:
                        raise ValueError(f"Model '{model}' trả về JSON không hợp lệ hoặc bị cắt cụt")
                    # Advance round-robin cursor past the model that just succeeded
                    if model in self.ninerouter_text_pool:
                        self._text_rr_index = (self.ninerouter_text_pool.index(model) + 1) % len(self.ninerouter_text_pool)
                    else:
                        self._text_rr_index += 1
                    return content, model
                except (httpx.ConnectError, httpx.ConnectTimeout) as conn_exc:
                    # 9Router itself is unreachable -> immediately fail over to Ollama
                    raise conn_exc
                except httpx.HTTPStatusError as http_exc:
                    last_exc = http_exc
                    self._mark_model_failed(model, http_exc)
                    if http_exc.response.status_code in (401, 403):
                        # Auth failure applies to the entire provider key — stop rotating models
                        raise http_exc
                    continue
                except Exception as exc:
                    last_exc = exc
                    self._mark_model_failed(model, exc)
                    continue

            if last_exc is not None:
                raise last_exc
            raise RuntimeError("Không có model 9router khả dụng")

        if p == "ai_proxy_router":
            if not self.ai_proxy_base_url:
                raise RuntimeError("AI_PROXY_BASE_URL chưa được cấu hình")
            model = model_override.strip() or self.ai_proxy_model.strip() or "auto-ai"
            headers = self._ai_proxy_headers(bypass_cache=True)
            content = await self._call_openai_compat(
                base_url=self.ai_proxy_base_url,
                headers=headers,
                model=model,
                system_prompt=system_prompt,
                user_msg=user_msg,
                timeout=self.primary_remote_timeout_sec,
            )
            return content, model

        raise RuntimeError(f"Provider không được hỗ trợ: {provider}")

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.78,
        max_tokens: int = 260,
        timeout_sec: float = 8.0,
    ) -> tuple[str, str]:
        """Generate natural plain-text Vietnamese phrasing via active LLM without tripping watchdog failure counts."""
        has_backup = bool(self.fallback_provider and self.fallback_provider != self.provider)
        providers: list[str] = []
        if self.using_fallback and has_backup:
            providers.append(self.fallback_provider)
        else:
            providers.append(self.provider)
            if has_backup:
                providers.append(self.fallback_provider)

        last_exc: Exception | None = None
        for prov in providers:
            try:
                return await self._call_text_provider(
                    prov,
                    system_prompt,
                    user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_sec=timeout_sec,
                )
            except Exception as exc:
                last_exc = exc
                logger.debug("generate_text on %s failed: %s", prov, exc)
                continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Không có LLM sẵn sàng cho generate_text")

    async def _call_text_provider(
        self,
        provider: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float,
        max_tokens: int,
        timeout_sec: float,
    ) -> tuple[str, str]:
        p = provider.lower().strip()
        if p == "ollama":
            if not self.ollama_base_url:
                raise RuntimeError("OLLAMA_BASE_URL chưa cấu hình")
            client = self._get_http_client()
            resp = await client.post(
                f"{self.ollama_base_url}/api/chat",
                json={
                    "model": self.ollama_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "stream": False,
                    "options": {"temperature": temperature, "num_predict": max_tokens},
                },
                timeout=timeout_sec,
            )
            resp.raise_for_status()
            text = str((resp.json().get("message") or {}).get("content") or "").strip()
            return text, self.ollama_model

        if p == "9router":
            candidates = await self._pick_ninerouter_candidates(kind="text")
            if not candidates:
                raise RuntimeError("Không có model 9router sẵn sàng")
            headers = {"Content-Type": "application/json"}
            if self.ninerouter_api_key:
                headers["Authorization"] = f"Bearer {self.ninerouter_api_key}"
            last_exc: Exception | None = None
            # Keep voice generation snappy: try at most 2 fast candidates
            for model in candidates[:2]:
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "stream": False,
                }
                try:
                    client = self._get_http_client()
                    resp = await client.post(
                        f"{self.ninerouter_base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                        timeout=timeout_sec,
                    )
                    resp.raise_for_status()
                    text = self._extract_openai_content(resp).strip()
                    if "</think>" in text:
                        text = text.split("</think>", 1)[1].strip()
                    if not text:
                        raise ValueError("Empty response")
                    if model in self.ninerouter_text_pool:
                        self._text_rr_index = (self.ninerouter_text_pool.index(model) + 1) % len(self.ninerouter_text_pool)
                    else:
                        self._text_rr_index += 1
                    return text, model
                except (httpx.ConnectError, httpx.ConnectTimeout) as conn_exc:
                    raise conn_exc
                except Exception as exc:
                    last_exc = exc
                    self._mark_model_failed(model, exc)
                    continue
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("Không có model 9router khả dụng")

        if p == "ai_proxy_router":
            if not self.ai_proxy_base_url:
                raise RuntimeError("AI_PROXY_BASE_URL chưa cấu hình")
            model = self.ai_proxy_model.strip() or "auto-ai"
            headers = self._ai_proxy_headers(bypass_cache=True)
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": False,
            }
            client = self._get_http_client()
            resp = await client.post(
                f"{self.ai_proxy_base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=timeout_sec,
            )
            resp.raise_for_status()
            text = self._extract_openai_content(resp).strip()
            if "</think>" in text:
                text = text.split("</think>", 1)[1].strip()
            return text, model

        raise RuntimeError(f"Provider không được hỗ trợ: {provider}")

    @staticmethod
    def _compress_jpeg_b64(raw_bytes: bytes, max_width: int = 1024, quality: int = 82) -> str:
        """Resize/compress image to JPEG base64 for fast Vision inference."""
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw_bytes)) as img:
                rgb = img.convert("RGB")
                if rgb.width > max_width:
                    ratio = max_width / float(rgb.width)
                    rgb = rgb.resize((max_width, max(1, int(rgb.height * ratio))), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                return base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return base64.b64encode(raw_bytes).decode("ascii")

    async def verify_camera_images(
        self,
        camera_key: str,
        images_bytes: list[bytes],
        zone_desc: str,
        local_time: str,
        local_hour: int,
        family_home: list[str],
        max_width: int = 1024,
        quality: int = 82,
        location: str = "",
    ) -> VisionVerificationResult:
        """Send camera snapshot(s) to AI Vision (primary -> configured backup) to filter false alarms."""
        if not images_bytes:
            return VisionVerificationResult(
                camera_key=camera_key,
                verified=False,
                has_real_person=False,
                suspicious=False,
                confidence=0.0,
                activity="",
                reason="Không lấy được ảnh từ camera",
                error="No image bytes",
            )

        b64_images = [self._compress_jpeg_b64(b, max_width=max_width, quality=quality) for b in images_bytes]
        loc_desc = (location or "").strip() or "Vietnam"
        sys_prompt = (
            f"You are a strict smart-home false-alarm filter assisting a homeowner in {loc_desc}. "
            "Inspect ONLY what is CLEARLY VISIBLE inside the attached single photo — NEVER guess or hallucinate a person! "
            "RULES: "
            "1) If you do NOT clearly see a human body/person inside this exact photo (e.g. empty sidewalk tiles, flower pots, trees, shadows, parked bike/car, gate only), "
            "you MUST set has_real_person=false and suspicious=false! "
            "2) Even if a person IS visible: during daytime (06:00-21:00) on the front sidewalk or when family is home, "
            "normal walking/passing/delivering/household chores MUST be suspicious=false. "
            "3) Set suspicious=true ONLY if a clearly visible person is actively climbing, prying/tampering with the gate/door, "
            "hiding/loitering unusually at night (21:00-06:00), or inside the private yard/house when nobody is home. "
            "Output ONLY valid JSON with natural Vietnamese for activity and reason: "
            '{"has_real_person": bool, "suspicious": bool, "confidence": float(0..1), '
            '"activity": str, "reason": str}'
        )
        user_text = (
            f"Homeowner camera '{camera_key}' ({zone_desc}) at {local_time} (hour={local_hour}). "
            f"Family currently home: {', '.join(family_home) if family_home else 'unknown'}. "
            "Filter false motion alerts and return ONLY the JSON object."
        )

        # Build ordered candidate list: primary first (unless in fallback cooldown), then any configured backup vision provider
        def _vision_ready(prov: str) -> bool:
            p = prov.lower().strip()
            if p == "9router":
                return bool(self.ninerouter_base_url)
            if p == "ai_proxy_router":
                return bool(self.ai_proxy_base_url)
            if p == "ollama":
                return bool(self.ollama_base_url and self.ollama_vision_model.strip())
            return False

        candidates: list[tuple[str, bool]] = []
        if not self.using_fallback and _vision_ready(self.provider):
            candidates.append((self.provider, False))

        if (
            self.fallback_provider
            and self.fallback_provider != self.provider
            and _vision_ready(self.fallback_provider)
            and all(p != self.fallback_provider for p, _ in candidates)
        ):
            candidates.append((self.fallback_provider, True))

        if not candidates:
            return VisionVerificationResult(
                camera_key=camera_key,
                verified=False,
                has_real_person=False,
                suspicious=False,
                confidence=0.0,
                activity="Chưa xác minh được hình ảnh",
                reason=(
                    "Chưa có model AI Vision sẵn sàng (9Router đang offline/hết token và chưa cấu hình OLLAMA_VISION_MODEL). "
                    "Tạm không bật cảnh báo để tránh báo giả."
                ),
                error="No vision model available",
            )

        last_err = ""
        for prov, is_fb in candidates:
            try:
                raw, model_used = await self._call_vision_provider(prov, sys_prompt, user_text, b64_images)
                return self._parse_vision_result(camera_key, raw, prov, model_used, is_fb)
            except Exception as exc:
                last_err = self._classify_failure_reason(prov, exc)
                logger.warning("Vision verification failed on %s: %s", prov, last_err)
                if prov == self.provider and self.fallback_provider:
                    self._fallback_until = time.time() + self.fallback_cooldown_sec
                    self._fallback_reason = last_err

        return VisionVerificationResult(
            camera_key=camera_key,
            verified=False,
            has_real_person=False,
            suspicious=False,
            confidence=0.0,
            activity="Lỗi xác minh ảnh",
            reason=f"Không thể xác minh ảnh camera ({last_err}). Tạm không bật cảnh báo để tránh báo giả.",
            error=last_err,
        )

    async def check_room_occupancy_image(
        self,
        camera_key: str,
        image_bytes: bytes,
        area_name: str,
        *,
        media_playing: bool = False,
        max_width: int = 800,
        quality: int = 78,
    ) -> dict[str, Any]:
        """Use AI Vision to check whether ANY human is currently inside a room/zone before auto-turning off lights/fans."""
        if not image_bytes:
            return {
                "verified": False,
                "has_person": False,
                "confidence": 0.0,
                "description": "Không lấy được ảnh từ camera",
                "provider_used": "",
                "model_used": "",
                "error": "No image bytes",
            }

        b64_images = [self._compress_jpeg_b64(image_bytes, max_width=max_width, quality=quality)]
        sys_prompt = (
            "You are a smart-home room occupancy verifier checking whether an area is EMPTY before turning off lights/fans. "
            "Inspect the attached camera image carefully. "
            "RULES: "
            "1) Set has_person=true if ANY human person is visible ANYWHERE in the frame — including sitting still on a sofa/chair, "
            "lying down, partially visible behind furniture/car/motorbike, standing in a corner, or in dim lighting. "
            "2) Be conservative: when genuinely unsure whether a human silhouette is present, prefer has_person=true so lights are NEVER turned off on a person! "
            "3) Set has_person=false ONLY when you can clearly see the room/yard has NO people inside (only furniture, parked vehicles, walls, pets/shadows). "
            "Output ONLY valid JSON with concise natural Vietnamese description: "
            '{"has_person": bool, "confidence": float(0..1), "description": str}'
        )
        tv_note = " Note: A TV/media player is currently playing in this area — check sofa/seating extra carefully." if media_playing else ""
        user_text = f"Check occupancy for area '{area_name}' (camera '{camera_key}').{tv_note} Return ONLY the JSON object."

        def _vision_ready(prov: str) -> bool:
            p = prov.lower().strip()
            if p == "9router":
                return bool(self.ninerouter_base_url)
            if p == "ai_proxy_router":
                return bool(self.ai_proxy_base_url)
            if p == "ollama":
                return bool(self.ollama_base_url and self.ollama_vision_model.strip())
            return False

        candidates: list[str] = []
        if not self.using_fallback and _vision_ready(self.provider):
            candidates.append(self.provider)
        if (
            self.fallback_provider
            and self.fallback_provider != self.provider
            and _vision_ready(self.fallback_provider)
            and self.fallback_provider not in candidates
        ):
            candidates.append(self.fallback_provider)

        if not candidates:
            return {
                "verified": False,
                "has_person": False,
                "confidence": 0.0,
                "description": "Chưa có AI Vision sẵn sàng",
                "provider_used": "",
                "model_used": "",
                "error": "No vision model available",
            }

        last_err = ""
        for prov in candidates:
            try:
                raw, model_used = await self._call_vision_provider(prov, sys_prompt, user_text, b64_images)
                parsed = self._try_parse_json_object(raw)
                if not isinstance(parsed, dict):
                    raise ValueError("Invalid occupancy Vision JSON")
                has_p = bool(parsed.get("has_person", parsed.get("has_real_person", False)))
                try:
                    conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.8))))
                except (TypeError, ValueError):
                    conf = 0.8
                desc = str(parsed.get("description") or parsed.get("reason") or "").strip()
                return {
                    "verified": True,
                    "has_person": has_p,
                    "confidence": conf,
                    "description": desc or ("Phát hiện có người trong khu vực" if has_p else "Khu vực trống, không thấy người"),
                    "provider_used": prov,
                    "model_used": model_used,
                    "used_fallback": (prov != self.provider),
                    "error": None,
                }
            except Exception as exc:
                last_err = self._classify_failure_reason(prov, exc)
                logger.debug("Occupancy vision check failed on %s (%s): %s", prov, camera_key, last_err)

        return {
            "verified": False,
            "has_person": False,
            "confidence": 0.0,
            "description": f"Không xác minh được ảnh ({last_err})",
            "provider_used": "",
            "model_used": "",
            "error": last_err,
        }

    async def _call_vision_provider(
        self,
        provider: str,
        system_prompt: str,
        user_text: str,
        b64_images: list[str],
    ) -> tuple[str, str]:
        p = provider.lower()
        if p == "ollama":
            model = self.ollama_vision_model.strip()
            if not model:
                raise RuntimeError("OLLAMA_VISION_MODEL chưa được cấu hình")
            client = self._get_http_client()
            resp = await client.post(
                f"{self.ollama_base_url}/api/chat",
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_text, "images": b64_images},
                    ],
                    "format": "json",
                    "stream": False,
                    "options": {"temperature": 0.1, "num_predict": 400},
                },
                timeout=self.timeout_sec,
            )
            resp.raise_for_status()
            return str(resp.json().get("message", {}).get("content", "{}")), model

        if p == "9router":
            candidates = await self._pick_ninerouter_candidates(kind="vision")
            if not candidates:
                raise RuntimeError("Toàn bộ model Vision 9router đang hết quota hoặc tạm nghỉ cooldown")
            headers = {"Content-Type": "application/json"}
            if self.ninerouter_api_key:
                headers["Authorization"] = f"Bearer {self.ninerouter_api_key}"
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
            for b64 in b64_images:
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                )

            last_exc: Exception | None = None
            for model in candidates[: self.max_attempts_per_call]:
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": content_parts},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 450,
                    "stream": False,
                    "response_format": {"type": "json_object"},
                }
                try:
                    client = self._get_http_client()
                    resp = await client.post(
                        f"{self.ninerouter_base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                        timeout=self.primary_remote_timeout_sec,
                    )
                    if resp.status_code == 400 and "response_format" in (resp.text or "").lower():
                        payload.pop("response_format", None)
                        resp = await client.post(
                            f"{self.ninerouter_base_url}/chat/completions",
                            headers=headers,
                            json=payload,
                            timeout=self.primary_remote_timeout_sec,
                        )
                    resp.raise_for_status()
                    raw_text = self._extract_openai_content(resp)
                    # Verify it's valid JSON (not a refusal or truncated output) before accepting
                    if self._try_parse_json_object(raw_text) is None:
                        raise ValueError(f"Model Vision '{model}' không trả JSON hợp lệ")
                    if model in self.ninerouter_vision_pool:
                        self._vision_rr_index = (self.ninerouter_vision_pool.index(model) + 1) % len(self.ninerouter_vision_pool)
                    else:
                        self._vision_rr_index += 1
                    return raw_text, model
                except (httpx.ConnectError, httpx.ConnectTimeout) as conn_exc:
                    raise conn_exc
                except Exception as exc:
                    last_exc = exc
                    self._mark_model_failed(model, exc)
                    continue

            if last_exc is not None:
                raise last_exc
            raise RuntimeError("Không có model Vision 9router khả dụng")

        if p == "ai_proxy_router":
            if not self.ai_proxy_base_url:
                raise RuntimeError("AI_PROXY_BASE_URL chưa được cấu hình")
            headers = self._ai_proxy_headers(bypass_cache=True)
            vis_model = self.ai_proxy_vision_model.strip() or "auto-vision"
            content_parts = [{"type": "text", "text": user_text}]
            for b64 in b64_images:
                content_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
                )
            payload = {
                "model": vis_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content_parts},
                ],
                "temperature": 0.1,
                "max_tokens": 450,
                "stream": False,
                "response_format": {"type": "json_object"},
            }
            client = self._get_http_client()
            resp = await client.post(
                f"{self.ai_proxy_base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=self.primary_remote_timeout_sec,
            )
            if resp.status_code == 400 and "response_format" in (resp.text or "").lower():
                payload.pop("response_format", None)
                resp = await client.post(
                    f"{self.ai_proxy_base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=self.primary_remote_timeout_sec,
                )
            resp.raise_for_status()
            return self._extract_openai_content(resp), vis_model

        raise RuntimeError(f"Vision không hỗ trợ provider: {provider}")

    @staticmethod
    def _parse_vision_result(
        camera_key: str,
        raw: str,
        provider: str,
        model: str,
        used_fallback: bool,
    ) -> VisionVerificationResult:
        parsed = AIBrain._try_parse_json_object(raw)
        if parsed is None:
            return VisionVerificationResult(
                camera_key=camera_key,
                verified=False,
                has_real_person=False,
                suspicious=False,
                confidence=0.0,
                activity="",
                reason="Không đọc được JSON từ AI Vision",
                provider_used=provider,
                model_used=model,
                used_fallback=used_fallback,
                error="Invalid Vision JSON",
            )

        try:
            conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.0))))
        except (TypeError, ValueError):
            conf = 0.0

        activity_str = str(parsed.get("activity", "")).strip()
        reason_str = str(parsed.get("reason", "")).strip()
        if not activity_str or _FOREIGN_SCRIPT_RE.search(activity_str) or (len(activity_str) >= 20 and not _VIETNAMESE_DIACRITIC_RE.search(activity_str)):
            activity_str = "Đã kiểm tra hình ảnh camera"
        if not reason_str or _FOREIGN_SCRIPT_RE.search(reason_str) or (len(reason_str) >= 20 and not _VIETNAMESE_DIACRITIC_RE.search(reason_str)):
            reason_str = "Đã phân tích khung hình camera thực tế."

        return VisionVerificationResult(
            camera_key=camera_key,
            verified=True,
            has_real_person=bool(parsed.get("has_real_person", False)),
            suspicious=bool(parsed.get("suspicious", False)),
            confidence=conf,
            activity=activity_str,
            reason=reason_str,
            provider_used=provider,
            model_used=model,
            used_fallback=used_fallback,
        )

    @staticmethod
    def _extract_openai_content(resp: httpx.Response) -> str:
        """Extract assistant text from either standard JSON or SSE stream chunks returned by proxies like 9Router."""
        raw_text = (resp.text or "").strip()
        if raw_text.startswith("data:"):
            parts: list[str] = []
            for line in raw_text.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                chunk_str = line[5:].strip()
                if not chunk_str or chunk_str == "[DONE]":
                    continue
                try:
                    chunk = json.loads(chunk_str)
                    choice = (chunk.get("choices") or [{}])[0]
                    delta = choice.get("delta") or choice.get("message") or {}
                    content = delta.get("content")
                    if isinstance(content, str):
                        parts.append(content)
                except json.JSONDecodeError:
                    continue
            if parts:
                return "".join(parts)

        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            err_obj = data["error"]
            err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
            raise RuntimeError(f"LLM API error: {err_msg}")
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(f"LLM API trả về choices rỗng: {str(data)[:180]}")
        msg_content = (choices[0].get("message") or {}).get("content", "")
        if isinstance(msg_content, list):
            return "".join(
                str(p.get("text", "")) for p in msg_content if isinstance(p, dict) and p.get("type") == "text"
            )
        return str(msg_content)

    async def _call_openai_compat(
        self,
        base_url: str,
        headers: dict[str, str],
        model: str,
        system_prompt: str,
        user_msg: str,
        timeout: float,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        client = self._get_http_client()
        resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload, timeout=timeout)
        # Some providers behind 9Router/AI Proxy don't support response_format=json_object -> retry once without it
        if resp.status_code == 400 and "response_format" in (resp.text or "").lower():
            payload.pop("response_format", None)
            resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        return self._extract_openai_content(resp)

    async def chat_butler(
        self,
        user_message: str,
        house_context: dict[str, Any],
        history: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Interactive 2-way Vietnamese butler chat with optional policy-gated device actions & camera inspection."""
        sys_prompt = (
            "Bạn là Quản gia AI thông minh, ấm áp, lễ phép ('Dạ...', '...ạ', xưng 'em', gọi 'gia đình' hoặc 'anh/chị') "
            "của ngôi nhà thông minh Home Assistant. "
            "QUY TẮC TUYỆT ĐỐI: "
            "1) CHỈ dựa trên dữ liệu thực tế trong `context`; KHÔNG bịa thiết bị, KHÔNG bịa số liệu. "
            "Luôn lấy đúng số đếm thiết bị từ `context.home_state.exact_counts`, số liệu điện đã chuẩn hóa từ `context.home_state.energy`, "
            "nhiệt độ phòng từ `context.home_state.room_temperatures_c` (nếu là null thì nói rõ chưa có cảm biến nhiệt, tuyệt đối không đoán), "
            "và báo rõ nếu `context.home_state.data_freshness.ha_connected` là false. "
            "2) BẮT BUỘC viết 100% tiếng Việt (chữ Quốc ngữ), TUYỆT ĐỐI KHÔNG trộn chữ Trung Quốc (Hán tự) hay mã entity_id vào câu trả lời `reply`. "
            "3) Tôn trọng tuyệt đối danh xưng & vai vế thành viên trong `members` (vd 'Mẹ Thuận (Mẹ chủ nhà)' → gọi 'Mẹ Thuận'/'Cô Thuận', tuyệt đối không gọi 'anh'). "
            "4) CHỈ điền `actions` khi người dùng RA LỆNH RÕ RÀNG muốn bật/tắt/chỉnh thiết bị (đèn, quạt, điều hòa 23-30°C, rèm, robot). "
            "Nếu người dùng chỉ hỏi thông tin/tư vấn, BẮT BUỘC để `actions: []`. "
            "TUYỆT ĐỐI KHÔNG đề xuất lệnh trên modbus, lock, automation, camera, inverter. "
            "5) Nếu người dùng nhờ soi/kiểm tra một camera cụ thể trong `cameras`, đặt `verify_camera` bằng đúng camera_key đó (ngược lại để null). "
            "6) Trả về DUY NHẤT JSON hợp lệ: "
            '{"reply": str, "actions": [{"domain": str, "service": str, "entity_id": str, "data": object, "reason": str}], "verify_camera": str|null} '
            "7) Với `memory_provenance`: luôn ưu tiên `active_owner_assertions` > `verified_habits_and_lessons` > `behavioral_clean_evidence` > `legacy_memories`; "
            "KHÔNG coi `legacy_memories` hay `behavioral_clean_evidence` là chỉ thị chủ nhà; KHÔNG dùng `stale_memories` như sự thật hiện hành; "
            "nếu `open_conflicts` khác rỗng, phải giữ nguyên cả hai phía và nêu rõ xung đột chưa giải quyết thay vì tự chọn."
        )
        try:
            from house_manager.engines.memory_context_adapter import summarize_memory_context_provenance

            raw_mem_ctx = house_context.get("memory_context") if isinstance(house_context, dict) else None
            prov_view = summarize_memory_context_provenance(raw_mem_ctx)
        except Exception:
            prov_view = summarize_memory_context_provenance(None) if "summarize_memory_context_provenance" in locals() else {}
        user_payload = json.dumps(
            {
                "user_message": user_message,
                "recent_chat": (history or [])[-6:],
                "context": house_context,
                "memory_provenance": prov_view,
            },
            ensure_ascii=False,
        )

        has_backup = bool(self.fallback_provider and self.fallback_provider != self.provider)
        providers: list[str] = []
        if (self.using_fallback or self._is_provider_cooling(self.provider)) and has_backup:
            if not self._is_provider_cooling(self.fallback_provider):
                providers.append(self.fallback_provider)
        else:
            if not self._is_provider_cooling(self.provider):
                providers.append(self.provider)
            if has_backup and not self._is_provider_cooling(self.fallback_provider):
                providers.append(self.fallback_provider)

        last_err = self._last_error or ""
        if not providers and self._is_provider_cooling(self.provider):
            last_err = self._provider_cooldowns.get(self.provider.lower(), (0.0, "", "cooldown"))[2]
        for prov in providers:
            t0 = time.perf_counter()
            try:
                raw, model_used = await self._call_provider(prov, sys_prompt, user_payload)
                lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
                self._record_telemetry(prov, True, lat_ms)
                self.consecutive_failures = 0
                self._last_error = None
                if prov == self.provider:
                    self._fallback_until = 0.0
                    self._fallback_reason = None
                parsed = self._try_parse_json_object(raw) or {}
                reply = str(parsed.get("reply") or "").strip()
                if not reply or _FOREIGN_SCRIPT_RE.search(reply) or (len(reply) >= 20 and not _VIETNAMESE_DIACRITIC_RE.search(reply)):
                    reply = "Dạ em đã kiểm tra dữ liệu thực tế của ngôi nhà, bạn cần em hỗ trợ kiểm tra mục nào cụ thể hơn không ạ?"
                plan = self._parse_plan("butler_chat", json.dumps({"summary": reply, "actions": parsed.get("actions") or []}, ensure_ascii=False))
                v_cam = parsed.get("verify_camera")
                verify_cam = str(v_cam).strip() if isinstance(v_cam, str) and v_cam.strip() else None
                return {
                    "reply": reply,
                    "actions": plan.actions,
                    "verify_camera": verify_cam,
                    "provider_used": prov,
                    "model_used": model_used,
                    "used_fallback": (prov != self.provider),
                    "latency_ms": lat_ms,
                    "error": None,
                }
            except Exception as exc:
                self._record_telemetry(prov, False, (time.perf_counter() - t0) * 1000.0)
                last_err = self._mark_provider_failed(prov, exc)
                if prov == self.provider and has_backup:
                    self._fallback_until = time.time() + self.fallback_cooldown_sec
                    self._fallback_reason = last_err
                logger.warning("chat_butler failed on %s: %s", prov, last_err)
                continue

        return {
            "reply": f"Dạ hiện tại nguồn AI đang tạm bận ({last_err or 'chưa kết nối'}), bạn thử lại sau giây lát giúp em nhé ạ.",
            "actions": [],
            "verify_camera": None,
            "provider_used": self.active_provider,
            "model_used": self.active_model,
            "latency_ms": 0,
            "error": last_err or "AI unavailable",
        }

    @staticmethod
    def _parse_plan(manager_name: str, raw: str) -> AIPlan:
        parsed = AIBrain._try_parse_json_object(raw)
        if parsed is None:
            return AIPlan(
                manager=manager_name,
                summary="Không phân tích được JSON từ AI",
                no_action_needed=True,
                raw_response=raw,
                error="Invalid JSON",
            )

        actions: list[ProposedAction] = []
        for item in parsed.get("actions", []) or []:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain", "")).strip().lower()
            service = str(item.get("service", "")).strip().lower()
            if not domain or not service:
                continue
            # Strip duplicate domain prefix emitted by LLMs (e.g. domain="cover", service="cover.close_cover")
            if service.startswith(f"{domain}."):
                service = service[len(domain) + 1 :]

            raw_data = item.get("data")
            # Strictly strip '_'-prefixed internal flags so LLM JSON can NEVER spoof internal policy state
            data = (
                {k: v for k, v in raw_data.items() if not str(k).startswith("_")}
                if isinstance(raw_data, dict)
                else {}
            )
            reason = str(item.get("reason", ""))
            if _FOREIGN_SCRIPT_RE.search(reason):
                logger.warning("Stripped foreign-script action reason from %s: %s", manager_name, reason[:80])
                reason = ""
            raw_eid = item.get("entity_id")

            # Normalize script.<script_name> emitted as service instead of script.turn_on + entity_id
            if domain == "script" and service != "turn_on" and not raw_eid:
                raw_eid = f"script.{service}"
                service = "turn_on"

            # Auto-route generic notify.send_message without entity_id to zalo_bot.send_message
            if domain == "notify" and service == "send_message" and not raw_eid:
                domain = "zalo_bot"
                service = "send_message"
                data.setdefault("title", "🏠 Quản gia báo cáo")
                data.setdefault("message", reason or str(parsed.get("summary", "Dạ em xin báo tình hình ngôi nhà ạ.")))

            if domain == "zalo_bot" and service == "send_message":
                data.setdefault("title", "🏠 Quản gia báo cáo")
                data.setdefault("message", reason or str(parsed.get("summary", "Dạ em xin báo tình hình ngôi nhà ạ.")))
                if _FOREIGN_SCRIPT_RE.search(str(data.get("message", ""))) or _FOREIGN_SCRIPT_RE.search(str(data.get("title", ""))):
                    logger.warning("Dropped foreign-script zalo_bot.send_message from %s", manager_name)
                    continue
                raw_eid = None

            eids = (
                [e.strip() for e in str(raw_eid).split(",") if e.strip()]
                if raw_eid
                else [None]
            )
            for single_eid in eids:
                # Never trust LLM-supplied command_origin or auto_confirm!
                actions.append(
                    ProposedAction(
                        domain=domain,
                        service=service,
                        entity_id=single_eid,
                        data=dict(data),
                        reason=reason,
                        manager=manager_name,
                        expected_state=item.get("expected_state"),
                        command_origin=None,
                        auto_confirm=False,
                    )
                )

        no_action = bool(parsed.get("no_action_needed", len(actions) == 0))
        if not actions:
            no_action = True
        summary = str(parsed.get("summary", ""))
        if _FOREIGN_SCRIPT_RE.search(summary):
            logger.warning("Replaced foreign-script summary from %s: %s", manager_name, summary[:80])
            summary = (
                "Dạ hệ thống đã kiểm tra tình trạng ngôi nhà, hiện chưa cần điều chỉnh ạ."
                if no_action
                else "Dạ em đề xuất điều chỉnh thiết bị cho phù hợp với ngôi nhà ạ."
            )

        return AIPlan(
            manager=manager_name,
            summary=summary,
            risk_level=str(parsed.get("risk_level", "low")),
            no_action_needed=no_action,
            conflicts=[str(c) for c in (parsed.get("conflicts") or [])],
            actions=actions,
            raw_response=raw,
        )
