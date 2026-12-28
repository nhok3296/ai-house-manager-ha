"""Phase E & F — Family Intelligence Isolation & Natural Multi-Step Interaction Tests."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from house_manager.api import routes as api_routes
from house_manager.api.cognitive_routes import (
    AuthPrincipal,
    SCOPE_LESSONS_ADMIN,
    SCOPE_PROCESS,
    SCOPE_READ,
)
from house_manager.engines.conversation_task_tracker import ConversationTaskTracker
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


@pytest.mark.asyncio
async def test_phase_ef_family_isolation_and_task_tracker(tmp_path, monkeypatch) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    await mem.initialize()
    await sup.family_intelligence.initialize()

    human_a = AuthPrincipal(
        principal_id="owner_a",
        role="owner_admin",
        scopes=frozenset({SCOPE_READ, SCOPE_PROCESS, SCOPE_LESSONS_ADMIN}),
        auth_method="session_cookie",
        principal_kind="human",
        human_verified=True,
        human_id="owner_a",
    )
    human_b = AuthPrincipal(
        principal_id="owner_b",
        role="owner_member",
        scopes=frozenset({SCOPE_READ, SCOPE_PROCESS}),
        auth_method="session_cookie",
        principal_kind="human",
        human_verified=True,
        human_id="owner_b",
    )
    service_p = AuthPrincipal(
        principal_id="svc_bot",
        role="service",
        scopes=frozenset({SCOPE_READ, SCOPE_PROCESS}),
        auth_method="service_token",
        principal_kind="service",
        service_verified=True,
        human_verified=False,
    )

    # 1. Human A creates shared_family and personal items
    shared = await sup.family_intelligence.create_item(
        human_a, visibility="shared_family", category="schedule", title="Ăn tối 19:00"
    )
    priv_a = await sup.family_intelligence.create_item(
        human_a, visibility="personal", category="note", title="Nhắc riêng chủ nhà A"
    )
    assert shared["visibility"] == "shared_family"
    assert priv_a["member_id"] == "owner_a"

    # 2. Service Principal cannot create items and cannot read personal items
    with pytest.raises(PermissionError):
        await sup.family_intelligence.create_item(
            service_p, visibility="shared_family", category="note", title="Spoof"
        )
    svc_list = await sup.family_intelligence.list_items(service_p)
    assert svc_list["scope_applied"] == "shared_family_only"
    assert [i["title"] for i in svc_list["items"]] == ["Ăn tối 19:00"]

    # 3. Human B sees shared_family but NEVER Human A's personal item
    b_list = await sup.family_intelligence.list_items(human_b)
    assert [i["title"] for i in b_list["items"]] == ["Ăn tối 19:00"]

    # 4. Human A sees both shared_family and own personal item
    a_list = await sup.family_intelligence.list_items(human_a)
    assert len(a_list["items"]) == 2

    # 5. API routes enforce RBAC & server-side isolation
    app = FastAPI()
    app.include_router(api_routes.router)
    app.state.supervisor = sup
    active_principal = {"p": service_p}
    # Override the Depends(_require_scope(SCOPE_READ)) dependency object
    for route in api_routes.router.routes:
        if getattr(route, "path", "") in ("/family/items",):
            for dep in route.dependant.dependencies:
                app.dependency_overrides[dep.call] = lambda: active_principal["p"]
    client = TestClient(app)

    r_svc_post = client.post("/family/items", json={"visibility": "shared_family", "category": "note", "title": "Bot try"})
    assert r_svc_post.status_code == 403
    r_svc_get = client.get("/family/items")
    assert r_svc_get.status_code == 200
    assert [i["title"] for i in r_svc_get.json()["items"]] == ["Ăn tối 19:00"]

    active_principal["p"] = human_b
    r_b_get = client.get("/family/items")
    assert r_b_get.status_code == 200
    assert [i["title"] for i in r_b_get.json()["items"]] == ["Ăn tối 19:00"]

    # 6. ConversationTaskTracker: multi-step, no re-asking known slots, honest verification
    tracker = ConversationTaskTracker()
    t1 = tracker.start_or_update_task(
        "sess_1",
        intent="set_ac_schedule",
        known_slots={"room": "phòng ngủ"},
        missing_slots=["room", "temperature", "time"],
        total_steps=2,
    )
    assert t1["status"] == "awaiting_clarification"
    assert t1["missing_slots"] == ["temperature", "time"]
    prompt = tracker.build_clarification_prompt("sess_1")
    assert prompt is not None and "phòng ngủ" in prompt and "temperature" in prompt

    t2 = tracker.start_or_update_task(
        "sess_1",
        intent="set_ac_schedule",
        known_slots={"temperature": 26, "time": "22:00"},
    )
    assert t2["status"] == "in_progress"
    assert t2["missing_slots"] == []

    t3 = tracker.record_step_outcome("sess_1", step_ok=True, verified=False)
    assert t3["status"] == "in_progress"
    t4 = tracker.record_step_outcome("sess_1", step_ok=True, verified=True)
    assert t4["status"] == "completed_verified"
    assert t4["verified_completion"] is True

    # Honest insufficient_data / failure reporting
    tracker.start_or_update_task("sess_2", intent="diagnose_inverter", total_steps=1)
    t_ins = tracker.record_step_outcome("sess_2", step_ok=False, insufficient_data=True, failure_reason="missing_grid_telemetry")
    assert t_ins["status"] == "insufficient_data"
    assert t_ins["verified_completion"] is False

    await mem.close()
