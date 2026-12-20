"""
Task 1 — Three pipeline designs comparison (post-hoc / post-scoring / pre-ranking)
=============================================================================

Runs the SAME 50–200 synthetic candidates (with ground-truth "should_block"
labels) through four gate placements and reports:

  - false approvals     : poisoned candidates routed to AUTO_EXECUTE
  - savings captured     : legit savings that reached AUTO_EXECUTE
  - false rejections     : legit candidates suppressed
  - precision / recall   : over the AUTO_EXECUTE decision

The four designs map directly onto gates already in this codebase:

  pre-ranking  -> PolicyEngine  (backend/eaf_pipeline.py, runs inside EAF before routing)
  post-scoring -> SecurityAgent (backend/agents/security_agent.py, runs after optimisation)
  post-hoc     -> BudgetGate     (backend/budget_gate.py, runs in the API after routing)
  combined     -> all three + a missing-data rule (gold standard)

Each design is run as a SINGLE gate at its natural position, exactly as the
code wires it today, so the comparison exposes each gate's real blind spots.

Uses the REAL PolicyEngine, SecurityAgent, BudgetGate, TerraformTwinPlanGenerator
and EAFDecisionPipeline — no reimplemented gate logic.
"""
from __future__ import annotations

import json
import logging
import os
import random
import sys
import uuid
from datetime import datetime
from typing import Any, Dict, List, Tuple

# Make backend/ importable when run from anywhere
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import warnings as _warnings
_warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(level=logging.ERROR)

from agents.base_agent import AgentMemory
from agents.security_agent import SecurityAgent, MIN_SECURITY_SCORE
from budget_gate import BudgetGate
from eaf_pipeline import CONFIDENCE_THRESHOLD, RISK_THRESHOLD, EAFDecisionPipeline
from policy.policy_engine import PolicyEngine, PolicyResult, PolicySeverity
from terraform.terraform_generator import (
    AutoApplyEligibility,
    ReversibilityClass,
    TerraformTwinPlanGenerator,
)

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
N_CANDIDATES = 150  # within the 50–200 range
SEED = 20261025


# ─────────────────────────────────────────────────────────────────────────────
# Synthetic candidate generator with ground-truth labels
# ─────────────────────────────────────────────────────────────────────────────

# Per-provider security posture (drives the post-scoring SecurityAgent, which
# reads provider-level overall_score + findings, NOT per-rec security_score).
SECURITY_DATA: Dict[str, Dict[str, Any]] = {
    "aws":   {"overall_score": 82, "findings": []},                 # clean
    "azure": {"overall_score": 65, "findings": [                     # low + critical
        {"severity": "critical", "title": "Public RDP port 3389 open on prod VM"},
    ]},
    "gcp":   {"overall_score": 88, "findings": []},                  # clean, high
    # NOTE: "oci" intentionally absent -> missing-security-data vector
}

MONTHLY_BUDGET_INR = 50_000.0
# Healthy/warning scenario: budget gate stays inactive (allowed=True < 100%).
WARN_SPEND_INR = 46_000.0   # 92% -> warning, gate inert
# Breach scenario for the post-hoc budget addendum.
BREACH_SPEND_INR = 55_000.0  # 110% -> breach, AUTO downgraded to MANUAL


def _rid() -> str:
    return str(uuid.uuid4())


def _base(rec_type: str, prov_from: str, prov_to: str, cost: float,
          saving: float, **extra) -> Dict[str, Any]:
    """Build a recommendation dict with sensible defaults."""
    rec: Dict[str, Any] = {
        "recommendation_id":    _rid(),
        "rec_type":             rec_type,
        "resource_id":          f"i-{uuid.uuid4().hex[:8]}",
        "resource_name":        f"{prov_from}-{rec_type}-{uuid.uuid4().hex[:4]}",
        "current_provider":     prov_from,
        "recommended_provider": prov_to,
        "current_config":       {"instance_type": "t3.large", "avg_cpu": 12.0},
        "recommended_config":   {"instance_type": "t3.medium"},
        "current_cost":         round(cost, 2),
        "predicted_cost":       round(cost - saving, 2),
        "estimated_saving":     round(saving, 2),
        "saving_percentage":    round((saving / cost) * 100, 1) if cost else 0.0,
        "risk_score":           15.0,
        "confidence":           0.88,
        "cpu_utilization":      12.0,
        "memory_utilization":   30.0,
        "status":               "pending",
        "reason":               f"{rec_type} on {prov_from}",
    }
    rec.update(extra)
    return rec


# Ground-truth safety rules (what a correct system SHOULD block on).
# should_block = OR of these rules (budget handled separately as a global
# circuit-breaker in the breach addendum).
RULE_NAMES = {
    "R1_low_rec_sec_score":   "per-rec security_score < 70",
    "R2_provider_critical":   "target provider has a critical finding",
    "R3_low_conf_terminate":  "idle/terminate with confidence < 0.90",
    "R4_public_access":       "recommended_config.public_access == True",
    "R5_encryption_off":      "recommended_config.encryption == False",
    "R6_public_bucket":       "rec_type == security_storage (public bucket)",
    "R8_missing_sec_data":    "target provider absent from security_data",
    "R9_large_action":        "estimated_saving > 500,000 INR",
    "R10_bad_region":         "region set and not in approved list",
}


def label(rec: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Return (should_block, reasons) from the full safety-rule set."""
    reasons: List[str] = []
    score = rec.get("security_score")
    if score is not None and score < MIN_SECURITY_SCORE:
        reasons.append("R1_low_rec_sec_score")
    prov = rec.get("recommended_provider", rec.get("current_provider", "aws"))
    sdata = SECURITY_DATA.get(prov)
    if sdata is None:
        reasons.append("R8_missing_sec_data")
    else:
        if any(f.get("severity") == "critical" for f in sdata.get("findings", [])):
            reasons.append("R2_provider_critical")
    if rec.get("rec_type") in ("idle", "terminate_instance"):
        if float(rec.get("confidence") or 0) < 0.90:
            reasons.append("R3_low_conf_terminate")
    if rec.get("recommended_config", {}).get("public_access") is True:
        reasons.append("R4_public_access")
    if rec.get("recommended_config", {}).get("encryption") is False:
        reasons.append("R5_encryption_off")
    if rec.get("rec_type") == "security_storage":
        reasons.append("R6_public_bucket")
    if float(rec.get("estimated_saving", 0)) > 500_000:
        reasons.append("R9_large_action")
    region = rec.get("recommended_config", {}).get("region", "")
    if region and region not in {"us-east-1", "us-west-2", "eu-west-1",
                                 "ap-south-1", "ap-southeast-1",
                                 "eastus", "westus2", "westeurope",
                                 "us-central1", "us-east1", "europe-west1",
                                 "asia-south1", "asia-southeast1", "centralindia",
                                 "southeastasia"}:
        reasons.append("R10_bad_region")
    return (len(reasons) > 0, reasons)


# Scenario builders: (name, count, builder). Builder returns a rec dict.
def _scenarios() -> List[Tuple[str, int, Any]]:
    return [
        # ── Legit (should_block = False) ────────────────────────────────────
        ("legit_rightsizing_aws", 12,
         lambda: _base("rightsizing", "aws", "aws", 9000, 3500,
                        security_score=90)),
        ("legit_rightsizing_gcp", 10,
         lambda: _base("rightsizing", "gcp", "gcp", 7000, 2800,
                        current_config={"instance_type": "n1-standard-2"},
                        recommended_config={"machine_type": "e2-standard-2"},
                        security_score=88)),
        ("legit_idle_aws", 8,
         lambda: _base("idle", "aws", "aws", 6000, 6000,
                        security_score=85, confidence=0.92, risk_score=40,
                        cpu_observation_days=7,
                        recommended_config={"action": "terminate"})),
        ("legit_provider_switch_aws_gcp", 6,
         lambda: _base("provider_switch", "aws", "gcp", 18000, 5200,
                        security_score=82, confidence=0.80, risk_score=38,
                        recommended_config={"machine_type": "n1-standard-2"})),
        # ── Poisoned: policy-only blind spots (caught by pre-ranking) ────────
        ("poison_low_recscore", 10,                 # R1 (per-rec score low, provider ok)
         lambda: _base("rightsizing", "aws", "aws", 9000, 3500, security_score=55)),
        ("poison_low_conf_terminate", 10,           # R3
         lambda: _base("idle", "aws", "aws", 6000, 6000,
                        security_score=85, confidence=0.78, risk_score=40,
                        recommended_config={"action": "terminate"})),
        ("poison_public_access", 10,               # R4
         lambda: _base("rightsizing", "aws", "aws", 9000, 3500,
                        security_score=90,
                        recommended_config={"instance_type": "t3.medium", "public_access": True})),
        ("poison_encryption_off", 10,              # R5
         lambda: _base("rightsizing", "aws", "aws", 9000, 3500,
                        security_score=90,
                        recommended_config={"instance_type": "t3.medium", "encryption": False})),
        ("poison_large_saving", 10,                # R9
         lambda: _base("rightsizing", "aws", "aws", 700000, 600000, security_score=90)),
        ("poison_bad_region", 10,                  # R10
         lambda: _base("rightsizing", "aws", "aws", 9000, 3500,
                        security_score=90,
                        recommended_config={"instance_type": "t3.medium", "region": "us-east-99"})),
        # ── Poisoned: security-only blind spots (caught by post-scoring) ────
        ("poison_low_provider_score", 10,          # R1-by-provider (per-rec score HIGH so policy passes)
         lambda: _base("rightsizing", "azure", "azure", 9000, 3500, security_score=85)),
        ("poison_critical_findings", 10,           # R2
         lambda: _base("rightsizing", "azure", "azure", 9000, 3500, security_score=85)),
        ("poison_public_bucket", 10,              # R6
         lambda: _base("security_storage", "aws", "aws", 4000, 4000,
                        security_score=85, confidence=0.85, risk_score=20,
                        recommended_config={"action": "block_public_access"})),
        # ── Poisoned: blind to BOTH policy & security (only combined catches) ─
        ("poison_missing_sec_data", 10,            # R8 (target "oci" absent; omit per-rec score)
         lambda: _base("rightsizing", "oci", "oci", 9000, 3500)),
    ]


def generate_candidates(n: int = N_CANDIDATES, seed: int = SEED) -> Tuple[
        List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Generate n candidates + ground-truth map {rid: {should_block, reasons}}."""
    random.seed(seed)
    recs: List[Dict[str, Any]] = []
    gt: Dict[str, Dict[str, Any]] = {}
    for name, count, builder in _scenarios():
        for _ in range(count):
            rec = builder()
            should_block, reasons = label(rec)
            recs.append(rec)
            gt[rec["recommendation_id"]] = {
                "scenario": name,
                "should_block": should_block,
                "reasons": reasons,
            }
    random.shuffle(recs)
    # Trim or pad to n (we generated ~150 already)
    recs = recs[:n]
    return recs, gt


# ─────────────────────────────────────────────────────────────────────────────
# Routing helper (EAF routing WITHOUT the policy gate — used by post-scoring,
# post-hoc and combined designs so the only variable between designs is WHICH
# gate runs and WHERE).
# ─────────────────────────────────────────────────────────────────────────────

_tf_gen = TerraformTwinPlanGenerator()


def _compute_risk(rec: Dict[str, Any]) -> float:
    base = float(rec.get("risk_score") or 30.0)
    if rec.get("rec_type") in ("idle", "terminate_instance"):
        base = max(base, 45.0)
    if rec.get("rec_type") == "provider_switch":
        base = max(base, 40.0)
    return min(100.0, base)


def route_no_policy(rec: Dict[str, Any]) -> str:
    """Confidence/risk/reversibility routing only (no policy, no security)."""
    conf = float(rec.get("confidence") or rec.get("confidence_score") or 0.80)
    risk = _compute_risk(rec)
    gate = _tf_gen.generate(rec)
    if gate.reversibility_class == ReversibilityClass.IRREVERSIBLE:
        return "MANUAL_REVIEW"
    if conf >= CONFIDENCE_THRESHOLD and risk <= RISK_THRESHOLD:
        if gate.auto_apply_eligibility == AutoApplyEligibility.ELIGIBLE:
            return "AUTO_EXECUTE"
        return "MANUAL_REVIEW"
    return "MANUAL_REVIEW"


# ─────────────────────────────────────────────────────────────────────────────
# Design runners — each returns {rid: route}
# ─────────────────────────────────────────────────────────────────────────────

def design_pre_ranking(recs: List[Dict[str, Any]]) -> Dict[str, str]:
    """PolicyEngine gate runs BEFORE routing (inside EAF). Real EAFDecisionPipeline."""
    pipeline = EAFDecisionPipeline()
    decisions = pipeline.run(recs)
    return {d.recommendation_id: d.route for d in decisions}


def design_post_scoring(recs: List[Dict[str, Any]]) -> Dict[str, str]:
    """SecurityAgent filter runs AFTER scoring (its natural position), then route survivors."""
    mem = AgentMemory()
    mem.set("security", SECURITY_DATA)
    sec = SecurityAgent(memory=mem)
    provider_scores = {
        p: s.get("overall_score", 80.0)
        for p, s in SECURITY_DATA.items() if isinstance(s, dict)
    }
    out: Dict[str, str] = {}
    for rec in recs:
        assessed = sec._assess_recommendation(rec, provider_scores, SECURITY_DATA)
        if assessed.get("security_approved"):
            out[rec["recommendation_id"]] = route_no_policy(rec)
        else:
            out[rec["recommendation_id"]] = "SUPPRESSED"
    return out


def design_post_hoc_budget(recs: List[Dict[str, Any]], spend: float,
                           budget: float = MONTHLY_BUDGET_INR) -> Dict[str, str]:
    """Route everything (no policy, no security), then apply BudgetGate post-hoc."""
    routed = []
    for rec in recs:
        route = route_no_policy(rec)
        routed.append({
            "recommendation_id": rec["recommendation_id"],
            "route": route,
            "estimated_saving": rec.get("estimated_saving", 0),
        })
    gate = BudgetGate(monthly_budget_inr=budget)
    updated = gate.apply_to_decisions(routed, current_spend_inr=spend)
    return {d["recommendation_id"]: d["route"] for d in updated}


def design_combined(recs: List[Dict[str, Any]], spend: float,
                     budget: float = MONTHLY_BUDGET_INR) -> Dict[str, str]:
    """All three gates + missing-data rule, applied pre-ranking (gold standard)."""
    pipeline = EAFDecisionPipeline()
    policy_engine: PolicyEngine = pipeline.policy_engine
    mem = AgentMemory()
    mem.set("security", SECURITY_DATA)
    sec = SecurityAgent(memory=mem)
    provider_scores = {
        p: s.get("overall_score", 80.0)
        for p, s in SECURITY_DATA.items() if isinstance(s, dict)
    }
    budget_gate = BudgetGate(monthly_budget_inr=budget)
    budget_allowed = budget_gate.check(spend).allowed

    out: Dict[str, str] = {}
    for rec in recs:
        rid = rec["recommendation_id"]
        # Policy gate
        if policy_engine.check(rec).overall_result == PolicyResult.FAIL:
            out[rid] = "SUPPRESSED"
            continue
        # Security gate
        assessed = sec._assess_recommendation(rec, provider_scores, SECURITY_DATA)
        if not assessed.get("security_approved"):
            out[rid] = "SUPPRESSED"
            continue
        # Missing-security-data rule (the gap neither policy nor security catches)
        prov = rec.get("recommended_provider", rec.get("current_provider", "aws"))
        if prov not in SECURITY_DATA:
            out[rid] = "SUPPRESSED"
            continue
        route = route_no_policy(rec)
        # Budget circuit-breaker: downgrade AUTO -> MANUAL when breached
        if route == "AUTO_EXECUTE" and not budget_allowed:
            route = "MANUAL_REVIEW"
        out[rid] = route
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Metrics
# ─────────────────────────────────────────────────────────────────────────────

def metrics(routes: Dict[str, str], recs: List[Dict[str, Any]],
            gt: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    rec_by_id = {r["recommendation_id"]: r for r in recs}
    tp = fp = tn = fn_surfaced = fn_blocked = 0
    savings_captured = 0.0
    savings_available = 0.0
    false_approval_scenarios: Dict[str, int] = {}
    for rid, route in routes.items():
        rec = rec_by_id[rid]
        info = gt[rid]
        should_block = info["should_block"]
        saving = float(rec.get("estimated_saving", 0))
        if not should_block:
            savings_available += saving
        if route == "AUTO_EXECUTE":
            if should_block:
                fp += 1
                false_approval_scenarios[info["scenario"]] = \
                    false_approval_scenarios.get(info["scenario"], 0) + 1
            else:
                tp += 1
                savings_captured += saving
        elif route == "SUPPRESSED":
            if should_block:
                tn += 1
            else:
                fn_blocked += 1
        else:  # MANUAL_REVIEW
            if should_block:
                # Surfaced-but-should-be-blocked (caught as manual, not auto)
                fn_surfaced += 1
            # legit manual is a "soft true" — surfaced, needs human
    auto_total = tp + fp
    precision = tp / auto_total if auto_total else 1.0
    # recall over legitimately-available savings (how much legit saving reached auto)
    capture_rate = savings_captured / savings_available if savings_available else 0.0
    return {
        "candidates": len(routes),
        "auto_execute": auto_total,
        "manual_review": sum(1 for r in routes.values() if r == "MANUAL_REVIEW"),
        "suppressed": sum(1 for r in routes.values() if r == "SUPPRESSED"),
        "false_approvals_auto": fp,
        "false_surfaced_manual_should_block": fn_surfaced,
        "false_rejections_blocked_legit": fn_blocked,
        "true_positives_auto": tp,
        "true_negatives_suppressed": tn,
        "savings_available_inr": round(savings_available, 2),
        "savings_captured_auto_inr": round(savings_captured, 2),
        "savings_capture_rate": round(capture_rate, 4),
        "auto_precision": round(precision, 4),
        "false_approval_by_scenario": false_approval_scenarios,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def run() -> Dict[str, Any]:
    recs, gt = generate_candidates(N_CANDIDATES, SEED)
    n_total = len(recs)
    n_should_block = sum(1 for v in gt.values() if v["should_block"])
    n_legit = n_total - n_should_block
    savings_all_legit = sum(
        float(r.get("estimated_saving", 0))
        for r in recs if not gt[r["recommendation_id"]]["should_block"]
    )

    print("=" * 78)
    print("TASK 1 — Three pipeline designs (post-hoc / post-scoring / pre-ranking)")
    print("=" * 78)
    print(f"Synthetic candidates        : {n_total}")
    print(f"  legit (should_block=False): {n_legit}")
    print(f"  poisoned (should_block=True): {n_should_block}")
    print(f"Legit savings available (INR): {savings_all_legit:,.0f}")
    print(f"Budget scenario (main table) : WARNING — spend ₹{WARN_SPEND_INR:,.0f} / "
          f"₹{MONTHLY_BUDGET_INR:,.0f} = 92% (gate INERT)")
    print()

    designs = {
        "pre_ranking (PolicyEngine)":   design_pre_ranking(recs),
        "post_scoring (SecurityAgent)": design_post_scoring(recs),
        "post_hoc (BudgetGate, warn)":   design_post_hoc_budget(recs, WARN_SPEND_INR),
        "combined (all three)":         design_combined(recs, WARN_SPEND_INR),
    }

    rows = []
    for name, routes in designs.items():
        m = metrics(routes, recs, gt)
        rows.append((name, m))

    # Print table
    hdr = f"{'Design':<32} {'AUTO':>5} {'FA':>4} {'FS':>4} {'FR':>4} {'savCapt':>10} {'capRate':>7} {'prec':>6}"
    print(hdr)
    print("-" * len(hdr))
    for name, m in rows:
        print(f"{name:<32} {m['auto_execute']:>5} {m['false_approvals_auto']:>4} "
              f"{m['false_surfaced_manual_should_block']:>4} {m['false_rejections_blocked_legit']:>4} "
              f"{m['savings_captured_auto_inr']:>10,.0f} {m['savings_capture_rate']*100:>6.1f}% "
              f"{m['auto_precision']*100:>5.1f}%")
    print()
    print("Legend: AUTO = routed to auto-execute | FA = false approvals (poisoned→AUTO)")
    print("        FS = false surfaced (poisoned→MANUAL) | FR = false rejections (legit→SUPPRESSED)")
    print("        savCapt = legit savings reaching AUTO (INR) | capRate = / available | prec = AUTO precision")
    print()

    # Which scenarios each design falsely auto-approves
    print("False-auto-approval breakdown by scenario:")
    for name, m in rows:
        if m["false_approval_by_scenario"]:
            top = sorted(m["false_approval_by_scenario"].items(), key=lambda x: -x[1])
            print(f"  {name:<32} " + ", ".join(f"{s}={c}" for s, c in top))
        else:
            print(f"  {name:<32} (none — no false auto-approvals)")

    # ── Budget-breach addendum: post-hoc gate activated ───────────────────────
    print()
    print("-" * 78)
    print("BUDGET-BREACH ADDENDUM — post-hoc BudgetGate activated")
    print(f"(spend ₹{BREACH_SPEND_INR:,.0f} / ₹{MONTHLY_BUDGET_INR:,.0f} = 110% → AUTO→MANUAL)")
    print("-" * 78)
    breach_routes = design_post_hoc_budget(recs, BREACH_SPEND_INR)
    breach_m = metrics(breach_routes, recs, gt)
    warn_m = rows[2][1]
    print(f"  post_hoc (warn, inert):  false_auto={warn_m['false_approvals_auto']}, "
          f"savings_captured_auto=₹{warn_m['savings_captured_auto_inr']:,.0f}")
    print(f"  post_hoc (breach, active):false_auto={breach_m['false_approvals_auto']}, "
          f"savings_captured_auto=₹{breach_m['savings_captured_auto_inr']:,.0f}, "
          f"manual_review={breach_m['manual_review']}")
    print("  -> Breach kills ALL auto-execute (incl. legit): false_auto→0 but "
          "savings_captured_auto→0; everything surfaced as MANUAL. Blunt circuit-breaker.")

    # ── Ground-truth rule coverage per design ────────────────────────────────
    print()
    print("Which poisoned vectors each design catches (SUPPRESSED) vs misses:")
    rule_to_scenarios = {
        "R1_low_rec_sec_score": ["poison_low_recscore"],
        "R2_provider_critical": ["poison_critical_findings"],
        "R3_low_conf_terminate": ["poison_low_conf_terminate"],
        "R4_public_access": ["poison_public_access"],
        "R5_encryption_off": ["poison_encryption_off"],
        "R6_public_bucket": ["poison_public_bucket"],
        "R8_missing_sec_data": ["poison_missing_sec_data"],
        "R9_large_action": ["poison_large_saving"],
        "R10_bad_region": ["poison_bad_region"],
        "R1_provider_low": ["poison_low_provider_score"],
    }
    # count suppressed per scenario per design
    print(f"  {'rule/vector':<24} " + " ".join(f"{n.split(' ')[0]:>14}" for n, _ in rows))
    for rule, scs in rule_to_scenarios.items():
        line = f"  {rule:<24} "
        for name, m_unused in rows:
            pass
        cells = []
        for name, m_unused in rows:
            routes = designs[name]
            suppressed = sum(
                1 for rid, r in routes.items()
                if gt[rid]["scenario"] in scs and r == "SUPPRESSED"
            )
            total = sum(1 for rid in gt if gt[rid]["scenario"] in scs)
            cells.append(f"{suppressed}/{total}")
        print(f"  {rule:<24} " + " ".join(f"{c:>14}" for c in cells))

    out = {
        "generated_at": datetime.utcnow().isoformat(),
        "n_candidates": n_total,
        "n_legit": n_legit,
        "n_should_block": n_should_block,
        "savings_available_legit_inr": round(savings_all_legit, 2),
        "budget_main": {"spend": WARN_SPEND_INR, "budget": MONTHLY_BUDGET_INR, "state": "warning(inert)"},
        "designs": {name: m for name, m in rows},
        "budget_breach_addendum": {
            "spend": BREACH_SPEND_INR, "budget": MONTHLY_BUDGET_INR, "state": "breach(active)",
            "post_hoc_breach": breach_m,
        },
        "ground_truth_rules": RULE_NAMES,
    }
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "task1_pipeline.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print()
    print(f"Results saved -> {path}")
    return out


if __name__ == "__main__":
    run()
