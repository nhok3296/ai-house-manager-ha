"""Việc 1 — API RBAC Default-Deny & Sensitive GET Redaction Tests."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.engines.memory_engine import MemoryEngine
from house_manager.main import create_app


def _setup_rbac_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mem: MemoryEngine) -> Any:
    cfg_dir = tmp_path / "cfg_rbac"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("house_profile.yaml", "policies.yaml", "settings.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    log_dir = tmp_path / "logs_rbac"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "house_manager.log").write_text(
        "2026-12-30 INFO Bearer secret-token-123 sk-test-key-999\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
    app = create_app()
    app.state.api_rate_limiter = None
    app.state.cognitive_api_tokens = {
        "reader-tok": {"role": "reader", "principal_id": "ha_reader"},
        "op-tok": {"role": "operator", "principal_id": "ha_op"},
    }
    app.state.provenance_settings = {
        "trust_ingress_user_header": True,
        "owner_ha_user_ids": ["owner_1"],
    }

    _cfg_dir = cfg_dir
    _log_dir = log_dir

    class _FakeCfg:
        config_dir = _cfg_dir
        log_dir = _log_dir
        settings = {
            "cognitive_api_tokens": {"secret_tok": "should-never-leak"},
            "llm": {"api_key": "sk-secret-llm-key"},
            "security_vision": {"camera_map": {}},
        }
        house_profile = {"house": {"name": "Test"}}
        policies = {"modes": {}}

    class _FakeUtilities:
        def list_custom_utilities(self):
            return []

    class _FakeSup:
        config = _FakeCfg()
        memory_engine = mem
        utilities = _FakeUtilities()
        _runtime_mode = "readonly"

        def get_health(self):
            return {"status": "ok"}

        async def chat_with_butler(self, message: str, history=None):
            return {"reply": f"ok:{message}", "actions": []}

    app.state.supervisor = _FakeSup()
    return app


def _materialize_path(path_template: str) -> str:
    return re.sub(r"\{[^}]+\}", "test_id", path_template)


@pytest.mark.asyncio
async def test_all_mutating_routes_default_deny_for_reader_and_non_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duyệt toàn bộ app.routes: mọi route ghi (không phải GET/HEAD) trả 401/403 với reader và user không phải chủ."""
    mem = MemoryEngine(db_path=str(tmp_path / "rbac_all.db"))
    await mem.initialize()
    try:
        app = _setup_rbac_app(tmp_path, monkeypatch, mem)

        from house_manager.main import _iter_api_routes

        write_targets: list[tuple[str, str]] = []
        seen_targets: set[tuple[str, str]] = set()
        for route in _iter_api_routes(app.routes):
            methods = set(getattr(route, "methods", set())) - {"GET", "HEAD", "OPTIONS"}
            path = getattr(route, "path", "")
            if not methods or not path:
                continue
            mat_path = _materialize_path(path)
            for m in sorted(methods):
                key = (m, mat_path)
                if key not in seen_targets:
                    seen_targets.add(key)
                    write_targets.append(key)

        assert len(write_targets) >= 20

        # 1. Anonymous LAN -> 401 on every write route
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            for method, path in write_targets:
                r = await lan_client.request(method, path, json={})
                assert r.status_code in (401, 403), f"LAN anonymous {method} {path} returned {r.status_code}"

        # 2. Ingress with reader-tok AND non-owner X-Remote-User-Id -> 401/403 on every write route
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            for hdrs, label in (
                ({"Authorization": "Bearer reader-tok"}, "reader-tok"),
                ({"X-Remote-User-Id": "guest_user"}, "non-owner-ingress"),
                ({}, "ingress-service-reader"),
            ):
                for method, path in write_targets:
                    r = await ing_client.request(method, path, json={}, headers=hdrs)
                    assert r.status_code in (401, 403), (
                        f"{label} {method} {path} expected 401/403, got {r.status_code}"
                    )
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_sensitive_gets_require_admin_and_redact_secrets_while_health_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "rbac_gets.db"))
    await mem.initialize()
    try:
        app = _setup_rbac_app(tmp_path, monkeypatch, mem)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            # /health stays open for Docker HEALTHCHECK
            assert (await ing_client.get("/health")).status_code == 200

            sensitive_gets = (
                "/setup/config",
                "/diagnostics/bundle",
                "/logs/tail",
                "/camera/snapshot/truoc_cong",
                "/ai/chat/history",
            )
            for path in sensitive_gets:
                assert (await ing_client.get(path, headers={"Authorization": "Bearer reader-tok"})).status_code == 403
                assert (await ing_client.get(path, headers={"X-Remote-User-Id": "guest_user"})).status_code == 403

            # Owner can read /setup/config and /logs/tail, and secrets are redacted
            r_cfg = await ing_client.get("/setup/config", headers={"Authorization": "Bearer owner-tok"})
            assert r_cfg.status_code == 200
            assert "should-never-leak" not in r_cfg.text
            assert "sk-secret-llm-key" not in r_cfg.text

            r_logs = await ing_client.get("/logs/tail", headers={"Authorization": "Bearer owner-tok"})
            assert r_logs.status_code == 200
            assert "secret-token-123" not in r_logs.text
            assert "sk-test-key-999" not in r_logs.text

            # /ai/chat: allowed for owner & operator, denied for service_reader & reader
            assert (
                await ing_client.post("/ai/chat", json={"message": "hi"}, headers={"Authorization": "Bearer owner-tok"})
            ).status_code == 200
            assert (
                await ing_client.post("/ai/chat", json={"message": "hi"}, headers={"Authorization": "Bearer op-tok"})
            ).status_code == 200
            assert (
                await ing_client.post("/ai/chat", json={"message": "hi"}, headers={"Authorization": "Bearer reader-tok"})
            ).status_code == 403
            assert (
                await ing_client.post("/ai/chat", json={"message": "hi"})
            ).status_code == 403
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_api_secret_token_when_owner_ha_user_ids_empty_and_middleware_unprotected_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "rbac_empty_owners.db"))
    await mem.initialize()
    try:
        app = _setup_rbac_app(tmp_path, monkeypatch, mem)
        app.state.provenance_settings = {
            "trust_ingress_user_header": True,
            "owner_ha_user_ids": [],
        }

        # Add an unprotected POST route directly to verify main.py middleware default-deny catches it
        @app.post("/test/unprotected-write")
        async def _unprotected_write() -> dict[str, bool]:
            return {"ok": True}

        # 1. Direct LAN with valid API_SECRET_TOKEN still works as token_owner
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            r_ok = await lan_client.post("/test/unprotected-write", headers={"Authorization": "Bearer owner-tok"})
            assert r_ok.status_code == 200
            r_reader = await lan_client.post("/test/unprotected-write", headers={"Authorization": "Bearer reader-tok"})
            assert r_reader.status_code == 403

        # 2. Ingress with X-Remote-User-Id + API_SECRET_TOKEN when owner_ha_user_ids is empty -> 403 conflict
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            r_conflict = await ing_client.post(
                "/test/unprotected-write",
                headers={"Authorization": "Bearer owner-tok", "X-Remote-User-Id": "someone"},
            )
            assert r_conflict.status_code == 403
            r_no_auth = await ing_client.post(
                "/test/unprotected-write",
                headers={"X-Remote-User-Id": "someone"},
            )
            assert r_no_auth.status_code == 403
    finally:
        await mem.close()
