"""FastAPI application entrypoint for AI House Manager."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import os

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from house_manager.api.routes import router
from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.ha.ws_client import HAWebSocketClient
from house_manager.logging_setup import setup_logging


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


_TRUSTED_LOCAL_PEERS: frozenset[str] = frozenset({"127.0.0.1", "::1", "172.30.32.2", "testclient"})


def _check_request_auth(request: Request, configured_token: str) -> JSONResponse | None:
    """Fail-closed API auth middleware trusting ONLY real TCP peer IP (loopback or HA Ingress 172.30.32.2).
    Never trusts X-Ingress-Path or X-Forwarded-For headers."""
    peer_ip = (request.client.host if request.client else "").strip()
    if peer_ip in _TRUSTED_LOCAL_PEERS:
        return None
    token = (configured_token or "").strip()
    if not token:
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "Truy cập trực tiếp từ mạng ngoài bị từ chối (fail-closed) khi chưa cấu hình "
                    "api_secret_token. Hãy truy cập qua Home Assistant Ingress."
                )
            },
        )
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if not auth_hdr.lower().startswith("bearer "):
        return JSONResponse(status_code=401, content={"detail": "Thiếu Bearer Token xác thực."})
    provided = auth_hdr[7:].strip()
    if not provided or not hmac.compare_digest(provided, token):
        return JSONResponse(status_code=401, content={"detail": "API Token không hợp lệ."})
    return None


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
        version=str(config.settings.get("app", {}).get("version", "2.6.2")),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def api_auth_middleware(request: Request, call_next):
        env_token = os.getenv("API_SECRET_TOKEN", "").strip() or config.env.api_secret_token
        denied = _check_request_auth(request, env_token)
        if denied is not None:
            return denied
        return await call_next(request)

    app.include_router(router)
    return app


app = create_app()


if __name__ == "__main__":
    cfg = AppConfig()
    uvicorn.run(
        "house_manager.main:app",
        host=cfg.env.app_host,
        port=cfg.env.app_port,
        reload=False,
    )
