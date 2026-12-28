"""Slice 2.4C regression suite: non-blocking watchdog lifecycle task & graceful shutdown."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor, _mk_state


@pytest.mark.asyncio
async def test_24c_disabled_no_task_and_non_blocking_single_task(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Disabled by default -> never spawns lifecycle task
        assert sup.memory_lifecycle.enabled is False
        assert sup._trigger_memory_lifecycle_task() is False
        assert sup._memory_lifecycle_task is None

        # 2. Enabled with slow tick -> non-blocking trigger & no duplicate task while running
        sup.memory_lifecycle.enabled = True
        gate = asyncio.Event()
        calls = {"n": 0}

        async def _slow_tick():
            calls["n"] += 1
            await gate.wait()
            return {"status": "ok"}

        monkeypatch.setattr(sup.memory_lifecycle, "tick", _slow_tick)

        assert sup._trigger_memory_lifecycle_task() is True
        t1 = sup._memory_lifecycle_task
        assert t1 is not None and not t1.done()

        # Second trigger while first is still running MUST NOT spawn duplicate task
        assert sup._trigger_memory_lifecycle_task() is False
        assert sup._memory_lifecycle_task is t1

        gate.set()
        await t1
        assert calls["n"] == 1
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24c_watchdog_proceeds_during_slow_lifecycle_and_error_retryable(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.memory_lifecycle.enabled = True
        sup.config.settings.setdefault("supervisor", {})["health_check_interval_sec"] = 0.02
        sup.config.settings["supervisor"]["ai_health_check_interval_sec"] = 0.02

        hc_calls = {"n": 0}

        async def _fast_hc() -> bool:
            hc_calls["n"] += 1
            return True

        monkeypatch.setattr(sup.ai_brain, "health_check", _fast_hc)
        sup.ai_brain._last_success_ts = 0.0

        gate = asyncio.Event()

        async def _slow_or_fail_tick():
            await gate.wait()
            raise RuntimeError("simulated_tick_error")

        monkeypatch.setattr(sup.memory_lifecycle, "tick", _slow_or_fail_tick)

        wd_task = asyncio.create_task(sup._watchdog_loop())
        await asyncio.sleep(0.08)
        # Health checks kept running even while lifecycle tick was blocked on `gate`!
        assert hc_calls["n"] >= 2
        assert sup._memory_lifecycle_task is not None and not sup._memory_lifecycle_task.done()

        # Unblock tick -> raises RuntimeError, handled safely & task finishes cleanly for next retry
        gate.set()
        await sup._memory_lifecycle_task
        assert sup._memory_lifecycle_task.done()

        sup._stop_event.set()
        await wd_task
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_24c_graceful_shutdown_timeout_cancel_and_db_order(tmp_path: Path, monkeypatch) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.memory_lifecycle.enabled = True
        observed = {"conn_open_before_cancel": False, "cancelled": False}
        started = asyncio.Event()

        async def _hanging_tick():
            observed["conn_open_before_cancel"] = mem._conn is not None
            started.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                observed["cancelled"] = True
                # Verify DB connection was NOT closed before task cancellation!
                assert mem._conn is not None
                raise

        monkeypatch.setattr(sup.memory_lifecycle, "tick", _hanging_tick)

        # Also queue a 2.4A behavioral event to verify queue drain still runs during stop()
        await sup.context_engine.update_state("light.pk", _mk_state("light.pk", "off"))
        await sup._on_state_changed(
            "light.pk",
            _mk_state("light.pk", "on", user_id="owner_ha_1", ctx_id="c24c_1", physical_confirmed=True),
        )

        assert sup._trigger_memory_lifecycle_task() is True
        await started.wait()

        # Speed up wait_for timeout in test by monkeypatching? No, 2.0s is fast enough (~2s)
        await sup.stop()

        assert observed["conn_open_before_cancel"] is True
        assert observed["cancelled"] is True
        assert sup._memory_lifecycle_task is not None and sup._memory_lifecycle_task.done()
        assert sup._behavioral_ingest_queue.empty()
        assert mem._conn is None  # closed AFTER lifecycle task was cancelled & awaited
        # Cannot trigger new lifecycle task after shutdown
        assert sup._trigger_memory_lifecycle_task() is False
    finally:
        await ha.close()
        await mem.close()
