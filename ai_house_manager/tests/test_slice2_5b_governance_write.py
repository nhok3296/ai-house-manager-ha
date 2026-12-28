"""Slice 2.5B Tests — Human-Verified Governance Write APIs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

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
        "op-tok": {"role": "operator", "principal_id": "ha_op"},
        "svc-tok": {"role": "service_reader", "principal_id": "svc_ui"},
    }

    class _Sup:
        memory_engine = mem

    app.state.supervisor = _Sup()
    return app


@pytest.mark.asyncio
async def test_25b_rbac_and_anti_spoofing_all_four_apis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25b_rbac.db"))
    await mem.initialize()
    try:
        app = _setup_app(tmp_path, monkeypatch, mem)

        # Anonymous LAN & invalid token -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            for ep, payload in (
                ("/memory/conflicts/c1/resolve", {"resolution": "dismissed"}),
                ("/memory/drift-events/d1/resolve", {"action": "dismiss"}),
                ("/memory/assertions", {"assertion_key": "k1", "assertion_kind": "durable_preference", "desired_value": "25"}),
                ("/memory/assertions/k1/revoke", {"reason": "test"}),
            ):
                assert (await lan_client.post(ep, json=payload)).status_code == 401
                assert (
                    await lan_client.post(ep, json=payload, headers={"Authorization": "Bearer wrong"})
                ).status_code == 401

        # Service Principal (Ingress without owner Bearer, or svc-tok) & Human missing SCOPE_LESSONS_ADMIN -> 403
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            for hdrs in ({}, {"Authorization": "Bearer svc-tok"}, {"Authorization": "Bearer op-tok"}):
                assert (
                    await ing_client.post("/memory/conflicts/c1/resolve", json={"resolution": "dismissed"}, headers=hdrs)
                ).status_code == 403
                assert (
                    await ing_client.post("/memory/drift-events/d1/resolve", json={"action": "dismiss"}, headers=hdrs)
                ).status_code == 403
                assert (
                    await ing_client.post(
                        "/memory/assertions",
                        json={"assertion_key": "k1", "assertion_kind": "durable_preference", "desired_value": "25"},
                        headers=hdrs,
                    )
                ).status_code == 403
                assert (
                    await ing_client.post("/memory/assertions/k1/revoke", json={"reason": "x"}, headers=hdrs)
                ).status_code == 403

            # Spoofed fields rejected (422) even for valid Human Admin
            owner_hdr = {"Authorization": "Bearer owner-tok"}
            for ep, payload in (
                ("/memory/conflicts/c1/resolve", {"resolution": "dismissed", "resolved_by": "spoof"}),
                ("/memory/drift-events/d1/resolve", {"action": "dismiss", "human_id": "spoof"}),
                (
                    "/memory/assertions",
                    {
                        "assertion_key": "k1",
                        "assertion_kind": "durable_preference",
                        "desired_value": "25",
                        "provenance_source": "explicit_user_chat",
                    },
                ),
                ("/memory/assertions/k1/revoke", {"reason": "x", "user_id": "spoof"}),
            ):
                assert (await ing_client.post(ep, json=payload, headers=owner_hdr)).status_code == 422
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_25b_conflict_resolutions_concurrency_and_non_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25b_cnf.db"))
    await mem.initialize()
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO owner_assertions (
                    assertion_id, assertion_key, assertion_kind, entity_id,
                    desired_value, provenance_source, asserted_by, auth_method, asserted_at,
                    reason, status, updated_at
                ) VALUES
                ('ast_left', 'k_left', 'durable_preference', 'climate.ac_master',
                 '26', 'manual_owner_api', 'owner_1', 'primary_bearer', 1780000000.0, 'left', 'active', 1780000000.0),
                ('ast_right', 'k_right', 'durable_preference', 'climate.ac_master',
                 '24', 'manual_owner_api', 'owner_1', 'primary_bearer', 1780000000.0, 'right', 'active', 1780000000.0)
                """
            )
            for idx in range(1, 5):
                await tx_conn.execute(
                    """
                    INSERT INTO memory_conflicts (
                        conflict_id, conflict_key, entity_id, subject,
                        left_layer, left_id, left_value, left_provenance,
                        right_layer, right_id, right_value, right_provenance,
                        status, detected_at, updated_at
                    ) VALUES (?, ?, 'climate.ac_master', 'temp',
                              'owner_assertion', 'ast_left', '26', 'manual_owner_api',
                              'owner_assertion', 'ast_right', '24', 'manual_owner_api',
                              'open', 1780000100.0, 1780000100.0)
                    """,
                    (f"cnf_{idx}", f"ck_{idx}"),
                )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)
        app = _setup_app(tmp_path, monkeypatch, mem)
        owner_hdr = {"Authorization": "Bearer owner-tok"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # Validation for resolved_merged
            assert (
                await client.post("/memory/conflicts/cnf_3/resolve", json={"resolution": "resolved_merged"}, headers=owner_hdr)
            ).status_code == 400
            assert (
                await client.post(
                    "/memory/conflicts/cnf_3/resolve",
                    json={"resolution": "resolved_keep_left", "merged_value": "25"},
                    headers=owner_hdr,
                )
            ).status_code == 400

            # All 4 valid resolutions
            r1 = await client.post("/memory/conflicts/cnf_1/resolve", json={"resolution": "resolved_keep_left"}, headers=owner_hdr)
            assert r1.status_code == 200 and r1.json()["status"] == "resolved_keep_left"
            r2 = await client.post("/memory/conflicts/cnf_2/resolve", json={"resolution": "resolved_keep_right"}, headers=owner_hdr)
            assert r2.status_code == 200 and r2.json()["status"] == "resolved_keep_right"
            r3 = await client.post(
                "/memory/conflicts/cnf_3/resolve",
                json={"resolution": "resolved_merged", "merged_value": "25", "resolution_note": "balanced"},
                headers=owner_hdr,
            )
            assert r3.status_code == 200 and r3.json()["merged_value"] == "25"

            # Second resolve on cnf_1 -> 409
            assert (
                await client.post("/memory/conflicts/cnf_1/resolve", json={"resolution": "dismissed"}, headers=owner_hdr)
            ).status_code == 409

            # Concurrent resolve on cnf_4 -> exactly one 200 and one 409
            res_pair = await asyncio.gather(
                client.post("/memory/conflicts/cnf_4/resolve", json={"resolution": "dismissed"}, headers=owner_hdr),
                client.post("/memory/conflicts/cnf_4/resolve", json={"resolution": "resolved_keep_left"}, headers=owner_hdr),
            )
            codes = sorted(r.status_code for r in res_pair)
            assert codes == [200, 409]

            # Not found -> 404
            assert (
                await client.post("/memory/conflicts/missing/resolve", json={"resolution": "dismissed"}, headers=owner_hdr)
            ).status_code == 404

        # Verify keep_left / keep_right did NOT revoke or supersede either assertion
        async with mem._conn.execute(
            "SELECT assertion_id, status FROM owner_assertions WHERE assertion_id IN ('ast_left', 'ast_right')"
        ) as cur:
            statuses = {r[0]: r[1] for r in await cur.fetchall()}
        assert statuses == {"ast_left": "active", "ast_right": "active"}
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_25b_drift_resolve_assertions_protection_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25b_drift.db"))
    await mem.initialize()
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO semantic_memories (
                    mem_key, category, subject, content, source, provenance_source,
                    metadata_json, version, active, updated_at
                ) VALUES
                ('hab_1', 'learned_habit', 'climate.ac_master', '26C', 'behavioral_distill', 'behavioral_distill',
                 '{"preferred_state":"26"}', 1, 1, 1780000000.0),
                ('hab_2', 'learned_habit', 'fan.living', 'low', 'user_edited_habit', 'manual_owner_api',
                 '{"preferred_state":"low"}', 1, 1, 1780000000.0)
                """
            )
            await tx_conn.execute(
                """
                INSERT INTO reusable_lessons (
                    lesson_id, lesson_key, domain, entity_id, decision_type,
                    context_signature, lesson_text, status, confirmation_source,
                    created_at, last_confirmed_at, updated_at
                ) VALUES ('les_1', 'lk_1', 'climate', 'climate.ac_master', 'adjust_temp',
                          'evening', '26C', 'confirmed', 'explicit_user_confirm',
                          1780000000.0, 1780000000.0, 1780000000.0)
                """
            )
            await tx_conn.execute(
                """
                INSERT INTO habit_drift_events (
                    drift_id, drift_key, entity_id, domain, period, day_type, season,
                    baseline_ref_type, baseline_ref_id, baseline_provenance,
                    baseline_state, observed_state, status,
                    independent_days, sustained_span_days, dominance_ratio,
                    consistency_score, recent_baseline_days_7d, confidence,
                    evidence_json, created_at, updated_at
                ) VALUES
                ('drf_acc', 'dk_acc', 'climate.ac_master', 'climate', 'evening', 'weekday', 'hot',
                 'semantic_habit', 'hab_1', 'behavioral_distill', '26', '25', 'pending_owner_review',
                 8, 10, 0.8, 0.8, 0, 0.82, '[]', 1780000100.0, 1780000100.0),
                ('drf_dis', 'dk_dis', 'fan.living', 'fan', 'daytime', 'weekday', 'hot',
                 'semantic_habit', 'hab_2', 'user_edited_habit', 'low', 'high', 'pending_owner_review',
                 7, 8, 0.8, 0.8, 0, 0.81, '[]', 1780000100.0, 1780000100.0),
                ('drf_rb', 'dk_rb', 'climate.ac_master', 'climate', 'daytime', 'weekday', 'hot',
                 'semantic_habit', 'hab_1', 'behavioral_distill', '26', '24', 'pending_owner_review',
                 7, 8, 0.8, 0.8, 0, 0.81, '[]', 1780000100.0, 1780000100.0)
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)
        app = _setup_app(tmp_path, monkeypatch, mem)
        owner_hdr = {"Authorization": "Bearer owner-tok"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # 1. Drift accept updates semantic_memories + drift state atomically
            ra = await client.post("/memory/drift-events/drf_acc/resolve", json={"action": "accept", "reason": "ok"}, headers=owner_hdr)
            assert ra.status_code == 200 and ra.json()["status"] == "accepted"
            async with mem._conn.execute("SELECT source, provenance_source, version, metadata_json FROM semantic_memories WHERE mem_key='hab_1'") as cur:
                row = await cur.fetchone()
            assert row[0] == "user_edited_habit" and row[1] == "manual_owner_api" and int(row[2]) == 2
            assert json.loads(row[3])["preferred_state"] == "25"

            # Re-resolve -> 409
            assert (
                await client.post("/memory/drift-events/drf_acc/resolve", json={"action": "dismiss"}, headers=owner_hdr)
            ).status_code == 409

            # 2. Drift dismiss sets cooldown and does NOT touch hab_2
            rd = await client.post("/memory/drift-events/drf_dis/resolve", json={"action": "dismiss", "reason": "keep"}, headers=owner_hdr)
            assert rd.status_code == 200 and rd.json()["status"] == "dismissed"
            async with mem._conn.execute("SELECT dismissed_cooldown_until FROM habit_drift_events WHERE drift_id='drf_dis'") as cur:
                assert (await cur.fetchone())[0] is not None

            # 3. Rollback on mid-transaction failure
            orig_execute = mem._conn.execute

            def _boom_on_drift_update(sql: str, *args: Any, **kwargs: Any) -> Any:
                if "UPDATE habit_drift_events" in sql and "SET status = 'accepted'" in sql:
                    raise RuntimeError("simulated_mid_tx_error")
                return orig_execute(sql, *args, **kwargs)

            with patch.object(mem._conn, "execute", side_effect=_boom_on_drift_update):
                rb_resp = await client.post("/memory/drift-events/drf_rb/resolve", json={"action": "accept"}, headers=owner_hdr)
                assert rb_resp.status_code == 500
                assert "simulated_mid_tx_error" not in rb_resp.text

            # Verify both semantic_memories (hab_1 version still 2) and drf_rb (still pending_owner_review) rolled back
            async with mem._conn.execute("SELECT version FROM semantic_memories WHERE mem_key='hab_1'") as cur:
                assert int((await cur.fetchone())[0]) == 2
            async with mem._conn.execute("SELECT status FROM habit_drift_events WHERE drift_id='drf_rb'") as cur:
                assert (await cur.fetchone())[0] == "pending_owner_review"

            # 4. Create assertions: TTL validation, all kinds, baseline_protection guard, revoke
            assert (
                await client.post(
                    "/memory/assertions",
                    json={"assertion_key": "k_tmp", "assertion_kind": "temporary_preference", "desired_value": "24", "ttl_sec": 90000},
                    headers=owner_hdr,
                )
            ).status_code == 400
            rc_tmp = await client.post(
                "/memory/assertions",
                json={"assertion_key": "k_tmp", "assertion_kind": "temporary_preference", "desired_value": "24", "ttl_sec": 3600},
                headers=owner_hdr,
            )
            assert rc_tmp.status_code == 201 and rc_tmp.json()["provenance_source"] == "manual_owner_api"

            rc_bp = await client.post(
                "/memory/assertions",
                json={
                    "assertion_key": "k_prot",
                    "assertion_kind": "baseline_protection",
                    "desired_value": "26",
                    "entity_id": "climate.ac_master",
                },
                headers=owner_hdr,
            )
            assert rc_bp.status_code == 201

            # Cannot bypass active baseline_protection with durable/temporary preference
            assert (
                await client.post(
                    "/memory/assertions",
                    json={"assertion_key": "k_prot", "assertion_kind": "durable_preference", "desired_value": "23"},
                    headers=owner_hdr,
                )
            ).status_code == 409

            # Confirmed lesson remains untouched
            async with mem._conn.execute("SELECT status FROM reusable_lessons WHERE lesson_id='les_1'") as cur:
                assert (await cur.fetchone())[0] == "confirmed"

            # Revoke assertion keeps history, second revoke -> 409
            rv1 = await client.post("/memory/assertions/k_tmp/revoke", json={"reason": "done"}, headers=owner_hdr)
            assert rv1.status_code == 200 and rv1.json()["revoked"] is True
            assert (
                await client.post("/memory/assertions/k_tmp/revoke", json={"reason": "again"}, headers=owner_hdr)
            ).status_code == 409
            async with mem._conn.execute("SELECT status FROM owner_assertions WHERE assertion_key='k_tmp'") as cur:
                assert (await cur.fetchone())[0] == "revoked"
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_25b_structured_merged_value_roundtrip_legacy_and_remaining_rollbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25b_merged.db"))
    await mem.initialize()
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO memory_conflicts (
                    conflict_id, conflict_key, entity_id, subject,
                    left_layer, left_id, left_value, left_provenance,
                    right_layer, right_id, right_value, right_provenance,
                    status, resolution_note, resolved_by, detected_at, updated_at, resolved_at
                ) VALUES
                ('cnf_m1', 'ck_m1', 'climate.ac_master', 'temp',
                 'semantic_habit', 'h1', '26', 'behavioral_distill',
                 'owner_assertion', 'a1', '24', 'manual_owner_api',
                 'open', NULL, NULL, 1780000100.0, 1780000100.0, NULL),
                ('cnf_m_rb', 'ck_m_rb', 'climate.ac_master', 'temp',
                 'semantic_habit', 'h1', '26', 'behavioral_distill',
                 'owner_assertion', 'a1', '24', 'manual_owner_api',
                 'open', NULL, NULL, 1780000100.0, 1780000100.0, NULL),
                ('cnf_legacy', 'ck_legacy', 'fan.living', 'speed',
                 'semantic_habit', 'h2', 'low', 'behavioral_distill',
                 'owner_assertion', 'a2', 'high', 'explicit_user_chat',
                 'resolved_merged', 'merged_value=legacy_text; "keep" plain', 'owner_1',
                 1780000050.0, 1780000050.0, 1780000050.0)
                """
            )
            await tx_conn.execute(
                """
                INSERT INTO owner_assertions (
                    assertion_id, assertion_key, assertion_kind, entity_id,
                    desired_value, provenance_source, asserted_by, auth_method, asserted_at,
                    reason, status, updated_at
                ) VALUES
                ('ast_act', 'k_rb_rev', 'durable_preference', 'climate.ac_master',
                 '26', 'manual_owner_api', 'owner_1', 'primary_bearer', 1780000000.0, 'init', 'active', 1780000000.0)
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)
        app = _setup_app(tmp_path, monkeypatch, mem)
        owner_hdr = {"Authorization": "Bearer owner-tok"}

        mv_tricky = '25°C — "ngủ êm"; merged_value=fake'
        note_tricky = 'Ghi chú tiếng Việt; "nháy" & merged_value=ignored'

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            # 1. Round-trip Unicode + delimiters + quotes + literal merged_value=
            r_post = await client.post(
                "/memory/conflicts/cnf_m1/resolve",
                json={
                    "resolution": "resolved_merged",
                    "merged_value": mv_tricky,
                    "resolution_note": note_tricky,
                },
                headers=owner_hdr,
            )
            assert r_post.status_code == 200
            bp = r_post.json()
            assert bp["merged_value"] == mv_tricky
            assert bp["resolution_note"] == note_tricky

            # 2. GET /memory/conflicts returns separate merged_value & resolution_note + preserves legacy
            r_get = await client.get("/memory/conflicts?status=resolved_merged", headers=owner_hdr)
            assert r_get.status_code == 200
            by_id = {it["conflict_id"]: it for it in r_get.json()["items"]}
            assert by_id["cnf_m1"]["merged_value"] == mv_tricky
            assert by_id["cnf_m1"]["resolution_note"] == note_tricky
            assert by_id["cnf_legacy"]["merged_value"] is None
            assert by_id["cnf_legacy"]["resolution_note"] == 'merged_value=legacy_text; "keep" plain'

            # 3. Rollback on resolve_conflict mid-tx error
            orig_execute = mem._conn.execute

            def _boom_conflict(sql: str, *args: Any, **kwargs: Any) -> Any:
                if "UPDATE memory_conflicts" in sql and "SET status =" in sql:
                    raise RuntimeError("boom_conflict_tx")
                return orig_execute(sql, *args, **kwargs)

            with patch.object(mem._conn, "execute", side_effect=_boom_conflict):
                rc_err = await client.post(
                    "/memory/conflicts/cnf_m_rb/resolve",
                    json={"resolution": "resolved_merged", "merged_value": "25"},
                    headers=owner_hdr,
                )
                assert rc_err.status_code == 500
            async with mem._conn.execute("SELECT status, resolution_note FROM memory_conflicts WHERE conflict_id='cnf_m_rb'") as cur:
                row_c = await cur.fetchone()
            assert row_c[0] == "open" and row_c[1] is None

            # 4. Rollback on create_assertion mid-tx error (after superseding prior row)
            def _boom_create(sql: str, *args: Any, **kwargs: Any) -> Any:
                if "INSERT INTO owner_assertions" in sql:
                    raise RuntimeError("boom_create_tx")
                return orig_execute(sql, *args, **kwargs)

            with patch.object(mem._conn, "execute", side_effect=_boom_create):
                ra_err = await client.post(
                    "/memory/assertions",
                    json={"assertion_key": "k_rb_rev", "assertion_kind": "durable_preference", "desired_value": "24"},
                    headers=owner_hdr,
                )
                assert ra_err.status_code == 500
            async with mem._conn.execute("SELECT status, superseded_by FROM owner_assertions WHERE assertion_id='ast_act'") as cur:
                row_a = await cur.fetchone()
            assert row_a[0] == "active" and row_a[1] is None

            # 5. Rollback on revoke_assertion_by_key mid-tx error
            def _boom_revoke(sql: str, *args: Any, **kwargs: Any) -> Any:
                if "UPDATE owner_assertions" in sql and "SET status = 'revoked'" in sql:
                    raise RuntimeError("boom_revoke_tx")
                return orig_execute(sql, *args, **kwargs)

            with patch.object(mem._conn, "execute", side_effect=_boom_revoke):
                rr_err = await client.post(
                    "/memory/assertions/k_rb_rev/revoke",
                    json={"reason": "cancel"},
                    headers=owner_hdr,
                )
                assert rr_err.status_code == 500
            async with mem._conn.execute("SELECT status, reason FROM owner_assertions WHERE assertion_id='ast_act'") as cur:
                row_r = await cur.fetchone()
            assert row_r[0] == "active" and row_r[1] == "init"
    finally:
        await mem.close()
