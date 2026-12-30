"""Full-Auto Production Readiness, Structured JSONL Logging & Safety Invariant Tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from house_manager.config import AppConfig
from house_manager.engines.audit_logger import StructuredAuditLogger, reset_correlation_id, set_correlation_id
from house_manager.engines.policy_engine import ProposedAction
from tests.test_slice2_4a_physical_ingest_hook import _make_supervisor


class _MockFullAutoHA:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.states: dict[str, dict[str, Any]] = {
            "light.kitchen": {"entity_id": "light.kitchen", "state": "on", "attributes": {}},
        }

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((domain, service, dict(data)))
        eid = str(data.get("entity_id") or "")
        if eid and service == "turn_off":
            self.states[eid] = {"entity_id": eid, "state": "off", "attributes": {}}
        return {"ok": True}

    async def get_state(self, entity_id: str) -> dict[str, Any] | None:
        return self.states.get(entity_id)


def test_production_settings_readonly_with_safe_defaults() -> None:
    """Việc 3: chế độ mặc định an toàn là readonly (bản cài sẵn giữ nguyên chế độ cũ)."""
    cfg_dir = Path(__file__).resolve().parents[1] / "config"
    cfg = AppConfig(base_dir=cfg_dir.parent)
    assert cfg.settings["app"]["default_mode"] == "readonly"
    assert cfg.settings["memory_lifecycle"]["enabled"] is False
    assert cfg.settings["provenance"]["owner_ha_user_ids"] == []
    forbidden = set(cfg.policies["safety_invariants"]["forbidden_domains"])
    assert {"modbus", "lock", "automation", "number", "alarm_control_panel"}.issubset(forbidden)


@pytest.mark.asyncio
async def test_full_auto_allowlist_executes_and_forbidden_blocked_with_correlation_logs(tmp_path: Path, monkeypatch: Any) -> None:
    sup, mem, _ = await _make_supervisor(tmp_path, monkeypatch)
    try:
        ha = _MockFullAutoHA()
        sup._runtime_mode = "full_auto"
        sup.action_gateway._ha = ha
        sup.context_engine.load_all_states(
            [
                {"entity_id": "light.kitchen", "state": "on", "attributes": {}},
                {"entity_id": "person.owner", "state": "home", "attributes": {}},
            ]
        )
        sup.autonomy_gate._is_ha_transport_connected = lambda **kw: True  # type: ignore[method-assign]

        tok = set_correlation_id("cor_fullauto_test_1")
        try:
            # 1. Normal allowlisted action executes directly without ApprovalQueue & logs VERIFIED
            act_ok = ProposedAction(
                domain="light",
                service="turn_off",
                entity_id="light.kitchen",
                reason="Tắt đèn bếp trống",
                manager="ai_proactive",
                expected_state="off",
            )
            res = await sup.autonomy_gate.dispatch(
                [act_ok],
                server_origin="ai_proactive",
                origin_grant=sup._ai_origin_grant,
                summary="Tắt đèn bếp",
                trace_id="trc_fullauto_1",
                mode="full_auto",
            )
            assert res["pending_approval"] is None
            assert res["exec_results"][0].allowed is True, res["exec_results"][0].policy_reason
            assert len(ha.calls) == 1
            assert res["exec_results"][0].verified is True

            # 2. Forbidden domains (modbus, lock, automation, number) MUST stay blocked in FULL_AUTO
            for dom, svc, eid in (
                ("modbus", "write_register", "sensor.inverter_soc"),
                ("lock", "unlock", "lock.front_door"),
                ("automation", "turn_off", "automation.an_toan_pin"),
                ("number", "set_value", "number.inverter_discharge_limit"),
            ):
                blk = await sup.autonomy_gate.dispatch(
                    [ProposedAction(domain=dom, service=svc, entity_id=eid, reason="test", manager="ai_proactive")],
                    server_origin="ai_proactive",
                    origin_grant=sup._ai_origin_grant,
                    summary="forbidden",
                    trace_id="trc_forbidden",
                    mode="full_auto",
                )
                assert blk["exec_results"][0].allowed is False

            # 3. Kill Switch freezes autonomy even in FULL_AUTO
            await sup.set_kill_switch(True)
            ks = await sup.autonomy_gate.dispatch(
                [act_ok],
                server_origin="ai_proactive",
                origin_grant=sup._ai_origin_grant,
                summary="killswitch",
                trace_id="trc_ks",
                mode="full_auto",
            )
            assert ks["exec_results"][0].allowed is False
        finally:
            reset_correlation_id(tok)

        # 4. Restart / query persistence of structured JSONL logs by correlation_id
        sup.audit_logger.close()
        restarted_logger = StructuredAuditLogger(sup.audit_logger.log_dir)
        events = restarted_logger.query_by_correlation("cor_fullauto_test_1")
        assert len(events) >= 3
        assert any(e["verification_status"] == "VERIFIED" for e in events)
        assert any(e["verification_status"] == "BLOCKED_SAFE" for e in events)
        restarted_logger.close()
    finally:
        await mem.close()


def test_structured_audit_logger_redacts_secrets_and_uses_fallback_on_failure(tmp_path: Path) -> None:
    al = StructuredAuditLogger(tmp_path)
    al.emit(
        event_type="test_secret",
        engine="TestEngine",
        stage="ACT",
        correlation_id="cor_secret_1",
        action={"domain": "notify", "service": "send", "data": {"token": "SUPER_SECRET_TOKEN_123", "password": "pw"}},
        verification_status="FAILED",
    )
    raw_text = al.log_file.read_text(encoding="utf-8")
    assert "SUPER_SECRET_TOKEN_123" not in raw_text

    # Force primary handler failure -> fallback file must capture record
    class _BrokenHandler:
        def emit(self, _rec: Any) -> None:
            raise OSError("disk full")

        def close(self) -> None:
            pass

    al.close()
    al._handler = _BrokenHandler()  # type: ignore[assignment]
    ok = al.emit(
        event_type="fallback_test",
        engine="TestEngine",
        stage="ACT",
        correlation_id="cor_secret_1",
        verification_status="TIMEOUT",
        timeout=True,
    )
    assert ok is True
    assert al.fallback_file.exists()
    found = al.query_by_correlation("cor_secret_1")
    assert len(found) == 2
    assert found[1]["verification_status"] == "TIMEOUT"


def test_loopback_healthcheck_allowed_and_remote_diagnostics_require_auth() -> None:
    from types import SimpleNamespace
    from house_manager.api.cognitive_routes import resolve_request_auth

    def _req(peer_ip: str, path: str, headers: dict[str, str] | None = None) -> Any:
        return SimpleNamespace(
            client=SimpleNamespace(host=peer_ip),
            headers=headers or {},
            url=SimpleNamespace(path=path),
            query_params={},
        )

    # Loopback Docker HEALTHCHECK (127.0.0.1) succeeds even when api_secret_token is set
    denied_hc, prin_hc = resolve_request_auth(_req("127.0.0.1", "/health"), "prod_secret_xyz")
    assert denied_hc is None and prin_hc is not None

    # Remote request to /logs/correlation/... or /diagnostics/bundle without token MUST be denied (401/403)
    denied_log, _ = resolve_request_auth(_req("192.168.1.50", "/logs/correlation/cor_1"), "prod_secret_xyz")
    denied_diag, _ = resolve_request_auth(_req("192.168.1.50", "/diagnostics/bundle"), "prod_secret_xyz")
    assert denied_log is not None and denied_log.status_code in (401, 403)
    assert denied_diag is not None and denied_diag.status_code in (401, 403)
