"""Phase 1.5 — Epistemic Chat Context & Trace Explanation Builder.

Extracts chat context construction out of `Supervisor` and strictly separates:
- `observed_facts` (read-only live facts from HomeStateModel / sensors)
- `inferred_context` (TTL-bounded situational inferences with confidence & evidence)
- `predictions` (forecasted metrics explicitly tagged `fact_type='prediction'`)
- `confirmed_lessons` (ONLY `status='confirmed'` reusable lessons; NEVER `stale_review` or `candidate`)

Also formats structured epistemic payloads for `cognitive_traces.explanation_json` so
`DecisionExplainer` can reconstruct every decision deterministically with 0 LLM.
"""

from __future__ import annotations

from typing import Any, Mapping

from house_manager.engines.context_model import DataQualityReport, unfreeze_for_json
from house_manager.engines.home_state_model import HomeStateModel
from house_manager.engines.memory_context_adapter import build_memory_context, derive_vn_context_dims


class ChatContextBuilder:
    """Builds backward-compatible + epistemically-separated chat contexts and trace explanations."""

    def __init__(self, supervisor: Any) -> None:
        self._sup = supervisor

    async def build_chat_context(
        self,
        msg_clean: str,
        *,
        home_state: dict[str, Any],
        situational_context: Mapping[str, Any] | None = None,
        data_quality: DataQualityReport | None = None,
    ) -> dict[str, Any]:
        """Assemble live chat context with strict separation between observed facts, inferences & predictions."""
        sup = self._sup
        snap = sup.context_engine.build_snapshot()
        util_st = sup.utilities.get_status()
        mem = sup.memory_engine

        learned = await mem.get_learned_preferences() if hasattr(mem, "get_learned_preferences") else []
        semantic_mems = (
            await mem.get_semantic_memories(active_only=True, limit=12)
            if hasattr(mem, "get_semantic_memories")
            else []
        )
        recalled_mems = (
            await mem.search_memories(msg_clean, limit=6)
            if hasattr(mem, "search_memories")
            else []
        )
        confirmed_lessons = (
            await mem.get_usable_lessons(include_candidates=False, limit=10)
            if hasattr(mem, "get_usable_lessons")
            else []
        )
        season_name = (snap.get("season") or {}).get("name")
        period_now, day_type_now = derive_vn_context_dims()
        mem_conn = getattr(mem, "_conn", None)
        if mem_conn is not None:
            memory_ctx = await build_memory_context(
                mem_conn,
                query=msg_clean,
                period=period_now,
                day_type=day_type_now,
                season=season_name,
            )
        else:
            memory_ctx = {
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

        es = snap.get("energy_summary") or {}
        compact_energy = {
            k: {
                "value": (v or {}).get("state"),
                "unit": (v or {}).get("unit"),
                **({"flow": v["flow"]} if isinstance(v, dict) and v.get("flow") else {}),
            }
            for k, v in es.items()
            if k
            in (
                "pv_total_power",
                "load_power",
                "battery_soc",
                "battery_power_w",
                "today_pv",
                "today_load",
                "grid_voltage",
                "offgrid_shed",
            )
        }
        members_ctx = [
            {
                "name": p.get("name"),
                "role": p.get("role") or "",
                "note": p.get("note") or "",
                "state": p.get("state"),
            }
            for p in (snap.get("presence") or [])
            if str(p.get("entity_id", "")).startswith("person.")
        ]
        cam_map = (sup.config.settings.get("security_vision") or {}).get("camera_map") or {}
        cameras_ctx = {
            ck: str((cv or {}).get("label") or ck)
            for ck, cv in cam_map.items()
            if isinstance(cv, dict)
        }
        rooms_ctx: dict[str, list[dict[str, Any]]] = {}
        for rid, rinfo in (snap.get("rooms") or {}).items():
            if not isinstance(rinfo, dict):
                continue
            r_devs: list[dict[str, Any]] = []
            for grp in ("lights", "fans", "climates", "covers", "vacuums", "locks"):
                for item in rinfo.get(grp) or []:
                    eid = item.get("entity_id")
                    r_devs.append(
                        {
                            "id": eid,
                            "name": sup.notifier.resolve_device_name(eid) if sup.notifier else eid,
                            "state": item.get("state"),
                        }
                    )
            rooms_ctx[rinfo.get("name") or rid] = r_devs

        epistemic = self.extract_epistemic_summary(situational_context, data_quality)
        epistemic["confirmed_lessons"] = [
            {
                "lesson_id": ls.get("lesson_id"),
                "entity_id": ls.get("entity_id"),
                "decision_type": ls.get("decision_type"),
                "lesson_text": ls.get("lesson_text"),
                "confidence": ls.get("confidence"),
                "status": ls.get("status"),
            }
            for ls in confirmed_lessons
            if str(ls.get("status") or "") == "confirmed"
        ]

        return {
            "house_name": util_st.get("house_name"),
            "mode": sup.current_mode,
            "local_time": snap.get("local_time"),
            "season": (snap.get("season") or {}).get("name"),
            "weather": (snap.get("climate_details") or {}).get("weather") or {},
            "home_state": HomeStateModel.to_llm_context(home_state),
            "epistemic_context": epistemic,
            "members": members_ctx,
            "energy": compact_energy,
            "active_devices": [
                {
                    "id": d.get("entity_id"),
                    "name": sup.notifier.resolve_device_name(d.get("entity_id")) if sup.notifier else d.get("name"),
                    "state": d.get("state"),
                }
                for d in (snap.get("active_devices") or [])[:25]
            ],
            "climate_units": (snap.get("climate_details") or {}).get("units") or [],
            "fans": snap.get("fan_details") or [],
            "rooms": rooms_ctx,
            "open_exterior_doors": util_st.get("open_exterior_doors") or [],
            "rain_level": util_st.get("rain_level_vi"),
            "cameras": cameras_ctx,
            "maintenance_due": [m["name"] for m in (util_st.get("maintenance") or []) if m.get("is_due")],
            "learned_preferences": learned[:6],
            "semantic_memories": [
                {"key": s["mem_key"], "subject": s["subject"], "content": s["content"], "source": s["source"]}
                for s in semantic_mems[:8]
            ],
            "recalled_memories": [
                {"layer": r["layer"], "summary": r["summary"], "ts": r["ts"]}
                for r in recalled_mems[:6]
            ],
            "memory_context": memory_ctx,
        }

    @staticmethod
    def extract_epistemic_summary(
        situational_context: Mapping[str, Any] | None,
        data_quality: DataQualityReport | None,
    ) -> dict[str, Any]:
        """Produce strictly separated JSON-safe `observed_facts`, `inferred_context`, and `predictions`."""
        sit = dict(situational_context or {})
        obs_raw = unfreeze_for_json(sit.get("observed_facts") or {})
        inf_raw = unfreeze_for_json(sit.get("inferred_context") or {})
        pred_raw = unfreeze_for_json(sit.get("predictions") or {})

        obs_compact: dict[str, Any] = {}
        if isinstance(obs_raw, dict):
            fresh = obs_raw.get("data_freshness") or {}
            en = obs_raw.get("energy") or {}
            pres = obs_raw.get("presence") or {}
            obs_compact = {
                "fact_type": "observed_fact",
                "ha_connected": fresh.get("ha_connected"),
                "is_stale_snapshot": fresh.get("is_stale_snapshot"),
                "battery_soc_pct": en.get("battery_soc_pct"),
                "pv_power_kw": en.get("pv_power_kw"),
                "load_power_kw": en.get("load_power_kw"),
                "people_home_count": pres.get("people_home_count"),
                "people_away_count": pres.get("people_away_count"),
            }

        inf_compact: dict[str, Any] = {}
        if isinstance(inf_raw, dict):
            inf_compact = {
                "fact_type": "inferred_context",
                "household_mode": inf_raw.get("household_mode"),
                "sleeping_state": inf_raw.get("sleeping_state"),
                "guest_present": inf_raw.get("guest_present"),
                "guest_rooms": list(inf_raw.get("guest_rooms") or []),
                "active_assertions": list(inf_raw.get("active_assertions") or [])[:8],
            }

        pred_compact: dict[str, Any] = {
            "fact_type": "prediction",
            "items": pred_raw if isinstance(pred_raw, dict) else {},
        }

        return {
            "observed_facts": obs_compact,
            "inferred_context": inf_compact,
            "predictions": pred_compact,
            "data_quality": data_quality.to_dict() if data_quality is not None else {},
        }

    @staticmethod
    def build_trace_explanation(
        *,
        routing_dict: dict[str, Any],
        situational_context: Mapping[str, Any] | None,
        data_quality: DataQualityReport | None,
        extra_observed: list[str] | None = None,
        extra_inferred: list[str] | None = None,
        extra_unknowns: list[str] | None = None,
    ) -> dict[str, Any]:
        """Format `cognitive_traces.explanation_json` with explicit epistemic separation for 0-LLM DecisionExplainer."""
        sit = dict(situational_context or {})
        obs_raw = unfreeze_for_json(sit.get("observed_facts") or {})
        inf_raw = unfreeze_for_json(sit.get("inferred_context") or {})
        pred_raw = unfreeze_for_json(sit.get("predictions") or {})

        observed_facts: list[str] = []
        inferred_context: list[str] = []
        predictions: list[str] = []
        unknowns_and_gaps: list[str] = []

        if isinstance(obs_raw, dict):
            fresh = obs_raw.get("data_freshness") or {}
            observed_facts.append(f"ha_connected={fresh.get('ha_connected')}")
            en = obs_raw.get("energy") or {}
            if en.get("battery_soc_pct") is not None:
                observed_facts.append(
                    f"energy:soc={en.get('battery_soc_pct')}%,pv={en.get('pv_power_kw')}kW,load={en.get('load_power_kw')}kW"
                )
            pres = obs_raw.get("presence") or {}
            if pres:
                observed_facts.append(
                    f"presence:home={pres.get('people_home_count')},away={pres.get('people_away_count')}"
                )
        for item in extra_observed or ():
            if item and item not in observed_facts:
                observed_facts.append(item)

        if isinstance(inf_raw, dict):
            if inf_raw.get("household_mode") is not None:
                inferred_context.append(f"household_mode={inf_raw.get('household_mode')}")
            if inf_raw.get("sleeping_state") is not None:
                inferred_context.append(f"sleeping_state={inf_raw.get('sleeping_state')}")
                if inf_raw.get("sleeping_state") == "unknown":
                    unknowns_and_gaps.append("sleeping_state=unknown (thiếu bằng chứng khẳng định gia đình đang ngủ)")
            if inf_raw.get("guest_present") is not None:
                inferred_context.append(f"guest_present={inf_raw.get('guest_present')}")
            # Surface explicit presence contradiction (e.g., all person.* away while indoor presence sensor is ON)
            room_sits = inf_raw.get("room_situations") if isinstance(inf_raw.get("room_situations"), dict) else {}
            if isinstance(obs_raw, dict):
                pres_obs = obs_raw.get("presence") or {}
                if pres_obs.get("people_home_count") == 0 and pres_obs.get("people_away_count", 0) > 0:
                    occ_rooms = [
                        str(r.get("name") or rid)
                        for rid, r in room_sits.items()
                        if isinstance(r, dict) and r.get("occupancy_status") == "occupied"
                    ]
                    if occ_rooms:
                        unknowns_and_gaps.append(
                            f"presence_contradiction:people_home=0 nhưng cảm biến phòng đang báo có người ({', '.join(occ_rooms)})"
                        )
        for item in extra_inferred or ():
            if item and item not in inferred_context:
                inferred_context.append(item)

        if isinstance(pred_raw, dict):
            for pk, pv in pred_raw.items():
                if isinstance(pv, dict):
                    predictions.append(
                        f"prediction:{pk}(reliable={pv.get('reliable')},confidence={pv.get('confidence')})"
                    )

        if data_quality is not None:
            if not data_quality.ha_connected:
                unknowns_and_gaps.append("transport:ha_disconnected")
            if not data_quality.snapshot_fresh:
                unknowns_and_gaps.append("transport:snapshot_stale")
            for dom_name, dq_dom in data_quality.domains.items():
                for gap in dq_dom.gaps:
                    g_str = f"{dom_name}:{gap}"
                    if g_str not in unknowns_and_gaps:
                        unknowns_and_gaps.append(g_str)
        for item in extra_unknowns or ():
            if item and item not in unknowns_and_gaps:
                unknowns_and_gaps.append(item)

        return {
            "observed_facts": observed_facts,
            "inferred_context": inferred_context,
            "predictions": predictions,
            "unknowns_and_gaps": unknowns_and_gaps,
            "routing": routing_dict,
            "data_quality": data_quality.to_dict() if data_quality is not None else {},
        }

    @staticmethod
    def sanitize_chat_actions(actions: list[Any]) -> list[Any]:
        """Force server-trusted chat manager & strip internal flags from LLM-extracted actions."""
        from house_manager.engines.policy_engine import ProposedAction

        return [
            ProposedAction(
                domain=a.domain,
                service=a.service,
                entity_id=a.entity_id,
                data={k: v for k, v in dict(a.data or {}).items() if not str(k).startswith("_")},
                reason=a.reason,
                manager="butler_chat",
                expected_state=a.expected_state,
                command_origin="chat_ai_extracted",
                auto_confirm=False,
            )
            for a in actions
        ]

    async def finalize_chat_turn(
        self,
        *,
        msg_clean: str,
        session_id: str,
        reply: str,
        house_ctx: dict[str, Any],
        llm_res: dict[str, Any],
        raw_actions: list[Any],
        exec_res: list[Any],
        pending_approval: dict[str, Any] | None,
        captured_pref: dict[str, Any] | None,
        trace_id: str,
        profile: str,
    ) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
        """Apply kinship safety check, execution reconciliation, approval summary, optional camera Vision, and logging."""
        sup = self._sup
        member_records = [
            {"name": str(m.get("name") or ""), "role": str(m.get("role") or ""), "note": str(m.get("note") or "")}
            for m in (house_ctx.get("members") or [])
        ]
        if sup.voice_engine._has_wrong_member_title(reply, member_records):
            reply = "Dạ em đã kiểm tra tình trạng ngôi nhà theo đúng yêu cầu của gia đình rồi ạ."

        exec_dicts = [r.to_dict() for r in exec_res]
        if exec_res:
            reply = sup._reconcile_chat_reply_with_execution(reply, exec_res)
        if pending_approval is not None:
            appr_names = ", ".join(
                str(a.get("entity_id") or a.get("service"))
                for a in (pending_approval.get("actions") or [])
            )
            appr_note = (
                f"Dạ ở chế độ {sup.autonomy_mode}, em đã đưa lệnh ({appr_names}) vào "
                f"Hàng đợi chờ duyệt (mã {pending_approval['id']}, hiệu lực {int(pending_approval['ttl_sec'] // 60)} phút) "
                f"để gia đình xác nhận trước khi thực thi ạ."
            )
            reply = f"{reply}\n\n{appr_note}" if exec_res else appr_note

        if raw_actions:
            await sup.memory_engine.log_decision(
                {
                    "manager": "butler_chat",
                    "summary": f"Chat: {msg_clean[:80]} → {reply[:120]}",
                    "risk_level": "low",
                    "no_action_needed": False,
                    "provider_used": str(llm_res.get("provider_used") or ""),
                    "model_used": str(llm_res.get("model_used") or ""),
                    "used_fallback": bool(llm_res.get("used_fallback", False)),
                    "actions": [
                        {
                            "domain": a.domain,
                            "service": a.full_service,
                            "entity_id": a.entity_id,
                            "data": dict(a.data or {}),
                            "reason": a.reason,
                            "expected_state": a.expected_state,
                        }
                        for a in raw_actions
                    ],
                    "execution": exec_dicts,
                }
            )

        vision_out: dict[str, Any] | None = None
        v_cam = llm_res.get("verify_camera")
        cam_map = (sup.config.settings.get("security_vision") or {}).get("camera_map") or {}
        if v_cam and v_cam in cam_map:
            try:
                async with sup._vision_lock:
                    vision_out = await sup.verify_camera_security(v_cam, trigger_alert=False)
                v_info = (vision_out or {}).get("vision") or {}
                cam_lbl = (house_ctx.get("cameras") or {}).get(v_cam, v_cam)
                reply = (
                    f"{reply}\n\n[AI Vision — {cam_lbl}]: "
                    f"{v_info.get('activity') or ''} — {v_info.get('reason') or ''}"
                ).strip()
            except Exception:
                pass

        if hasattr(sup.memory_engine, "log_chat_message"):
            await sup.memory_engine.log_chat_message(
                "assistant",
                reply,
                session_id=session_id,
                actions=exec_dicts,
                metadata={
                    "provider_used": llm_res.get("provider_used"),
                    "model_used": llm_res.get("model_used"),
                    "captured_preference": captured_pref["mem_key"] if captured_pref else None,
                    "trace_id": trace_id,
                    "pipeline_profile": profile,
                },
            )
        return reply, vision_out, exec_dicts
