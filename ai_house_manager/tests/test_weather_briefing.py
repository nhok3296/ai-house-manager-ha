"""Tests for rich Vietnamese Morning Weather Forecast (Wind, Beaufort, AQI, PM2.5, UV, Rain & Plant Care Advice)."""

from __future__ import annotations

import datetime
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.api.routes import router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
from house_manager.engines.butler_voice import ButlerVoiceEngine
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.entity_filter import collect_referenced_entities
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_weather_env(
    tmp_path: Path,
    monkeypatch,
    states: list[dict[str, Any]],
    *,
    weather_and_rain: dict[str, Any] | None = None,
    send_zalo_weather: bool = False,
) -> tuple[Supervisor, list[tuple[str, str, dict[str, Any]]], MemoryEngine, HARestClient]:
    cfg_dir = tmp_path / "cfg_wx"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = {
        "house": {
            "name": "Nhà Thời Tiết",
            "location": "Hải Châu, Đà Nẵng",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn"},
            "weather_and_rain": weather_and_rain
            if weather_and_rain is not None
            else {
                "weather_entity": "weather.hai_chau_tp_da_nang",
                "aqi_sensor": "sensor.waqi_da_nang_aqi",
                "pm25_sensor": "sensor.waqi_da_nang_pm25",
                "uv_sensor": "sensor.da_nang_uv_index",
            },
            "routines_entities": {},
        },
        "rooms": {},
    }
    cfg.settings["butler_utilities"]["google_home_tts"]["tts_entity"] = "tts.google_vi"
    cfg.settings["butler_utilities"]["google_home_tts"]["speaker_entity"] = "media_player.google_home"
    cfg.settings["butler_utilities"]["morning_routines"]["send_zalo_weather"] = send_zalo_weather

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.startswith("/api/services/"):
            dom, srv = request.url.path[len("/api/services/") :].split("/", 1)
            import json as _json

            calls.append((dom, srv, _json.loads(request.content.decode("utf-8") or "{}")))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(states)
    pe = PolicyEngine(load_yaml(ADDON_ROOT / "config" / "policies.yaml"))
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(tmp_path / f"wx_{abs(hash(str(states)[:40]))}.db")
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)
    brain = AIBrain()

    async def _no_llm(*_a: Any, **_kw: Any):
        raise RuntimeError("offline")

    monkeypatch.setattr(brain, "_call_provider", _no_llm)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    return sup, calls, mem, ha


def test_wind_bearing_beaufort_aqi_pm25_uv_helpers() -> None:
    assert ButlerUtilitiesEngine._wind_bearing_to_vi(0) == "Bắc"
    assert ButlerUtilitiesEngine._wind_bearing_to_vi(45) == "Đông Bắc"
    assert ButlerUtilitiesEngine._wind_bearing_to_vi(135) == "Đông Nam"
    assert ButlerUtilitiesEngine._wind_bearing_to_vi(225) == "Tây Nam"
    assert ButlerUtilitiesEngine._wind_bearing_to_vi("NE") == "Đông Bắc"
    assert ButlerUtilitiesEngine._wind_speed_to_kmh(10.0, "m/s") == 36.0
    assert ButlerUtilitiesEngine._wind_speed_to_kmh(20.0, "km/h") == 20.0
    assert ButlerUtilitiesEngine._classify_beaufort(15.0) == (3, "gió nhẹ đến vừa")
    assert ButlerUtilitiesEngine._classify_beaufort(42.0) == (6, "gió mạnh")
    assert ButlerUtilitiesEngine._classify_aqi(34) == ("tốt", "good")
    assert ButlerUtilitiesEngine._classify_aqi(165) == ("xấu", "unhealthy")
    assert ButlerUtilitiesEngine._classify_pm25(42.0) == ("kém", "unhealthy_sensitive")
    assert ButlerUtilitiesEngine._classify_uv(9.2) == "rất cao"


@pytest.mark.asyncio
async def test_weather_briefing_wind_storm_aqi_plant_advice_and_auto_detect(tmp_path: Path, monkeypatch) -> None:
    # 1. Strong wind (cấp 6, 43.2 km/h from 12 m/s, gust 54 km/h) + poor AQI (165) + heavy rain -> plant anchoring, drainage & mask advice!
    states_storm = [
        {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        {"entity_id": "media_player.google_home", "state": "idle", "attributes": {}},
        {
            "entity_id": "weather.hai_chau_tp_da_nang",
            "state": "pouring",
            "attributes": {
                "location": "Hải Châu, Đà Nẵng",
                "temperature": 23.5,
                "today_temperature": 26.0,
                "tonight_temperature": 20.5,
                "humidity": 90,
                "condition_text": "Mưa to kèm gió mạnh",
                "wind_speed": 12.0,
                "wind_speed_unit": "m/s",
                "wind_gust_speed": 15.0,
                "wind_bearing": 45,
                "precipitation_probability": 90,
            },
        },
        {"entity_id": "sensor.waqi_da_nang_aqi", "state": "165", "attributes": {"device_class": "aqi"}},
        {"entity_id": "sensor.waqi_da_nang_pm25", "state": "82.5", "attributes": {"device_class": "pm25", "unit_of_measurement": "µg/m³"}},
        {"entity_id": "sensor.da_nang_uv_index", "state": "2.0", "attributes": {}},
    ]
    sup, calls, mem, ha = _make_weather_env(tmp_path, monkeypatch, states_storm, send_zalo_weather=True)
    await mem.initialize()
    try:
        # EntityFilter protects configured AQI/PM2.5/UV sensors in profile_only mode
        refs = collect_referenced_entities(sup.config.house_profile, sup.config.settings)
        assert "sensor.waqi_da_nang_aqi" in refs
        assert "sensor.waqi_da_nang_pm25" in refs
        assert "sensor.da_nang_uv_index" in refs

        b = sup.utilities.build_morning_weather_briefing()
        d = b["data"]
        assert d["wind_kmh"] == 43.2
        assert d["wind_gust_kmh"] == 54.0
        assert d["wind_direction"] == "Đông Bắc"
        assert d["wind_beaufort"] == 6
        assert d["aqi"] == 165.0 and d["aqi_label"] == "xấu"
        assert d["pm25"] == 82.5

        # TTS broadcast starts with Chào buổi sáng and includes wind, AQI, and plant protection advice
        tts = b["tts_message"]
        assert tts.startswith("Chào buổi sáng!")
        assert "Đông Bắc" in tts and "cấp 6" in tts and "gió giật" in tts
        assert "AQI là 165" in tts and "mức xấu" in tts
        assert "chằng chống cây cối" in tts
        assert "thoát nước chậu cây" in tts

        # Zalo bulletin includes all structured sections including mask advice for poor AQI
        zalo = b["zalo_message"]
        assert "43.2 km/h" in zalo and "giật 54 km/h" in zalo
        assert "AQI 165" in zalo and "PM2.5 82.5" in zalo
        assert "chằng chống cây cối" in zalo
        assert "khẩu trang lọc bụi mịn" in zalo

        # ContextEngine exposes wind & AQI for AI Chat awareness
        snap = sup.context_engine.build_snapshot()
        w_ctx = snap["climate_details"]["weather"]
        assert w_ctx["aqi"] == "165" and w_ctx["wind_speed"] == 12.0 and w_ctx["wind_bearing"] == 45

        # Morning 06:20 tick fires BOTH TTS and Zalo (when send_zalo_weather=True) without double-speaking
        res_tick = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 28, 6, 21), now_ts=2000.0)
        assert "morning_weather" in (res_tick.get("morning_routines") or [])
        assert "morning_weather_zalo" in (res_tick.get("morning_routines") or [])
        tts_calls = [p for dom, _, p in calls if dom == "tts"]
        zalo_calls = [p for dom, _, p in calls if dom == "zalo_bot"]
        assert len(tts_calls) == 1 and "cấp 6" in tts_calls[0]["message"]
        assert len(zalo_calls) == 1 and "AQI 165" in zalo_calls[0]["message"]

        # API POST /utilities/weather-briefing/send + /setup/discover finds AQI/PM2.5/UV sensors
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
            r_api = client.post("/utilities/weather-briefing/send", json={"send_zalo": False, "speak_tts": False})
            assert r_api.status_code == 200
            body = r_api.json()
            assert body["data"]["wind_beaufort"] == 6
            assert body["data"]["aqi"] == 165.0

            r_disc = client.get("/setup/discover")
            assert r_disc.status_code == 200
            disc = r_disc.json()["discovered"]
            assert any(x["entity_id"] == "sensor.waqi_da_nang_aqi" for x in disc["aqi_sensors"])
            assert any(x["entity_id"] == "sensor.waqi_da_nang_pm25" for x in disc["pm25_sensors"])
            assert any(x["entity_id"] == "sensor.da_nang_uv_index" for x in disc["uv_sensors"])
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()

    # 2. Hot & dry day + auto-detected outdoor AQI (without explicit aqi_sensor configured, preferring outdoor WAQI over indoor purifier!)
    states_hot_auto = [
        {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        {
            "entity_id": "weather.hai_chau_tp_da_nang",
            "state": "sunny",
            "attributes": {
                "temperature": 35.0,
                "today_temperature": 36.5,
                "tonight_temperature": 26.0,
                "humidity": 46,
                "wind_speed": 10.0,
                "wind_speed_unit": "km/h",
                "wind_bearing": 135,
            },
        },
        {"entity_id": "sensor.bedroom_purifier_aqi", "state": "12", "attributes": {"device_class": "aqi"}},
        {"entity_id": "sensor.waqi_outdoor_aqi", "state": "42", "attributes": {"device_class": "aqi"}},
        {"entity_id": "sensor.open_meteo_uv_index", "state": "9.5", "attributes": {}},
    ]
    sup2, _, mem2, ha2 = _make_weather_env(
        tmp_path,
        monkeypatch,
        states_hot_auto,
        weather_and_rain={"weather_entity": "weather.hai_chau_tp_da_nang"},  # no explicit aqi_sensor!
    )
    await mem2.initialize()
    try:
        b2 = sup2.utilities.build_morning_weather_briefing()
        assert b2["data"]["aqi_entity"] == "sensor.waqi_outdoor_aqi"
        assert b2["data"]["aqi"] == 42.0 and b2["data"]["aqi_label"] == "tốt"
        assert b2["data"]["uv_index"] == 9.5 and b2["data"]["uv_label"] == "rất cao"
        assert b2["data"]["condition"] == "Trời nắng"  # fallback Vietnamese translation!
        assert any("tưới bổ sung" in a or "che nắng cho cây" in a for a in b2["data"]["advice"])

        # ButlerVoiceEngine accepts full rich weather TTS rewrite (>360 chars) without rejecting
        voice = ButlerVoiceEngine(ai_brain=None, context_engine=sup2.context_engine)
        assert voice._validate_candidate(
            b2["tts_message"],
            b2["tts_message"],
            "tts",
            required_substrings=["Chào buổi sáng"],
        ) is True
    finally:
        await sup2.stop()
        await mem2.close()
        await ha2.close()
