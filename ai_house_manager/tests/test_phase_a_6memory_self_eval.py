"""Phase A Tests — 6-Layer Epistemic Memory Taxonomy & Self-Evaluation Governance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.engines.memory_context_adapter import get_6layer_memory_summary
from house_manager.engines.sqlite_conn import require_active_tx, run_tx_retry
from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_phase_a_6layer_epistemic_summary_and_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        # 1. Empty DB -> insufficient_data across layers, 0-LLM, 0-HA
        empty_sum = await get_6layer_memory_summary(mem._conn)
        for name in ("episodic", "semantic", "procedural", "preference", "temporal", "causal"):
            assert empty_sum["layers"][name]["status"] == "insufficient_data"

        # 2. Seed facts, inferences, legacy NULL provenance, and confirmed lessons
        async def _seed(tx_conn: Any) -> tuple[str, None]:
            require_active_tx(tx_conn)
            await tx_conn.execute(
                """
                INSERT INTO semantic_memories (
                    mem_key, category, subject, content, source, provenance_source,
                    metadata_json, version, active, updated_at
                ) VALUES
                ('leg_a', 'learned_habit', 'fan.living', 'low', 'system', NULL, '{}', 1, 1, 1780000000.0),
                ('usr_a', 'learned_habit', 'climate.ac_master', '25C', 'user_edited_habit', 'manual_owner_api', '{}', 1, 1, 1780000000.0)
                """
            )
            await tx_conn.execute(
                """
                INSERT INTO reusable_lessons (
                    lesson_id, lesson_key, domain, entity_id, decision_type,
                    context_signature, lesson_text, status, confirmation_source,
                    created_at, last_confirmed_at, updated_at
                ) VALUES (
                    'les_a', 'lk_a', 'climate', 'climate.ac_master', 'adjust_temp',
                    'evening', '25C confirmed', 'confirmed', 'explicit_user_confirm',
                    1780000000.0, 1780000000.0, 1780000000.0
                )
                """
            )
            return "commit", None

        await run_tx_retry(mem._conn, mem._write_lock, _seed)

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.supervisor = sup
        changes_before = mem._conn.total_changes

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/memory/6-layers")
            assert resp.status_code == 200
            body = resp.json()
            assert body["db_available"] is True
            assert body["layers"]["semantic"]["verified_count"] == 1
            assert body["layers"]["semantic"]["legacy_null_provenance_count"] == 1
            assert body["layers"]["procedural"]["confirmed_lessons_count"] == 1
            assert body["layers"]["temporal"]["epistemic_kind"] == "inference"
            assert body["layers"]["preference"]["epistemic_kind"] == "fact"

        # Legacy NULL provenance NOT backfilled; GET did not mutate DB
        assert mem._conn.total_changes == changes_before
        async with mem._conn.execute("SELECT provenance_source FROM semantic_memories WHERE mem_key='leg_a'") as cur:
            assert (await cur.fetchone())[0] is None
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
