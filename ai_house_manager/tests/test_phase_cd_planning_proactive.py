"""Phase C & D Tests — Multi-Horizon Planning & Structured Proactive Decisions."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from house_manager.engines.proactive_engine import ProactiveEngine
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_phase_cd_multi_horizon_planning_and_proactive_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Planning: insufficient_data when critical required_inputs missing
        p_ins = await sup.planning_engine.create_structured_plan(
            horizon="long_term",
            domain="maintenance",
            goal="Bảo trì điều hòa định kỳ 3 tháng",
            required_inputs=["last_service_date"],
            available_inputs={},
        )
        assert p_ins["status"] == "insufficient_data"

        # 2. Valid short/medium/long plans & recalculation
        p_med = await sup.planning_engine.create_structured_plan(
            horizon="medium_term",
            domain="ev_charging",
            goal="Sạc xe EV bằng điện mặt trời ban ngày",
            constraints=["Giữ pin nhà >= 30%"],
            priorities=["an_toan_pin", "tiet_kiem"],
            required_inputs=["battery_soc_pct"],
            available_inputs={"battery_soc_pct": 75.0},
            steps=[{"step": 1, "action": "chờ PV > 2000W"}],
            expected_outcome="EV đạt 80% trước 17:00",
            fallback="Sạc lưới ngoài giờ cao điểm",
            verification_criteria="sensor.ev_soc >= 80",
        )
        assert p_med["status"] == "planned"
        recalc = await sup.planning_engine.recalculate_plan(
            p_med["plan_id"],
            new_inputs={"battery_soc_pct": 45.0},
            reason="Mây che giảm PV buổi trưa",
            progress=0.5,
        )
        assert recalc["updated"] is True and recalc["status"] == "recalculated" and recalc["progress"] == 0.5

        # 3. Proactive: all 6 decision paths + dedup suppression
        pe = ProactiveEngine(sup)
        d_def = pe.evaluate_proposal(context="c", reason="low conf", confidence=0.3, dedup_key="k_def")
        assert d_def["decision"] == "defer"
        d_ask = pe.evaluate_proposal(context="c", reason="high risk", confidence=0.9, risk="high", dedup_key="k_ask")
        assert d_ask["decision"] == "ask_owner"
        d_exec = pe.evaluate_proposal(
            context="c", reason="safe", confidence=0.85, risk="low", can_execute_governed=True, dedup_key="k_exec"
        )
        assert d_exec["decision"] == "execute_governed"
        d_not = pe.evaluate_proposal(context="c", reason="alert", priority="high", confidence=0.8, dedup_key="k_not")
        assert d_not["decision"] == "notify"
        d_rec = pe.evaluate_proposal(context="c", reason="tip", priority="low", confidence=0.65, dedup_key="k_rec")
        assert d_rec["decision"] == "recommend"
        d_sup = pe.evaluate_proposal(context="c", reason="tip", priority="low", confidence=0.65, dedup_key="k_rec")
        assert d_sup["decision"] == "suppress" and d_sup["suppression_reason"] == "dedup_active_window"

        stats = pe.get_proactive_stats()
        assert stats["suppressed_count"] == 1 and stats["total"] == 6

        # 4. API endpoints
        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            r_list = await client.get("/plans/structured?horizon=medium_term")
            assert r_list.status_code == 200 and r_list.json()["count"] == 1
            r_pd = await client.get("/proactive/decisions")
            assert r_pd.status_code == 200
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
