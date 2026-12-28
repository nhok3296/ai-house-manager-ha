# Phase 2.x Gap Analysis & Remaining Roadmap

**Baseline:** `main` @ `3c86f7d9ad2c518bb32651327f02d4a81abf865f`  
**Live DB SHA-256:** `ABD1C3EEA473F95CF267AF5435A4385110B6AC14F0E602F321FC606FEECF178F`

---

## 1. Audit Summary (Phase 2.1 – 2.7)

### Completed Capabilities
- **Phase 2.1:** Governed SQLite connection factory (`open_governed_sqlite_connection`, `run_tx_retry`), 25 immutability triggers, dual identity (`Human Principal` vs `Service Principal`), RBAC, production DB guard.
- **Phase 2.2:** Behavioral ingestion + quarantine (2.2A), seasonal rollup/seal/atomic purge (2.2B), owner assertions + conflict/supersession ledger (2.2C), habit drift detection + 0-LLM consolidation (2.2D), selective read-only retriever (2.2E).
- **Phase 2.3:** Tiered memory context adapter (2.3A), cognition provenance awareness (2.3B), chat-to-assertion safe bridge (2.3C), supervisor snapshot integration (2.3D).
- **Phase 2.4:** Physical event ingest hook (2.4A), lifecycle coordinator (2.4B), non-blocking watchdog & graceful shutdown (2.4C), read-only lifecycle observability API & dashboard panel (2.4D).
- **Phase 2.5:** Governance read-only APIs (2.5A), human-verified governance write APIs + structured `merged_value` (2.5B), governance dashboard panel (2.5C).
- **Phase 2.6:** Owner provenance mapping + fail-closed `ha_ui` fix (2.6A), `/ai/insights` provenance alignment (2.6B), automated E2E + soak suite (2.6C; note: live Chrome DevTools browser screenshot blocked by missing `DevToolsActivePort`).
- **Phase 2.7:** Production readiness summary, config validation, supervised dry-run + backup/restore, RAM circuit breaker & activation runbook.

### Remaining Gaps Identified
1. **Circuit Breaker Persistence & Controlled Resume (Operational / Recovery Gap):**
   - `MemoryLifecycleManager._auto_paused` is currently in-memory only; a process restart clears `auto_paused` and allows repeated failing ticks.
   - No Human-Admin-only `POST /memory/lifecycle/resume` API exists to inspect and clear an auto-paused state.
2. **Secure Owner Verification Workflow (Integration / UX Gap):**
   - `provenance.owner_ha_user_ids` is `[]` by default, and no API/UI workflow exists to discover trusted `person.*` HA user IDs from `ContextEngine` and let a verified `Human Principal` register/remove them safely.
3. **Final Integrated Documentation & End-to-End Verification:**
   - Runbook and tests must cover persisted auto-pause across restart, controlled resume, and owner verification -> lifecycle -> governance end-to-end.

---

## 2. Remaining Phases & Slices

### Phase 2.8A — Persisted Circuit Breaker & Controlled Resume
- **Scope:** `memory_lifecycle.py`, `routes.py`, `tests/test_slice2_8a_circuit_breaker_resume.py`.
- **Design (0 schema changes):** Persist `lifecycle_auto_paused` / `lifecycle_resumed` events in `memory_consolidation_runs` via `run_tx_retry()`. Load persisted pause state on `tick()`/`get_runtime_status()`. Expose `POST /memory/lifecycle/resume` (`Depends(_require_human_admin())`, `extra='forbid'`).
- **Acceptance:** `auto_paused` survives simulated restart; `tick()` stays paused until Human Admin resumes; Service Principal gets `403`.
- **Rollback:** `git revert` commit; `memory_consolidation_runs` rows are harmless historical metadata.

### Phase 2.8B — Secure Owner Verification Workflow (API + UI)
- **Scope:** `routes.py`, `index.html`, `tests/test_slice2_8b_owner_verification.py`.
- **Design:**
  - `GET /memory/owner-verification/candidates` (`SCOPE_READ`): lists `person.*` entities from `ContextEngine` with `has_user_id`, `already_registered`, and masked ID preview (never leaks raw IDs).
  - `POST /memory/owner-verification/verify` (`_require_human_admin()`, `extra='forbid'`): cross-checks `person_entity_id` against `ContextEngine` `user_id`, updates runtime `provenance.owner_ha_user_ids` (and `CONFIG_DIR/settings.yaml` only if `persist=True`), never fabricates IDs.
  - `POST /memory/owner-verification/remove` (`_require_human_admin()`, `extra='forbid'`): removes an owner ID cleanly.
  - UI card inside `#view-memory_governance` (`index.html`), respecting `can_write`, XSS-escaped, keeping 7-column mobile nav.
- **Acceptance:** Service Principal blocked (`403`), Human Admin can verify/remove using isolated config, production `settings.yaml` stays `owner_ha_user_ids: []` and `memory_lifecycle.enabled: false`.
- **Rollback:** `git revert` commit; production config remains untouched.

### Phase 2.9 — Final Runbook Update & Full Phase 2.x E2E Verification
- **Scope:** `docs/PHASE_2_7_ACTIVATION_RUNBOOK.md`, `tests/test_slice2_9_complete_phase2_e2e.py`.
- **Acceptance:** Full regression (`pytest tests\ -q`), invariant scan, `py_compile`, and Live DB SHA-256 unchanged.
- **Rollback:** `git revert` commit.
