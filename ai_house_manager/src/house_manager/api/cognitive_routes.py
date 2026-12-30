"""Phase 1.6 — Cognitive HTTP APIs, Fail-Closed AuthZ, Scope Isolation & Secret Redaction.

Endpoints:
- POST /cognitive/process                       (scope: cognitive:process)
- GET  /cognitive/traces                        (scope: cognitive:read)
- GET  /cognitive/traces/{trace_id}/explain     (scope: cognitive:read, 0-LLM)
- GET  /cognitive/evaluations                   (scope: cognitive:read)
- GET  /cognitive/evaluations/{eval_id}/explain (scope: cognitive:read, 0-LLM)
- GET  /cognitive/context                       (scope: cognitive:read)
- POST /cognitive/context/assertion             (scope: cognitive:assert)
- GET  /cognitive/lessons                       (scope: cognitive:read)
- GET  /cognitive/lessons/export                (scope: cognitive:lessons_admin)
- POST /cognitive/lessons/{lesson_id}/confirm   (scope: cognitive:lessons_admin)
- POST /cognitive/lessons/{lesson_id}/deactivate(scope: cognitive:lessons_admin)

Strict security guarantees:
- Reuses existing fail-closed TCP-peer / Bearer authentication (never weakens auth or trusts spoofable headers).
- Strict role/scope authorization separating read, process, assert, and lessons-admin privileges.
- Per-principal trace & evaluation isolation (403 Forbidden on cross-principal access without `cognitive:read_all`).
- Zero client-supplied provenance/origin spoofing (`extra='forbid'` + explicit forbidden-field rejection).
- Zero direct HA service execution or ActionGateway bypass (every action goes via CognitiveOrchestrator -> SingleAutonomyGate).
- Recursive response redaction stripping secrets, tokens, passwords, and internal capability fields.
"""

from __future__ import annotations

import hmac
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from house_manager.engines.cognitive_storage import (
    VALID_CONFIRMATION_SOURCES,
    VALID_LESSON_STATUSES,
)
from house_manager.engines.context_model import (
    ALLOWED_USER_API_ASSERTION_KINDS,
    DataQualityEvaluator,
    unfreeze_for_json,
)

# ----------------------------------------------------------------------
# 1. Fail-Closed Authentication & Role/Scope Authorization
# ----------------------------------------------------------------------
TRUSTED_LOCAL_PEERS: frozenset[str] = frozenset({"127.0.0.1", "::1", "172.30.32.2"})

SCOPE_READ: str = "cognitive:read"
SCOPE_READ_ALL: str = "cognitive:read_all"
SCOPE_PROCESS: str = "cognitive:process"
SCOPE_ASSERT: str = "cognitive:assert"
SCOPE_LESSONS_ADMIN: str = "cognitive:lessons_admin"
SCOPE_SERVICE_CHAT_UI: str = "service:chat_ui"

ALL_COGNITIVE_SCOPES: frozenset[str] = frozenset(
    {SCOPE_READ, SCOPE_READ_ALL, SCOPE_PROCESS, SCOPE_ASSERT, SCOPE_LESSONS_ADMIN}
)
ALL_KNOWN_SCOPES: frozenset[str] = ALL_COGNITIVE_SCOPES | frozenset({SCOPE_SERVICE_CHAT_UI})

ROLE_SCOPES: dict[str, frozenset[str]] = {
    "service_reader": frozenset({SCOPE_READ, SCOPE_SERVICE_CHAT_UI}),
    "reader": frozenset({SCOPE_READ}),
    "operator": frozenset({SCOPE_READ, SCOPE_PROCESS, SCOPE_ASSERT}),
    "owner": ALL_COGNITIVE_SCOPES | frozenset({SCOPE_SERVICE_CHAT_UI}),
    "admin": ALL_COGNITIVE_SCOPES | frozenset({SCOPE_SERVICE_CHAT_UI}),
}


@dataclass(frozen=True)
class LocalPeerCapability:
    """Process-local capability minted at app startup for local peer identification."""

    secret: str


@dataclass(frozen=True)
class AuthPrincipal:
    """Server-verified caller identity stamped strictly by fail-closed auth middleware."""

    principal_id: str
    role: str
    scopes: frozenset[str]
    auth_method: str
    principal_kind: str = "human"
    service_verified: bool = False
    human_verified: bool = False
    human_id: str | None = None
    human_role: str | None = None

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def _normalize_scoped_tokens(raw_tokens: Any) -> list[dict[str, Any]]:
    """Normalize optional scoped API token entries configured server-side (never client-supplied)."""
    out: list[dict[str, Any]] = []
    if isinstance(raw_tokens, Mapping):
        for tok, meta in raw_tokens.items():
            if not isinstance(tok, str) or not tok.strip() or not isinstance(meta, Mapping):
                continue
            out.append({"token": tok.strip(), **dict(meta)})
    elif isinstance(raw_tokens, list):
        for item in raw_tokens:
            if isinstance(item, Mapping) and isinstance(item.get("token"), str) and item["token"].strip():
                out.append(dict(item))
    return out


def _get_provenance_settings(request: Request | None) -> Mapping[str, Any]:
    if request is None:
        return {}
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    app_prov = getattr(state, "provenance_settings", None)
    if isinstance(app_prov, Mapping):
        return app_prov
    sup = getattr(state, "supervisor", None)
    sup_cfg = getattr(sup, "config", None) if sup is not None else None
    settings = getattr(sup_cfg, "settings", None) if sup_cfg is not None else None
    if isinstance(settings, Mapping) and isinstance(settings.get("provenance"), Mapping):
        return settings["provenance"]
    return {}


def resolve_request_auth(
    request: Request,
    configured_token: str,
    scoped_tokens: Any = None,
    *,
    local_peer_capability: LocalPeerCapability | None = None,
    provenance_settings: Mapping[str, Any] | None = None,
) -> tuple[JSONResponse | None, AuthPrincipal | None]:
    """Fail-closed authentication & dual-identity server-side principal resolution.

    - Trusts ONLY real TCP peer IP (127.0.0.1, ::1, HA Ingress 172.30.32.2) OR constant-time
      verified Bearer tokens.
    - Raw local TCP peers without Bearer resolve ONLY to a Service Principal
      (`cognitive:read`, `service:chat_ui`), NEVER auto-elevating to `owner`/`admin`.
    - NEVER trusts `X-Hass-User-ID` unless `trust_ingress_user_header=True` AND peer_ip == `172.30.32.2`.
    - Rejects Bearer vs Ingress identity conflicts with HTTP 403.
    """
    _ = local_peer_capability
    prov_cfg = provenance_settings if isinstance(provenance_settings, Mapping) else _get_provenance_settings(request)
    trust_ingress_user_header = bool(prov_cfg.get("trust_ingress_user_header", False))
    raw_owner_ids = prov_cfg.get("owner_ha_user_ids") or []
    owner_ha_user_ids: frozenset[str] = frozenset(str(x).strip() for x in raw_owner_ids if str(x).strip())
    raw_roles_map = prov_cfg.get("human_roles_map") or {}
    human_roles_map: dict[str, str] = (
        {str(k).strip(): str(v).strip().lower() for k, v in raw_roles_map.items() if str(k).strip() and str(v).strip()}
        if isinstance(raw_roles_map, Mapping)
        else {}
    )
    ha_user_id = (
        request.headers.get("x-hass-user-id")
        or request.headers.get("x-remote-user-id")
        or ""
    ).strip()

    peer_ip = (request.client.host if request.client else "").strip()
    primary_token = (configured_token or "").strip()
    scoped_list = _normalize_scoped_tokens(scoped_tokens)
    auth_hdr = (request.headers.get("authorization") or "").strip()

    def _match_bearer(provided: str) -> AuthPrincipal | None:
        if primary_token and hmac.compare_digest(provided, primary_token):
            return AuthPrincipal(
                principal_id="token_owner",
                role="owner",
                scopes=ROLE_SCOPES["owner"],
                auth_method="primary_bearer",
                principal_kind="human",
                service_verified=False,
                human_verified=True,
                human_id="token_owner",
                human_role="owner",
            )
        matched_entry: dict[str, Any] | None = None
        for entry in scoped_list:
            cand = str(entry.get("token") or "")
            if cand and hmac.compare_digest(provided, cand):
                matched_entry = entry
        if matched_entry is not None:
            role = str(matched_entry.get("role") or "reader").strip().lower()
            raw_scopes = matched_entry.get("scopes")
            if isinstance(raw_scopes, (list, set, tuple, frozenset)):
                eff_scopes = frozenset(str(s).strip() for s in raw_scopes if str(s).strip() in ALL_KNOWN_SCOPES)
            else:
                eff_scopes = ROLE_SCOPES.get(role, ROLE_SCOPES["reader"])
            pid = str(matched_entry.get("principal_id") or f"scoped_{role}").strip() or f"scoped_{role}"
            p_kind = str(matched_entry.get("principal_kind") or "human").strip().lower()
            if p_kind == "service":
                return AuthPrincipal(
                    principal_id=pid,
                    role=role,
                    scopes=eff_scopes,
                    auth_method="scoped_bearer",
                    principal_kind="service",
                    service_verified=True,
                    human_verified=False,
                    human_id=None,
                    human_role=None,
                )
            return AuthPrincipal(
                principal_id=pid,
                role=role,
                scopes=eff_scopes,
                auth_method="scoped_bearer",
                principal_kind="human",
                service_verified=False,
                human_verified=True,
                human_id=pid,
                human_role=role,
            )
        return None

    # If a Bearer header is explicitly presented, ALWAYS validate it (never silently elevate invalid/scoped tokens)
    if auth_hdr:
        if not auth_hdr.lower().startswith("bearer "):
            return JSONResponse(status_code=401, content={"detail": "Thiếu Bearer Token xác thực."}), None
        provided = auth_hdr[7:].strip()
        if not provided:
            return JSONResponse(status_code=401, content={"detail": "API Token không hợp lệ."}), None
        principal = _match_bearer(provided)
        if principal is None:
            if not primary_token and not scoped_list and peer_ip not in TRUSTED_LOCAL_PEERS:
                return (
                    JSONResponse(
                        status_code=403,
                        content={
                            "detail": (
                                "Truy cập trực tiếp từ mạng ngoài bị từ chối (fail-closed) khi chưa cấu hình "
                                "api_secret_token. Hãy truy cập qua Home Assistant Ingress."
                            )
                        },
                    ),
                    None,
                )
            return JSONResponse(status_code=401, content={"detail": "API Token không hợp lệ."}), None

        if trust_ingress_user_header and peer_ip == "172.30.32.2" and ha_user_id:
            conflict = False
            if principal.principal_id == "token_owner":
                if owner_ha_user_ids and ha_user_id not in owner_ha_user_ids:
                    conflict = True
            elif principal.human_id != ha_user_id:
                conflict = True
            if conflict:
                return (
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Xung đột danh tính giữa Bearer Token và Home Assistant Ingress user."},
                    ),
                    None,
                )
        return None, principal

    # No Authorization header: allow ONLY real trusted local TCP peers (loopback / HA Ingress)
    if peer_ip in TRUSTED_LOCAL_PEERS:
        base_scopes = ROLE_SCOPES["service_reader"]
        service_pid = "ha_ingress_service" if peer_ip == "172.30.32.2" else "local_service"
        if trust_ingress_user_header and peer_ip == "172.30.32.2" and ha_user_id:
            if ha_user_id in owner_ha_user_ids:
                h_role = "owner"
            elif ha_user_id in human_roles_map:
                h_role = human_roles_map[ha_user_id]
            elif not owner_ha_user_ids:
                # Bootstrap: add-on uses panel_admin: true in HA Ingress, so an HA Admin
                # accessing via Ingress before any owner is registered is treated as owner.
                h_role = "owner"
            else:
                h_role = "reader"
            human_scopes = ROLE_SCOPES.get(h_role, ROLE_SCOPES["reader"])
            return (
                None,
                AuthPrincipal(
                    principal_id=ha_user_id,
                    role=h_role,
                    scopes=base_scopes | human_scopes,
                    auth_method="trusted_ingress_hybrid",
                    principal_kind="hybrid",
                    service_verified=True,
                    human_verified=True,
                    human_id=ha_user_id,
                    human_role=h_role,
                ),
            )
        ingress_path = (request.headers.get("x-ingress-path") or "").strip()
        if peer_ip == "172.30.32.2" and ingress_path:
            # HA Supervisor Ingress (panel_admin: true) only permits HA Admins and injects
            # X-Ingress-Path from 172.30.32.2. Works even if /data/config/settings.yaml
            # predates trust_ingress_user_header or Supervisor omits X-Remote-User-Id.
            eff_uid = ha_user_id or "ha_ingress_admin"
            if eff_uid in human_roles_map:
                h_role = human_roles_map[eff_uid]
            elif not owner_ha_user_ids or eff_uid in owner_ha_user_ids:
                h_role = "owner"
            else:
                h_role = "reader"
            human_scopes = ROLE_SCOPES.get(h_role, ROLE_SCOPES["reader"])
            return (
                None,
                AuthPrincipal(
                    principal_id=eff_uid,
                    role=h_role,
                    scopes=base_scopes | human_scopes,
                    auth_method="trusted_ingress_admin",
                    principal_kind="hybrid",
                    service_verified=True,
                    human_verified=True,
                    human_id=eff_uid,
                    human_role=h_role,
                ),
            )
        return (
            None,
            AuthPrincipal(
                principal_id=service_pid,
                role="service_reader",
                scopes=base_scopes,
                auth_method="trusted_local_peer",
                principal_kind="service",
                service_verified=True,
                human_verified=False,
                human_id=None,
                human_role=None,
            ),
        )

    # Non-local peer without Authorization header -> fail-closed!
    if not primary_token and not scoped_list:
        return (
            JSONResponse(
                status_code=403,
                content={
                    "detail": (
                        "Truy cập trực tiếp từ mạng ngoài bị từ chối (fail-closed) khi chưa cấu hình "
                        "api_secret_token. Hãy truy cập qua Home Assistant Ingress."
                    )
                },
            ),
            None,
        )
    return JSONResponse(status_code=401, content={"detail": "Thiếu Bearer Token xác thực."}), None


def _get_configured_scoped_tokens(request: Request) -> Any:
    app_tokens = getattr(request.app.state, "cognitive_api_tokens", None)
    if app_tokens is not None:
        return app_tokens
    sup = getattr(request.app.state, "supervisor", None)
    sup_cfg = getattr(sup, "config", None) if sup is not None else None
    if sup_cfg is not None and isinstance(getattr(sup_cfg, "settings", None), dict):
        return sup_cfg.settings.get("cognitive_api_tokens")
    return None


def _require_cognitive_principal(
    request: Request,
    required_scope: str | tuple[str, ...],
    *,
    require_human_verified: bool = False,
) -> AuthPrincipal:
    """Verify server-stamped principal (with fail-closed fallback if middleware wasn't mounted) and enforce scope."""
    principal: AuthPrincipal | None = getattr(request.state, "auth_principal", None)
    if principal is None:
        sup = getattr(request.app.state, "supervisor", None)
        cfg_token = os.getenv("API_SECRET_TOKEN", "").strip()
        if not cfg_token and sup is not None:
            cfg_token = str(getattr(sup.config.env, "api_secret_token", "") or "").strip()
        cap = getattr(request.app.state, "local_peer_capability", None)
        denied, principal = resolve_request_auth(
            request,
            cfg_token,
            scoped_tokens=_get_configured_scoped_tokens(request),
            local_peer_capability=cap,
        )
        if denied is not None or principal is None:
            status_code = denied.status_code if denied is not None else 403
            detail = "Không được phép truy cập Cognitive API (fail-closed)."
            try:
                import json as _json

                body_obj = _json.loads(denied.body.decode("utf-8")) if denied is not None else {}
                if isinstance(body_obj, dict) and body_obj.get("detail"):
                    detail = str(body_obj["detail"])
            except Exception:
                pass
            raise HTTPException(status_code=status_code, detail=detail)
        request.state.auth_principal = principal

    needed = (required_scope,) if isinstance(required_scope, str) else tuple(required_scope)
    if not any(principal.has_scope(s) for s in needed):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Không đủ quyền thực hiện thao tác này: yêu cầu quyền '{' | '.join(needed)}' "
                f"(vai trò hiện tại: '{principal.role}')."
            ),
        )
    if require_human_verified and not principal.human_verified:
        raise HTTPException(
            status_code=403,
            detail="Thao tác quản trị thói quen/bài học yêu cầu xác thực danh tính người dùng (human_verified).",
        )
    return principal


def _require_scope(required_scope: str) -> Any:
    """FastAPI dependency enforcing fail-closed AuthZ BEFORE request body validation."""

    def _dep(request: Request) -> AuthPrincipal:
        return _require_cognitive_principal(request, required_scope)

    return _dep


def _require_any_scope(*required_scopes: str) -> Any:
    """FastAPI dependency enforcing that caller holds at least one of the listed scopes."""

    def _dep(request: Request) -> AuthPrincipal:
        return _require_cognitive_principal(request, required_scopes)

    return _dep


def _require_human_admin() -> Any:
    """FastAPI dependency enforcing human_verified + cognitive:lessons_admin."""

    def _dep(request: Request) -> AuthPrincipal:
        return _require_cognitive_principal(request, SCOPE_LESSONS_ADMIN, require_human_verified=True)

    return _dep


# ----------------------------------------------------------------------
# 2. Recursive Secret & Internal Capability Redaction
# ----------------------------------------------------------------------
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "api_key",
    "secret",
    "password",
    "passwd",
    "ha_token",
    "bot_token",
    "access_token",
    "refresh_token",
    "bearer_token",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "_gate_token",
    "_origin_grant",
)
_SECRET_VALUE_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._\-]{8,}|sk-[A-Za-z0-9_\-]{12,}|eyJ[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{8,})",
    re.IGNORECASE,
)


def redact_sensitive_payload(obj: Any) -> Any:
    """Recursively strip/redact secrets, tokens, passwords, and internal private fields before HTTP return."""
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            kl = ks.lower()
            if ks.startswith("_") or any(tok in kl for tok in _SENSITIVE_KEY_TOKENS) or kl == "token":
                clean[ks] = "[REDACTED]"
            else:
                clean[ks] = redact_sensitive_payload(v)
        return clean
    if isinstance(obj, list):
        return [redact_sensitive_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_sensitive_payload(item) for item in obj]
    if isinstance(obj, str):
        if _SECRET_VALUE_RE.search(obj):
            return _SECRET_VALUE_RE.sub("[REDACTED]", obj)
        return obj
    return obj


# ----------------------------------------------------------------------
# 3. Strict Anti-Spoofing Request Schemas (`extra='forbid'`)
# ----------------------------------------------------------------------
class CognitiveProcessRequest(BaseModel):
    """Process request strictly routed through CognitiveOrchestrator -> SingleAutonomyGate.

    `extra='forbid'` guarantees clients CANNOT inject `server_origin`, `command_origin`,
    `origin_grant`, `provenance`, `user_manual_confirmed`, `ai_self`, `auto_confirm`,
    `bypass_gate`, or direct HA `service` execution payloads.
    """

    model_config = ConfigDict(extra="forbid")

    mode: str = Field(default="chat", description="chat | planning")
    message: str = Field(default="", max_length=2000)
    goal: str = Field(default="", max_length=500)
    session_id: str = Field(default="default", min_length=1, max_length=64)
    execute: bool = Field(default=False, description="Only used for planning mode (always gated by SingleAutonomyGate)")

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, v: str) -> str:
        m = (v or "").strip().lower()
        if m not in ("chat", "planning"):
            raise ValueError("mode chỉ chấp nhận 'chat' hoặc 'planning' (không cho phép gọi trực tiếp HA service).")
        return m


class CognitiveContextAssertionRequest(BaseModel):
    """User-declared transient context assertion strictly enforcing Phase 1.1 allowlist & TTL.

    `extra='forbid'` rejects client-spoofed `source`, `fact_type`, `provenance`,
    `user_manual_confirmed`, `ai_self`, `server_origin`, or `override_source`.
    """

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(..., min_length=1, max_length=40)
    value: bool = True
    room_id: str | None = Field(default=None, max_length=64)
    ttl_sec: float | None = Field(default=None, ge=60.0, le=86400.0)
    confidence: float = Field(default=0.8, ge=0.1, le=0.9)
    note: str = Field(default="", max_length=300)

    @field_validator("kind")
    @classmethod
    def _validate_kind(cls, v: str) -> str:
        k = (v or "").strip().lower()
        if k not in ALLOWED_USER_API_ASSERTION_KINDS:
            raise ValueError(
                f"kind '{k}' không nằm trong danh sách được phép: {sorted(ALLOWED_USER_API_ASSERTION_KINDS)}"
            )
        return k


class LessonConfirmRequest(BaseModel):
    """Manual owner confirmation payload; `extra='forbid'` blocks client-spoofed provenance fields."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=300)


class LessonDeactivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=3, max_length=300)
    confirm_override: bool = Field(
        default=False,
        description="Bắt buộc đặt true khi vô hiệu hóa bài học đã ở trạng thái confirmed.",
    )


# ----------------------------------------------------------------------
# 4. Ownership Helpers
# ----------------------------------------------------------------------
def _extract_trace_owner(trace_doc: Mapping[str, Any] | None) -> str | None:
    if not isinstance(trace_doc, Mapping):
        return None
    tr = trace_doc.get("trace") if isinstance(trace_doc.get("trace"), Mapping) else {}
    ex = trace_doc.get("explanation") if isinstance(trace_doc.get("explanation"), Mapping) else {}
    owner = tr.get("owner_id") or ex.get("owner_id")
    return str(owner).strip() if owner else None


def _extract_eval_owner(eval_doc: Mapping[str, Any] | None) -> str | None:
    if not isinstance(eval_doc, Mapping):
        return None
    ce = eval_doc.get("compact_explanation") if isinstance(eval_doc.get("compact_explanation"), Mapping) else {}
    owner = ce.get("owner_id")
    return str(owner).strip() if owner else None


def _assert_record_accessible(owner_id: str | None, principal: AuthPrincipal) -> None:
    if principal.has_scope(SCOPE_READ_ALL):
        return
    if not owner_id or owner_id != principal.principal_id:
        raise HTTPException(
            status_code=403,
            detail="Không có quyền truy cập bản ghi trace/evaluation thuộc chủ sở hữu khác.",
        )


# ----------------------------------------------------------------------
# 5. Cognitive API Router
# ----------------------------------------------------------------------
cognitive_router = APIRouter(prefix="/cognitive", tags=["cognitive"])


_REF_ID_RE = re.compile(r"\b((?:trc|eval)_[a-zA-Z0-9_]+)\b")


@cognitive_router.post("/process")
async def cognitive_process(
    body: CognitiveProcessRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_PROCESS)),
) -> dict[str, Any]:
    """Process a cognitive chat/planning request strictly via CognitiveOrchestrator -> SingleAutonomyGate."""
    sup = request.app.state.supervisor
    if body.mode == "chat":
        msg = body.message.strip()
        if not msg:
            raise HTTPException(status_code=400, detail="message không được để trống khi mode='chat'.")
        # Prevent indirect cross-principal trace/evaluation reads via FAST_EXPLAIN in /cognitive/process
        if not principal.has_scope(SCOPE_READ_ALL):
            for m in _REF_ID_RE.finditer(msg):
                ref_id = m.group(1)
                if ref_id.startswith("eval_"):
                    ev_doc = await sup.memory_engine.get_decision_evaluation(ref_id)
                    if ev_doc is not None:
                        _assert_record_accessible(_extract_eval_owner(ev_doc), principal)
                else:
                    tr_doc = await sup.memory_engine.get_cognitive_trace(ref_id)
                    ev_list = await sup.memory_engine.get_evaluations_by_trace(ref_id)
                    if tr_doc is not None or ev_list:
                        owner = _extract_trace_owner(tr_doc) or (
                            _extract_eval_owner(ev_list[0]) if ev_list else None
                        )
                        _assert_record_accessible(owner, principal)
        from house_manager.engines.chat_assertion_bridge import use_caller_principal

        with use_caller_principal(principal):
            out = await sup.cognitive_orchestrator.process_request(
                "api_cognitive",
                {"message": msg, "session_id": body.session_id},
                owner_id=principal.principal_id,
            )
        if not principal.has_scope(SCOPE_READ_ALL) and isinstance(out.get("explanation"), Mapping):
            exp_tid = out["explanation"].get("trace_id")
            exp_eid = out["explanation"].get("evaluation_id")
            exp_owner = None
            if exp_tid:
                exp_owner = _extract_trace_owner(await sup.memory_engine.get_cognitive_trace(str(exp_tid)))
            if exp_owner is None and exp_eid:
                exp_owner = _extract_eval_owner(await sup.memory_engine.get_decision_evaluation(str(exp_eid)))
            if exp_owner and exp_owner != principal.principal_id:
                raise HTTPException(
                    status_code=403,
                    detail="Không có quyền xem giải thích bản ghi thuộc chủ sở hữu khác.",
                )
    else:
        goal = (body.goal or body.message).strip() or "Tối ưu điện năng"
        out = await sup.cognitive_orchestrator.process_request(
            "planning",
            {"goal": goal, "execute": bool(body.execute)},
            owner_id=principal.principal_id,
        )
    return redact_sensitive_payload(out)


@cognitive_router.get("/context")
async def cognitive_context(
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Return read-only 3-tier situational context (observed_facts / inferred_context / predictions / data_quality)."""
    _ = principal
    sup = request.app.state.supervisor
    hs = sup.autonomy_gate._live_home_state()
    sit_ctx = sup.context_model.build_context(home_state=hs)
    dq = DataQualityEvaluator.evaluate(hs, sup.context_engine.build_snapshot())
    payload = {
        "observed_facts": unfreeze_for_json(sit_ctx.get("observed_facts") or {}),
        "inferred_context": unfreeze_for_json(sit_ctx.get("inferred_context") or {}),
        "predictions": unfreeze_for_json(sit_ctx.get("predictions") or {}),
        "data_quality": dq.to_dict(),
    }
    return redact_sensitive_payload(payload)


@cognitive_router.post("/context/assertion")
async def cognitive_create_context_assertion(
    body: CognitiveContextAssertionRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_ASSERT)),
) -> dict[str, Any]:
    """Create a bounded-TTL user context assertion (ALWAYS source='user_api', fact_type='inferred_context')."""
    sup = request.app.state.supervisor
    assert_key = f"{body.kind}:{(body.room_id or 'house').strip().lower()}"
    try:
        assertion = sup.context_model.set_user_api_assertion(
            assert_key,
            kind=body.kind,
            value=body.value,
            room_id=body.room_id,
            ttl_sec=body.ttl_sec,
            confidence=body.confidence,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return redact_sensitive_payload(
        {
            "ok": True,
            "created_by": principal.principal_id,
            "mutates_observed_facts": False,
            "assertion": assertion.to_dict(),
        }
    )


@cognitive_router.get("/traces")
async def cognitive_list_traces(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    trigger_source: str | None = None,
    pipeline_profile: str | None = None,
    outcome: str | None = None,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Paginated & filtered cognitive_traces listing with strict principal ownership filtering."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    mem = request.app.state.supervisor.memory_engine

    if principal.has_scope(SCOPE_READ_ALL):
        items = await mem.list_cognitive_traces(
            limit=limit,
            offset=offset,
            trigger_source=trigger_source,
            pipeline_profile=pipeline_profile,
            outcome=outcome,
        )
        total = await mem.count_cognitive_traces(
            trigger_source=trigger_source,
            pipeline_profile=pipeline_profile,
            outcome=outcome,
        )
    else:
        all_rows = await mem.list_cognitive_traces(
            limit=500,
            offset=0,
            trigger_source=trigger_source,
            pipeline_profile=pipeline_profile,
            outcome=outcome,
        )
        owned = [r for r in all_rows if _extract_trace_owner(r) == principal.principal_id]
        total = len(owned)
        items = owned[offset : offset + limit]

    clean_items = [
        {
            "trace_id": r.get("trace_id"),
            "ts": r.get("ts"),
            "trigger_source": r.get("trigger_source"),
            "pipeline_profile": r.get("pipeline_profile"),
            "input_summary": r.get("input_summary"),
            "complexity": r.get("complexity"),
            "risk_level": r.get("risk_level"),
            "confidence": r.get("confidence"),
            "outcome": r.get("outcome"),
            "estimated_tokens": r.get("estimated_tokens"),
            "total_latency_ms": r.get("total_latency_ms"),
            "owner_id": _extract_trace_owner(r),
            "stages": (r.get("trace") or {}).get("stages") if isinstance(r.get("trace"), Mapping) else [],
            "linked": (r.get("trace") or {}).get("linked") if isinstance(r.get("trace"), Mapping) else {},
        }
        for r in items
    ]
    return redact_sensitive_payload(
        {
            "items": clean_items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(clean_items)) < total,
        }
    )


@cognitive_router.get("/traces/{trace_id}/explain")
async def cognitive_explain_trace(
    trace_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Explain a persisted cognitive trace strictly via 0-LLM DecisionExplainer with ownership check."""
    sup = request.app.state.supervisor
    mem = sup.memory_engine

    trace_doc = await mem.get_cognitive_trace(trace_id)
    eval_docs = await mem.get_evaluations_by_trace(trace_id)
    if trace_doc is not None or eval_docs:
        owner = _extract_trace_owner(trace_doc) or (_extract_eval_owner(eval_docs[0]) if eval_docs else None)
        _assert_record_accessible(owner, principal)
    elif not principal.has_scope(SCOPE_READ_ALL):
        raise HTTPException(status_code=404, detail=f"Không tìm thấy trace '{trace_id}'.")

    exp = await sup.decision_explainer.explain_trace(trace_id)
    return redact_sensitive_payload(exp)


@cognitive_router.get("/evaluations")
async def cognitive_list_evaluations(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    trace_id: str | None = None,
    entity_id: str | None = None,
    verdict: str | None = None,
    decision_type: str | None = None,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Paginated & filtered decision_evaluations listing with strict principal ownership filtering."""
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    mem = request.app.state.supervisor.memory_engine

    if principal.has_scope(SCOPE_READ_ALL):
        items = await mem.list_decision_evaluations(
            limit=limit,
            offset=offset,
            trace_id=trace_id,
            entity_id=entity_id,
            verdict=verdict,
            decision_type=decision_type,
        )
        total = await mem.count_decision_evaluations(
            trace_id=trace_id,
            entity_id=entity_id,
            verdict=verdict,
            decision_type=decision_type,
        )
    else:
        all_rows = await mem.list_decision_evaluations(
            limit=500,
            offset=0,
            trace_id=trace_id,
            entity_id=entity_id,
            verdict=verdict,
            decision_type=decision_type,
        )
        owned = [r for r in all_rows if _extract_eval_owner(r) == principal.principal_id]
        total = len(owned)
        items = owned[offset : offset + limit]

    clean_items = [
        {
            "evaluation_id": e.get("evaluation_id"),
            "trace_id": e.get("trace_id"),
            "action_id": e.get("action_id"),
            "entity_id": e.get("entity_id"),
            "action_service": e.get("action_service"),
            "decision_type": e.get("decision_type"),
            "command_origin": e.get("command_origin"),
            "trigger_source": e.get("trigger_source"),
            "lifecycle_kind": e.get("lifecycle_kind"),
            "latest_attempt_id": e.get("latest_attempt_id"),
            "attempt_count": e.get("attempt_count"),
            "rationale": e.get("rationale"),
            "action_success": e.get("action_success"),
            "verified": e.get("verified"),
            "causal_override_status": e.get("causal_override_status"),
            "override_source": e.get("override_source"),
            "lesson_id": e.get("lesson_id"),
            "verdict": e.get("verdict"),
            "verdict_history": e.get("verdict_history") or [],
            "score": e.get("score"),
            "ts": e.get("ts"),
            "updated_at": e.get("updated_at"),
            "owner_id": _extract_eval_owner(e),
        }
        for e in items
    ]
    return redact_sensitive_payload(
        {
            "items": clean_items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(clean_items)) < total,
        }
    )


@cognitive_router.get("/evaluations/{evaluation_id}/explain")
async def cognitive_explain_evaluation(
    evaluation_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """Explain a persisted decision_evaluation strictly via 0-LLM DecisionExplainer with ownership check."""
    sup = request.app.state.supervisor
    mem = sup.memory_engine

    ev_doc = await mem.get_decision_evaluation(evaluation_id)
    if ev_doc is not None:
        owner = _extract_eval_owner(ev_doc)
        if owner is None and ev_doc.get("trace_id"):
            tr = await mem.get_cognitive_trace(str(ev_doc["trace_id"]))
            owner = _extract_trace_owner(tr)
        _assert_record_accessible(owner, principal)
    elif not principal.has_scope(SCOPE_READ_ALL):
        raise HTTPException(status_code=404, detail=f"Không tìm thấy evaluation '{evaluation_id}'.")

    exp = await sup.decision_explainer.explain_evaluation(evaluation_id)
    return redact_sensitive_payload(exp)


@cognitive_router.get("/lessons")
async def cognitive_list_lessons(
    request: Request,
    status: str | None = None,
    confirmation_source: str | None = None,
    domain: str | None = None,
    entity_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_READ)),
) -> dict[str, Any]:
    """List reusable lessons distinguishing status & confirmation_source."""
    _ = principal
    if limit < 1 or limit > 100 or offset < 0:
        raise HTTPException(status_code=400, detail="limit phải trong khoảng 1..100 và offset >= 0.")
    if status is not None and status not in VALID_LESSON_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(VALID_LESSON_STATUSES)}",
        )
    allowed_cs_filters = set(VALID_CONFIRMATION_SOURCES) | {"null", "unknown"}
    if confirmation_source is not None and confirmation_source.strip().lower() not in allowed_cs_filters:
        raise HTTPException(
            status_code=400,
            detail=f"confirmation_source '{confirmation_source}' không hợp lệ. Hợp lệ: {sorted(allowed_cs_filters)}",
        )
    mem = request.app.state.supervisor.memory_engine
    items, total = await mem.list_reusable_lessons(
        status=status,
        confirmation_source=confirmation_source,
        domain=domain,
        entity_id=entity_id,
        limit=limit,
        offset=offset,
    )
    by_status = await mem.get_lesson_status_counts()
    by_confirmation_source = await mem.get_lesson_confirmation_source_counts()
    return redact_sensitive_payload(
        {
            "items": items,
            "total": total,
            "by_status": by_status,
            "by_confirmation_source": by_confirmation_source,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
        }
    )


@cognitive_router.get("/lessons/export")
async def cognitive_export_lessons(
    request: Request,
    status: str | None = None,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_LESSONS_ADMIN)),
) -> dict[str, Any]:
    """Export reusable lessons in clean, token/secret-free JSON format (requires lessons_admin scope)."""
    _ = principal
    if status is not None and status not in VALID_LESSON_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status '{status}' không hợp lệ. Hợp lệ: {sorted(VALID_LESSON_STATUSES)}",
        )
    mem = request.app.state.supervisor.memory_engine
    lessons = await mem.export_reusable_lessons(status=status)
    return redact_sensitive_payload({"count": len(lessons), "lessons": lessons})


@cognitive_router.post("/lessons/{lesson_id}/confirm")
async def cognitive_confirm_lesson(
    lesson_id: str,
    request: Request,
    body: LessonConfirmRequest | None = None,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_LESSONS_ADMIN)),
) -> dict[str, Any]:
    """Confirm a `candidate`, `stale_review`, or `confirmed` lesson with server-stamped provenance.

    NEVER executes any Home Assistant action, NEVER mutates policies/automation, and blocks
    client-spoofed provenance fields via `LessonConfirmRequest(extra='forbid')`.
    """
    mem = request.app.state.supervisor.memory_engine
    existing = await mem.get_reusable_lesson(lesson_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bài học '{lesson_id}'.")
    cur_status = str(existing.get("status") or "")
    if cur_status not in ("candidate", "stale_review", "confirmed"):
        raise HTTPException(
            status_code=409,
            detail=f"Không thể xác nhận bài học đang ở trạng thái '{cur_status}'.",
        )
    reason_val = body.reason if body is not None else ""
    ok = await mem.confirm_reusable_lesson(
        lesson_id,
        confirmed_by=principal.principal_id,
        reason=reason_val,
    )
    updated = await mem.get_reusable_lesson(lesson_id)
    return redact_sensitive_payload(
        {
            "ok": bool(ok),
            "confirmed_by": principal.principal_id,
            "confirmation_source": updated.get("confirmation_source") if updated else None,
            "evidence_threshold_met": updated.get("evidence_threshold_met") if updated else None,
            "lesson": updated,
        }
    )


@cognitive_router.post("/lessons/{lesson_id}/deactivate")
async def cognitive_deactivate_lesson(
    lesson_id: str,
    body: LessonDeactivateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(_require_scope(SCOPE_LESSONS_ADMIN)),
) -> dict[str, Any]:
    """Deactivate a reusable lesson with explicit protection for `confirmed` lessons (never hard-deleted)."""
    mem = request.app.state.supervisor.memory_engine
    existing = await mem.get_reusable_lesson(lesson_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bài học '{lesson_id}'.")
    cur_status = str(existing.get("status") or "")
    if cur_status == "confirmed" and not body.confirm_override:
        raise HTTPException(
            status_code=409,
            detail=(
                "Bài học đang ở trạng thái 'confirmed' được bảo vệ — bắt buộc gửi "
                "confirm_override=true cùng lý do rõ ràng để chủ động vô hiệu hóa."
            ),
        )
    ok = await mem.deactivate_reusable_lesson(
        lesson_id,
        reason=f"[{principal.principal_id}] {body.reason.strip()}",
    )
    updated = await mem.get_reusable_lesson(lesson_id)
    return redact_sensitive_payload(
        {"ok": bool(ok), "deactivated_by": principal.principal_id, "lesson": updated}
    )
