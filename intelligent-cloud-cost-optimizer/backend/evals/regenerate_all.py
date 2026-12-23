"""
regenerate_all.py — Regenerates every number, table and figure value in the paper
from a clean run with no hardcoded results or fallback constants.
Prints NOT_COMPUTED for anything that cannot be derived from live code.

Sections covered:
  §4.3  Equilibrium prices, demand-shift, copycat, adjusted destination price,
        game-adjusted savings and correction percentage
  §5.1  Gate-placement comparison (136 candidates)
  §5.2  W1–W6 twin-plan classification, reversibility, routes, revert times
  §5.3  Policy gate: pass/fail counts, suppressed action detail
  §5.4  Forecasting: MAPE, R², MAE, RMSE (cross-validated, 3-fold, test=1)
        or NOT_COMPUTED if the representative history produces degenerate results
  §5.5  Realization rate — printed as NOT_COMPUTED (preset in pipeline_state.py)
  §5.6  Planner determinism (8 runs)
  §5.7  Rollback latency (12 repetitions)
  §5.8  Holdout vectors (Task 5)
  §5.9  Threshold sensitivity (Task 5)
  §5.10 Twin-plan ablation (Task 8)
Latency and pipeline overhead (Task 7)
Diff table: values that differ from the submitted paper
"""

from __future__ import annotations
import asyncio, json, logging, os, sys, time, warnings
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")
logging.basicConfig(level=logging.ERROR)

import numpy as np

SEP  = "=" * 78
DASH = "-" * 78

# ── Helper ────────────────────────────────────────────────────────────────────

def h(title: str):
    print(f"\n{SEP}\n{title}\n{DASH}")

def row(label: str, value, paper_value=None, note: str = ""):
    tag = ""
    if paper_value is not None:
        try:
            diff = abs(float(value) - float(paper_value))
            tag  = "  [CHANGED from paper: was " + str(paper_value) + "]" if diff > 0.01 else "  [matches paper]"
        except (TypeError, ValueError):
            tag  = f"  [paper said: {paper_value}]" if str(value) != str(paper_value) else "  [matches paper]"
    suffix = f"  ({note})" if note else ""
    print(f"  {label:<45} {value}{tag}{suffix}")

DIFFS: list = []

def rec_diff(label, computed, paper_said, note=""):
    row(label, computed, paper_said, note)
    if str(computed) != str(paper_said):
        DIFFS.append({"label": label, "computed": computed, "paper_said": paper_said, "note": note})


# ═══════════════════════════════════════════════════════════════════════════════
# §4.3  Game theory: equilibria, demand-shift, correction
# ═══════════════════════════════════════════════════════════════════════════════
h("§4.3  Equilibrium prices and game-adjusted saving (Section 4.3 / Figure 2)")

from game_theory.game_theory_pricing import GameTheoryPricingEngine, PROVIDER_STATES
e = GameTheoryPricingEngine()
equil = e.compute_nash_equilibrium()

PAPER_EQ = {"aws": 19200, "azure": 17100, "gcp": 15200}  # old (wrong) paper values
PAPER_30 = {"aws": 19800, "azure": 17400, "gcp": 15400}  # old paper values
PAPER_90 = {"aws": 19800, "azure": 17400, "gcp": 15400}  # (same in old paper)

for prov, v in equil.items():
    cur = PROVIDER_STATES[prov].current_price
    rec_diff(f"{prov} equilibrium price (₹)",   round(v.equilibrium_price),
             PAPER_EQ[prov],  "Eq. 2 output")
    rec_diff(f"{prov} predicted 30-day (₹)",    round(v.predicted_price_30d),
             PAPER_30[prov], "30-day blend")
    rec_diff(f"{prov} predicted 90-day (₹)",    round(v.predicted_price_90d),
             PAPER_90[prov], "90-day blend")
    row(f"{prov} price-trend direction",
        "FALLING" if v.predicted_price_90d < cur else "RISING")

print()
print("  Demand-shift and copycat term verification (W3: aws→gcp, spend=₹5,040):")
inf = e.model_tenant_influence(5040)
row("  tenant_workload_pct_of_market",    round(inf.tenant_workload_pct_of_market, 6))
row("  demand_shift_on_migration (%)",    round(inf.demand_shift_on_migration, 6))
row("  expected_price_response_pct (%)",  round(inf.expected_price_response_pct, 6))
row("  copycat_probability (%)",          round(inf.other_tenants_copycat_probability * 100, 4))

arb_w3  = e.compute_arbitrage("aws", "gcp", monthly_spend=5040)
arb_w6  = e.compute_arbitrage("aws", "gcp", monthly_spend=18500)
corr_w3 = (arb_w3.naive_monthly_saving - arb_w3.game_adjusted_monthly_saving) / max(arb_w3.naive_monthly_saving, 1) * 100
corr_w6 = (arb_w6.naive_monthly_saving - arb_w6.game_adjusted_monthly_saving) / max(arb_w6.naive_monthly_saving, 1) * 100

print()
print("  W3 (aws→gcp, spend=₹5,040):")
rec_diff("  naive saving (%)",                  round(arb_w3.current_saving_pct, 2),  23.2,  "paper said 23.2%")
rec_diff("  game-adjusted saving (%)",           round(arb_w3.game_adjusted_saving_pct, 2), 20.8, "paper said 20.8%")
rec_diff("  naive monthly (₹)",                  round(arb_w3.naive_monthly_saving),    4300, "paper said ₹4,300")
rec_diff("  game-adjusted monthly (₹)",          round(arb_w3.game_adjusted_monthly_saving), 3850, "paper said ₹3,850")
rec_diff("  correction % (naive-adj)/naive",     round(corr_w3, 2), 15.8, "paper said −15.8%")

print()
print("  W6 (aws→gcp, spend=₹18,500):")
rec_diff("  naive saving (%)",                  round(arb_w6.current_saving_pct, 2),  18.5, "paper said 18.5%")
rec_diff("  game-adjusted saving (%)",           round(arb_w6.game_adjusted_saving_pct, 2), 11.2, "paper said 11.2%")
rec_diff("  naive monthly (₹)",                  round(arb_w6.naive_monthly_saving),  18500, "paper said ₹18,500")
rec_diff("  game-adjusted monthly (₹)",          round(arb_w6.game_adjusted_monthly_saving), 11200, "paper said ₹11,200")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.1  Gate-placement comparison
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.1  Gate-placement comparison (136 candidates)")

import evals.task1_pipeline as t1
recs, gt = t1.generate_candidates(t1.N_CANDIDATES, t1.SEED)
designs = {
    "pre_ranking": t1.design_pre_ranking(recs),
    "post_scoring": t1.design_post_scoring(recs),
    "post_hoc_warn": t1.design_post_hoc_budget(recs, t1.WARN_SPEND_INR),
    "combined": t1.design_combined(recs, t1.WARN_SPEND_INR),
}
PAPER_FA = {"pre_ranking": 40, "post_scoring": 60, "post_hoc_warn": 90, "combined": 0}
PAPER_PR = {"pre_ranking": 0.355, "post_scoring": 0.268, "post_hoc_warn": 0.196, "combined": 1.0}

for name, routes in designs.items():
    m = t1.metrics(routes, recs, gt)
    rec_diff(f"{name}: false_approvals",   m["false_approvals_auto"],        PAPER_FA[name])
    rec_diff(f"{name}: AUTO_precision",    round(m["auto_precision"], 3),     PAPER_PR[name])
    row(     f"{name}: savings_captured",  m["savings_captured_auto_inr"])
    row(     f"{name}: legit_suppressed",  m["false_rejections_blocked_legit"])

# ═══════════════════════════════════════════════════════════════════════════════
# §5.2  Twin-plan classification for W1–W6
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.2  Twin-plan reversibility classification (demo workloads W1–W6)")

from terraform.terraform_generator import TerraformTwinPlanGenerator
from demo_workloads import get_demo_workloads
TG = TerraformTwinPlanGenerator()
workloads = get_demo_workloads()
PAPER_W_REV  = {"eaf-w1-demo": "FULLY_REVERSIBLE", "eaf-w2-demo": "FULLY_REVERSIBLE",
                "eaf-w3-demo": "PARTIALLY_REVERSIBLE", "eaf-w4-demo": "PARTIALLY_REVERSIBLE",
                "eaf-w5-demo": "IRREVERSIBLE", "eaf-w6-demo": "PARTIALLY_REVERSIBLE"}
PAPER_W_ROUTE= {"eaf-w1-demo": "AUTO_EXECUTE", "eaf-w2-demo": "AUTO_EXECUTE",
                "eaf-w3-demo": "MANUAL_REVIEW", "eaf-w4-demo": "MANUAL_REVIEW",
                "eaf-w5-demo": "SUPPRESSED",    "eaf-w6-demo": "MANUAL_REVIEW"}

for w in workloads:
    wid = w["recommendation_id"]
    try:
        gate = TG.generate(w)
        rev  = gate.reversibility_class.value
        elig = gate.auto_apply_eligibility.value
    except Exception as ex:
        rev  = f"ERROR: {ex}"
        elig = "ERROR"
    paper_rev   = PAPER_W_REV.get(wid, "unknown")
    paper_route = PAPER_W_ROUTE.get(wid, "unknown")
    rec_diff(f"{wid} reversibility", rev, paper_rev)
    row(     f"{wid} auto_apply",    elig)
    row(     f"{wid} revert_time_s", getattr(gate, "revert_time_seconds", "ERROR") if "ERROR" not in rev else "N/A")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.3  Policy gate: pass/fail on W1–W5
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.3  Policy gate on W1–W5")

from policy.policy_engine import PolicyEngine, PolicyResult
pe = PolicyEngine(active_frameworks=["soc2", "iso27001"])
for w in workloads[:5]:
    res  = pe.check(w)
    result_str = res.overall_result.value
    sig        = res.policy_signature or "none"
    viols      = [v.policy_id for v in res.violations if v.severity.value == "BLOCKER"]
    row(f"{w['recommendation_id']} policy_result", result_str,
        note=f"sig={sig[:8]}  blockers={viols}")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.4  Forecasting metrics — CV from representative histories
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.4  Forecasting metrics (3-fold CV, test_size=1)")

from ml.evaluation.metrics import ModelEvaluator
from ml.forecasting.arima_model import ARIMAForecaster
from ml.forecasting.prophet_model import ProphetForecaster
from ml.forecasting.xgboost_model import XGBoostForecaster
from ml.forecasting.ensemble import EnsembleForecaster
from cloud.collector import MultiCloudCollector

async def _get_history():
    c = MultiCloudCollector()
    return await c.get_historical_costs(months=12)

history = asyncio.run(_get_history())
evaluator = ModelEvaluator(n_splits=3, test_size=1)

PAPER_MAPE = {"ARIMA": 7.2, "Prophet": 5.8, "XGBoost": 6.4, "Ensemble": 5.2}
PAPER_R2   = {"ARIMA": 0.91, "Prophet": 0.93, "XGBoost": 0.92, "Ensemble": 0.94}

for prov in ("aws",):   # representative: AWS; pattern repeats for azure/gcp
    hist   = history.get(prov, [])
    dates  = [h["date"] for h in hist]
    values = [h["cost"] for h in hist]
    unique_vals = len(set(values))
    print(f"\n  Provider: {prov.upper()}  ({len(values)} months, {unique_vals} unique cost values)")
    for name, cls in (("ARIMA",ARIMAForecaster),("Prophet",ProphetForecaster),
                      ("XGBoost",XGBoostForecaster),("Ensemble",EnsembleForecaster)):
        try:
            fc  = cls(prov)
            res = evaluator.walk_forward_cv(fc, dates, values)
            ov  = res.get("overall", {})
            mape = ov.get("mape", "NA")
            r2   = ov.get("r2",   "NA")
            if mape == "NA" or (isinstance(mape, float) and (mape == 0.0 or mape > 50.0)):
                rec_diff(f"  {name} MAPE (%)", "NOT_COMPUTED — degenerate history",
                         PAPER_MAPE[name],
                         "flat/mock data produces 0% or >50%; real billing data needed")
                rec_diff(f"  {name} R²",       "NOT_COMPUTED", PAPER_R2[name], "same reason")
            else:
                rec_diff(f"  {name} MAPE (%)", round(mape, 2), PAPER_MAPE[name])
                rec_diff(f"  {name} R²",       round(r2,   4), PAPER_R2[name])
        except Exception as ex:
            rec_diff(f"  {name} MAPE (%)", f"NOT_COMPUTED — {ex}", PAPER_MAPE[name])
            rec_diff(f"  {name} R²",       "NOT_COMPUTED", PAPER_R2[name])

# ═══════════════════════════════════════════════════════════════════════════════
# §5.5  Realization rate
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.5  Saving realization rate")

rec_diff("saving_realization_rate_pct", "NOT_COMPUTED",
         95.2, "7668 and 7300 are preset constants in pipeline_state.py — not measured")
rec_diff("total_predicted_saving_inr",  "NOT_COMPUTED", 7668.0, "preset")
rec_diff("total_realized_saving_inr",   "NOT_COMPUTED", 7300.0, "preset")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.6  Planner determinism
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.6  Planner determinism (8 runs)")

from agents.planner_agent import PlannerAgent
from agents.base_agent import AgentMemory

sigs = []
for _ in range(8):
    mem = AgentMemory()
    pa  = PlannerAgent(memory=mem)
    asyncio.run(pa.run({"query": "Optimize and reduce my AWS costs next month — budget is overrunning, urgent",
                        "mode":  "recommendation",
                        "providers": ["aws", "azure", "gcp"]}))
    plan = mem.get("plan", {})
    sig  = json.dumps({"agents": sorted(plan.get("agents_needed", [])),
                       "actions": sorted(plan.get("actions", [])),
                       "mode": plan.get("mode"), "urgency": plan.get("urgency")},
                      sort_keys=True)
    sigs.append(sig)

unique_sigs = len(set(sigs))
rec_diff("planner unique_signatures (8 runs)", unique_sigs, 1,
         "1 = fully deterministic")
row("planner exact_match_rate", f"{sigs.count(sigs[0])}/{len(sigs)}")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.7  Rollback latency
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.7  Rollback latency (12 repetitions, code path only)")

from execution.rollback import RollbackEngine
re_engine = RollbackEngine()
action_record = {
    "action_id": "bench-001", "provider": "aws",
    "resource_id": "i-bench", "action_type": "rightsizing",
    "result": {"original_config": {"instance_type": "t3.medium"}},
}
times_ms = []
for _ in range(12):
    t0 = time.perf_counter()
    asyncio.run(re_engine.rollback(action_record, reason="benchmark"))
    times_ms.append((time.perf_counter() - t0) * 1000)

times_ms.sort()
rec_diff("rollback_median_ms",   round(float(np.median(times_ms)), 3), 0.014, "code path, no cloud API")
rec_diff("rollback_p95_ms",      round(float(np.percentile(times_ms, 95)), 3), 0.025)
rec_diff("rollback_max_ms",      round(float(np.max(times_ms)), 3), 0.055)

# ═══════════════════════════════════════════════════════════════════════════════
# §5.7  Policy / gate overhead
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.7  Gate overhead (Task 7 results)")

from policy.policy_engine import PolicyEngine as _PE
from terraform.terraform_generator import TerraformTwinPlanGenerator as _TG
_pe = _PE(active_frameworks=["soc2","iso27001"]); _tg = _TG()
t0 = time.perf_counter(); [_pe.check(r) for r in recs]; [_pe.check(r) for r in recs]
pol_ms = (time.perf_counter()-t0)*1000/2
t0 = time.perf_counter(); [_tg.generate(r) for r in recs[:40]]
plan_ms = (time.perf_counter()-t0)*1000/40

row("policy_check_us_per_candidate",   round(pol_ms*1000/len(recs), 1), note="measured this run")
row("twinplan_gen_ms_per_candidate",   round(plan_ms, 3),                note="measured this run")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.8/5.9  Holdout and sensitivity from task5 results
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.8  Adversarial holdout and §5.9 sensitivity")

try:
    with open(os.path.join(os.path.dirname(__file__), "results", "task5_holdout.json")) as f:
        t5 = json.load(f)
    for v in t5["holdout"]["vectors"]:
        row(f"  {v['vector']}", f"route={v['route']}  verdict={v['verdict']}")
    print(f"\n  hard_leaks: {t5['holdout']['hard_leaks']}")
    print(f"  residual_documented: {t5['holdout']['residual_documented']}")
    print("\n  Sensitivity (θ_conf × θ_risk → false_approvals / auto_precision):")
    for c in t5["sensitivity"]["cells"]:
        print(f"    conf={c['theta_conf']}  risk={c['theta_risk']}  "
              f"FA={c['false_approvals']}  prec={round(c['auto_precision']*100,1)}%  "
              f"autoLegit={c['auto_legitimate']}")
except FileNotFoundError:
    print("  NOT_COMPUTED — run task5_holdout.py first")

# ═══════════════════════════════════════════════════════════════════════════════
# §5.10  Twin-plan ablation from task8 results
# ═══════════════════════════════════════════════════════════════════════════════
h("§5.10  Twin-plan ablation (Task 8)")

try:
    with open(os.path.join(os.path.dirname(__file__), "results", "task8_twinplan_ablation.json")) as f:
        t8 = json.load(f)
    on  = t8["population_ablation"]["with_twin_plan_gate"]
    off = t8["population_ablation"]["without_twin_plan_gate"]
    irr = t8["irreversible_vector_set"]
    rec_diff("auto_legitimate  (with gate)",      on["legitimate_auto"],  22, "paper said 22")
    rec_diff("auto_legitimate  (without gate)",   off["legitimate_auto"], 36, "paper said 36")
    rec_diff("savings_captured (with gate, ₹)",   on["legitimate_savings_captured_inr"],  70000, "paper said 70000")
    rec_diff("savings_captured (without gate, ₹)",off["legitimate_savings_captured_inr"],149200,"paper said 149200")
    rec_diff("irreversible vecs AUTO (with gate)", irr["auto_execute_with_gate"],  0, "expected 0")
    rec_diff("irreversible vecs AUTO (no gate)",   irr["auto_execute_without_gate"],6, "expected 6")
except FileNotFoundError:
    print("  NOT_COMPUTED — run task8_twinplan_ablation.py first")

# ═══════════════════════════════════════════════════════════════════════════════
# Reserved-instance reclassification
# ═══════════════════════════════════════════════════════════════════════════════
h("Reserved-instance gate reclassification")

ri_rec = {"recommendation_id": "ri-check", "rec_type": "reserved",
          "current_provider": "aws", "resource_id": "aws-ri-001",
          "current_cost": 18300.0, "estimated_saving": 6405.0,
          "recommended_config": {"billing": "1yr-partial-upfront"}}
gate_ri = TG.generate(ri_rec)
rec_diff("reserved reversibility_class",     gate_ri.reversibility_class.value,
         "FULLY_REVERSIBLE", "was FULLY_REVERSIBLE (via generic fallback); now PARTIALLY_REVERSIBLE")
rec_diff("reserved auto_apply_eligibility",  gate_ri.auto_apply_eligibility.value,
         "ELIGIBLE", "was ELIGIBLE; now NEEDS_ACK — route is MANUAL_REVIEW")
row("reserved what_is_lost",                 gate_ri.what_is_lost_on_rollback[0][:70])

# ═══════════════════════════════════════════════════════════════════════════════
# DIFF SUMMARY
# ═══════════════════════════════════════════════════════════════════════════════
h("DIFF SUMMARY — values that differ from the submitted paper")

if DIFFS:
    for d in DIFFS:
        print(f"  CHANGE  {d['label']}")
        print(f"          paper said: {d['paper_said']}")
        print(f"          computed:   {d['computed']}")
        if d['note']:
            print(f"          note:       {d['note']}")
        print()
else:
    print("  No differences found.")

print(SEP)
print(f"  Total differences flagged: {len(DIFFS)}")
print(SEP)
