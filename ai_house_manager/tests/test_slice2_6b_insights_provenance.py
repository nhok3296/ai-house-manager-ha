"""Slice 2.6B Tests — /ai/insights & #learned-prefs-box Provenance Alignment."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.engines.sqlite_conn import require_active_tx, run_tx_retry
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor

ADDON_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_26b_ai_insights_tiered_provenance_redaction_and_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            # 1. Active owner assertion (Tier 1)
            await tx_conn.execute(
                """
                INSERT INTO owner_assertions (
                    assertion_id, assertion_key, assertion_kind, entity_id,
                    desired_value, provenance_source, asserted_by, auth_method, asserted_at,
                    reason, status, updated_at
                ) VALUES (
                    'ast_26b', 'k_26b', 'durable_preference', 'climate.ac_master',
                    '25C', 'manual_owner_api', 'owner_1', 'primary_bearer', 1780000100.0,
                    'owner set', 'active', 1780000100.0
                )
                """
            )
            # 2. Confirmed lesson (Tier 2)
            await tx_conn.execute(
                """
                INSERT INTO reusable_lessons (
                    lesson_id, lesson_key, domain, entity_id, decision_type,
                    context_signature, lesson_text, status, confirmation_source,
                    created_at, last_confirmed_at, updated_at
                ) VALUES (
                    'les_26b', 'lk_26b', 'climate', 'climate.ac_master', 'adjust_temp',
                    'evening', '26C confirmed', 'confirmed', 'explicit_user_confirm',
                    1780000000.0, 1780000050.0, 1780000050.0
                )
                """
            )
            # 3. Legacy memory with provenance_source IS NULL (Tier 4 - must NOT be upgraded)
            await tx_conn.execute(
                """
                INSERT INTO semantic_memories (
                    mem_key, category, subject, content, source, provenance_source,
                    metadata_json, version, active, updated_at
                ) VALUES (
                    'leg_26b', 'learned_habit', 'fan.living', 'legacy_low sk-secret-1234567890',
                    'system', NULL, '{}', 1, 1, 1780000000.0
                )
                """
            )
            # 4. Behavioral seasonal aggregate (Tier 3 - unconfirmed clean_vote evidence)
            await tx_conn.execute(
                """
                INSERT INTO behavioral_seasonal_aggregates (
                    agg_key, year_month, entity_id, domain, period, day_type, season,
                    state_value, provenance_source, independent_days_count, raw_events_count,
                    first_logical_day, last_logical_day, updated_at
                ) VALUES (
                    'agg_26b', '2026-12', 'light.kitchen', 'light', 'evening', 'weekday', 'summer_hot',
                    'on', 'user_manual_confirmed', 5, 7, '2026-12-01', '2026-12-10', 1780000100.0
                )
                """
            )
            # 5. Open conflict with secret in note/value
            await tx_conn.execute(
                """
                INSERT INTO memory_conflicts (
                    conflict_id, conflict_key, entity_id, subject,
                    left_layer, left_id, left_value, left_provenance,
                    right_layer, right_id, right_value, right_provenance,
                    status, resolution_note, detected_at, updated_at
                ) VALUES (
                    'cnf_26b', 'ck_26b', 'climate.ac_master', 'temp',
                    'semantic_habit', 'h1', '26', 'behavioral_distill',
                    'owner_assertion', 'ast_26b', '25 Bearer secret_tok_999999', 'manual_owner_api',
                    'open', NULL, 1780000100.0, 1780000100.0
                )
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        changes_before = mem._conn.total_changes

        # Anonymous LAN -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            assert (await lan_client.get("/ai/insights")).status_code == 401

        # Authorized Ingress -> 200 with tiered memory_context + legacy compatibility
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            resp = await ing_client.get("/ai/insights")
            assert resp.status_code == 200
            data = resp.json()

            # Backwards-compatible keys preserved
            assert "learned_preferences" in data
            assert "recent_overrides" in data
            assert "ai_status" in data

            mc = data["memory_context"]
            assert len(mc["active_owner_assertions"]) >= 1
            assert len(mc["verified_habits_and_lessons"]) >= 1
            assert len(mc["behavioral_clean_evidence"]) >= 1
            assert len(mc["legacy_memories"]) >= 1
            assert len(mc["open_conflicts"]) == 1

            # Confirmed lesson not mixed with behavioral evidence; legacy NULL stays in legacy_memories
            assert all(x["provenance_source"] != "user_manual_confirmed" for x in mc["verified_habits_and_lessons"])
            assert any(
                x.get("freshness") == "legacy_unverified" and x.get("provenance_tier") == 4
                for x in mc["legacy_memories"]
            )
            assert all(x.get("freshness") != "legacy_unverified" for x in mc["verified_habits_and_lessons"])
            async with mem._conn.execute("SELECT provenance_source FROM semantic_memories WHERE mem_key='leg_26b'") as cur:
                assert (await cur.fetchone())[0] is None

            # Redaction applied & DB untouched
            assert "sk-secret-1234567890" not in resp.text
            assert "secret_tok_999999" not in resp.text
            assert mem._conn.total_changes == changes_before
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()


@pytest.mark.asyncio
async def test_26b_ui_insights_provenance_xss_and_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/")
            assert resp.status_code == 200
            html = resp.text

        # All 5 Vietnamese provenance group labels & empty states present
        fn_start = html.index("async function loadAIInsights()")
        fn_end = html.index("// Interactive 2-Way AI Butler Chat")
        fn_code = html[fn_start:fn_end]
        for label in (
            "1. Khẳng định chủ nhà",
            "2. Thói quen và bài học đã xác nhận",
            "3. Behavioral evidence — chưa xác nhận",
            "4. Legacy memories — provenance chưa xác định",
            "5. Xung đột đang mở",
            "Chưa có khẳng định chủ nhà đang hiệu lực.",
            "Chưa có thói quen hoặc bài học đã xác nhận.",
            "Chưa có bằng chứng hành vi",
            "Không có dữ liệu legacy chưa rõ nguồn.",
            "Không có xung đột trí nhớ nào đang mở.",
        ):
            assert label in fn_code

        # XSS escaping via esc(...)
        assert "esc(title)" in fn_code
        assert "esc(label)" in fn_code
        assert "esc(content)" in fn_code

        # Governance & mobile 7-col nav preserved
        assert 'id="view-memory_governance"' in html
        assert len(re.findall(r'<button class="nav-item[^"]*" data-view="', html)) == 7
        assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
