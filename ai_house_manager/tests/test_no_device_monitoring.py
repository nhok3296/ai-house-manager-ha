"""Comprehensive verification suite proving complete removal of Device Status Monitoring (v3.3.0)
while preserving 100% of Home State, AI Intelligence, Frigate Security, Electrical Safety,
Household Automation, Action Gateway notifications, and Web UI runtime stability.

Covers all 13 mandatory verification checks + live Node.js Web UI pollAll() execution.
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.api.routes import router
from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, VisionVerificationResult
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.version import APP_VERSION


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


def _make_profile() -> dict[str, Any]:
    return {
        "house": {
            "name": "Nhà Kiểm Thử v3.3.0",
            "climate_region": "tropical_central",
            "members": {"person.nguyen": "Nguyễn", "person.thu": "Chị Thư"},
            "friendly_names": {
                "light.pk": "Đèn phòng khách",
                "light.den_cong": "Đèn cổng",
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "climate.ac_bome": "Điều hòa phòng Bố Mẹ",
                "binary_sensor.tu_lanh_door": "Cửa tủ lạnh",
                "binary_sensor.cua_so_bome": "Cửa sổ Bố Mẹ",
                "sensor.inverter_fault_code": "Mã lỗi Inverter",
            },
            "energy_system": {
                "enabled": True,
                "battery_kwh": 16.0,
                "pv_peak_w": 8680,
                "key_entities": {
                    "pv_total_power": "sensor.inverter_pv_total_power",
                    "load_power": "sensor.inverter_load_power",
                    "battery_soc": "sensor.inverter_battery",
                    "battery_power": "sensor.inverter_battery_power",
                    "inverter_fault": "sensor.inverter_fault_code",
                    "offgrid_shed": "input_boolean.offgrid_shed",
                },
            },
            "doors": {
                "main_lock": "lock.main_door",
                "fridge_door": "binary_sensor.tu_lanh_door",
                "exterior_doors": {"binary_sensor.cua_so_bome": "Cửa sổ Bố Mẹ"},
                "exterior_security_lights": ["light.den_cong"],
            },
            "routines_entities": {
                "monitored_appliances": [
                    {"key": "heater", "entity_id": "switch.ct_nuocnong", "name": "Bình nước nóng"}
                ],
                "curtains": [{"entity_id": "cover.rem_pk", "name": "Rèm phòng khách"}],
            },
        },
        "rooms": {
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen", "person.thu"],
                "climates": ["climate.ac_nguyen"],
            },
            "phong_ngu_bome": {
                "name": "Phòng ngủ Bố Mẹ",
                "climates": ["climate.ac_bome"],
                "sensors": ["binary_sensor.cua_so_bome"],
            },
            "phong_khach": {
                "name": "Phòng khách",
                "lights": ["light.pk"],
                "covers": ["cover.rem_pk"],
            },
        },
    }


def _build_env(
    tmp_path: Path,
    monkeypatch,
    states: dict[str, dict[str, Any]],
) -> tuple[Supervisor, HARestClient, MemoryEngine, list[dict[str, Any]], list[dict[str, Any]]]:
    cfg_dir = tmp_path / "cfg_v330"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _make_profile()
    cfg.settings["security_vision"]["camera_map"] = {
        "truoc_cong": {
            "camera": "camera.truoc_cong",
            "label": "Trước cổng",
            "deterrent_light": "light.den_cong",
            "is_public_sidewalk": False,
            "zone_desc": "Sân trước cổng",
        }
    }

    zalo_messages: list[dict[str, Any]] = []
    zalo_photos: list[dict[str, Any]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/states":
            return httpx.Response(200, json=list(states.values()))
        if request.method == "POST" and path == "/api/services/zalo_bot/send_message":
            zalo_messages.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        if request.method == "POST" and path == "/api/services/zalo_bot/send_photo":
            zalo_photos.append(json.loads(request.content.decode("utf-8") or "{}"))
            return httpx.Response(200, json=[])
        if request.method == "POST" and path.startswith("/api/services/"):
            _, srv = path[len("/api/services/") :].split("/", 1)
            body = json.loads(request.content.decode("utf-8") or "{}")
            eid = body.get("entity_id")
            if eid in states:
                if srv == "turn_off":
                    states[eid] = {**states[eid], "state": "off"}
                elif srv == "turn_on":
                    states[eid] = {**states[eid], "state": "on"}
                elif srv == "set_temperature":
                    attrs = dict(states[eid].get("attributes") or {})
                    attrs["temperature"] = body["temperature"]
                    states[eid] = {**states[eid], "attributes": attrs}
                elif srv == "open_cover":
                    states[eid] = {**states[eid], "state": "open"}
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/api/states/"):
            eid = path[len("/api/states/") :]
            return httpx.Response(200, json=states.get(eid, {"entity_id": eid, "state": "off", "attributes": {}}))
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    async def _fake_capture(cam: str, key: str) -> tuple[bytes, str]:
        return b"\xff\xd8\xff\xd9", f"/config/www/ai_security_{key}.jpg"

    monkeypatch.setattr(ha, "capture_and_fetch_snapshot", _fake_capture)

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    policies["limits"]["action_cooldown_sec"] = 0
    pe = PolicyEngine(policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(states.values()))
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.4, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / f"v330_{time.monotonic_ns()}.db")
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)
    gw.attach_notifier(notifier)
    brain = AIBrain()

    async def _offline_llm(*_a: Any, **_kw: Any) -> tuple[str, str]:
        raise RuntimeError("offline_in_unit_test")

    monkeypatch.setattr(brain, "_call_provider", _offline_llm)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, brain, gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    sup.set_mode("AUTO")
    return sup, ha, mem, zalo_messages, zalo_photos


@pytest.mark.asyncio
async def test_checks_1_2_3_4_no_unknown_unavailable_stale_alerts_or_polling(tmp_path: Path, monkeypatch) -> None:
    """Checks 1, 2, 3 & 4:
    1. Entity -> unknown creates zero incident & zero notification.
    2. Entity -> unavailable creates zero incident & zero notification.
    3. Entity unchanged/stale for hours creates zero stale alert.
    4. No Device Monitoring scheduler/polling/modules remain anywhere in Supervisor, ContextEngine, HARestClient, or ToolRegistry.
    """
    old_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=12)).isoformat()
    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "sensor.frigate_person_last_camera": {"entity_id": "sensor.frigate_person_last_camera", "state": "unknown", "last_changed": old_iso, "attributes": {}},
        "sensor.cua_nguyen_battery": {"entity_id": "sensor.cua_nguyen_battery", "state": "unknown", "last_changed": old_iso, "attributes": {"device_class": "battery"}},
        "media_player.android_tv": {"entity_id": "media_player.android_tv", "state": "unavailable", "last_changed": old_iso, "attributes": {}},
        "camera.san_xe": {"entity_id": "camera.san_xe", "state": "unavailable", "last_changed": old_iso, "attributes": {}},
        "binary_sensor.zigbee_sensor_availability": {"entity_id": "binary_sensor.zigbee_sensor_availability", "state": "off", "last_changed": old_iso, "attributes": {}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "unavailable", "last_changed": old_iso, "attributes": {"device_class": "power"}},
        "sensor.ct_bep1_power": {"entity_id": "sensor.ct_bep1_power", "state": "0", "last_updated": old_iso, "last_changed": old_iso, "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "72", "last_updated": old_iso, "last_changed": old_iso, "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
    }
    sup, ha, mem, zalo_msgs, _ = _build_env(tmp_path, monkeypatch, states)
    await mem.initialize()
    try:
        # Check 1 & 2: Transitions to unknown / unavailable are dropped by EventEngine & ignored by ProactiveEngine
        for target_eid, target_state in (
            ("sensor.cua_nguyen_battery", "unknown"),
            ("camera.san_xe", "unavailable"),
            ("sensor.inverter_pv_total_power", "unavailable"),
            ("media_player.android_tv", "unavailable"),
        ):
            ev = await sup.event_engine.process_raw_event(
                {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": target_eid,
                        "old_state": {"state": "100", "attributes": {}},
                        "new_state": {"state": target_state, "attributes": {}},
                    },
                }
            )
            assert ev is None, f"Transition to {target_state} on {target_eid} must not generate monitoring event"

        # Check 1, 2, 3: HomeStateModel has NO device_health; ProactiveEngine scans 5x -> 0 incidents, 0 Zalo alerts!
        hs = sup.get_home_state()
        assert "device_health" not in hs
        assert "device_health" not in HomeStateModel.to_llm_context(hs)
        for _ in range(5):
            scan = await sup.proactive_engine.scan_and_act()
            assert scan["incidents"] == []
            assert scan["handled_count"] == 0
        assert zalo_msgs == []

        # Permanent ZaloNotifier guard blocks any accidental legacy device-monitoring scenario call
        blocked_send = await sup.notifier.send("Cảnh báo offline", "Test", scenario="proactive_critical_offline")  # type: ignore[union-attr]
        assert blocked_send is False
        blocked_stale = await sup.notifier.send("Cảnh báo stale", "Test", scenario="proactive_telemetry_stale")  # type: ignore[union-attr]
        assert blocked_stale is False
        assert zalo_msgs == []

        # Check 4: Zero monitoring modules, polling methods, attributes, or tools remain
        assert not (ADDON_ROOT / "src" / "house_manager" / "engines" / "incident_manager.py").exists()
        assert not (ADDON_ROOT / "src" / "house_manager" / "engines" / "notification_gateway.py").exists()
        assert not hasattr(sup, "incident_manager")
        assert not hasattr(sup, "notification_gateway")
        assert not hasattr(sup, "refresh_telemetry_last_reported")
        assert not hasattr(sup, "_refresh_monitoring_metadata")
        assert not hasattr(sup, "get_monitoring_overview")
        assert not hasattr(sup.context_engine, "_offline_first_seen")
        assert not hasattr(sup.context_engine, "_live_last_reported")
        assert not hasattr(sup.context_engine, "record_telemetry_refresh")
        assert not hasattr(sup.context_engine, "update_entity_metadata")
        assert not hasattr(ha, "fetch_last_reported")
        assert not hasattr(ha, "fetch_entity_monitoring_metadata")
        assert "get_device_health" not in [t["name"] for t in sup.tool_registry.list_specs()]
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_check_5_no_monitoring_api_ui_settings_db_and_live_js_pollall(tmp_path: Path, monkeypatch) -> None:
    """Check 5: Zero Device Monitoring API endpoints, UI controls, settings.yaml keys, or DB tables;
    legacy monitoring tables are dropped cleanly on startup, and index.html pollAll() runs cleanly in Node.js."""
    # Settings YAML must have NO monitoring block
    settings_data = yaml.safe_load((ADDON_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert "monitoring" not in settings_data
    assert settings_data["app"]["version"] == APP_VERSION == "3.5.0"

    # Legacy SQLite DB containing old monitoring tables & config -> dropped cleanly on MemoryEngine.initialize()
    legacy_db = tmp_path / "legacy_upgrade.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute("CREATE TABLE monitoring_incidents (id INTEGER PRIMARY KEY, fingerprint TEXT)")
    conn.execute("CREATE TABLE monitoring_notification_log (id INTEGER PRIMARY KEY, entity_id TEXT)")
    conn.execute("CREATE TABLE house_profile (key TEXT PRIMARY KEY, value_json TEXT, updated_at REAL)")
    conn.execute("INSERT INTO house_profile(key, value_json, updated_at) VALUES ('monitoring_config', '{}', 1.0)")
    conn.commit()
    conn.close()

    mem_upg = MemoryEngine(legacy_db)
    await mem_upg.initialize()
    try:
        conn2 = sqlite3.connect(legacy_db)
        tables = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        cfg_rows = conn2.execute("SELECT key FROM house_profile WHERE key = 'monitoring_config'").fetchall()
        conn2.close()
        assert "monitoring_incidents" not in tables
        assert "monitoring_notification_log" not in tables
        assert cfg_rows == []
    finally:
        await mem_upg.close()

    # FastAPI routes: NO /monitoring/* route exists & /gui/meta has NO monitoring_mode
    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
    }
    sup, ha, mem, _, _ = _build_env(tmp_path, monkeypatch, states)
    await mem.initialize()
    app = FastAPI()
    app.include_router(router)
    app.state.supervisor = sup

    try:
        route_paths = [getattr(r, "path", "") for r in app.routes]
        assert not any("/monitoring" in p for p in route_paths)

        with TestClient(app) as client:
            assert client.get("/monitoring/overview").status_code == 404
            assert client.post("/monitoring/config", json={}).status_code == 404
            assert client.post("/monitoring/scan").status_code == 404

            r_meta = client.get("/gui/meta")
            assert r_meta.status_code == 200
            meta_json = r_meta.json()
            assert "monitoring_mode" not in meta_json
            assert meta_json["version"] == "3.5.0"
            assert meta_json["build_info"]["version"] == "3.5.0"

            # Verify Web UI HTML has ZERO monitoring panels/controls/endpoints
            html = (ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html").read_text(encoding="utf-8")
            assert "/monitoring/" not in html
            assert "sel-monitoring-mode" not in html
            assert "zigbee_only" not in html
            assert "monitoring_mode" not in html
            assert "renderMonitoringOverview" not in html

            # Real Node.js execution of embedded JS running init() + pollAll(true) against real FastAPI payloads!
            scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
            assert scripts, "Embedded JS script not found in index.html"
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
const fetchedUrls = [];
const elems = new Map();
function makeEl(id) {
  if (!elems.has(id)) {
    elems.set(id, {
      id, textContent: '', innerHTML: '', value: '', checked: false, style: {}, dataset: {},
      classList: { _s: new Set(), add(...a){a.forEach(x=>this._s.add(x));}, remove(...a){a.forEach(x=>this._s.delete(x));}, toggle(x,f){if(f===undefined){this._s.has(x)?this._s.delete(x):this._s.add(x);}else if(f){this._s.add(x);}else{this._s.delete(x);}}, contains(x){return this._s.has(x);} },
      addEventListener() {}, removeEventListener() {}, appendChild() {}, querySelector() { return null; }, querySelectorAll() { return []; }, setAttribute() {}, removeAttribute() {}, focus() {}, scrollTop: 0, scrollHeight: 0,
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
const windowObj = {
  location: { pathname: '/', href: 'http://localhost:8765/', origin: 'http://localhost:8765' },
  addEventListener: () => {},
  innerWidth: 1280,
};
const sandbox = {
  window: windowObj, document, console: { log(){}, warn(){}, error(...a){ errors.push(a.join(' ')); } },
  localStorage: { _m: {}, getItem(k){return this._m[k]??null;}, setItem(k,v){this._m[k]=String(v);}, removeItem(k){delete this._m[k];} },
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  URLSearchParams, Date, Math, JSON, Object, Array, Number, String, Boolean, RegExp, Promise, Map, Set, Error,
  fetch: async (url) => {
    const u = String(url);
    fetchedUrls.push(u);
    const key = u.replace(/^\\.?\\//, '/');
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
  const badge = elems.get('app-build-badge') ? elems.get('app-build-badge').textContent : '';
  const connText = elems.get('conn-text') ? elems.get('conn-text').textContent : '';
  console.log(JSON.stringify({ errors, fetchedUrls, badge, connText }));
})().catch((e) => {
  console.error(e && e.stack ? e.stack : String(e));
  process.exit(1);
});
"""
            fx_path = tmp_path / "fixtures.json"
            js_path = tmp_path / "app.js"
            hr_path = tmp_path / "harness.js"
            fx_path.write_text(json.dumps(fixtures), encoding="utf-8")
            js_path.write_text(js_code, encoding="utf-8")
            hr_path.write_text(harness, encoding="utf-8")

            # Syntax check first
            chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, timeout=15)
            assert chk.returncode == 0, f"node --check failed: {chk.stderr}"

            # Runtime execution check
            run = subprocess.run(
                ["node", str(hr_path), str(fx_path), str(js_path)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert run.returncode == 0, f"Node runtime failed: {run.stderr}"
            out = json.loads(run.stdout.strip().splitlines()[-1])
            assert out["errors"] == [], f"JS console errors during pollAll(): {out['errors']}"
            assert not any("/monitoring" in u for u in out["fetchedUrls"])
            assert "v3.5.0" in out["badge"]
            assert "kết nối lại" not in out["connText"].lower()
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_checks_6_7_8_9_chat_reasoning_planning_learning_memory_preserved(tmp_path: Path, monkeypatch) -> None:
    """Checks 6, 7, 8 & 9:
    6. Chat still reads & accurately answers device states.
    7. ReasoningEngine still works.
    8. PlanningEngine still works.
    9. LearningEngine & MemoryEngine still work.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()
    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "climate.ac_nguyen": {
            "entity_id": "climate.ac_nguyen",
            "state": "cool",
            "last_changed": (now_utc - datetime.timedelta(minutes=45)).isoformat(),
            "attributes": {"friendly_name": "Điều hòa phòng Nguyễn", "temperature": 25.0, "current_temperature": 25.5},
        },
        "climate.ac_bome": {
            "entity_id": "climate.ac_bome",
            "state": "cool",
            "last_changed": (now_utc - datetime.timedelta(minutes=60)).isoformat(),
            "attributes": {"friendly_name": "Điều hòa phòng Bố Mẹ", "temperature": 24.0, "current_temperature": 30.0},
        },
        "binary_sensor.cua_so_bome": {"entity_id": "binary_sensor.cua_so_bome", "state": "on", "attributes": {"device_class": "window", "friendly_name": "Cửa sổ Bố Mẹ"}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "500", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "4.2", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "36", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "3.7", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
    }
    sup, ha, mem, _, _ = _build_env(tmp_path, monkeypatch, states)
    await mem.initialize()
    try:
        # Check 6: Chat receives exact device states & answers accurately
        captured_ctx: dict[str, Any] = {}

        async def _capture_chat(msg: str, hctx: dict[str, Any], history=None):
            captured_ctx.update(hctx)
            climates_on = (hctx.get("home_state") or {}).get("exact_counts", {}).get("climates_on", 0)
            return {
                "reply": f"Dạ hiện đang bật {climates_on} điều hòa và Đèn phòng khách đang bật ạ.",
                "actions": [],
                "verify_camera": None,
                "provider_used": "test",
                "model_used": "test-model",
                "used_fallback": False,
                "latency_ms": 5,
                "error": None,
            }

        monkeypatch.setattr(sup.ai_brain, "chat_butler", _capture_chat)
        chat_res = await sup.chat_with_butler("Hiện có bao nhiêu điều hòa đang bật?")
        assert "2 điều hòa" in chat_res["reply"]
        assert "device_health" not in (captured_ctx.get("home_state") or {})
        assert (captured_ctx.get("home_state") or {}).get("exact_counts", {}).get("lights_on") == 1

        # Check 7: ReasoningEngine diagnoses ineffective AC + open window and rapid battery drain
        async def _offline_llm(*_a, **_kw):
            raise RuntimeError("deterministic check")

        monkeypatch.setattr(sup.ai_brain, "_call_provider", _offline_llm)
        rr_ac = await sup.reasoning_engine.analyze("Điều hòa phòng Bố Mẹ chạy lâu mà không mát")
        assert "cửa" in rr_ac.root_cause.lower()
        rr_en = await sup.reasoning_engine.analyze("Tại sao pin đang giảm nhanh?", domain_hint="energy")
        assert len(rr_en.evidence) >= 2

        # Check 8: PlanningEngine builds multi-step energy plan, queues approval, executes & rolls back
        plan = await sup.planning_engine.build_and_run_energy_optimization_plan()
        assert plan["status"] == "pending_approval"
        assert plan["approval_id"] is not None
        appr = await sup.approval_queue.approve(plan["approval_id"], mode=sup.current_mode)
        assert appr["ok"] is True
        assert states["climate.ac_nguyen"]["attributes"]["temperature"] == 26.0
        rb = await sup.planning_engine.rollback_plan(plan["plan_id"])
        assert rb["rolled_back_count"] >= 1
        assert states["climate.ac_nguyen"]["attributes"]["temperature"] == 25.0

        # Check 9: MemoryEngine & LearningEngine persist semantic preferences and distill multi-day habits
        await mem.upsert_semantic("pref_ac_sleep", "user_preference", "climate.ac_nguyen", "Thích đặt điều hòa ngủ 27°C")
        found = await mem.search_memories("điều hòa ngủ 27", layers=["semantic"], limit=5)
        assert any("27°C" in str(item.get("content") or item.get("summary") or "") for item in found)

        now_ts = time.time()
        await mem.log_user_override("climate.ac_nguyen", "25.0°C", "27.0°C", "tối 1", ts=now_ts - 2 * 86400)
        await mem.log_user_override("climate.ac_nguyen", "25.0°C", "27.0°C", "tối 2", ts=now_ts - 86400)
        await mem.log_user_override("climate.ac_nguyen", "25.0°C", "27.0°C", "tối 3", ts=now_ts - 60)
        habits = await sup.learning_engine.distill_multi_day_habits(now_ts=now_ts)
        assert len(habits) == 1 and habits[0]["preferred_state"] == "27.0°C"
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_checks_10_11_12_13_security_electrical_automation_and_action_gateway(tmp_path: Path, monkeypatch) -> None:
    """Checks 10, 11, 12 & 13:
    10. Frigate security events & AI Vision still alert Zalo with photo + deterrent light.
    11. Inverter fault & real electrical danger alerts still fire via ProactiveEngine & ButlerUtilities.
    12. Household Automation (fridge door, smart curtain) still works normally.
    13. ActionGateway executes, verifies, and notifies Zalo on action execution results.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    fresh_iso = (now_utc - datetime.timedelta(minutes=1)).isoformat()
    states = {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "attributes": {}},
        "light.pk": {"entity_id": "light.pk", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "light.den_cong": {"entity_id": "light.den_cong", "state": "off", "attributes": {"friendly_name": "Đèn cổng"}},
        "cover.rem_pk": {"entity_id": "cover.rem_pk", "state": "closed", "attributes": {"friendly_name": "Rèm phòng khách"}},
        "binary_sensor.tu_lanh_door": {"entity_id": "binary_sensor.tu_lanh_door", "state": "on", "attributes": {"device_class": "door"}},
        "lock.main_door": {"entity_id": "lock.main_door", "state": "locked", "attributes": {}},
        "sensor.inverter_fault_code": {"entity_id": "sensor.inverter_fault_code", "state": "F56_DC_BUS_OVER_VOLTAGE", "attributes": {"friendly_name": "Mã lỗi Inverter"}},
        "sensor.inverter_pv_total_power": {"entity_id": "sensor.inverter_pv_total_power", "state": "300", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        "sensor.inverter_load_power": {"entity_id": "sensor.inverter_load_power", "state": "6.5", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
        "sensor.inverter_battery": {"entity_id": "sensor.inverter_battery", "state": "28", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        "sensor.inverter_battery_power": {"entity_id": "sensor.inverter_battery_power", "state": "6.2", "last_updated": fresh_iso, "attributes": {"unit_of_measurement": "kW", "device_class": "power"}},
    }
    sup, ha, mem, zalo_msgs, zalo_photos = _build_env(tmp_path, monkeypatch, states)
    await mem.initialize()
    try:
        # Check 10: Frigate Security Event + AI Vision sends photo alert + turns on deterrent light
        orig_snap = sup.context_engine.build_snapshot
        monkeypatch.setattr(sup.context_engine, "build_snapshot", lambda: {**orig_snap(), "local_hour": 23, "local_time": "23:15 27/12/2026"})

        async def _fake_vision(**_kw: Any) -> VisionVerificationResult:
            return VisionVerificationResult(
                camera_key="truoc_cong",
                verified=True,
                has_real_person=True,
                suspicious=True,
                confidence=0.96,
                activity="Có người lạ đứng trước cổng",
                reason="Phát hiện xâm nhập ban đêm",
            )

        monkeypatch.setattr(sup.ai_brain, "verify_camera_images", _fake_vision)
        sec_res = await sup.verify_camera_security("truoc_cong", trigger_alert=True)
        assert sec_res["should_alert"] is True
        assert len(zalo_photos) >= 1 and "Trước cổng" in zalo_photos[0].get("caption", "")
        assert states["light.den_cong"]["state"] == "on"
        monkeypatch.setattr(sup.context_engine, "build_snapshot", orig_snap)

        # Check 11: Real inverter fault & electrical danger (rapid drain + high load) still alert Zalo!
        zalo_msgs.clear()
        scan = await sup.proactive_engine.scan_and_act()
        topics = {i["topic_key"] for i in scan["incidents"]}
        assert "proactive_inverter_fault" in topics
        assert "proactive_battery_rapid_drain" in topics
        assert "proactive_high_load" in topics
        assert any("F56_DC_BUS_OVER_VOLTAGE" in m.get("message", "") for m in zalo_msgs)

        # Check 12: Household Automation (fridge open > 2 min + morning smart curtain) works normally!
        zalo_msgs.clear()
        await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 27, 8, 0), now_ts=1000.0)
        tick_res = await sup.utilities.tick(now_dt=datetime.datetime(2026, 12, 27, 8, 3), now_ts=1180.0)
        assert tick_res.get("fridge_door_alert") is True
        assert any("tủ lạnh" in m.get("message", "").lower() for m in zalo_msgs)
        assert states["cover.rem_pk"]["state"] == "open"

        # Check 13: SingleAutonomyGate -> ActionGateway executes action & sends Zalo result notification
        zalo_msgs.clear()
        gate_out = await sup.autonomy_gate.dispatch(
            [
                ProposedAction(
                    domain="light",
                    service="turn_off",
                    entity_id="light.pk",
                    reason="Kiểm thử thông báo kết quả ActionGateway",
                    manager="api_gateway",
                )
            ],
            server_origin="user_direct_ui",
            summary="Kiểm thử thông báo kết quả ActionGateway",
            mode="AUTO",
        )
        exec_res = gate_out["exec_results"]
        assert len(exec_res) == 1 and exec_res[0].executed is True and exec_res[0].verified is True
        assert states["light.pk"]["state"] == "off"
        assert any("Đèn phòng khách" in m.get("message", "") for m in zalo_msgs)
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
