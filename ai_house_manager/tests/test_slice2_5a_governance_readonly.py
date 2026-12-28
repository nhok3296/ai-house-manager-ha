"""Slice 2.5A Tests — Governance Read-Only APIs (Conflicts, Drift Events, Owner Assertions)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.sqlite_conn import require_active_tx, run_tx_retry
from house_manager.main import create_app

ADDON_ROOT = Path(__file__).resolve().parents[1]


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mem: MemoryEngine) -> Any:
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

    class _Sup:
        memory_engine = mem

    app.state.supervisor = _Sup()
    return app


@pytest.mark.asyncio
async def test_25a_rbac_empty_db_and_no_mutating_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov_empty.db"))
    await mem.initialize()
    try:
        app = _setup_app(tmp_path, monkeypatch, mem)

        # Anonymous LAN & invalid token -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            for ep in (
                "/memory/conflicts",
                "/memory/drift-events",
                "/memory/assertions",
                "/memory/assertions/k1/history",
            ):
                assert (await lan_client.get(ep)).status_code == 401
                assert (
                    await lan_client.get(ep, headers={"Authorization": "Bearer wrong-tok"})
                ).status_code == 401

        # Service Principal (Ingress + svc-tok) & Human Principal (owner-tok) -> 200 on empty DB
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            for hdrs in ({}, {"Authorization": "Bearer svc-tok"}, {"Authorization": "Bearer owner-tok"}):
                c_res = await ing_client.get("/memory/conflicts", headers=hdrs)
                assert c_res.status_code == 200 and c_res.json()["items"] == [] and c_res.json()["total"] == 0

                d_res = await ing_client.get("/memory/drift-events", headers=hdrs)
                assert d_res.status_code == 200 and d_res.json()["items"] == [] and d_res.json()["total"] == 0

                a_res = await ing_client.get("/memory/assertions", headers=hdrs)
                assert a_res.status_code == 200 and a_res.json()["items"] == [] and a_res.json()["total"] == 0

                h_res = await ing_client.get("/memory/assertions/k1/history", headers=hdrs)
                assert h_res.status_code == 200 and h_res.json()["items"] == [] and h_res.json()["count"] == 0

            # No PUT/PATCH/DELETE allowed; POST on read-only collections -> 405
            for ep in ("/memory/conflicts", "/memory/drift-events"):
                for method in ("post", "put", "patch", "delete"):
                    assert (await getattr(ing_client, method)(ep)).status_code == 405
            for method in ("put", "patch", "delete"):
                assert (await getattr(ing_client, method)("/memory/assertions")).status_code == 405
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_25a_pagination_filters_redaction_history_and_readonly_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov_data.db"))
    await mem.initialize()
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            # Conflicts
            await tx_conn.execute(
                """
                INSERT INTO memory_conflicts (
                    conflict_id, conflict_key, entity_id, subject, period, day_type,
                    left_layer, left_id, left_value, left_provenance,
                    right_layer, right_id, right_value, right_provenance,
                    status, resolution_note, resolved_by, detected_at, updated_at, resolved_at
                ) VALUES
                ('cnf_1', 'ck_1', 'climate.ac_master', 'temp', 'evening', 'weekday',
                 'semantic_habit', 'h1', '26', 'behavioral_distill',
                 'owner_assertion', 'a2', '25', 'manual_owner_api sk-secret-1234567890',
                 'open', 'note Bearer secret_tok_999999', NULL, 1780000100.0, 1780000100.0, NULL),
                ('cnf_2', 'ck_2', 'fan.living', 'speed', 'daytime', 'weekday',
                 'semantic_habit', 'h2', 'low', 'behavioral_distill',
                 'owner_assertion', 'a3', 'high', 'explicit_user_chat',
                 'dismissed', 'ok', 'owner_1', 1780000200.0, 1780000200.0, 1780000200.0)
                """
            )
            # Drift events (including unvetted key inside evidence_json and secret in reason)
            ev_blob = json.dumps(
                [{"first_day": "2026-05-01", "last_day": "2026-05-10", "days": 8, "total_days": 10, "secret_blob": "leaked"}]
            )
            await tx_conn.execute(
                """
                INSERT INTO habit_drift_events (
                    drift_id, drift_key, entity_id, domain, period, day_type, season,
                    baseline_ref_type, baseline_ref_id, baseline_provenance,
                    baseline_state, observed_state, status,
                    independent_days, sustained_span_days, dominance_ratio,
                    consistency_score, recent_baseline_days_7d, confidence,
                    evidence_json, resolution_reason, created_at, updated_at
                ) VALUES
                ('drf_1', 'dk_1', 'climate.ac_master', 'climate', 'evening', 'weekday', 'hot',
                 'semantic_habit', 'h1', 'behavioral_distill sk-secret-1234567890',
                 '26', '25', 'pending_owner_review', 8, 10, 0.8, 0.8, 1, 0.82,
                 ?, 'reason sk-secret-1234567890', 1780000100.0, 1780000100.0),
                ('drf_2', 'dk_2', 'fan.living', 'fan', 'daytime', 'weekday', 'hot',
                 'semantic_habit', 'h2', 'user_edited_habit',
                 'low', 'med', 'accepted', 6, 7, 0.85, 0.85, 0, 0.84,
                 '[]', 'confirmed', 1780000200.0, 1780000200.0)
                """,
                (ev_blob,),
            )
            # Owner assertions (supersession chain on ac_master_temp)
            await tx_conn.execute(
                """
                INSERT INTO owner_assertions (
                    assertion_id, assertion_key, assertion_kind, entity_id, period,
                    desired_value, provenance_source, asserted_by, auth_method, asserted_at,
                    reason, raw_utterance_summary, ttl_sec, expires_at, status, superseded_by, updated_at
                ) VALUES
                ('ast_1', 'ac_master_temp', 'durable_preference', 'climate.ac_master', 'evening',
                 '26', 'explicit_user_chat', 'owner_1', 'primary_bearer', 1780000100.0,
                 'old Bearer secret_tok_999999', 'SENSITIVE_UTTERANCE', NULL, NULL, 'superseded', 'ast_2', 1780000200.0),
                ('ast_2', 'ac_master_temp', 'durable_preference', 'climate.ac_master', 'evening',
                 '25', 'manual_owner_api', 'owner_1', 'primary_bearer', 1780000200.0,
                 'updated', 'SENSITIVE_2', NULL, NULL, 'active', NULL, 1780000200.0)
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)
        app = _setup_app(tmp_path, monkeypatch, mem)
        changes_before = mem._conn.total_changes

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            # 1. Conflicts: filter, both sides, redaction, invalid filter
            rc = await ing_client.get("/memory/conflicts?status=open&limit=1&offset=0")
            assert rc.status_code == 200
            bc = rc.json()
            assert bc["total"] == 1 and bc["items"][0]["conflict_id"] == "cnf_1"
            assert bc["items"][0]["left"]["layer"] == "semantic_habit"
            assert bc["items"][0]["right"]["layer"] == "owner_assertion"
            assert "sk-secret-1234567890" not in bc["items"][0]["right"]["provenance"]
            assert "secret_tok_999999" not in bc["items"][0]["resolution_note"]
            assert (await ing_client.get("/memory/conflicts?status=bad")).status_code == 400
            assert (await ing_client.get("/memory/conflicts?limit=0")).status_code == 400

            # 2. Drift events: no raw evidence_json, sanitized evidence, redaction
            rd = await ing_client.get("/memory/drift-events?status=pending_owner_review")
            assert rd.status_code == 200
            bd = rd.json()
            assert bd["total"] == 1
            d_item = bd["items"][0]
            assert "evidence_json" not in d_item
            assert d_item["evidence"] == [{"first_day": "2026-05-01", "last_day": "2026-05-10", "days": 8, "total_days": 10}]
            assert "sk-secret-1234567890" not in d_item["baseline_provenance"]
            assert "sk-secret-1234567890" not in d_item["resolution_reason"]
            assert (await ing_client.get("/memory/drift-events?status=bad")).status_code == 400

            # 3. Assertions: pagination, filters, no raw_utterance_summary
            ra = await ing_client.get("/memory/assertions?entity_id=climate.ac_master&limit=1&offset=1")
            assert ra.status_code == 200
            ba = ra.json()
            assert ba["total"] == 2 and ba["has_more"] is False
            a_item = ba["items"][0]
            assert a_item["assertion_id"] == "ast_1"
            assert "raw_utterance_summary" not in a_item
            assert "secret_tok_999999" not in a_item["reason"]
            assert (await ing_client.get("/memory/assertions?status=bad")).status_code == 400

            # 4. Supersession history ordering (chronological ASC)
            rh = await ing_client.get("/memory/assertions/ac_master_temp/history")
            assert rh.status_code == 200
            bh = rh.json()
            assert bh["count"] == 2
            assert [x["assertion_id"] for x in bh["items"]] == ["ast_1", "ast_2"]
            assert bh["items"][0]["status"] == "superseded"
            assert bh["items"][0]["superseded_by"] == "ast_2"
            assert bh["items"][0]["provenance_source"] == "explicit_user_chat"
            assert bh["items"][1]["provenance_source"] == "manual_owner_api"

        # DB must remain strictly unchanged
        assert mem._conn.total_changes == changes_before
    finally:
        await mem.close()
