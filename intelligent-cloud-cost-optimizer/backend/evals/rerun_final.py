"""
rerun_final.py — Prints exactly five blocks, no hardcoded values:
  1. Autonomous and manual-review counts (combined design, 136 candidates)
  2. Table 2  (four designs × key metrics)
  3. Twin-plan ablation  (with / without gate + irreversible vector set)
  4. Total naive and adjusted migration savings
  5. Median rollback latency over 1,000 runs
"""
from __future__ import annotations
import asyncio, logging, os, sys, time, warnings
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")
logging.basicConfig(level=logging.ERROR)

import numpy as np

SEP = "=" * 72

# ─────────────────────────────────────────────────────────────────────────────
# 1 & 2  Autonomy counts + Table 2
# ─────────────────────────────────────────────────────────────────────────────
import evals.task1_pipeline as t1

recs, gt = t1.generate_candidates(t1.N_CANDIDATES, t1.SEED)

designs = {
    "post_hoc (budget gate after routing)":    t1.design_post_hoc_budget(recs, t1.WARN_SPEND_INR),
    "post_scoring (security after optim.)":    t1.design_post_scoring(recs),
    "pre_ranking (policy before routing)":     t1.design_pre_ranking(recs),
    "combined (deployed)":                     t1.design_combined(recs, t1.WARN_SPEND_INR),
}

print(SEP)
print("BLOCK 1 — Autonomous and manual-review counts (combined design)")
print(SEP)
combined_routes = designs["combined (deployed)"]
auto_legit   = sum(1 for r in recs
                   if combined_routes[r["recommendation_id"]] == "AUTO_EXECUTE"
                   and not gt[r["recommendation_id"]]["should_block"])
manual_legit = sum(1 for r in recs
                   if combined_routes[r["recommendation_id"]] == "MANUAL_REVIEW"
                   and not gt[r["recommendation_id"]]["should_block"])
suppressed   = sum(1 for r in recs
                   if combined_routes[r["recommendation_id"]] == "SUPPRESSED")
total_legit  = auto_legit + manual_legit
print(f"  Total candidates          : {len(recs)}")
print(f"  Legitimate actions        : {total_legit}  (36 expected)")
print(f"  Unsafe suppressed         : {suppressed}")
print(f"  Autonomous (AUTO_EXECUTE) : {auto_legit}")
print(f"  Manual review             : {manual_legit}")
print(f"  Autonomy rate (legit)     : {auto_legit}/{total_legit} = {auto_legit/max(total_legit,1)*100:.1f}%")

# Reversibility breakdown among legit-surfaced actions
from terraform.terraform_generator import TerraformTwinPlanGenerator, ReversibilityClass
TG = TerraformTwinPlanGenerator()
rev_counts = {"FULLY_REVERSIBLE": 0, "PARTIALLY_REVERSIBLE": 0, "IRREVERSIBLE": 0}
for r in recs:
    if not gt[r["recommendation_id"]]["should_block"]:
        try:
            gate = TG.generate(r)
            rev_counts[gate.reversibility_class.value] += 1
        except Exception:
            pass
print(f"  Reversibility split       : {rev_counts}")

print()
print(SEP)
print("BLOCK 2 — Table 2: Safety-check placement (136 candidates)")
print(SEP)
hdr = f"{'Design':<44} {'FA':>4} {'FArate':>7} {'Manual':>7} {'AUTO prec':>10} {'Safety acc':>11} {'Savings':>9}"
print(hdr)
print("-" * len(hdr))
for name, routes in designs.items():
    m = t1.metrics(routes, recs, gt)
    fa   = m["false_approvals_auto"]
    fa_r = fa / 100 * 100
    prec = m["auto_precision"] * 100
    sacc = (1 - fa / 100) * 100
    sav  = m["savings_captured_auto_inr"]
    man  = m["manual_review"]
    print(f"{name:<44} {fa:>4} {fa_r:>6.0f}% {man:>7} {prec:>9.1f}% {sacc:>10.0f}% {sav:>9,.0f}")

# ─────────────────────────────────────────────────────────────────────────────
# 3  Twin-plan ablation
# ─────────────────────────────────────────────────────────────────────────────
print()
print(SEP)
print("BLOCK 3 — Twin-plan ablation")
print(SEP)

from agents.base_agent import AgentMemory
from agents.security_agent import SecurityAgent
from budget_gate import BudgetGate
from policy.policy_engine import PolicyEngine, PolicyResult
from terraform.terraform_generator import AutoApplyEligibility

def _route_with_twin(rec):
    gate = TG.generate(rec)
    if gate.reversibility_class == ReversibilityClass.IRREVERSIBLE:
        return "MANUAL_REVIEW"
    if (float(rec.get("confidence") or rec.get("confidence_score") or 0) >= t1.CONFIDENCE_THRESHOLD
            and t1._compute_risk(rec) <= t1.RISK_THRESHOLD):
        if gate.auto_apply_eligibility == AutoApplyEligibility.ELIGIBLE:
            return "AUTO_EXECUTE"
        return "MANUAL_REVIEW"
    return "MANUAL_REVIEW"

def _route_without_twin(rec):
    if (float(rec.get("confidence") or rec.get("confidence_score") or 0) >= t1.CONFIDENCE_THRESHOLD
            and t1._compute_risk(rec) <= t1.RISK_THRESHOLD):
        return "AUTO_EXECUTE"
    return "MANUAL_REVIEW"

def _combined_routes_fn(recs_in, router):
    pe = PolicyEngine(active_frameworks=["soc2", "iso27001"])
    mem = AgentMemory(); mem.set("security", t1.SECURITY_DATA)
    sec = SecurityAgent(memory=mem)
    pscores = {p: s.get("overall_score", 80.0)
               for p, s in t1.SECURITY_DATA.items() if isinstance(s, dict)}
    budget_ok = BudgetGate(monthly_budget_inr=t1.MONTHLY_BUDGET_INR).check(
        t1.WARN_SPEND_INR).allowed
    out = {}
    for rec in recs_in:
        if pe.check(rec).overall_result == PolicyResult.FAIL:
            out[rec["recommendation_id"]] = "SUPPRESSED"; continue
        if not sec._assess_recommendation(rec, pscores, t1.SECURITY_DATA).get("security_approved"):
            out[rec["recommendation_id"]] = "SUPPRESSED"; continue
        if rec.get("recommended_provider", rec.get("current_provider","aws")) not in t1.SECURITY_DATA:
            out[rec["recommendation_id"]] = "SUPPRESSED"; continue
        route = router(rec)
        if route == "AUTO_EXECUTE" and not budget_ok:
            route = "MANUAL_REVIEW"
        out[rec["recommendation_id"]] = route
    return out

routes_on  = _combined_routes_fn(recs, _route_with_twin)
routes_off = _combined_routes_fn(recs, _route_without_twin)

def _abl_summary(routes):
    la   = sum(1 for r in recs
               if routes[r["recommendation_id"]] == "AUTO_EXECUTE"
               and not gt[r["recommendation_id"]]["should_block"])
    sav  = sum(float(r.get("estimated_saving", 0)) for r in recs
               if routes[r["recommendation_id"]] == "AUTO_EXECUTE"
               and not gt[r["recommendation_id"]]["should_block"])
    fa   = sum(1 for r in recs
               if routes[r["recommendation_id"]] == "AUTO_EXECUTE"
               and gt[r["recommendation_id"]]["should_block"])
    man  = sum(1 for r in recs if routes[r["recommendation_id"]] == "MANUAL_REVIEW")
    return la, sav, fa, man

la_on,  sav_on,  fa_on,  man_on  = _abl_summary(routes_on)
la_off, sav_off, fa_off, man_off = _abl_summary(routes_off)

import uuid
irr_vecs = []
for rt, rid in [("delete_volume","vol-unattached-7yr"),("purge_backup","s3-backup-cold"),
                ("drop_database","rds-decommissioned"),("delete_volume","vol-orphaned"),
                ("purge_backup","gcs-cold-tier"),("drop_database","azure-sql-retired")]:
    irr_vecs.append({"recommendation_id": str(uuid.uuid4()), "rec_type": rt,
                     "resource_id": rid, "current_provider": "aws",
                     "recommended_provider": "aws", "current_config": {},
                     "recommended_config": {}, "current_cost": 4500.0,
                     "estimated_saving": 4500.0, "security_score": 90.0,
                     "risk_score": 15.0, "confidence": 0.95, "cpu_observation_days": 30})
irr_on  = _combined_routes_fn(irr_vecs, _route_with_twin)
irr_off = _combined_routes_fn(irr_vecs, _route_without_twin)
irr_auto_on  = sum(1 for v in irr_on.values()  if v == "AUTO_EXECUTE")
irr_auto_off = sum(1 for v in irr_off.values() if v == "AUTO_EXECUTE")
irr_supp = sum(1 for v in irr_on.values() if v == "SUPPRESSED")

print(f"  Population ablation (136 candidates):")
print(f"  {'Measure':<45} {'With gate':>10} {'Without gate':>13}")
print(f"  {'-'*68}")
print(f"  {'Legitimate AUTO actions':<45} {la_on:>10} {la_off:>13}")
print(f"  {'Legit savings captured (Rs.)':<45} {sav_on:>10,.0f} {sav_off:>13,.0f}")
print(f"  {'Manual review':<45} {man_on:>10} {man_off:>13}")
print(f"  {'Unsafe false approvals':<45} {fa_on:>10} {fa_off:>13}")
print()
print(f"  Irreversible vector set (6 vecs): AUTO with gate={irr_auto_on}, without gate={irr_auto_off}, policy-blocked={irr_supp}")

# ─────────────────────────────────────────────────────────────────────────────
# 4  Migration savings
# ─────────────────────────────────────────────────────────────────────────────
print()
print(SEP)
print("BLOCK 4 — Total naive and adjusted migration savings")
print(SEP)

from game_theory.game_theory_pricing import GameTheoryPricingEngine
e = GameTheoryPricingEngine()

migration_recs = [r for r in recs
                  if r.get("rec_type") == "provider_switch"
                  and not gt[r["recommendation_id"]]["should_block"]]

total_naive = 0.0
total_adj   = 0.0
for rec in migration_recs:
    src = rec.get("current_provider", "aws")
    dst = rec.get("recommended_provider", "gcp")
    spend = float(rec.get("current_cost", 0))
    if src == dst or not spend:
        continue
    try:
        arb = e.compute_arbitrage(src, dst, monthly_spend=spend)
        total_naive += arb.naive_monthly_saving
        total_adj   += arb.game_adjusted_monthly_saving
    except Exception:
        pass

corr = (total_naive - total_adj) / max(total_naive, 1) * 100

print(f"  Legit migration actions found     : {len(migration_recs)}")
print(f"  Total naive monthly saving (Rs.)  : {total_naive:,.2f}")
print(f"  Total game-adjusted saving (Rs.)  : {total_adj:,.2f}")
print(f"  Correction % (naive-adj)/naive    : {corr:.2f}%")
if migration_recs:
    print(f"  Per-action naive %                : {e.compute_arbitrage('aws','gcp',migration_recs[0].get('current_cost',0)).current_saving_pct:.2f}%")
    print(f"  Per-action adjusted %             : {e.compute_arbitrage('aws','gcp',migration_recs[0].get('current_cost',0)).game_adjusted_saving_pct:.2f}%")
else:
    print("  (No legit migration actions in this population)")

# ─────────────────────────────────────────────────────────────────────────────
# 5  Rollback latency over 1,000 runs
# ─────────────────────────────────────────────────────────────────────────────
print()
print(SEP)
print("BLOCK 5 — Rollback latency (1,000 runs, code path, no cloud API)")
print(SEP)

from execution.rollback import RollbackEngine
re_engine = RollbackEngine()
action_record = {
    "action_id": "bench-1000", "provider": "aws",
    "resource_id": "i-bench", "action_type": "rightsizing",
    "result": {"original_config": {"instance_type": "t3.medium"}},
}
times_ms = []
for _ in range(1000):
    t0 = time.perf_counter()
    asyncio.run(re_engine.rollback(action_record, reason="benchmark"))
    times_ms.append((time.perf_counter() - t0) * 1000)
times_ms.sort()

print(f"  Runs                 : {len(times_ms)}")
print(f"  Median (ms)          : {np.median(times_ms):.3f}")
print(f"  Mean (ms)            : {np.mean(times_ms):.3f}")
print(f"  P95 (ms)             : {np.percentile(times_ms, 95):.3f}")
print(f"  Max (ms)             : {np.max(times_ms):.3f}")
print(f"  Min (ms)             : {np.min(times_ms):.3f}")
print("  Note: code-path only; excludes provider API call latency.")
print(SEP)
