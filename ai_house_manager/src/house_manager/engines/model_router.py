"""Multi-Model Intelligence Router: routes fast / reasoning / vision tasks with usage & cost telemetry."""

from __future__ import annotations

import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Rough USD cost per 1M tokens for comparative telemetry (local Ollama = $0)
_TIER_COST_PER_1M_TOKENS: dict[str, float] = {
    "ollama": 0.0,
    "ai_proxy_router:auto-fast": 0.25,
    "ai_proxy_router:auto-smart": 2.50,
    "ai_proxy_router:auto-vision": 1.20,
    "9router": 1.50,
}


@dataclass
class TierStats:
    calls: int = 0
    successes: int = 0
    failures: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_latency_ms: int = 0
    estimated_cost_usd: float = 0.0
    last_provider: str = ""
    last_model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "successes": self.successes,
            "failures": self.failures,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "avg_latency_ms": int(round(self.total_latency_ms / self.calls)) if self.calls > 0 else 0,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "last_provider": self.last_provider,
            "last_model": self.last_model,
        }


class ModelRouter:
    """Routes tasks by difficulty tier (`fast`, `reasoning`, `vision`) across Ollama / AI Proxy Router / 9Router."""

    def __init__(self, ai_brain: Any, cfg: dict[str, Any] | None = None) -> None:
        self._brain = ai_brain
        self._cfg: dict[str, Any] = dict(cfg or {})
        self._stats: dict[str, TierStats] = {
            "fast": TierStats(),
            "reasoning": TierStats(),
            "vision": TierStats(),
        }
        self._overrides: dict[str, tuple[str, str]] = {}

    def set_tier_override(self, tier: str, provider: str, model: str = "") -> None:
        t = tier.strip().lower()
        if t not in self._stats:
            raise ValueError(f"Tier không hợp lệ: {tier}")
        self._overrides[t] = (provider.strip().lower(), model.strip())

    def clear_tier_override(self, tier: str) -> None:
        self._overrides.pop(tier.strip().lower(), None)

    def _is_provider_configured(self, provider: str) -> bool:
        p = provider.strip().lower()
        if p == "ollama":
            return bool(str(getattr(self._brain, "ollama_base_url", "") or "").strip())
        if p == "ai_proxy_router":
            return bool(str(getattr(self._brain, "ai_proxy_base_url", "") or "").strip())
        if p == "9router":
            return bool(str(getattr(self._brain, "ninerouter_base_url", "") or "").strip())
        return False

    def resolve_route(self, tier: str) -> list[tuple[str, str]]:
        """Return ordered list of `(provider, preferred_model)` candidates for the requested difficulty tier."""
        t = tier.strip().lower()
        if t not in ("fast", "reasoning", "vision"):
            t = "reasoning"

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(prov: str, mod: str = "") -> None:
            p = prov.strip().lower()
            if p and p not in seen and self._is_provider_configured(p):
                seen.add(p)
                candidates.append((p, mod.strip()))

        if t in self._overrides:
            p_ov, m_ov = self._overrides[t]
            _add(p_ov, m_ov)

        primary = str(getattr(self._brain, "provider", "9router") or "9router").strip().lower()
        fallback = str(getattr(self._brain, "fallback_provider", "") or "").strip().lower()

        if t == "fast":
            # Prefer local Ollama for low-cost/low-latency routine tasks -> AI Proxy auto-fast -> 9Router
            _add("ollama", str(getattr(self._brain, "ollama_model", "") or ""))
            _add("ai_proxy_router", "auto-fast")
            _add(primary, "")
            _add("9router", "")
            if fallback:
                _add(fallback, "")
        elif t == "reasoning":
            # Complex multi-factor reasoning prefers cloud/smart model first -> local Ollama fallback
            if primary == "ai_proxy_router":
                _add("ai_proxy_router", "auto-smart")
            elif primary == "9router":
                _add("9router", "")
            _add("ai_proxy_router", "auto-smart")
            _add("9router", "")
            if fallback:
                _add(fallback, "")
            _add("ollama", str(getattr(self._brain, "ollama_model", "") or ""))
        else:
            # vision
            if primary == "ai_proxy_router":
                _add("ai_proxy_router", str(getattr(self._brain, "ai_proxy_vision_model", "auto-vision") or "auto-vision"))
            elif primary == "9router":
                _add("9router", str(getattr(self._brain, "ninerouter_vision_model", "auto") or "auto"))
            _add("ai_proxy_router", str(getattr(self._brain, "ai_proxy_vision_model", "auto-vision") or "auto-vision"))
            _add("9router", str(getattr(self._brain, "ninerouter_vision_model", "auto") or "auto"))
            if fallback:
                _add(fallback, "")
            _add("ollama", str(getattr(self._brain, "ollama_vision_model", "") or ""))

        if not candidates:
            candidates.append((primary, ""))
        return candidates

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        # Rough multilingual char-to-token estimate when provider omits usage metadata
        return max(1, int(round(len(text or "") / 3.5)))

    @staticmethod
    def _estimate_cost(provider: str, model: str, total_tokens: int) -> float:
        p = provider.strip().lower()
        m = model.strip().lower()
        if p == "ollama":
            return 0.0
        rate = _TIER_COST_PER_1M_TOKENS.get(f"{p}:{m}", _TIER_COST_PER_1M_TOKENS.get(p, 1.0))
        return (total_tokens / 1_000_000.0) * rate

    async def complete_json(
        self,
        *,
        tier: str,
        system_prompt: str,
        user_payload: str,
    ) -> dict[str, Any]:
        """Execute a structured JSON LLM call via the best available model for `tier`, with automatic fallback."""
        t_norm = tier.strip().lower() if tier.strip().lower() in self._stats else "reasoning"
        stats = self._stats[t_norm]
        candidates = self.resolve_route(t_norm)
        last_err = ""

        call_fn = self._brain._call_provider
        try:
            sig = inspect.signature(call_fn)
            supports_model_override = (
                "model_override" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            supports_model_override = False

        for idx, (prov, pref_model) in enumerate(candidates):
            t0 = time.perf_counter()
            stats.calls += 1
            try:
                if supports_model_override and pref_model:
                    raw, model_used = await call_fn(
                        prov,
                        system_prompt,
                        user_payload,
                        model_override=pref_model,
                    )
                else:
                    raw, model_used = await call_fn(prov, system_prompt, user_payload)
                lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
                p_tok = self._estimate_tokens(system_prompt + user_payload)
                c_tok = self._estimate_tokens(raw)
                cost = self._estimate_cost(prov, model_used, p_tok + c_tok)
                stats.successes += 1
                stats.prompt_tokens += p_tok
                stats.completion_tokens += c_tok
                stats.total_latency_ms += lat_ms
                stats.estimated_cost_usd += cost
                stats.last_provider = prov
                stats.last_model = model_used
                return {
                    "ok": True,
                    "raw": raw,
                    "tier": t_norm,
                    "provider_used": prov,
                    "model_used": model_used,
                    "used_fallback": idx > 0,
                    "latency_ms": lat_ms,
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "estimated_cost_usd": round(cost, 6),
                    "error": None,
                }
            except Exception as exc:
                lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
                stats.failures += 1
                stats.total_latency_ms += lat_ms
                last_err = f"{prov}: {type(exc).__name__}: {exc}"
                logger.warning("ModelRouter tier=%s failed on %s: %s", t_norm, prov, last_err)
                continue

        return {
            "ok": False,
            "raw": "",
            "tier": t_norm,
            "provider_used": "",
            "model_used": "",
            "used_fallback": True,
            "latency_ms": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "estimated_cost_usd": 0.0,
            "error": last_err or "Không có nguồn AI khả dụng",
        }

    def get_stats(self) -> dict[str, Any]:
        return {
            "routes": {t: self.resolve_route(t) for t in ("fast", "reasoning", "vision")},
            "tiers": {t: st.to_dict() for t, st in self._stats.items()},
            "total_estimated_cost_usd": round(sum(st.estimated_cost_usd for st in self._stats.values()), 6),
        }
