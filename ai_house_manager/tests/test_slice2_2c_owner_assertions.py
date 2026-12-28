"""Slice 2.2C regression suite: owner assertions, TTL, supersession chain & conflict ledger."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path

import pytest

from house_manager.api.cognitive_routes import ROLE_SCOPES, AuthPrincipal
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.owner_assertions import (
    InvalidOwnerAssertionError,
    OwnerAssertionAuthError,
    OwnerAssertionEngine,
    OwnerAssertionInput,
)
from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ as VN_TZ


def _service_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="ha_ingress_service",
        role="service_reader",
        scopes=ROLE_SCOPES["service_reader"],
        auth_method="trusted_local_peer",
        principal_kind="service",
        service_verified=True,
        human_verified=False,
        human_id=None,
        human_role=None,
    )


def _operator_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="ha_op",
        role="operator",
        scopes=ROLE_SCOPES["operator"],
        auth_method="scoped_bearer",
        principal_kind="human",
        service_verified=False,
        human_verified=True,
        human_id="ha_op",
        human_role="operator",
    )


def _owner_principal() -> AuthPrincipal:
    return AuthPrincipal(
        principal_id="owner_ha_1",
        role="owner",
        scopes=ROLE_SCOPES["owner"],
        auth_method="primary_bearer",
        principal_kind="human",
        service_verified=False,
        human_verified=True,
        human_id="owner_ha_1",
        human_role="owner",
    )


@pytest.mark.asyncio
async def test_22c_authz_provenance_and_ttl_validation(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "oas_auth.db"))
    await mem.initialize()
    try:
        eng = OwnerAssertionEngine(mem._conn, asyncio.Lock())
        now_ts = datetime.datetime(2026, 7, 1, 20, 0, 0, tzinfo=VN_TZ).timestamp()

        # 1. Service Principal rejected for create and revoke
        with pytest.raises(OwnerAssertionAuthError):
            await eng.create_assertion(
                OwnerAssertionInput(
                    assertion_key="ac_master:evening",
                    assertion_kind="temporary_preference",
                    desired_value="26.0",
                    entity_id="climate.ac_master",
                    ttl_sec=3600.0,
                ),
                caller_principal=_service_principal(),
                now_ts=now_ts,
            )

        # 2. Operator cannot create durable_preference (requires SCOPE_LESSONS_ADMIN)
        with pytest.raises(OwnerAssertionAuthError):
            await eng.create_assertion(
                OwnerAssertionInput(
                    assertion_key="ac_master:evening",
                    assertion_kind="durable_preference",
                    desired_value="26.0",
                    entity_id="climate.ac_master",
                ),
                caller_principal=_operator_principal(),
                now_ts=now_ts,
            )

        # 3. Caller cannot spoof behavioral provenance_source
        with pytest.raises(InvalidOwnerAssertionError):
            await eng.create_assertion(
                OwnerAssertionInput(
                    assertion_key="ac_master:evening",
                    assertion_kind="durable_preference",
                    desired_value="26.0",
                    entity_id="climate.ac_master",
                ),
                caller_principal=_owner_principal(),
                provenance_source="user_manual_confirmed",
                now_ts=now_ts,
            )

        # 4. TTL boundaries: <=0, >86400, or missing on temporary_preference rejected; TTL on durable rejected
        for bad_ttl in (None, 0.0, -5.0, 86400.1):
            with pytest.raises(InvalidOwnerAssertionError):
                await eng.create_assertion(
                    OwnerAssertionInput(
                        assertion_key="temp_k",
                        assertion_kind="temporary_preference",
                        desired_value="25.0",
                        ttl_sec=bad_ttl,
                    ),
                    caller_principal=_owner_principal(),
                    now_ts=now_ts,
                )
        with pytest.raises(InvalidOwnerAssertionError):
            await eng.create_assertion(
                OwnerAssertionInput(
                    assertion_key="dur_k",
                    assertion_kind="durable_preference",
                    desired_value="26.0",
                    ttl_sec=3600.0,
                ),
                caller_principal=_owner_principal(),
                now_ts=now_ts,
            )

        # 5. Valid temporary_preference expires cleanly and loses retrieval effect
        r_tmp = await eng.create_assertion(
            OwnerAssertionInput(
                assertion_key="guest_ac",
                assertion_kind="temporary_preference",
                desired_value="25.0",
                entity_id="climate.ac_living",
                ttl_sec=1800.0,
            ),
            caller_principal=_operator_principal(),
            provenance_source="explicit_user_chat",
            now_ts=now_ts,
        )
        assert r_tmp["status"] == "created"
        assert len(await eng.get_active_assertions(now_ts=now_ts + 1799.0, entity_id="climate.ac_living")) == 1
        assert len(await eng.get_active_assertions(now_ts=now_ts + 1800.0, entity_id="climate.ac_living")) == 0

        sweep = await eng.expire_stale_temporary_assertions(now_ts=now_ts + 1800.0)
        assert sweep["expired_count"] == 1
    finally:
        await mem.close()


@pytest.mark.asyncio
async def test_22c_supersession_chain_conflict_ledger_and_revoke(tmp_path: Path) -> None:
    mem = MemoryEngine(db_path=str(tmp_path / "oas_sup.db"))
    await mem.initialize()
    try:
        eng = OwnerAssertionEngine(mem._conn, asyncio.Lock())
        t0 = datetime.datetime(2026, 7, 2, 20, 0, 0, tzinfo=VN_TZ).timestamp()

        # Seed a conflicting learned habit in semantic_memories
        await mem.upsert_semantic(
            key="habit:climate.ac_master:evening",
            category="learned_habit",
            subject="climate.ac_master",
            content="Habit 25.0°C",
            source="behavioral_distill",
            metadata={"preferred_state": "25.0°C", "period": "evening"},
        )

        # 1. Owner creates durable_preference -> opens conflict against habit
        r1 = await eng.create_assertion(
            OwnerAssertionInput(
                assertion_key="climate.ac_master:evening",
                assertion_kind="durable_preference",
                desired_value="27.0°C",
                entity_id="climate.ac_master",
                period="evening",
                reason="Prefer 27C",
            ),
            caller_principal=_owner_principal(),
            now_ts=t0,
        )
        assert r1["status"] == "created"
        assert len(r1["conflicts_logged"]) == 1
        open_conflicts = await eng.list_conflicts(status="open")
        assert len(open_conflicts) == 1
        assert open_conflicts[0]["left_value"] == "25.0°C"
        assert open_conflicts[0]["right_value"] == "27.0°C"

        # 2. Owner updates same key to baseline_protection '26.5°C' -> supersedes r1 & logs conflict history
        r2 = await eng.create_assertion(
            OwnerAssertionInput(
                assertion_key="climate.ac_master:evening",
                assertion_kind="baseline_protection",
                desired_value="26.5°C",
                entity_id="climate.ac_master",
                period="evening",
                reason="Updated preference",
            ),
            caller_principal=_owner_principal(),
            now_ts=t0 + 60.0,
        )
        assert r2["superseded_ids"] == [r1["assertion_id"]]

        chain = await eng.get_supersession_chain("climate.ac_master:evening")
        assert len(chain) == 2
        assert chain[0]["status"] == "superseded"
        assert chain[0]["superseded_by"] == r2["assertion_id"]
        assert chain[1]["status"] == "active"

        # All conflict history is preserved (1 open habit conflict + 1 resolved supersession conflict)
        all_conflicts = await eng.list_conflicts()
        assert len(all_conflicts) == 2

        # 3. Service Principal cannot revoke; Owner revokes r2 preserving audit row
        with pytest.raises(OwnerAssertionAuthError):
            await eng.revoke_assertion(r2["assertion_id"], caller_principal=_service_principal(), now_ts=t0 + 120.0)

        rev = await eng.revoke_assertion(
            r2["assertion_id"],
            caller_principal=_owner_principal(),
            now_ts=t0 + 120.0,
            reason="No longer needed",
        )
        assert rev["revoked"] is True
        assert await eng.get_active_assertions(now_ts=t0 + 120.0, assertion_key="climate.ac_master:evening") == []
        chain_after = await eng.get_supersession_chain("climate.ac_master:evening")
        assert chain_after[1]["status"] == "revoked"
    finally:
        await mem.close()
