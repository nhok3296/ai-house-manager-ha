"""Tests verifying Home Assistant Add-on compatibility (Supervisor proxy, Ingress, config seeding, Multi-Home setup)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ADDON_ROOT.parent
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.api.routes import router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.ws_client import HAWebSocketClient


def test_supervisor_websocket_url_mapping() -> None:
    assert HAWebSocketClient._to_ws_url("http://supervisor/core") == "ws://supervisor/core/websocket"
    assert HAWebSocketClient._to_ws_url("http://supervisor/core/") == "ws://supervisor/core/websocket"
    assert HAWebSocketClient._to_ws_url("http://192.168.1.50:8123") == "ws://192.168.1.50:8123/api/websocket"
    assert HAWebSocketClient._to_ws_url("https://example.duckdns.org") == "wss://example.duckdns.org/api/websocket"


def test_app_config_supervisor_auto_detection(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    log_dir = tmp_path / "logs"
    cfg_dir.mkdir()
    (cfg_dir / "settings.yaml").write_text("app:\n  default_mode: full_auto\n", encoding="utf-8")

    monkeypatch.setenv("SUPERVISOR_TOKEN", "dummy-supervisor-token")
    monkeypatch.delenv("HA_TOKEN", raising=False)
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "none")

    cfg = AppConfig(base_dir=tmp_path)
    assert cfg.is_ha_addon is True
    assert cfg.env.ha_token == "dummy-supervisor-token"
    assert cfg.env.ha_url == "http://supervisor/core"
    assert cfg.env.llm_fallback_provider == ""
    assert cfg.config_dir == cfg_dir
    assert cfg.log_dir == log_dir


def test_entrypoint_seeds_default_configs_without_overwriting(tmp_path: Path) -> None:
    import entrypoint

    default_dir = tmp_path / "default"
    data_cfg = tmp_path / "data_cfg"
    default_dir.mkdir()
    data_cfg.mkdir()
    (default_dir / "settings.yaml").write_text("default: true\n", encoding="utf-8")
    (default_dir / "policies.yaml").write_text("default_policy: true\n", encoding="utf-8")
    (data_cfg / "settings.yaml").write_text("custom_user: true\n", encoding="utf-8")

    entrypoint._seed_persistent_config(default_dir, data_cfg)
    assert "custom_user: true" in (data_cfg / "settings.yaml").read_text(encoding="utf-8")
    assert "default_policy: true" in (data_cfg / "policies.yaml").read_text(encoding="utf-8")


def test_addon_manifests_and_ingress_ui_paths() -> None:
    repo_meta = yaml.safe_load((REPO_ROOT / "repository.yaml").read_text(encoding="utf-8"))
    assert repo_meta["name"] and repo_meta["url"] and repo_meta["maintainer"]

    addon_cfg = yaml.safe_load((ADDON_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert addon_cfg["slug"] == "ai_house_manager"
    assert addon_cfg["version"] == "2.0.1"
    assert addon_cfg["ingress"] is True
    assert addon_cfg["ingress_port"] == 8765
    assert addon_cfg["homeassistant_api"] is True
    assert "amd64" in addon_cfg["arch"] and "aarch64" in addon_cfg["arch"]

    html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
    assert "function apiUrl(" in html
    assert "fetch(apiUrl(path)" in html
    assert "apiUrl(`/camera/snapshot/" in html
    assert 'id="view-setup"' in html
    assert "/setup/auto-generate" in html
    assert "@media (max-width: 768px)" in html
    assert "safe-area-inset-bottom" in html
    assert "setup-form-grid" in html

    run_sh_bytes = (ADDON_ROOT / "run.sh").read_bytes()
    assert b"\r\n" not in run_sh_bytes


@pytest.mark.asyncio
async def test_multi_home_setup_discover_autogenerate_import_and_toggle_persistence(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _DummyHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.alice", "state": "home", "attributes": {"friendly_name": "Alice"}},
            {"entity_id": "climate.bedroom_ac", "state": "cool", "attributes": {"friendly_name": "Bedroom AC", "temperature": 26}},
            {"entity_id": "binary_sensor.front_door", "state": "off", "attributes": {"friendly_name": "Front Door", "device_class": "door"}},
            {"entity_id": "camera.porch", "state": "idle", "attributes": {"friendly_name": "Porch Camera"}},
            {"entity_id": "weather.city", "state": "cloudy", "attributes": {"friendly_name": "City Weather", "temperature": 27}},
            {"entity_id": "tts.google_vi", "state": "unknown", "attributes": {"friendly_name": "Google TTS"}},
            {"entity_id": "media_player.living_speaker", "state": "idle", "attributes": {"friendly_name": "Living Speaker"}},
            {"entity_id": "vacuum.floor_bot", "state": "docked", "attributes": {"friendly_name": "Floor Bot"}},
        ]
    )
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(_DummyHA(), pe, ctx)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "setup_test.db")
    await mem.initialize()
    notifier = ZaloNotifier(_DummyHA(), enabled=True)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]

    app = FastAPI()
    app.include_router(router)
    app.state.supervisor = sup

    try:
        with TestClient(app) as client:
            # 1. Discover HA entities
            r_disc = client.get("/setup/discover")
            assert r_disc.status_code == 200
            d = r_disc.json()["discovered"]
            assert len(d["persons"]) == 1 and d["persons"][0]["entity_id"] == "person.alice"
            assert len(d["climates"]) == 1 and len(d["cameras"]) == 1

            # 2. Auto-generate starter config for a brand-new home
            r_gen = client.post("/setup/auto-generate")
            assert r_gen.status_code == 200
            gen_hp = r_gen.json()["house_profile"]
            assert "person.alice" in gen_hp["house"]["members"]
            assert gen_hp["house"]["weather_and_rain"]["weather_entity"] == "weather.city"
            assert gen_hp["house"]["routines_entities"]["robot_vacuum"] == "vacuum.floor_bot"
            assert "porch" in sup.config.settings["security_vision"]["camera_map"]

            # 3. Export & Import custom house config with hot-reload
            r_exp = client.get("/setup/config")
            assert r_exp.status_code == 200
            payload = r_exp.json()
            payload["house_profile"]["house"]["name"] = "Biệt thự Hà Nội"
            payload["house_profile"]["house"]["climate_region"] = "temperate_north"
            r_imp = client.post("/setup/config", json=payload)
            assert r_imp.status_code == 200
            assert sup.config.house_profile["house"]["name"] == "Biệt thự Hà Nội"
            assert sup.context_engine.build_snapshot()["season"]["region"] == "temperate_north"

            # 4. Feature toggle persists in SQLite
            r_tog = client.post("/utilities/toggle", json={"feature": "solar_summary", "enabled": False})
            assert r_tog.status_code == 200
            assert r_tog.json()["features"]["solar_summary"] is False

        # Verify persisted toggle survives restart
        from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
        sup.utilities = ButlerUtilitiesEngine(sup, cfg=sup.config.settings.get("butler_utilities"))
        await sup.utilities.load_persisted_state()
        assert sup.utilities.is_enabled("solar_summary") is False
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_action_gateway_handles_silent_read_timeout_and_formats_error() -> None:
    import httpx
    from house_manager.engines.policy_engine import ProposedAction

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    ctx = ContextEngine()
    ctx.load_all_states([{"entity_id": "fan.bedroom_fan", "state": "on", "attributes": {}}])

    # Case 1: call_service raises silent ReadTimeout("") but fan actually turned OFF -> succeeds!
    class _SlowSuccessHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            raise httpx.ReadTimeout("")

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

    gw_ok = ActionGateway(_SlowSuccessHA(), pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    res_ok = await gw_ok.execute_plan(
        [ProposedAction(domain="fan", service="turn_off", entity_id="fan.bedroom_fan")],
        mode="full_auto",
    )
    assert res_ok[0].allowed and res_ok[0].executed and res_ok[0].verified
    assert res_ok[0].after_state == "off"

    # Case 2: call_service raises silent ReadTimeout("") and fan stayed ON -> non-empty diagnostic error
    pe.clear_cooldown("fan.bedroom_fan")
    await ctx.update_state("fan.bedroom_fan", {"entity_id": "fan.bedroom_fan", "state": "on", "attributes": {}})

    class _SlowFailHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            raise httpx.ReadTimeout("")

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "on", "attributes": {}}

    gw_fail = ActionGateway(_SlowFailHA(), pe, ctx, verify_timeout_sec=0.2, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    res_fail = await gw_fail.execute_plan(
        [ProposedAction(domain="fan", service="turn_off", entity_id="fan.bedroom_fan")],
        mode="full_auto",
    )
    assert res_fail[0].allowed and not res_fail[0].executed
    assert res_fail[0].error and "ReadTimeout" in res_fail[0].error
