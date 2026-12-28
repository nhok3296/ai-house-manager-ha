"""Phase 1.6 Hardening Tests — Reusable Lesson Confirmation Provenance.

Explicitly verifies all 12 mandatory hardening requirements:
1. Causal threshold met (>=3 occurrences across >=2 logical days) -> `causal_evidence`.
2. Owner confirms before threshold -> `manual_owner_api` (0 HA actions executed).
3. Direction A: Manual first -> causal threshold met later -> `manual_owner_and_causal_evidence`.
4. Direction B: Causal threshold first -> manual confirm later -> `manual_owner_and_causal_evidence`.
5. Causal merge NEVER overwrites homeowner's `confirmed_by`.
6. Causal merge NEVER overwrites homeowner's `manual_confirmed_at`.
7. Causal merge NEVER clears or overwrites homeowner's `confirmation_reason`.
8. Client spoofing provenance fields on confirm API -> HTTP 422.
9. Legacy `confirmed` rows migrated without provenance stay `NULL` (never fabricated as `causal_evidence`).
10. Repeated idempotent migration on legacy DB & real backup DB copy without data loss.
11. Owner CANNOT confirm `deactivated`, `superseded`, or `archived` lessons (409); `confirmation_source` filter works.
12. 200-lesson capacity filled with `confirmed` lessons NEVER sacrifices any confirmed lesson.
"""

from __future__ import annotations

import datetime
import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pytest

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.cognitive_storage import (
    CONFIRMATION_SOURCE_BOTH,
    CONFIRMATION_SOURCE_CAUSAL,
    CONFIRMATION_SOURCE_MANUAL,
)
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.notifier import ZaloNotifier
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.engines.self_evaluation import (
    CausalOverrideAnalyzer,
    SelfEvaluator,
    StateChangeSourceClassifier,
)
from house_manager.engines.supervisor import Supervisor
from house_manager.ha.rest_client import HARestClient
from house_manager.main import create_app

ADDON_ROOT = Path(__file__).resolve().parents[1]


def _ict_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    try:
        tz: datetime.tzinfo = ZoneInfo("Asia/Ho_Chi_Minh")
    except ZoneInfoNotFoundError:
        tz = datetime.timezone(datetime.timedelta(hours=7), "Asia/Ho_Chi_Minh")
    return datetime.datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()


class _DummyWS:
    connected = True
    reconnect_count = 0
    last_message_age_sec = 0.0
    _on_reconnect = None

    def stop(self) -> None:
        pass


async def _build_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_token: str = "owner_tok_hardening",
) -> tuple[Any, Supervisor, HARestClient, list[tuple[str, str, dict[str, Any]]], MemoryEngine]:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(exist_ok=True)
    for fname in ("settings.yaml", "policies.yaml", "house_profile.yaml"):
        (cfg_dir / fname).write_text((ADDON_ROOT / "config" / fname).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "p16_hardening.db"))
    monkeypatch.setenv("API_SECRET_TOKEN", api_token)

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.startswith("/api/services/"):
            dom, srv = request.url.path[len("/api/services/") :].split("/", 1)
            calls.append((dom, srv, json.loads(request.content.decode("utf-8") or "{}")))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"state": "off", "attributes": {}})

    cfg = AppConfig(base_dir=tmp_path)
    ha = HARestClient("http://ha.local:8123", "tok")
    ha._client = httpx.AsyncClient(base_url="http://ha.local:8123", transport=httpx.MockTransport(_handler))
    pe = PolicyEngine(cfg.policies)
    ctx = ContextEngine(house_profile=cfg.house_profile)
    gw = ActionGateway(ha, pe, ctx, verify_timeout_sec=0.3, verify_poll_interval_sec=0.02)
    mem = MemoryEngine(tmp_path / "p16_hardening.db")
    await mem.initialize()
    notifier = ZaloNotifier(ha, enabled=False)
    sup = Supervisor(cfg, ha, _DummyWS(), EventEngine(), ctx, AIBrain(), gw, mem, notifier=notifier)  # type: ignore[arg-type]
    sup._last_ha_sync_ok = True
    await sup.approval_queue.initialize()

    app = create_app()
    app.state.supervisor = sup
    app.state.cognitive_api_tokens = [
        {"token": "tok_reader_h", "principal_id": "reader_h", "role": "reader"},
        {"token": "tok_owner_named", "principal_id": "owner_nguyen", "role": "owner"},
    ]
    return app, sup, ha, calls, mem


async def _record_verified_override(
    mem: MemoryEngine,
    evl: SelfEvaluator,
    *,
    idx: int,
    entity_id: str,
    ts_val: float,
    before_state: str = "25.0°C",
    ai_after_state: str = "27.0°C",
    user_temp: float = 25.0,
) -> dict[str, Any]:
    eval_id = await mem.create_decision_evaluation(
        {
            "evaluation_id": f"eval_h_{entity_id}_{idx}",
            "trace_id": f"trc_h_{entity_id}_{idx}",
            "action_id": f"act_h_{entity_id}_{idx}",
            "entity_id": entity_id,
            "action_service": "climate.set_temperature",
            "decision_type": "climate_adjust",
            "command_origin": "ai_proactive",
            "trigger_source": "home_manager",
            "lifecycle_kind": "executed",
            "expected_state": ai_after_state,
            "rationale": "Tăng nhiệt độ tiết kiệm điện",
            "action_success": True,
            "verified": True,
            "verdict": "success",
            "ts": ts_val,
            "updated_at": ts_val,
        }
    )
    doc = await mem.get_decision_evaluation(eval_id)
    assert doc is not None
    return await evl.apply_delayed_override_reflection(
        mem,
        evaluation_doc=doc,
        entity_id=entity_id,
        new_state_obj={
            "state": "cool",
            "attributes": {"temperature": user_temp},
            "context": {"id": f"ctx_ov_{idx}", "parent_id": None, "user_id": "uid_nguyen"},
        },
        interaction_evidence={"channel": "lovelace_ui"},
        before_state=before_state,
        ai_after_state=ai_after_state,
        override_ts=ts_val + 60.0,
    )


# ----------------------------------------------------------------------
# Tests 1–7: Causal-Only, Manual-Only, Direction A, Direction B & Merge Preservation
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hardening_1_to_7_two_way_confirmation_provenance_and_merge_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, calls, mem = await _build_env(tmp_path, monkeypatch)
    clf = StateChangeSourceClassifier(human_user_ids={"uid_nguyen"})
    evl = SelfEvaluator(source_classifier=clf, causal_analyzer=CausalOverrideAnalyzer())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 51000)),
            base_url="http://testserver",
        ) as client:
            h_owner = {"Authorization": "Bearer tok_owner_named"}

            # --- Scenario 1: Causal threshold met (>=3 times across >=2 days) -> `causal_evidence` ---
            for idx, ts in enumerate(
                (
                    _ict_epoch(2026, 12, 10, 22, 0),
                    _ict_epoch(2026, 12, 10, 22, 40),
                    _ict_epoch(2026, 12, 11, 22, 15),
                ),
                start=1,
            ):
                out_c = await _record_verified_override(mem, evl, idx=idx, entity_id="climate.ac_causal", ts_val=ts)

            causal_id = out_c["lesson_outcome"]["lesson_id"]
            lsn_causal = await mem.get_reusable_lesson(causal_id)
            assert lsn_causal is not None
            assert lsn_causal["status"] == "confirmed"
            assert lsn_causal["confirmation_source"] == CONFIRMATION_SOURCE_CAUSAL
            assert lsn_causal["confirmed_by"] == "causal_override_analyzer"
            assert lsn_causal["manual_confirmed_at"] is None
            assert lsn_causal["evidence_threshold_met"] == 1
            assert lsn_causal["confirmation_reason"]

            # --- Scenario 4 (Direction B): Causal reached FIRST -> Owner confirms AFTER -> `manual_owner_and_causal_evidence` ---
            r_dir_b = await client.post(
                f"/cognitive/lessons/{causal_id}/confirm",
                json={"reason": "Chủ nhà đồng ý giữ 25°C phòng này"},
                headers=h_owner,
            )
            assert r_dir_b.status_code == 200
            body_b = r_dir_b.json()
            assert body_b["confirmation_source"] == CONFIRMATION_SOURCE_BOTH
            assert body_b["evidence_threshold_met"] == 1
            lsn_b = await mem.get_reusable_lesson(causal_id)
            assert lsn_b is not None
            assert lsn_b["confirmation_source"] == CONFIRMATION_SOURCE_BOTH
            assert lsn_b["confirmed_by"] == "owner_nguyen"
            assert lsn_b["manual_confirmed_at"] is not None
            assert lsn_b["confirmation_reason"] == "Chủ nhà đồng ý giữ 25°C phòng này"
            assert lsn_b["evidence_threshold_met"] == 1
            # Zero HA control actions executed on lesson confirm!
            assert len(calls) == 0

            # --- Scenario 2: Owner confirms BEFORE causal threshold -> `manual_owner_api` ---
            ov1 = await _record_verified_override(
                mem, evl, idx=10, entity_id="climate.ac_manual_first", ts_val=_ict_epoch(2026, 12, 12, 22, 0)
            )
            man_id = ov1["lesson_outcome"]["lesson_id"]
            cand_before = await mem.get_reusable_lesson(man_id)
            assert cand_before is not None and cand_before["status"] == "candidate"
            assert cand_before["confirmation_source"] is None
            assert cand_before["evidence_threshold_met"] == 0

            manual_reason = "Phòng có trẻ nhỏ nên chủ nhà duyệt trước"
            r_man = await client.post(
                f"/cognitive/lessons/{man_id}/confirm",
                json={"reason": manual_reason},
                headers=h_owner,
            )
            assert r_man.status_code == 200
            lsn_man = await mem.get_reusable_lesson(man_id)
            assert lsn_man is not None
            assert lsn_man["status"] == "confirmed"
            assert lsn_man["confirmation_source"] == CONFIRMATION_SOURCE_MANUAL
            assert lsn_man["confirmed_by"] == "owner_nguyen"
            saved_manual_at = lsn_man["manual_confirmed_at"]
            assert saved_manual_at is not None and saved_manual_at > 0
            assert lsn_man["confirmation_reason"] == manual_reason
            assert lsn_man["evidence_threshold_met"] == 0
            assert len(calls) == 0

            # --- Scenarios 3, 5, 6, 7 (Direction A): Manual first -> Causal merges later ---
            # Override #2 on SAME Day 1 (count=2, days=1 -> threshold NOT yet met!)
            await _record_verified_override(
                mem, evl, idx=11, entity_id="climate.ac_manual_first", ts_val=_ict_epoch(2026, 12, 12, 22, 45)
            )
            lsn_mid = await mem.get_reusable_lesson(man_id)
            assert lsn_mid is not None
            assert lsn_mid["evidence_count"] == 2 and lsn_mid["total_distinct_days"] == 1
            # MUST still be manual_owner_api (threshold NOT yet met) and preserve ALL manual audit fields!
            assert lsn_mid["confirmation_source"] == CONFIRMATION_SOURCE_MANUAL
            assert lsn_mid["evidence_threshold_met"] == 0
            assert lsn_mid["confirmed_by"] == "owner_nguyen"
            assert lsn_mid["manual_confirmed_at"] == saved_manual_at
            assert lsn_mid["confirmation_reason"] == manual_reason

            # Override #3 on Day 2 (count=3, days=2 -> threshold NOW met!)
            await _record_verified_override(
                mem, evl, idx=12, entity_id="climate.ac_manual_first", ts_val=_ict_epoch(2026, 12, 13, 22, 10)
            )
            lsn_both = await mem.get_reusable_lesson(man_id)
            assert lsn_both is not None
            assert lsn_both["evidence_count"] == 3 and lsn_both["total_distinct_days"] == 2
            assert lsn_both["confirmation_source"] == CONFIRMATION_SOURCE_BOTH
            assert lsn_both["evidence_threshold_met"] == 1
            # STRICT AUDIT PRESERVATION (Tests 5, 6, 7):
            assert lsn_both["confirmed_by"] == "owner_nguyen"
            assert lsn_both["manual_confirmed_at"] == saved_manual_at
            assert lsn_both["confirmation_reason"] == manual_reason

            # Override #4 on Day 3 -> continues merging evidence while NEVER losing manual audit fields!
            await _record_verified_override(
                mem, evl, idx=13, entity_id="climate.ac_manual_first", ts_val=_ict_epoch(2026, 12, 14, 22, 10)
            )
            lsn_both_4 = await mem.get_reusable_lesson(man_id)
            assert lsn_both_4 is not None
            assert lsn_both_4["evidence_count"] == 4 and lsn_both_4["total_distinct_days"] == 3
            assert lsn_both_4["confirmation_source"] == CONFIRMATION_SOURCE_BOTH
            assert lsn_both_4["confirmed_by"] == "owner_nguyen"
            assert lsn_both_4["manual_confirmed_at"] == saved_manual_at
            assert lsn_both_4["confirmation_reason"] == manual_reason
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# Tests 8 & 11: Client Spoofing -> 422, Invalid Status Confirm -> 409, Filter by confirmation_source
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hardening_8_and_11_api_spoofing_422_invalid_status_409_and_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, sup, ha, calls, mem = await _build_env(tmp_path, monkeypatch)
    try:
        # Seed lessons across every status & confirmation_source
        c_res = await mem.upsert_reusable_lesson(
            lesson_key="light:light.a:lighting_or_fan_off:day:c",
            domain="light",
            entity_id="light.a",
            decision_type="lighting_or_fan_off",
            context_signature="day:c",
            lesson_text="Candidate",
            status="candidate",
            evidence_threshold_met=False,
        )
        cau_res = await mem.upsert_reusable_lesson(
            lesson_key="light:light.b:lighting_or_fan_off:day:cau",
            domain="light",
            entity_id="light.b",
            decision_type="lighting_or_fan_off",
            context_signature="day:cau",
            lesson_text="Causal",
            status="confirmed",
            confirmation_source=CONFIRMATION_SOURCE_CAUSAL,
            confirmed_by="causal_override_analyzer",
            evidence_threshold_met=True,
        )
        leg_res = await mem.upsert_reusable_lesson(
            lesson_key="light:light.leg:lighting_or_fan_off:day:leg",
            domain="light",
            entity_id="light.leg",
            decision_type="lighting_or_fan_off",
            context_signature="day:leg",
            lesson_text="Legacy confirmed no provenance",
            status="confirmed",
        )
        bad_ids: dict[str, str] = {}
        for bad_st in ("deactivated", "superseded", "archived"):
            br = await mem.upsert_reusable_lesson(
                lesson_key=f"light:light.{bad_st}:lighting_or_fan_off:day:{bad_st}",
                domain="light",
                entity_id=f"light.{bad_st}",
                decision_type="lighting_or_fan_off",
                context_signature=bad_st,
                lesson_text=f"Status {bad_st}",
                status=bad_st,
            )
            bad_ids[bad_st] = br["lesson_id"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.50", 51001)),
            base_url="http://testserver",
        ) as client:
            h_owner = {"Authorization": "Bearer tok_owner_named"}
            h_reader = {"Authorization": "Bearer tok_reader_h"}

            # Test 8: Client spoofing provenance fields -> HTTP 422!
            for spoof_body in (
                {"reason": "ok", "confirmation_source": "causal_evidence"},
                {"reason": "ok", "confirmed_by": "causal_override_analyzer"},
                {"reason": "ok", "manual_confirmed_at": 12345.0},
                {"reason": "ok", "evidence_threshold_met": 1},
                {"reason": "ok", "status": "confirmed"},
            ):
                r_sp = await client.post(
                    f"/cognitive/lessons/{c_res['lesson_id']}/confirm",
                    json=spoof_body,
                    headers=h_owner,
                )
                assert r_sp.status_code == 422, f"Expected 422 for {spoof_body}, got {r_sp.status_code}"

            # Reader role STILL rejected with 403 even with valid body!
            r_r403 = await client.post(
                f"/cognitive/lessons/{c_res['lesson_id']}/confirm",
                json={"reason": "reader try"},
                headers=h_reader,
            )
            assert r_r403.status_code == 403

            # Test 11a: Owner CANNOT confirm deactivated, superseded, or archived lessons -> HTTP 409!
            for bad_st, bid in bad_ids.items():
                r_bad = await client.post(
                    f"/cognitive/lessons/{bid}/confirm",
                    json={"reason": "Try reopen invalid"},
                    headers=h_owner,
                )
                assert r_bad.status_code == 409, f"Expected 409 for {bad_st}, got {r_bad.status_code}"

            # Confirm candidate cleanly -> manual_owner_api
            r_ok = await client.post(
                f"/cognitive/lessons/{c_res['lesson_id']}/confirm",
                json={"reason": "Duyệt tay"},
                headers=h_owner,
            )
            assert r_ok.status_code == 200 and r_ok.json()["confirmation_source"] == CONFIRMATION_SOURCE_MANUAL

            # Test 11b: GET /cognitive/lessons?confirmation_source=... filtering + counts
            r_f_cau = (await client.get("/cognitive/lessons?confirmation_source=causal_evidence", headers=h_owner)).json()
            assert {i["lesson_id"] for i in r_f_cau["items"]} == {cau_res["lesson_id"]}

            r_f_man = (await client.get("/cognitive/lessons?confirmation_source=manual_owner_api", headers=h_owner)).json()
            assert {i["lesson_id"] for i in r_f_man["items"]} == {c_res["lesson_id"]}

            r_f_unk = (await client.get("/cognitive/lessons?status=confirmed&confirmation_source=unknown", headers=h_owner)).json()
            assert {i["lesson_id"] for i in r_f_unk["items"]} == {leg_res["lesson_id"]}
            assert r_f_unk["by_confirmation_source"]["causal_evidence"] == 1
            assert r_f_unk["by_confirmation_source"]["manual_owner_api"] == 1

            # Invalid confirmation_source query param -> HTTP 400
            assert (await client.get("/cognitive/lessons?confirmation_source=fake_src", headers=h_owner)).status_code == 400
            assert len(calls) == 0
    finally:
        await sup.stop()
        await ha.close()


# ----------------------------------------------------------------------
# Tests 9 & 10: Legacy Confirmed Rows Keep NULL Provenance + Repeated Idempotent Migration
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hardening_9_and_10_legacy_confirmed_null_provenance_and_repeated_migration(
    tmp_path: Path,
) -> None:
    # A) Construct an authentic pre-hardening SQLite DB (c65c4b9 reusable_lessons WITHOUT the 5 new columns)
    legacy_db = tmp_path / "legacy_pre_hardening.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE reusable_lessons (
            lesson_id TEXT PRIMARY KEY,
            lesson_key TEXT UNIQUE NOT NULL,
            domain TEXT NOT NULL,
            entity_id TEXT,
            decision_type TEXT NOT NULL,
            context_signature TEXT NOT NULL,
            lesson_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'candidate',
            confidence REAL NOT NULL DEFAULT 0.55,
            evidence_count INTEGER NOT NULL DEFAULT 1,
            contradiction_count INTEGER NOT NULL DEFAULT 0,
            total_distinct_days INTEGER NOT NULL DEFAULT 1,
            distinct_days_json TEXT NOT NULL DEFAULT '[]',
            evidence_digest_json TEXT NOT NULL DEFAULT '[]',
            historical_rollup_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL,
            last_confirmed_at REAL NOT NULL,
            last_used_at REAL,
            updated_at REAL NOT NULL,
            expires_at REAL,
            deactivated_reason TEXT,
            superseded_by TEXT
        );
        INSERT INTO reusable_lessons (
            lesson_id, lesson_key, domain, entity_id, decision_type, context_signature,
            lesson_text, status, confidence, evidence_count, contradiction_count,
            total_distinct_days, distinct_days_json, evidence_digest_json, historical_rollup_json,
            created_at, last_confirmed_at, last_used_at, updated_at, expires_at
        ) VALUES (
            'lsn_legacy_001', 'climate:climate.ac_old:climate_adjust:evening:26c',
            'climate', 'climate.ac_old', 'climate_adjust', 'evening:26c',
            'Legacy confirmed lesson without provenance', 'confirmed', 0.9, 5, 0,
            3, '["2026-12-01","2026-12-02","2026-12-03"]', '[]', '{}',
            1700000000.0, 1700000000.0, NULL, 1700000000.0, NULL
        );
        """
    )
    conn.commit()
    conn.close()

    # Run MemoryEngine.initialize() 3 times consecutively (idempotency + zero fabrication!)
    for _ in range(3):
        mem = MemoryEngine(legacy_db)
        await mem.initialize()
        leg = await mem.get_reusable_lesson("lsn_legacy_001")
        assert leg is not None
        assert leg["status"] == "confirmed"
        assert leg["lesson_text"] == "Legacy confirmed lesson without provenance"
        # CRITICAL Test 9: Legacy confirmed row MUST keep NULL provenance (NEVER fabricated!)
        assert leg["confirmation_source"] is None
        assert leg["confirmed_by"] is None
        assert leg["manual_confirmed_at"] is None
        assert leg["confirmation_reason"] is None
        assert leg["evidence_threshold_met"] is None
        integ = await mem.check_integrity()
        assert integ["ok"] is True
        await mem.close()

    # B) Run repeated idempotent migration on an isolated copy of the REAL backup DB
    live_db = ADDON_ROOT / "data" / "house_manager.db"
    if live_db.exists():
        copy_db = tmp_path / "real_backup_copy.db"
        shutil.copy2(live_db, copy_db)
        for _ in range(3):
            mem2 = MemoryEngine(copy_db)
            await mem2.initialize()
            aq = ApprovalQueue(mem2, None, None)
            await aq.initialize()
            await aq.recover_interrupted()
            await mem2.recover_interrupted_executions()
            assert mem2._conn is not None
            async with mem2._conn.execute("PRAGMA table_info(reusable_lessons)") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            assert {
                "confirmation_source",
                "confirmed_by",
                "manual_confirmed_at",
                "confirmation_reason",
                "evidence_threshold_met",
            }.issubset(cols)
            assert (await mem2.check_integrity())["ok"] is True
            await mem2.close()


# ----------------------------------------------------------------------
# Test 12: 200-Lesson Confirmed Cap Preserves 100% of Confirmed Lessons (All Provenance Types)
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hardening_12_cap_200_never_sacrifices_confirmed_lessons(tmp_path: Path) -> None:
    mem = MemoryEngine(tmp_path / "cap200_hardening.db")
    await mem.initialize()
    try:
        now = time.time()
        sources = (
            CONFIRMATION_SOURCE_CAUSAL,
            CONFIRMATION_SOURCE_MANUAL,
            CONFIRMATION_SOURCE_BOTH,
            None,  # legacy confirmed without provenance
        )
        for i in range(200):
            src = sources[i % len(sources)]
            res = await mem.upsert_reusable_lesson(
                lesson_key=f"light:light.dev_{i}:lighting_or_fan_off:day:k{i}",
                domain="light",
                entity_id=f"light.dev_{i}",
                decision_type="lighting_or_fan_off",
                context_signature=f"k{i}",
                lesson_text=f"Confirmed lesson #{i}",
                status="confirmed",
                confidence=0.85,
                now_ts=now,
                confirmation_source=src,
                confirmed_by=("owner_nguyen" if src in (CONFIRMATION_SOURCE_MANUAL, CONFIRMATION_SOURCE_BOTH) else ("causal_override_analyzer" if src == CONFIRMATION_SOURCE_CAUSAL else None)),
                manual_confirmed_at=(now if src in (CONFIRMATION_SOURCE_MANUAL, CONFIRMATION_SOURCE_BOTH) else None),
                evidence_threshold_met=(True if src in (CONFIRMATION_SOURCE_CAUSAL, CONFIRMATION_SOURCE_BOTH) else (False if src == CONFIRMATION_SOURCE_MANUAL else None)),
            )
            assert res["ok"] is True

        # 201st brand-new candidate MUST be rejected without sacrificing a single confirmed lesson!
        r_201 = await mem.upsert_reusable_lesson(
            lesson_key="climate:climate.ac_new_201:climate_adjust:evening:26c",
            domain="climate",
            entity_id="climate.ac_new_201",
            decision_type="climate_adjust",
            context_signature="evening:26c",
            lesson_text="Candidate #201",
            status="candidate",
            confidence=0.55,
            now_ts=now + 10.0,
            evidence_threshold_met=False,
        )
        assert r_201["ok"] is False
        assert r_201["rejected_capacity"] is True
        assert r_201["capacity_warning"] is True

        usable = await mem.get_usable_lessons(limit=250)
        assert len(usable) == 200
        counts = await mem.get_lesson_confirmation_source_counts()
        assert counts[CONFIRMATION_SOURCE_CAUSAL] == 50
        assert counts[CONFIRMATION_SOURCE_MANUAL] == 50
        assert counts[CONFIRMATION_SOURCE_BOTH] == 50
        assert counts["unknown"] == 50
    finally:
        await mem.close()
