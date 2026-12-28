"""Slice 2.8A Tests — Persisted Circuit Breaker & Controlled Resume."""

from __future__ import annotations

import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_28a_persisted_circuit_breaker_survives_restart_and_controlled_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        t0 = datetime.datetime(2026, 6, 2, 10, 0, 0, tzinfo=LOGICAL_DAY_TZ).timestamp()
        ml1 = MemoryLifecycleManager(
            mem,
            enabled=True,
            startup_delay_sec=0.0,
            started_at_ts=t0,
            max_consecutive_failures=3,
        )

        # 1. Trigger 3 consecutive failures -> auto_paused persisted in DB
        with patch.object(
            BehavioralRollupEngine,
            "purge_expired_months",
            side_effect=RuntimeError("cb_boom"),
        ):
            for idx in range(1, 4):
                r = await ml1.tick(now_ts=t0 + idx * 90_000.0)
                assert r["status"] == "partial_failed"
        assert ml1.get_runtime_status()["auto_paused"] is True

        # 2. Simulated restart: brand new MemoryLifecycleManager instance on same DB
        ml2 = MemoryLifecycleManager(
            mem,
            enabled=True,
            startup_delay_sec=0.0,
            started_at_ts=t0 + 400_000.0,
            max_consecutive_failures=3,
        )
        sup.memory_lifecycle = ml2

        # Must refuse to run and keep auto_paused=True
        r_blocked = await ml2.tick(now_ts=t0 + 400_010.0)
        assert r_blocked["status"] == "auto_paused"
        assert ml2.get_runtime_status()["auto_paused"] is True

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.cognitive_api_tokens = {
            "svc-tok": {"role": "service_reader", "principal_id": "svc_ui", "principal_kind": "service"},
            "op-tok": {"role": "operator", "principal_id": "ha_op"},
        }
        app.state.supervisor = sup

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # Status reflects persisted auto_paused
            r_st = await client.get("/memory/lifecycle/status")
            assert r_st.status_code == 200 and r_st.json()["runtime"]["auto_paused"] is True

            # Service Principal / operator -> 403; spoofed body -> 422
            for hdrs in ({}, {"Authorization": "Bearer svc-tok"}, {"Authorization": "Bearer op-tok"}):
                assert (await client.post("/memory/lifecycle/resume", json={"reason": "try"}, headers=hdrs)).status_code == 403
            assert (
                await client.post(
                    "/memory/lifecycle/resume",
                    json={"reason": "x", "resumed_by": "spoof"},
                    headers={"Authorization": "Bearer owner-tok"},
                )
            ).status_code == 422

            # Human Admin resumes cleanly -> 200; second resume -> 409 not_paused
            r_res = await client.post(
                "/memory/lifecycle/resume",
                json={"reason": "fixed_issue"},
                headers={"Authorization": "Bearer owner-tok"},
            )
            assert r_res.status_code == 200 and r_res.json()["resumed"] is True
            assert ml2.get_runtime_status()["auto_paused"] is False
            assert (
                await client.post(
                    "/memory/lifecycle/resume",
                    json={"reason": "again"},
                    headers={"Authorization": "Bearer owner-tok"},
                )
            ).status_code == 409

        # 3. After resume, tick() succeeds normally
        r_ok = await ml2.tick(now_ts=t0 + 500_000.0)
        assert r_ok["status"] == "ok"
        assert ml2.get_runtime_status()["last_tick_status"] == "success"
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
