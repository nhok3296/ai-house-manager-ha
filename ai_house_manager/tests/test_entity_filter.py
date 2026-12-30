"""Tests for EntityFilter (token-saving entity pruning across ContextEngine, EventEngine, Supervisor, API & Web UI)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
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
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.entity_filter import EntityFilter, collect_referenced_entities
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.managers.environment_manager import EnvironmentManager
from house_manager.managers.security_manager import SecurityManager


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_1002_ha_states() -> list[dict[str, Any]]:
    """Simulate a real bloated 1,002-entity Home Assistant instance."""
    states: list[dict[str, Any]] = [
        # Core house entities (referenced in house_profile & settings)
        {"entity_id": "person.nguyen", "state": "home", "attributes": {"friendly_name": "Nguyễn"}},
        {"entity_id": "climate.ac_nguyen", "state": "cool", "attributes": {"friendly_name": "Điều hòa phòng Nguyễn", "temperature": 26}},
        {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        {"entity_id": "light.den_cong", "state": "off", "attributes": {"friendly_name": "Đèn cổng"}},
        {"entity_id": "fan.pk", "state": "on", "attributes": {"friendly_name": "Quạt phòng khách", "percentage": 50}},
        {"entity_id": "cover.rem_pk", "state": "open", "attributes": {"friendly_name": "Rèm phòng khách"}},
        {"entity_id": "lock.main_door", "state": "locked", "attributes": {"friendly_name": "Khóa cửa chính"}},
        {"entity_id": "binary_sensor.tu_lanh_door", "state": "off", "attributes": {"device_class": "door", "friendly_name": "Cửa tủ lạnh"}},
        {"entity_id": "binary_sensor.cua_chinh", "state": "off", "attributes": {"device_class": "door", "friendly_name": "Cửa chính"}},
        {"entity_id": "sensor.inverter_pv_total_power", "state": "2400", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.inverter_load_power", "state": "1.2", "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        {"entity_id": "sensor.inverter_battery", "state": "82", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        {"entity_id": "weather.danang", "state": "cloudy", "attributes": {"temperature": 24, "humidity": 75}},
        {"entity_id": "camera.truoc_cong", "state": "idle", "attributes": {"friendly_name": "Camera Trước cổng"}},
        {"entity_id": "binary_sensor.truoc_cong_person_occupancy", "state": "off", "attributes": {"device_class": "occupancy"}},
        {"entity_id": "image.truoc_cong_person", "state": "2026-12-27T10:00:00", "attributes": {}},
        {"entity_id": "tts.google_vi", "state": "unknown", "attributes": {"friendly_name": "Google TTS"}},
        {"entity_id": "media_player.google_home", "state": "idle", "attributes": {"friendly_name": "Loa Google Home"}},
        {"entity_id": "switch.ct_nuocnong", "state": "off", "attributes": {"friendly_name": "Bình nước nóng"}},
        {"entity_id": "input_button.thay_loi_loc", "state": "unknown", "attributes": {"friendly_name": "Thay lõi lọc"}},
    ]
    # Add 982 typical noisy/unneeded HA entities (updates, buttons, diagnostic RSSI/linkquality, unused TVs, extra sensors, Frigate labels)
    for i in range(1, 201):
        states.append({"entity_id": f"sensor.zigbee_{i}_linkquality", "state": "120", "attributes": {"entity_category": "diagnostic", "friendly_name": f"Zigbee {i} LQI"}})
    for i in range(1, 151):
        states.append({"entity_id": f"update.addon_or_fw_{i}", "state": "off", "attributes": {"friendly_name": f"Firmware Update {i}"}})
    for i in range(1, 151):
        states.append({"entity_id": f"button.device_restart_{i}", "state": "unknown", "attributes": {"entity_category": "config", "friendly_name": f"Restart {i}"}})
    for i in range(1, 151):
        states.append({"entity_id": f"sensor.plug_{i}_temperature", "state": "31.2", "attributes": {"device_class": "temperature", "unit_of_measurement": "°C", "friendly_name": f"Plug {i} Temp"}})
    for i in range(1, 101):
        states.append({"entity_id": f"binary_sensor.frigate_cam_{i}_motion", "state": "off", "attributes": {"device_class": "motion", "friendly_name": f"Cam {i} Motion"}})
    for i in range(1, 101):
        states.append({"entity_id": f"sensor.aux_device_{i}_rssi", "state": "-65", "attributes": {"friendly_name": f"RSSI {i}"}})
    for i in range(1, 51):
        states.append({"entity_id": f"media_player.android_tv_{i}", "state": "unavailable", "attributes": {"friendly_name": f"Android TV {i}"}})
    for i in range(1, 83):
        states.append({"entity_id": f"number.led_brightness_{i}", "state": "50", "attributes": {"friendly_name": f"LED Brightness {i}"}})
    assert len(states) == 1002
    return states


def _house_profile_and_settings() -> tuple[dict[str, Any], dict[str, Any]]:
    hp = {
        "house": {
            "name": "Nhà 1002 Entities",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn"},
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                },
            },
            "doors": {
                "main_lock": "lock.main_door",
                "fridge_door": "binary_sensor.tu_lanh_door",
                "exterior_doors": {"binary_sensor.cua_chinh": "Cửa chính"},
                "exterior_security_lights": ["light.den_cong"],
            },
            "weather_and_rain": {"weather_entity": "weather.danang"},
            "routines_entities": {
                "curtains": [{"entity_id": "cover.rem_pk"}],
                "monitored_appliances": [{"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"}],
                "maintenance_items": [{"key": "filter", "entity_id": "input_button.thay_loi_loc", "name": "Lõi lọc"}],
            },
        },
        "rooms": {
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk"],
                "fans": ["fan.pk"],
                "covers": ["cover.rem_pk"],
            },
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
        },
    }
    st = load_yaml(ADDON_ROOT / "config" / "settings.yaml")
    st["security_vision"]["camera_map"] = {
        "truoc_cong": {
            "camera": "camera.truoc_cong",
            "label": "Trước cổng",
            "deterrent_light": "light.den_cong",
        }
    }
    st["butler_utilities"]["google_home_tts"]["tts_entity"] = "tts.google_vi"
    st["butler_utilities"]["google_home_tts"]["speaker_entity"] = "media_player.google_home"
    return hp, st


def test_entity_filter_profile_only_smart_clean_patterns_and_token_reduction() -> None:
    """Proves 1,002 entities drop to 20 in profile_only mode, protecting every configured entity
    and shrinking serialized LLM manager prompt payloads dramatically."""
    hp, st = _house_profile_and_settings()
    all_states = _make_1002_ha_states()
    refs = collect_referenced_entities(hp, st)

    # All 20 core house entities MUST be automatically protected as referenced
    for must_keep in (
        "person.nguyen",
        "climate.ac_nguyen",
        "light.pk",
        "light.den_cong",
        "fan.pk",
        "cover.rem_pk",
        "lock.main_door",
        "binary_sensor.tu_lanh_door",
        "binary_sensor.cua_chinh",
        "sensor.inverter_pv_total_power",
        "sensor.inverter_load_power",
        "sensor.inverter_battery",
        "weather.danang",
        "camera.truoc_cong",
        "binary_sensor.truoc_cong_person_occupancy",
        "image.truoc_cong_person",
        "tts.google_vi",
        "media_player.google_home",
        "switch.ct_nuocnong",
        "input_button.thay_loi_loc",
    ):
        assert must_keep in refs, f"Missing referenced core entity: {must_keep}"

    # 1. Baseline unfiltered (1,002 entities)
    ctx = ContextEngine(house_profile=hp)
    ctx.load_all_states(all_states)
    assert ctx.total_ha_entity_count == 1002
    assert ctx.entity_count == 1002
    snap_before = ctx.build_snapshot()
    env_slice_before = json.dumps(EnvironmentManager().slice_context(snap_before, []), ensure_ascii=False)
    sec_slice_before = json.dumps(SecurityManager().slice_context(snap_before, []), ensure_ascii=False)

    # 2. Switch to smart_clean (auto_exclude_noise_domains + auto_exclude_diagnostic)
    stats_smart = ctx.configure_entity_filter(
        {"mode": "exclude_list", "auto_exclude_noise_domains": True, "auto_exclude_diagnostic": True},
        referenced_entities=refs,
    )
    # 200 linkquality(diag) + 150 update + 150 button(config) + 82 number = 582 dropped immediately!
    assert stats_smart["excluded_count"] == 582
    assert stats_smart["tracked_count"] == 420
    # Referenced tts / image / input_button MUST STILL BE KEPT despite being in NOISE_DOMAINS!
    assert ctx.get_state("tts.google_vi") is not None
    assert ctx.get_state("image.truoc_cong_person") is not None
    assert ctx.get_state("input_button.thay_loi_loc") is not None
    assert ctx.get_state("update.addon_or_fw_1") is None
    assert ctx.get_state("sensor.zigbee_1_linkquality") is None

    # 3. Exclude domain media_player + wildcard *_rssi -> Android TVs & RSSI gone, Google Home speaker PROTECTED!
    ctx.configure_entity_filter(
        {
            "mode": "exclude_list",
            "auto_exclude_noise_domains": True,
            "auto_exclude_diagnostic": True,
            "excluded_domains": ["media_player"],
            "excluded_patterns": ["*_rssi"],
        },
        referenced_entities=refs,
    )
    assert ctx.get_state("media_player.android_tv_1") is None
    assert ctx.get_state("sensor.aux_device_1_rssi") is None
    assert ctx.get_state("media_player.google_home") is not None

    # 4. Switch to profile_only (maximum token savings): 1,002 -> 20 (-98%)!
    stats_prof = ctx.configure_entity_filter(
        {"mode": "profile_only", "auto_exclude_noise_domains": True, "auto_exclude_diagnostic": True},
        referenced_entities=refs,
    )
    assert stats_prof["total_ha_entities"] == 1002
    assert stats_prof["tracked_count"] == 20
    assert stats_prof["excluded_count"] == 982
    assert stats_prof["saved_pct"] == 98

    snap_after = ctx.build_snapshot()
    env_slice_after = json.dumps(EnvironmentManager().slice_context(snap_after, []), ensure_ascii=False)
    sec_slice_after = json.dumps(SecurityManager().slice_context(snap_after, []), ensure_ascii=False)
    assert len(env_slice_after) < len(env_slice_before) * 0.45
    assert len(sec_slice_after) < len(sec_slice_before) * 0.45

    # 5. Brand-new empty house in profile_only gracefully falls back (never drops to 0 blindly)
    ef_empty = EntityFilter({"mode": "profile_only"}, referenced_entities=set())
    assert ef_empty.should_track("light.any_light", {"state": "on", "attributes": {}}) is True


@pytest.mark.asyncio
async def test_entity_filter_event_drop_api_persistence_and_live_ui(tmp_path: Path, monkeypatch) -> None:
    """Verifies EventEngine front-door filtering, /entities/filter & /bulk APIs, persistence across restart,
    /setup/discover full-catalog access, and live Node.js Web UI execution."""
    cfg_dir = tmp_path / "cfg_ef"
    cfg_dir.mkdir()
    hp, st = _house_profile_and_settings()
    import yaml as _yaml

    (cfg_dir / "house_profile.yaml").write_text(_yaml.safe_dump(hp, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (cfg_dir / "settings.yaml").write_text(_yaml.safe_dump(st, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (cfg_dir / "policies.yaml").write_text((ADDON_ROOT / "config" / "policies.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    all_states = _make_1002_ha_states()

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/states":
            return httpx.Response(200, json=all_states)
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    def _make_sup(mem: MemoryEngine) -> Supervisor:
        cfg = AppConfig(base_dir=tmp_path)
        ctx = ContextEngine(house_profile=cfg.house_profile)
        pe = PolicyEngine(cfg.policies)
        gw = ActionGateway(ha, pe, ctx)
        ev = EventEngine()
        notifier = ZaloNotifier(ha, enabled=False)
        notifier.attach_context(ctx)
        sup = Supervisor(cfg, ha, _DummyWS(), ev, ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
        sup._last_ha_sync_ok = True
        return sup

    db_path = tmp_path / "ef_persist.db"
    mem = MemoryEngine(db_path)
    await mem.initialize()
    sup = _make_sup(mem)
    sup.context_engine.load_all_states(all_states)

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
            # 1. GET /entities/filter baseline shows 1002/1002 + accurate profile_only preview
            r0 = client.get("/entities/filter?limit=50")
            assert r0.status_code == 200
            d0 = r0.json()
            assert d0["stats"]["total_ha_entities"] == 1002
            assert d0["stats"]["tracked_count"] == 1002
            assert d0["preview_profile_only"]["tracked_count"] == 20
            assert d0["preview_profile_only"]["saved_pct"] == 98

            # 2. Apply profile_only preset via POST /entities/filter/bulk
            r_prof = client.post("/entities/filter/bulk", json={"action": "apply_preset", "preset": "profile_only"})
            assert r_prof.status_code == 200
            d_prof = r_prof.json()
            assert d_prof["stats"]["tracked_count"] == 20
            assert d_prof["stats"]["excluded_count"] == 982
            assert d_prof["stats"]["saved_pct"] == 98

            # 3. /health reflects tracked (20) vs total HA (1002), while /setup/discover still sees all 1002!
            h = client.get("/health").json()
            assert h["entity_count"] == 20
            assert h["total_ha_entity_count"] == 1002
            assert h["entity_filter_stats"]["saved_pct"] == 98

            disc = client.get("/setup/discover").json()
            assert disc["total_entities"] == 1002
            assert disc["tracked_entities"] == 20

            # 4. EventEngine drops WebSocket events for excluded entities immediately WITHOUT touching snapshot cache!
            _ = sup.context_engine.build_snapshot()
            cache_ts_before = sup.context_engine._snapshot_cache_ts
            ev_dropped = await sup.event_engine.process_raw_event(
                {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": "binary_sensor.frigate_cam_1_motion",
                        "old_state": {"state": "off", "attributes": {}},
                        "new_state": {"state": "on", "attributes": {"device_class": "motion"}},
                    },
                }
            )
            assert ev_dropped is None
            assert sup.event_engine.stats["filtered_out"] == 1
            assert sup.context_engine._snapshot_cache_ts == cache_ts_before
            # Raw catalog still silently recorded latest state for UI visibility
            assert sup.context_engine.get_all_raw_states()["binary_sensor.frigate_cam_1_motion"]["state"] == "on"
            assert sup.context_engine.get_state("binary_sensor.frigate_cam_1_motion") is None

            # Tracked entity event still flows normally!
            ev_kept = await sup.event_engine.process_raw_event(
                {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": "binary_sensor.cua_chinh",
                        "old_state": {"state": "off", "attributes": {"device_class": "door"}},
                        "new_state": {"state": "on", "attributes": {"device_class": "door"}},
                    },
                }
            )
            assert ev_kept is not None and ev_kept.entity_id == "binary_sensor.cua_chinh"

            # 5. Restore 1 specific extra entity while staying in profile_only -> tracked becomes 21!
            r_rest = client.post(
                "/entities/filter/bulk",
                json={"action": "restore_entities", "entity_ids": ["sensor.plug_1_temperature"]},
            )
            assert r_rest.status_code == 200
            assert r_rest.json()["stats"]["tracked_count"] == 21
            assert sup.context_engine.get_state("sensor.plug_1_temperature") is not None

            # 6. Exclude a specific entity -> tracked drops back to 20!
            r_excl = client.post(
                "/entities/filter/bulk",
                json={"action": "exclude_entities", "entity_ids": ["sensor.plug_1_temperature"]},
            )
            assert r_excl.status_code == 200
            assert r_excl.json()["stats"]["tracked_count"] == 20
            assert sup.context_engine.get_state("sensor.plug_1_temperature") is None

            # 7. Real Node.js execution of index.html init() + pollAll(true) + loadEntityFilter(true)
            html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
            scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
            js_code = max(scripts, key=len)

            fixtures: dict[str, Any] = {}
            for ep in (
                "/gui/meta",
                "/health",
                "/context",
                "/decisions?limit=25",
                "/actions?limit=25",
                "/events?limit=40",
                "/utilities/status",
                "/approvals?status=pending&limit=20",
                "/safety/kill-switch",
                "/entities/filter?q=&domain=&status=all&limit=100&offset=0",
            ):
                resp = client.get(ep)
                assert resp.status_code == 200, f"{ep} failed: {resp.status_code}"
                fixtures[ep] = resp.json()

            harness = """
const vm = require('vm');
const fs = require('fs');
const fixtures = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const jsCode = fs.readFileSync(process.argv[3], 'utf8');
const errors = [];
const elems = new Map();
function makeEl(id) {
  if (!elems.has(id)) {
    elems.set(id, {
      id, textContent: '', innerHTML: '', value: '', checked: false, style: {}, dataset: {}, title: '',
      classList: { _s: new Set(), add(...a){a.forEach(x=>this._s.add(x));}, remove(...a){a.forEach(x=>this._s.delete(x));}, toggle(x,f){if(f===undefined){this._s.has(x)?this._s.delete(x):this._s.add(x);}else if(f){this._s.add(x);}else{this._s.delete(x);}}, contains(x){return this._s.has(x);} },
      addEventListener() {}, removeEventListener() {}, appendChild() {}, querySelector() { return null; }, querySelectorAll() { return []; }, setAttribute() {}, removeAttribute() {}, focus() {}, scrollIntoView() {}, scrollTop: 0, scrollHeight: 0,
    });
  }
  return elems.get(id);
}
const document = {
  hidden: false,
  getElementById: (id) => makeEl(id),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl('dyn_' + tag + '_' + Math.random()),
  addEventListener: () => {},
  body: makeEl('body'),
};
const sandbox = {
  window: { location: { pathname: '/', href: 'http://localhost:8765/', origin: 'http://localhost:8765' }, addEventListener() {}, innerWidth: 1280 },
  document,
  console: { log(){}, warn(){}, error(...a){ errors.push(a.join(' ')); } },
  localStorage: { _m: {}, getItem(k){return this._m[k]??null;}, setItem(k,v){this._m[k]=String(v);}, removeItem(k){delete this._m[k];} },
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  URLSearchParams, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Promise, Map, Set, Error,
  fetch: async (url) => {
    const key = String(url).replace(/^\\.?\\//, '/');
    if (key in fixtures) return { ok: true, status: 200, json: async () => fixtures[key], text: async () => JSON.stringify(fixtures[key]) };
    return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' };
  },
};
sandbox.globalThis = sandbox;
const ctx = vm.createContext(sandbox);
vm.runInContext(jsCode, ctx, { filename: 'index.html' });
(async () => {
  await vm.runInContext('init()', ctx);
  await vm.runInContext('pollAll(true)', ctx);
  await vm.runInContext('loadEntityFilter(true)', ctx);
  console.log(JSON.stringify({
    errors,
    kpiEnt: elems.get('kpi-ha-ent')?.textContent || '',
    kpiBtn: elems.get('btn-kpi-filter-ent')?.textContent || '',
    statTracked: elems.get('ef-stat-tracked')?.textContent || '',
    statSaved: elems.get('ef-stat-saved')?.textContent || '',
    tableHasRows: (elems.get('tbl-ef-entities')?.innerHTML || '').includes('climate.ac_nguyen'),
  }));
})().catch((e) => { console.error(e && e.stack ? e.stack : String(e)); process.exit(1); });
"""
            fx_path = tmp_path / "ef_fx.json"
            js_path = tmp_path / "ef_app.js"
            hr_path = tmp_path / "ef_hr.js"
            fx_path.write_text(json.dumps(fixtures), encoding="utf-8")
            js_path.write_text(js_code, encoding="utf-8")
            hr_path.write_text(harness, encoding="utf-8")
            run = subprocess.run(["node", str(hr_path), str(fx_path), str(js_path)], capture_output=True, text=True, timeout=15)
            assert run.returncode == 0, f"Node UI check failed: {run.stderr}"
            out = json.loads(run.stdout.strip().splitlines()[-1])
            assert out["errors"] == [], f"JS console errors: {out['errors']}"
            assert out["kpiEnt"] == "20 / 1002 entities"
            assert out["kpiBtn"] == "-98%"
            assert "20" in out["statTracked"]
            assert "-98%" in out["statSaved"]
            assert out["tableHasRows"] is True

        # 8. Persistence across Add-on restart: new Supervisor reloads settings.yaml & SQLite and keeps 20/1002!
        sup2 = _make_sup(mem)
        await sup2.restore_runtime_overrides()
        sup2.apply_entity_filter()
        sup2.context_engine.load_all_states(all_states)
        assert sup2.context_engine.entity_count == 20
        assert sup2.context_engine.total_ha_entity_count == 1002
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
