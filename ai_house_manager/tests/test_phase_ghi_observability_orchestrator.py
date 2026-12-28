"""Phase G, H & I — Self-Observability, Unified Orchestrator & Dashboard UI Tests."""

from __future__ import annotations

from pathlib import Path
import pytest

from house_manager.engines.cognitive_orchestrator import UNIFIED_PIPELINE_STAGES
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_phase_ghi_observability_orchestrator_and_ui(tmp_path, monkeypatch) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    await mem.initialize()
    await sup.predictive_engine.initialize()
    await sup.planning_engine.initialize()

    # 1. Empty window must NEVER return fake positive rates
    empty_metrics = await sup.observability_engine.compute_metrics(window_hours=24)
    assert empty_metrics["status"] == "insufficient_data"
    assert empty_metrics["cognitive"]["action_success_rate"] is None
    assert empty_metrics["cognitive"]["action_verified_rate"] is None
    assert empty_metrics["planning"]["completion_rate"] is None

    # 2. Unified orchestrator contract exposes all 11 stages & fail-closed gate
    desc = sup.cognitive_orchestrator.describe_unified_pipeline()
    assert tuple(desc["stages"]) == UNIFIED_PIPELINE_STAGES
    assert desc["selective_routing"] is True
    assert desc["fail_closed"] is True
    assert desc["single_autonomy_gate"] is True

    # 3. After recording real plan + prediction, metrics reflect actual counts
    await sup.planning_engine.create_structured_plan(
        horizon="short_term",
        domain="energy",
        goal="Tối ưu pin mặt trời",
        constraints=["min_soc_20"],
        priorities=["battery_health"],
        required_inputs=["soc"],
        available_inputs={"soc": 65},
        preconditions=["grid_ok"],
        steps=[{"step": 1, "action": "charge"}],
        expected_outcome="saved_kwh",
        fallback="grid_fallback",
    )
    non_empty = await sup.observability_engine.compute_metrics(window_hours=24)
    assert non_empty["status"] == "ok"
    assert non_empty["planning"]["structured_plan_count"] == 1
    assert non_empty["planning"]["completion_rate"] == 0.0

    # 4. Dashboard HTML has Self-Observability card, keeps 7-col mobile nav, uses esc()
    html_path = Path(__file__).resolve().parents[1] / "src" / "house_manager" / "gui" / "web" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert 'id="view-self_observability"' in html
    assert "loadSelfObservability()" in html
    assert "/observability/metrics?window_hours=24" in html
    assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html

    await mem.close()
