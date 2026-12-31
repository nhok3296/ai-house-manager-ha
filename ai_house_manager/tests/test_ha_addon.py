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
    assert addon_cfg["version"] == "4.3.11"
    assert "ai_proxy_base_url" in addon_cfg["options"]
    assert "ai_proxy_api_key" in addon_cfg["options"]
    assert "ai_proxy_model" in addon_cfg["options"]
    assert "ai_proxy_vision_model" in addon_cfg["options"]
    assert "openai_api_key" not in addon_cfg["options"]
    assert "ai_proxy_router" in addon_cfg["schema"]["llm_provider"]
    assert "openai" not in addon_cfg["schema"]["llm_provider"]
    assert "ollama_vision_model" in addon_cfg["options"]
    assert "ollama_vision_model" in addon_cfg["schema"]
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
    assert "function formatEnergyKwh(" in html
    assert "function parsePowerW(" in html
    assert "if (STATE.polling) return;" in html
    assert "document.hidden" in html
    assert "btn-voice-preview" in html
    assert "/voice/preview" in html
    assert "m.can_press === false" in html
    assert 'value="ai_proxy_router"' in html
    assert 'value="openai"' not in html
    assert 'id="btn-open-add-util"' in html
    assert "/utilities/custom" in html
    assert 'id="butler-chat-form"' in html
    assert "/ai/chat" in html
    assert "/model/config" in html
    assert "/model/test" in html
    assert "overflow-x: clip;" in html
    assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html
    assert "width: 100vw;" not in html
    assert "const fallback = provider === 'ollama' ? '' : 'ollama';" not in html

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

    from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

    app = FastAPI()

    @app.middleware("http")
    async def _test_owner_mw(request, call_next):
        request.state.auth_principal = AuthPrincipal(
            principal_id="test_owner",
            role="owner",
            scopes=ROLE_SCOPES["owner"],
            auth_method="test",
            principal_kind="human",
            human_verified=True,
            human_id="test_owner",
            human_role="owner",
        )
        return await call_next(request)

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

    from tests.helpers_gate import bind_test_gate, gate_execute

    gw_ok = ActionGateway(_SlowSuccessHA(), pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    gate_ok = bind_test_gate(gw_ok)
    res_ok = await gate_execute(
        gate_ok,
        [ProposedAction(domain="fan", service="turn_off", entity_id="fan.bedroom_fan", manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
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
    gate_fail = bind_test_gate(gw_fail)
    res_fail = await gate_execute(
        gate_fail,
        [ProposedAction(domain="fan", service="turn_off", entity_id="fan.bedroom_fan", manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert res_fail[0].allowed and not res_fail[0].executed
    assert res_fail[0].error and "ReadTimeout" in res_fail[0].error


@pytest.mark.asyncio
async def test_v202_runtime_override_persistence_hot_reload_and_auto_discover_battery(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("HA_ADDON", "1")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "readonly")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "none")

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

    def _make_sup(mem: MemoryEngine) -> Supervisor:
        cfg = AppConfig(base_dir=tmp_path)
        ctx = ContextEngine(house_profile=cfg.house_profile)
        ctx.load_all_states(
            [
                {"entity_id": "person.alice", "state": "home", "attributes": {"friendly_name": "Alice"}},
                {"entity_id": "sensor.iphone_battery_level", "state": "85", "attributes": {"device_class": "battery"}},
                {"entity_id": "sensor.cua_nguyen_battery", "state": "100", "attributes": {"device_class": "battery"}},
            ]
        )
        pe = PolicyEngine(cfg.policies)
        gw = ActionGateway(_DummyHA(), pe, ctx)  # type: ignore[arg-type]
        notifier = ZaloNotifier(_DummyHA(), enabled=True)  # type: ignore[arg-type]
        notifier.attach_context(ctx)
        brain = AIBrain(provider=cfg.env.llm_provider, fallback_provider=cfg.env.llm_fallback_provider)
        return Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]

    mem = MemoryEngine(tmp_path / "v202.db")
    await mem.initialize()
    try:
        from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

        sup1 = _make_sup(mem)
        app = FastAPI()

        @app.middleware("http")
        async def _test_owner_mw(request, call_next):
            request.state.auth_principal = AuthPrincipal(
                principal_id="test_owner",
                role="owner",
                scopes=ROLE_SCOPES["owner"],
                auth_method="test",
                principal_kind="human",
                human_verified=True,
                human_id="test_owner",
                human_role="owner",
            )
            return await call_next(request)

        app.include_router(router)
        app.state.supervisor = sup1

        with TestClient(app) as client:
            # 1. Auto-generate must NOT treat phone/door sensor batteries as solar ESS battery_soc
            r_gen = client.post("/setup/auto-generate")
            assert r_gen.status_code == 200
            es = r_gen.json()["house_profile"]["house"]["energy_system"]
            assert es["enabled"] is False
            assert es["key_entities"] == {}

            # 2. Switch mode, zalo_enabled, and model (without forcing ollama fallback)
            assert client.post("/mode", json={"mode": "full_auto", "persist": True}).status_code == 200
            assert client.post("/notify/zalo/toggle", json={"enabled": False}).status_code == 200
            r_mod = client.post("/model/switch", json={"provider": "9router", "model": "kr/claude-haiku-4.5", "persist": True})
            assert r_mod.status_code == 200
            assert sup1.ai_brain.fallback_provider == ""

            # 3. Toggle utility OFF via SQLite, then import settings with it ON -> imported settings must win!
            assert client.post("/utilities/toggle", json={"feature": "solar_summary", "enabled": False}).status_code == 200
            cfg_payload = client.get("/setup/config").json()
            cfg_payload["settings"]["butler_utilities"]["solar_summary"]["enabled"] = True
            cfg_payload["settings"]["llm"]["ninerouter_pool"]["text_models"] = ["kr/claude-haiku-4.5"]
            assert client.post("/setup/config", json={"settings": cfg_payload["settings"]}).status_code == 200
            assert sup1.utilities.is_enabled("solar_summary") is True
            assert sup1.ai_brain.ninerouter_text_pool == ["kr/claude-haiku-4.5"]

        # 4. Restart with same Add-on options -> UI overrides restored!
        sup2 = _make_sup(mem)
        await sup2.restore_runtime_overrides()
        assert sup2.current_mode == "full_auto"
        assert sup2.notifier is not None and sup2.notifier.enabled is False
        assert sup2.ai_brain.ninerouter_model == "kr/claude-haiku-4.5"
        assert sup2.ai_brain.fallback_provider == ""

        # 5. Restart after user explicitly changes Add-on option mode -> new Add-on option wins!
        monkeypatch.setenv("ORCHESTRATOR_MODE", "stage2_basic")
        sup3 = _make_sup(mem)
        await sup3.restore_runtime_overrides()
        assert sup3.current_mode == "stage2_basic"
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_v202_camera_labels_daytime_skip_cover_verify_and_away_batching(tmp_path: Path, monkeypatch) -> None:
    import datetime
    from house_manager.engines.ai_brain import VisionVerificationResult
    from house_manager.engines.policy_engine import ProposedAction

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.settings["security_vision"]["camera_map"] = {
        "truoc_cong": {
            "camera": "camera.truoc_cong",
            "label": "Trước cổng",
            "deterrent_light": None,
            "is_public_sidewalk": True,
            "zone_desc": "Vỉa hè trước cổng",
        }
    }
    cfg.settings["butler_utilities"]["smart_curtain"]["open_morning"] = "07:30"
    cfg.house_profile["house"]["members"] = {"person.alice": "Alice"}
    cfg.house_profile["house"]["routines_entities"]["curtains"] = [
        {"entity_id": "cover.curtain_1"},
        {"entity_id": "cover.curtain_2"},
    ]
    cfg.house_profile["house"]["routines_entities"]["calendar_holiday"] = "calendar.holidays"

    class _MockHA:
        def __init__(self) -> None:
            self.capture_calls = 0
            self.service_calls: list[tuple[str, str, dict[str, Any]]] = []
            self.states: dict[str, dict[str, Any]] = {
                "cover.curtain_1": {"entity_id": "cover.curtain_1", "state": "closed", "attributes": {"device_class": "curtain"}},
                "cover.curtain_2": {"entity_id": "cover.curtain_2", "state": "closed", "attributes": {"device_class": "curtain"}},
            }
            for i in range(1, 8):
                self.states[f"light.room_{i}"] = {"entity_id": f"light.room_{i}", "state": "on", "attributes": {}}

        async def capture_and_fetch_snapshot(self, cam: str, key: str) -> tuple[bytes, str]:
            self.capture_calls += 1
            return b"\xff\xd8\xff\xd9", f"/config/www/ai_security_{key}.jpg"

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            payload = dict(data or {})
            self.service_calls.append((domain, service, payload))
            eid = payload.get("entity_id")
            if domain == "cover" and service == "open_cover" and eid in self.states:
                # Simulate motorized curtain still in transitional 'opening' state during verification
                self.states[eid]["state"] = "opening"
            elif domain == "light" and service == "turn_off" and eid in self.states:
                self.states[eid]["state"] = "off"
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return self.states.get(entity_id, {"entity_id": entity_id, "state": "off", "attributes": {}})

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _MockHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.alice", "state": "home", "attributes": {"friendly_name": "Alice"}},
            {"entity_id": "calendar.holidays", "state": "off", "attributes": {"start_time": "2026-12-25 10:00:00", "message": "Sự kiện hôm nay"}},
            *ha.states.values(),
        ]
    )
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v202_ops.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    brain = AIBrain()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")

    try:
        # 1. Daytime quiet skips BEFORE calling capture_and_fetch_snapshot
        orig_build = ctx.build_snapshot
        monkeypatch.setattr(ctx, "build_snapshot", lambda: {**orig_build(), "local_hour": 14, "local_time": "14:00 25/12/2026"})
        res_skip = await sup.verify_camera_security("truoc_cong", trigger_alert=True)
        assert res_skip["images_analyzed"] == 0
        assert ha.capture_calls == 0

        # 2. Night intruder alert uses configured Vietnamese label "Trước cổng", not raw "truoc_cong"
        monkeypatch.setattr(ctx, "build_snapshot", lambda: {**orig_build(), "local_hour": 23, "local_time": "23:15 25/12/2026"})

        async def _fake_vision(**kwargs: Any) -> VisionVerificationResult:
            return VisionVerificationResult(
                camera_key="truoc_cong",
                verified=True,
                has_real_person=True,
                suspicious=True,
                confidence=0.95,
                activity="Có người leo cổng",
                reason="Khả nghi ban đêm",
            )

        monkeypatch.setattr(brain, "verify_camera_images", _fake_vision)
        res_alert = await sup.verify_camera_security("truoc_cong", trigger_alert=True)
        assert res_alert["should_alert"] is True and ha.capture_calls == 1
        photo_calls = [p for d, s, p in ha.service_calls if d == "zalo_bot" and s == "send_photo"]
        assert photo_calls and "Trước cổng" in photo_calls[0]["caption"]
        assert "truoc_cong" not in photo_calls[0]["caption"]
        monkeypatch.setattr(ctx, "build_snapshot", orig_build)

        # 3. Non-numeric fan percentage on WebSocket state_changed does not crash with ValueError
        await sup._on_state_changed("fan.living", {"entity_id": "fan.living", "state": "on", "attributes": {"percentage": 33}})
        await sup._on_state_changed("fan.living", {"entity_id": "fan.living", "state": "on", "attributes": {"percentage": "unknown"}})

        # 4. Smart curtain uses settings.yaml open_morning=07:30, opens BOTH curtains, and verifies transitional 'opening'
        ha.service_calls.clear()
        res_curt = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 7, 31), now_ts=1000.0)
        assert res_curt.get("smart_curtain") == "open_morning"
        assert ha.states["cover.curtain_1"]["state"] == "opening"
        assert ha.states["cover.curtain_2"]["state"] == "opening"
        # Verify ActionGateway accepted transitional 'opening' (no false "chưa xác nhận" Zalo alert)
        assert not any(
            d == "zalo_bot" and "chưa xác nhận" in str(p.get("message", "")).lower()
            for d, _, p in ha.service_calls
        )

        # 5. Holiday reminder does NOT fire for an event happening TODAY at 10:00
        ha.service_calls.clear()
        res_hol = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 6, 51), now_ts=1100.0)
        assert "holiday_reminder" not in (res_hol.get("morning_routines") or [])

        # 6. Away mode turns off ALL 7 active lights + fan.living (8 devices total, not truncated at 5)
        await ctx.update_state("person.alice", {"entity_id": "person.alice", "state": "not_home", "attributes": {"friendly_name": "Alice"}})
        await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 10, 0), now_ts=2000.0)
        res_away = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 25, 10, 20), now_ts=3200.0)
        turned_off = (res_away.get("away_mode") or {}).get("turned_off") or []
        assert len(turned_off) == 8
        assert all(f"light.room_{i}" in turned_off for i in range(1, 8))

        # 7. PolicyEngine ignores non-ESS phone SOC and honors energy_summary.battery_soc
        snap_ok = {
            "energy_summary": {"battery_soc": {"entity_id": "sensor.deye_cap", "state": "80"}},
            "energy": [{"entity_id": "sensor.iphone_battery_soc", "state": "5"}],
        }
        assert pe._is_energy_stressed(snap_ok) is False
        snap_low = {
            "energy_summary": {"battery_soc": {"entity_id": "sensor.deye_cap", "state": "10"}},
            "energy": [],
        }
        assert pe._is_energy_stressed(snap_low) is True

        # 8. Vision fallback supports ai_proxy_router (not just ollama)
        v_brain = AIBrain(
            provider="9router",
            fallback_provider="ai_proxy_router",
            ai_proxy_base_url="http://homeassistant.local:1236/v1",
            ai_proxy_api_key="sk-proxy-test",
        )
        called_provs: list[str] = []

        async def _fake_call_vis(prov: str, sys_p: str, usr_t: str, imgs: list[str]) -> tuple[str, str]:
            called_provs.append(prov)
            if prov == "9router":
                raise RuntimeError("9router down")
            return '{"has_real_person": false, "suspicious": false, "confidence": 0.9, "activity": "Trống", "reason": "Không có người"}', "auto-vision"

        monkeypatch.setattr(v_brain, "_call_vision_provider", _fake_call_vis)
        v_res = await v_brain.verify_camera_images(
            camera_key="truoc_cong",
            images_bytes=[b"\xff\xd8\xff\xd9"],
            zone_desc="Cổng",
            local_time="23:00",
            local_hour=23,
            family_home=[],
            location="Hà Nội",
        )
        assert called_provs == ["9router", "ai_proxy_router"]
        assert v_res.verified is True and v_res.provider_used == "ai_proxy_router" and v_res.used_fallback is True
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_v203_sqlite_prune_policy_hvac_notifier_dedup_kw_and_nonblocking_ws(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import datetime
    import time
    import httpx
    from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
    from house_manager.engines.policy_engine import ProposedAction

    # 1. SQLite WAL + prune_old_records removes stale rows
    mem = MemoryEngine(tmp_path / "prune.db")
    await mem.initialize()
    try:
        old_ts = time.time() - (45 * 86400)
        await mem.log_event({"timestamp": old_ts, "entity_id": "sensor.old", "domain": "sensor", "severity": "normal", "category": "system"})
        await mem.log_event({"timestamp": time.time(), "entity_id": "sensor.new", "domain": "sensor", "severity": "normal", "category": "system"})
        deleted = await mem.prune_old_records(keep_days=30, max_rows=500)
        assert deleted >= 1
    finally:
        await mem.close()

    # 2. PolicyEngine guards climate.set_hvac_mode (energy stress, user override, no-op) & climate.turn_on no-op
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    snap_stressed = {
        "devices": {"climates": [{"entity_id": "climate.bed_ac", "state": "off"}]},
        "energy_summary": {"offgrid_shed": {"entity_id": "input_boolean.offgrid", "state": "on"}},
    }
    dec_stress = pe.validate_action(
        ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.bed_ac", data={"hvac_mode": "cool"}),
        mode="full_auto",
        context_snapshot=snap_stressed,
    )
    assert dec_stress.allowed is False and "năng lượng" in dec_stress.reason.lower()

    snap_override = {
        "devices": {"climates": [{"entity_id": "climate.bed_ac", "state": "dry"}]},
        "climate_user_override_protected": ["climate.bed_ac"],
    }
    dec_ov = pe.validate_action(
        ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.bed_ac", data={"hvac_mode": "cool"}),
        mode="full_auto",
        context_snapshot=snap_override,
    )
    assert dec_ov.allowed is False and "chỉnh tay" in dec_ov.reason.lower()

    snap_running = {"devices": {"climates": [{"entity_id": "climate.bed_ac", "state": "cool"}]}}
    dec_noop_mode = pe.validate_action(
        ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.bed_ac", data={"hvac_mode": "cool"}),
        mode="full_auto",
        context_snapshot=snap_running,
    )
    assert dec_noop_mode.allowed is False and "trùng" in dec_noop_mode.reason.lower()
    dec_noop_on = pe.validate_action(
        ProposedAction(domain="climate", service="turn_on", entity_id="climate.bed_ac"),
        mode="full_auto",
        context_snapshot=snap_running,
    )
    assert dec_noop_on.allowed is False and "trùng" in dec_noop_on.reason.lower()

    # 3. ActionGateway retains grace window when executed=True & verified=False (no false override on slow echo)
    class _SlowEchoHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            # Still old temp during verify window
            return {"entity_id": entity_id, "state": "cool", "attributes": {"temperature": 26.0}}

        async def close(self) -> None:
            pass

    from tests.helpers_gate import bind_test_gate, gate_execute

    ha = _SlowEchoHA()
    ctx = ContextEngine()
    ctx.load_all_states([{"entity_id": "climate.bed_ac", "state": "cool", "attributes": {"temperature": 26.0}}])
    gw = ActionGateway(ha, PolicyEngine(policies), ctx, verify_timeout_sec=0.1, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    gate = bind_test_gate(gw)
    res_slow = await gate_execute(
        gate,
        [ProposedAction(domain="climate", service="set_temperature", entity_id="climate.bed_ac", data={"temperature": 27.0}, manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert res_slow[0].executed is True and res_slow[0].verified is False
    assert gw.is_ai_action_in_flight("climate.bed_ac", grace_sec=12.0) is True

    # 4. ZaloNotifier suppresses duplicate per-device messages for butler_away/room_away/robot
    notifier = ZaloNotifier(ha, enabled=True)  # type: ignore[arg-type]
    ha.calls.clear()
    sent_dup = await notifier.report_action(
        {"allowed": True, "executed": True, "verified": True, "service": "light.turn_off", "entity_id": "light.a", "manager": "butler_away"}
    )
    assert sent_dup is False and len(ha.calls) == 0

    # 5. Butler _parse_hhmm + kW normalization + priority TTS + offgrid unavailable resilience
    assert ButlerUtilitiesEngine._parse_hhmm("bad_time", (21, 30)) == (21, 30)
    assert ButlerUtilitiesEngine._parse_hhmm("07:15:00", (6, 0)) == (7, 15)
    assert ButlerUtilitiesEngine._power_watts({"pv_total_power": {"state": "4.2", "unit": "kW"}}, "pv_total_power") == 4200.0
    assert ButlerUtilitiesEngine._power_watts({"pv_total_power": {"state": "4200", "unit": "W"}}, "pv_total_power") == 4200.0

    # 6. AIBrain._extract_openai_content surfaces HTTP 200 {"error": ...} as quota-classifiable error
    fake_resp = httpx.Response(200, json={"error": {"message": "rate_limit exceeded"}})
    with pytest.raises(RuntimeError) as exc_info:
        AIBrain._extract_openai_content(fake_resp)
    assert "hết token/quota" in AIBrain._classify_failure_reason("9router", exc_info.value)

    # 7. Supervisor._dispatch_event_batch does NOT block caller on slow LLM handle_event_batch
    cfg = AppConfig(base_dir=tmp_path)
    mem2 = MemoryEngine(tmp_path / "ws_nb.db")
    await mem2.initialize()
    try:
        class _DummyWS:
            connected = True
            reconnect_count = 0
            last_message_age_sec = 0.0
            _on_reconnect = None

            def stop(self) -> None:
                pass

        gw_nb = ActionGateway(ha, PolicyEngine(policies), ctx, verify_timeout_sec=0.1, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw_nb, mem2, notifier=notifier)  # type: ignore[arg-type]
        started = asyncio.Event()

        async def _slow_batch(batch: Any) -> None:
            started.set()
            await asyncio.sleep(0.5)

        monkeypatch.setattr(sup, "handle_event_batch", _slow_batch)
        t0 = time.monotonic()
        await sup._dispatch_event_batch([])
        elapsed = time.monotonic() - t0
        assert elapsed < 0.1
        await asyncio.wait_for(started.wait(), timeout=0.2)
        await sup.stop()
    finally:
        await mem2.close()


@pytest.mark.asyncio
async def test_v204_cover_position_verify_and_vision_only_security_no_text_repeat(tmp_path: Path, monkeypatch) -> None:
    from house_manager.engines.ai_brain import VisionVerificationResult
    from house_manager.engines.event_engine import NormalizedEvent
    from house_manager.engines.policy_engine import ProposedAction
    from house_manager.managers.security_manager import SecurityManager

    # 1. Cover verification accepts current_position progress AND slower direct closed->open flip
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")

    class _CoverPosHA:
        def __init__(self) -> None:
            self.polls = 0
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            self.polls += 1
            if self.polls < 3:
                return {"entity_id": entity_id, "state": "closed", "attributes": {"current_position": 0}}
            # Motor still reports state='closed' while moving, but position increased 0 -> 20
            return {"entity_id": entity_id, "state": "closed", "attributes": {"current_position": 20}}

        async def close(self) -> None:
            pass

    cov_ha = _CoverPosHA()
    cov_ctx = ContextEngine()
    cov_ctx.load_all_states([{"entity_id": "cover.rem_nguyen", "state": "closed", "attributes": {"current_position": 0, "device_class": "curtain"}}])
    from tests.helpers_gate import bind_test_gate, gate_execute

    cov_gw = ActionGateway(cov_ha, PolicyEngine(policies), cov_ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02, verify_cover_timeout_sec=0.5)  # type: ignore[arg-type]
    cov_gate = bind_test_gate(cov_gw)
    cov_res = await gate_execute(
        cov_gate,
        [ProposedAction(domain="cover", service="open_cover", entity_id="cover.rem_nguyen", expected_state="open", manager="api_gateway")],
        mode="full_auto",
        server_origin="user_direct_ui",
    )
    assert cov_res[0].executed is True and cov_res[0].verified is True
    assert "20%" in str(cov_res[0].after_state)

    # 2. EventEngine classifies Frigate *_all_occupancy / *_motorcycle_occupancy / camera.* as normal (never important)
    ev_eng = EventEngine(dedup_window_sec=1.0, batch_window_sec=0.05)
    for non_person_eid, new_st in (
        ("binary_sensor.truoc_cong_all_occupancy", "on"),
        ("binary_sensor.truoc_cong_motorcycle_occupancy", "on"),
        ("binary_sensor.truoc_cong_car_occupancy", "on"),
        ("camera.truoc_cong", "recording"),
    ):
        norm = await ev_eng.process_raw_event(
            {
                "event_type": "state_changed",
                "data": {
                    "entity_id": non_person_eid,
                    "old_state": {"state": "off", "attributes": {}},
                    "new_state": {"state": new_st, "attributes": {}},
                },
            }
        )
        assert norm is not None and norm.severity == "normal", f"{non_person_eid} should be normal, got {norm}"

    # 3. Supervisor: batch with truoc_cong_person_occupancy + truoc_cong_all_occupancy triggers ONLY Vision (photo + single alert + cooldown)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.settings["security_vision"]["camera_map"] = {
        "truoc_cong": {
            "camera": "camera.truoc_cong",
            "label": "Trước cổng",
            "deterrent_light": "light.den_cong",
            "is_public_sidewalk": True,
            "zone_desc": "Vỉa hè trước cổng",
        }
    }
    cfg.settings["security_vision"]["alert_cooldown_sec"] = 300

    class _SecHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.light_state = "off"

        async def capture_and_fetch_snapshot(self, cam: str, key: str) -> tuple[bytes, str]:
            return b"\xff\xd8\xff\xd9", f"/config/www/ai_security_{key}.jpg"

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            if domain == "light" and service == "turn_on":
                self.light_state = "on"
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            if entity_id == "light.den_cong":
                return {"entity_id": entity_id, "state": self.light_state, "attributes": {}}
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    sec_ha = _SecHA()
    sec_ctx = ContextEngine(house_profile=cfg.house_profile)
    sec_ctx.load_all_states(
        [
            {"entity_id": "light.den_cong", "state": "off", "attributes": {"friendly_name": "Đèn cổng"}},
            {"entity_id": "binary_sensor.truoc_cong_person_occupancy", "state": "on", "attributes": {}},
        ]
    )
    sec_gw = ActionGateway(sec_ha, PolicyEngine(cfg.policies), sec_ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    sec_mem = MemoryEngine(tmp_path / "sec_v204.db")
    await sec_mem.initialize()
    sec_notifier = ZaloNotifier(sec_ha, enabled=True)  # type: ignore[arg-type]
    sec_notifier.attach_context(sec_ctx)
    sec_gw.attach_notifier(sec_notifier)
    sec_brain = AIBrain()
    sup = Supervisor(cfg, sec_ha, _DummyWS(), EventEngine(), sec_ctx, sec_brain, sec_gw, sec_mem, notifier=sec_notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")

    try:
        batch = [
            NormalizedEvent(1.0, "binary_sensor.truoc_cong_person_occupancy", "binary_sensor", "off", "on", "Person", "important", "security"),
            NormalizedEvent(1.0, "binary_sensor.truoc_cong_all_occupancy", "binary_sensor", "off", "on", "All", "important", "security"),
        ]
        cam_keys, has_other = sup._extract_camera_keys_from_batch(batch)
        assert cam_keys == ["truoc_cong"]
        assert has_other is False

        # Ensure text-only security_manager is NEVER called for this batch
        manager_calls: list[str] = []

        async def _fail_if_called(m_name: str) -> dict[str, Any]:
            manager_calls.append(m_name)
            return {}

        monkeypatch.setattr(sup, "run_manager_cycle", _fail_if_called)

        orig_build = sec_ctx.build_snapshot
        monkeypatch.setattr(sec_ctx, "build_snapshot", lambda: {**orig_build(), "local_hour": 22, "local_time": "22:00 25/12/2026"})

        async def _fake_vision(**kwargs: Any) -> VisionVerificationResult:
            return VisionVerificationResult(
                camera_key="truoc_cong",
                verified=True,
                has_real_person=True,
                suspicious=True,
                confidence=0.92,
                activity="Người lạ đứng sát cổng",
                reason="Khả nghi ban đêm",
            )

        monkeypatch.setattr(sec_brain, "verify_camera_images", _fake_vision)

        await sup.handle_event_batch(batch)
        assert manager_calls == []
        photo_calls = [p for d, s, p in sec_ha.calls if d == "zalo_bot" and s == "send_photo"]
        text_calls = [p for d, s, p in sec_ha.calls if d == "zalo_bot" and s == "send_message"]
        assert len(photo_calls) == 1
        assert "Trước cổng" in photo_calls[0]["caption"]
        assert "Đã bật đèn" in photo_calls[0]["caption"]
        assert len(text_calls) == 0  # No duplicate light.turn_on text or blind text-only security warning!

        # Second trigger within alert_cooldown_sec (300s) -> suppressed (no repeat!)
        sec_ha.calls.clear()
        await sup.handle_event_batch(batch)
        assert len([p for d, s, p in sec_ha.calls if d == "zalo_bot"]) == 0

        # 4. SecurityManager.slice_context strips camera/Frigate occupancy when security_vision_enabled=True
        sm = SecurityManager()
        sliced = sm.slice_context(
            {
                "security_vision_enabled": True,
                "security": [
                    {"entity_id": "binary_sensor.truoc_cong_person_occupancy", "state": "on"},
                    {"entity_id": "binary_sensor.truoc_cong_all_occupancy", "state": "on"},
                    {"entity_id": "camera.truoc_cong", "state": "recording"},
                    {"entity_id": "lock.main_door", "state": "unlocked"},
                    {"entity_id": "binary_sensor.camera_server_ping", "state": "off"},
                ],
                "presence": [],
                "devices": {"lights": []},
            },
            [],
        )
        sec_ids = [s["id"] for s in sliced["security"]]
        assert "lock.main_door" in sec_ids
        assert "binary_sensor.camera_server_ping" in sec_ids
        assert "binary_sensor.truoc_cong_person_occupancy" not in sec_ids
        assert "binary_sensor.truoc_cong_all_occupancy" not in sec_ids
        assert "camera.truoc_cong" not in sec_ids
    finally:
        await sup.stop()
        await sec_mem.close()


@pytest.mark.asyncio
async def test_v210_butler_voice_ai_generation_fact_guard_tts_clean_and_api(tmp_path: Path, monkeypatch) -> None:
    import datetime
    from house_manager.engines.butler_voice import ButlerVoiceEngine

    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}},
            {"entity_id": "weather.home", "state": "cloudy", "attributes": {"temperature": 25, "humidity": 75}},
        ]
    )

    class _FakeBrain:
        has_healthy_provider = True

        def __init__(self, responses: list[str]) -> None:
            self.responses = list(responses)
            self.prompts: list[str] = []

        async def generate_text(self, sys_p: str, usr_p: str, **kwargs: Any) -> tuple[str, str]:
            self.prompts.append(usr_p)
            return self.responses.pop(0), "kr/claude-haiku-4.5"

    # 1. AI generates varied natural Zalo text while passing recent phrasing to avoid repetition
    brain = _FakeBrain(
        [
            "Dạ sáng nay trời 25 độ dễ chịu lắm ạ, em vừa kéo Rèm phòng Nguyễn mở ra đón nắng rồi nhé!",
            "Dạ nắng sớm vừa lên, em mở Rèm phòng Nguyễn cho phòng thoáng đãng rồi ạ!",
        ]
    )
    voice = ButlerVoiceEngine(ai_brain=brain, context_engine=ctx, cfg={"enabled": True, "use_ai_generation": True})
    out1, m1 = await voice.compose(
        scenario="action_cover_open_cover",
        base_message="Dạ em vừa mở Rèm phòng Nguyễn rồi ạ.",
        channel="zalo",
        required_substrings=["Rèm phòng Nguyễn"],
        now_dt=datetime.datetime(2026, 12, 26, 8, 0),
    )
    out2, m2 = await voice.compose(
        scenario="action_cover_open_cover",
        base_message="Dạ em vừa mở Rèm phòng Nguyễn rồi ạ.",
        channel="zalo",
        required_substrings=["Rèm phòng Nguyễn"],
        now_dt=datetime.datetime(2026, 12, 26, 8, 1),
    )
    assert m1["source"] == "ai" and m2["source"] == "ai"
    assert out1 != out2
    assert "Rèm phòng Nguyễn" in out1 and "Rèm phòng Nguyễn" in out2
    # Second prompt includes previous output so AI avoids repeating itself
    assert out1[:40] in brain.prompts[1]

    # 2. Fact validator rejects AI output that drops key numbers or leaks entity_id -> clean fallback!
    bad_brain = _FakeBrain(
        [
            "Dạ pin nhà mình đang tốt lắm ạ!",  # dropped 18.50 and 91%
            "Dạ em vừa mở cover.rem_nguyen rồi ạ!",  # leaked technical entity_id
        ]
    )
    voice_guard = ButlerVoiceEngine(ai_brain=bad_brain, context_engine=ctx, cfg={"enabled": True, "use_ai_generation": True})
    base_solar = "Mặt trời thu 18.50 kWh, pin 91%."
    g1, gm1 = await voice_guard.compose(scenario="solar_summary", base_message=base_solar, channel="zalo")
    assert gm1["source"] == "template" and g1 == base_solar
    g2, gm2 = await voice_guard.compose(
        scenario="curtain",
        base_message="Dạ em vừa mở Rèm phòng Nguyễn rồi ạ.",
        channel="zalo",
        required_substrings=["Rèm phòng Nguyễn"],
    )
    assert gm2["source"] == "template" and "cover.rem_nguyen" not in g2

    # 3. TTS channel strips emojis and bullet symbols so Google Home reads smoothly
    tts_brain = _FakeBrain(["🤖 • Chào buổi sáng cả nhà! Trời 25 độ xê, chúc gia đình ngày mới vui vẻ ạ ☀️"])
    voice_tts = ButlerVoiceEngine(ai_brain=tts_brain, context_engine=ctx, cfg={"enabled": True, "use_ai_generation": True})
    tts_out, tts_meta = await voice_tts.compose(
        scenario="morning_weather",
        base_message="Chào buổi sáng! 25 độ xê.",
        channel="tts",
        required_substrings=["Chào buổi sáng"],
    )
    assert tts_meta["source"] == "ai"
    assert "🤖" not in tts_out and "☀️" not in tts_out and "•" not in tts_out
    assert "Chào buổi sáng" in tts_out

    # 4. Local template rotation never repeats same index twice in a row
    picks = [voice.pick_local_variant("fridge_open_zalo", "fallback", mins=2) for _ in range(5)]
    assert all(picks[i] != picks[i - 1] for i in range(1, len(picks)))

    # 5. API /voice/config persists in SQLite & /voice/preview returns generated output
    cfg_dir = tmp_path / "cfg_voice"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    class _DummyHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    mem = MemoryEngine(tmp_path / "voice_api.db")
    await mem.initialize()
    try:
        cfg = AppConfig(base_dir=tmp_path)
        gw = ActionGateway(_DummyHA(), PolicyEngine(cfg.policies), ctx)  # type: ignore[arg-type]
        notifier = ZaloNotifier(_DummyHA(), enabled=True)  # type: ignore[arg-type]
        sup = Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
        sup.voice_engine._ai_brain = _FakeBrain(["Dạ nắng sớm dịu quá, em vừa mở Rèm phòng Nguyễn cho phòng sáng sủa rồi ạ!"])

        from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

        app = FastAPI()

        @app.middleware("http")
        async def _test_owner_mw(request, call_next):
            request.state.auth_principal = AuthPrincipal(
                principal_id="test_owner",
                role="owner",
                scopes=ROLE_SCOPES["owner"],
                auth_method="test",
                principal_kind="human",
                human_verified=True,
                human_id="test_owner",
                human_role="owner",
            )
            return await call_next(request)

        app.include_router(router)
        app.state.supervisor = sup

        with TestClient(app) as client:
            r_cfg = client.post("/voice/config", json={"use_ai_generation": True, "style": "cheerful"})
            assert r_cfg.status_code == 200 and r_cfg.json()["style"] == "cheerful"

            r_prev = client.post("/voice/preview", json={"scenario": "curtain_open", "style": "cheerful"})
            assert r_prev.status_code == 200
            body = r_prev.json()
            assert body["source"] == "ai"
            assert "Rèm phòng Nguyễn" in body["generated_message"]

        # Verify style persists across restart (fresh ActionGateway per restart lifecycle)
        gw2 = ActionGateway(_DummyHA(), PolicyEngine(cfg.policies), ctx)  # type: ignore[arg-type]
        sup2 = Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, AIBrain(), gw2, mem, notifier=notifier)  # type: ignore[arg-type]
        await sup2.restore_runtime_overrides()
        assert sup2.voice_engine.style == "cheerful"
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_v220_zalo_mirrors_to_google_home_when_member_home_and_no_double_speak(tmp_path: Path, monkeypatch) -> None:
    import datetime

    cfg_dir = tmp_path / "cfg_mirror"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        src = ADDON_ROOT / "config" / fname
        (cfg_dir / fname).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile["house"]["members"] = {"person.nguyen": "Nguyễn"}
    cfg.settings["butler_utilities"]["google_home_tts"] = {
        "enabled": True,
        "tts_entity": "tts.google_vi_com_vn",
        "speaker_entity": "media_player.google_home",
        "start_time": "06:15",
        "end_time": "22:30",
    }
    cfg.settings["butler_utilities"]["zalo_mirror_tts"] = {
        "enabled": True,
        "mirror_cooldown_sec": 0,
    }

    class _MirrorHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _MirrorHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}},
            {"entity_id": "media_player.google_home", "state": "idle", "attributes": {}},
        ]
    )
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "mirror.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]

    try:
        dt_day = datetime.datetime(2026, 12, 26, 9, 0)
        dt_night = datetime.datetime(2026, 12, 26, 23, 30)

        # 1. Someone home during daytime -> Zalo message mirrors to Google Home with natural spoken units
        ha.calls.clear()
        await notifier.send(
            title="💧 Máy bơm nước đã bật",
            message="Dạ máy bơm nước vừa bật (PV 1.85 kW, pin 82%).",
            scenario="appliance_on",
            now_dt=dt_day,
        )
        tts_calls = [p for d, s, p in ha.calls if d == "tts" and s == "speak"]
        assert len(tts_calls) == 1
        spoken = tts_calls[0]["message"]
        assert "ki lô oát" in spoken and "phần trăm" in spoken and "💧" not in spoken

        # 2. Quiet night hours (23:30) -> non-urgent Zalo does NOT speak on speaker
        ha.calls.clear()
        await notifier.send(
            title="💡 Quản gia báo cáo",
            message="Dạ em vừa tắt đèn hành lang rồi ạ.",
            scenario="action_light_turn_off",
            now_dt=dt_night,
        )
        assert len([p for d, s, p in ha.calls if d == "tts"]) == 0

        # 3. Urgent security intruder alert DOES speak on speaker even at night while family is home
        ha.calls.clear()
        await notifier.send_camera_alert_photo(
            "camera.truoc_cong",
            "truoc_cong",
            "Phát hiện người khả nghi trước cổng",
            existing_photo_path="/config/www/ai_security_truoc_cong.jpg",
            camera_label="Trước cổng",
        )
        assert len([p for d, s, p in ha.calls if d == "tts" and s == "speak"]) == 1

        # 4. Speaker currently playing music -> skip non-urgent mirror
        await ctx.update_state("media_player.google_home", {"entity_id": "media_player.google_home", "state": "playing", "attributes": {}})
        ha.calls.clear()
        await notifier.send(title="☀️ Tổng kết", message="Mặt trời thu 18.5 kWh.", scenario="solar_summary", now_dt=dt_day)
        assert len([p for d, s, p in ha.calls if d == "tts"]) == 0
        await ctx.update_state("media_player.google_home", {"entity_id": "media_player.google_home", "state": "idle", "attributes": {}})

        # 5. Nobody home -> NEVER mirrors to speaker
        await ctx.update_state("person.nguyen", {"entity_id": "person.nguyen", "state": "not_home", "attributes": {"friendly_name": "Nguyễn"}})
        ha.calls.clear()
        await notifier.send(title="💧 Máy bơm", message="Dạ máy bơm vừa bật ạ.", scenario="appliance_on", now_dt=dt_day)
        assert len([p for d, s, p in ha.calls if d == "tts"]) == 0

        # 6. Toggle zalo_mirror_tts OFF -> stops mirroring even when home
        await ctx.update_state("person.nguyen", {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}})
        sup.utilities.set_feature_enabled("zalo_mirror_tts", False)
        ha.calls.clear()
        await notifier.send(title="💧 Máy bơm", message="Dạ máy bơm vừa bật ạ.", scenario="appliance_on", now_dt=dt_day)
        assert len([p for d, s, p in ha.calls if d == "tts"]) == 0
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v221_policy_and_gateway_block_hallucinated_nonexistent_entities() -> None:
    from house_manager.engines.policy_engine import ProposedAction

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")

    class _StrictHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "cool", "attributes": {"temperature": 26.0}}

    ha = _StrictHA()
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "climate.gssmartac_cdb4", "state": "cool", "attributes": {"temperature": 26.0, "friendly_name": "Điều hòa phòng Nguyễn"}},
            {"entity_id": "fan.kitchen_fan", "state": "on", "attributes": {"percentage": 33}},
        ]
    )
    from tests.helpers_gate import bind_test_gate, gate_execute

    gw = ActionGateway(ha, PolicyEngine(policies), ctx)  # type: ignore[arg-type]
    notifier = ZaloNotifier(ha, enabled=True)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    gw.attach_notifier(notifier)
    gate = bind_test_gate(gw)

    # Hallucinated AC entity (e.g. climate.daikin_ac_bep) MUST be blocked with ZERO HA calls & ZERO Zalo spam!
    res = await gate_execute(
        gate,
        [
            ProposedAction(
                domain="climate",
                service="set_temperature",
                entity_id="climate.daikin_ac_bep",
                data={"temperature": 25.0},
                reason="Tình trạng mát/lạnh...",
                manager="home_manager",
            )
        ],
        mode="full_auto",
        server_origin="ai_proactive",
    )
    assert res[0].allowed is False
    assert res[0].executed is False
    assert "không tồn tại" in res[0].policy_reason.lower()
    assert len(ha.calls) == 0


@pytest.mark.asyncio
async def test_v222_energy_light_guard_home_off_ac_guard_and_cjk_filter() -> None:
    from house_manager.engines.butler_voice import ButlerVoiceEngine
    from house_manager.engines.policy_engine import ProposedAction
    from house_manager.managers.energy_manager import EnergyManager
    from house_manager.managers.home_manager import HomeManager

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    pe = PolicyEngine(policies, {"min_safe_soc_pct": 15, "low_soc_warning_pct": 25})

    # 1. EnergyManager must NEVER have light.turn_off and PolicyEngine blocks it even when off-grid
    em = EnergyManager()
    assert "light.turn_off" not in em.allowed_services

    snap_cooking_ongrid = {
        "known_entity_ids": {
            "light.den_downlight_bep",
            "climate.gssmartac_cdb4",
            "fan.phongbome_fan",
        },
        "presence": [{"entity_id": "person.nguyen", "state": "home"}],
        "energy_summary": {
            "battery_soc": {"entity_id": "sensor.inverter_battery", "state": "56"},
            "load_power": {"entity_id": "sensor.inverter_load_power", "state": "8400"},
            "offgrid_shed": {"entity_id": "input_boolean.offgrid_load_shed", "state": "off"},
        },
        "climate_details": {
            "units": [{"entity_id": "climate.gssmartac_cdb4", "hvac_mode": "off", "setpoint": 26.0}]
        },
        "fan_details": [{"entity_id": "fan.phongbome_fan", "state": "off", "percentage": 0}],
        "devices": {
            "lights": [{"entity_id": "light.den_downlight_bep", "state": "on"}],
            "climates": [{"entity_id": "climate.gssmartac_cdb4", "state": "off"}],
            "fans": [{"entity_id": "fan.phongbome_fan", "state": "off"}],
        },
    }

    # EnergyManager cannot turn off kitchen light OR AC/fan when ON-GRID with SOC=56%
    d_em_light = pe.validate_action(
        ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight_bep", manager="energy_manager"),
        mode="full_auto",
        context_snapshot=snap_cooking_ongrid,
    )
    assert d_em_light.allowed is False
    assert "đèn" in d_em_light.reason.lower()

    snap_ongrid_ac_running = {
        **snap_cooking_ongrid,
        "climate_details": {"units": [{"entity_id": "climate.gssmartac_cdb4", "hvac_mode": "cool", "setpoint": 26.0}]},
        "devices": {
            **snap_cooking_ongrid["devices"],
            "climates": [{"entity_id": "climate.gssmartac_cdb4", "state": "cool"}],
        },
    }
    d_em_ac_ongrid = pe.validate_action(
        ProposedAction(domain="climate", service="turn_off", entity_id="climate.gssmartac_cdb4", manager="energy_manager"),
        mode="full_auto",
        context_snapshot=snap_ongrid_ac_running,
    )
    assert d_em_ac_ongrid.allowed is False
    assert "điện lưới" in d_em_ac_ongrid.reason.lower()

    # When off-grid outage happens: EnergyManager CAN shed AC, but STILL CANNOT turn off kitchen light!
    snap_offgrid = {
        **snap_ongrid_ac_running,
        "energy_summary": {
            "battery_soc": {"entity_id": "sensor.inverter_battery", "state": "20"},
            "offgrid_shed": {"entity_id": "input_boolean.offgrid_load_shed", "state": "on"},
        },
    }
    assert pe.validate_action(
        ProposedAction(domain="climate", service="turn_off", entity_id="climate.gssmartac_cdb4", manager="energy_manager"),
        mode="full_auto",
        context_snapshot=snap_offgrid,
    ).allowed is True
    assert pe.validate_action(
        ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight_bep", manager="energy_manager"),
        mode="full_auto",
        context_snapshot=snap_offgrid,
    ).allowed is False

    # EnergyManager.evaluate() strips climate/fan turn_off when ON-GRID & SOC=56%
    captured_em: dict[str, Any] = {}

    class _CaptureBrain:
        async def reason(self, manager_name, system_prompt, context_payload, allowed_tools_desc):
            captured_em[manager_name] = {"ctx": context_payload, "tools": list(allowed_tools_desc)}
            from house_manager.engines.ai_brain import AIPlan

            return AIPlan(manager=manager_name, summary="OK", no_action_needed=True, actions=[])

    await em.evaluate(_CaptureBrain(), snap_cooking_ongrid, [])  # type: ignore[arg-type]
    assert captured_em["energy_manager"]["tools"] == ["zalo_bot.send_message"]
    assert captured_em["energy_manager"]["ctx"]["load_shedding_allowed"] is False

    # 2. HomeManager strips climate.* when 0 ACs running and strips light.* when family is home
    hm = HomeManager()
    assert "climate.turn_on" not in hm.allowed_services
    assert "fan.turn_on" not in hm.allowed_services
    await hm.evaluate(_CaptureBrain(), snap_cooking_ongrid, [])  # type: ignore[arg-type]
    hm_tools = captured_em["home_manager"]["tools"]
    assert not any(t.startswith("climate.") for t in hm_tools)
    assert not any(t.startswith("light.") for t in hm_tools)
    assert not any(t.startswith("fan.") for t in hm_tools)
    assert captured_em["home_manager"]["ctx"]["active_ac_count"] == 0

    # PolicyEngine blocks HomeManager from touching OFF AC or turning off kitchen light while family is home
    assert pe.validate_action(
        ProposedAction(domain="climate", service="set_temperature", entity_id="climate.gssmartac_cdb4", data={"temperature": 27.0}, manager="home_manager"),
        mode="full_auto",
        context_snapshot=snap_cooking_ongrid,
    ).allowed is False
    assert pe.validate_action(
        ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.gssmartac_cdb4", data={"hvac_mode": "cool"}, manager="home_manager"),
        mode="full_auto",
        context_snapshot=snap_cooking_ongrid,
    ).allowed is False
    assert pe.validate_action(
        ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight_bep", manager="home_manager"),
        mode="full_auto",
        context_snapshot=snap_cooking_ongrid,
    ).allowed is False
    # Deterministic room-away utility is STILL allowed to turn off forgotten lights
    assert pe.validate_action(
        ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight_bep", manager="butler_room_away"),
        mode="full_auto",
        context_snapshot=snap_cooking_ongrid,
    ).allowed is True

    # 3. CJK / Chinese leak filter in ButlerVoiceEngine & AIBrain + no AC parrot example in prompt
    class _ChineseLeakBrain:
        has_healthy_provider = True

        async def generate_text(self, *args, **kwargs):
            return (
                "Dạ em vừa tắt Đèn trần phòng ngủ Bố Mẹ rồi ạ. Trời ngoài vẫn còn hơi阴冷，关掉卧室的灯可以节省一些电。",
                "qwen2.5:7b",
            )

    voice = ButlerVoiceEngine(ai_brain=_ChineseLeakBrain())
    base_vi = "Dạ em vừa tắt Đèn trần phòng ngủ Bố Mẹ rồi ạ."
    out_text, meta = await voice.compose(
        scenario="action_light_turn_off",
        base_message=base_vi,
        channel="zalo",
        required_substrings=["Đèn trần phòng ngủ Bố Mẹ"],
    )
    assert meta["source"] == "template"
    assert out_text == base_vi
    assert "阴" not in out_text and "关" not in out_text

    # AIBrain._parse_plan strips CJK summary/reason and drops CJK zalo_bot messages
    cjk_plan = AIBrain._parse_plan(
        "energy_manager",
        '{"summary":"关闭灯光可以省电","no_action_needed":false,"actions":['
        '{"domain":"zalo_bot","service":"send_message","data":{"title":"Báo cáo","message":"天气阴冷关灯省电"},"reason":"省电"}'
        "]}",
    )
    assert "关" not in cjk_plan.summary and "省" not in cjk_plan.summary
    assert len(cjk_plan.actions) == 0
    assert cjk_plan.no_action_needed is True

    # AIBrain.reason() prompt must NOT include the old AC parrot example
    captured_prompt = ""
    brain = AIBrain(provider="ollama", fallback_provider="")

    async def _fake_call(provider, sys_p, usr_m):
        nonlocal captured_prompt
        captured_prompt = usr_m
        return '{"summary":"Ổn định","no_action_needed":true,"actions":[]}', "qwen2.5:7b"

    brain._call_provider = _fake_call  # type: ignore[method-assign]
    await brain.reason("home_manager", "sys", {}, [])
    assert "tăng nhẹ điều hòa" not in captured_prompt


@pytest.mark.asyncio
async def test_v223_silent_on_ai_quota_and_fallback_failover() -> None:
    class _SpyHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            self.calls.append((domain, service, dict(data or {})))
            return []

    ha = _SpyHA()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)  # type: ignore[arg-type]

    # Switching to backup / out-of-token / 429 / cooldown must NEVER send Zalo or TTS
    assert (
        await notifier.report_anomaly(
            "ai_brain",
            "medium",
            "Đã tự động chuyển sang AI dự phòng 'ollama' (qwen2.5:7b). Lý do: 9router hết token/quota (HTTP 429)",
        )
        is False
    )
    assert (
        await notifier.report_anomaly(
            "ai_brain",
            "medium",
            "AI lỗi ở energy_manager: Toàn bộ model 9router đang hết quota hoặc tạm nghỉ cooldown",
        )
        is False
    )
    assert len(ha.calls) == 0

    # Real HA disconnect anomaly still notifies normally
    assert (
        await notifier.report_anomaly("supervisor", "high", "Mất kết nối HA REST: timeout")
        is True
    )
    assert len(ha.calls) == 1


@pytest.mark.asyncio
async def test_v224_member_kinship_titles_preserved_and_misgendering_blocked() -> None:
    from house_manager.engines.butler_voice import ButlerVoiceEngine

    profile = {
        "house": {
            "members": {
                "person.nguyen": "Nguyễn",
                "person.thu": "Thư",
                "person.thuan": "Mẹ Thuận",
                "person.uyen": "Chị Uyên",
            },
            "member_profiles": {
                "person.nguyen": {"name": "Nguyễn", "role": "Chủ nhà"},
                "person.thu": {"name": "Thư", "role": "Vợ chủ nhà"},
                "person.thuan": {"name": "Thuận", "role": "Mẹ chủ nhà", "note": "Mẹ Thuận"},
                "person.uyen": {"name": "Uyên", "role": "Chị chủ nhà"},
            },
        }
    }
    ctx = ContextEngine(house_profile=profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyen"}},
            {"entity_id": "person.thu", "state": "home", "attributes": {"friendly_name": "Thu"}},
            {"entity_id": "person.thuan", "state": "home", "attributes": {"friendly_name": "Thuan"}},
        ]
    )

    # 1. ContextEngine preserves full "Mẹ Thuận" display label + role + note
    snap = ctx.build_snapshot()
    thuan_entry = next(p for p in snap["presence"] if p["entity_id"] == "person.thuan")
    assert thuan_entry["name"] == "Mẹ Thuận"
    assert thuan_entry["role"] == "Mẹ chủ nhà"
    assert thuan_entry["note"] == "Mẹ Thuận"

    # 2. ButlerVoiceEngine includes full title & role in live context prompt
    captured_user_prompt = ""

    class _WrongTitleBrain:
        has_healthy_provider = True

        async def generate_text(self, sys_p, user_p, **kwargs):
            nonlocal captured_user_prompt
            captured_user_prompt = user_p
            return (
                "Dạ em đã cho robot bắt đầu dọn dẹp rồi ạ. Anh Nguyễn, chị Thư với anh Thuận cứ yên tâm nghỉ ngơi nhé!",
                "fake-model",
            )

    voice = ButlerVoiceEngine(ai_brain=_WrongTitleBrain(), context_engine=ctx)
    base_msg = "Dạ đến giờ dọn nhà, em đã cho robot hút bụi bắt đầu chạy rồi ạ!"
    out_text, meta = await voice.compose(scenario="robot_start_zalo", base_message=base_msg, channel="zalo")
    assert "Mẹ Thuận (Mẹ chủ nhà" in captured_user_prompt
    # Validator MUST reject "anh Thuận" and fall back cleanly!
    assert meta["source"] == "template"
    assert out_text == base_msg
    assert "anh thuận" not in out_text.lower()

    # 3. Respectful addressing ("Cô Thuận" / "Mẹ Thuận") is accepted normally
    class _RightTitleBrain:
        has_healthy_provider = True

        async def generate_text(self, sys_p, user_p, **kwargs):
            return (
                "Dạ chào buổi chiều cả nhà, em đã cho robot bắt đầu dọn dẹp rồi ạ. Cả nhà cùng Cô Thuận cứ yên tâm nghỉ ngơi nhé!",
                "fake-model",
            )

    voice_ok = ButlerVoiceEngine(ai_brain=_RightTitleBrain(), context_engine=ctx)
    ok_text, ok_meta = await voice_ok.compose(scenario="robot_start_zalo", base_message=base_msg, channel="zalo")
    assert ok_meta["source"] == "ai"
    assert "Cô Thuận" in ok_text


@pytest.mark.asyncio
async def test_v230_ai_proxy_router_provider_and_reject_openai(tmp_path: Path, monkeypatch) -> None:
    import httpx

    brain = AIBrain(
        provider="ai_proxy_router",
        fallback_provider="",
        ai_proxy_base_url="http://homeassistant.local:1236/v1",
        ai_proxy_api_key="sk-proxy-demo123",
        ai_proxy_model="auto-ai",
        ai_proxy_vision_model="auto-vision",
    )
    assert brain.active_provider == "ai_proxy_router"
    assert brain.active_model == "auto-ai"
    assert brain._ai_proxy_health_url() == "http://homeassistant.local:1236/health"

    captured_calls: list[dict[str, Any]] = []

    async def _fake_compat(base_url, headers, model, system_prompt, user_msg, timeout):
        captured_calls.append({"base_url": base_url, "headers": dict(headers), "model": model})
        return '{"summary":"Mọi thứ ổn định","risk_level":"low","no_action_needed":true,"actions":[]}'

    brain._call_openai_compat = _fake_compat  # type: ignore[method-assign]
    plan = await brain.reason("home_manager", "sys", {}, [])
    assert plan.error is None
    assert plan.provider_used == "ai_proxy_router"
    assert plan.model_used == "auto-ai"
    assert captured_calls[0]["base_url"] == "http://homeassistant.local:1236/v1"
    assert captured_calls[0]["headers"]["Authorization"] == "Bearer sk-proxy-demo123"
    assert captured_calls[0]["headers"]["X-AI-Proxy-Cache"] == "bypass"

    # Verify /model/switch API accepts ai_proxy_router and rejects removed openai
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _DummyHA:
        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _DummyHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "proxy_api.db")
    await mem.initialize()
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem)  # type: ignore[arg-type]
    from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

    app = FastAPI()

    @app.middleware("http")
    async def _test_owner_mw(request, call_next):
        request.state.auth_principal = AuthPrincipal(
            principal_id="test_owner",
            role="owner",
            scopes=ROLE_SCOPES["owner"],
            auth_method="test",
            principal_kind="human",
            human_verified=True,
            human_id="test_owner",
            human_role="owner",
        )
        return await call_next(request)

    app.state.supervisor = sup
    app.include_router(router)
    client = TestClient(app)

    try:
        r_bad = client.post("/model/switch", json={"provider": "openai", "model": "gpt-4o-mini", "persist": False})
        assert r_bad.status_code == 400
        r_ok = client.post("/model/switch", json={"provider": "ai_proxy_router", "model": "auto-fast", "persist": False})
        assert r_ok.status_code == 200
        assert r_ok.json()["primary_provider"] == "ai_proxy_router"
        assert r_ok.json()["primary_model"] == "auto-fast"

        # list_models gracefully falls back to AI Proxy aliases when server is offline
        monkeypatch.setattr(httpx.AsyncClient, "get", lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("offline")))
        aliases = await brain.list_models("ai_proxy_router")
        assert "auto-ai" in aliases and "auto-vision" in aliases and "auto-fast" in aliases
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v230_custom_utilities_crud_execution_persistence_and_builtin_filter(tmp_path: Path, monkeypatch) -> None:
    import datetime

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _CustomHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.states: dict[str, dict[str, Any]] = {
                "light.den_san": {"entity_id": "light.den_san", "state": "on", "attributes": {"friendly_name": "Đèn sân"}},
                "binary_sensor.cua_ban_cong": {"entity_id": "binary_sensor.cua_ban_cong", "state": "off", "attributes": {"friendly_name": "Cửa ban công"}},
                "switch.may_bom": {"entity_id": "switch.may_bom", "state": "off", "attributes": {"friendly_name": "Máy bơm"}},
                "person.chu_nha": {"entity_id": "person.chu_nha", "state": "home", "attributes": {"friendly_name": "Chủ nhà"}},
            }

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            d = dict(data or {})
            self.calls.append((domain, service, d))
            eid = d.get("entity_id")
            if eid in self.states:
                if service == "turn_off":
                    self.states[eid]["state"] = "off"
                elif service == "turn_on":
                    self.states[eid]["state"] = "on"
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return dict(self.states.get(entity_id) or {"entity_id": entity_id, "state": "off", "attributes": {}})

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _CustomHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(ha.states.values()))
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "custom_utils.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")

    from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

    app = FastAPI()

    @app.middleware("http")
    async def _test_owner_mw(request, call_next):
        request.state.auth_principal = AuthPrincipal(
            principal_id="test_owner",
            role="owner",
            scopes=ROLE_SCOPES["owner"],
            auth_method="test",
            principal_kind="human",
            human_verified=True,
            human_id="test_owner",
            human_role="owner",
        )
        return await call_next(request)

    app.state.supervisor = sup
    app.include_router(router)
    client = TestClient(app)

    try:
        # 1. Generic empty house: solar/curtain/robot built-ins marked applicable=False, daily_briefing=True
        st0 = client.get("/utilities/status").json()
        assert st0["builtin_meta"]["solar_summary"]["applicable"] is False
        assert st0["builtin_meta"]["smart_curtain"]["applicable"] is False
        assert st0["builtin_meta"]["robot_vacuum"]["applicable"] is False
        assert st0["builtin_meta"]["daily_briefing"]["applicable"] is True

        # 2. User edits built-in schedule hot via API
        r_cfg = client.post("/utilities/builtin/config", json={"feature": "daily_briefing", "updates": {"time": "22:00"}})
        assert r_cfg.status_code == 200
        assert r_cfg.json()["daily_briefing_time"] == "22:00"

        # 3. User adds all 4 custom utility types via API
        r_act = client.post(
            "/utilities/custom",
            json={
                "type": "schedule_action",
                "name": "Tắt đèn sân 22:30",
                "time": "22:30",
                "entity_id": "light.den_san",
                "service": "turn_off",
                "notify_channel": "zalo",
            },
        )
        assert r_act.status_code == 200
        uid_act = r_act.json()["item"]["id"]

        r_rem = client.post(
            "/utilities/custom",
            json={
                "type": "schedule_reminder",
                "name": "Uống thuốc tối",
                "time": "20:00",
                "message": "Dạ đến giờ uống thuốc rồi ạ!",
                "presence_condition": "home",
                "notify_channel": "zalo",
            },
        )
        assert r_rem.status_code == 200
        uid_rem = r_rem.json()["item"]["id"]

        r_watch = client.post(
            "/utilities/custom",
            json={
                "type": "state_watch",
                "name": "Báo mở cửa ban công quá 2 phút",
                "entity_id": "binary_sensor.cua_ban_cong",
                "operator": "eq",
                "target_value": "on",
                "for_seconds": 120,
                "cooldown_minutes": 10,
                "notify_channel": "zalo",
                "message": "Dạ {name} mở khoảng {duration_min} phút chưa đóng ạ!",
            },
        )
        assert r_watch.status_code == 200
        uid_watch = r_watch.json()["item"]["id"]

        r_maint = client.post(
            "/utilities/custom",
            json={
                "type": "maintenance",
                "name": "Vệ sinh điều hòa phòng khách",
                "interval_days": 60,
                "last_done_date": "2026-09-01",
            },
        )
        assert r_maint.status_code == 200
        uid_maint = r_maint.json()["item"]["id"]

        # 4. Tick at 20:00 fires schedule_reminder; tick at 22:30 turns off light.den_san via ActionGateway!
        ha.calls.clear()
        t_20 = datetime.datetime(2026, 12, 26, 20, 0)
        res_20 = await sup.utilities.tick(now_dt=t_20, now_ts=1000.0)
        assert uid_rem in res_20.get("custom_utilities", [])
        assert any(d == "zalo_bot" and "uống thuốc" in p.get("message", "").lower() for d, s, p in ha.calls)

        ha.calls.clear()
        t_2230 = datetime.datetime(2026, 12, 26, 22, 30)
        res_2230 = await sup.utilities.tick(now_dt=t_2230, now_ts=2000.0)
        assert uid_act in res_2230.get("custom_utilities", [])
        assert any(d == "light" and s == "turn_off" and p.get("entity_id") == "light.den_san" for d, s, p in ha.calls)

        # 5. State watch triggers after sustained 120s
        await ctx.update_state("binary_sensor.cua_ban_cong", {"entity_id": "binary_sensor.cua_ban_cong", "state": "on", "attributes": {"friendly_name": "Cửa ban công"}})
        ha.calls.clear()
        res_w1 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 26, 10, 0), now_ts=5000.0)
        assert uid_watch not in res_w1.get("custom_utilities", [])
        res_w2 = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 26, 10, 3), now_ts=5130.0)
        assert uid_watch in res_w2.get("custom_utilities", [])
        assert any(d == "zalo_bot" and "Cửa ban công" in p.get("message", "") for d, s, p in ha.calls)

        # 6. Custom maintenance appears in maintenance status (due!) and mark_maintenance_done updates date cleanly
        maint_list = sup.utilities.get_maintenance_status(now_dt=datetime.datetime(2026, 12, 26, 9, 0))
        cm = next(m for m in maint_list if m.get("custom_id") == uid_maint)
        assert cm["is_due"] is True and cm["can_press"] is True
        st_done = await sup.utilities.mark_maintenance_done(f"custom:{uid_maint}", now_dt=datetime.datetime(2026, 12, 26, 9, 5))
        cm2 = next(m for m in st_done["maintenance"] if m.get("custom_id") == uid_maint)
        assert cm2["last_date"] == "2026-12-26" and cm2["is_due"] is False

        # 7. Persistence across fresh Supervisor reload + update + delete
        sup.utilities._custom_utilities.clear()
        await sup.utilities.load_persisted_state()
        assert len(sup.utilities.list_custom_utilities()) == 4

        r_del = client.delete(f"/utilities/custom/{uid_act}")
        assert r_del.status_code == 200
        assert len(r_del.json()["status"]["custom_utilities"]) == 3
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v240_butler_chat_learned_preferences_and_live_provider_config(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _ChatHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.states: dict[str, dict[str, Any]] = {
                "light.den_downlight": {"entity_id": "light.den_downlight", "state": "on", "attributes": {"friendly_name": "Đèn trần phòng khách"}},
                "person.thuan": {"entity_id": "person.thuan", "state": "home", "attributes": {"friendly_name": "Mẹ Thuận"}},
            }

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            d = dict(data or {})
            self.calls.append((domain, service, d))
            eid = d.get("entity_id")
            if eid in self.states and service == "turn_off":
                self.states[eid]["state"] = "off"
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return dict(self.states.get(entity_id) or {"entity_id": entity_id, "state": "off", "attributes": {}})

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _ChatHA()
    ctx = ContextEngine(
        house_profile={
            "house": {
                "name": "Nhà thông minh",
                "members": {"person.thuan": "Mẹ Thuận"},
                "member_profiles": {"person.thuan": {"name": "Mẹ Thuận", "role": "Mẹ chủ nhà"}},
            },
            "rooms": {},
        }
    )
    ctx.load_all_states(list(ha.states.values()))
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v240.db")
    await mem.initialize()
    brain = AIBrain(provider="ai_proxy_router", fallback_provider="")
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem)  # type: ignore[arg-type]
    sup.set_mode("full_auto")

    from house_manager.api.cognitive_routes import AuthPrincipal, ROLE_SCOPES

    app = FastAPI()

    @app.middleware("http")
    async def _test_owner_mw(request, call_next):
        request.state.auth_principal = AuthPrincipal(
            principal_id="test_owner",
            role="owner",
            scopes=ROLE_SCOPES["owner"],
            auth_method="test",
            principal_kind="human",
            human_verified=True,
            human_id="test_owner",
            human_role="owner",
        )
        return await call_next(request)

    app.state.supervisor = sup
    app.include_router(router)
    client = TestClient(app)

    try:
        # 1. Live Web UI provider config (works with optional/blank API key and persists masked key)
        monkeypatch.setattr(brain, "health_check", lambda: _async_val(True))
        r_cfg = client.post(
            "/model/config",
            json={
                "provider": "ai_proxy_router",
                "base_url": "http://192.168.1.99:1236/v1",
                "api_key": "sk-proxy-secret9999",
                "model": "auto-smart",
                "vision_model": "auto-vision",
                "set_as_primary": True,
                "fallback_provider": "ollama",
            },
        )
        assert r_cfg.status_code == 200
        st = r_cfg.json()
        assert st["primary_provider"] == "ai_proxy_router"
        assert st["primary_model"] == "auto-smart"
        assert st["provider_configs"]["ai_proxy_router"]["base_url"] == "http://192.168.1.99:1236/v1"
        assert st["provider_configs"]["ai_proxy_router"]["has_api_key"] is True
        assert "secret" not in st["provider_configs"]["ai_proxy_router"]["api_key_masked"]

        # 2. Learned family preferences from repeated manual overrides
        await mem.log_user_override("climate.gssmartac_cdb4", "25.0°C", "26.5°C", "Chỉnh tay")
        await mem.log_user_override("climate.gssmartac_cdb4", "26.0°C", "26.5°C", "Chỉnh tay")
        r_ins = client.get("/ai/insights")
        assert r_ins.status_code == 200
        prefs = r_ins.json()["learned_preferences"]
        assert len(prefs) == 1
        assert prefs[0]["entity_id"] == "climate.gssmartac_cdb4"
        assert prefs[0]["preferred_state"] == "26.5°C"
        assert prefs[0]["count"] == 2

        # 3. Interactive Butler Chat executes allowed command & blocks forbidden modbus via PolicyEngine
        async def _fake_call_provider(provider, sys_p, usr_m):
            return (
                '{"reply":"Dạ em tắt đèn trần phòng khách giúp gia đình ngay ạ.",'
                '"actions":['
                '{"domain":"light","service":"turn_off","entity_id":"light.den_downlight","data":{},"reason":"Theo yêu cầu chủ nhà"},'
                '{"domain":"modbus","service":"write_register","entity_id":null,"data":{"address":8474,"value":1},"reason":"test"}'
                '],"verify_camera":null}',
                "auto-smart",
            )

        brain._call_provider = _fake_call_provider  # type: ignore[method-assign]
        monkeypatch.setenv("API_SECRET_TOKEN", "ha-addon-test-owner-token")
        r_chat = client.post(
            "/ai/chat",
            json={"message": "Tắt đèn trần phòng khách giúp anh"},
            headers={"Authorization": "Bearer ha-addon-test-owner-token"},
        )
        assert r_chat.status_code == 200
        chat_data = r_chat.json()
        assert "tắt đèn" in chat_data["reply"].lower()
        assert len(chat_data["actions"]) == 2
        assert chat_data["actions"][0]["allowed"] is True and chat_data["actions"][0]["verified"] is True
        assert chat_data["actions"][1]["allowed"] is False
        assert any(d == "light" and s == "turn_off" for d, s, _ in ha.calls)
        assert not any(d == "modbus" for d, _, _ in ha.calls)
    finally:
        await sup.stop()
        await mem.close()


async def _async_val(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_v241_ai_proxy_cpu_optimization_headers_health_and_skip_routine_wakeups(tmp_path: Path, monkeypatch) -> None:
    import httpx

    brain = AIBrain(
        provider="ai_proxy_router",
        fallback_provider="",
        ai_proxy_base_url="http://homeassistant.local:1236/v1",
        ai_proxy_api_key="sk-proxy-abc",
    )
    # 1. Headers disable Token Saver to prevent unnecessary CPU compression on compact smart-home JSON
    hdrs = brain._ai_proxy_headers(bypass_cache=True)
    assert hdrs["X-AI-Proxy-Token-Saver"] == "off"
    assert hdrs["X-AI-Proxy-Cache"] == "bypass"

    # 2. Periodic health check hits lightweight /health instead of /v1/models
    checked_urls: list[str] = []

    async def _fake_get(self, url, **kwargs):
        checked_urls.append(str(url))
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    assert await brain._check_provider_health("ai_proxy_router") is True
    assert checked_urls == ["http://homeassistant.local:1236/health"]

    # 3. Supervisor skips routine non-critical EnergyManager/HomeManager LLM calls when nothing is actionable
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _DummyHA:
        async def call_service(self, domain, service, data=None):
            return []

        async def get_state(self, entity_id):
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self):
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(_DummyHA(), PolicyEngine(cfg.policies), ctx)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v241.db")
    await mem.initialize()
    sup = Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, brain, gw, mem)  # type: ignore[arg-type]
    try:
        healthy_snap = {
            "energy_summary": {
                "offgrid_shed": {"state": "off"},
                "battery_soc": {"state": "72"},
                "inverter_fault": {"state": "0"},
            },
            "climate_details": {"units": [{"entity_id": "climate.a", "hvac_mode": "off"}]},
            "fan_details": [{"entity_id": "fan.a", "state": "off"}],
            "presence": [{"entity_id": "person.nguyen", "state": "home"}],
        }
        assert sup._should_skip_routine_llm_call("energy_manager", healthy_snap) is True
        assert sup._should_skip_routine_llm_call("home_manager", healthy_snap) is True

        # When SOC is low or off-grid or an AC is running, DO NOT skip!
        stressed_snap = {
            **healthy_snap,
            "energy_summary": {"offgrid_shed": {"state": "off"}, "battery_soc": {"state": "20"}},
            "climate_details": {"units": [{"entity_id": "climate.a", "hvac_mode": "cool"}]},
        }
        assert sup._should_skip_routine_llm_call("energy_manager", stressed_snap) is False
        assert sup._should_skip_routine_llm_call("home_manager", stressed_snap) is False
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v242_full_audit_9router_pool_cooldown_and_env_sec_guards(tmp_path: Path, monkeypatch) -> None:
    import httpx
    from house_manager.engines.policy_engine import ProposedAction
    from house_manager.managers.environment_manager import EnvironmentManager
    from house_manager.managers.security_manager import SecurityManager

    # 1. 9Router generate_text puts failing model on cooldown & catalog caches failure backoff
    brain = AIBrain(
        provider="9router",
        fallback_provider="",
        ninerouter_model="auto",
        ninerouter_pool_cfg={"text_models": ["m/dead", "m/ok"], "quota_cooldown_sec": 900},
    )
    brain._cached_9r_catalog = {"m/dead", "m/ok"}
    brain._cached_9r_catalog_ts = 9e12

    async def _fake_post(self, url, **kwargs):
        model = (kwargs.get("json") or {}).get("model")
        req = httpx.Request("POST", str(url))
        if model == "m/dead":
            return httpx.Response(429, text='{"error":"rate_limit"}', request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Dạ em đã xử lý xong rồi ạ."}}]},
            request=req,
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
    txt, used = await brain.generate_text("sys", "usr")
    assert used == "m/ok" and "xử lý" in txt
    assert "m/dead" in brain.get_status()["cooling_down_models"]
    await brain.close()

    # 2. EnvironmentManager & SecurityManager hardened allowed_services + PolicyEngine blocks off-AC / cover
    env_mgr = EnvironmentManager()
    sec_mgr = SecurityManager()
    assert "cover.close_cover" not in env_mgr.allowed_services
    assert "fan.turn_on" not in env_mgr.allowed_services
    assert "light.turn_off" not in sec_mgr.allowed_services

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    snap_off = {
        "known_entity_ids": {"cover.rem_nguyen", "climate.gssmartac_cdb4", "fan.livingroom_fan"},
        "climate_details": {"units": [{"entity_id": "climate.gssmartac_cdb4", "hvac_mode": "off"}]},
        "fan_details": [{"entity_id": "fan.livingroom_fan", "state": "off"}],
        "presence": [{"entity_id": "person.nguyen", "state": "home"}],
        "local_hour": 14,
    }
    assert pe.validate_action(
        ProposedAction(domain="cover", service="close_cover", entity_id="cover.rem_nguyen", manager="environment_manager"),
        mode="full_auto",
        context_snapshot=snap_off,
    ).allowed is False
    assert pe.validate_action(
        ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.gssmartac_cdb4", data={"hvac_mode": "dry"}, manager="environment_manager"),
        mode="full_auto",
        context_snapshot=snap_off,
    ).allowed is False

    # 3. Routine skip works for environment_manager (0 AC/fan) & security_manager (daytime family home), NOT at night!
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)

    class _DummyHA:
        async def call_service(self, domain, service, data=None):
            return []

        async def get_state(self, entity_id):
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self):
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(_DummyHA(), pe, ctx)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v242.db")
    await mem.initialize()
    sup = Supervisor(cfg, _DummyHA(), _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
    try:
        assert sup._should_skip_routine_llm_call("environment_manager", snap_off) is True
        assert sup._should_skip_routine_llm_call("security_manager", snap_off) is True
        snap_night = {**snap_off, "local_hour": 23}
        assert sup._should_skip_routine_llm_call("security_manager", snap_night) is False
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v250_audit_history_details_and_nap_quiet_hours(tmp_path: Path, monkeypatch) -> None:
    import datetime
    import aiosqlite
    from types import SimpleNamespace
    from house_manager.api.routes import get_actions, get_decisions, update_builtin_utility_config, BuiltinUtilityConfigRequest
    from house_manager.engines.policy_engine import ProposedAction

    cfg_dir = tmp_path / "cfg_v250"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    # 1. Verify safe SQLite migration when an older DB lacks data_json & reason columns
    db_path = tmp_path / "legacy_v250.db"
    async with aiosqlite.connect(str(db_path)) as raw_conn:
        await raw_conn.executescript(
            """
            CREATE TABLE action_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                manager TEXT,
                entity_id TEXT,
                service TEXT NOT NULL,
                allowed INTEGER NOT NULL,
                executed INTEGER NOT NULL,
                verified INTEGER NOT NULL,
                policy_reason TEXT NOT NULL,
                before_state TEXT,
                after_state TEXT,
                error TEXT
            );
            """
        )
        await raw_conn.commit()

    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile["house"]["members"] = {"person.nguyen": "Nguyễn"}
    cfg.house_profile["house"]["friendly_names"] = {
        "climate.gssmartac_cdb4": "Điều hòa phòng Nguyễn",
        "light.den_downlight_bep": "Đèn trần bếp",
    }
    cfg.settings["butler_utilities"]["google_home_tts"] = {
        "enabled": True,
        "tts_entity": "tts.google_vi_com_vn",
        "speaker_entity": "media_player.google_home",
        "start_time": "06:15",
        "end_time": "22:30",
    }
    cfg.settings["butler_utilities"]["zalo_mirror_tts"] = {"enabled": True, "mirror_cooldown_sec": 0}
    cfg.settings["butler_utilities"]["nap_quiet_tts"] = {
        "enabled": True,
        "start_time": "12:00",
        "end_time": "14:00",
    }

    class _V250HA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.ac_temp = 26.0

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            payload = dict(data or {})
            self.calls.append((domain, service, payload))
            if domain == "climate" and service == "set_temperature" and "temperature" in payload:
                self.ac_temp = float(payload["temperature"])
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            if entity_id == "climate.gssmartac_cdb4":
                return {
                    "entity_id": entity_id,
                    "state": "cool",
                    "attributes": {"temperature": self.ac_temp, "current_temperature": 25.0, "friendly_name": "Điều hòa phòng Nguyễn"},
                }
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self) -> None:
            pass

    ha = _V250HA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}},
            {"entity_id": "media_player.google_home", "state": "idle", "attributes": {}},
            {
                "entity_id": "climate.gssmartac_cdb4",
                "state": "cool",
                "attributes": {"temperature": 26.0, "current_temperature": 25.0, "friendly_name": "Điều hòa phòng Nguyễn"},
            },
            {"entity_id": "light.den_downlight_bep", "state": "on", "attributes": {"friendly_name": "Đèn trần bếp"}},
        ]
    )
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(db_path)
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0.0)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    gw.attach_memory(mem)
    gw.attach_notifier(notifier)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(supervisor=sup)))

    try:
        # 2. Execute action + log legacy decision (without embedded execution) -> verify /decisions & /actions API
        act = ProposedAction(
            domain="climate",
            service="set_temperature",
            entity_id="climate.gssmartac_cdb4",
            data={"temperature": 27},
            reason="Phòng đang mát nên tăng nhẹ điều hòa lên 27°C cho dễ chịu",
            manager="home_manager",
        )
        from tests.helpers_gate import gate_execute

        res = await gate_execute(
            sup.autonomy_gate,
            [act],
            mode="full_auto",
            server_origin="ai_proactive",
        )
        assert len(res) == 1 and res[0].verified is True
        await mem.log_decision(
            {
                "manager": "home_manager",
                "summary": "Phòng đang mát nên em tăng nhẹ điều hòa cho dễ chịu ạ",
                "risk_level": "low",
                "no_action_needed": False,
                "actions": [
                    {
                        "domain": "climate",
                        "service": "set_temperature",
                        "entity_id": "climate.gssmartac_cdb4",
                        "data": {"temperature": 27},
                        "reason": "Tăng nhẹ nhiệt độ lên 27°C",
                    }
                ],
            }
        )

        dec_payload = await get_decisions(fake_req, limit=10)  # type: ignore[arg-type]
        decs = dec_payload["decisions"]
        assert len(decs) >= 1
        top_actions = decs[0]["actions"]
        assert len(top_actions) == 1
        assert top_actions[0]["device_name"] == "Điều hòa phòng Nguyễn"
        assert "27°C" in top_actions[0]["action_label"]
        assert top_actions[0]["allowed"] is True and top_actions[0]["verified"] is True
        assert top_actions[0]["before_state"] == "26.0°C" and top_actions[0]["after_state"] == "27.0°C"

        act_payload = await get_actions(fake_req, limit=10)  # type: ignore[arg-type]
        top_act = act_payload["actions"][0]
        assert top_act["device_name"] == "Điều hòa phòng Nguyễn"
        assert "27°C" in top_act["action_label"]
        assert top_act["data"] == {"temperature": 27}
        assert "27°C" in top_act["reason"]

        # 3. Nap quiet hours (12:00–14:00): silence Google Home speaker, keep Zalo!
        dt_before_nap = datetime.datetime(2026, 12, 27, 11, 59)
        dt_nap_start = datetime.datetime(2026, 12, 27, 12, 0)
        dt_nap_mid = datetime.datetime(2026, 12, 27, 13, 15)
        dt_nap_end = datetime.datetime(2026, 12, 27, 14, 0)

        assert sup.utilities.is_nap_quiet_active(dt_before_nap) is False
        assert sup.utilities.is_nap_quiet_active(dt_nap_start) is True
        assert sup.utilities.is_nap_quiet_active(dt_nap_mid) is True
        assert sup.utilities.is_nap_quiet_active(dt_nap_end) is False

        # At 12:00 (nap start): Zalo sends normally, speaker mirror does NOT speak!
        ha.calls.clear()
        await notifier.send(
            title="🪟 Quản gia báo cáo",
            message="Dạ em vừa đóng Rèm phòng Nguyễn rồi ạ.",
            scenario="action_cover_close_cover",
            now_dt=dt_nap_start,
        )
        assert len([c for c in ha.calls if c[0] == "zalo_bot"]) == 1
        assert len([c for c in ha.calls if c[0] == "tts"]) == 0

        # At 13:15 (mid-nap): direct speak_google_home suppressed, manual force=True still works
        ha.calls.clear()
        assert await sup.utilities.speak_google_home("Cửa tủ lạnh đang mở!", now_dt=dt_nap_mid) is False
        assert len([c for c in ha.calls if c[0] == "tts"]) == 0
        assert await sup.utilities.speak_google_home("Thử loa thủ công", force=True, now_dt=dt_nap_mid) is True
        assert len([c for c in ha.calls if c[0] == "tts"]) == 1

        # Custom TTS-only reminder during nap automatically falls back to Zalo so user isn't left blind
        ha.calls.clear()
        c_res = await sup.utilities._send_custom_notify(
            channel="tts",
            title="Nhắc uống nước",
            message="Dạ nhớ uống nước nhé ạ!",
            scenario="custom_nap_test",
            now_dt=dt_nap_mid,
        )
        assert c_res["tts"] is False and c_res["zalo"] is True
        assert len([c for c in ha.calls if c[0] == "tts"]) == 0
        assert len([c for c in ha.calls if c[0] == "zalo_bot"]) == 1

        # At 14:00 (nap ended): speaker resumes normally!
        ha.calls.clear()
        sup.utilities._last_tts_ts = 0.0
        await notifier.send(
            title="💧 Máy bơm nước đã bật",
            message="Dạ máy bơm nước tầng tum vừa được bật ạ.",
            scenario="appliance_on",
            now_dt=dt_nap_end,
        )
        assert len([c for c in ha.calls if c[0] == "zalo_bot"]) == 1
        assert len([c for c in ha.calls if c[0] == "tts"]) == 1

        # Toggle nap_quiet_tts OFF -> speaks at 12:30 again
        sup.utilities.set_feature_enabled("nap_quiet_tts", False)
        assert sup.utilities.is_nap_quiet_active(dt_nap_mid) is False
        ha.calls.clear()
        sup.utilities._last_mirror_tts_ts = 0.0
        await notifier.send(
            title="💧 Máy bơm",
            message="Dạ máy bơm vừa bật lúc trưa ạ.",
            scenario="appliance_on",
            now_dt=dt_nap_mid,
        )
        assert len([c for c in ha.calls if c[0] == "tts"]) == 1

        # Re-enable and edit schedule via /utilities/builtin/config API -> 12:30 to 14:30
        sup.utilities.set_feature_enabled("nap_quiet_tts", True)
        st_after = await update_builtin_utility_config(
            BuiltinUtilityConfigRequest(feature="nap_quiet_tts", updates={"start_time": "12:30", "end_time": "14:30"}),
            fake_req,  # type: ignore[arg-type]
        )
        assert st_after["nap_quiet_window"]["start_time"] == "12:30"
        assert st_after["nap_quiet_window"]["end_time"] == "14:30"
        assert sup.utilities.is_nap_quiet_active(datetime.datetime(2026, 12, 27, 12, 15)) is False
        assert sup.utilities.is_nap_quiet_active(datetime.datetime(2026, 12, 27, 14, 15)) is True
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v260_camera_occupancy_auto_off_living_room_and_garage(tmp_path: Path, monkeypatch) -> None:
    import datetime
    from types import SimpleNamespace
    from house_manager.api.routes import (
        CameraOccupancyCheckRequest,
        CameraOccupancyZoneRequest,
        check_camera_occupancy_zone,
        delete_camera_occupancy_zone,
        upsert_camera_occupancy_zone,
    )

    cfg_dir = tmp_path / "cfg_v260"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile["house"]["members"] = {"person.nguyen": "Nguyễn"}
    cfg.house_profile["house"]["friendly_names"] = {
        "light.den_downlight": "Đèn trần phòng khách",
        "light.den_led_ray": "Đèn LED ray phòng khách",
        "fan.livingroom_fan": "Quạt phòng khách",
        "light.den_downlight_san_xe": "Đèn trần sân xe",
        "light.den_cong": "Đèn cổng",
    }
    cfg.house_profile["house"]["doors"]["exterior_security_lights"] = [
        "light.den_cong",
        "light.den_downlight_san_xe",
        "light.den_ban_cong_trai",
        "light.den_ban_cong_phai",
    ]
    cfg.house_profile["rooms"] = {
        "phong_khach": {
            "name": "Phòng khách",
            "lights": ["light.den_downlight", "light.den_led_ray"],
            "fans": ["fan.livingroom_fan"],
            "cameras": ["camera.phong_khach"],
            "sensors": ["binary_sensor.phong_khach_person_occupancy"],
            "media_players": ["media_player.tv_phong_khach"],
        },
        "ngoai_that_san_xe": {
            "name": "Ngoại thất & Sân xe",
            "lights": ["light.den_cong", "light.den_downlight_san_xe", "light.den_ban_cong_trai", "light.den_ban_cong_phai"],
            "cameras": ["camera.san_xe", "camera.truoc_cong", "camera.thoat_hiem"],
            "sensors": ["binary_sensor.san_xe_person_occupancy", "binary_sensor.truoc_cong_person_occupancy"],
        },
    }
    cfg.settings["security_vision"]["camera_map"] = {
        "truoc_cong": {"camera": "camera.truoc_cong", "label": "Trước cổng", "deterrent_light": "light.den_cong", "is_public_sidewalk": True},
        "san_xe": {"camera": "camera.san_xe", "label": "Sân xe", "deterrent_light": "light.den_downlight_san_xe", "is_public_sidewalk": False},
        "thoat_hiem": {"camera": "camera.thoat_hiem", "label": "Lối thoát hiểm", "deterrent_light": None, "is_public_sidewalk": False},
        "phong_khach": {"camera": "camera.phong_khach", "label": "Phòng khách", "deterrent_light": "light.den_downlight", "is_public_sidewalk": False},
    }

    class _CamOccHA:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, Any]]] = []
            self.snapshot_calls: list[str] = []
            self.states: dict[str, dict[str, Any]] = {
                "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
                "light.den_downlight": {"entity_id": "light.den_downlight", "state": "off", "attributes": {}},
                "light.den_led_ray": {"entity_id": "light.den_led_ray", "state": "off", "attributes": {}},
                "fan.livingroom_fan": {"entity_id": "fan.livingroom_fan", "state": "off", "attributes": {}},
                "light.den_downlight_san_xe": {"entity_id": "light.den_downlight_san_xe", "state": "off", "attributes": {}},
                "light.den_cong": {"entity_id": "light.den_cong", "state": "on", "attributes": {}},
                "binary_sensor.phong_khach_person_occupancy": {"entity_id": "binary_sensor.phong_khach_person_occupancy", "state": "off", "attributes": {}},
                "binary_sensor.san_xe_person_occupancy": {"entity_id": "binary_sensor.san_xe_person_occupancy", "state": "off", "attributes": {}},
                "media_player.tv_phong_khach": {"entity_id": "media_player.tv_phong_khach", "state": "idle", "attributes": {}},
            }

        async def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            payload = dict(data or {})
            self.calls.append((domain, service, payload))
            eid = payload.get("entity_id")
            if eid and eid in self.states and service == "turn_off":
                self.states[eid] = {**self.states[eid], "state": "off"}
            return []

        async def get_state(self, entity_id: str) -> dict[str, Any]:
            return self.states.get(entity_id, {"entity_id": entity_id, "state": "off", "attributes": {}})

        async def get_camera_snapshot(self, camera_entity_id: str) -> bytes:
            self.snapshot_calls.append(camera_entity_id)
            return b"\xff\xd8\xff\xe0FAKEJPEG"

        async def close(self) -> None:
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    ha = _CamOccHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(ha.states.values()))
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=1.0, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v260.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0.0)  # type: ignore[arg-type]
    notifier.attach_context(ctx)
    gw.attach_memory(mem)
    gw.attach_notifier(notifier)
    brain = AIBrain()
    vision_responses: dict[str, dict[str, Any]] = {}

    async def _fake_check_occ(camera_key: str, image_bytes: bytes, area_name: str, **kwargs) -> dict[str, Any]:
        return vision_responses.get(
            camera_key,
            {"verified": True, "has_person": False, "confidence": 0.95, "description": "Phòng trống không có người", "model_used": "test-vision"},
        )

    monkeypatch.setattr(brain, "check_room_occupancy_image", _fake_check_occ)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup.set_mode("full_auto")
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(supervisor=sup)))

    try:
        # 1. Auto-derived zones cover phong_khach and san_xe ONLY (never den_cong or ban_cong!)
        zones, src = sup.utilities.get_camera_occupancy_zones()
        assert src == "auto"
        by_id = {z["id"]: z for z in zones}
        assert set(by_id.keys()) == {"phong_khach", "san_xe"}
        assert set(by_id["phong_khach"]["target_entities"]) == {"light.den_downlight", "light.den_led_ray", "fan.livingroom_fan"}
        assert by_id["san_xe"]["target_entities"] == ["light.den_downlight_san_xe"]
        assert "light.den_cong" not in by_id["san_xe"]["target_entities"]

        # 2. All lights/fans OFF -> zero snapshot / zero Vision calls!
        dt_ev = datetime.datetime(2026, 12, 27, 20, 0)
        res0 = await sup.utilities._check_camera_occupancy_auto_off(now_ts=1000.0, now_dt=dt_ev)
        assert res0 == {}
        assert ha.snapshot_calls == []

        # 3. Turn ON living room light + fan & garage light; sensor=off for 11 min, BUT Vision sees person sitting still in living room!
        for eid in ("light.den_downlight", "fan.livingroom_fan", "light.den_downlight_san_xe"):
            ha.states[eid]["state"] = "on"
            await ctx.update_state(eid, ha.states[eid])
        vision_responses["phong_khach"] = {"verified": True, "has_person": True, "confidence": 0.92, "description": "Có người ngồi trên sofa xem TV"}
        vision_responses["san_xe"] = {"verified": True, "has_person": False, "confidence": 0.96, "description": "Sân xe trống, chỉ có xe máy đỗ"}

        # First tick starts empty timer (t=2000)
        assert await sup.utilities._check_camera_occupancy_auto_off(now_ts=2000.0, now_dt=dt_ev) == {}
        # After 11 min (t=2660): Vision protects living room (person on sofa!), turns off garage light ONLY!
        res1 = await sup.utilities._check_camera_occupancy_auto_off(now_ts=2660.0, now_dt=dt_ev)
        assert "phong_khach" not in res1
        assert res1.get("san_xe") == ["light.den_downlight_san_xe"]
        assert ha.states["light.den_downlight"]["state"] == "on"
        assert ha.states["fan.livingroom_fan"]["state"] == "on"
        assert ha.states["light.den_downlight_san_xe"]["state"] == "off"
        assert ha.states["light.den_cong"]["state"] == "on"  # gate light untouched!

        # 4. Person leaves sofa -> after 5-min recheck (t=3000), Vision confirms living room EMPTY -> turns off BOTH light & fan!
        ha.calls.clear()
        vision_responses["phong_khach"] = {"verified": True, "has_person": False, "confidence": 0.94, "description": "Phòng khách trống"}
        res2 = await sup.utilities._check_camera_occupancy_auto_off(now_ts=3000.0, now_dt=dt_ev)
        assert set(res2.get("phong_khach") or []) == {"light.den_downlight", "fan.livingroom_fan"}
        assert ha.states["light.den_downlight"]["state"] == "off"
        assert ha.states["fan.livingroom_fan"]["state"] == "off"
        # Grouped summary: exactly 1 Zalo message (not 2 separate per-device spams)
        assert len([c for c in ha.calls if c[0] == "zalo_bot"]) == 1
        # Logged in Audit decisions with full actions
        decs = await mem.get_recent_decisions(limit=5)
        assert any(d["manager"] == "butler_camera_occupancy" and len(d["actions"]) == 2 for d in decs)

        # 5. API manual check + upsert + delete + persistence
        chk = await check_camera_occupancy_zone("phong_khach", CameraOccupancyCheckRequest(execute_if_empty=False), fake_req)  # type: ignore[arg-type]
        assert chk["result"]["is_occupied"] is False
        up = await upsert_camera_occupancy_zone(
            CameraOccupancyZoneRequest(
                id="bep_test",
                name="Bếp test",
                camera_entity="camera.phong_khach",
                occupancy_sensors=["binary_sensor.phong_khach_person_occupancy"],
                target_entities=["light.den_downlight", "lock.should_be_filtered"],
                confirm_empty_minutes=12,
            ),
            fake_req,  # type: ignore[arg-type]
        )
        # Safety invariant strips non-light/fan entities like lock.*
        assert up["zone"]["target_entities"] == ["light.den_downlight"]
        await delete_camera_occupancy_zone("bep_test", fake_req)  # type: ignore[arg-type]
        assert all(z["id"] != "bep_test" for z in sup.utilities.get_camera_occupancy_zones()[0])
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v261_ai_primary_vs_backup_source_in_decisions_and_actions(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from house_manager.api.routes import get_actions, get_decisions
    from house_manager.engines.policy_engine import ProposedAction

    cfg_dir = tmp_path / "cfg_v261"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)

    class _DummyHA:
        async def call_service(self, domain, service, data=None):
            return []

        async def get_state(self, entity_id):
            return {"entity_id": entity_id, "state": "off", "attributes": {}}

        async def close(self):
            pass

    class _DummyWS:
        connected = True
        reconnect_count = 0
        last_message_age_sec = 0.0
        _on_reconnect = None

        def stop(self):
            pass

    ha = _DummyHA()
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(
        [
            {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}},
            {"entity_id": "sensor.inverter_battery", "state": "80", "attributes": {"unit_of_measurement": "%"}},
            {"entity_id": "sensor.inverter_battery_power", "state": "0.5", "attributes": {"unit_of_measurement": "kW"}},
            {"entity_id": "sensor.inverter_pv_total_power", "state": "1200", "attributes": {"unit_of_measurement": "W"}},
            {"entity_id": "sensor.inverter_load_power", "state": "1000", "attributes": {"unit_of_measurement": "W"}},
            {"entity_id": "light.den_downlight", "state": "on", "attributes": {"friendly_name": "Đèn trần phòng khách"}},
            {"entity_id": "fan.livingroom_fan", "state": "on", "attributes": {"friendly_name": "Quạt phòng khách"}},
        ]
    )
    gw = ActionGateway(ha, PolicyEngine(cfg.policies), ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.05)  # type: ignore[arg-type]
    mem = MemoryEngine(tmp_path / "v261.db")
    await mem.initialize()
    gw.attach_memory(mem)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(supervisor=sup)))

    try:
        from tests.helpers_gate import gate_execute

        # 1. Primary AI decision + executed action
        await gate_execute(
            sup.autonomy_gate,
            [ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight", reason="Tắt thử primary", manager="home_manager")],
            mode="full_auto",
            server_origin="ai_proactive",
            ai_meta={"provider": "ai_proxy_router", "model": "auto-ai", "used_fallback": False},
        )
        await mem.log_decision(
            {
                "manager": "home_manager",
                "summary": "Quyết định từ AI chính",
                "risk_level": "low",
                "no_action_needed": False,
                "provider_used": "ai_proxy_router",
                "model_used": "auto-ai",
                "used_fallback": False,
                "actions": [{"domain": "light", "service": "light.turn_off", "entity_id": "light.den_downlight"}],
            }
        )

        # 2. Backup AI decision + executed action
        await gate_execute(
            sup.autonomy_gate,
            [ProposedAction(domain="fan", service="turn_off", entity_id="fan.livingroom_fan", reason="Tắt thử backup", manager="energy_manager")],
            mode="full_auto",
            server_origin="ai_proactive",
            ai_meta={"provider": "ollama", "model": "qwen2.5:7b", "used_fallback": True},
        )
        await mem.log_decision(
            {
                "manager": "energy_manager",
                "summary": "Quyết định từ AI dự phòng",
                "risk_level": "low",
                "no_action_needed": False,
                "provider_used": "ollama",
                "model_used": "qwen2.5:7b",
                "used_fallback": True,
                "actions": [{"domain": "fan", "service": "fan.turn_off", "entity_id": "fan.livingroom_fan"}],
            }
        )

        # 3. Rule-based action (no AI)
        await gate_execute(
            sup.autonomy_gate,
            [ProposedAction(domain="light", service="turn_off", entity_id="light.den_downlight", reason="Tắt theo lịch", manager="butler_away")],
            mode="full_auto",
            server_origin="user_preset_rule",
        )

        decs = (await get_decisions(fake_req, limit=10))["decisions"]  # type: ignore[arg-type]
        assert decs[0]["ai_tier"] == "backup" and decs[0]["ai_tier_label"] == "AI Dự phòng"
        assert decs[0]["ai_provider"] == "ollama" and decs[0]["ai_model"] == "qwen2.5:7b"
        assert decs[1]["ai_tier"] == "primary" and decs[1]["ai_tier_label"] == "AI Chính"
        assert decs[1]["ai_provider"] == "ai_proxy_router" and decs[1]["ai_model"] == "auto-ai"

        acts = (await get_actions(fake_req, limit=10))["actions"]  # type: ignore[arg-type]
        assert acts[0]["ai_tier"] == "rule" and acts[0]["ai_tier_label"] == "Quy tắc"
        assert acts[1]["ai_tier"] == "backup" and acts[1]["ai_tier_label"] == "AI Dự phòng"
        assert acts[1]["ai_provider"] == "ollama" and acts[1]["ai_model"] == "qwen2.5:7b"
        assert acts[2]["ai_tier"] == "primary" and acts[2]["ai_tier_label"] == "AI Chính"
        assert acts[2]["ai_provider"] == "ai_proxy_router" and acts[2]["ai_model"] == "auto-ai"
    finally:
        await sup.stop()
        await mem.close()


@pytest.mark.asyncio
async def test_v262_security_hotfix_invariants_auth_killswitch_pacing_and_locks(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import json
    from types import SimpleNamespace
    import httpx
    from house_manager.engines.policy_engine import ProposedAction, matches_protected_pattern
    from house_manager.ha.rest_client import HARestClient
    from house_manager.ha.ws_client import HAWebSocketClient
    from house_manager.main import _TRUSTED_LOCAL_PEERS, create_app

    # 1. Immutable safety invariants cannot be wiped by empty YAML + *soc* strips 'socket' cleanly without holes
    empty_inv_policies = {
        "safety_invariants": {"forbidden_domains": [], "forbidden_services": [], "protected_entity_patterns": []},
        "modes": {
            "full_auto": {
                "allow_control": True,
                "allowed_domains": ["light", "switch", "modbus", "lock", "number", "select"],
                "allowed_services": [
                    "light.turn_off",
                    "switch.turn_off",
                    "modbus.write_register",
                    "lock.unlock",
                    "number.set_value",
                    "select.select_option",
                ],
            }
        },
        "limits": {"action_cooldown_sec": 0, "global_rate_limit_per_min": 50, "max_actions_per_plan": 5},
        "approved_entities": {
            "switches": ["switch.smart_socket", "switch.livingroom_sockets", "switch.soc_control", "switch.socket_soc_limit"],
            "scripts": [],
            "notify_targets": [],
        },
    }
    pe_strict = PolicyEngine(empty_inv_policies)
    assert pe_strict.validate_action(ProposedAction(domain="modbus", service="write_register"), mode="full_auto").allowed is False
    assert pe_strict.validate_action(ProposedAction(domain="lock", service="unlock", entity_id="lock.main"), mode="full_auto").allowed is False
    # *soc* must NOT block smart plugs with 'socket', yet MUST block all real SOC entities!
    assert matches_protected_pattern("switch.smart_socket", "*soc*") is False
    assert matches_protected_pattern("switch.livingroom_sockets", "*soc*") is False
    for blocked_soc in ("number.soc_limit", "number.socmin", "select.soc_mode", "switch.soc_control", "switch.socket_soc_limit"):
        assert matches_protected_pattern(blocked_soc, "*soc*") is True
    assert pe_strict.validate_action(ProposedAction(domain="switch", service="turn_off", entity_id="switch.smart_socket"), mode="full_auto").allowed is True
    assert pe_strict.validate_action(ProposedAction(domain="switch", service="turn_off", entity_id="switch.soc_control"), mode="full_auto").allowed is False

    # 2. Fail-closed API auth through REAL FastAPI api_auth_middleware + NO "testclient" backdoor + proxy_headers=False
    assert "testclient" not in _TRUSTED_LOCAL_PEERS
    entry_src = (ADDON_ROOT / "entrypoint.py").read_text(encoding="utf-8")
    assert "proxy_headers=False" in entry_src
    assert "proxy_headers=True" not in entry_src

    monkeypatch.delenv("API_SECRET_TOKEN", raising=False)
    app = create_app()
    app.state.supervisor = SimpleNamespace(get_health=lambda: {"status": "ok", "mode": "readonly"})

    async def _req_via_real_middleware(peer_host: str, headers: dict[str, str] | None = None) -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=(peer_host, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.get("/health", headers=headers or {})

    # Trusted loopback & HA Ingress peer IPs pass
    assert (await _req_via_real_middleware("127.0.0.1")).status_code == 200
    assert (await _req_via_real_middleware("::1")).status_code == 200
    assert (await _req_via_real_middleware("172.30.32.2")).status_code == 200
    # "testclient" is NO LONGER trusted -> 403 fail-closed when no token is configured!
    assert (await _req_via_real_middleware("testclient")).status_code == 403
    # LAN peer spoofing X-Ingress-Path & X-Forwarded-For with NO token configured -> 403 Forbidden!
    r_403 = await _req_via_real_middleware(
        "192.168.1.50",
        {"x-ingress-path": "/api/hassio_ingress/fake", "x-forwarded-for": "172.30.32.2"},
    )
    assert r_403.status_code == 403
    # LAN peer with API_SECRET_TOKEN configured: missing/wrong -> 401, valid Bearer -> 200
    monkeypatch.setenv("API_SECRET_TOKEN", "topsecret123")
    assert (await _req_via_real_middleware("192.168.1.50")).status_code == 401
    assert (await _req_via_real_middleware("192.168.1.50", {"authorization": "Bearer wrong"})).status_code == 401
    assert (await _req_via_real_middleware("192.168.1.50", {"authorization": "Bearer topsecret123"})).status_code == 200
    monkeypatch.delenv("API_SECRET_TOKEN", raising=False)

    # 3. REAL HARestClient.call_service & get_state via httpx.MockTransport (NO subclass overriding call_service!)
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["global_rate_limit_per_min"] = 3
    policies["limits"]["action_cooldown_sec"] = 0
    pe_rl = PolicyEngine(policies, rate_limit_window_sec=0.18)

    ha_states = {f"light.l{i}": {"entity_id": f"light.l{i}", "state": "on", "attributes": {}} for i in range(1, 10)}
    active_per_eid: dict[str, int] = {}
    max_concurrent_per_eid: dict[str, int] = {}
    service_http_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _ha_mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            parts = path[len("/api/services/") :].split("/", 1)
            dom, srv = parts[0], parts[1]
            payload = json.loads(request.content.decode("utf-8") or "{}")
            service_http_calls.append((dom, srv, payload))
            eid = payload.get("entity_id")
            if eid:
                cur = active_per_eid.get(eid, 0) + 1
                active_per_eid[eid] = cur
                max_concurrent_per_eid[eid] = max(max_concurrent_per_eid.get(eid, 0), cur)
                await asyncio.sleep(0.02)
                if srv == "turn_off" and eid in ha_states:
                    ha_states[eid] = {**ha_states[eid], "state": "off"}
                elif srv == "turn_on" and eid in ha_states:
                    ha_states[eid] = {**ha_states[eid], "state": "on"}
                active_per_eid[eid] = cur - 1
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={"message": "not found"})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(
        base_url="http://ha.local:8123",
        headers=ha._headers(),
        transport=httpx.MockTransport(_ha_mock_handler),
    )
    ctx = ContextEngine(house_profile={})
    ctx.load_all_states(list(ha_states.values()))
    from tests.helpers_gate import bind_test_gate, gate_execute

    gw = ActionGateway(ha, pe_rl, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gate = bind_test_gate(gw)

    try:
        # Regular burst of 4 AI actions hits 3/window limit -> 4th blocked!
        burst_res = await gate_execute(
            gate,
            [ProposedAction(domain="light", service="turn_off", entity_id=f"light.l{i}", manager="home_manager") for i in range(1, 5)],
            mode="full_auto",
            server_origin="ai_proactive",
        )
        assert [r.executed for r in burst_res[:3]] == [True, True, True]
        assert burst_res[3].allowed is False and "tốc độ" in burst_res[3].policy_reason.lower()

        # Wait window reset, re-turn lights on, test execute_plan_paced (>5 actions) turns off ALL 7 lights across windows!
        await asyncio.sleep(0.22)
        for i in range(1, 8):
            ha_states[f"light.l{i}"]["state"] = "on"
            await ctx.update_state(f"light.l{i}", ha_states[f"light.l{i}"])
        paced_res = await gate_execute(
            gate,
            [ProposedAction(domain="light", service="turn_off", entity_id=f"light.l{i}", manager="butler_away") for i in range(1, 8)],
            mode="full_auto",
            server_origin="user_preset_rule",
        )
        assert len(paced_res) == 7 and all(r.allowed and r.executed for r in paced_res)

        # 4. Per-entity lock prevents overlapping concurrent calls on the same entity
        await asyncio.sleep(0.22)
        ha_states["light.l8"]["state"] = "on"
        await ctx.update_state("light.l8", ha_states["light.l8"])
        max_concurrent_per_eid.clear()
        await asyncio.gather(
            gate_execute(gate, [ProposedAction(domain="light", service="turn_off", entity_id="light.l8", manager="home_manager")], mode="full_auto", server_origin="ai_proactive"),
            gate_execute(gate, [ProposedAction(domain="light", service="turn_off", entity_id="light.l8", manager="butler_chat")], mode="full_auto", server_origin="chat_ai_extracted"),
        )
        assert max_concurrent_per_eid.get("light.l8", 0) <= 1

        # 5. Persistent Kill Switch (blocks PolicyEngine + REAL HARestClient.call_service, keeps Zalo, survives restart!)
        cfg_dir = tmp_path / "cfg_v262"
        cfg_dir.mkdir()
        for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
            (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
        cfg = AppConfig(base_dir=tmp_path)

        class _DummyWS:
            connected = True
            reconnect_count = 0
            last_message_age_sec = 0.0
            _on_reconnect = None

            def stop(self):
                pass

        mem = MemoryEngine(tmp_path / "v262_ks.db")
        await mem.initialize()
        gw_ks = ActionGateway(ha, pe_rl, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw_ks, mem)  # type: ignore[arg-type]
        app.state.supervisor = sup
        try:
            # Verify POST /safety/kill-switch via REAL FastAPI api_auth_middleware:
            # LAN without token -> 401/403; Ingress without owner -> 403; verified owner -> 200!
            monkeypatch.setenv("API_SECRET_TOKEN", "v262-owner-tok")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
                base_url="http://testserver",
            ) as lan_client:
                r_ks_denied = await lan_client.post("/safety/kill-switch", json={"enabled": True, "reason": "LAN hack"})
                assert r_ks_denied.status_code in (401, 403)
                assert sup.kill_switch_active is False

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
                base_url="http://testserver",
            ) as ingress_client:
                assert (
                    await ingress_client.post("/safety/kill-switch", json={"enabled": True, "reason": "No owner"})
                ).status_code == 403
                r_ks_on = await ingress_client.post(
                    "/safety/kill-switch",
                    json={"enabled": True, "reason": "Kiểm tra khẩn"},
                    headers={"Authorization": "Bearer v262-owner-tok"},
                )
                assert r_ks_on.status_code == 200 and r_ks_on.json()["enabled"] is True
                r_ks_get = await ingress_client.get("/safety/kill-switch")
                assert r_ks_get.status_code == 200 and r_ks_get.json()["enabled"] is True

            # Blocked through SingleAutonomyGate -> ActionGateway
            ha_states["light.l9"]["state"] = "on"
            await ctx.update_state("light.l9", ha_states["light.l9"])
            calls_before_ks = len(service_http_calls)
            ks_res = await gate_execute(
                sup.autonomy_gate,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.l9", manager="home_manager")],
                mode="full_auto",
                server_origin="ai_proactive",
            )
            assert ks_res[0].allowed is False and "kill switch" in ks_res[0].policy_reason.lower()
            assert len(service_http_calls) == calls_before_ks

            # Blocked directly inside REAL HARestClient.call_service (0 HTTP calls sent!), while zalo_bot STILL sends HTTP!
            with pytest.raises(RuntimeError, match="Kill Switch"):
                await ha.call_service("light", "turn_off", {"entity_id": "light.l9"})
            assert len(service_http_calls) == calls_before_ks
            await ha.call_service("zalo_bot", "send_message", {"title": "Alert", "message": "Still works"})
            assert service_http_calls[-1][:2] == ("zalo_bot", "send_message")

            # Survives reload_house_config() AND full Supervisor restart from SQLite!
            await sup.reload_house_config()
            assert sup.kill_switch_active is True

            gw2 = ActionGateway(ha, PolicyEngine(cfg.policies), ctx)
            sup2 = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw2, mem)  # type: ignore[arg-type]
            await sup2.restore_runtime_overrides()
            assert sup2.kill_switch_active is True
            await sup2.stop()
        finally:
            await sup.stop()
            await mem.close()
    finally:
        await ha.close()

    # 6. HAWebSocketClient updates _last_message_ts on application-level pong frames
    ws_c = HAWebSocketClient("http://localhost:8123", "tok", on_event=lambda e: asyncio.sleep(0))
    assert ws_c.last_message_age_sec is None
    await ws_c._handle_message('{"id": 1, "type": "pong"}')
    assert ws_c.last_message_age_sec is not None and ws_c.last_message_age_sec < 2.0


@pytest.mark.asyncio
async def test_v263_isolated_buckets_atomic_reservation_detached_utilities_and_no_overlap(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import json
    import httpx
    from house_manager.engines.policy_engine import ProposedAction
    from house_manager.ha.rest_client import HARestClient

    # 1. Setup REAL HARestClient with MockTransport (slow 80ms per service call to expose race windows!)
    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["global_rate_limit_per_min"] = 3
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies, rate_limit_window_sec=5.0)

    ha_states = {
        **{f"light.ai_{i}": {"entity_id": f"light.ai_{i}", "state": "on", "attributes": {}} for i in range(1, 8)},
        "light.sec_gate": {"entity_id": "light.sec_gate", "state": "off", "attributes": {}},
        "light.user_ui": {"entity_id": "light.user_ui", "state": "on", "attributes": {}},
        "light.user_chat": {"entity_id": "light.user_chat", "state": "on", "attributes": {}},
        "light.preset_away": {"entity_id": "light.preset_away", "state": "on", "attributes": {}},
        "light.preset_cam": {"entity_id": "light.preset_cam", "state": "on", "attributes": {}},
    }
    sent_services: list[tuple[str, str, str | None]] = []

    async def _slow_ha_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/services/"):
            dom, srv = path[len("/api/services/") :].split("/", 1)
            payload = json.loads(request.content.decode("utf-8") or "{}")
            eid = payload.get("entity_id")
            sent_services.append((dom, srv, eid))
            await asyncio.sleep(0.08)
            if eid and eid in ha_states:
                ha_states[eid] = {**ha_states[eid], "state": "on" if srv == "turn_on" else "off"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=ha_states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(404, json={})

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(
        base_url="http://ha.local:8123",
        headers=ha._headers(),
        transport=httpx.MockTransport(_slow_ha_handler),
    )
    ctx = ContextEngine(house_profile={})
    ctx.load_all_states(list(ha_states.values()))
    from tests.helpers_gate import bind_test_gate, gate_execute

    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
    gate = bind_test_gate(gw)

    try:
        # 2. Atomic rate-limit reservation: 6 concurrent AI calls on 6 DIFFERENT lights while limit=3
        #    Must allow & send EXACTLY 3 HTTP calls and block 3 immediately (zero in-flight bypass!).
        concurrent_ai_results = await asyncio.gather(
            *[
                gate_execute(
                    gate,
                    [ProposedAction(domain="light", service="turn_off", entity_id=f"light.ai_{i}", manager="home_manager")],
                    mode="full_auto",
                    server_origin="ai_proactive",
                )
                for i in range(1, 7)
            ]
        )
        flat_ai = [r[0] for r in concurrent_ai_results]
        assert sum(1 for r in flat_ai if r.allowed and r.executed) == 3
        assert sum(1 for r in flat_ai if not r.allowed and "tốc độ" in r.policy_reason.lower()) == 3
        assert len(sent_services) == 3

        # 3. Bucket isolation: AI bucket is now 3/3 FULL (5s window), yet security, user & preset rules MUST NOT contend!
        ai_extra = await gate_execute(
            gate,
            [ProposedAction(domain="light", service="turn_off", entity_id="light.ai_7", manager="energy_manager")],
            mode="full_auto",
            server_origin="ai_proactive",
        )
        assert ai_extra[0].allowed is False  # AI bucket still full

        sec_res, ui_res, chat_res, away_res, cam_res = await asyncio.gather(
            gate_execute(
                gate,
                [ProposedAction(domain="light", service="turn_on", entity_id="light.sec_gate", manager="security_vision_deterrent")],
                mode="full_auto",
                server_origin="user_preset_rule",
            ),
            gate_execute(
                gate,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.user_ui", manager="api_gateway")],
                mode="full_auto",
                server_origin="user_direct_ui",
            ),
            gate_execute(
                gate,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.user_chat", manager="butler_chat")],
                mode="full_auto",
                server_origin="chat_ai_extracted",
            ),
            gate_execute(
                gate,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.preset_away", manager="butler_away")],
                mode="full_auto",
                server_origin="user_preset_rule",
            ),
            gate_execute(
                gate,
                [ProposedAction(domain="light", service="turn_off", entity_id="light.preset_cam", manager="butler_camera_occupancy")],
                mode="full_auto",
                server_origin="user_preset_rule",
            ),
        )
        for lbl, res_list in (
            ("security", sec_res),
            ("user_ui", ui_res),
            ("user_chat", chat_res),
            ("preset_away", away_res),
            ("preset_cam", cam_res),
        ):
            assert res_list[0].allowed and res_list[0].executed, f"{lbl} was unexpectedly blocked: {res_list[0].policy_reason}"

        # 4. Detached utilities loop vs watchdog + non-overlapping utilities.tick()
        cfg_dir = tmp_path / "cfg_v263"
        cfg_dir.mkdir()
        for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
            (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
        cfg = AppConfig(base_dir=tmp_path)
        cfg.settings.setdefault("supervisor", {})["health_check_interval_sec"] = 0.03
        cfg.settings["supervisor"]["utilities_tick_interval_sec"] = 0.03
        cfg.settings["supervisor"]["ai_health_check_interval_sec"] = 9999

        class _DummyWS:
            connected = True
            reconnect_count = 0
            last_message_age_sec = 0.0
            _on_reconnect = None

            async def run_forever(self):
                await asyncio.sleep(10)

            def stop(self):
                pass

        mem = MemoryEngine(tmp_path / "v263_sup.db")
        await mem.initialize()
        gw_sup = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.5, verify_poll_interval_sec=0.02)
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw_sup, mem)  # type: ignore[arg-type]

        active_ticks = 0
        max_active_ticks = 0
        total_entered_ticks = 0

        async def _slow_tick_body(now_dt=None, now_ts=None):
            nonlocal active_ticks, max_active_ticks, total_entered_ticks
            total_entered_ticks += 1
            active_ticks += 1
            max_active_ticks = max(max_active_ticks, active_ticks)
            try:
                await asyncio.sleep(0.15)
                return {"ok": True}
            finally:
                active_ticks -= 1

        monkeypatch.setattr(sup.utilities, "_run_tick_body", _slow_tick_body)

        # (a) 3 simultaneous utilities.tick() calls must NEVER overlap (only 1 enters, 2 skipped cleanly)
        tick_outs = await asyncio.gather(sup.utilities.tick(), sup.utilities.tick(), sup.utilities.tick())
        assert max_active_ticks == 1
        assert total_entered_ticks == 1
        assert sum(1 for o in tick_outs if o.get("ok")) == 1

        # (b) Watchdog runs independently of a slow utilities.tick() in _utilities_loop!
        watchdog_cycles = 0

        class _CountingWS(_DummyWS):
            @property
            def last_message_age_sec(self):
                nonlocal watchdog_cycles
                watchdog_cycles += 1
                return 0.0

        sup.ha_ws = _CountingWS()  # type: ignore[assignment]
        sup._watchdog_task = asyncio.create_task(sup._watchdog_loop())
        sup._utilities_task = asyncio.create_task(sup._utilities_loop())
        try:
            await asyncio.sleep(0.22)
            # While slow utilities ticks take 0.15s each, watchdog (0.03s) must have iterated >= 4 times unobstructed!
            assert watchdog_cycles >= 4
            assert max_active_ticks == 1
        finally:
            await sup.stop()
            await mem.close()
    finally:
        await ha.close()
