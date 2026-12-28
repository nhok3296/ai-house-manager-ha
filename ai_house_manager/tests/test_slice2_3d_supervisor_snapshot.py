"""Slice 2.3D regression suite: Supervisor snapshot & Manager Cycle memory_context integration."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain, AIPlan
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ
from house_manager.engines.supervisor import Supervisor
from tests.test_slice2_3a_memory_context_integration import _seed_all_tiers
from tests.test_v301_hardening import _DummyWS, _build_mock_ha

ADDON_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_23d_supervisor_snapshot_and_manager_cycle_receive_tiered_memory_context(
    tmp_path: Path, monkeypatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(
        "house_manager.engines.memory_context_adapter.derive_vn_context_dims",
        lambda: ("evening", "weekday"),
    )
    monkeypatch.setattr(
        "house_manager.engines.memory_context_adapter.normalize_season_hint",
        lambda _s: "summer_hot",
    )

    cfg = AppConfig(base_dir=tmp_path)
    ha, _ = _build_mock_ha({})
    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(db_path=str(tmp_path / "sup23d.db"))
    await mem.initialize()
    try:
        now_ts = datetime.datetime(2026, 7, 10, 22, 0, 0, tzinfo=VN_TZ).timestamp()
        await _seed_all_tiers(mem, now_ts, assertion_season=None)

        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]

        # Count rows before snapshot to prove 0 DB writes
        async def _row_counts() -> dict[str, int]:
            out: dict[str, int] = {}
            for tbl in (
                "owner_assertions",
                "semantic_memories",
                "behavioral_daily_observations",
                "behavioral_rollup_months",
                "habit_drift_events",
                "memory_conflicts",
            ):
                async with mem._conn.execute(f"SELECT COUNT(*) FROM {tbl}") as cur:
                    out[tbl] = int((await cur.fetchone())[0])
            return out

        before_counts = await _row_counts()
        snap = await sup.build_manager_snapshot("home_manager")
        after_counts = await _row_counts()
        assert before_counts == after_counts

        mctx = snap["memory_context"]
        assert set(mctx.keys()) >= {
            "active_owner_assertions",
            "verified_habits_and_lessons",
            "behavioral_clean_evidence",
            "legacy_memories",
            "open_conflicts",
        }
        assert "learned_preferences" in snap
        assert len(mctx["active_owner_assertions"]) == 1
        assert mctx["active_owner_assertions"][0]["value"] == "27.0"
        assert len(mctx["verified_habits_and_lessons"]) == 2
        assert len(mctx["behavioral_clean_evidence"]) == 1
        assert snap["memory_provenance"]["stale_memories"][0]["is_stale"] is True
        assert snap["memory_provenance"]["behavioral_clean_evidence"][0]["is_owner_preference"] is False
        assert snap["memory_provenance"]["legacy_memories"][0]["unverified_legacy"] is True
        assert len(mctx["open_conflicts"]) >= 1
        assert "22.5" not in str(mctx) and "21.0" not in str(mctx) and "Deactivated lesson" not in str(mctx)

        # run_manager_cycle('home_manager') passes memory_context & memory_provenance into home_manager.evaluate()
        captured_snap: dict[str, Any] = {}

        async def _fake_eval(brain: Any, s: dict[str, Any], events: list[Any]) -> AIPlan:
            captured_snap.update(s)
            return AIPlan(manager="home_manager", summary="OK", actions=[], no_action_needed=True)

        monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_eval)
        res = await sup.run_manager_cycle("home_manager")
        assert res["plan"]["no_action_needed"] is True
        assert "memory_context" in captured_snap
        assert "memory_provenance" in captured_snap
        assert captured_snap["memory_context"]["active_owner_assertions"][0]["value"] == "27.0"
    finally:
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_23d_broken_memory_context_fails_safe_without_breaking_manager_cycle(
    tmp_path: Path, monkeypatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))

    cfg = AppConfig(base_dir=tmp_path)
    ha, _ = _build_mock_ha({})
    ctx = ContextEngine(house_profile=cfg.house_profile)
    pe = PolicyEngine(cfg.policies)
    gw = ActionGateway(ha, pe, ctx)
    mem = MemoryEngine(db_path=str(tmp_path / "fail23d.db"))
    await mem.initialize()
    try:
        sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem)  # type: ignore[arg-type]

        async def _boom(*_args, **_kwargs):
            raise RuntimeError("simulated_memory_context_failure")

        monkeypatch.setattr("house_manager.engines.memory_context_adapter.build_memory_context", _boom)

        captured_snap: dict[str, Any] = {}

        async def _fake_eval(brain: Any, s: dict[str, Any], events: list[Any]) -> AIPlan:
            captured_snap.update(s)
            return AIPlan(manager="home_manager", summary="Safe fallback", actions=[], no_action_needed=True)

        monkeypatch.setattr(sup.managers["home_manager"], "evaluate", _fake_eval)
        res = await sup.run_manager_cycle("home_manager")
        assert res["plan"]["no_action_needed"] is True
        assert captured_snap["memory_context"]["active_owner_assertions"] == []
        assert captured_snap["memory_context"]["open_conflicts"] == []
    finally:
        await ha.close()
        await mem.close()


def test_23d_supervisor_does_not_schedule_or_call_phase22_write_engines() -> None:
    sup_src = (ADDON_ROOT / "src" / "house_manager" / "engines" / "supervisor.py").read_text(encoding="utf-8")
    for forbidden in ("BehavioralIngestEngine", "BehavioralRollupEngine", "HabitConsolidationEngine"):
        assert forbidden not in sup_src
