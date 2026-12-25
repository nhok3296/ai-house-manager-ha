"""Stage 3-4 tests: AIBrain JSON parsing, HomeManager, EnergyManager, and Policy blocking unsafe AI plans."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from house_manager.config import load_yaml
from house_manager.engines.ai_brain import AIBrain
from house_manager.engines.policy_engine import PolicyEngine
from house_manager.managers.energy_manager import EnergyManager
from house_manager.managers.home_manager import HomeManager


def test_ai_brain_parses_structured_json_plan() -> None:
    raw = """
    {
      "summary": "Phòng khách không có người, đề xuất tắt đèn.",
      "risk_level": "low",
      "no_action_needed": false,
      "conflicts": [],
      "actions": [
        {
          "domain": "light",
          "service": "turn_off",
          "entity_id": "light.phong_khach",
          "data": {},
          "reason": "Không có hiện diện",
          "expected_state": "off"
        }
      ]
    }
    """
    plan = AIBrain._parse_plan("home_manager", raw)
    assert not plan.no_action_needed
    assert len(plan.actions) == 1
    assert plan.actions[0].entity_id == "light.phong_khach"
    assert plan.actions[0].manager == "home_manager"


def test_energy_manager_slice_and_policy_blocks_modbus_hallucination() -> None:
    em = EnergyManager()
    snapshot = {
        "energy": [{"entity_id": "sensor.inverter_battery", "state": "18"}],
        "active_devices": [{"entity_id": "climate.phong_khach", "state": "cool"}],
        "presence": [],
        "security": [{"entity_id": "camera.truoc_cong", "state": "idle"}],
    }
    sliced = em.slice_context(snapshot, [])
    assert "energy" in sliced
    assert "security" not in sliced

    # Even if AI hallucinates a modbus write, PolicyEngine must reject it
    hallucinated = '{"summary":"Force discharge","no_action_needed":false,"actions":[{"domain":"modbus","service":"write_register","data":{"address":8474,"value":3000}}]}'
    plan = AIBrain._parse_plan("energy_manager", hallucinated)
    policies = load_yaml(Path(__file__).resolve().parents[1] / "config" / "policies.yaml")
    pe = PolicyEngine(policies, {"min_safe_soc_pct": 15})
    decisions = pe.validate_plan(plan.actions, mode="full_auto", context_snapshot=snapshot)
    assert len(decisions) == 1
    assert not decisions[0].allowed


def test_home_manager_context_slice() -> None:
    hm = HomeManager()
    snapshot = {
        "presence": [{"entity_id": "person.chu_nha", "state": "home"}],
        "devices": {"lights": [{"entity_id": "light.bep", "state": "on"}]},
        "active_devices": [{"entity_id": "light.bep", "state": "on"}],
        "environment": [],
        "energy": [{"entity_id": "sensor.pv", "state": "3000"}],
        "recent_actions": [],
    }
    sliced = hm.slice_context(snapshot, [{"category": "home", "entity_id": "light.bep"}])
    assert len(sliced["presence"]) == 1
    assert "energy" not in sliced


@pytest.mark.asyncio
async def test_ninerouter_primary_fallback_to_ollama_on_quota_and_recovery() -> None:
    import httpx

    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_model="test/combo-fast",
        ollama_model="qwen2.5:7b",
        fallback_cooldown_sec=300.0,
    )

    calls: list[str] = []
    ninerouter_quota_exhausted = True

    async def fake_call_provider(provider: str, system_prompt: str, user_msg: str) -> tuple[str, str]:
        calls.append(provider)
        if provider == "9router":
            if ninerouter_quota_exhausted:
                req = httpx.Request("POST", "http://127.0.0.1:20128/v1/chat/completions")
                resp = httpx.Response(429, text='{"error":"insufficient_quota"}', request=req)
                raise httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)
            return '{"summary":"OK from 9router","risk_level":"low","no_action_needed":true,"actions":[]}', "test/combo-fast"
        return '{"summary":"OK from ollama backup","risk_level":"low","no_action_needed":true,"actions":[]}', "qwen2.5:7b"

    brain._call_provider = fake_call_provider  # type: ignore[method-assign]

    # 1. 9Router hits 429 -> immediately falls back to Ollama in same turn
    plan1 = await brain.reason("energy_manager", "sys", {}, [])
    assert plan1.error is None
    assert plan1.provider_used == "ollama"
    assert plan1.used_fallback is True
    assert brain.using_fallback is True
    assert "hết token/quota" in (brain.fallback_reason or "")
    assert calls == ["9router", "ollama"]

    # 2. Next call within cooldown goes directly to Ollama (no wasted 9Router call)
    plan2 = await brain.reason("home_manager", "sys", {}, [])
    assert plan2.provider_used == "ollama"
    assert plan2.used_fallback is True
    assert calls == ["9router", "ollama", "ollama"]

    # 3. After quota refills and cooldown resets, automatically returns to 9Router primary
    ninerouter_quota_exhausted = False
    brain.reset_fallback()
    plan3 = await brain.reason("energy_manager", "sys", {}, [])
    assert plan3.provider_used == "9router"
    assert plan3.used_fallback is False
    assert brain.using_fallback is False
    assert calls == ["9router", "ollama", "ollama", "9router"]


def test_ninerouter_402_payment_required_classified_as_quota() -> None:
    import httpx

    req = httpx.Request("POST", "http://127.0.0.1:20128/v1/chat/completions")
    resp = httpx.Response(402, text="Payment Required: out of credits", request=req)
    exc = httpx.HTTPStatusError("402", request=req, response=resp)
    msg = AIBrain._classify_failure_reason("9router", exc)
    assert "hết token/quota" in msg and "402" in msg


def test_extract_openai_content_handles_sse_stream_chunks() -> None:
    import httpx

    sse_body = (
        'data: {"choices":[{"delta":{"content":"{\\"summary\\":"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"\\"OK\\"}"}}]}\n\n'
        "data: [DONE]\n"
    )
    resp = httpx.Response(200, text=sse_body)
    assert AIBrain._extract_openai_content(resp) == '{"summary":"OK"}'


@pytest.mark.asyncio
async def test_ninerouter_auto_rotation_and_per_model_quota_failover() -> None:
    import httpx

    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_model="auto",
        ninerouter_pool_cfg={
            "text_models": ["kr/claude-haiku-4.5", "oc/deepseek-v4.1-flash-free", "gemini/gemini-3-flash-preview"],
            "max_attempts_per_call": 3,
            "quota_cooldown_sec": 900,
        },
    )
    brain._cached_9r_catalog = {
        "kr/claude-haiku-4.5",
        "oc/deepseek-v4.1-flash-free",
        "gemini/gemini-3-flash-preview",
    }
    brain._cached_9r_catalog_ts = 9e12

    called_models: list[str] = []

    async def fake_openai_compat(base_url, headers, model, system_prompt, user_msg, timeout):
        called_models.append(model)
        if model == "kr/claude-haiku-4.5":
            # Simulate quota 429 on model #1 -> must immediately rotate to model #2 on 9router (NOT Ollama!)
            req = httpx.Request("POST", f"{base_url}/chat/completions")
            resp = httpx.Response(429, text='{"error":"rate_limit"}', request=req)
            raise httpx.HTTPStatusError("429", request=req, response=resp)
        return '{"summary":"OK","risk_level":"low","no_action_needed":true,"actions":[]}'

    brain._call_openai_compat = fake_openai_compat  # type: ignore[method-assign]

    # Call 1: kr hits 429 -> skips to oc/deepseek -> succeeds on 9router without falling back to Ollama!
    p1 = await brain.reason("energy_manager", "sys", {}, [])
    assert p1.provider_used == "9router"
    assert p1.used_fallback is False
    assert p1.model_used == "oc/deepseek-v4.1-flash-free"
    assert "kr/claude-haiku-4.5" in brain.get_status()["cooling_down_models"]

    # Call 2: round-robin moves to gemini/gemini-3-flash-preview and skips cooling-down kr!
    p2 = await brain.reason("home_manager", "sys", {}, [])
    assert p2.provider_used == "9router"
    assert p2.model_used == "gemini/gemini-3-flash-preview"
    assert called_models == [
        "kr/claude-haiku-4.5",
        "oc/deepseek-v4.1-flash-free",
        "gemini/gemini-3-flash-preview",
    ]


@pytest.mark.asyncio
async def test_ninerouter_rotates_away_from_invalid_json_model() -> None:
    brain = AIBrain(
        provider="9router",
        fallback_provider="ollama",
        ninerouter_model="auto",
        ninerouter_pool_cfg={
            "text_models": ["gemini/gemini-3-flash-preview", "kr/claude-haiku-4.5"],
            "max_attempts_per_call": 2,
        },
    )
    brain._cached_9r_catalog = {"gemini/gemini-3-flash-preview", "kr/claude-haiku-4.5"}
    brain._cached_9r_catalog_ts = 9e12

    async def fake_compat(base_url, headers, model, system_prompt, user_msg, timeout):
        if model == "gemini/gemini-3-flash-preview":
            return '{"summary": "bi cat cut giua chung...'  # Invalid truncated JSON
        return '<think>ok</think>{"summary":"Valid JSON","risk_level":"low","no_action_needed":true,"actions":[]}'

    brain._call_openai_compat = fake_compat  # type: ignore[method-assign]
    plan = await brain.reason("security_manager", "sys", {}, [])
    assert plan.error is None
    assert plan.model_used == "kr/claude-haiku-4.5"
    assert plan.summary == "Valid JSON"
    assert "gemini/gemini-3-flash-preview" in brain.get_status()["cooling_down_models"]
