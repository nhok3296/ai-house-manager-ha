"""Slice 2.5C Tests — Governance Capabilities & Dashboard Panel."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from house_manager.engines.memory_engine import MemoryEngine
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
        "svc-tok": {"role": "service_reader", "principal_id": "svc_ui", "principal_kind": "service"},
    }

    class _Sup:
        memory_engine = mem

    app.state.supervisor = _Sup()
    return app


@pytest.mark.asyncio
async def test_25c_capabilities_rbac_anti_spoofing_and_readonly_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25c_cap.db"))
    await mem.initialize()
    try:
        app = _setup_app(tmp_path, monkeypatch, mem)
        changes_before = mem._conn.total_changes

        # Anonymous LAN & invalid token -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            assert (await lan_client.get("/memory/governance/capabilities")).status_code == 401
            assert (
                await lan_client.get(
                    "/memory/governance/capabilities",
                    headers={"Authorization": "Bearer wrong-tok"},
                )
            ).status_code == 401

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            # Service Principal (Ingress without owner Bearer, and svc-tok) -> 200 + can_write=False
            for hdrs in (
                {},
                {"Authorization": "Bearer svc-tok", "X-User-Id": "owner", "X-Human-Verified": "true"},
            ):
                r_svc = await ing_client.get(
                    "/memory/governance/capabilities?can_write=true&role=admin",
                    headers=hdrs,
                )
                assert r_svc.status_code == 200
                body = r_svc.json()
                assert body["can_write"] is False
                assert body["mode"] == "read_only"
                assert body["reason"] == "service_principal_read_only"
                assert "human_id" not in body and "token" not in body

            # Human missing SCOPE_LESSONS_ADMIN (reader-tok, op-tok) -> 200 + can_write=False
            for tok in ("reader-tok", "op-tok"):
                r_op = await ing_client.get(
                    "/memory/governance/capabilities",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                assert r_op.status_code == 200
                body_op = r_op.json()
                assert body_op["can_write"] is False
                assert body_op["mode"] == "read_only"
                assert body_op["reason"] == "missing_lessons_admin_scope"

            # Human Admin (owner-tok) -> 200 + can_write=True
            r_adm = await ing_client.get(
                "/memory/governance/capabilities",
                headers={"Authorization": "Bearer owner-tok"},
            )
            assert r_adm.status_code == 200
            body_adm = r_adm.json()
            assert body_adm["can_write"] is True
            assert body_adm["mode"] == "human_admin"
            assert body_adm["reason"] is None

            # Mutating methods on capabilities -> 405
            for method in ("post", "put", "patch", "delete"):
                assert (await getattr(ing_client, method)("/memory/governance/capabilities")).status_code == 405

        assert mem._conn.total_changes == changes_before
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_25c_dashboard_governance_panel_contract_xss_and_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "gov25c_ui.db"))
    await mem.initialize()
    try:
        app = _setup_app(tmp_path, monkeypatch, mem)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as client:
            resp = await client.get("/")
            assert resp.status_code == 200
            html = resp.text

        # 1. Governance panel inside #view-vision, 7-column mobile nav & lifecycle preserved
        vision_start = html.index('id="view-vision"')
        vision_end = html.index("<!-- VIEW 3B: BUTLER UTILITIES -->")
        vision_html = html[vision_start:vision_end]
        assert 'id="view-memory_lifecycle"' in vision_html
        assert 'id="view-memory_governance"' in vision_html
        assert len(re.findall(r'<button class="nav-item[^"]*" data-view="', html)) == 7
        assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html

        # 2. All 3 governance areas present
        for marker in (
            "A. Xung đột Trí nhớ (Memory Conflicts)",
            "B. Trôi dạt Thói quen (Habit Drift)",
            "C. Khẳng định Chủ nhà (Owner Assertions)",
        ):
            assert marker in vision_html

        # 3. Script contract: APIs, read-only fallback, 403 -> read-only, XSS escaping, on-demand history, single 30s poll
        mg_idx = html.index("// Memory Governance Panel (Phase 2.5C)")
        ml_idx = html.index("// Read-Only Memory Lifecycle Observability (Slice 2.4D-B)")
        mg_script = html[mg_idx:ml_idx]
        for api_path in (
            "/memory/governance/capabilities",
            "/memory/conflicts",
            "/memory/drift-events",
            "/memory/assertions",
            "/history",
            "/resolve",
            "/revoke",
        ):
            assert api_path in mg_script

        # No client-spoofed provenance/identity fields sent in POST bodies
        for forbidden_key in ('"asserted_by"', '"resolved_by"', '"provenance_source"', '"human_id"', '"user_id"'):
            assert forbidden_key not in mg_script

        # Read-only on capabilities error & 403 downgrade
        assert "capabilities_error" in mg_script
        assert "forbidden_403" in mg_script
        assert "st === 403" in mg_script

        # XSS escaping & no raw evidence_json
        assert "evidence_json" not in mg_script
        assert "esc(it.entity_id" in mg_script
        assert "esc(it.desired_value)" in mg_script
        assert "esc(it.merged_value)" in mg_script
        assert "esc(it.resolution_note)" in mg_script

        # On-demand history & single polling check tied to view-vision + !document.hidden
        assert "mg-ast-hist" in mg_script
        assert "refreshMemoryGovernance(false);" in html
        assert html.count("setInterval(") == 2  # existing 5s pollAll + existing 30s vision poll
    finally:
        await mem.close()
