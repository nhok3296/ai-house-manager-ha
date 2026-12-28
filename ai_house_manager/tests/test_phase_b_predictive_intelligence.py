"""Phase B Tests — Predictive Intelligence Engine (8 Forecast Types, Actuals & Calibration)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_phase_b_all_8_forecasts_insufficient_data_and_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        pe = sup.predictive_engine

        # 1. Missing inputs -> insufficient_data, never fabricated
        ins = await pe.generate_prediction("solar_production", inputs={})
        assert ins["evaluation_status"] == "insufficient_data"
        assert ins["predicted_value"] is None
        assert ins["confidence"] == 0.0
        assert ins["epistemic_kind"] == "prediction"

        # 2. All 8 prediction types with valid inputs & required 13+ fields
        samples = [
            ("solar_production", {"pv_power_w": 2400.0, "local_hour": 11}),
            ("household_consumption", {"load_power_w": 1200.0}),
            ("battery_soc", {"battery_soc_pct": 65.0, "load_power_w": 800.0, "pv_power_w": 2000.0}),
            ("ev_charging_demand", {"ev_connected": True, "ev_soc_pct": 40.0}),
            ("room_occupancy", {"presence_state": "home"}),
            ("ac_usage_demand", {"indoor_temp_c": 30.0, "presence_state": "home"}),
            ("abnormal_consumption", {"load_power_w": 3600.0, "baseline_load_w": 1200.0}),
            ("maintenance", {"days_since_last_service": 25.0, "interval_days": 30.0}),
        ]
        created_ids = []
        for ptype, inp in samples:
            doc = await pe.generate_prediction(ptype, inputs=inp, input_data_refs=[f"sensor.{ptype}"])
            assert doc["evaluation_status"] == "pending"
            assert doc["epistemic_kind"] == "prediction"
            assert doc["predicted_value"] is not None
            assert len(doc["predicted_range"]) == 2
            assert doc["model_version"] == "pred_v1"
            created_ids.append(doc["prediction_id"])

        # 3. Record actual & evaluate error + accuracy metrics
        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # Service Principal cannot record actual (403)
            assert (
                await client.post(f"/predictions/{created_ids[0]}/actual", json={"actual_observed": 2500.0})
            ).status_code == 403

            r_eval = await client.post(
                f"/predictions/{created_ids[0]}/actual",
                json={"actual_observed": 2500.0},
                headers={"Authorization": "Bearer owner-tok"},
            )
            assert r_eval.status_code == 200
            assert r_eval.json()["evaluated"] is True
            assert r_eval.json()["prediction_error"] == 100.0

            r_met = await client.get("/predictions/metrics")
            assert r_met.status_code == 200
            assert r_met.json()["evaluated"] == 1
            assert r_met.json()["insufficient_data"] == 1
            assert r_met.json()["mae"] == 100.0
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
