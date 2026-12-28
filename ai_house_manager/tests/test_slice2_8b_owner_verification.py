"""Slice 2.8B Tests — Secure Owner Verification Workflow (API + UI)."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from house_manager.main import create_app
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor, _mk_state


@pytest.mark.asyncio
async def test_28b_owner_verification_api_rbac_and_ui_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sup, mem, ha = await _make_supervisor(tmp_path, monkeypatch)
    try:
        sup.config.settings["provenance"] = {"owner_ha_user_ids": []}
        sup.context_engine.load_all_states(
            [
                _mk_state(
                    "person.chu_nha",
                    "home",
                    attrs={"friendly_name": "Chủ nhà", "user_id": "ha_real_owner_uuid_999"},
                ),
                _mk_state(
                    "person.khach",
                    "not_home",
                    attrs={"friendly_name": "Khách", "user_id": "ha_guest_uuid_111"},
                ),
            ]
        )

        monkeypatch.setenv("API_SECRET_TOKEN", "owner-tok")
        app = create_app()
        app.state.cognitive_api_tokens = {
            "svc-tok": {"role": "service_reader", "principal_id": "svc_ui", "principal_kind": "service"},
            "op-tok": {"role": "operator", "principal_id": "ha_op"},
        }
        app.state.supervisor = sup

        # 1. Anonymous LAN -> 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 50000)),
            base_url="http://testserver",
        ) as lan_client:
            assert (await lan_client.get("/memory/owner-verification/candidates")).status_code == 401
            assert (
                await lan_client.post("/memory/owner-verification/verify", json={"person_entity_id": "person.chu_nha"})
            ).status_code == 401

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("172.30.32.2", 50000)),
            base_url="http://testserver",
        ) as ing_client:
            # 2. Candidates returns masked preview, never raw user_id
            r_cand = await ing_client.get("/memory/owner-verification/candidates")
            assert r_cand.status_code == 200
            assert "ha_real_owner_uuid_999" not in r_cand.text
            assert len(r_cand.json()["candidates"]) == 2
            assert r_cand.json()["owner_count"] == 0

            # 3. Service Principal & operator blocked -> 403
            for hdrs in ({}, {"Authorization": "Bearer svc-tok"}, {"Authorization": "Bearer op-tok"}):
                assert (
                    await ing_client.post(
                        "/memory/owner-verification/verify",
                        json={"person_entity_id": "person.chu_nha"},
                        headers=hdrs,
                    )
                ).status_code == 403

            owner_hdr = {"Authorization": "Bearer owner-tok"}

            # 4. Mismatch / unknown person rejected
            assert (
                await ing_client.post(
                    "/memory/owner-verification/verify",
                    json={"person_entity_id": "person.unknown"},
                    headers=owner_hdr,
                )
            ).status_code == 404
            assert (
                await ing_client.post(
                    "/memory/owner-verification/verify",
                    json={"person_entity_id": "person.chu_nha", "ha_user_id": "wrong_id"},
                    headers=owner_hdr,
                )
            ).status_code == 400

            # 5. Human Admin verifies person.chu_nha -> owner_count == 1, raw ID still not leaked
            sup.memory_lifecycle.enabled = True
            r_ver = await ing_client.post(
                "/memory/owner-verification/verify",
                json={"person_entity_id": "person.chu_nha", "persist": False},
                headers=owner_hdr,
            )
            assert r_ver.status_code == 200
            assert r_ver.json()["verified"] is True
            assert r_ver.json()["owner_count"] == 1
            assert r_ver.json()["preflight"]["status"] == "ready"
            assert "ha_real_owner_uuid_999" not in r_ver.text

            # 6. Human Admin removes owner -> owner_count == 0
            r_rem = await ing_client.post(
                "/memory/owner-verification/remove",
                json={"person_entity_id": "person.chu_nha", "persist": False},
                headers=owner_hdr,
            )
            assert r_rem.status_code == 200 and r_rem.json()["owner_count"] == 0

            # 7. UI includes Owner Verification card & keeps 7-column mobile nav
            r_ui = await ing_client.get("/")
            assert r_ui.status_code == 200
            html = r_ui.text
            assert 'id="mg-owner-verification-card"' in html
            assert "/memory/owner-verification/candidates" in html
            assert len(re.findall(r'<button class="nav-item[^"]*" data-view="', html)) == 7
            assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in html
    finally:
        await sup.stop()
        await ha.close()
        await mem.close()
