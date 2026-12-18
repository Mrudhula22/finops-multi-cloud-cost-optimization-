"""Run all four eval harnesses in sequence and print a combined summary."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import task1_pipeline
import task2_terraform
import task3_planner
import task4_rollback

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")


def main() -> None:
    print("\n")
    r1 = task1_pipeline.run()
    print("\n")
    r2 = task2_terraform.run()
    print("\n")
    r3 = task3_planner.run()
    print("\n")
    r4 = task4_rollback.run()

    combined = {
        "generated_at": datetime.utcnow().isoformat(),
        "task1_pipeline": _trim(r1),
        "task2_terraform": _trim(r2),
        "task3_planner": _trim(r3),
        "task4_rollback": _trim(r4),
    }
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "summary.json")
    with open(path, "w") as f:
        json.dump(combined, f, indent=2, default=str)

    print("\n" + "=" * 78)
    print("COMBINED SUMMARY")
    print("=" * 78)
    print(f"Task 1 (pipeline designs):")
    for name, m in r1["designs"].items():
        print(f"  {name:<32} false_auto={m['false_approvals_auto']:>3}  "
              f"savings_captured_auto=₹{m['savings_captured_auto_inr']:>10,.0f}  "
              f"capture_rate={m['savings_capture_rate']*100:>5.1f}%  precision={m['auto_precision']*100:>5.1f}%")
    bb = r1["budget_breach_addendum"]["post_hoc_breach"]
    print(f"  post_hoc (BREACH addendum)     false_auto={bb['false_approvals_auto']:>3}  "
          f"savings_captured_auto=₹{bb['savings_captured_auto_inr']:>10,.0f}  "
          f"(circuit-breaker: all AUTO→MANUAL)")
    print(f"Task 2 (terraform dry-run) : pass_rate={r2['pass_rate']*100:.1f}% "
          f"(validator={r2['validator']})")
    print(f"Task 3 (planner stability): rule_based exact_match={r3['rule_based']['exact_match_rate']*100:.1f}%  "
          f"{'llm_skipped='+str(r3['llm'].get('reason','')) if r3['llm'].get('skipped') else 'llm_exact_match='+str(r3['llm']['exact_match_rate']*100)+'%'}")
    print(f"Task 4 (rollback timing)  : RollbackEngine median={r4['rollback_engine']['median_ms']:.3f}ms "
          f"Monitor median={r4['post_execution_monitor']['median_ms']:.3f}ms")
    print(f"\nAll results -> {RESULTS_DIR}/  (task1_pipeline.json, task2_terraform.json, "
          f"task3_planner.json, task4_rollback.json, summary.json)")


def _trim(r: dict) -> dict:
    """Drop large nested lists from the combined summary to keep it readable."""
    import copy
    c = copy.deepcopy(r)
    # task1: keep design metrics, drop per-scenario detail already in metrics
    # task2: drop per-plan results (kept in its own file)
    if "results" in c and isinstance(c["results"], list):
        c["results"] = f"<{len(c['results'])} entries — see task file>"
    return c


if __name__ == "__main__":
    main()
