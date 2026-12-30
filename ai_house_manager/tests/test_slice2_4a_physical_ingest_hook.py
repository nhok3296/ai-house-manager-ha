"""Slice 2.4A regression suite: Supervisor._on_state_changed -> BehavioralIngestEngine bounded hook."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.sqlite_conn import open_governed_sqlite_connection
from house_manager.engines.supervisor import Supervisor
from tests.test_v301_hardening import _DummyWS, _build_mock_ha

ADDON_ROOT = Path(__file__).resolve().parent.parent


def _mk_state(
    entity_id: str,
    state: str,
    *,
    attrs: dict[str, Any] | None = None,
    user_id: str | None = None,
    parent_id: str | None = None,
    ctx_id: str = "ctx_1",
    last_updated: str = "2026-07-10T15:00:00+00:00",
    physical_confirmed: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "entity_id": entity_id,
        "state": state,
        "attributes": attrs or {},
        "last_updated": last_updated,
        "context": {"id": ctx_id, "parent_id": parent_id, "user_id": user_id},
    }
    if physical_confirmed:
        out["_provenance_hint"] = {"channel": "lovelace_ui" if user_id else "physical", "physical_confirmed": True}
    return out


async def _make_supervisor(tmp_path: Path, monkeypatch) -> tuple[Supervisor, MemoryEngine, Any]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    cfg.settings["provenance"] = {
        "addon_user_id": "addon_bot",
        "human_user_ids": ["owner_ha_1"],
        "owner_ha_user_ids": ["owner_ha_1"],
        "integration_user_ids": ["automation_svc"],
    }
    ha, _ = _build_mock_ha({})
    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(db_path=str(tmp_path / "s24a.db"))
    await mem.initialize()
    assert mem._conn is not None
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]
    return sup, mem, ha


@pytest.mark.asyncio
async def test_24a_ingests_all_5_domains_and_keeps_log_user_override(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # Seed initial states in ContextEngine
        await sup.context_engine.update_state(
            "climate.ac_master", _mk_state("climate.ac_master", "cool", attrs={"temperature": 26})
        )
        await sup.context_engine.update_state(
            "fan.pk", _mk_state("fan.pk", "on", attrs={"percentage": 40})
        )
        await sup.context_engine.update_state("light.pk", _mk_state("light.pk", "off"))
        await sup.context_engine.update_state("switch.pump", _mk_state("switch.pump", "off"))
        await sup.context_engine.update_state("cover.curtain", _mk_state("cover.curtain", "closed"))

        # Trigger manual-confirmed events across all 5 domains
        events = [
            _mk_state(
                "climate.ac_master",
                "cool",
                attrs={"temperature": 27},
                user_id="owner_ha_1",
                ctx_id="c_clim",
                last_updated="2026-07-10T15:01:00+00:00",
                physical_confirmed=True,
            ),
            _mk_state(
                "fan.pk",
                "on",
                attrs={"percentage": 75},
                user_id="owner_ha_1",
                ctx_id="c_fan",
                last_updated="2026-07-10T15:02:00+00:00",
                physical_confirmed=True,
            ),
            _mk_state(
                "light.pk",
                "on",
                user_id="owner_ha_1",
                ctx_id="c_light",
                last_updated="2026-07-10T15:03:00+00:00",
                physical_confirmed=True,
            ),
            _mk_state(
                "switch.pump",
                "on",
                user_id="owner_ha_1",
                ctx_id="c_switch",
                last_updated="2026-07-10T15:04:00+00:00",
                physical_confirmed=True,
            ),
            _mk_state(
                "cover.curtain",
                "open",
                user_id="owner_ha_1",
                ctx_id="c_cover",
                last_updated="2026-07-10T15:05:00+00:00",
                physical_confirmed=True,
            ),
        ]
        for st in events:
            await sup._on_state_changed(st["entity_id"], st)

        # Replay climate event -> duplicate ignored
        await sup._on_state_changed("climate.ac_master", events[0])

        await sup.flush_behavioral_ingest_queue()

        async with mem._conn.execute(
            "SELECT domain, provenance_source FROM behavioral_daily_observations ORDER BY domain ASC"
        ) as cur:
            rows = [(r[0], r[1]) for r in await cur.fetchall()]
        assert rows == [
            ("climate", "user_manual_confirmed"),
            ("cover", "user_manual_confirmed"),
            ("fan", "user_manual_confirmed"),
            ("light", "user_manual_confirmed"),
            ("switch", "user_manual_confirmed"),
        ]

        # Duplicate climate event did NOT create duplicate transition
        async with mem._conn.execute(
            "SELECT COUNT(*) FROM behavioral_session_transitions WHERE entity_id = 'climate.ac_master'"
        ) as cur:
            assert int((await cur.fetchone())[0]) == 1

        # log_user_override() still recorded climate & fan overrides
        overrides = await mem.get_recent_overrides(limit=10)
        assert {o["entity_id"] for o in overrides} >= {"climate.ac_master", "fan.pk"}
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24a_rejects_automation_ai_inflight_and_unverified_user_id(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        await sup.context_engine.update_state("light.pk", _mk_state("light.pk", "off"))
        await sup.context_engine.update_state("switch.s1", _mk_state("switch.s1", "off"))
        await sup.context_engine.update_state("cover.c1", _mk_state("cover.c1", "closed"))

        # 1. Automation / integration user_id -> rejected
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "on", user_id="automation_svc", ctx_id="auto_1"),
        )
        # 2. Parent context id (script/automation) -> rejected
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "off", user_id="owner_ha_1", parent_id="parent_auto", ctx_id="auto_2"),
        )
        # 3. Unverified non-owner user_id (user_id != None alone is insufficient!) -> rejected
        await sup._on_state_changed(
            "switch.s1",
            _mk_state("switch.s1", "on", user_id="unknown_guest", ctx_id="guest_1"),
        )
        # 4. AI action in-flight -> rejected
        sup.action_gateway._recent_ai_targets["cover.c1"] = {"in_flight": True, "ts": time.time()}
        await sup._on_state_changed(
            "cover.c1",
            _mk_state("cover.c1", "open", user_id="owner_ha_1", ctx_id="ai_1", physical_confirmed=True),
        )
        sup.action_gateway.clear_ai_target("cover.c1")

        await sup.flush_behavioral_ingest_queue()
        async with mem._conn.execute("SELECT COUNT(*) FROM behavioral_daily_observations") as cur:
            assert int((await cur.fetchone())[0]) == 0
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24a_sqlite_busy_and_queue_full_do_not_crash_ws_handler(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    db_path = tmp_path / "s24a.db"
    c2 = await open_governed_sqlite_connection(db_path, busy_timeout_ms=50)
    try:
        # 1. Queue full policy: drops cleanly, increments _behavioral_ingest_dropped, never raises
        sup._behavioral_ingest_queue = asyncio.Queue(maxsize=1)
        await sup.context_engine.update_state("light.pk", _mk_state("light.pk", "off"))
        sup._behavioral_ingest_queue.put_nowait(object())  # pre-fill queue to maxsize=1
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "on", user_id="owner_ha_1", ctx_id="qfull_1", physical_confirmed=True),
        )
        assert sup._behavioral_ingest_dropped == 1
        # Drain dummy item before restoring real queue
        sup._behavioral_ingest_queue.get_nowait()
        sup._behavioral_ingest_queue.task_done()

        # 2. SQLITE_BUSY on DB does not crash WS handler or worker
        await c2.execute("BEGIN IMMEDIATE")
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "off", user_id="owner_ha_1", ctx_id="busy_1", physical_confirmed=True),
        )
        await sup.flush_behavioral_ingest_queue()
        await c2.execute("ROLLBACK")
    finally:
        await c2.close()
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24a_template_fan_sync_from_physical_switch_is_ingested(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        await sup.context_engine.update_state("switch.ct_phongngunguyen_left", _mk_state("switch.ct_phongngunguyen_left", "off"))
        await sup.context_engine.update_state("input_boolean.phongnguyen_fan_power", _mk_state("input_boolean.phongnguyen_fan_power", "off"))
        await sup.context_engine.update_state("fan.phongnguyen_fan", _mk_state("fan.phongnguyen_fan", "off", attrs={"percentage": 0}))

        # 1. Physical wall switch pressed (parent_id=None, ctx_id=sw_ctx_1) -> triggers automation chain
        await sup._on_state_changed(
            "switch.ct_phongngunguyen_left",
            _mk_state(
                "switch.ct_phongngunguyen_left",
                "on",
                user_id=None,
                parent_id=None,
                ctx_id="sw_ctx_1",
                last_updated="2026-07-10T15:01:00+00:00",
                physical_confirmed=True,
            ),
        )
        # 2. Intermediate input_boolean synced by HA automation (parent_id=sw_ctx_1 -> ctx_id=ib_ctx_2)
        await sup._on_state_changed(
            "input_boolean.phongnguyen_fan_power",
            _mk_state(
                "input_boolean.phongnguyen_fan_power",
                "on",
                user_id=None,
                parent_id="sw_ctx_1",
                ctx_id="ib_ctx_2",
                last_updated="2026-07-10T15:01:01+00:00",
            ),
        )
        # 3. Template fan updates (parent_id=ib_ctx_2 -> ctx_id=fan_ctx_3) -> MUST be ingested as physical!
        await sup._on_state_changed(
            "fan.phongnguyen_fan",
            _mk_state(
                "fan.phongnguyen_fan",
                "on",
                attrs={"percentage": 33},
                user_id=None,
                parent_id="ib_ctx_2",
                ctx_id="fan_ctx_3",
                last_updated="2026-07-10T15:01:02+00:00",
            ),
        )
        # 4. Standalone scheduled automation fan change without manual root -> MUST be rejected!
        await sup._on_state_changed(
            "fan.phongnguyen_fan",
            _mk_state(
                "fan.phongnguyen_fan",
                "on",
                attrs={"percentage": 66},
                user_id=None,
                parent_id="sched_auto_99",
                ctx_id="fan_ctx_4",
                last_updated="2026-07-10T15:02:00+00:00",
            ),
        )
        await sup.flush_behavioral_ingest_queue()

        async with mem._conn.execute(
            "SELECT entity_id, session_final_state, provenance_source FROM behavioral_daily_observations"
        ) as cur:
            rows = await cur.fetchall()
        entities_states = [(r[0], r[1], r[2]) for r in rows]
        assert ("fan.phongnguyen_fan", "33%", "user_manual_confirmed") in entities_states
        assert ("fan.phongnguyen_fan", "66%", "user_manual_confirmed") not in entities_states
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
