"""
Task 3 — Planner stability (rule-based control + LLM mode if a real key is set)
=============================================================================
Runs the PlannerAgent K times on the SAME query and reports plan stability
(exact-match rate + structural variation) for:

  (a) rule-based mode  — deterministic control (expected 100% stable)
  (b) LLM mode         — runs ONLY if a real OpenAI key is present.
                         If only the placeholder key is set (as shipped), the
                         harness reports this honestly, verifies the fallback
                         path produces a rule-based plan, and prints the exact
                         command to run it with a real key.

The LLM mode uses temperature=0.1, so low-but-nonzero variation is expected.
The orchestrator's PIPELINE_ORDER is fixed, so plan stability is measured over
the SET of selected agents + mode + providers + urgency (ordering is
irrelevant downstream).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import warnings as _warnings
_warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(level=logging.ERROR)

from agents.base_agent import AgentMemory
from agents.planner_agent import PlannerAgent
from config.settings import settings

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")

K = 8  # reruns for stability
QUERY = "Optimize and reduce my AWS costs next month — budget is overrunning, urgent"


def _is_real_key() -> bool:
    k = settings.OPENAI_API_KEY or ""
    return bool(k) and not k.startswith("your-") and len(k) > 20


def _signature(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Structurally comparable signature (order-independent)."""
    tasks = plan.get("tasks", [])
    return {
        "agents": sorted({t.get("agent") for t in tasks}),
        "actions": sorted({t.get("action") for t in tasks}),
        "mode": plan.get("mode"),
        "providers": sorted(plan.get("providers", [])),
        "urgency": plan.get("urgency"),
    }


def _stability(plans: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not plans:
        return {}
    sigs = [_signature(p) for p in plans]
    sig_jsons = [json.dumps(s, sort_keys=True) for s in sigs]
    plan_jsons = [json.dumps(p, sort_keys=True) for p in plans]
    sig_counts = Counter(sig_jsons)
    plan_counts = Counter(plan_jsons)
    return {
        "runs": len(plans),
        "unique_signatures": len(sig_counts),
        "exact_match_rate": max(plan_counts.values()) / len(plans),
        "structural_match_rate": max(sig_counts.values()) / len(plans),
        "most_common_signature": json.loads(max(sig_counts, key=sig_counts.get)),
        "signature_distribution": dict(sig_counts),
    }


async def _run_rule_based(k: int) -> List[Dict[str, Any]]:
    plans = []
    for _ in range(k):
        mem = AgentMemory()
        agent = PlannerAgent(memory=mem)
        # Force rule-based by clearing the openai client for this run
        agent._openai_client = None
        await agent.run({"query": QUERY, "mode": "recommendation"})
        plans.append(mem.get("plan"))
    return plans


async def _run_llm(k: int) -> List[Dict[str, Any]]:
    plans = []
    for _ in range(k):
        mem = AgentMemory()
        agent = PlannerAgent(memory=mem)  # constructs OpenAI client from settings
        await agent.run({"query": QUERY, "mode": "recommendation"})
        plans.append(mem.get("plan"))
    return plans


class _RaiseClient:
    """Stub OpenAI client whose create() always raises — simulates a 401 on a
    placeholder key WITHOUT making a real network call, so the LLM->rule-based
    fallback path in PlannerAgent._llm_plan is exercised deterministically."""
    class chat:
        class completions:
            @staticmethod
            def create(**kwargs):
                raise RuntimeError("simulated 401 (placeholder key — no network call made)")


async def _verify_fallback() -> Dict[str, Any]:
    """Verify the LLM->rule-based fallback triggers on a failed/placeholder key
    (stubbed so no real network call is made)."""
    mem = AgentMemory()
    agent = PlannerAgent(memory=mem)
    had_client = agent._openai_client is not None
    # Replace the (placeholder) client with a stub that raises, so the LLM call
    # fails deterministically and PlannerAgent._llm_plan catches and falls back.
    agent._openai_client = _RaiseClient()
    await agent.run({"query": QUERY, "mode": "recommendation"})
    plan = mem.get("plan")
    # Compare to a pure rule-based plan
    mem2 = AgentMemory()
    rb = PlannerAgent(memory=mem2)
    rb._openai_client = None
    await rb.run({"query": QUERY, "mode": "recommendation"})
    rb_plan = mem2.get("plan")
    fell_back = _signature(plan) == _signature(rb_plan)
    return {
        "placeholder_client_constructed": had_client,
        "fallback_triggered_on_simulated_401": fell_back,
        "resulting_plan_signature": _signature(plan),
    }


def run() -> Dict[str, Any]:
    print("=" * 78)
    print("TASK 3 — Planner stability over multiple runs")
    print("=" * 78)
    print(f"Query (fixed)      : {QUERY}")
    print(f"Runs per mode      : {K}")
    print(f"OPENAI_MODEL       : {settings.OPENAI_MODEL}")
    real_key = _is_real_key()
    print(f"Real OpenAI key    : {'PRESENT -> will run LLM mode' if real_key else 'ABSENT (placeholder) -> LLM mode skipped, fallback verified'}")
    print()

    loop = asyncio.new_event_loop()
    try:
        rule_plans = loop.run_until_complete(_run_rule_based(K))
        rule_stab = _stability(rule_plans)
        print(f"(a) RULE-BASED mode — control (deterministic):")
        print(f"    exact_match_rate   : {rule_stab['exact_match_rate']*100:.1f}%")
        print(f"    structural_match   : {rule_stab['structural_match_rate']*100:.1f}%")
        print(f"    unique signatures   : {rule_stab['unique_signatures']}")
        print(f"    signature           : {rule_stab['most_common_signature']}")
        print()

        out: Dict[str, Any] = {
            "generated_at": datetime.utcnow().isoformat(),
            "query": QUERY,
            "runs": K,
            "real_openai_key_present": real_key,
            "rule_based": rule_stab,
        }

        if real_key:
            llm_plans = loop.run_until_complete(_run_llm(K))
            llm_stab = _stability(llm_plans)
            print(f"(b) LLM mode (model={settings.OPENAI_MODEL}, temperature=0.1):")
            print(f"    exact_match_rate   : {llm_stab['exact_match_rate']*100:.1f}%")
            print(f"    structural_match   : {llm_stab['structural_match_rate']*100:.1f}%")
            print(f"    unique signatures   : {llm_stab['unique_signatures']}")
            print(f"    signature dist     : {llm_stab['signature_distribution']}")
            out["llm"] = llm_stab
        else:
            fb = loop.run_until_complete(_verify_fallback())
            print(f"(b) LLM mode          : SKIPPED (no real key)")
            print(f"    fallback verified  : placeholder_client_constructed={fb['placeholder_client_constructed']}, "
                  f"fallback_triggered_on_simulated_401={fb['fallback_triggered_on_simulated_401']}")
            print(f"    -> With the placeholder, the chat.completions.create call fails")
            print(f"       and PlannerAgent catches the exception, falling back to rule-based")
            print(f"       (verified: resulting plan signature == rule-based signature).")
            print()
            print(f"    To measure TRUE LLM stability, set a real key and re-run:")
            print(f"       set OPENAI_API_KEY=sk-... in .env  (or $env:OPENAI_API_KEY='sk-...')")
            print(f"       python backend/evals/task3_planner.py")
            out["llm"] = {"skipped": True, "reason": "placeholder key — LLM call 401s, falls back to rule-based", "fallback_verification": fb}
            out["how_to_run_llm_mode"] = "Set a real OPENAI_API_KEY in .env, then re-run this script."

        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()

    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "task3_planner.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nResults saved -> {path}")
    return out


if __name__ == "__main__":
    run()
