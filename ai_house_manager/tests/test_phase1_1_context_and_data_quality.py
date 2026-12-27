"""Phase 1.1 verification suite — Context Foundation & Action-Demand DataQuality.

Proves all V3.1.2 Phase 1.1 requirements:
1. Strict 3-tier epistemic separation (`observed_facts` immutable, `inferred_context` TTL/decay, `predictions`).
2. Observed Fact Wins + allowlisted API assertion validation (`source='user_api'`).
3. All 6 Contextual Intelligence real-world scenarios.
4. Uncertainty-first `sleeping` heuristic (unknown on insufficient evidence, TV playing at 23:15 != sleeping,
   midnight bathroom/kitchen lights != wake-up on explicit sleep, sustained morning wake clears sleep).
5. Action-Demand `DataQualityEvaluator` isolation (missing energy/weather/unrelated unknown sensor NEVER
   blocks unrelated light/climate/security actions; zero polling, zero `device_health`, zero monitoring alerts).
6. Read-only `ToolRegistry.get_situational_context` integration.
"""

from __future__ import annotations

import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

ADDON_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ADDON_ROOT / "src"))
sys.path.insert(0, str(ADDON_ROOT))

from house_manager.config import AppConfig, load_yaml
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.context_model import (
    ALLOWED_USER_API_ASSERTION_KINDS,
    SituationalContextModel,
    unfreeze_for_json,
)
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine, ProposedAction
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient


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
            "name": "Nhà Phase 1.1",
            "climate_region": "tropical_central",
            "members": {
                "person.nguyen": "Nguyễn",
                "person.thuan": "Mẹ Thuận",
            },
            "friendly_names": {
                "light.pk": "Đèn phòng khách",
                "light.bep": "Đèn bếp",
                "light.wc": "Đèn nhà vệ sinh",
                "light.san_cong": "Đèn cổng",
                "fan.pk": "Quạt phòng khách",
                "climate.ac_pk": "Điều hòa phòng khách",
                "climate.ac_nguyen": "Điều hòa phòng Nguyễn",
                "cover.rem_pk": "Rèm phòng khách",
                "media_player.tv_phong_khach": "TV phòng khách",
                "binary_sensor.cd_pk": "Cảm biến hiện diện phòng khách",
                "binary_sensor.cb_mua_rainwater": "Cảm biến mưa",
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
                    "offgrid_shed": "input_boolean.offgrid_shed",
                },
            },
            "doors": {
                "exterior_security_lights": ["light.san_cong"],
            },
            "weather_and_rain": {
                "weather_entity": "weather.home",
                "rain_sensor": "binary_sensor.cb_mua_rainwater",
            },
        },
        "rooms": {
            "phong_khach": {
                "name": "Phòng khách",
                "members": [],
                "presence_sensors": ["binary_sensor.cd_pk"],
                "lights": ["light.pk"],
                "fans": ["fan.pk"],
                "climates": ["climate.ac_pk"],
                "covers": ["cover.rem_pk"],
                "media_players": ["media_player.tv_phong_khach"],
            },
            "phong_ngu_nguyen": {
                "name": "Phòng ngủ Nguyễn",
                "members": ["person.nguyen"],
                "climates": ["climate.ac_nguyen"],
            },
            "bep": {
                "name": "Bếp",
                "lights": ["light.bep", "light.wc"],
            },
        },
    }


def _make_states(now_utc: datetime.datetime) -> dict[str, dict[str, Any]]:
    fresh_iso = (now_utc - datetime.timedelta(minutes=2)).isoformat()
    ac_iso = (now_utc - datetime.timedelta(minutes=40)).isoformat()
    return {
        "person.nguyen": {"entity_id": "person.nguyen", "state": "home", "last_updated": fresh_iso, "attributes": {}},
        "person.thuan": {"entity_id": "person.thuan", "state": "home", "last_updated": fresh_iso, "attributes": {}},
        "binary_sensor.cd_pk": {
            "entity_id": "binary_sensor.cd_pk",
            "state": "off",
            "attributes": {"device_class": "presence"},
        },
        "binary_sensor.cb_mua_rainwater": {
            "entity_id": "binary_sensor.cb_mua_rainwater",
            "state": "off",
            "attributes": {"device_class": "moisture"},
        },
        "weather.home": {"entity_id": "weather.home", "state": "sunny", "attributes": {"temperature": 30.0}},
        "light.pk": {"entity_id": "light.pk", "state": "off", "attributes": {"friendly_name": "Đèn phòng khách"}},
        "light.bep": {"entity_id": "light.bep", "state": "off", "attributes": {"friendly_name": "Đèn bếp"}},
        "light.wc": {"entity_id": "light.wc", "state": "off", "attributes": {"friendly_name": "Đèn WC"}},
        "light.san_cong": {"entity_id": "light.san_cong", "state": "on", "attributes": {"friendly_name": "Đèn cổng"}},
        "fan.pk": {"entity_id": "fan.pk", "state": "off", "attributes": {"percentage": 0}},
        "cover.rem_pk": {"entity_id": "cover.rem_pk", "state": "closed", "attributes": {}},
        "media_player.tv_phong_khach": {"entity_id": "media_player.tv_phong_khach", "state": "off", "attributes": {}},
        "climate.ac_pk": {
            "entity_id": "climate.ac_pk",
            "state": "cool",
            "last_changed": ac_iso,
            "attributes": {"temperature": 26.0, "current_temperature": 26.5},
        },
        "climate.ac_nguyen": {
            "entity_id": "climate.ac_nguyen",
            "state": "cool",
            "last_changed": ac_iso,
            "attributes": {"temperature": 26.0, "current_temperature": 26.2},
        },
        "sensor.inverter_pv_total_power": {
            "entity_id": "sensor.inverter_pv_total_power",
            "state": "2200",
            "last_updated": fresh_iso,
            "attributes": {"unit_of_measurement": "W", "device_class": "power"},
        },
        "sensor.inverter_load_power": {
            "entity_id": "sensor.inverter_load_power",
            "state": "1.8",
            "last_updated": fresh_iso,
            "attributes": {"unit_of_measurement": "kW", "device_class": "power"},
        },
        "sensor.inverter_battery": {
            "entity_id": "sensor.inverter_battery",
            "state": "72",
            "last_updated": fresh_iso,
            "attributes": {"unit_of_measurement": "%", "device_class": "battery"},
        },
        "sensor.inverter_battery_power": {
            "entity_id": "sensor.inverter_battery_power",
            "state": "-0.4",
            "last_updated": fresh_iso,
            "attributes": {"unit_of_measurement": "kW", "device_class": "power"},
        },
        "input_boolean.offgrid_shed": {"entity_id": "input_boolean.offgrid_shed", "state": "off", "attributes": {}},
    }


async def _build_sup(
    tmp_path: Path,
    monkeypatch,
    states: dict[str, dict[str, Any]],
    *,
    sync_ts: float | None = None,
) -> tuple[Supervisor, HARestClient, MemoryEngine, list[dict[str, Any]]]:
    cfg_dir = tmp_path / f"cfg_p11_{time.monotonic_ns()}"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    cfg = AppConfig(base_dir=tmp_path)
    cfg.house_profile = _make_profile()

    zalo_log: list[dict[str, Any]] = []

    async def _ha_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/services/zalo_bot/send_message":
            zalo_log.append(json.loads(request.content.decode("utf-8") or "{}"))
        return httpx.Response(200, json=[])

    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_ha_handler))

    policies = load_yaml(ADDON_ROOT / "config" / "policies.yaml")
    pe = PolicyEngine(policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    ctx.load_all_states(list(states.values()))
    if sync_ts is not None:
        ctx._last_full_sync = sync_ts
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.1, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / f"p11_{time.monotonic_ns()}.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=True, dedup_sec=0)
    notifier.attach_context(ctx)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    return sup, ha, mem, zalo_log


def _reload_states_at(sup: Supervisor, states: dict[str, dict[str, Any]], at_ts: float) -> None:
    sup.context_engine.load_all_states(list(states.values()))
    sup.context_engine._last_full_sync = at_ts


@pytest.mark.asyncio
async def test_epistemic_separation_immutability_ttl_decay_and_observed_fact_wins(tmp_path: Path, monkeypatch) -> None:
    """Proves observed_facts is frozen/immutable, TTL decays & expires, API assertions are allowlisted, and Observed Fact Wins."""
    now_dt = datetime.datetime(2026, 12, 28, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    now_ts = now_dt.timestamp()
    states = _make_states(now_utc)
    sup, ha, mem, _ = await _build_sup(tmp_path, monkeypatch, states, sync_ts=now_ts)

    try:
        cm: SituationalContextModel = sup.context_model

        # 1. Inference can NEVER impersonate observed_fact
        a = cm.set_assertion(
            "guest_present:phong_khach",
            kind="guest_present",
            value=True,
            fact_type="observed_fact",  # must be coerced away from observed_fact!
            confidence=0.9,
            source="explicit_user_chat",
            ttl_sec=1000.0,
            room_id="phong_khach",
            evidence=["chat:có khách"],
            now_ts=now_ts,
        )
        assert a.fact_type == "inferred_context"

        # 2. Confidence holds at 100% until 75% elapsed, decays in last 25%, drops to 0 at expiry
        assert a.effective_confidence(now_ts + 700.0) == 0.9
        decayed = a.effective_confidence(now_ts + 900.0)
        assert 0.5 < decayed < 0.9
        assert a.effective_confidence(now_ts + 1001.0) == 0.0

        # 3. observed_facts is deeply frozen (immutable) — inferences CANNOT mutate observed_facts!
        sit = cm.build_context(now_dt=now_dt, now_ts=now_ts)
        with pytest.raises(TypeError):
            sit["observed_facts"]["presence"] = "tampered"  # type: ignore[index]
        with pytest.raises(TypeError):
            sit["observed_facts"]["exact_counts"]["lights_on"] = 999  # type: ignore[index]
        assert sit["inferred_context"]["fact_type"] == "inferred_context"
        assert sit["predictions"]["fact_type"] == "prediction"
        assert sit["predictions"]["energy_reserve"]["fact_type"] == "prediction"
        # JSON serialization helper cleanly unfreezes
        json.dumps(unfreeze_for_json({k: v for k, v in sit.items() if not str(k).startswith("_")}), ensure_ascii=False)

        # 4. Expiry prunes expired assertion automatically
        sup.context_engine._last_full_sync = now_ts + 1005.0
        sit_exp = cm.build_context(now_dt=now_dt + datetime.timedelta(seconds=1005), now_ts=now_ts + 1005.0)
        assert sit_exp["inferred_context"]["guest_present"] is False
        assert sit_exp["inferred_context"]["expired_assertions_pruned"] >= 1

        # 5. API assertion allowlist + server-stamped source='user_api'
        assert ALLOWED_USER_API_ASSERTION_KINDS == frozenset({"guest_present", "drying_laundry", "sleeping", "quiet_mode"})
        with pytest.raises(ValueError):
            cm.set_user_api_assertion("bad:1", kind="room_recently_occupied", ttl_sec=300)
        with pytest.raises(ValueError):
            cm.set_user_api_assertion("bad:2", kind="guest_present", ttl_sec=10)
        api_a = cm.set_user_api_assertion("guest_present:house", kind="guest_present", ttl_sec=3600, now_ts=now_ts)
        assert api_a.source == "user_api" and api_a.fact_type == "inferred_context"

        # 6. Observed Fact Wins: room presence sensor turning ON clears room_recently_occupied
        cm.observe_state_change(
            "binary_sensor.cd_pk",
            {"state": "on", "attributes": {"device_class": "presence"}},
            {"state": "off", "attributes": {"device_class": "presence"}},
            now_ts=now_ts,
        )
        assert len(cm.get_active_assertions(kind="room_recently_occupied", now_ts=now_ts + 5)) == 1
        states["binary_sensor.cd_pk"]["state"] = "on"
        _reload_states_at(sup, states, now_ts + 10)
        sit_wins = cm.build_context(now_dt=now_dt, now_ts=now_ts + 10)
        assert sit_wins["inferred_context"]["room_situations"]["phong_khach"]["recently_occupied"] is False
        assert len(cm.get_active_assertions(kind="room_recently_occupied", now_ts=now_ts + 10)) == 0
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_all_6_contextual_scenarios_and_context_guards(tmp_path: Path, monkeypatch) -> None:
    """Proves all 6 contextual intelligence scenarios + contextual action guards."""
    now_dt = datetime.datetime(2026, 12, 28, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    now_ts = now_dt.timestamp()
    states = _make_states(now_utc)
    sup, ha, mem, _ = await _build_sup(tmp_path, monkeypatch, states, sync_ts=now_ts)

    try:
        cm = sup.context_model

        # 1. Guest present protects living-room AC from autonomous shutoff, while allowing explicit user command
        cm.capture_chat_context_assertions("Nhà đang có khách ở phòng khách", now_ts=now_ts)
        sit_g = cm.build_context(now_dt=now_dt, now_ts=now_ts)
        assert sit_g["inferred_context"]["room_situations"]["phong_khach"]["guest_protected"] is True
        assert sit_g["inferred_context"]["room_situations"]["phong_khach"]["safe_to_auto_turn_off"] is False
        act_off_pk = ProposedAction(domain="climate", service="turn_off", entity_id="climate.ac_pk", manager="home_manager")
        assert cm.evaluate_action_context(act_off_pk, sit_g, server_origin="ai_proactive").allowed is False
        assert cm.evaluate_action_context(act_off_pk, sit_g, server_origin="user_direct_ui").allowed is True
        cm.capture_chat_context_assertions("Khách về rồi", now_ts=now_ts + 10)

        # 2. Nap quiet hours (12:30)
        nap_dt = datetime.datetime(2026, 12, 28, 12, 30, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        sup.context_engine._last_full_sync = nap_dt.timestamp()
        sit_nap = cm.build_context(now_dt=nap_dt, now_ts=nap_dt.timestamp())
        assert sit_nap["inferred_context"]["household_mode"] == "nap_quiet"
        assert sit_nap["inferred_context"]["quiet_hours_active"] is True
        assert sit_nap["inferred_context"]["quiet_reason"] == "nap_quiet"

        # 3. Rain + drying laundry assertion
        cm.capture_chat_context_assertions("Đang phơi đồ ngoài ban công", now_ts=now_ts + 20)
        states["binary_sensor.cb_mua_rainwater"]["state"] = "on"
        states["weather.home"]["state"] = "rainy"
        _reload_states_at(sup, states, now_ts + 30)
        sit_rain = cm.build_context(now_dt=now_dt, now_ts=now_ts + 30)
        assert sit_rain["inferred_context"]["weather_context"]["laundry_rain_risk"] is True
        assert sit_rain["predictions"]["laundry_rain_reminder"]["value"] is True
        cm.capture_chat_context_assertions("Đã cất đồ rồi", now_ts=now_ts + 40)
        assert cm.build_context(now_dt=now_dt, now_ts=now_ts + 45)["inferred_context"]["weather_context"]["laundry_rain_risk"] is False

        # 4. Transient room absence -> likely returning blocks autonomous turn_off
        cm.observe_state_change(
            "binary_sensor.cd_pk",
            {"state": "on", "attributes": {"device_class": "presence"}},
            {"state": "off", "attributes": {"device_class": "presence"}},
            now_ts=now_ts + 50,
        )
        sit_ret = cm.build_context(now_dt=now_dt, now_ts=now_ts + 70)
        assert sit_ret["inferred_context"]["room_situations"]["phong_khach"]["likely_returning"] is True
        v_ret = cm.evaluate_action_context(act_off_pk, sit_ret, server_origin="ai_proactive")
        assert v_ret.allowed is False and "room_recently_occupied_likely_returning" in v_ret.block_reasons

        # 5. Single member leaves != whole house empty
        states["person.nguyen"]["state"] = "not_home"
        await sup._on_state_changed("person.nguyen", states["person.nguyen"])
        sit_part = cm.build_context(now_dt=now_dt, now_ts=now_ts + 80)
        assert sit_part["inferred_context"]["partial_departure"] is True
        assert sit_part["inferred_context"]["house_fully_empty_confirmed"] is False

        # 6. OFF device != need to turn it ON autonomously (except security deterrent & explicit user)
        act_fan_on = ProposedAction(domain="fan", service="turn_on", entity_id="fan.pk", manager="home_manager")
        v_fan = cm.evaluate_action_context(act_fan_on, sit_part, server_origin="ai_proactive")
        assert v_fan.allowed is False and "off_device_does_not_imply_turn_on" in v_fan.block_reasons
        act_det = ProposedAction(domain="light", service="turn_on", entity_id="light.pk", manager="security_vision_deterrent")
        assert cm.evaluate_action_context(act_det, sit_part, server_origin="user_preset_rule").allowed is True
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_uncertainty_first_sleeping_heuristic_edge_cases(tmp_path: Path, monkeypatch) -> None:
    """Proves uncertainty-first sleeping rules:
    1. TV playing in dark at 23:15 != sleeping.
    2. Late night 23:15, 0 lights, 0 playing media, fresh presence -> inferred sleeping (conf=0.72).
    3. Missing/unknown/stale presence -> sleeping_state='unknown' (NEVER guesses sleeping=True).
    4. Explicit sleeping assertion NOT invalidated by 2 brief lights at 02:00 AM, cleared on sustained 06:30 morning wake.
    5. 22:30 with lights on -> evening_wind_down (awake).
    """
    night_dt = datetime.datetime(2026, 12, 28, 23, 15, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    night_utc = night_dt.astimezone(datetime.timezone.utc)
    night_ts = night_dt.timestamp()
    states = _make_states(night_utc)
    sup, ha, mem, _ = await _build_sup(tmp_path, monkeypatch, states, sync_ts=night_ts)

    try:
        cm = sup.context_model

        # 1. Watching TV in the dark at 23:15 -> AWAKE, not sleeping!
        states["media_player.tv_phong_khach"]["state"] = "playing"
        _reload_states_at(sup, states, night_ts)
        sit_tv = cm.build_context(now_dt=night_dt, now_ts=night_ts)
        assert sit_tv["inferred_context"]["sleeping_state"] == "awake"
        assert sit_tv["inferred_context"]["household_mode"] == "active_home"
        assert sit_tv["inferred_context"]["quiet_hours_active"] is False

        # 2. TV off, 0 indoor lights, no recent common activity, fresh presence -> inferred sleeping (0.72)
        states["media_player.tv_phong_khach"]["state"] = "off"
        _reload_states_at(sup, states, night_ts)
        sit_inf_sleep = cm.build_context(now_dt=night_dt, now_ts=night_ts)
        assert sit_inf_sleep["inferred_context"]["sleeping_state"] == "sleeping"
        assert sit_inf_sleep["inferred_context"]["sleeping_source"] == "inferred_heuristic"
        assert sit_inf_sleep["inferred_context"]["sleeping_confidence"] == 0.72
        assert sit_inf_sleep["inferred_context"]["quiet_hours_active"] is True

        # 3a. Unknown person states -> sleeping_state MUST be 'unknown', NEVER sleeping=True!
        states["person.nguyen"]["state"] = "unknown"
        states["person.thuan"]["state"] = "unknown"
        _reload_states_at(sup, states, night_ts)
        sit_unk = cm.build_context(now_dt=night_dt, now_ts=night_ts)
        assert sit_unk["inferred_context"]["sleeping_state"] == "unknown"
        assert sit_unk["inferred_context"]["household_mode"] == "uncertain"
        assert sit_unk["inferred_context"]["quiet_hours_active"] is False

        # 3b. Stale (>24h) uncorroborated person=home -> presence_confidence drops <0.6 -> 'unknown'!
        very_old_iso = (night_utc - datetime.timedelta(hours=30)).isoformat()
        states["person.nguyen"] = {"entity_id": "person.nguyen", "state": "home", "last_updated": very_old_iso, "attributes": {}}
        states["person.thuan"] = {"entity_id": "person.thuan", "state": "home", "last_updated": very_old_iso, "attributes": {}}
        states["light.san_cong"]["state"] = "off"
        _reload_states_at(sup, states, night_ts)
        sit_stale_p = cm.build_context(now_dt=night_dt, now_ts=night_ts)
        assert sit_stale_p["inferred_context"]["sleeping_state"] == "unknown"
        assert sit_stale_p["inferred_context"]["household_mode"] == "uncertain"

        # 3c. Stale snapshot (> 5 min without sync) -> sleeping_state MUST be 'unknown'!
        fresh_iso = (night_utc - datetime.timedelta(minutes=2)).isoformat()
        states["person.nguyen"] = {"entity_id": "person.nguyen", "state": "home", "last_updated": fresh_iso, "attributes": {}}
        states["person.thuan"] = {"entity_id": "person.thuan", "state": "home", "last_updated": fresh_iso, "attributes": {}}
        _reload_states_at(sup, states, night_ts - 600.0)
        sit_stale_snap = cm.build_context(now_dt=night_dt, now_ts=night_ts)
        assert sit_stale_snap["inferred_context"]["sleeping_state"] == "unknown"

        # 4. Explicit sleeping assertion survives midnight WC + kitchen lights at 02:00 AM!
        _reload_states_at(sup, states, night_ts)
        cm.capture_chat_context_assertions("Cả nhà đi ngủ đây", now_ts=night_ts)

        midnight_dt = night_dt + datetime.timedelta(hours=2, minutes=45)  # 02:00 AM
        states["light.wc"]["state"] = "on"
        states["light.bep"]["state"] = "on"
        _reload_states_at(sup, states, midnight_dt.timestamp())
        sit_mid = cm.build_context(now_dt=midnight_dt, now_ts=midnight_dt.timestamp())
        assert sit_mid["inferred_context"]["sleeping_state"] == "sleeping"
        assert sit_mid["inferred_context"]["sleeping_source"] == "explicit_user_chat"

        # Morning 06:30 with 2 lights + open curtain -> sustained wake clears explicit sleeping assertion!
        morning_dt = night_dt + datetime.timedelta(hours=7, minutes=15)  # 06:30 AM
        states["cover.rem_pk"]["state"] = "open"
        _reload_states_at(sup, states, morning_dt.timestamp())
        sit_morn = cm.build_context(now_dt=morning_dt, now_ts=morning_dt.timestamp())
        assert sit_morn["inferred_context"]["sleeping_state"] == "awake"
        assert sit_morn["inferred_context"]["household_mode"] == "active_home"

        # 5. 22:30 with lights on -> evening_wind_down (awake)
        eve_dt = datetime.datetime(2026, 12, 28, 22, 30, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        _reload_states_at(sup, states, eve_dt.timestamp())
        sit_eve = cm.build_context(now_dt=eve_dt, now_ts=eve_dt.timestamp())
        assert sit_eve["inferred_context"]["household_mode"] == "evening_wind_down"
        assert sit_eve["inferred_context"]["sleeping_state"] == "awake"
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()


@pytest.mark.asyncio
async def test_action_demand_data_quality_isolation_tool_and_zero_device_monitoring(tmp_path: Path, monkeypatch) -> None:
    """Proves Action-Demand DataQuality isolates faulty domains without blocking unrelated actions,
    ToolRegistry exposes get_situational_context, and zero device monitoring alerts/fields exist."""
    now_dt = datetime.datetime(2026, 12, 28, 14, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
    now_utc = now_dt.astimezone(datetime.timezone.utc)
    now_ts = now_dt.timestamp()
    states = _make_states(now_utc)
    # Break ALL energy sensors + weather + add unrelated unknown sensor!
    states["sensor.inverter_battery"]["state"] = "unavailable"
    states["sensor.inverter_battery_power"]["state"] = "unknown"
    states["sensor.inverter_pv_total_power"]["state"] = "unavailable"
    states["weather.home"]["state"] = "unavailable"
    states["sensor.unrelated_zigbee_temp"] = {"entity_id": "sensor.unrelated_zigbee_temp", "state": "unknown", "attributes": {}}
    # Remove current_temperature ONLY on climate.ac_pk (climate.ac_nguyen still has valid current_temperature!)
    states["climate.ac_pk"]["attributes"] = {"temperature": 26.0}

    sup, ha, mem, zalo_log = await _build_sup(tmp_path, monkeypatch, states, sync_ts=now_ts)

    try:
        cm = sup.context_model
        sit = cm.build_context(now_dt=now_dt, now_ts=now_ts)
        dq = sit["data_quality"]

        # Zero device_health anywhere & zero monitoring alerts sent!
        assert "device_health" not in sit
        assert "device_health" not in sit["observed_facts"]
        assert zalo_log == []

        # Energy & environment degraded, while presence & security remain usable!
        assert dq["domains"]["energy"]["usable_for_auto"] is False
        assert dq["domains"]["environment"]["usable_for_auto"] is False
        assert dq["domains"]["presence"]["usable_for_auto"] is True
        assert dq["domains"]["security"]["usable_for_auto"] is True

        # 1. Energy load-shedding IS restricted because energy domain is unusable
        v_energy = cm.evaluate_action_data_quality(
            ProposedAction(domain="climate", service="turn_off", entity_id="climate.ac_nguyen", manager="energy_manager"),
            sit,
            server_origin="ai_proactive",
            decision_type="energy_load_shed",
        )
        assert v_energy.allowed is False and "energy" in v_energy.required_domains

        # 2. Turning ON a light does NOT require energy, weather, or temperature -> ALLOWED!
        v_light = cm.evaluate_action_data_quality(
            ProposedAction(domain="light", service="turn_on", entity_id="light.pk", manager="api_gateway"),
            sit,
            server_origin="user_direct_ui",
        )
        assert v_light.allowed is True and v_light.required_domains == ("transport",)

        # 3. Comfort AC adjustment on climate.ac_nguyen (has current_temperature) -> ALLOWED despite missing energy/weather!
        v_ac_ok = cm.evaluate_action_data_quality(
            ProposedAction(domain="climate", service="set_temperature", entity_id="climate.ac_nguyen", data={"temperature": 27.0}, manager="home_manager"),
            sit,
            server_origin="ai_proactive",
        )
        assert v_ac_ok.allowed is True

        # 4. Comfort AC set_temperature on climate.ac_pk (missing current_temperature) -> restricted for THAT unit only!
        v_ac_missing_temp = cm.evaluate_action_data_quality(
            ProposedAction(domain="climate", service="set_temperature", entity_id="climate.ac_pk", data={"temperature": 27.0}, manager="home_manager"),
            sit,
            server_origin="ai_proactive",
        )
        assert v_ac_missing_temp.allowed is False

        # 5. Autonomous empty-room shutoff depends on presence (healthy), NOT energy/weather -> ALLOWED!
        v_empty = cm.evaluate_action_data_quality(
            ProposedAction(domain="light", service="turn_off", entity_id="light.pk", manager="home_manager"),
            sit,
            server_origin="ai_proactive",
            decision_type="lighting_or_fan_off",
        )
        assert v_empty.allowed is True and v_empty.required_domains == ("presence",)

        # 6. Environment-driven action blocked ONLY because environment domain is missing
        v_env = cm.evaluate_action_data_quality(
            ProposedAction(domain="climate", service="set_hvac_mode", entity_id="climate.ac_nguyen", data={"hvac_mode": "dry"}, manager="environment_manager"),
            sit,
            server_origin="ai_proactive",
        )
        assert v_env.allowed is False and "environment" in v_env.required_domains

        # 7. HA disconnected -> blocks transport cleanly
        sup._ha_sync_failed = True
        sup.ha_ws.connected = False
        sit_off = cm.build_context(now_dt=now_dt, now_ts=now_ts)
        v_off = cm.evaluate_action_data_quality(
            ProposedAction(domain="light", service="turn_on", entity_id="light.pk", manager="api_gateway"),
            sit_off,
            server_origin="user_direct_ui",
        )
        assert v_off.allowed is False and "ha_disconnected" in v_off.missing_data

        # 8. ToolRegistry read-only get_situational_context works and produces clean JSON without device_health
        sup._ha_sync_failed = False
        sup.ha_ws.connected = True
        tool_res = await sup.tool_registry.execute("get_situational_context", {})
        assert tool_res["ok"] is True
        assert tool_res["data"]["available"] is True
        serialized = json.dumps(tool_res["data"], ensure_ascii=False)
        assert "device_health" not in serialized
        assert zalo_log == []
    finally:
        await sup.stop()
        await mem.close()
        await ha.close()
