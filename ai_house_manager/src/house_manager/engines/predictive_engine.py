"""Phase B — Predictive Intelligence Engine (8 forecast types, actuals comparison & bounded calibration)."""

from __future__ import annotations

import datetime
import json
import math
import time
import uuid
from typing import Any

import aiosqlite

from house_manager.api.cognitive_routes import redact_sensitive_payload
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ, require_active_tx, run_tx_retry

PREDICTION_TYPES: frozenset[str] = frozenset(
    {
        "solar_production",
        "household_consumption",
        "battery_soc",
        "ev_charging_demand",
        "room_occupancy",
        "ac_usage_demand",
        "abnormal_consumption",
        "maintenance",
    }
)

PREDICTION_MODEL_VERSION: str = "pred_v1"

_REQUIRED_INPUTS: dict[str, tuple[str, ...]] = {
    "solar_production": ("pv_power_w", "local_hour"),
    "household_consumption": ("load_power_w",),
    "battery_soc": ("battery_soc_pct", "load_power_w"),
    "ev_charging_demand": ("ev_connected",),
    "room_occupancy": ("presence_state",),
    "ac_usage_demand": ("indoor_temp_c", "presence_state"),
    "abnormal_consumption": ("load_power_w", "baseline_load_w"),
    "maintenance": ("days_since_last_service", "interval_days"),
}


class PredictiveEngine:
    """Generates, persists, evaluates, and calibrates household forecasts (never treats prediction as fact)."""

    def __init__(self, memory_engine: Any) -> None:
        self._memory = memory_engine
        self._calibration_bias: dict[str, float] = {}

    async def initialize(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        lock = getattr(self._memory, "_write_lock", None)
        if conn is None or lock is None:
            return
        async with lock:
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS predictions (
                    prediction_id TEXT PRIMARY KEY,
                    prediction_type TEXT NOT NULL,
                    input_data_refs_json TEXT NOT NULL DEFAULT '[]',
                    generated_at REAL NOT NULL,
                    horizon_sec REAL NOT NULL,
                    predicted_value REAL,
                    predicted_range_json TEXT NOT NULL DEFAULT '[]',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    model_version TEXT NOT NULL,
                    assumptions_json TEXT NOT NULL DEFAULT '[]',
                    data_quality TEXT NOT NULL,
                    actual_observed REAL,
                    prediction_error REAL,
                    evaluation_status TEXT NOT NULL,
                    epistemic_kind TEXT NOT NULL DEFAULT 'prediction'
                );
                CREATE INDEX IF NOT EXISTS idx_predictions_type_ts ON predictions(prediction_type, generated_at);
                """
            )
            await conn.commit()
        await self._load_calibration_from_history()

    async def _load_calibration_from_history(self) -> None:
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return
        try:
            async with conn.execute(
                """
                SELECT prediction_type, predicted_value, actual_observed
                FROM predictions
                WHERE evaluation_status = 'evaluated'
                  AND predicted_value IS NOT NULL
                  AND actual_observed IS NOT NULL
                ORDER BY generated_at ASC
                LIMIT 200
                """
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            return
        bias: dict[str, float] = {}
        for r in rows:
            ptype = str(r[0])
            pred_val = float(r[1])
            actual_val = float(r[2])
            signed_err = actual_val - pred_val
            prev = float(bias.get(ptype, 0.0))
            step = max(-0.05, min(0.05, (signed_err / max(1.0, abs(pred_val))) * 0.1))
            bias[ptype] = max(-0.25, min(0.25, prev + step))
        self._calibration_bias.update(bias)

    def _compute_raw_forecast(
        self,
        ptype: str,
        inputs: dict[str, Any],
        horizon_sec: float,
    ) -> tuple[float, list[float], float, list[str], str]:
        """Compute deterministic forecast, range, confidence, assumptions, and data_quality."""
        h_hours = max(0.25, float(horizon_sec) / 3600.0)
        bias = float(self._calibration_bias.get(ptype, 0.0))

        if ptype == "solar_production":
            pv = float(inputs["pv_power_w"])
            hr = int(inputs["local_hour"])
            daylight_factor = 1.0 if 7 <= hr <= 16 else (0.35 if hr in (6, 17) else 0.0)
            val = max(0.0, pv * daylight_factor * (1.0 + bias))
            spread = max(50.0, val * 0.2)
            return round(val, 2), [round(max(0.0, val - spread), 2), round(val + spread, 2)], 0.72, [
                f"local_hour={hr}",
                "daylight_curve_linear",
            ], "good"

        if ptype == "household_consumption":
            load = float(inputs["load_power_w"])
            val = max(0.0, load * (1.0 + bias))
            spread = max(100.0, val * 0.18)
            return round(val, 2), [round(max(0.0, val - spread), 2), round(val + spread, 2)], 0.74, [
                "rolling_load_baseline"
            ], "good"

        if ptype == "battery_soc":
            soc = float(inputs["battery_soc_pct"])
            load = float(inputs["load_power_w"])
            pv = float(inputs.get("pv_power_w") or 0.0)
            cap_wh = float(inputs.get("battery_capacity_wh") or 16000.0)
            net_wh = (pv - load) * h_hours
            delta_pct = (net_wh / max(1000.0, cap_wh)) * 100.0
            val = min(100.0, max(0.0, soc + delta_pct + bias))
            return round(val, 2), [round(max(0.0, val - 5.0), 2), round(min(100.0, val + 5.0), 2)], 0.76, [
                f"net_wh={round(net_wh, 1)}"
            ], "good"

        if ptype == "ev_charging_demand":
            connected = bool(inputs["ev_connected"])
            ev_soc = float(inputs.get("ev_soc_pct") or 50.0)
            val = max(0.0, (100.0 - ev_soc) * 0.6 * (1.0 + bias)) if connected else 0.0
            conf = 0.78 if "ev_soc_pct" in inputs else 0.55
            return round(val, 2), [round(max(0.0, val - 3.0), 2), round(val + 3.0, 2)], conf, [
                f"ev_connected={connected}"
            ], "good" if "ev_soc_pct" in inputs else "partial"

        if ptype == "room_occupancy":
            pres = str(inputs["presence_state"]).strip().lower()
            base = 0.85 if pres in ("home", "on", "occupied") else 0.15
            val = min(1.0, max(0.0, base + bias))
            return round(val, 3), [round(max(0.0, val - 0.15), 3), round(min(1.0, val + 0.15), 3)], 0.7, [
                f"presence_state={pres}"
            ], "good"

        if ptype == "ac_usage_demand":
            temp = float(inputs["indoor_temp_c"])
            pres = str(inputs["presence_state"]).strip().lower()
            occupied = pres in ("home", "on", "occupied")
            raw = (0.8 if temp >= 29.0 else (0.45 if temp >= 26.5 else 0.1)) * (1.0 if occupied else 0.15)
            val = min(1.0, max(0.0, raw + bias))
            return round(val, 3), [round(max(0.0, val - 0.2), 3), round(min(1.0, val + 0.2), 3)], 0.68, [
                f"indoor_temp_c={temp}",
                f"occupied={occupied}",
            ], "good"

        if ptype == "abnormal_consumption":
            load = float(inputs["load_power_w"])
            base = max(1.0, float(inputs["baseline_load_w"]))
            ratio = load / base
            val = max(0.0, min(1.0, (ratio - 1.0) / 1.5 + bias))
            return round(val, 3), [round(max(0.0, val - 0.15), 3), round(min(1.0, val + 0.15), 3)], 0.73, [
                f"load_ratio={round(ratio, 2)}"
            ], "good"

        # maintenance
        days_since = float(inputs["days_since_last_service"])
        interval = max(1.0, float(inputs["interval_days"]))
        val = max(0.0, min(1.0, (days_since / interval) + bias))
        return round(val, 3), [round(max(0.0, val - 0.1), 3), round(min(1.0, val + 0.1), 3)], 0.8, [
            f"days_ratio={round(days_since / interval, 2)}"
        ], "good"

    async def generate_prediction(
        self,
        prediction_type: str,
        *,
        inputs: dict[str, Any] | None = None,
        input_data_refs: list[str] | None = None,
        horizon_sec: float = 3600.0,
        now_ts: float | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        ptype = (prediction_type or "").strip()
        if ptype not in PREDICTION_TYPES:
            raise ValueError(f"unsupported_prediction_type:{prediction_type!r}")

        await self.initialize()
        now_ep = float(now_ts) if now_ts is not None else datetime.datetime.now(tz=LOGICAL_DAY_TZ).timestamp()
        inp = dict(inputs or {})
        req_keys = _REQUIRED_INPUTS[ptype]
        missing = [k for k in req_keys if inp.get(k) is None]

        pred_id = f"prd_{uuid.uuid4().hex[:14]}"
        refs = [str(r) for r in (input_data_refs or [])[:20]]

        if missing:
            doc: dict[str, Any] = {
                "prediction_id": pred_id,
                "prediction_type": ptype,
                "input_data_refs": refs,
                "generated_at": now_ep,
                "horizon_sec": float(horizon_sec),
                "predicted_value": None,
                "predicted_range": [],
                "confidence": 0.0,
                "model_version": PREDICTION_MODEL_VERSION,
                "assumptions": [f"missing_inputs:{','.join(missing)}"],
                "data_quality": "insufficient_data",
                "actual_observed": None,
                "prediction_error": None,
                "evaluation_status": "insufficient_data",
                "epistemic_kind": "prediction",
            }
        else:
            try:
                val, rng, conf, assumptions, dq = self._compute_raw_forecast(ptype, inp, float(horizon_sec))
                if val is not None and not math.isfinite(float(val)):
                    raise ValueError("non_finite_forecast")
                doc = {
                    "prediction_id": pred_id,
                    "prediction_type": ptype,
                    "input_data_refs": refs,
                    "generated_at": now_ep,
                    "horizon_sec": float(horizon_sec),
                    "predicted_value": val,
                    "predicted_range": rng,
                    "confidence": conf,
                    "model_version": PREDICTION_MODEL_VERSION,
                    "assumptions": assumptions,
                    "data_quality": dq,
                    "actual_observed": None,
                    "prediction_error": None,
                    "evaluation_status": "pending",
                    "epistemic_kind": "prediction",
                }
            except (TypeError, ValueError) as exc:
                doc = {
                    "prediction_id": pred_id,
                    "prediction_type": ptype,
                    "input_data_refs": refs,
                    "generated_at": now_ep,
                    "horizon_sec": float(horizon_sec),
                    "predicted_value": None,
                    "predicted_range": [],
                    "confidence": 0.0,
                    "model_version": PREDICTION_MODEL_VERSION,
                    "assumptions": [f"invalid_inputs:{exc}"],
                    "data_quality": "insufficient_data",
                    "actual_observed": None,
                    "prediction_error": None,
                    "evaluation_status": "insufficient_data",
                    "epistemic_kind": "prediction",
                }

        if persist:
            conn = getattr(self._memory, "_conn", None)
            lock = getattr(self._memory, "_write_lock", None)
            if conn is not None and lock is not None:
                async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, None]:
                    require_active_tx(tx_conn)
                    await tx_conn.execute(
                        """
                        INSERT INTO predictions (
                            prediction_id, prediction_type, input_data_refs_json, generated_at,
                            horizon_sec, predicted_value, predicted_range_json, confidence,
                            model_version, assumptions_json, data_quality, actual_observed,
                            prediction_error, evaluation_status, epistemic_kind
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 'prediction')
                        """,
                        (
                            doc["prediction_id"],
                            doc["prediction_type"],
                            json.dumps(doc["input_data_refs"]),
                            doc["generated_at"],
                            doc["horizon_sec"],
                            doc["predicted_value"],
                            json.dumps(doc["predicted_range"]),
                            doc["confidence"],
                            doc["model_version"],
                            json.dumps(doc["assumptions"], ensure_ascii=False),
                            doc["data_quality"],
                            doc["evaluation_status"],
                        ),
                    )
                    return "commit", None

                await run_tx_retry(conn, lock, _tx)
        return redact_sensitive_payload(doc)

    async def record_actual(self, prediction_id: str, *, actual_observed: float) -> dict[str, Any]:
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        lock = getattr(self._memory, "_write_lock", None)
        if conn is None or lock is None:
            return {"status": "memory_unavailable", "evaluated": False}
        actual_f = float(actual_observed)
        if not math.isfinite(actual_f):
            raise ValueError("actual_observed_must_be_finite")

        async def _tx(tx_conn: aiosqlite.Connection) -> tuple[str, dict[str, Any]]:
            require_active_tx(tx_conn)
            async with tx_conn.execute(
                "SELECT prediction_type, predicted_value, evaluation_status FROM predictions WHERE prediction_id = ?",
                (prediction_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return "commit", {"status": "not_found", "evaluated": False}
            if str(row["evaluation_status"]) == "insufficient_data" or row["predicted_value"] is None:
                return "commit", {"status": "cannot_evaluate_insufficient_data", "evaluated": False}

            ptype = str(row["prediction_type"])
            pred_val = float(row["predicted_value"])
            abs_err = round(abs(actual_f - pred_val), 4)
            signed_err = actual_f - pred_val

            await tx_conn.execute(
                """
                UPDATE predictions
                SET actual_observed = ?, prediction_error = ?, evaluation_status = 'evaluated'
                WHERE prediction_id = ?
                """,
                (actual_f, abs_err, prediction_id),
            )
            # Bounded empirical bias adjustment (never modifies source code)
            prev_bias = float(self._calibration_bias.get(ptype, 0.0))
            step = max(-0.05, min(0.05, (signed_err / max(1.0, abs(pred_val))) * 0.1))
            self._calibration_bias[ptype] = max(-0.25, min(0.25, prev_bias + step))
            return "commit", {
                "status": "evaluated",
                "evaluated": True,
                "prediction_id": prediction_id,
                "prediction_type": ptype,
                "actual_observed": actual_f,
                "prediction_error": abs_err,
            }

        res = await run_tx_retry(conn, lock, _tx)
        if res["outcome"] == "committed":
            return dict(res.get("payload") or {})
        return {"status": "evaluate_failed", "evaluated": False}

    async def list_predictions(
        self,
        *,
        prediction_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}
        where = "WHERE prediction_type = ?" if prediction_type else ""
        params: tuple[Any, ...] = (prediction_type,) if prediction_type else ()
        async with conn.execute(f"SELECT COUNT(*) FROM predictions {where}", params) as cur:
            total = int((await cur.fetchone())[0] or 0)
        items: list[dict[str, Any]] = []
        async with conn.execute(
            f"SELECT * FROM predictions {where} ORDER BY generated_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ) as cur:
            for r in await cur.fetchall():
                d = dict(r)
                items.append(
                    {
                        "prediction_id": d["prediction_id"],
                        "prediction_type": d["prediction_type"],
                        "input_data_refs": json.loads(d["input_data_refs_json"] or "[]"),
                        "generated_at": d["generated_at"],
                        "horizon_sec": d["horizon_sec"],
                        "predicted_value": d["predicted_value"],
                        "predicted_range": json.loads(d["predicted_range_json"] or "[]"),
                        "confidence": d["confidence"],
                        "model_version": d["model_version"],
                        "assumptions": json.loads(d["assumptions_json"] or "[]"),
                        "data_quality": d["data_quality"],
                        "actual_observed": d["actual_observed"],
                        "prediction_error": d["prediction_error"],
                        "evaluation_status": d["evaluation_status"],
                        "epistemic_kind": d["epistemic_kind"],
                    }
                )
        return redact_sensitive_payload(
            {"items": items, "total": total, "limit": limit, "offset": offset, "has_more": (offset + len(items)) < total}
        )

    async def get_accuracy_metrics(self) -> dict[str, Any]:
        await self.initialize()
        conn = getattr(self._memory, "_conn", None)
        if conn is None:
            return {"total": 0, "evaluated": 0, "insufficient_data": 0, "mae": None, "by_type": {}}
        async with conn.execute(
            """
            SELECT prediction_type,
                   COUNT(*) AS total,
                   SUM(CASE WHEN evaluation_status = 'evaluated' THEN 1 ELSE 0 END) AS eval_cnt,
                   SUM(CASE WHEN evaluation_status = 'insufficient_data' THEN 1 ELSE 0 END) AS ins_cnt,
                   AVG(CASE WHEN evaluation_status = 'evaluated' THEN prediction_error ELSE NULL END) AS mae
            FROM predictions
            GROUP BY prediction_type
            """
        ) as cur:
            rows = await cur.fetchall()
        by_type: dict[str, Any] = {}
        total_all = 0
        eval_all = 0
        ins_all = 0
        weighted_err = 0.0
        for r in rows:
            t_cnt = int(r[1] or 0)
            e_cnt = int(r[2] or 0)
            i_cnt = int(r[3] or 0)
            mae = float(r[4]) if r[4] is not None else None
            total_all += t_cnt
            eval_all += e_cnt
            ins_all += i_cnt
            if mae is not None and e_cnt > 0:
                weighted_err += mae * e_cnt
            by_type[str(r[0])] = {
                "total": t_cnt,
                "evaluated": e_cnt,
                "insufficient_data": i_cnt,
                "mae": round(mae, 4) if mae is not None else None,
            }
        return {
            "total": total_all,
            "sample_count": total_all,
            "evaluated": eval_all,
            "insufficient_data": ins_all,
            "mae": round(weighted_err / eval_all, 4) if eval_all > 0 else None,
            "by_type": by_type,
        }

    async def generate_energy_bundle(
        self,
        home_state: dict[str, Any] | None,
        *,
        horizon_sec: float = 3600.0,
        persist: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Generate solar, consumption, battery SOC, and EV demand forecasts from home_state."""
        hs = dict(home_state or {})
        en = dict(hs.get("energy") or {})
        pv_kw = en.get("pv_power_kw")
        load_kw = en.get("load_power_kw")
        soc = en.get("battery_soc_pct")
        pv_w = (float(pv_kw) * 1000.0) if pv_kw is not None else en.get("pv_power_w")
        load_w = (float(load_kw) * 1000.0) if load_kw is not None else en.get("load_power_w")
        local_hour = hs.get("local_hour")
        ev_conn = en.get("ev_connected", hs.get("ev_connected"))
        ev_soc = en.get("ev_soc_pct", hs.get("ev_soc_pct"))

        bundle: dict[str, dict[str, Any]] = {}
        bundle["solar_production"] = await self.generate_prediction(
            "solar_production",
            inputs={"pv_power_w": pv_w, "local_hour": local_hour},
            input_data_refs=["energy.pv_power_kw", "local_hour"],
            horizon_sec=horizon_sec,
            persist=persist,
        )
        bundle["household_consumption"] = await self.generate_prediction(
            "household_consumption",
            inputs={"load_power_w": load_w},
            input_data_refs=["energy.load_power_kw"],
            horizon_sec=horizon_sec,
            persist=persist,
        )
        bundle["battery_soc"] = await self.generate_prediction(
            "battery_soc",
            inputs={"battery_soc_pct": soc, "load_power_w": load_w, "pv_power_w": pv_w},
            input_data_refs=["energy.battery_soc_pct", "energy.load_power_kw", "energy.pv_power_kw"],
            horizon_sec=horizon_sec,
            persist=persist,
        )
        bundle["ev_charging_demand"] = await self.generate_prediction(
            "ev_charging_demand",
            inputs={"ev_connected": ev_conn, **({"ev_soc_pct": ev_soc} if ev_soc is not None else {})},
            input_data_refs=["energy.ev_connected"],
            horizon_sec=horizon_sec,
            persist=persist,
        )
        return bundle
