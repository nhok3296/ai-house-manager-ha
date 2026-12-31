"""Supervisor: 24/7 watchdog, health monitor, event-to-manager dispatcher, and recovery."""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from typing import Any

from house_manager.config import AppConfig
from house_manager.engines.action_gateway import ActionGateway
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.approval_queue import ApprovalQueue
from house_manager.engines.autonomy_gate import (
    OriginGrant,
    OriginSpoofingError,
    SingleAutonomyGate,
)
from house_manager.engines.butler_utilities import ButlerUtilitiesEngine
from house_manager.engines.butler_voice import ButlerVoiceEngine
from house_manager.engines.chat_context_builder import ChatContextBuilder
from house_manager.engines.cognitive_orchestrator import CognitiveOrchestrator
from house_manager.engines.cognitive_router import CognitiveRouter
from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.context_model import SituationalContextModel
from house_manager.engines.entity_filter import (
    DEFAULT_ENTITY_FILTER_CONFIG,
    collect_referenced_entities,
    normalize_entity_filter_config,
)
from house_manager.engines.event_engine import EventEngine, NormalizedEvent
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.learning_engine import LearningEngine
from house_manager.engines.memory_engine import MemoryEngine
from house_manager.engines.model_router import ModelRouter
from house_manager.engines.notifier import CAMERA_LABELS, ZaloNotifier
from house_manager.version import APP_VERSION, get_build_commit, get_build_info
from house_manager.engines.planning_engine import PlanningEngine
from house_manager.engines.hazard_monitor import HazardMonitor
from house_manager.engines.two_way_comms import TwoWayCommsEngine
from house_manager.engines.policy_engine import (
    ProposedAction,
    normalize_autonomy_mode,
    to_legacy_policy_mode,
)
from house_manager.engines.proactive_engine import ProactiveEngine
from house_manager.engines.reasoning_engine import ReasoningEngine
from house_manager.engines.self_evaluation import (
    PROVENANCE_AI_SELF,
    CausalOverrideAnalyzer,
    DecisionExplainer,
    SelfEvaluator,
    StateChangeSourceClassifier,
)
from house_manager.engines.tool_registry import ToolRegistry
from house_manager.ha.rest_client import HARestClient
from house_manager.ha.ws_client import HAWebSocketClient
from house_manager.managers.energy_manager import EnergyManager
from house_manager.managers.environment_manager import EnvironmentManager
from house_manager.managers.home_manager import HomeManager
from house_manager.managers.security_manager import SecurityManager

logger = logging.getLogger(__name__)


class Supervisor:
    """Coordinates all engines and managers 24/7 with health checks and recovery."""

    def __init__(
        self,
        config: AppConfig,
        ha_rest: HARestClient,
        ha_ws: HAWebSocketClient,
        event_engine: EventEngine,
        context_engine: ContextEngine,
        ai_brain: AIBrain,
        action_gateway: ActionGateway,
        memory_engine: MemoryEngine,
        notifier: ZaloNotifier | None = None,
    ) -> None:
        self.config = config
        self.ha_rest = ha_rest
        self.ha_ws = ha_ws
        self.event_engine = event_engine
        self.context_engine = context_engine
        self.ai_brain = ai_brain
        self.action_gateway = action_gateway
        self.memory_engine = memory_engine
        self.notifier = notifier

        self.managers = {
            "home_manager": HomeManager(),
            "energy_manager": EnergyManager(),
            "security_manager": SecurityManager(),
            "environment_manager": EnvironmentManager(),
        }

        self._stop_event = asyncio.Event()
        self._ws_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._utilities_task: asyncio.Task[None] | None = None
        self._started_at = time.time()
        self._last_ha_sync_ok = False
        self._ha_sync_failed = False
        self._last_ai_ok = False
        self._sqlite_integrity: dict[str, Any] = {"ok": True, "result": "pending"}
        self._bg_task_errors: int = 0
        self._eval_lock = asyncio.Lock()
        self._vision_lock = asyncio.Lock()
        self._runtime_mode: str = config.mode
        self._kill_switch_verified: bool = False
        self._kill_switch_source: str = "unverified_init"
        if hasattr(self.ha_rest, "set_kill_switch_checker"):
            self.ha_rest.set_kill_switch_checker(lambda: self.action_gateway._policy.kill_switch_active)
        self.action_gateway.attach_memory(self.memory_engine)
        # Track manual user adjustments on climate.* and fan.* so AI respects them
        self._climate_user_override_ts: dict[str, float] = {}
        self._fan_user_override_ts: dict[str, float] = {}
        # Pending auto-off tasks for security deterrent lights turned ON from off -> on
        self._security_auto_off_tasks: dict[str, asyncio.Task[None]] = {}
        # Per-manager cooldown for non-critical event batches to avoid LLM bursts
        self._last_manager_run_ts: dict[str, float] = {}
        # Per-camera cooldown for Vision intruder alerts (prevent repeated alerts during one visit)
        self._last_camera_alert_ts: dict[str, float] = {}
        # Track fallback transition so we only alert Zalo once when switching to backup
        self._was_using_fallback: bool = False
        # Latch AI failure anomaly so watchdog doesn't spam DB every 30s during prolonged outage
        self._ai_fail_anomaly_logged: bool = False
        # Track background event-batch tasks so critical events never block HA WebSocket reading
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # Dynamic AI-powered natural conversational voice for Zalo & Google Home TTS
        self.voice_engine = ButlerVoiceEngine(
            ai_brain=self.ai_brain,
            context_engine=self.context_engine,
            cfg=config.settings.get("butler_voice"),
        )
        if self.notifier is not None:
            self.notifier.attach_voice(self.voice_engine)
        # 15 practical household butler utilities
        self.utilities = ButlerUtilitiesEngine(self, cfg=config.settings.get("butler_utilities"))
        if self.notifier is not None:
            self.notifier.attach_tts_mirror(self.utilities.speak_zalo_mirror)
        # Stage 3-5: Tool Registry, ModelRouter, Reasoning, ApprovalQueue, Planning, Proactive & Learning
        self.tool_registry = ToolRegistry(self)
        self.model_router = ModelRouter(self.ai_brain, cfg=config.settings.get("model_router"))
        self.reasoning_engine = ReasoningEngine(self.tool_registry, self.model_router, max_steps=3)
        # Phase 1.1: Read-only Situational Context Model & Action-Demand DataQuality
        self.context_model = SituationalContextModel(self)
        # Phase 1.2: Sole capability-bound SingleAutonomyGate + one-shot OriginGrants (fail-closed)
        self.autonomy_gate = SingleAutonomyGate.bind_to_gateway(self, self.action_gateway)
        _origin_grants = self.autonomy_gate.issue_origin_grants()
        self._ui_origin_grant: OriginGrant = _origin_grants["user_direct_ui"]
        self._preset_origin_grant: OriginGrant = _origin_grants["user_preset_rule"]
        self._chat_origin_grant: OriginGrant = _origin_grants["chat_ai_extracted"]
        self._ai_origin_grant: OriginGrant = _origin_grants["ai_proactive"]
        self.approval_queue = ApprovalQueue(
            self.memory_engine,
            self.action_gateway,
            self.context_engine,
            notifier=self.notifier,
            autonomy_gate=self.autonomy_gate,
        )
        self.learning_engine = LearningEngine(self.memory_engine, min_occurrences=3, min_distinct_days=2)
        from house_manager.engines.predictive_engine import PredictiveEngine
        from house_manager.engines.family_intelligence import FamilyIntelligenceEngine
        from house_manager.engines.conversation_task_tracker import ConversationTaskTracker
        from house_manager.engines.observability_engine import SelfObservabilityEngine
        from house_manager.engines.audit_logger import StructuredAuditLogger
        from pathlib import Path as _Path

        _log_dir = getattr(config, "log_dir", None) or (_Path(getattr(config, "base_dir", ".")) / "logs")
        self.audit_logger = StructuredAuditLogger(_log_dir)
        if hasattr(self.action_gateway, "attach_audit_logger"):
            self.action_gateway.attach_audit_logger(self.audit_logger)

        self.predictive_engine = PredictiveEngine(self.memory_engine)
        self.family_intelligence = FamilyIntelligenceEngine(self.memory_engine)
        self.task_tracker = ConversationTaskTracker(self.memory_engine)
        self.observability_engine = SelfObservabilityEngine(self)
        self.approval_queue.on_resolution(self.learning_engine.record_approval_feedback)
        # Phase 1.4: Reflection, 6-Source Causal Attribution & 0-LLM Decision Explainability
        _prov_cfg = config.settings.get("provenance") or {}
        self.source_classifier = StateChangeSourceClassifier(
            addon_user_id=_prov_cfg.get("addon_user_id"),
            human_user_ids=_prov_cfg.get("human_user_ids"),
            integration_user_ids=_prov_cfg.get("integration_user_ids"),
        )
        self.causal_analyzer = CausalOverrideAnalyzer()
        self.self_evaluator = SelfEvaluator(
            source_classifier=self.source_classifier,
            causal_analyzer=self.causal_analyzer,
        )
        self.decision_explainer = DecisionExplainer(self.memory_engine)
        self.planning_engine = PlanningEngine(self)
        self.proactive_engine = ProactiveEngine(self)
        self.hazard_monitor = HazardMonitor(
            ha_rest=self.ha_rest,
            context_engine=self.context_engine,
            notifier=self.notifier,
            utilities=getattr(self, "utilities", None),
            memory_engine=self.memory_engine,
            settings=self.config.settings,
        )
        self.two_way_comms = TwoWayCommsEngine(self)
        # Phase 1.5: Selective Cognitive Router, Epistemic Chat Context Builder & Thin Orchestrator
        self.cognitive_router = CognitiveRouter()
        self.chat_context_builder = ChatContextBuilder(self)
        self.cognitive_orchestrator = CognitiveOrchestrator(
            self,
            router=self.cognitive_router,
            ctx_builder=self.chat_context_builder,
        )
        self._behavioral_ingest_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=128)
        self._behavioral_ingest_worker_task: asyncio.Task[None] | None = None
        self._behavioral_ingest_dropped: int = 0
        self._behavioral_ingest_stopping: bool = False
        self._manual_root_contexts: dict[str, tuple[float, str | None]] = {}
        self._memory_lifecycle_task: asyncio.Task[None] | None = None
        from house_manager.engines.memory_lifecycle import MemoryLifecycleManager

        _ml_raw = config.settings.get("memory_lifecycle") if isinstance(config.settings, dict) else None
        _ml_cfg = _ml_raw if isinstance(_ml_raw, dict) else {}

        def _safe_float(val: Any, default: float, min_val: float) -> float:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return default
            f = float(val)
            if not math.isfinite(f) or f < min_val:
                return default
            return f

        _ml_enabled = _ml_cfg.get("enabled") if isinstance(_ml_cfg.get("enabled"), bool) else False
        self.memory_lifecycle = MemoryLifecycleManager(
            self.memory_engine,
            enabled=_ml_enabled,
            startup_delay_sec=_safe_float(_ml_cfg.get("startup_delay_sec"), 60.0, 0.0),
            rollup_interval_sec=_safe_float(_ml_cfg.get("rollup_interval_sec"), 21600.0, 60.0),
            daily_interval_sec=_safe_float(_ml_cfg.get("daily_interval_sec"), 86400.0, 60.0),
        )
        self.apply_entity_filter()

    def collect_referenced_entities(self) -> set[str]:
        """Collect all entity_ids actively referenced by house_profile, settings, and custom utilities."""
        custom_items = self.utilities.list_custom_utilities() if hasattr(self, "utilities") else []
        return collect_referenced_entities(
            house_profile=self.config.house_profile,
            settings=self.config.settings,
            custom_utilities=custom_items,
        )

    def apply_entity_filter(self, filter_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Apply entity_filter rules to ContextEngine & EventEngine using live referenced entities."""
        cfg = filter_cfg if filter_cfg is not None else self.config.settings.get("entity_filter")
        refs = self.collect_referenced_entities()
        stats = self.context_engine.configure_entity_filter(cfg, referenced_entities=refs)
        if hasattr(self.event_engine, "set_entity_filter"):
            self.event_engine.set_entity_filter(
                self.context_engine.should_track_entity,
                self.context_engine.record_raw_state_only,
            )
        return stats

    async def save_entity_filter(self, filter_cfg: dict[str, Any]) -> dict[str, Any]:
        """Persist entity_filter to settings.yaml & SQLite and apply immediately without restart."""
        import yaml as _yaml

        normalized = normalize_entity_filter_config(filter_cfg)
        self.config.settings["entity_filter"] = normalized
        try:
            cfg_dir = self.config.config_dir
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "settings.yaml").write_text(
                _yaml.safe_dump(self.config.settings, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Could not write entity_filter to settings.yaml: %s", exc)
        if hasattr(self.memory_engine, "save_house_profile"):
            try:
                await self.memory_engine.save_house_profile("entity_filter", normalized)
            except Exception as exc:
                logger.debug("Could not persist entity_filter to SQLite: %s", exc)
        stats = self.apply_entity_filter(normalized)
        logger.info(
            "Updated entity_filter: mode=%s tracked=%d/%d (excluded=%d, -%d%%)",
            normalized["mode"],
            stats["tracked_count"],
            stats["total_ha_entities"],
            stats["excluded_count"],
            stats["saved_pct"],
        )
        return stats

    @property
    def current_mode(self) -> str:
        return self._runtime_mode

    @property
    def autonomy_mode(self) -> str:
        return normalize_autonomy_mode(self._runtime_mode)

    def set_mode(self, new_mode: str) -> None:
        mapped = to_legacy_policy_mode(new_mode)
        valid_modes = set(self.config.policies.get("modes", {}).keys())
        if mapped not in valid_modes:
            raise ValueError(f"Mode không hợp lệ: {new_mode}. Hợp lệ: {sorted(valid_modes)} hoặc OBSERVE/SUGGEST/AUTO")
        self._runtime_mode = mapped
        logger.info("Supervisor mode switched to: %s (%s)", mapped, normalize_autonomy_mode(mapped))

    @property
    def kill_switch_active(self) -> bool:
        return bool(self.action_gateway._policy.kill_switch_active)

    def get_kill_switch_state(self) -> dict[str, Any]:
        return {
            **self.action_gateway._policy.get_kill_switch_state(),
            "verified": self._kill_switch_verified,
            "source": self._kill_switch_source,
        }

    async def set_kill_switch(self, enabled: bool, reason: str = "") -> dict[str, Any]:
        state = self.action_gateway._policy.set_kill_switch(enabled, reason=reason)
        persisted = await self.persist_runtime_override("kill_switch", state)
        if persisted:
            self._kill_switch_verified = True
            self._kill_switch_source = "sqlite_persisted"
        else:
            self._kill_switch_verified = False
            self._kill_switch_source = "ram_unpersisted_error"
            logger.error("Failed to persist Emergency Kill Switch state (enabled=%s)", enabled)
            if not enabled:
                state = self.action_gateway._policy.set_kill_switch(
                    True, reason="fail_closed_persist_error"
                )
        return self.get_kill_switch_state()

    def _env_llm_baseline(self) -> str:
        prov = self.config.env.llm_provider.lower().strip()
        model = (
            self.config.env.ninerouter_model
            if prov == "9router"
            else self.config.env.ai_proxy_model
            if prov == "ai_proxy_router"
            else self.config.env.ollama_model
        )
        fb = self.config.env.llm_fallback_provider.lower().strip()
        return f"{prov}|{model.strip()}|{fb}"

    def _env_zalo_baseline(self) -> bool:
        notif_cfg = self.config.settings.get("notifications") or {}
        zalo_en = bool(notif_cfg.get("enabled", True))
        if self.config.env.zalo_enabled.strip():
            zalo_en = self.config.env.zalo_enabled.strip().lower() in ("1", "true", "yes", "on")
        return zalo_en

    async def persist_runtime_override(self, key: str, payload: dict[str, Any]) -> bool:
        """Persist UI-switched runtime settings (mode, llm, zalo_enabled, kill_switch) in SQLite across restarts."""
        if not hasattr(self.memory_engine, "get_house_profile"):
            return False
        try:
            saved = await self.memory_engine.get_house_profile("runtime_overrides") or {}
            if not isinstance(saved, dict):
                saved = {}
            saved[key] = payload
            await self.memory_engine.save_house_profile("runtime_overrides", saved)
            return True
        except Exception as exc:
            logger.error("Could not persist runtime_override '%s': %s", key, exc)
            return False

    async def restore_runtime_overrides(self) -> None:
        """Restore persisted Kill Switch (fail-closed on DB/parse failure) and UI-switched overrides."""
        if not hasattr(self.memory_engine, "get_house_profile"):
            self.action_gateway._policy.set_kill_switch(True, reason="fail_closed_missing_memory_engine")
            self._kill_switch_verified = False
            self._kill_switch_source = "fail_closed_missing_memory"
            logger.error("Emergency Kill Switch FAIL-CLOSED: memory_engine lacks persistence reader")
            return
        try:
            saved = await self.memory_engine.get_house_profile("runtime_overrides")
        except Exception as exc:
            self.action_gateway._policy.set_kill_switch(True, reason="fail_closed_db_read_error")
            self._kill_switch_verified = False
            self._kill_switch_source = "fail_closed_db_error"
            logger.error("Emergency Kill Switch FAIL-CLOSED due to persistence read error: %s", exc)
            return

        if saved is None:
            self._kill_switch_verified = True
            self._kill_switch_source = "default_fresh_db"
            logger.info("Emergency Kill Switch verified: DEACTIVATED (source=default_fresh_db)")
            return

        if not isinstance(saved, dict):
            self.action_gateway._policy.set_kill_switch(True, reason="fail_closed_corrupted_overrides")
            self._kill_switch_verified = False
            self._kill_switch_source = "fail_closed_corrupted_overrides"
            logger.error("Emergency Kill Switch FAIL-CLOSED: runtime_overrides payload corrupted (%s)", type(saved).__name__)
            return

        if "kill_switch" in saved:
            ks_ov = saved.get("kill_switch")
            if isinstance(ks_ov, dict) and isinstance(ks_ov.get("enabled"), bool):
                self.action_gateway._policy.set_kill_switch(
                    ks_ov["enabled"],
                    reason=str(ks_ov.get("reason") or ""),
                )
                self._kill_switch_verified = True
                self._kill_switch_source = "sqlite_persisted"
                if ks_ov["enabled"]:
                    logger.warning("Restored persisted Emergency Kill Switch: ACTIVE (source=sqlite_persisted, verified=True)")
                else:
                    logger.info("Restored persisted Emergency Kill Switch: DEACTIVATED (source=sqlite_persisted, verified=True)")
            else:
                self.action_gateway._policy.set_kill_switch(True, reason="fail_closed_invalid_kill_switch_record")
                self._kill_switch_verified = False
                self._kill_switch_source = "fail_closed_invalid_record"
                logger.error("Emergency Kill Switch FAIL-CLOSED: invalid kill_switch record in persistence")
        else:
            self._kill_switch_verified = True
            self._kill_switch_source = "default_no_override"
            logger.info("Emergency Kill Switch verified: DEACTIVATED (source=default_no_override)")

        mode_ov = saved.get("mode")
        if isinstance(mode_ov, dict) and mode_ov.get("env_baseline") == self.config.mode:
            val = str(mode_ov.get("value") or "")
            if val in set(self.config.policies.get("modes", {}).keys()):
                self._runtime_mode = val
                logger.info("Restored persisted runtime mode: %s", val)

        zalo_ov = saved.get("zalo_enabled")
        if (
            self.notifier is not None
            and isinstance(zalo_ov, dict)
            and zalo_ov.get("env_baseline") == self._env_zalo_baseline()
            and isinstance(zalo_ov.get("value"), bool)
        ):
            self.notifier.enabled = zalo_ov["value"]
            logger.info("Restored persisted zalo_enabled: %s", zalo_ov["value"])

        llm_ov = saved.get("llm")
        if isinstance(llm_ov, dict) and llm_ov.get("env_baseline") == self._env_llm_baseline():
            prov = str(llm_ov.get("provider") or "").strip().lower()
            model = str(llm_ov.get("model") or "").strip()
            fb = llm_ov.get("fallback_provider")
            if prov in ("9router", "ai_proxy_router", "ollama"):
                self.ai_brain.switch_model(
                    prov,
                    model,
                    fallback_provider=str(fb) if fb is not None else None,
                )
                logger.info("Restored persisted LLM override: %s / %s", prov, model or "auto")

        voice_ov = saved.get("butler_voice")
        if isinstance(voice_ov, dict):
            use_ai = voice_ov.get("use_ai_generation")
            style = voice_ov.get("style")
            try:
                self.voice_engine.set_options(
                    use_ai_generation=use_ai if isinstance(use_ai, bool) else None,
                    style=str(style) if isinstance(style, str) and style else None,
                )
            except ValueError:
                pass

        prov_cfgs = saved.get("provider_configs")
        if isinstance(prov_cfgs, dict) and hasattr(self.ai_brain, "configure_provider"):
            for p_name, p_cfg in prov_cfgs.items():
                if p_name not in ("9router", "ai_proxy_router", "ollama") or not isinstance(p_cfg, dict):
                    continue
                try:
                    self.ai_brain.configure_provider(
                        p_name,
                        base_url=p_cfg.get("base_url"),
                        api_key=p_cfg.get("api_key"),
                        clear_api_key=(p_cfg.get("api_key") == ""),
                        model=p_cfg.get("model"),
                        vision_model=p_cfg.get("vision_model"),
                    )
                except Exception as exc:
                    logger.debug("Could not restore provider_config for %s: %s", p_name, exc)

        saved_timeout = saved.get("primary_remote_timeout_sec")
        if isinstance(saved_timeout, (int, float)) and not isinstance(saved_timeout, bool):
            self.ai_brain.primary_remote_timeout_sec = max(10.0, min(180.0, float(saved_timeout)))

        # Restore persisted entity_filter from SQLite if settings.yaml still holds inactive defaults
        try:
            saved_ef = await self.memory_engine.get_house_profile("entity_filter")
            cur_ef = normalize_entity_filter_config(self.config.settings.get("entity_filter"))
            if isinstance(saved_ef, dict) and cur_ef == DEFAULT_ENTITY_FILTER_CONFIG:
                restored_ef = normalize_entity_filter_config(saved_ef)
                self.config.settings["entity_filter"] = restored_ef
                logger.info("Restored persisted entity_filter from SQLite: mode=%s", restored_ef["mode"])
        except Exception:
            pass

    async def reload_house_config(self, *, sync_feature_toggles_from_settings: bool = False) -> None:
        """Hot-reload settings.yaml, policies.yaml, and house_profile.yaml from CONFIG_DIR without restart."""
        from house_manager.config import load_yaml
        from house_manager.engines.policy_engine import PolicyEngine

        cfg_dir = self.config.config_dir
        self.config.settings = load_yaml(cfg_dir / "settings.yaml")
        self.config.policies = load_yaml(cfg_dir / "policies.yaml")
        self.config.house_profile = load_yaml(cfg_dir / "house_profile.yaml")
        self.context_engine.update_house_profile(self.config.house_profile)
        if self.config.house_profile and hasattr(self.memory_engine, "save_house_profile"):
            await self.memory_engine.save_house_profile("default", self.config.house_profile)

        soc_eid = (
            (self.config.house_profile.get("house") or {})
            .get("energy_system", {})
            .get("key_entities", {})
            .get("battery_soc")
        )
        self.event_engine.set_battery_soc_entity(soc_eid)

        prev_ks = self.action_gateway._policy.get_kill_switch_state()
        new_policy = PolicyEngine(
            self.config.policies,
            energy_limits=self.config.settings.get("energy_limits"),
        )
        if prev_ks.get("enabled"):
            new_policy.set_kill_switch(True, reason=str(prev_ks.get("reason") or ""))
        self.action_gateway._policy = new_policy
        if hasattr(self.ha_rest, "set_kill_switch_checker"):
            self.ha_rest.set_kill_switch_checker(lambda: self.action_gateway._policy.kill_switch_active)
        self.action_gateway.attach_memory(self.memory_engine)
        llm_cfg = self.config.settings.get("llm") or {}
        if hasattr(self.ai_brain, "reload_pool_config"):
            self.ai_brain.reload_pool_config(llm_cfg.get("ninerouter_pool"))

        notif_cfg = self.config.settings.get("notifications") or {}
        if self.notifier is not None:
            self.notifier.domain = str(notif_cfg.get("domain", self.notifier.domain))
            self.notifier.service = str(notif_cfg.get("service", self.notifier.service))
            if "notify_on_action" in notif_cfg:
                self.notifier.notify_on_action = bool(notif_cfg["notify_on_action"])
            if "notify_on_anomaly" in notif_cfg:
                self.notifier.notify_on_anomaly = bool(notif_cfg["notify_on_anomaly"])
            if "notify_on_startup" in notif_cfg:
                self.notifier.notify_on_startup = bool(notif_cfg["notify_on_startup"])
            if "dedup_sec" in notif_cfg:
                self.notifier._dedup_sec = float(notif_cfg["dedup_sec"])

        self.voice_engine.reload_config(self.config.settings.get("butler_voice"))
        self.utilities.reload_config(self.config.settings.get("butler_utilities"))
        await self.utilities.load_persisted_state(
            restore_feature_toggles=not sync_feature_toggles_from_settings
        )
        if sync_feature_toggles_from_settings:
            await self.utilities._persist_feature_toggles()
        self.apply_entity_filter()
        logger.info("Hot-reloaded house_profile, settings, and policies from %s", cfg_dir)

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            self._bg_task_errors += 1
            logger.error(
                "Unhandled exception in background task '%s': %s: %s",
                task.get_name(),
                type(exc).__name__,
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def _dispatch_event_batch(self, batch: list[NormalizedEvent]) -> None:
        """Schedule event batch processing off the WebSocket reader loop so LLM calls never stall WS heartbeats."""
        task = asyncio.create_task(self.handle_event_batch(batch), name="event_batch_dispatch")
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_task_done)

    async def start(self) -> None:
        """Initialize memory, recover interrupted approvals, sync HA states, and launch background WS + watchdog."""
        await self.memory_engine.initialize()
        if hasattr(self.memory_engine, "check_integrity"):
            self._sqlite_integrity = await self.memory_engine.check_integrity()
            if not self._sqlite_integrity.get("ok"):
                logger.error("SQLite integrity check reported issue: %s", self._sqlite_integrity)
        await self.approval_queue.initialize()
        if hasattr(self.approval_queue, "recover_interrupted"):
            await self.approval_queue.recover_interrupted()
        if hasattr(self.memory_engine, "recover_interrupted_executions"):
            await self.memory_engine.recover_interrupted_executions()
        await self.learning_engine.initialize()
        await self.predictive_engine.initialize()
        await self.family_intelligence.initialize()
        await self.task_tracker.initialize()
        await self.planning_engine.initialize()
        if hasattr(self.memory_engine, "prune_old_records"):
            await self.memory_engine.prune_old_records()
        if self.config.house_profile:
            await self.memory_engine.save_house_profile("default", self.config.house_profile)
        await self.restore_runtime_overrides()
        await self.utilities.load_persisted_state()
        self.apply_entity_filter()
        self.action_gateway.attach_memory(self.memory_engine)
        if self.notifier is not None:
            self.notifier.attach_context(self.context_engine)
            self.notifier.attach_voice(self.voice_engine)
            self.notifier.attach_tts_mirror(self.utilities.speak_zalo_mirror)
            self.action_gateway.attach_notifier(self.notifier)
        self.event_engine.on_state_update(self._on_state_changed)
        self.event_engine.on_batch(self._dispatch_event_batch)
        self.ha_ws._on_reconnect = self.sync_ha_states

        synced = await self.sync_ha_states()
        self._last_ai_ok = await self.ai_brain.health_check()

        self._ws_task = asyncio.create_task(self.ha_ws.run_forever(), name="ha_ws_listener")
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="supervisor_watchdog")
        self._utilities_task = asyncio.create_task(self._utilities_loop(), name="butler_utilities_loop")
        self.log_memory_lifecycle_preflight()
        binfo = get_build_info(
            db_path=self.config.db_file,
            config_dir=self.config.config_dir,
            is_ha_addon=self.config.is_ha_addon,
        )
        logger.info(
            "Supervisor started: version=%s commit=%s mode=%s pid=%s db=%s config_dir=%s",
            binfo["version"],
            binfo["commit_sha"],
            self._runtime_mode,
            binfo["pid"],
            binfo.get("db_path"),
            binfo.get("config_dir"),
        )
        if synced and self.notifier is not None and self.notifier.notify_on_startup:
            await self.notifier.send(
                title="🤖 AI House Manager đã khởi động",
                message=(
                    f"Chế độ: {self._runtime_mode}\n"
                    f"Home Assistant: {self.context_engine.entity_count} entities\n"
                    f"Model AI: {self.ai_brain.provider} / {self.ai_brain.active_model}"
                ),
            )

    async def _on_state_changed(self, entity_id: str, state_obj: dict[str, Any]) -> None:
        """Update ContextEngine, classify 6-source provenance, and run delayed causal reflection."""
        prev_obj = self.context_engine.get_state(entity_id)
        await self.context_engine.update_state(entity_id, state_obj)
        if hasattr(self, "hazard_monitor"):
            try:
                await self.hazard_monitor.handle_state_change(entity_id, state_obj)
            except Exception:
                logger.exception("Error in HazardMonitor.handle_state_change for %s", entity_id)
        if hasattr(self, "context_model"):
            self.context_model.observe_state_change(entity_id, prev_obj, state_obj)
        old_state_l = str((prev_obj or {}).get("state") or "").strip().lower()
        new_state = state_obj.get("state")
        new_state_l = str(new_state or "").strip().lower()
        # Never treat device disconnect/reconnect/fault transitions as manual user preferences
        if old_state_l in ("unavailable", "unknown") or new_state_l in ("unavailable", "unknown", ""):
            return
        recent = self.action_gateway.get_recent_ai_target(entity_id, window_sec=1800.0)

        # Phase 1.4: Strict 6-source provenance classification
        strictly_in_flight = bool(recent and recent.get("in_flight"))
        known_ai_ctx = (
            self.action_gateway.get_known_ai_context_ids()
            if hasattr(self.action_gateway, "get_known_ai_context_ids")
            else set()
        )
        ctx_meta = HARestClient.extract_context_meta(state_obj)
        if hasattr(self.memory_engine, "has_ai_context_id"):
            for cid in (ctx_meta.get("id"), ctx_meta.get("parent_id")):
                if cid and cid not in known_ai_ctx and await self.memory_engine.has_ai_context_id(cid):
                    known_ai_ctx.add(cid)
        recent_auto_ctx = (
            self.event_engine.get_recent_automation_context_ids()
            if hasattr(self.event_engine, "get_recent_automation_context_ids")
            else set()
        )
        src_cls = self.source_classifier.classify(
            entity_id,
            state_obj,
            known_ai_context_ids=known_ai_ctx,
            recent_automation_context_ids=recent_auto_ctx,
            is_ai_in_flight=strictly_in_flight,
        )
        if src_cls.source == PROVENANCE_AI_SELF:
            return
        manual_chain_ok, manual_root_uid = self._track_manual_context_chain(
            src_cls=src_cls,
            ctx_meta=ctx_meta,
            strictly_in_flight=strictly_in_flight,
        )
        self._enqueue_behavioral_ingest(
            entity_id=entity_id,
            prev_obj=prev_obj,
            state_obj=state_obj,
            src_cls=src_cls,
            ctx_meta=ctx_meta,
            strictly_in_flight=strictly_in_flight,
            manual_chain_ok=manual_chain_ok,
            manual_root_uid=manual_root_uid,
        )

        # Detect manual temperature or HVAC mode adjustment on climate.* entities
        if entity_id.startswith("climate."):
            new_temp = (state_obj.get("attributes") or {}).get("temperature")
            old_temp = (prev_obj.get("attributes") or {}).get("temperature") if prev_obj else None
            old_mode = str(prev_obj.get("state") or "").lower() if prev_obj else ""
            new_mode = str(new_state or "").lower()
            temp_changed = new_temp is not None and old_temp is not None and str(new_temp) != str(old_temp)
            mode_changed = (
                old_mode in ("cool", "dry", "fan_only", "heat_cool")
                and new_mode in ("cool", "dry", "fan_only", "heat_cool")
                and new_mode != old_mode
            )
            if temp_changed or mode_changed:
                is_our_recent = (
                    strictly_in_flight
                    or (
                        self.action_gateway.is_ai_action_in_flight(entity_id, grace_sec=12.0)
                        and src_cls.source != "user_manual_confirmed"
                    )
                )
                if not is_our_recent:
                    self._climate_user_override_ts[entity_id] = time.time()
                    if temp_changed:
                        logger.info(
                            "AC temperature change detected on %s (source=%s): %s°C -> %s°C",
                            entity_id,
                            src_cls.source,
                            old_temp,
                            new_temp,
                        )
                        await self.memory_engine.log_user_override(
                            entity_id=entity_id,
                            ai_state=f"{old_temp}°C",
                            user_state=f"{new_temp}°C",
                            note="Phát hiện thay đổi nhiệt độ điều hòa",
                            source=src_cls.source,
                        )
                    else:
                        logger.info(
                            "AC mode change detected on %s (source=%s): %s -> %s",
                            entity_id,
                            src_cls.source,
                            old_mode,
                            new_mode,
                        )
                        await self.memory_engine.log_user_override(
                            entity_id=entity_id,
                            ai_state=old_mode,
                            user_state=new_mode,
                            note="Phát hiện thay đổi chế độ điều hòa",
                            source=src_cls.source,
                        )

        # Detect manual speed adjustment on fan.* entities (ignore turning fan off -> 0%)
        if entity_id.startswith("fan."):
            new_pct = (state_obj.get("attributes") or {}).get("percentage")
            old_pct = (prev_obj.get("attributes") or {}).get("percentage") if prev_obj else None
            try:
                new_pct_val = float(new_pct) if new_pct is not None else None
            except (TypeError, ValueError):
                new_pct_val = None
            if (
                new_state == "on"
                and new_pct_val is not None
                and new_pct_val > 0
                and old_pct is not None
                and str(new_pct) != str(old_pct)
            ):
                is_our_recent = (
                    strictly_in_flight
                    or (
                        self.action_gateway.is_ai_action_in_flight(entity_id, grace_sec=12.0)
                        and src_cls.source != "user_manual_confirmed"
                    )
                )
                if not is_our_recent:
                    self._fan_user_override_ts[entity_id] = time.time()
                    logger.info(
                        "Fan speed change detected on %s (source=%s): %s%% -> %s%%",
                        entity_id,
                        src_cls.source,
                        old_pct,
                        new_pct,
                    )
                    await self.memory_engine.log_user_override(
                        entity_id=entity_id,
                        ai_state=f"{old_pct}%",
                        user_state=f"{new_pct}%",
                        note="Phát hiện thay đổi tốc độ quạt",
                        source=src_cls.source,
                    )

        # Phase 1.4: Delayed causal override reflection against recent verified AI evaluation
        eval_doc: dict[str, Any] | None = None
        if recent and recent.get("evaluation_id") and hasattr(self.memory_engine, "get_decision_evaluation"):
            eval_doc = await self.memory_engine.get_decision_evaluation(str(recent["evaluation_id"]))
        if eval_doc is None and hasattr(self.memory_engine, "get_latest_evaluation_for_entity"):
            eval_doc = await self.memory_engine.get_latest_evaluation_for_entity(entity_id, within_sec=1800.0)
        if eval_doc is not None:
            live_ctx = (
                self.context_model.build_context()
                if hasattr(self, "context_model") and hasattr(self.context_model, "build_context")
                else None
            )
            recent_evs = (
                self.event_engine.get_recent_events(limit=30)
                if hasattr(self.event_engine, "get_recent_events")
                else []
            )
            await self.self_evaluator.apply_delayed_override_reflection(
                self.memory_engine,
                evaluation_doc=eval_doc,
                entity_id=entity_id,
                new_state_obj=state_obj,
                before_state=recent.get("before") if recent else None,
                ai_after_state=recent.get("after") if recent else None,
                source_classification=src_cls,
                known_ai_context_ids=known_ai_ctx,
                recent_automation_context_ids=recent_auto_ctx,
                is_ai_in_flight=strictly_in_flight,
                live_context=live_ctx,
                recent_events=recent_evs,
            )

        if (
            recent
            and not recent.get("in_flight")
            and new_state != recent.get("after")
            and (time.time() - float(recent["ts"])) >= 2.0
            and (time.time() - float(recent["ts"])) <= 300.0
        ):
            if not entity_id.startswith("climate.") and not entity_id.startswith("fan."):
                logger.info(
                    "Post-AI state change detected on %s (source=%s): AI set '%s', new state '%s'",
                    entity_id,
                    src_cls.source,
                    recent.get("after"),
                    new_state,
                )
                await self.memory_engine.log_user_override(
                    entity_id=entity_id,
                    ai_state=recent.get("after"),
                    user_state=str(new_state),
                    note="Phát hiện thay đổi trạng thái sau hành động của AI",
                    source=src_cls.source,
                )
                self.action_gateway.clear_ai_target(entity_id)

    async def stop(self) -> None:
        self._behavioral_ingest_stopping = True
        if not self._behavioral_ingest_queue.empty():
            try:
                await self.flush_behavioral_ingest_queue(timeout_sec=1.5)
            except asyncio.TimeoutError:
                rem = self._behavioral_ingest_queue.qsize()
                self._behavioral_ingest_dropped += rem
                logger.warning("Shutdown behavioral ingest drain timed out; %d queued event(s) dropped.", rem)
        lc_task = self._memory_lifecycle_task
        if lc_task is not None and not lc_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(lc_task), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("Shutdown memory lifecycle wait timed out; cancelling active lifecycle task.")
                lc_task.cancel()
                try:
                    await lc_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
        self._stop_event.set()
        self.ha_ws.stop()
        if hasattr(self.event_engine, "stop"):
            self.event_engine.stop()
        tasks_to_cancel = [
            self._ws_task,
            self._watchdog_task,
            self._utilities_task,
            self._behavioral_ingest_worker_task,
            self._memory_lifecycle_task,
            *self._security_auto_off_tasks.values(),
            *list(self._bg_tasks),
        ]
        for task in tasks_to_cancel:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._security_auto_off_tasks.clear()
        self._bg_tasks.clear()
        if hasattr(self.ai_brain, "close"):
            await self.ai_brain.close()
        await self.ha_rest.close()
        await self.memory_engine.close()
        logger.info("Supervisor stopped cleanly.")

    def get_owner_ha_user_ids(self) -> frozenset[str]:
        """Return validated HA owner user IDs from config.settings['provenance'] (empty by default)."""
        settings = getattr(self.config, "settings", None)
        if not isinstance(settings, dict):
            return frozenset()
        prov_cfg = settings.get("provenance")
        if not isinstance(prov_cfg, dict):
            return frozenset()
        raw_owners = prov_cfg.get("owner_ha_user_ids")
        if raw_owners is None:
            raw_owners = prov_cfg.get("human_user_ids")
        if not isinstance(raw_owners, (list, tuple, set, frozenset)):
            return frozenset()
        return frozenset(str(x).strip() for x in raw_owners if isinstance(x, str) and x.strip())

    def get_memory_lifecycle_preflight(self) -> dict[str, Any]:
        """Read-only preflight status for memory lifecycle & owner provenance mapping (never leaks IDs)."""
        owners = self.get_owner_ha_user_ids()
        owner_count = len(owners)
        ml_enabled = bool(getattr(self.memory_lifecycle, "enabled", False))
        if not ml_enabled:
            return {
                "status": "disabled",
                "owner_mapping_configured": owner_count > 0,
                "owner_count": owner_count,
                "warning": None,
            }
        if owner_count == 0:
            return {
                "status": "warning_missing_owner_mapping",
                "owner_mapping_configured": False,
                "owner_count": 0,
                "warning": (
                    "Chưa cấu hình provenance.owner_ha_user_ids; "
                    "behavioral ingestion user_manual_confirmed sẽ không chấp nhận sự kiện từ chủ nhà."
                ),
            }
        return {
            "status": "ready",
            "owner_mapping_configured": True,
            "owner_count": owner_count,
            "warning": None,
        }

    def log_memory_lifecycle_preflight(self) -> dict[str, Any]:
        """Log preflight warning if memory lifecycle is enabled without owner mapping."""
        pf = self.get_memory_lifecycle_preflight()
        if pf["status"] == "warning_missing_owner_mapping":
            logger.warning("Memory lifecycle preflight: %s", pf["warning"])
        return pf

    def get_production_readiness(self) -> dict[str, Any]:
        """Return read-only production readiness & blocker summary (never exposes IDs or secrets)."""
        owners = self.get_owner_ha_user_ids()
        owner_count = len(owners)
        ml_enabled = bool(getattr(self.memory_lifecycle, "enabled", False))
        integrity_ok = bool(self._sqlite_integrity.get("ok", True))
        blockers: list[str] = []
        if owner_count == 0:
            blockers.append("missing_owner_ha_user_ids")
        if not integrity_ok:
            blockers.append("sqlite_integrity_failed")
        if not ml_enabled:
            blockers.append("memory_lifecycle_disabled")
        return {
            "trusted_ha_user_source": "ha_websocket_context.user_id",
            "owner_mapping_configured": owner_count > 0,
            "owner_count": owner_count,
            "memory_lifecycle_enabled": ml_enabled,
            "ingest_queue_maxsize": int(getattr(self._behavioral_ingest_queue, "maxsize", 0)),
            "ingest_queue_dropped": int(self._behavioral_ingest_dropped),
            "sqlite_integrity_ok": integrity_ok,
            "blockers": blockers,
            "ready_for_activation": bool(owner_count > 0 and integrity_ok),
        }

    def _is_verified_manual_root(
        self,
        *,
        src_cls: Any,
        ctx_meta: dict[str, Any],
        strictly_in_flight: bool,
    ) -> bool:
        """True for genuine HA owner UI actions or physical device actions without automation parent."""
        if strictly_in_flight:
            return False
        parent_id = (ctx_meta.get("parent_id") or "").strip()
        if parent_id:
            return False
        src_source = getattr(src_cls, "source", None)
        if src_source == "user_manual_confirmed":
            return True
        ha_uid = (ctx_meta.get("user_id") or "").strip() or None
        if ha_uid is not None:
            return src_source == "user_origin_unverified" and ha_uid in self.get_owner_ha_user_ids()
        return src_source == "unknown"

    def _track_manual_context_chain(
        self,
        *,
        src_cls: Any,
        ctx_meta: dict[str, Any],
        strictly_in_flight: bool,
    ) -> tuple[bool, str | None]:
        """Track short-lived (15s) context chains from genuine manual/physical switches to template fans."""
        now_m = time.monotonic()
        expired = [k for k, (ts_m, _) in self._manual_root_contexts.items() if (now_m - ts_m) > 15.0]
        for k in expired:
            self._manual_root_contexts.pop(k, None)

        if strictly_in_flight:
            return False, None

        ctx_id = (ctx_meta.get("id") or "").strip()
        parent_id = (ctx_meta.get("parent_id") or "").strip()
        ha_uid = (ctx_meta.get("user_id") or "").strip() or None

        if self._is_verified_manual_root(
            src_cls=src_cls,
            ctx_meta=ctx_meta,
            strictly_in_flight=strictly_in_flight,
        ):
            if ctx_id:
                if len(self._manual_root_contexts) >= 256:
                    oldest_k = next(iter(self._manual_root_contexts))
                    self._manual_root_contexts.pop(oldest_k, None)
                self._manual_root_contexts[ctx_id] = (now_m, ha_uid)
            return True, ha_uid

        if parent_id and parent_id in self._manual_root_contexts:
            root_ts, root_uid = self._manual_root_contexts[parent_id]
            if (now_m - root_ts) <= 15.0:
                if ctx_id:
                    if len(self._manual_root_contexts) >= 256:
                        oldest_k = next(iter(self._manual_root_contexts))
                        self._manual_root_contexts.pop(oldest_k, None)
                    self._manual_root_contexts[ctx_id] = (root_ts, root_uid)
                return True, root_uid
        return False, None

    def _enqueue_behavioral_ingest(
        self,
        *,
        entity_id: str,
        prev_obj: dict[str, Any] | None,
        state_obj: dict[str, Any],
        src_cls: Any,
        ctx_meta: dict[str, Any],
        strictly_in_flight: bool,
        manual_chain_ok: bool = False,
        manual_root_uid: str | None = None,
    ) -> None:
        """Bounded, fail-safe enqueue into BehavioralIngestEngine for verified user_manual_confirmed events."""
        import datetime as _dt

        from house_manager.engines.behavioral_ingest import ALLOWED_BEHAVIORAL_DOMAINS, BehavioralEvent
        from house_manager.engines.memory_context_adapter import normalize_season_hint
        from house_manager.engines.sqlite_conn import LOGICAL_DAY_TZ

        if self._stop_event.is_set() or self._behavioral_ingest_stopping:
            return
        domain = entity_id.split(".", 1)[0].strip().lower() if "." in entity_id else ""
        if domain not in ALLOWED_BEHAVIORAL_DOMAINS:
            return
        if strictly_in_flight or self.action_gateway.is_ai_action_in_flight(entity_id, grace_sec=12.0):
            return
        parent_id = (ctx_meta.get("parent_id") or "").strip()
        is_direct_manual = self._is_verified_manual_root(
            src_cls=src_cls,
            ctx_meta=ctx_meta,
            strictly_in_flight=strictly_in_flight,
        )
        is_template_fan_sync = domain == "fan" and manual_chain_ok and bool(parent_id)
        if not is_direct_manual and not is_template_fan_sync:
            return

        new_state = state_obj.get("state")
        old_state = (prev_obj or {}).get("state") if prev_obj else None
        if domain == "climate":
            nt = (state_obj.get("attributes") or {}).get("temperature")
            ot = ((prev_obj or {}).get("attributes") or {}).get("temperature") if prev_obj else None
            if nt is not None and str(nt) != str(ot):
                to_val = f"{nt}°C"
                from_val = f"{ot}°C" if ot is not None else (str(old_state) if old_state is not None else None)
            else:
                to_val = str(new_state or "")
                from_val = str(old_state) if old_state is not None else None
        elif domain == "fan":
            npct = (state_obj.get("attributes") or {}).get("percentage")
            opct = ((prev_obj or {}).get("attributes") or {}).get("percentage") if prev_obj else None
            if str(new_state or "").lower() == "on" and npct is not None and str(npct) != str(opct):
                to_val = f"{npct}%"
                from_val = f"{opct}%" if opct is not None else (str(old_state) if old_state is not None else None)
            else:
                to_val = str(new_state or "")
                from_val = str(old_state) if old_state is not None else None
        else:
            to_val = str(new_state or "")
            from_val = str(old_state) if old_state is not None else None

        if not to_val.strip() or (from_val is not None and from_val == to_val):
            return

        ha_uid = manual_root_uid if is_template_fan_sync else ((ctx_meta.get("user_id") or "").strip() or None)
        ha_cid = (ctx_meta.get("id") or "").strip() or None
        channel = "ha_ui" if ha_uid else "ha_physical"
        actor_id = ha_uid if ha_uid else f"ha_physical:{entity_id}"

        raw_ts = state_obj.get("last_updated") or state_obj.get("last_changed")
        ev_ts: Any = None
        if isinstance(raw_ts, str) and raw_ts.strip():
            try:
                parsed_dt = _dt.datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                if parsed_dt.tzinfo is not None:
                    ev_ts = parsed_dt
            except ValueError:
                ev_ts = None
        if ev_ts is None:
            ev_ts = _dt.datetime.now(tz=LOGICAL_DAY_TZ)

        snap = self.context_engine.build_snapshot()
        season = normalize_season_hint((snap.get("season") or {}).get("name")) or "unknown"
        ev = BehavioralEvent(
            entity_id=entity_id,
            domain=domain,
            ts=ev_ts,
            from_state=from_val,
            to_state=to_val,
            channel=channel,
            actor_id=actor_id,
            ha_context_id=ha_cid,
            ha_parent_id=None,
            ha_user_id=ha_uid,
            season=season,
        )
        try:
            self._behavioral_ingest_queue.put_nowait(ev)
        except asyncio.QueueFull:
            self._behavioral_ingest_dropped += 1
            logger.warning(
                "Behavioral ingest queue full (maxsize=128, dropped=%d); dropping event for %s.",
                self._behavioral_ingest_dropped,
                entity_id,
            )
            return

        if self._behavioral_ingest_worker_task is None or self._behavioral_ingest_worker_task.done():
            self._behavioral_ingest_worker_task = asyncio.create_task(
                self._behavioral_ingest_worker(),
                name="behavioral_ingest_worker",
            )

    async def _behavioral_ingest_worker(self) -> None:
        """Single bounded worker draining _behavioral_ingest_queue without crashing WS handlers."""
        from house_manager.engines.behavioral_ingest import BehavioralIngestEngine

        owner_ids = self.get_owner_ha_user_ids()

        while not self._stop_event.is_set():
            try:
                ev = await asyncio.wait_for(self._behavioral_ingest_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if self._behavioral_ingest_queue.empty():
                    break
                continue
            try:
                conn = getattr(self.memory_engine, "_conn", None)
                lock = getattr(self.memory_engine, "_write_lock", None)
                if conn is not None and lock is not None:
                    eng = BehavioralIngestEngine(conn, lock, owner_ha_user_ids=owner_ids)
                    await eng.ingest_event(ev)
            except Exception as exc:
                logger.warning("Behavioral ingest failed safely for %s: %s", ev.entity_id, exc)
            finally:
                self._behavioral_ingest_queue.task_done()

    async def flush_behavioral_ingest_queue(self, timeout_sec: float = 5.0) -> None:
        """Wait for queued behavioral ingest events to drain (used in tests/shutdown)."""
        if not self._behavioral_ingest_queue.empty():
            await asyncio.wait_for(self._behavioral_ingest_queue.join(), timeout=timeout_sec)

    def _trigger_memory_lifecycle_task(self) -> bool:
        """Trigger at most one non-blocking memory_lifecycle.tick() task when enabled and not stopping."""
        if not self.memory_lifecycle.enabled:
            return False
        if self._stop_event.is_set() or self._behavioral_ingest_stopping:
            return False
        if self._memory_lifecycle_task is not None and not self._memory_lifecycle_task.done():
            return False
        self._memory_lifecycle_task = asyncio.create_task(
            self._run_memory_lifecycle_once(),
            name="memory_lifecycle_tick",
        )
        return True

    async def _run_memory_lifecycle_once(self) -> None:
        try:
            await self.memory_lifecycle.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in background MemoryLifecycleManager tick")

    async def sync_ha_states(self) -> bool:
        """Pull full state snapshot from HA REST API."""
        token = self.config.env.ha_token
        if not token or token == "replace_with_long_lived_access_token":
            logger.warning("HA_TOKEN chưa được cấu hình; bỏ qua sync_ha_states.")
            self._last_ha_sync_ok = False
            return False
        try:
            states = await self.ha_rest.get_states()
            self.context_engine.load_all_states(states)
            self._last_ha_sync_ok = True
            self._ha_sync_failed = False
            if hasattr(self, "hazard_monitor"):
                try:
                    await self.hazard_monitor.scan_all()
                except Exception:
                    logger.exception("Error in HazardMonitor.scan_all during sync_ha_states")
            ef_stats = self.context_engine.get_entity_filter_stats()
            if ef_stats.get("excluded_count", 0) > 0:
                logger.info(
                    "Synced %d/%d entities from Home Assistant (filtered out %d, -%d%%).",
                    ef_stats["tracked_count"],
                    ef_stats["total_ha_entities"],
                    ef_stats["excluded_count"],
                    ef_stats["saved_pct"],
                )
            else:
                logger.info("Synced %d entities from Home Assistant.", len(states))
            return True
        except Exception as exc:
            self._last_ha_sync_ok = False
            self._ha_sync_failed = True
            logger.error("Failed to sync HA states: %s", exc)
            await self.memory_engine.log_anomaly("supervisor", "high", f"Mất kết nối HA REST: {exc}")
            return False

    def get_home_state(self) -> dict[str, Any]:
        """Return deterministic full-house state computed in Python by HomeStateModel."""
        ha_connected = bool(self._last_ha_sync_ok and getattr(self.ha_ws, "connected", True))
        sync_ts_override: float | None = None
        if ha_connected and self.context_engine._last_full_sync > 0:
            ws_age = getattr(self.ha_ws, "last_message_age_sec", None)
            if ws_age is not None:
                ws_ts = time.time() - max(0.0, float(ws_age))
                sync_ts_override = max(self.context_engine._last_full_sync, ws_ts)
        return self.context_engine.build_home_state(
            room_guests=getattr(self.utilities, "_room_guests", None),
            ha_connected=ha_connected,
            energy_limits=self.config.settings.get("energy_limits"),
            last_sync_ts_override=sync_ts_override,
        )

    def _extract_camera_keys_from_batch(self, batch: list[NormalizedEvent]) -> tuple[list[str], bool]:
        """Identify camera keys triggered by person detection and whether non-camera security events exist.

        Any Frigate/camera sub-entity belonging to a configured camera (e.g. *_all_occupancy,
        *_car_occupancy, *_motorcycle_occupancy, *_motion, camera.<key>) is treated as a camera event
        so it NEVER leaks to blind text-only SecurityManager without Vision photo verification.
        """
        cam_map = self.config.settings.get("security_vision", {}).get("camera_map", {})
        cam_keys: list[str] = []
        has_other_security = False

        for ev in batch:
            if ev.category != "security":
                continue
            eid = ev.entity_id.lower()
            matched_person_cam: str | None = None
            belongs_to_camera = False

            for cam_key, cam_info in cam_map.items():
                ck = str(cam_key).lower()
                cam_entity = str((cam_info or {}).get("camera") or f"camera.{ck}").lower() if isinstance(cam_info, dict) else f"camera.{ck}"
                custom_person = str((cam_info or {}).get("person_sensor") or "").lower() if isinstance(cam_info, dict) else ""

                is_person_trigger = (
                    eid == f"binary_sensor.{ck}_person_occupancy"
                    or eid == f"image.{ck}_person"
                    or (custom_person and eid == custom_person)
                )
                if is_person_trigger:
                    belongs_to_camera = True
                    if ev.new_state not in ("off", "unavailable", "unknown", None):
                        matched_person_cam = cam_key
                    break

                # Any other sub-entity belonging to this configured camera
                if (
                    eid == cam_entity
                    or eid.startswith(f"binary_sensor.{ck}_")
                    or eid.startswith(f"image.{ck}_")
                    or eid.startswith(f"sensor.{ck}_")
                ):
                    belongs_to_camera = True
                    break

            # Also treat unmapped Frigate camera occupancy/motion/camera.* entities (not camera_server health) as camera-only
            if not belongs_to_camera:
                is_cam_server_health = "camera_server" in eid and not any(
                    k in eid for k in ("occupancy", "motion", "person", "car", "motorcycle", "dog", "cat", "detected")
                )
                if not is_cam_server_health and (
                    ev.domain == "camera"
                    or any(
                        k in eid
                        for k in (
                            "_person_occupancy",
                            "_all_occupancy",
                            "_car_occupancy",
                            "_motorcycle_occupancy",
                            "_dog_occupancy",
                            "_cat_occupancy",
                            "_motion",
                        )
                    )
                ):
                    belongs_to_camera = True

            if matched_person_cam:
                if matched_person_cam not in cam_keys:
                    cam_keys.append(matched_person_cam)
            elif not belongs_to_camera:
                has_other_security = True
        return cam_keys, has_other_security

    async def verify_camera_security(
        self,
        camera_key: str,
        trigger_alert: bool = True,
    ) -> dict[str, Any]:
        """Fetch real camera snapshot + Frigate person image and verify via AI Vision before alerting."""
        vis_cfg = self.config.settings.get("security_vision", {})
        cam_map = vis_cfg.get("camera_map", {})
        cam_info = cam_map.get(camera_key)
        if not cam_info:
            raise ValueError(f"Camera '{camera_key}' không có trong security_vision.camera_map")

        cam_entity = cam_info["camera"]
        deterrent_light = cam_info.get("deterrent_light")
        is_public_sidewalk = bool(cam_info.get("is_public_sidewalk", False))
        zone_desc = cam_info.get("zone_desc", camera_key)
        area_name = str(cam_info.get("label") or CAMERA_LABELS.get(camera_key) or camera_key.replace("_", " ").title())
        min_conf = float(vis_cfg.get("min_confidence", 0.82))
        night_start = int(vis_cfg.get("night_start_hour", 21))
        night_end = int(vis_cfg.get("night_end_hour", 6))
        daytime_quiet = bool(vis_cfg.get("daytime_quiet_when_family_home", True))

        snap = self.context_engine.build_snapshot()
        family_home = [
            str(p.get("name") or p.get("entity_id"))
            for p in snap.get("presence", [])
            if str(p.get("entity_id", "")).startswith("person.") and p.get("state") == "home"
        ]
        local_hour = int(snap.get("local_hour", 12))
        local_time = str(snap.get("local_time", ""))
        is_night = local_hour >= night_start or local_hour < night_end

        # During daytime when family is home (and NOT in Away Mode), skip routine public sidewalk triggers
        # BEFORE capturing snapshots so we avoid pointless disk writes & HTTP calls under _eval_lock.
        if (
            daytime_quiet
            and is_public_sidewalk
            and not is_night
            and family_home
            and not self.utilities.away_mode_active
            and trigger_alert
        ):
            logger.info("Skipping daytime public-sidewalk alert for %s while family is home.", camera_key)
            return {
                "camera_key": camera_key,
                "images_analyzed": 0,
                "should_alert": False,
                "zalo_sent": False,
                "vision": {
                    "camera_key": camera_key,
                    "verified": True,
                    "has_real_person": False,
                    "suspicious": False,
                    "confidence": 1.0,
                    "activity": "Ban ngày có người nhà ở nhà",
                    "reason": "Bỏ qua cảnh báo khu vực vỉa hè ban ngày khi gia đình đang ở nhà để tránh làm phiền.",
                },
                "actions": [],
            }

        # Per-camera Vision alert cooldown: prevent repeated photo alerts for the same ongoing presence
        alert_cooldown_sec = float(vis_cfg.get("alert_cooldown_sec", 300))
        if trigger_alert and alert_cooldown_sec > 0:
            last_alert_ts = self._last_camera_alert_ts.get(camera_key, 0.0)
            if (time.time() - last_alert_ts) < alert_cooldown_sec:
                remaining = int(alert_cooldown_sec - (time.time() - last_alert_ts))
                logger.info(
                    "Skipping repeated Vision alert check for %s (cooldown %ds remaining).",
                    camera_key,
                    remaining,
                )
                return {
                    "camera_key": camera_key,
                    "images_analyzed": 0,
                    "should_alert": False,
                    "zalo_sent": False,
                    "vision": {
                        "camera_key": camera_key,
                        "verified": True,
                        "has_real_person": False,
                        "suspicious": False,
                        "confidence": 1.0,
                        "activity": "Đang trong thời gian giãn cách cảnh báo",
                        "reason": f"Đã vừa gửi cảnh báo cho khu vực {area_name} trước đó, tạm giãn cách {remaining}s để tránh lặp tin.",
                    },
                    "actions": [],
                }

        # Capture ONE authoritative snapshot file and analyze THAT exact JPEG (never mix stale Frigate images!)
        images: list[bytes] = []
        captured_photo_path: str | None = None
        try:
            jpg_bytes, captured_photo_path = await self.ha_rest.capture_and_fetch_snapshot(cam_entity, camera_key)
            images.append(jpg_bytes)
        except Exception as exc:
            logger.warning("capture_and_fetch_snapshot failed for %s, falling back to camera_proxy: %s", cam_entity, exc)
            try:
                images.append(await self.ha_rest.get_camera_snapshot(cam_entity))
            except Exception as exc2:
                logger.warning("Failed to fetch camera snapshot for %s: %s", cam_entity, exc2)

        house_location = str((self.config.house_profile.get("house") or {}).get("location") or "")
        res = await self.ai_brain.verify_camera_images(
            camera_key=camera_key,
            images_bytes=images,
            zone_desc=zone_desc,
            local_time=local_time,
            local_hour=local_hour,
            family_home=family_home,
            max_width=int(vis_cfg.get("max_image_width", 1024)),
            quality=int(vis_cfg.get("jpeg_quality", 82)),
            location=house_location,
        )
        should_alert = res.should_alert(min_confidence=min_conf)

        actions_executed: list[dict[str, Any]] = []
        vision_actions_log: list[dict[str, Any]] = []
        zalo_sent = False
        if should_alert and trigger_alert:
            self._last_camera_alert_ts[camera_key] = time.time()
            # Turn on deterrent light ONLY at night and auto-off after 5 minutes
            deterrent_turned_on = False
            if is_night and deterrent_light and self._runtime_mode in ("stage2_basic", "full_auto"):
                det_reason = f"Bật đèn răn đe khu vực {area_name.lower()} (tự tắt sau 5 phút)"
                gate_out = await self.dispatch_governed_actions(
                    [
                        ProposedAction(
                            domain="light",
                            service="turn_on",
                            entity_id=deterrent_light,
                            reason=f"Em bật sáng khu vực {area_name.lower()} để cảnh giác và sẽ tự tắt lại sau 5 phút ạ.",
                            manager="security_vision_deterrent",
                            expected_state="on",
                        )
                    ],
                    server_origin="user_preset_rule",
                    origin_grant=self._preset_origin_grant,
                    summary=det_reason,
                    reason=det_reason,
                    ai_meta={
                        "provider": res.provider_used,
                        "model": res.model_used,
                        "used_fallback": res.used_fallback,
                    },
                )
                exec_res = gate_out["exec_results"]
                actions_executed = [r.to_dict() for r in exec_res]
                vision_actions_log.append(
                    {
                        "domain": "light",
                        "service": "light.turn_on",
                        "entity_id": deterrent_light,
                        "data": {},
                        "reason": det_reason,
                        "expected_state": "on",
                    }
                )
                auto_off_sec = float(
                    self.config.settings.get("supervisor", {}).get("security_deterrent_auto_off_sec", 300)
                )
                for r in exec_res:
                    if r.allowed and r.executed and r.verified and r.before_state == "off" and r.after_state == "on":
                        deterrent_turned_on = True
                        self._schedule_security_light_auto_off(deterrent_light, delay_sec=auto_off_sec)

            light_note = (
                f"\n• Đã bật đèn khu vực {area_name.lower()} để cảnh giác (tự tắt sau 5 phút)."
                if deterrent_turned_on
                else ""
            )
            caption = (
                f"🚨 Quản gia báo động an ninh — {area_name}\n"
                f"Dạ em quan sát thấy có người khả nghi ở khu vực {area_name.lower()} "
                f"(mức độ chắc chắn {int(res.confidence * 100)}%).\n"
                f"• Ghi nhận: {res.activity}\n"
                f"• Nhận định: {res.reason}{light_note}\n"
                f"Gia đình kiểm tra giúp em ngay nhé ạ!"
            )
            if self.notifier is not None:
                zalo_sent = await self.notifier.send_camera_alert_photo(
                    cam_entity,
                    camera_key,
                    caption,
                    existing_photo_path=captured_photo_path,
                    camera_label=area_name,
                )
                vision_actions_log.append(
                    {
                        "domain": "zalo_bot",
                        "service": "zalo_bot.send_photo",
                        "entity_id": cam_entity,
                        "data": {"title": f"Cảnh báo an ninh — {area_name}"},
                        "reason": f"Gửi ảnh chụp camera {area_name} qua Zalo",
                        "expected_state": None,
                    }
                )
                actions_executed.append(
                    {
                        "allowed": True,
                        "executed": bool(zalo_sent),
                        "verified": bool(zalo_sent),
                        "policy_reason": "Cảnh báo an ninh AI Vision",
                        "error": None if zalo_sent else "Không gửi được ảnh Zalo",
                        "entity_id": cam_entity,
                        "service": "zalo_bot.send_photo",
                        "before_state": None,
                        "after_state": None,
                        "timestamp": time.time(),
                        "data": {"title": f"Cảnh báo an ninh — {area_name}"},
                        "reason": f"Gửi ảnh chụp camera {area_name} qua Zalo",
                    }
                )
        else:
            logger.info(
                "Security Vision [%s]: alert suppressed (verified=%s, person=%s, suspicious=%s, conf=%.2f) | %s",
                camera_key,
                res.verified,
                res.has_real_person,
                res.suspicious,
                res.confidence,
                res.reason,
            )

        await self.memory_engine.log_decision(
            {
                "manager": "security_vision",
                "summary": (
                    f"[{area_name}] {'KHẢ NGHI' if should_alert else 'Bình thường/Chặn báo giả'} "
                    f"(người={res.has_real_person}, khả_nghi={res.suspicious}, conf={res.confidence:.2f}): "
                    f"{res.activity or res.reason}"
                ),
                "risk_level": "high" if should_alert else "low",
                "no_action_needed": not should_alert,
                "actions": vision_actions_log,
                "execution": actions_executed,
                "provider_used": res.provider_used,
                "model_used": res.model_used,
                "used_fallback": res.used_fallback,
                "vision": res.to_dict(),
            }
        )

        return {
            "camera_key": camera_key,
            "images_analyzed": len(images),
            "should_alert": should_alert,
            "zalo_sent": zalo_sent,
            "vision": res.to_dict(),
            "actions": actions_executed,
        }

    async def handle_event_batch(self, batch: list[NormalizedEvent]) -> None:
        """Route important/critical event batches through CognitiveOrchestrator (Vision gate + managers)."""
        for ev in batch:
            await self.memory_engine.log_event(ev.to_dict())

        async def _run_batch(trace_id: str) -> dict[str, Any]:
            vis_cfg = self.config.settings.get("security_vision", {})
            vision_enabled = bool(vis_cfg.get("enabled", True))
            cam_keys, has_other_security = self._extract_camera_keys_from_batch(batch)

            # Vision gate: verify camera person detections with actual images before alerting (isolated _vision_lock)
            if vision_enabled and cam_keys:
                async with self._vision_lock:
                    for ck in cam_keys:
                        await self.verify_camera_security(ck, trigger_alert=True)

            categories = {ev.category for ev in batch}
            target_managers: list[str] = []
            if "energy" in categories:
                target_managers.append("energy_manager")
            if "security" in categories:
                require_vision = bool(vis_cfg.get("require_vision_before_alert", True))
                if not (vision_enabled and require_vision and not has_other_security):
                    target_managers.append("security_manager")
            if "environment" in categories:
                target_managers.append("environment_manager")
            if "home" in categories:
                target_managers.append("home_manager")

            if not target_managers:
                return {"all_skipped": True, "outcome": "vision_only" if cam_keys else "no_target_manager", "exec_results": []}

            has_critical = any(ev.severity == "critical" for ev in batch)
            min_interval = float(
                self.config.settings.get("supervisor", {}).get("manager_min_interval_sec", 180)
            )
            now = time.time()
            pre_snap = self.context_engine.build_snapshot() if not has_critical else None

            ran_any = False
            all_exec_res: list[Any] = []
            async with self._eval_lock:
                for m_name in target_managers:
                    last_run = self._last_manager_run_ts.get(m_name, 0.0)
                    if not has_critical and (now - last_run) < min_interval:
                        logger.debug(
                            "Skipping %s batch run within cooldown (%.0fs remaining).",
                            m_name,
                            min_interval - (now - last_run),
                        )
                        continue
                    if not has_critical and pre_snap is not None and self._should_skip_routine_llm_call(m_name, pre_snap):
                        logger.debug("Skipping routine %s LLM wakeup (no actionable condition).", m_name)
                        continue
                    self._last_manager_run_ts[m_name] = time.time()
                    ran_any = True
                    cyc = await self.run_manager_cycle(m_name, trace_id=trace_id)
                    all_exec_res.extend(cyc.get("_raw_exec_results") or [])
            return {
                "all_skipped": not ran_any,
                "outcome": "executed" if all_exec_res else ("completed" if ran_any else "routine_skipped"),
                "exec_results": all_exec_res,
            }

        await self.cognitive_orchestrator.process_event_batch(batch, run_managers_cb=_run_batch)

    def _should_skip_routine_llm_call(self, manager_name: str, snapshot: dict[str, Any]) -> bool:
        """Avoid waking the LLM on routine sensor ripples when no device adjustment is actionable."""
        if manager_name == "energy_manager":
            es = snapshot.get("energy_summary") or {}
            offgrid_st = str((es.get("offgrid_shed") or {}).get("state", "")).lower()
            if offgrid_st == "on":
                return False
            fault_st = str((es.get("inverter_fault") or {}).get("state", "")).strip().lower()
            if fault_st and fault_st not in ("0", "0.0", "none", "ok", "normal", "no_fault", "no fault", "unknown", "unavailable"):
                return False
            soc_raw = (es.get("battery_soc") or {}).get("state")
            low_warn = float((self.config.settings.get("energy_limits") or {}).get("low_soc_warning_pct", 25))
            if soc_raw not in (None, "unknown", "unavailable", ""):
                try:
                    if float(soc_raw) <= low_warn:
                        return False
                    # On-grid, healthy SOC > warning threshold, no inverter fault -> skip routine PV/load ripple LLM calls
                    return True
                except (TypeError, ValueError):
                    pass
            return False

        if manager_name == "home_manager":
            units = (snapshot.get("climate_details") or {}).get("units") or []
            active_acs = [u for u in units if str(u.get("hvac_mode", "")).lower() in ("cool", "dry", "heat_cool")]
            fans = snapshot.get("fan_details") or []
            active_fans = [f for f in fans if str(f.get("state", "")).lower() == "on"]
            family_home = any(
                str(p.get("entity_id", "")).startswith("person.") and str(p.get("state", "")).lower() == "home"
                for p in (snapshot.get("presence") or [])
            )
            # If 0 ACs and 0 fans are running while family is home, HomeManager has nothing to tune
            if not active_acs and not active_fans and family_home:
                return True
            return False

        if manager_name == "environment_manager":
            units = (snapshot.get("climate_details") or {}).get("units") or []
            active_acs = [u for u in units if str(u.get("hvac_mode", "")).lower() in ("cool", "dry", "heat_cool")]
            fans = snapshot.get("fan_details") or []
            active_fans = [f for f in fans if str(f.get("state", "")).lower() == "on"]
            # Rain doors, rain forecast, water heater & pump notifications are deterministic in ButlerUtilitiesEngine
            if not active_acs and not active_fans:
                return True
            return False

        if manager_name == "security_manager":
            vis_cfg = self.config.settings.get("security_vision") or {}
            night_start = int(vis_cfg.get("night_start_hour", 21))
            night_end = int(vis_cfg.get("night_end_hour", 6))
            local_hour = int(snapshot.get("local_hour", 12))
            is_night = local_hour >= night_start or local_hour < night_end
            family_home = any(
                str(p.get("entity_id", "")).startswith("person.") and str(p.get("state", "")).lower() == "home"
                for p in (snapshot.get("presence") or [])
            )
            # During daytime when family is home, routine non-critical door opens don't need an LLM wakeup
            if not is_night and family_home and not self.utilities.away_mode_active:
                return True
        return False

    async def _build_supervisor_memory_context(
        self,
        *,
        domain: str | None = None,
        query: str = "",
        snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read-only, fail-safe memory_context builder for Supervisor snapshots & manager cycles."""
        empty: dict[str, Any] = {
            "active_owner_assertions": [],
            "verified_habits_and_lessons": [],
            "behavioral_clean_evidence": [],
            "legacy_memories": [],
            "open_conflicts": [],
            "counts": {
                "active_owner_assertions": 0,
                "verified_habits_and_lessons": 0,
                "behavioral_clean_evidence": 0,
                "legacy_memories": 0,
                "open_conflicts": 0,
            },
        }
        mem_conn = getattr(getattr(self, "memory_engine", None), "_conn", None)
        if mem_conn is None:
            return empty
        try:
            from house_manager.engines.memory_context_adapter import build_memory_context, derive_vn_context_dims

            snap = snapshot if isinstance(snapshot, dict) else self.context_engine.build_snapshot()
            season_name = (snap.get("season") or {}).get("name") if isinstance(snap, dict) else None
            period_now, day_type_now = derive_vn_context_dims()
            return await build_memory_context(
                mem_conn,
                query=query,
                domain=domain,
                period=period_now,
                day_type=day_type_now,
                season=season_name,
            )
        except Exception as exc:
            logger.debug("Supervisor _build_supervisor_memory_context fail-safe fallback: %s", exc)
            return empty

    async def build_manager_snapshot(self, manager_name: str = "home_manager") -> dict[str, Any]:
        """Build a manager snapshot with tiered memory_context & provenance (0 DB writes)."""
        from house_manager.engines.memory_context_adapter import summarize_memory_context_provenance

        snapshot = self.context_engine.build_snapshot()
        respect_sec = float(self.config.settings.get("supervisor", {}).get("climate_user_override_respect_sec", 1800))
        now_ts = time.time()
        self._climate_user_override_ts = {
            eid: ts for eid, ts in self._climate_user_override_ts.items() if (now_ts - ts) < respect_sec
        }
        self._fan_user_override_ts = {
            eid: ts for eid, ts in self._fan_user_override_ts.items() if (now_ts - ts) < respect_sec
        }
        snapshot["climate_user_override_protected"] = list(self._climate_user_override_ts.keys())
        snapshot["fan_user_override_protected"] = list(self._fan_user_override_ts.keys())
        vis_cfg = self.config.settings.get("security_vision") or {}
        snapshot["security_vision_enabled"] = bool(
            vis_cfg.get("enabled", True) and vis_cfg.get("require_vision_before_alert", True)
        )
        if manager_name == "home_manager" and hasattr(self.memory_engine, "get_learned_preferences"):
            try:
                snapshot["learned_preferences"] = await self.memory_engine.get_learned_preferences()
            except Exception:
                pass
        mem_ctx = await self._build_supervisor_memory_context(snapshot=snapshot)
        snapshot["memory_context"] = mem_ctx
        snapshot["memory_provenance"] = summarize_memory_context_provenance(mem_ctx)
        return snapshot

    async def run_manager_cycle(self, manager_name: str, *, trace_id: str | None = None) -> dict[str, Any]:
        """Run one analyze -> policy -> action cycle for a specific manager with guaranteed cognitive trace linkage."""
        manager = self.managers.get(manager_name)
        if not manager:
            raise ValueError(f"Unknown manager: {manager_name}")
        is_standalone = trace_id is None
        eff_trace_id = trace_id or f"trc_{uuid.uuid4().hex[:12]}"

        snapshot = await self.build_manager_snapshot(manager_name)
        recent_events = self.event_engine.get_recent_events(limit=30)
        plan = await manager.evaluate(self.ai_brain, snapshot, recent_events)
        plan_dict = plan.to_dict()
        # Keep no_action_needed consistent with actual action list so Audit UI never shows "Có lệnh" with 0 commands
        if not plan.actions:
            plan_dict["no_action_needed"] = True

        # Log quietly when primary (e.g. 9router) fails over to backup (ollama); never spam Zalo/TTS
        now_fb = self.ai_brain.using_fallback
        if now_fb and not self._was_using_fallback:
            self._was_using_fallback = True
            fb_msg = (
                f"Đã tự động chuyển sang AI dự phòng '{self.ai_brain.active_provider}' "
                f"({self.ai_brain.active_model}). Lý do: {self.ai_brain.fallback_reason}"
            )
            await self.memory_engine.log_anomaly("ai_brain", "low", fb_msg)
        elif not now_fb and self._was_using_fallback:
            self._was_using_fallback = False

        if plan.error:
            await self.memory_engine.log_decision(plan_dict)
            err_msg = f"AI lỗi ở {manager_name}: {plan.error}"
            await self.memory_engine.log_anomaly("ai_brain", "medium", err_msg)
            err_l = str(plan.error).lower()
            is_quota_err = any(
                k in err_l
                for k in ("hết token", "hết quota", "quota", "rate_limit", "rate limit", "hết lượt", "429", "402", "cooldown")
            )
            if self.notifier is not None and self.ai_brain.consecutive_failures >= 2 and not is_quota_err:
                await self.notifier.report_anomaly("ai_brain", "medium", err_msg)
            if is_standalone and hasattr(self, "cognitive_orchestrator"):
                await self.cognitive_orchestrator.record_manager_cycle_trace(
                    trace_id=eff_trace_id,
                    manager_name=manager_name,
                    summary=plan.summary or err_msg,
                    outcome="error",
                    exec_results=[],
                    error=str(plan.error),
                )
            return {"plan": plan_dict, "execution": [], "trace_id": eff_trace_id}

        if plan.risk_level in ("high", "critical") and self.notifier is not None:
            sum_l = str(plan.summary or "").lower()
            # Never allow LLM managers to bypass IncidentManager for device offline/unknown/stale monitoring alerts!
            is_monitoring_topic = any(
                k in sum_l
                for k in ("unknown", "unavailable", "stale", "đứng số", "telemetry", "mất kết nối", "offline")
            )
            if is_monitoring_topic:
                logger.info(
                    "Suppressed direct LLM manager monitoring anomaly bypass (%s): %s",
                    manager_name,
                    plan.summary,
                )
            else:
                await self.notifier.report_anomaly(
                    manager_name,
                    plan.risk_level,
                    plan.summary or "Phát hiện rủi ro mức cao",
                )

        if plan.no_action_needed or not plan.actions:
            await self.memory_engine.log_decision(plan_dict)
            if is_standalone and hasattr(self, "cognitive_orchestrator"):
                await self.cognitive_orchestrator.record_manager_cycle_trace(
                    trace_id=eff_trace_id,
                    manager_name=manager_name,
                    summary=plan.summary or "Không cần hành động",
                    outcome="no_action_needed",
                    exec_results=[],
                )
            return {"plan": plan_dict, "execution": [], "trace_id": eff_trace_id}

        # Always route manager actions through Single Autonomy Gate (3x4x4 matrix + ApprovalQueue + PolicyEngine)
        dispatch_out = await self.dispatch_governed_actions(
            plan.actions,
            server_origin="ai_proactive",
            origin_grant=self._ai_origin_grant,
            summary=plan.summary or f"Đề xuất từ {manager_name}",
            reason=plan.summary or f"Đề xuất tự động từ {manager_name}",
            trace_id=eff_trace_id,
            context_overrides={
                "climate_user_override_protected": snapshot["climate_user_override_protected"],
                "fan_user_override_protected": snapshot["fan_user_override_protected"],
            },
            ai_meta={
                "provider": plan.provider_used,
                "model": plan.model_used,
                "used_fallback": plan.used_fallback,
            },
        )
        results = dispatch_out["exec_results"]
        pending_approval = dispatch_out["pending_approval"]
        exec_dicts = [r.to_dict() for r in results]
        plan_dict["execution"] = exec_dicts
        if pending_approval is not None:
            plan_dict["pending_approval"] = pending_approval
        await self.memory_engine.log_decision(plan_dict)
        if is_standalone and hasattr(self, "cognitive_orchestrator"):
            cyc_outcome = (
                "pending_approval"
                if pending_approval is not None and not results
                else ("executed" if any(r.allowed and r.executed for r in results) else "blocked_safe")
            )
            await self.cognitive_orchestrator.record_manager_cycle_trace(
                trace_id=eff_trace_id,
                manager_name=manager_name,
                summary=plan.summary or f"Đề xuất từ {manager_name}",
                outcome=cyc_outcome,
                exec_results=results,
            )
        # Schedule auto-off for deterrent lights turned ON from off -> on by security_manager
        if manager_name == "security_manager":
            auto_off_sec = float(
                self.config.settings.get("supervisor", {}).get("security_deterrent_auto_off_sec", 300)
            )
            for res in results:
                if (
                    res.allowed
                    and res.executed
                    and res.verified
                    and res.service == "light.turn_on"
                    and res.entity_id
                    and res.before_state == "off"
                    and res.after_state == "on"
                ):
                    self._schedule_security_light_auto_off(res.entity_id, delay_sec=auto_off_sec)
        return {
            "plan": plan_dict,
            "execution": exec_dicts,
            "pending_approval": pending_approval,
            "trace_id": dispatch_out.get("trace_id"),
            "_raw_exec_results": results,
        }

    async def _capture_explicit_chat_preference(self, msg_clean: str) -> dict[str, Any] | None:
        """Persist explicit user preference/rule statements from chat into semantic_memories."""
        if not hasattr(self.memory_engine, "upsert_semantic"):
            return None
        import re

        low = msg_clean.lower()
        pref_markers = (
            "nhớ ",
            "ghi nhớ",
            "sở thích",
            "thói quen",
            "từ nay",
            "luôn đặt",
            "luôn để",
            "buổi tối đặt",
            "ban đêm đặt",
            "buổi sáng đặt",
            "nhé",
            "nha",
        )
        has_marker = any(m in low for m in pref_markers)
        # Skip pure questions ("nhớ hôm kia...", "có nhớ...")
        if "?" in msg_clean or low.startswith(("có ", "hôm ", "lúc ", "bao nhiêu", "mấy ", "tại sao")):
            return None
        if not has_marker:
            return None

        # Check temperature preference mention (e.g. "Buổi tối đặt điều hòa phòng Nguyễn 27°C nhé")
        temp_m = re.search(r"(\d{2}(?:\.\d)?)\s*(?:°\s*c|độ|c\b)", low)
        if temp_m or any(k in low for k in ("ghi nhớ", "sở thích", "quy tắc", "từ nay")):
            rooms_cfg = (self.config.house_profile.get("rooms") or {}) if isinstance(self.config.house_profile, dict) else {}
            subject = "house"
            for rid, rcfg in rooms_cfg.items():
                rname = str((rcfg or {}).get("name") or rid).lower()
                short = rid.replace("phong_ngu_", "").replace("phong_", "").replace("_", " ")
                if rname in low or (short and short in low):
                    subject = rid
                    break
            period = "evening" if any(k in low for k in ("tối", "đêm", "ngủ")) else ("morning" if "sáng" in low else "general")
            mem_key = f"pref:{subject}:{period}:{'climate_temp' if temp_m else 'rule'}"
            return await self.memory_engine.upsert_semantic(
                key=mem_key,
                category="user_preference",
                subject=subject,
                content=msg_clean.strip(),
                confidence=0.95,
                source="explicit_user_chat",
                metadata={"temperature_c": float(temp_m.group(1)) if temp_m else None, "period": period},
            )
        return None

    async def dispatch_governed_actions(
        self,
        actions: list[ProposedAction],
        *,
        server_origin: str = "ai_proactive",
        origin_grant: OriginGrant | None = None,
        summary: str,
        reason: str = "",
        plan_id: str | None = None,
        trace_id: str | None = None,
        ai_meta: dict[str, Any] | None = None,
        context_overrides: dict[str, Any] | None = None,
        home_state: dict[str, Any] | None = None,
        decision_type: str = "",
        skip_context_guard: bool = False,
    ) -> dict[str, Any]:
        """Single Autonomy Gate facade: delegates 100% of execution governance to SingleAutonomyGate.
        NEVER mints or auto-injects elevated OriginGrants for arbitrary callers."""
        return await self.autonomy_gate.dispatch(
            actions,
            server_origin=server_origin,
            origin_grant=origin_grant,
            summary=summary,
            reason=reason,
            plan_id=plan_id,
            trace_id=trace_id,
            ai_meta=ai_meta,
            context_overrides=context_overrides,
            home_state=home_state,
            decision_type=decision_type,
            mode=self._runtime_mode,
            skip_context_guard=skip_context_guard,
        )

    async def dispatch_user_ui_action(
        self,
        action: ProposedAction,
        *,
        summary: str,
        reason: str = "",
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Authenticated direct-UI action entry point: routes through CognitiveOrchestrator (UI_DIRECT_CONTROL, 0 LLM)
        and authenticates with Supervisor's private _ui_origin_grant on SingleAutonomyGate."""
        return await self.cognitive_orchestrator.process_direct_ui(
            action,
            summary=summary,
            reason=reason,
            mode=mode,
        )

    async def _dispatch_preset_from_utilities(
        self,
        caller: Any,
        actions: list[ProposedAction],
        *,
        summary: str,
        reason: str = "",
        ai_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Authorized preset-rule dispatch channel strictly bound to `self.utilities` by object identity."""
        if caller is not self.utilities:
            self.autonomy_gate._stats["blocked_origin_spoofing"] += 1
            raise OriginSpoofingError(
                "Bị chặn giả mạo quyền: chỉ instance ButlerUtilitiesEngine đang gắn với Supervisor "
                "mới được phép dùng quyền user_preset_rule."
            )
        return await self.autonomy_gate.dispatch(
            actions,
            server_origin="user_preset_rule",
            origin_grant=self._preset_origin_grant,
            summary=summary,
            reason=reason,
            ai_meta=ai_meta,
            mode=self._runtime_mode,
        )

    async def chat_with_butler(
        self,
        message: str,
        history: list[dict[str, str]] | None = None,
        *,
        session_id: str = "default",
    ) -> dict[str, Any]:
        """Handle interactive 2-way Vietnamese chat via thin CognitiveOrchestrator (selective 7-profile pipeline)."""
        return await self.cognitive_orchestrator.process_chat(
            message,
            history=history,
            session_id=session_id,
        )

    def _schedule_security_light_auto_off(self, entity_id: str, delay_sec: float = 300.0) -> None:
        old = self._security_auto_off_tasks.get(entity_id)
        if old and not old.done():
            old.cancel()
        logger.info("Scheduled security auto-off for %s in %.0fs.", entity_id, delay_sec)
        self._security_auto_off_tasks[entity_id] = asyncio.create_task(
            self._security_auto_off_worker(entity_id, delay_sec),
            name=f"sec_auto_off_{entity_id}",
        )

    async def _security_auto_off_worker(self, entity_id: str, delay_sec: float) -> None:
        try:
            await asyncio.sleep(delay_sec)
            # Extend up to 3 times if any configured exterior camera still detects a person
            cam_map = (self.config.settings.get("security_vision") or {}).get("camera_map") or {}
            person_sensors = [
                f"binary_sensor.{cam_key}_person_occupancy"
                for cam_key, ccfg in cam_map.items()
                if isinstance(ccfg, dict) and ccfg.get("deterrent_light")
            ]
            for _ in range(3):
                if person_sensors and any((self.context_engine.get_state(s) or {}).get("state") == "on" for s in person_sensors):
                    await asyncio.sleep(120)
                else:
                    break

            cur = self.context_engine.get_state(entity_id)
            if not cur or cur.get("state") != "on":
                return

            self.action_gateway._policy.clear_cooldown(entity_id)
            await self.dispatch_governed_actions(
                [
                    ProposedAction(
                        domain="light",
                        service="turn_off",
                        entity_id=entity_id,
                        reason="Khu vực bên ngoài đã yên tĩnh và an toàn sau 5 phút nên em tắt đèn lại ạ.",
                        manager="security_deterrent_auto_off",
                        expected_state="off",
                    )
                ],
                server_origin="user_preset_rule",
                origin_grant=self._preset_origin_grant,
                summary=f"Tự tắt đèn răn đe ({entity_id})",
                reason="Khu vực bên ngoài đã yên tĩnh và an toàn sau 5 phút.",
            )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Error in security auto-off worker for %s", entity_id)
        finally:
            self._security_auto_off_tasks.pop(entity_id, None)

    def _reconcile_chat_reply_with_execution(self, llm_reply: str, exec_res: list[Any]) -> str:
        """Ensure chat reply honestly reflects blocked or failed actions instead of claiming false success."""
        if not exec_res:
            return llm_reply
        succeeded = [r for r in exec_res if r.allowed and r.executed]
        blocked = [r for r in exec_res if not r.allowed]
        failed = [r for r in exec_res if r.allowed and not r.executed]
        if not blocked and not failed:
            return llm_reply

        friendly_map = (self.config.house_profile.get("house") or {}).get("friendly_names") or {}

        def _label(res_item: Any) -> str:
            eid = getattr(res_item, "entity_id", None)
            if eid:
                if self.notifier is not None:
                    resolved = self.notifier.resolve_device_name(eid)
                    if resolved and resolved != eid:
                        return resolved
                if eid in friendly_map and str(friendly_map[eid]).strip():
                    return str(friendly_map[eid]).strip()
                st_obj = self.context_engine.get_state(eid)
                fn = ((st_obj or {}).get("attributes") or {}).get("friendly_name")
                if fn and str(fn).strip():
                    return str(fn).strip()
                return str(eid)
            return str(getattr(res_item, "service", "thiết bị"))

        def _action_phrase(res_item: Any) -> str:
            svc = str(getattr(res_item, "service", "") or "").lower()
            name = _label(res_item)
            if svc.endswith(".turn_off"):
                return f"tắt {name}"
            if svc.endswith(".turn_on"):
                return f"bật {name}"
            if svc.endswith(".open_cover"):
                return f"mở {name}"
            if svc.endswith(".close_cover"):
                return f"đóng {name}"
            if svc.endswith(".set_temperature") or svc.endswith(".set_hvac_mode") or svc.endswith(".set_percentage"):
                return f"chỉnh {name}"
            return name

        issue_lines: list[str] = []
        for r in blocked:
            issue_lines.append(f"• {_label(r)}: bị chặn — {r.policy_reason}")
        for r in failed:
            issue_lines.append(f"• {_label(r)}: thực thi thất bại — {r.error or r.policy_reason}")

        if not succeeded:
            return "Dạ em chưa thể thực hiện lệnh này ạ:\n" + "\n".join(issue_lines)

        ok_phrases = ", ".join(_action_phrase(r) for r in succeeded)
        return (
            f"Dạ em đã thực hiện được: {ok_phrases}.\n"
            f"Tuy nhiên các lệnh sau chưa thể thực hiện:\n" + "\n".join(issue_lines)
        )

    async def _watchdog_loop(self) -> None:
        sup_cfg = self.config.settings.get("supervisor", {})
        interval = float(sup_cfg.get("health_check_interval_sec", 30))
        ai_health_interval = float(sup_cfg.get("ai_health_check_interval_sec", 180))
        stale_threshold = float(sup_cfg.get("ha_stale_threshold_sec", 120))
        proactive_interval = float(sup_cfg.get("proactive_scan_interval_sec", 300))
        report_interval = float(sup_cfg.get("periodic_report_interval_sec", 1800))
        climate_interval = float(sup_cfg.get("climate_optimize_interval_sec", 600))
        last_ai_health = time.time()
        last_proactive_scan = time.time()
        last_report = time.time()
        last_climate_opt = time.time()
        last_db_prune = time.time()

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass

            # 1. Check HA WS freshness
            age = self.ha_ws.last_message_age_sec
            if self.ha_ws.connected and age is not None and age > stale_threshold:
                logger.warning("HA WebSocket stale (%.0fs); triggering REST re-sync.", age)
                await self.sync_ha_states()

            # 2. Check AI Brain health periodically (every 3 min, skipped if a recent AI call already succeeded)
            now_hc = time.time()
            recent_ai_ok = (now_hc - float(getattr(self.ai_brain, "_last_success_ts", 0.0))) < ai_health_interval
            if recent_ai_ok:
                self._last_ai_ok = True
                last_ai_health = now_hc
            elif (now_hc - last_ai_health) >= ai_health_interval:
                last_ai_health = now_hc
                self._last_ai_ok = await self.ai_brain.health_check()
            max_ai_fail = int(sup_cfg.get("ai_max_consecutive_failures", 3))
            if self.ai_brain.consecutive_failures >= max_ai_fail:
                if not self._ai_fail_anomaly_logged:
                    self._ai_fail_anomaly_logged = True
                    await self.memory_engine.log_anomaly(
                        "supervisor",
                        "high",
                        f"AI Brain lỗi liên tiếp {self.ai_brain.consecutive_failures} lần",
                        {"last_error": self.ai_brain.last_error},
                    )
            elif self._ai_fail_anomaly_logged and self.ai_brain.consecutive_failures == 0:
                self._ai_fail_anomaly_logged = False

            # 2b. Daily SQLite maintenance prune + multi-day habit distillation
            if (time.time() - last_db_prune) >= 86400.0:
                last_db_prune = time.time()
                if hasattr(self.memory_engine, "prune_old_records"):
                    try:
                        pruned = await self.memory_engine.prune_old_records()
                        if pruned > 0:
                            logger.info("Pruned %d old records from SQLite database.", pruned)
                    except Exception:
                        logger.exception("Error pruning old SQLite records")
                try:
                    await self.learning_engine.distill_multi_day_habits()
                except Exception:
                    logger.exception("Error distilling multi-day habits")

            # 2b-bis. Memory Lifecycle Coordinator (non-blocking background task when enabled)
            if self.memory_lifecycle.enabled:
                self._trigger_memory_lifecycle_task()

            # 2c. Periodic 0-LLM Proactive Intelligence scan (escalates complex faults to Reasoning/Planning/Zalo)
            if hasattr(self, "hazard_monitor") and self._last_ha_sync_ok:
                try:
                    await self.hazard_monitor.tick()
                except Exception:
                    logger.exception("Error in HazardMonitor.tick")
            if (time.time() - last_proactive_scan) >= proactive_interval and self._last_ha_sync_ok:
                last_proactive_scan = time.time()
                try:
                    await self.proactive_engine.scan_and_act()
                except Exception:
                    logger.exception("Error in ProactiveEngine periodic scan")

            # 3. Periodic smart AI climate & fan comfort optimization (when any AC or Fan is running)
            if self._runtime_mode in ("stage2_basic", "full_auto") and (time.time() - last_climate_opt) >= climate_interval:
                last_climate_opt = time.time()
                snap = self.context_engine.build_snapshot()
                units = (snap.get("climate_details") or {}).get("units") or []
                fans = snap.get("fan_details") or []
                active_acs = [u for u in units if u.get("hvac_mode") in ("cool", "dry")]
                active_fans = [f for f in fans if f.get("state") == "on"]
                if active_acs or active_fans:
                    logger.info(
                        "Running periodic AI comfort optimization for %d AC(s) and %d Fan(s).",
                        len(active_acs),
                        len(active_fans),
                    )
                    async with self._eval_lock:
                        await self.run_manager_cycle("home_manager")

            # 4. Periodic health report
            if (time.time() - last_report) >= report_interval:
                last_report = time.time()
                logger.info(
                    "Supervisor Periodic Report | uptime=%.0fs entities=%d ws_connected=%s ai_ok=%s",
                    time.time() - self._started_at,
                    self.context_engine.entity_count,
                    self.ha_ws.connected,
                    self._last_ai_ok,
                )

    async def _utilities_loop(self) -> None:
        """Run ButlerUtilitiesEngine ticks in an isolated loop so paced shutoffs or Vision checks
        never stall Supervisor watchdog health checks, and overlapping ticks are skipped cleanly."""
        sup_cfg = self.config.settings.get("supervisor", {})
        interval = float(
            sup_cfg.get(
                "utilities_tick_interval_sec",
                sup_cfg.get("health_check_interval_sec", 30),
            )
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self.utilities.tick()
            except Exception:
                logger.exception("Error in ButlerUtilitiesEngine loop tick")

    def get_health(self) -> dict[str, Any]:
        ai_status = self.ai_brain.get_status()
        binfo = get_build_info(
            db_path=self.config.db_file,
            config_dir=self.config.config_dir,
            is_ha_addon=self.config.is_ha_addon,
        )
        return {
            "status": "ok" if (self._last_ha_sync_ok or not self.config.env.ha_token) else "degraded",
            "version": binfo["version"],
            "commit_sha": binfo["commit_sha"],
            "build_time": binfo["build_time"],
            "build_source": binfo["build_source"],
            "build_info": binfo,
            "mode": self._runtime_mode,
            "autonomy_mode": self.autonomy_mode,
            "kill_switch": self.get_kill_switch_state(),
            "uptime_sec": round(time.time() - self._started_at, 1),
            "ha_rest_synced": self._last_ha_sync_ok,
            "ha_ws_connected": self.ha_ws.connected,
            "ha_ws_reconnects": self.ha_ws.reconnect_count,
            "ha_ws_last_msg_age_sec": self.ha_ws.last_message_age_sec,
            "ai_provider": self.ai_brain.provider,
            "ai_fallback_provider": self.ai_brain.fallback_provider or None,
            "ai_active_provider": self.ai_brain.active_provider,
            "ai_using_fallback": self.ai_brain.using_fallback,
            "ai_fallback_reason": self.ai_brain.fallback_reason,
            "ai_model": self.ai_brain.active_model,
            "ai_status": ai_status,
            "ai_llm_state": ai_status.get("llm_state", "UNAVAILABLE"),
            "ai_healthy": bool(self._last_ai_ok and ai_status.get("llm_state") != "UNAVAILABLE"),
            "zalo_enabled": self.notifier.enabled if self.notifier is not None else False,
            "entity_count": self.context_engine.entity_count,
            "total_ha_entity_count": self.context_engine.total_ha_entity_count,
            "entity_filter_stats": self.context_engine.get_entity_filter_stats(),
            "event_stats": self.event_engine.stats,
            "sqlite_integrity": self._sqlite_integrity,
            "bg_task_errors": self._bg_task_errors,
            "active_bg_tasks": len(self._bg_tasks),
            "memory_lifecycle": {
                "enabled": bool(self.memory_lifecycle.enabled),
                "owner_mapping_configured": bool(self.get_owner_ha_user_ids()),
                "preflight_status": self.get_memory_lifecycle_preflight()["status"],
            },
        }
