"""Slice 2.4D-B Tests — Read-Only Memory Lifecycle Dashboard Panel."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from house_manager.main import create_app

ADDON_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ADDON_ROOT / "src" / "house_manager" / "gui" / "web" / "index.html"


@pytest.mark.asyncio
async def test_24db_dashboard_serves_readonly_lifecycle_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("house_profile.yaml", "policies.yaml", "settings.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")

    app = create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/")
        assert resp.status_code == 200
        html = resp.text

    # 1. Panel inside view-vision + 7-column mobile nav preserved
    assert 'id="view-memory_lifecycle"' in html
    nav_count = len(re.findall(r'<button class="nav-item[^"]*" data-view="', html))
    assert nav_count == 7
    assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html

    # 2. All 5 required sections present in Vietnamese
    for marker in (
        "A. Trạng thái Runtime",
        "B. Hàng đợi Ingest Hành vi",
        "C. Tổng quan Database",
        "D. Lịch sử Chạy Vòng đời (Runs)",
        "E. Danh sách Tháng Rollup",
    ):
        assert marker in html

    # 3. Only the 3 approved GET endpoints are used; polling >= 30s; no mutating methods in lifecycle script
    ml_script_idx = html.index("// Read-Only Memory Lifecycle Observability (Slice 2.4D-B)")
    ml_script = html[ml_script_idx:]
    assert "/memory/lifecycle/status" in ml_script
    assert "/memory/lifecycle/runs" in ml_script
    assert "/memory/lifecycle/months" in ml_script
    assert "30000" in html

    for forbidden in ("'POST'", '"POST"', "'PUT'", '"PUT"', "'PATCH'", '"PATCH"', "'DELETE'", '"DELETE"'):
        assert forbidden not in ml_script

    # 4. No Admin Action buttons or raw checksum/summary_json exposure in lifecycle panel
    panel_start = html.index('id="view-memory_lifecycle"')
    panel_end = html.index("<!-- VIEW 3B: BUTLER UTILITIES -->")
    panel_html = html[panel_start:panel_end]
    for forbidden_btn in ("Tick Now", "Seal Now", "Purge Now", "Consolidate", "Enable Lifecycle"):
        assert forbidden_btn.lower() not in panel_html.lower()
    assert "summary_json" not in ml_script
    assert "rollup_checksum" not in ml_script
    assert "source_daily_checksum" not in ml_script
    assert "has_checksum" in ml_script
    assert "Đang tắt (Disabled)" in ml_script
    assert "Chưa từng chạy" in ml_script
    assert "Lỗi một phần" in ml_script
