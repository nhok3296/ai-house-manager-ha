"""Slice 2.4D-A Tests — Read-Only Memory Lifecycle Observability."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from house_manager.engines.behavioral_rollup import BehavioralRollupEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.memory_lifecycle import MemoryLifecycleManager
from house_manager.engines.sqlite_conn import require_active_tx, run_tx_retry
from house_manager.main import create_app

ADDON_ROOT = Path(__file__).resolve().parents[1]


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sup_obj: Any) -> Any:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("house_profile.yaml", "policies.yaml", "settings.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
    app = create_app()
    app.state.cognitive_api_tokens = {
        "reader-tok": {"role": "reader", "principal_id": "ha_reader"},
        "svc-tok": {"role": "service_reader", "principal_id": "svc_ui"},
    }
    app.state.supervisor = sup_obj
    return app


@pytest.mark.asyncio
async def test_24da_rbac_service_principal_empty_db_and_no_mutating_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "obs_empty.db"))
    await mem.initialize()
    try:
        ml = MemoryLifecycleManager(mem, enabled=False)

        class _Sup:
            memory_engine = mem
            memory_lifecycle = ml
            _memory_lifecycle_task = None
            _behavioral_ingest_queue = asyncio.Queue(maxsize=128)
            _behavioral_ingest_worker_task = None
            _behavioral_ingest_dropped = 0

        app = _setup_app(tmp_path, monkeypatch, _Sup())

        # Unauthenticated LAN -> 401 on all 3 endpoints
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            for ep in ("/memory/lifecycle/status", "/memory/lifecycle/runs", "/memory/lifecycle/months"):
                assert (await lan_client.get(ep)).status_code == 401
            # Invalid token -> 401
            assert (
                await lan_client.get(
                    "/memory/lifecycle/status",
                    headers={"Authorization": "Bearer invalid-tok"},
                )
            ).status_code == 401

        # Ingress Service Principal (cognitive:read) & Bearer reader/service_reader -> 200
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            r_status = await ing_client.get("/memory/lifecycle/status")
            assert r_status.status_code == 200
            st = r_status.json()
            assert st["db_available"] is True
            assert st["runtime"]["enabled"] is False
            assert st["runtime"]["last_tick_status"] == "never_run"
            assert st["runtime"]["last_tick_at"] is None
            assert st["runtime"]["last_success_at"] is None
            assert st["runtime"]["startup_delay_sec"] == 60.0
            assert st["runtime"]["rollup_interval_sec"] == 21600.0
            assert st["runtime"]["daily_interval_sec"] == 86400.0
            assert st["db_history"]["months"] == {"open": 0, "sealed": 0}
            assert st["db_history"]["quarantine_count"] == 0
            assert st["db_history"]["open_conflicts"] == 0
            assert all(v is None for v in st["db_history"]["last_runs"].values())

            r_runs = await ing_client.get(
                "/memory/lifecycle/runs",
                headers={"Authorization": "Bearer svc-tok"},
            )
            assert r_runs.status_code == 200
            assert r_runs.json()["items"] == [] and r_runs.json()["total"] == 0

            r_months = await ing_client.get(
                "/memory/lifecycle/months",
                headers={"Authorization": "Bearer reader-tok"},
            )
            assert r_months.status_code == 200
            assert r_months.json()["items"] == [] and r_months.json()["total"] == 0

            # No mutating methods allowed on lifecycle observability routes
            for method in ("post", "put", "patch", "delete"):
                resp = await getattr(ing_client, method)("/memory/lifecycle/status")
                assert resp.status_code == 405
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_24da_runtime_states_disabled_running_success_failure_and_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "obs_states.db"))
    await mem.initialize()
    try:
        # 1. Disabled / startup_delay skip states must NOT update last_success_at
        ml = MemoryLifecycleManager(
            mem,
            enabled=False,
            started_at_ts=1_780_000_000.0,
            startup_delay_sec=30.0,
            rollup_interval_sec=7200.0,
            daily_interval_sec=43200.0,
        )
        assert ml.get_runtime_status()["last_tick_status"] == "never_run"
        assert ml.get_runtime_status()["last_success_at"] is None

        await ml.tick(now_ts=1_780_000_000.0)
        assert ml.get_runtime_status()["last_tick_status"] == "disabled"
        assert ml.get_runtime_status()["last_success_at"] is None

        ml.enabled = True
        await ml.tick(now_ts=1_780_000_010.0)
        assert ml.get_runtime_status()["last_tick_status"] == "startup_delay"
        assert ml.get_runtime_status()["last_success_at"] is None

        # 2. Enabled -> success updates BOTH last_tick_at and last_success_at
        now_ep = 1_780_000_100.0
        res_ok = await ml.tick(now_ts=now_ep)
        assert res_ok["status"] == "ok"
        rt_ok = ml.get_runtime_status()
        assert rt_ok["last_tick_status"] == "success"
        assert rt_ok["last_tick_at"] == now_ep
        assert rt_ok["last_success_at"] == now_ep

        # 3. Failure (partial_failed & failed) with sensitive token -> does NOT update last_success_at
        with patch.object(
            BehavioralRollupEngine,
            "purge_expired_months",
            side_effect=RuntimeError("boom api_key=sk-secret-999999"),
        ):
            res_fail = await ml.tick(now_ts=now_ep + 90_000.0)
        assert res_fail["status"] == "partial_failed"
        rt_pf = ml.get_runtime_status()
        assert rt_pf["last_tick_status"] == "partial_failed"
        assert rt_pf["last_tick_at"] == now_ep + 90_000.0
        assert rt_pf["last_success_at"] == now_ep

        with patch(
            "house_manager.engines.memory_lifecycle.BehavioralRollupEngine",
            side_effect=RuntimeError("hard crash"),
        ):
            with pytest.raises(RuntimeError, match="hard crash"):
                await ml.tick(now_ts=now_ep + 95_000.0)
        rt_hard = ml.get_runtime_status()
        assert rt_hard["last_tick_status"] == "failed"
        assert rt_hard["last_tick_at"] == now_ep + 95_000.0
        assert rt_hard["last_success_at"] == now_ep

        # Re-trigger partial_failed so status API asserts redacted error + preserved last_success_at
        with patch.object(
            BehavioralRollupEngine,
            "purge_expired_months",
            side_effect=RuntimeError("boom api_key=sk-secret-999999"),
        ):
            await ml.tick(now_ts=now_ep + 100_000.0)

        # 4. Simulated running task + held lock
        gate = asyncio.Event()

        async def _hold_task() -> None:
            await gate.wait()

        running_task = asyncio.create_task(_hold_task())
        await ml._lifecycle_lock.acquire()
        try:
            class _Sup:
                memory_engine = mem
                memory_lifecycle = ml
                _memory_lifecycle_task = running_task
                _behavioral_ingest_queue = asyncio.Queue(maxsize=128)
                _behavioral_ingest_worker_task = None
                _behavioral_ingest_dropped = 2

            app = _setup_app(tmp_path, monkeypatch, _Sup())
            changes_before = mem._conn.total_changes
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
                base_url="http://testserver",
            ) as ing_client:
                r = await ing_client.get("/memory/lifecycle/status")
                assert r.status_code == 200
                data = r.json()
                assert data["runtime"]["task_running"] is True
                assert data["runtime"]["lock_held"] is True
                assert data["runtime"]["last_tick_status"] == "partial_failed"
                assert data["runtime"]["last_success_at"] == now_ep
                assert data["runtime"]["startup_delay_sec"] == 30.0
                assert data["runtime"]["rollup_interval_sec"] == 7200.0
                assert data["runtime"]["daily_interval_sec"] == 43200.0
                assert data["runtime"]["ingest_queue"]["dropped_count"] == 2
                # Secret in error must be redacted, not leaked verbatim
                err_text = " ".join(data["runtime"]["last_tick_errors"])
                assert "sk-secret-999999" not in err_text
                assert "[REDACTED]" in err_text
                # DB history reflects the earlier successful lifecycle_daily run
                assert data["db_history"]["last_runs"]["lifecycle_daily"] == now_ep
            assert mem._conn.total_changes == changes_before
        finally:
            ml._lifecycle_lock.release()
            gate.set()
            await running_task
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_24da_pagination_filters_months_and_summary_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "obs_pag.db"))
    await mem.initialize()
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            for idx, (src, ts_val, summ) in enumerate(
                [
                    (
                        "lifecycle_rollup",
                        1000.0,
                        {"year_month": "2026-05", "daily_rows": 4, "api_key": "sk-leak", "unvetted_blob": "x"},
                    ),
                    ("lifecycle_rollup", 2000.0, {"year_month": "2026-06", "daily_rows": 7}),
                    ("lifecycle_daily", 3000.0, {"sealed_months": ["2026-04"], "quarantine_purged": 1}),
                ],
                start=1,
            ):
                await tx_conn.execute(
                    """
                    INSERT INTO memory_consolidation_runs (
                        run_id, started_at, finished_at, trigger_source, summary_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (f"run_{idx}", ts_val, ts_val, src, json.dumps(summ)),
                )
            for ym in ("2026-04", "2026-05", "2026-06"):
                await tx_conn.execute(
                    """
                    INSERT INTO behavioral_rollup_months (
                        year_month, status, dirty, schema_version, canonicalizer_version,
                        source_daily_row_count, total_clean_votes_verified,
                        source_daily_checksum, rollup_checksum, last_rollup_at, sealed_at
                    ) VALUES (?, 'open', 0, 'v1', 'c1', 0, 0, 'chk_src', 'chk_rol', 2500.0, NULL)
                    """,
                    (ym,),
                )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)
        rollup_eng = BehavioralRollupEngine(mem._conn, mem._write_lock)
        await rollup_eng.rebuild_open_month_rollup("2026-04", now_ts=1_780_000_000.0)
        await rollup_eng.seal_month("2026-04", now_ts=1_780_000_000.0)

        ml = MemoryLifecycleManager(mem, enabled=True)

        class _Sup:
            memory_engine = mem
            memory_lifecycle = ml
            _memory_lifecycle_task = None
            _behavioral_ingest_queue = asyncio.Queue(maxsize=128)
            _behavioral_ingest_worker_task = None
            _behavioral_ingest_dropped = 0

        app = _setup_app(tmp_path, monkeypatch, _Sup())
        changes_before = mem._conn.total_changes

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            # Pagination & filter on /runs
            r_runs = await ing_client.get("/memory/lifecycle/runs?trigger_source=lifecycle_rollup&limit=1&offset=1")
            assert r_runs.status_code == 200
            body_r = r_runs.json()
            assert body_r["total"] == 2
            assert body_r["has_more"] is False
            assert len(body_r["items"]) == 1
            item = body_r["items"][0]
            assert item["run_id"] == "run_1"
            assert "summary_json" not in item
            assert "unvetted_blob" not in item["summary"]
            assert "api_key" not in item["summary"]
            assert item["summary"]["year_month"] == "2026-05"

            # Invalid filters & pagination -> 400
            assert (await ing_client.get("/memory/lifecycle/runs?trigger_source=invalid_src")).status_code == 400
            assert (await ing_client.get("/memory/lifecycle/runs?limit=0")).status_code == 400
            assert (await ing_client.get("/memory/lifecycle/runs?offset=-1")).status_code == 400

            # Pagination & filter on /months
            r_months = await ing_client.get("/memory/lifecycle/months?status=open&limit=1&offset=0")
            assert r_months.status_code == 200
            body_m = r_months.json()
            assert body_m["total"] == 2 and body_m["has_more"] is True
            assert body_m["items"][0]["year_month"] == "2026-06"
            assert body_m["items"][0]["has_checksum"] is True

            assert (await ing_client.get("/memory/lifecycle/months?status=deleted")).status_code == 400
            assert (await ing_client.get("/memory/lifecycle/months?limit=101")).status_code == 400

        assert mem._conn.total_changes == changes_before
    finally:
        await mem.close()
