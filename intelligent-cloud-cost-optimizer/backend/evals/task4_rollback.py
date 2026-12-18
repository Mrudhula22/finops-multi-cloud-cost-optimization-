"""
Task 4 — Rollback timing (mock infrastructure, real wall-clock)
==============================================================
Times the rollback path a handful of times on mock infrastructure and reports
real latency numbers (min / median / mean / max / p95).

Two rollback implementations exist in the codebase; both are timed:
  1. RollbackEngine.rollback()  (backend/execution/rollback.py) — called from
     /api/recommendations/{id}/execute when post-exec monitoring flags a
     rollback. Records its own duration_ms.
  2. ExecutionAgent._rollback() (backend/agents/execution_agent.py) — in-orchestrator
     simulated rollback.

Also times PostExecutionMonitor.monitor() (backend/execution/monitoring.py)
which is the "30-minute monitoring window" — note that it uses asyncio.sleep(0),
so the window completes instantly. This harness reports that honestly rather
than implying 30 real minutes elapsed.

All underlying cloud ops are mocked (no real credentials), but the timing is a
genuine wall-clock measurement of the actual code path (async dispatch + mock
adapter calls + audit logging).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import sys
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import warnings as _warnings
_warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(level=logging.ERROR)

from agents.execution_agent import ExecutionAgent
from agents.base_agent import AgentMemory
from execution.monitoring import PostExecutionMonitor
from execution.rollback import RollbackEngine

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
K = 12  # a handful of times


def _mock_action_record() -> Dict[str, Any]:
    """A realistic rightsizing action record on AWS (the rollback path that
    calls the real AWSComputeAdapter.resize_instance, which mocks without creds)."""
    return {
        "action_id": str(uuid.uuid4()),
        "recommendation_id": str(uuid.uuid4()),
        "action_type": "rightsizing",
        "provider": "aws",
        "resource_id": "i-0123456789abcdef0",
        "status": "success",
        "executed_by": "eval-harness",
        "started_at": datetime.utcnow().isoformat(),
        "completed_at": datetime.utcnow().isoformat(),
        "duration_ms": 120.0,
        "result": {
            "success": True,
            "original_config": {"instance_type": "t3.large"},
            "new_config": {"instance_type": "t3.medium"},
        },
        "error_message": None,
    }


def _pct(data: List[float], p: float) -> float:
    if not data:
        return 0.0
    s = sorted(data)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


def _summary(name: str, ms_list: List[float]) -> Dict[str, Any]:
    s = {
        "name": name,
        "runs": len(ms_list),
        "min_ms": round(min(ms_list), 3) if ms_list else 0,
        "median_ms": round(statistics.median(ms_list), 3) if ms_list else 0,
        "mean_ms": round(statistics.fmean(ms_list), 3) if ms_list else 0,
        "max_ms": round(max(ms_list), 3) if ms_list else 0,
        "p95_ms": round(_pct(ms_list, 95), 3) if ms_list else 0,
        "stdev_ms": round(statistics.pstdev(ms_list), 3) if len(ms_list) > 1 else 0.0,
    }
    return s


async def time_rollback_engine(k: int) -> List[float]:
    """RollbackEngine.rollback — the production /api path."""
    engine = RollbackEngine()
    times = []
    action = _mock_action_record()
    for _ in range(k):
        t0 = time.perf_counter()
        await engine.rollback(action, reason="performance_degradation",
                               triggered_by="eval-harness")
        times.append((time.perf_counter() - t0) * 1000.0)
    return times


async def time_execution_agent_rollback(k: int) -> List[float]:
    """ExecutionAgent._rollback — the in-orchestrator simulated rollback."""
    agent = ExecutionAgent(memory=AgentMemory())
    times = []
    action = _mock_action_record()
    failed_action = {"action_id": action["action_id"], "action_type": "rightsizing"}
    rec = {"current_config": {"instance_type": "t3.large"}}
    for _ in range(k):
        t0 = time.perf_counter()
        await agent._rollback(rec, failed_action)
        times.append((time.perf_counter() - t0) * 1000.0)
    return times


async def time_post_exec_monitor(k: int) -> Dict[str, Any]:
    """PostExecutionMonitor.monitor — the '30-minute monitoring window'."""
    monitor = PostExecutionMonitor()
    action = _mock_action_record()
    times = []
    final_verdicts = []
    for _ in range(k):
        t0 = time.perf_counter()
        result = await monitor.monitor(action, duration_minutes=30,
                                        check_interval_seconds=60)
        times.append((time.perf_counter() - t0) * 1000.0)
        final_verdicts.append(result.get("final_verdict"))
    return {
        "times_ms": times,
        "final_verdicts": final_verdicts,
        "claimed_window_minutes": 30,
        "actual_sleep": "asyncio.sleep(0) — window completes instantly (non-blocking)",
    }


def run() -> Dict[str, Any]:
    print("=" * 78)
    print("TASK 4 — Rollback timing (mock infrastructure, real wall-clock)")
    print("=" * 78)
    print(f"Runs per path : {K}")
    print(f"Infra         : mock (no real cloud credentials)")
    print()

    loop = asyncio.new_event_loop()
    try:
        rb_engine_times = loop.run_until_complete(time_rollback_engine(K))
        exec_agent_times = loop.run_until_complete(time_execution_agent_rollback(K))
        mon = loop.run_until_complete(time_post_exec_monitor(K))
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()

    rb_summary = _summary("RollbackEngine.rollback (production /api path)", rb_engine_times)
    ea_summary = _summary("ExecutionAgent._rollback (orchestrator, simulated)", exec_agent_times)
    mon_summary = _summary("PostExecutionMonitor.monitor (30-min window, mocked)", mon["times_ms"])

    for s in (rb_summary, ea_summary, mon_summary):
        print(f"{s['name']}")
        print(f"  runs={s['runs']}  min={s['min_ms']:.3f}ms  median={s['median_ms']:.3f}ms  "
              f"mean={s['mean_ms']:.3f}ms  max={s['max_ms']:.3f}ms  p95={s['p95_ms']:.3f}ms  "
              f"stdev={s['stdev_ms']:.3f}ms")
        print()

    print(f"PostExecutionMonitor final verdicts across runs: {mon['final_verdicts']}")
    print(f"  claimed 30-min window actually completes in ~{mon_summary['median_ms']:.3f}ms "
          f"(asyncio.sleep(0) is non-blocking).")
    print()
    print("Honest notes:")
    print("  - Underlying cloud ops are mocked (AWSComputeAdapter.resize_instance returns")
    print("    a mock result without credentials). The latency therefore measures the")
    print("    rollback CODE PATH (async dispatch + adapter call + audit logging), not")
    print("    a real cloud API round-trip. Real rollback latency would be dominated by")
    print("    the cloud provider's resize API (seconds to minutes).")
    print("  - RollbackEngine's own duration_ms field records the same wall-clock delta;")

    out = {
        "generated_at": datetime.utcnow().isoformat(),
        "runs": K,
        "infrastructure": "mock (no real credentials)",
        "rollback_engine": rb_summary,
        "execution_agent_rollback": ea_summary,
        "post_execution_monitor": {
            **mon_summary,
            "claimed_window_minutes": 30,
            "actual_sleep": mon["actual_sleep"],
            "final_verdicts": mon["final_verdicts"],
        },
        "raw_ms": {
            "rollback_engine": [round(x, 3) for x in rb_engine_times],
            "execution_agent_rollback": [round(x, 3) for x in exec_agent_times],
            "post_execution_monitor": [round(x, 3) for x in mon["times_ms"]],
        },
        "honesty_notes": [
            "Cloud ops mocked; latency measures the rollback code path, not a real cloud API call.",
            "Real rollback would be dominated by the provider resize API (seconds-minutes).",
            "PostExecutionMonitor claims a 30-min window but uses asyncio.sleep(0), completing instantly.",
        ],
    }
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "task4_rollback.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nResults saved -> {path}")
    return out


if __name__ == "__main__":
    run()
