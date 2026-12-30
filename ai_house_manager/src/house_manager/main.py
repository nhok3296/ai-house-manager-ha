"""FastAPI application entrypoint for AI House Manager."""

from __future__ import annotations

from collections import deque
from contextlib import asynccontextmanager
import hmac
import os
import threading
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.routing import Match

from house_manager.api.cognitive_routes import (
    LocalPeerCapability,
    SCOPE_LESSONS_ADMIN,
    TRUSTED_LOCAL_PEERS as _TRUSTED_LOCAL_PEERS,
    resolve_request_auth as _resolve_request_auth,
)
from house_manager.api.routes import router
from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.audit_logger import get_correlation_id, reset_correlation_id, set_correlation_id
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.ha.ws_client import HAWebSocketClient
from house_manager.logging_setup import setup_logging
from house_manager.version import APP_VERSION


def build_supervisor(config: AppConfig) -> Supervisor:
    ha_cfg = config.settings.get("home_assistant", {})
    ev_cfg = config.settings.get("event_engine", {})
    llm_cfg = config.settings.get("llm", {})
    energy_cfg = config.settings.get("energy_limits", {})
    limits_cfg = config.policies.get("limits", {})

    soc_eid = (
        (config.house_profile.get("house") or {})
        .get("energy_system", {})
        .get("key_entities", {})
        .get("battery_soc")
    )
    event_engine = EventEngine(
        dedup_window_sec=float(ev_cfg.get("dedup_window_sec", 5)),
        batch_window_sec=float(ev_cfg.get("batch_window_sec", 4)),
        max_recent_events=int(ev_cfg.get("max_recent_events", 200)),
        important_domains=ev_cfg.get("important_domains"),
        ignored_attributes=ev_cfg.get("ignored_attributes"),
        battery_soc_entity=soc_eid,
    )
    context_engine = ContextEngine(house_profile=config.house_profile)
    ha_rest = HARestClient(
        base_url=config.env.ha_url,
        token=config.env.ha_token,
        timeout_sec=float(ha_cfg.get("request_timeout_sec", 10)),
        verify_ssl=bool(ha_cfg.get("verify_ssl", False)),
    )
    ha_ws = HAWebSocketClient(
        base_url=config.env.ha_url,
        token=config.env.ha_token,
        on_event=event_engine.process_raw_event,
        reconnect_min_sec=float(ha_cfg.get("ws_reconnect_min_sec", 2)),
        reconnect_max_sec=float(ha_cfg.get("ws_reconnect_max_sec", 60)),
        heartbeat_sec=float(ha_cfg.get("ws_heartbeat_sec", 30)),
    )
    ai_brain = AIBrain(
        provider=config.env.llm_provider,
        fallback_provider=config.env.llm_fallback_provider,
        ninerouter_base_url=config.env.ninerouter_base_url,
        ninerouter_api_key=config.env.ninerouter_api_key,
        ninerouter_model=config.env.ninerouter_model,
        ninerouter_vision_model=config.env.ninerouter_vision_model,
        ninerouter_pool_cfg=llm_cfg.get("ninerouter_pool"),
        ai_proxy_base_url=config.env.ai_proxy_base_url,
        ai_proxy_api_key=config.env.ai_proxy_api_key,
        ai_proxy_model=config.env.ai_proxy_model,
        ai_proxy_vision_model=config.env.ai_proxy_vision_model,
        ollama_base_url=config.env.ollama_base_url,
        ollama_model=config.env.ollama_model,
        ollama_vision_model=config.env.ollama_vision_model,
        timeout_sec=float(llm_cfg.get("timeout_sec", 120)),
        primary_remote_timeout_sec=float(llm_cfg.get("primary_remote_timeout_sec", 35)),
        temperature=float(llm_cfg.get("temperature", 0.1)),
        max_tokens=int(llm_cfg.get("max_tokens", 800)),
        fallback_cooldown_sec=float(llm_cfg.get("fallback_cooldown_sec", 300)),
    )
    policy_engine = PolicyEngine(config.policies, energy_limits=energy_cfg)
    ha_rest.set_kill_switch_checker(lambda: policy_engine.kill_switch_active)
    action_gateway = ActionGateway(
        ha_client=ha_rest,
        policy_engine=policy_engine,
        context_engine=context_engine,
        verify_timeout_sec=float(limits_cfg.get("verify_timeout_sec", 6)),
        verify_poll_interval_sec=float(limits_cfg.get("verify_poll_interval_sec", 1)),
    )
    memory_engine = MemoryEngine(config.db_file)
    notif_cfg = config.settings.get("notifications", {})
    zalo_enabled = bool(notif_cfg.get("enabled", True))
    if config.env.zalo_enabled.strip():
        zalo_enabled = config.env.zalo_enabled.strip().lower() in ("1", "true", "yes", "on")
    notifier = ZaloNotifier(
        ha_client=ha_rest,
        enabled=zalo_enabled,
        domain=str(notif_cfg.get("domain", "zalo_bot")),
        service=str(notif_cfg.get("service", "send_message")),
        notify_on_action=bool(notif_cfg.get("notify_on_action", True)),
        notify_on_anomaly=bool(notif_cfg.get("notify_on_anomaly", True)),
        notify_on_startup=bool(notif_cfg.get("notify_on_startup", False)),
        dedup_sec=float(notif_cfg.get("dedup_sec", 15)),
    )

    return Supervisor(
        config=config,
        ha_rest=ha_rest,
        ha_ws=ha_ws,
        event_engine=event_engine,
        context_engine=context_engine,
        ai_brain=ai_brain,
        action_gateway=action_gateway,
        memory_engine=memory_engine,
        notifier=notifier,
    )


_EXPENSIVE_API_PREFIXES: tuple[str, ...] = (
    "/ai/",
    "/approvals/",
    "/actions/",
    "/model/",
    "/setup/",
    "/safety/",
    "/plans/",
    "/proactive/",
    "/security/",
    "/managers/",
    "/cognitive/",
)


class _APIRateLimiter:
    """Bounded per-IP sliding-window HTTP rate limiter protecting API, Cognitive & LLM endpoints from bursts."""

    def __init__(
        self,
        *,
        general_per_min: int = 240,
        mutation_per_min: int = 60,
        cognitive_process_per_min: int = 20,
        cognitive_assert_per_min: int = 30,
        window_sec: float = 60.0,
    ) -> None:
        self.general_per_min = max(0, int(general_per_min))
        self.mutation_per_min = max(0, int(mutation_per_min))
        self.cognitive_process_per_min = max(0, int(cognitive_process_per_min))
        self.cognitive_assert_per_min = max(0, int(cognitive_assert_per_min))
        self.window_sec = max(0.05, float(window_sec))
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def check(self, peer_ip: str, method: str, path: str, now_ts: float | None = None) -> tuple[bool, int]:
        """Return (allowed, retry_after_sec)."""
        m_up = method.upper()
        is_mutating = m_up in ("POST", "PUT", "PATCH", "DELETE")
        if is_mutating and path == "/cognitive/process":
            bucket = "cognitive_process"
            limit = self.cognitive_process_per_min
        elif is_mutating and path == "/cognitive/context/assertion":
            bucket = "cognitive_assert"
            limit = self.cognitive_assert_per_min
        elif is_mutating and any(path.startswith(p) for p in _EXPENSIVE_API_PREFIXES):
            bucket = "mutation"
            limit = self.mutation_per_min
        else:
            bucket = "general"
            limit = self.general_per_min
        if limit <= 0:
            return True, 0
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - self.window_sec
        key = (peer_ip or "unknown", bucket)
        with self._lock:
            if len(self._hits) > 512:
                stale_keys = [k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff]
                for k in stale_keys:
                    self._hits.pop(k, None)
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = int(max(1, round((dq[0] + self.window_sec) - now)))
                return False, retry_after
            dq.append(now)
            return True, 0


def _check_request_auth(request: Request, configured_token: str) -> JSONResponse | None:
    """Fail-closed API auth wrapper preserving exact backward compatibility."""
    denied, principal = _resolve_request_auth(request, configured_token)
    if principal is not None:
        request.state.auth_principal = principal
    return denied


def _iter_api_routes(routes: Any) -> list[APIRoute]:
    """Recursively flatten APIRoute objects across FastAPI _IncludedRouter wrappers."""
    out: list[APIRoute] = []
    for r in routes or ():
        if isinstance(r, APIRoute):
            out.append(r)
        else:
            inner = getattr(r, "original_router", None) or getattr(r, "router", None)
            if inner is not None and hasattr(inner, "routes"):
                out.extend(_iter_api_routes(inner.routes))
            elif hasattr(r, "routes"):
                out.extend(_iter_api_routes(r.routes))
    return out


def create_app() -> FastAPI:
    config = AppConfig()
    setup_logging(config.log_dir, level=config.env.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        supervisor = build_supervisor(config)
        app.state.supervisor = supervisor
        await supervisor.start()
        try:
            yield
        finally:
            await supervisor.stop()

    app = FastAPI(
        title="AI House Manager",
        version=APP_VERSION,
        lifespan=lifespan,
    )
    app.state.local_peer_capability = LocalPeerCapability(secret=os.urandom(32).hex())
    app.state.api_rate_limiter = _APIRateLimiter(
        general_per_min=int(os.getenv("API_RATE_LIMIT_PER_MIN", "240")),
        mutation_per_min=int(os.getenv("API_MUTATION_RATE_LIMIT_PER_MIN", "60")),
        cognitive_process_per_min=int(os.getenv("API_COGNITIVE_PROCESS_PER_MIN", "20")),
        cognitive_assert_per_min=int(os.getenv("API_COGNITIVE_ASSERT_PER_MIN", "30")),
    )

    @app.middleware("http")
    async def api_auth_middleware(request: Request, call_next):
        cid_token = set_correlation_id(request.headers.get("X-Correlation-ID"))
        try:
            env_token = os.getenv("API_SECRET_TOKEN", "").strip() or config.env.api_secret_token
            scoped_tokens = getattr(app.state, "cognitive_api_tokens", None)
            provenance_settings = getattr(app.state, "provenance_settings", None)
            sup_ref = getattr(app.state, "supervisor", None)
            sup_cfg = getattr(sup_ref, "config", None) if sup_ref is not None else config
            sup_settings = getattr(sup_cfg, "settings", None) if sup_cfg is not None else None
            if scoped_tokens is None and isinstance(sup_settings, dict):
                scoped_tokens = sup_settings.get("cognitive_api_tokens")
            if provenance_settings is None and isinstance(sup_settings, dict):
                provenance_settings = sup_settings.get("provenance")
            denied, principal = _resolve_request_auth(
                request,
                env_token,
                scoped_tokens=scoped_tokens,
                local_peer_capability=getattr(app.state, "local_peer_capability", None),
                provenance_settings=provenance_settings if isinstance(provenance_settings, dict) else None,
            )
            if denied is not None:
                denied.headers["X-Correlation-ID"] = get_correlation_id()
                return denied
            if principal is not None:
                request.state.auth_principal = principal
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                # Default-deny for all mutating routes; explicit non-admin exceptions require
                # their own route-level human/operator scope checks (e.g. /ai/chat, /family/items).
                p_obj = getattr(request.state, "auth_principal", None)
                req_path = request.url.path
                is_documented_exception = (
                    req_path in ("/ai/chat", "/predictions/generate", "/plans/structured", "/family/items", "/cognitive/process")
                    or (req_path.startswith("/predictions/") and req_path.endswith("/actual"))
                    or (req_path.startswith("/plans/structured/") and req_path.endswith("/recalculate"))
                    or (req_path.startswith("/family/items/") and req_path.endswith("/complete"))
                )
                has_matching_write_route = any(
                    request.method in (r.methods or set())
                    and r.matches(request.scope)[0] == Match.FULL
                    for r in _iter_api_routes(app.routes)
                )
                if has_matching_write_route and not is_documented_exception:
                    if (
                        p_obj is None
                        or p_obj.principal_kind == "service"
                        or not p_obj.human_verified
                        or not p_obj.has_scope(SCOPE_LESSONS_ADMIN)
                    ):
                        return JSONResponse(
                            status_code=403,
                            headers={"X-Correlation-ID": get_correlation_id()},
                            content={"detail": "Mặc định từ chối: thao tác ghi yêu cầu quyền Human Admin đã xác minh."},
                        )
            limiter: _APIRateLimiter | None = getattr(app.state, "api_rate_limiter", None)
            if limiter is not None and request.url.path != "/":
                peer_ip = (request.client.host if request.client else "").strip()
                allowed, retry_after = limiter.check(peer_ip, request.method, request.url.path)
                if not allowed:
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": str(retry_after), "X-Correlation-ID": get_correlation_id()},
                        content={
                            "detail": (
                                f"Vượt quá giới hạn tần suất gọi API ({request.method} {request.url.path}). "
                                f"Vui lòng thử lại sau {retry_after} giây."
                            )
                        },
                    )
            resp = await call_next(request)
            resp.headers["X-Correlation-ID"] = get_correlation_id()
            return resp
        finally:
            reset_correlation_id(cid_token)

    app.include_router(router)
    return app


app = create_app()


if __name__ == "__main__":
    cfg = AppConfig()
    uvicorn.run(
        "house_manager.main:app",
        host=cfg.env.app_host,
        port=cfg.env.app_port,
        proxy_headers=False,
        reload=False,
    )
