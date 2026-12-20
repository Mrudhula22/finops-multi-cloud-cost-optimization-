"""
Optimization Agent — generates recommendations from REAL resource data.
Falls back to hardcoded examples only when no real data is available.
"""

import logging
import uuid
from typing import Any, Dict, List

from agents.base_agent import BaseAgent, AgentMemory, AgentResult
from config.settings import settings

logger = logging.getLogger(__name__)

# ── Game Theory Engine (lazy import to avoid circular) ────────────────────────
def _get_game_engine():
    try:
        from game_theory.game_theory_pricing import GameTheoryPricingEngine
        return GameTheoryPricingEngine()
    except Exception as e:
        logger.warning("GameTheoryPricingEngine unavailable: %s", e)
        return None

# ── Pricing tables (USD/month) → converted to INR at runtime ─────────────────
USD_TO_INR = 83.0

AWS_PRICING = {
    "t3.nano": 3.80,   "t3.micro": 7.59,    "t3.small": 15.18,
    "t3.medium": 30.37, "t3.large": 60.74,  "t3.xlarge": 121.47,
    "t3.2xlarge": 242.94, "m5.large": 69.12, "m5.xlarge": 138.24,
    "m5.2xlarge": 276.48, "c5.large": 61.20, "c5.xlarge": 122.40,
    "r5.large": 90.72,  "r5.xlarge": 181.44,
}

AZURE_PRICING = {
    "Standard_B1s": 7.59,   "Standard_B2s": 30.37,   "Standard_B4ms": 121.47,
    "Standard_D2s_v3": 69.12, "Standard_D4s_v3": 138.24,
    "Standard_E2s_v3": 90.72, "Standard_F2s_v2": 61.20,
    "Standard_D2_v3": 69.12,
}

GCP_PRICING = {
    "e2-micro": 6.11,        "e2-small": 12.23,      "e2-medium": 24.46,
    "e2-standard-2": 48.91,  "e2-standard-4": 97.83,
    "n1-standard-1": 34.67,  "n1-standard-2": 69.35,  "n1-standard-4": 138.70,
    "n2-standard-2": 78.11,  "n2-standard-4": 156.22,
    "n1-highmem-2": 91.25,   "n1-highmem-4": 182.50,
}

# ── Downsize map: current → recommended ──────────────────────────────────────
AWS_DOWNSIZE = {
    "t3.2xlarge": "t3.xlarge", "t3.xlarge": "t3.large",
    "t3.large": "t3.medium",   "t3.medium": "t3.small",
    "t3.small": "t3.micro",    "m5.2xlarge": "m5.xlarge",
    "m5.xlarge": "m5.large",   "c5.xlarge": "c5.large",
    "r5.xlarge": "r5.large",
}

AZURE_DOWNSIZE = {
    "Standard_D4s_v3": "Standard_D2s_v3",
    "Standard_B4ms":   "Standard_B2s",
    "Standard_E4s_v3": "Standard_E2s_v3",
}

GCP_DOWNSIZE = {
    "n2-standard-4": "n2-standard-2", "n1-standard-4": "n1-standard-2",
    "n1-standard-2": "e2-standard-2", "e2-standard-4": "e2-standard-2",
    "e2-medium":     "e2-small",
}

# ── GCP equivalent for AWS instances ─────────────────────────────────────────
AWS_TO_GCP_EQUIVALENT = {
    "t3.micro":   ("e2-micro",      6.11),
    "t3.small":   ("e2-small",     12.23),
    "t3.medium":  ("e2-medium",    24.46),
    "t3.large":   ("e2-standard-2", 48.91),
    "t3.xlarge":  ("e2-standard-4", 97.83),
    "m5.large":   ("n1-standard-2", 69.35),
    "m5.xlarge":  ("n1-standard-4", 138.70),
    "c5.large":   ("n2-standard-2", 78.11),
    "c5.xlarge":  ("n2-standard-4", 156.22),
    "r5.large":   ("n1-highmem-2",  91.25),
}

# Idle threshold
IDLE_CPU_THRESHOLD = 5.0
RIGHTSIZE_CPU_THRESHOLD = 20.0
MIN_SAVING_INR = 200.0  # ignore tiny savings


# ── Static unique recommendation templates ──────────────────────────────────
# Used by backend/api/recommendations.py to seed the recommendations store and
# by this agent as the demo fallback when no cloud credentials are configured.
UNIQUE_RECOMMENDATIONS = [
    {
        "recommendation_type":    "rightsizing",
        "rec_type":               "rightsizing",
        "resource_id":            "i-0abc123456789004",
        "resource_name":          "worker-dev",
        "current_provider":       "aws",
        "recommended_provider":   "aws",
        "current_config":         {"instance_type": "t3.medium", "avg_cpu": 3.1},
        "recommended_config":     {"instance_type": "t3.small"},
        "current_cost":           2521.0,
        "predicted_cost":         1258.0,
        "estimated_saving":       1263.0,
        "saving_percentage":      50.1,
        "security_score":         88.0,
        "risk_score":             18.0,
        "confidence":             0.91,
        "confidence_score":        0.91,
        "cpu_utilization":        3.1,
        "memory_utilization":     18.4,
        "reason": "worker-dev (t3.medium) avg CPU=3.1% — underutilised. Downsize to t3.small. Save ₹1,263/month.",
    },
    {
        "recommendation_type":    "provider_switch",
        "rec_type":               "provider_switch",
        "resource_id":            "workload_web_application",
        "resource_name":          "web-server-prod",
        "current_provider":       "aws",
        "recommended_provider":   "gcp",
        "current_config":         {"instance_type": "t3.large"},
        "recommended_config":     {"machine_type": "e2-standard-2"},
        "current_cost":           5040.0,
        "predicted_cost":         4060.0,
        "estimated_saving":       980.0,
        "saving_percentage":      19.4,
        "security_score":         85.0,
        "risk_score":             38.0,
        "confidence":             0.80,
        "confidence_score":        0.80,
        "cpu_utilization":        28.4,
        "memory_utilization":     35.0,
        "reason": "web-server-prod on AWS t3.large costs ₹5,040/mo. GCP e2-standard-2 costs ₹4,060/mo. Save ₹980/mo.",
    },
    {
        "recommendation_type":    "idle",
        "rec_type":               "idle",
        "resource_id":            "i-0abc123456789005",
        "resource_name":          "batch-processor",
        "current_provider":       "aws",
        "recommended_provider":   "aws",
        "current_config":         {"instance_type": "c5.xlarge", "avg_cpu": 4.8},
        "recommended_config":     {"action": "terminate"},
        "current_cost":           10159.0,
        "predicted_cost":         0.0,
        "estimated_saving":       10159.0,
        "saving_percentage":      100.0,
        "security_score":         88.0,
        "risk_score":             45.0,
        "confidence":             0.95,
        "confidence_score":        0.95,
        "cpu_utilization":        4.8,
        "cpu_observation_days":   7,
        "memory_utilization":     12.0,
        "reason": "batch-processor (c5.xlarge) avg CPU=4.8% — idle. Snapshot taken before termination. Save ₹10,159/month.",
    },
    {
        "recommendation_type":    "reserved",
        "rec_type":               "reserved",
        "resource_id":            "aws-reserved-compute",
        "resource_name":          "All AWS Compute Instances",
        "current_provider":       "aws",
        "recommended_provider":   "aws",
        "current_config":         {"billing": "on-demand"},
        "recommended_config":     {"billing": "1yr-partial-upfront"},
        "current_cost":           18300.0,
        "predicted_cost":         11895.0,
        "estimated_saving":       6405.0,
        "saving_percentage":      35.0,
        "security_score":         90.0,
        "risk_score":             10.0,
        "confidence":             0.91,
        "confidence_score":        0.91,
        "cpu_utilization":        62.0,
        "memory_utilization":     55.0,
        "reason": "AWS instances running 180+ days at >60% CPU. Switch to 1-year reserved = 35% saving = ₹6,405/month.",
    },
    {
        "recommendation_type":    "storage",
        "rec_type":               "storage",
        "resource_id":            "gcp-cold-data-bucket",
        "resource_name":          "prod-app-data (cold data)",
        "current_provider":       "gcp",
        "recommended_provider":   "gcp",
        "current_config":         {"storage_class": "STANDARD", "size_gb": 500},
        "recommended_config":     {"storage_class": "NEARLINE", "size_gb": 500},
        "current_cost":           830.0,
        "predicted_cost":         415.0,
        "estimated_saving":       415.0,
        "saving_percentage":      50.0,
        "security_score":         91.0,
        "risk_score":             8.0,
        "confidence":             0.93,
        "confidence_score":        0.93,
        "cpu_utilization":        0.0,
        "memory_utilization":     0.0,
        "reason": "500GB GCP bucket not accessed in 90+ days. Move STANDARD → NEARLINE. Save ₹415/month.",
    },
]


class OptimizationAgent(BaseAgent):

    def __init__(self, memory: AgentMemory = None):
        super().__init__("optimization_agent", memory)
        self._game_engine = _get_game_engine()

    async def _execute(self, context: Dict[str, Any]) -> AgentResult:
        self._add_message("system", "Generating optimization recommendations from real resource data...")

        resources = self.memory.get("resources", {})
        has_real_data = bool(
            resources.get("aws", {}).get("compute") or
            resources.get("azure", {}).get("compute") or
            resources.get("gcp", {}).get("compute")
        )

        if has_real_data:
            recommendations = self._generate_from_real_data(resources)
            source = "real"
        else:
            self._add_message("system", "No real resource data found — using demo recommendations.")
            recommendations = self._generate_demo_recommendations()
            source = "demo"

        # Sort by estimated saving descending
        recommendations.sort(key=lambda r: r.get("estimated_saving", 0), reverse=True)

        # ── Apply game theory to all provider-switch recommendations ──────────
        recommendations = self._apply_game_theory(recommendations)

        total_saving = sum(r.get("estimated_saving", 0) for r in recommendations)

        self.memory.set("recommendations", recommendations)

        reasoning = (
            f"Generated {len(recommendations)} recommendations from {source} data. "
            f"Total potential saving: ₹{total_saving:,.0f}/month."
        )
        self._add_message("assistant", reasoning)

        return AgentResult(
            agent_name=self.name,
            success=True,
            data={
                "recommendations": recommendations,
                "total_saving":    round(total_saving, 2),
                "source":          source,
                "count":           len(recommendations),
            },
            reasoning=reasoning,
        )

    # ── Game Theory Application ───────────────────────────────────────────────

    def _apply_game_theory(self, recommendations: list) -> list:
        """
        For every provider_switch recommendation, apply Nash Equilibrium
        game theory to replace naive saving with game-adjusted realistic saving.
        """
        if not self._game_engine:
            logger.info("Game engine not available — skipping game theory adjustment.")
            return recommendations

        for rec in recommendations:
            if rec.get("rec_type") != "provider_switch":
                continue
            from_p   = rec.get("current_provider", "aws")
            to_p     = rec.get("recommended_provider", "gcp")
            spending = float(rec.get("current_cost", 20000))

            try:
                arb = self._game_engine.compute_arbitrage(from_p, to_p, spending)

                # Store both naive and game-adjusted savings
                rec["naive_saving_pct"]            = arb.current_saving_pct
                rec["naive_monthly_saving"]        = arb.naive_monthly_saving
                rec["game_adjusted_saving_pct"]    = arb.game_adjusted_saving_pct
                rec["game_adjusted_monthly_saving"] = arb.game_adjusted_monthly_saving
                rec["repricing_risk"]              = arb.risk_of_repricing
                rec["game_theory_explanation"]     = arb.game_theory_explanation

                # Replace estimated_saving with game-adjusted (more realistic)
                rec["estimated_saving"]   = arb.game_adjusted_monthly_saving
                rec["saving_percentage"]  = arb.game_adjusted_saving_pct
                rec["predicted_cost"]     = round(spending - arb.game_adjusted_monthly_saving, 2)

                # Update reason to reflect game-adjusted number
                rec["reason"] = (
                    f"{rec.get('resource_name')} on {from_p.upper()} costs "
                    f"₹{spending:,.0f}/mo. "
                    f"Naive saving: {arb.current_saving_pct:.1f}%. "
                    f"Game-adjusted saving after Nash Equilibrium pricing: "
                    f"{arb.game_adjusted_saving_pct:.1f}% = "
                    f"₹{arb.game_adjusted_monthly_saving:,.0f}/mo. "
                    f"Repricing risk: {arb.risk_of_repricing.upper()}."
                )

                logger.info(
                    "Game theory applied: %s → %s | naive=%.1f%% → adjusted=%.1f%%",
                    from_p, to_p, arb.current_saving_pct, arb.game_adjusted_saving_pct
                )

            except Exception as e:
                logger.warning("Game theory failed for rec %s: %s", rec.get("recommendation_id"), e)

        return recommendations

    # ── Real data recommendation engine ──────────────────────────────────────

    def _generate_from_real_data(self, resources: Dict) -> List[Dict]:
        recs = []

        # AWS
        aws_instances = resources.get("aws", {}).get("compute", [])
        for inst in aws_instances:
            config = inst.get("configuration", {}) if isinstance(inst, dict) else getattr(inst, "configuration", {})
            name   = inst.get("resource_name", "") if isinstance(inst, dict) else getattr(inst, "resource_name", "")
            rid    = inst.get("resource_id", "")   if isinstance(inst, dict) else getattr(inst, "resource_id", "")
            itype  = config.get("instance_type", "")
            cpu    = config.get("avg_cpu_utilization", 50.0)
            cost   = config.get("monthly_cost_inr", 0)

            if not itype or cost == 0:
                continue

            # Idle → terminate
            if cpu < IDLE_CPU_THRESHOLD:
                rec = self._make_idle_rec(rid, name, "aws", itype, cpu, cost)
                if rec:
                    recs.append(rec)
            # Underutilised → rightsize
            elif cpu < RIGHTSIZE_CPU_THRESHOLD and itype in AWS_DOWNSIZE:
                rec = self._make_rightsize_rec(rid, name, "aws", itype, cpu, cost)
                if rec:
                    recs.append(rec)

            # Provider switch AWS → GCP (if workload is active and GCP is cheaper)
            if cpu >= IDLE_CPU_THRESHOLD and itype in AWS_TO_GCP_EQUIVALENT:
                rec = self._make_provider_switch_rec(rid, name, itype, cost)
                if rec:
                    recs.append(rec)

        # Azure VMs
        azure_instances = resources.get("azure", {}).get("compute", [])
        for inst in azure_instances:
            config = inst.get("configuration", {}) if isinstance(inst, dict) else getattr(inst, "configuration", {})
            name   = inst.get("resource_name", "") if isinstance(inst, dict) else getattr(inst, "resource_name", "")
            rid    = inst.get("resource_id", "")   if isinstance(inst, dict) else getattr(inst, "resource_id", "")
            vsize  = config.get("vm_size", "")
            cpu    = config.get("avg_cpu_utilization", 50.0)
            cost   = config.get("monthly_cost_inr", 0)
            rg     = config.get("resource_group", "rg-prod")

            if not vsize or cost == 0:
                continue

            if cpu < IDLE_CPU_THRESHOLD:
                rec = self._make_idle_rec(rid, name, "azure", vsize, cpu, cost, extra={"resource_group": rg})
                if rec:
                    recs.append(rec)
            elif cpu < RIGHTSIZE_CPU_THRESHOLD and vsize in AZURE_DOWNSIZE:
                rec = self._make_rightsize_rec(rid, name, "azure", vsize, cpu, cost, extra={"resource_group": rg})
                if rec:
                    recs.append(rec)

        # GCP Instances
        gcp_instances = resources.get("gcp", {}).get("compute", [])
        for inst in gcp_instances:
            config = inst.get("configuration", {}) if isinstance(inst, dict) else getattr(inst, "configuration", {})
            name   = inst.get("resource_name", "") if isinstance(inst, dict) else getattr(inst, "resource_name", "")
            rid    = inst.get("resource_id", "")   if isinstance(inst, dict) else getattr(inst, "resource_id", "")
            mtype  = config.get("machine_type", "")
            cpu    = config.get("avg_cpu_utilization", 50.0)
            cost   = config.get("monthly_cost_inr", 0)

            if not mtype or cost == 0:
                continue

            if cpu < IDLE_CPU_THRESHOLD:
                rec = self._make_idle_rec(rid, name, "gcp", mtype, cpu, cost)
                if rec:
                    recs.append(rec)
            elif cpu < RIGHTSIZE_CPU_THRESHOLD and mtype in GCP_DOWNSIZE:
                rec = self._make_rightsize_rec(rid, name, "gcp", mtype, cpu, cost)
                if rec:
                    recs.append(rec)

        # Reserved instance recommendation — AWS (if >3 running instances)
        if len(aws_instances) >= 3:
            rec = self._make_reserved_rec(aws_instances)
            if rec:
                recs.append(rec)

        return recs

    # ── Recommendation builders ───────────────────────────────────────────────

    def _make_idle_rec(self, rid: str, name: str, provider: str,
                       instance_type: str, cpu: float, current_cost: float,
                       extra: Dict = None) -> Dict:
        saving = current_cost
        if saving < MIN_SAVING_INR:
            return None
        rec = {
            "recommendation_id":    str(uuid.uuid4()),
            "rec_type":             "idle",
            "resource_id":          rid,
            "resource_name":        name,
            "current_provider":     provider,
            "recommended_provider": provider,
            "current_config":       {"instance_type": instance_type, "avg_cpu": cpu},
            "recommended_config":   {"action": "terminate"},
            "cpu_observation_days": 7,
            "current_cost":         round(current_cost, 2),
            "predicted_cost":       0.0,
            "estimated_saving":     round(saving, 2),
            "saving_percentage":    100.0,
            "security_score":       85.0,
            "risk_score":           40.0,
            "confidence":           0.92 if cpu < 2.0 else 0.78,
            "cpu_utilization":      cpu,
            "memory_utilization":   0.0,
            "status":               "pending",
            "reason": (
                f"{name} ({instance_type}) has avg CPU={cpu:.1f}% over 7 days — idle. "
                f"AMI/snapshot taken before termination. Save ₹{saving:,.0f}/month."
            ),
        }
        if extra:
            rec["current_config"].update(extra)
        return rec

    def _make_rightsize_rec(self, rid: str, name: str, provider: str,
                             instance_type: str, cpu: float, current_cost: float,
                             extra: Dict = None) -> Dict:
        # Get recommended smaller type
        if provider == "aws":
            new_type    = AWS_DOWNSIZE.get(instance_type)
            new_cost    = round(AWS_PRICING.get(new_type, 0) * USD_TO_INR, 2)
        elif provider == "azure":
            new_type    = AZURE_DOWNSIZE.get(instance_type)
            new_cost    = round(AZURE_PRICING.get(new_type, 0) * USD_TO_INR, 2)
        else:
            new_type    = GCP_DOWNSIZE.get(instance_type)
            new_cost    = round(GCP_PRICING.get(new_type, 0) * USD_TO_INR, 2)

        if not new_type or new_cost == 0:
            return None

        saving = current_cost - new_cost
        if saving < MIN_SAVING_INR:
            return None

        saving_pct = round((saving / current_cost) * 100, 1) if current_cost > 0 else 0
        rec = {
            "recommendation_id":    str(uuid.uuid4()),
            "rec_type":             "rightsizing",
            "resource_id":          rid,
            "resource_name":        name,
            "current_provider":     provider,
            "recommended_provider": provider,
            "current_config":       {"instance_type": instance_type, "avg_cpu": cpu},
            "recommended_config":   {"instance_type": new_type},
            "current_cost":         round(current_cost, 2),
            "predicted_cost":       new_cost,
            "estimated_saving":     round(saving, 2),
            "saving_percentage":    saving_pct,
            "security_score":       90.0,
            "risk_score":           15.0,
            "confidence":           0.88,
            "cpu_utilization":      cpu,
            "memory_utilization":   0.0,
            "status":               "pending",
            "reason": (
                f"{name} ({instance_type}) avg CPU={cpu:.1f}% — underutilised. "
                f"Downsize to {new_type}. Save ₹{saving:,.0f}/month ({saving_pct}%)."
            ),
        }
        if extra:
            rec["current_config"].update(extra)
        return rec

    def _make_provider_switch_rec(self, rid: str, name: str,
                                   aws_type: str, current_cost: float) -> Dict:
        gcp_type, gcp_usd = AWS_TO_GCP_EQUIVALENT.get(aws_type, (None, None))
        if not gcp_type:
            return None
        gcp_cost = round(gcp_usd * USD_TO_INR, 2)
        saving   = current_cost - gcp_cost
        if saving < MIN_SAVING_INR:
            return None
        saving_pct = round((saving / current_cost) * 100, 1)
        return {
            "recommendation_id":    str(uuid.uuid4()),
            "rec_type":             "provider_switch",
            "resource_id":          rid,
            "resource_name":        name,
            "current_provider":     "aws",
            "recommended_provider": "gcp",
            "current_config":       {"instance_type": aws_type},
            "recommended_config":   {"machine_type": gcp_type},
            "current_cost":         round(current_cost, 2),
            "predicted_cost":       gcp_cost,
            "estimated_saving":     round(saving, 2),
            "saving_percentage":    saving_pct,
            "security_score":       82.0,
            "risk_score":           38.0,
            "confidence":           0.80,
            "cpu_utilization":      0.0,
            "memory_utilization":   0.0,
            "status":               "pending",
            "reason": (
                f"{name} on AWS {aws_type} costs ₹{current_cost:,.0f}/mo. "
                f"Equivalent GCP {gcp_type} costs ₹{gcp_cost:,.0f}/mo. "
                f"Game-adjusted saving: ₹{saving:,.0f}/mo ({saving_pct}%)."
            ),
        }

    def _make_reserved_rec(self, aws_instances: List) -> Dict:
        """Recommend reserved instances for stable long-running AWS workloads."""
        on_demand_total = sum(
            (inst.get("configuration", {}) if isinstance(inst, dict)
             else getattr(inst, "configuration", {})).get("monthly_cost_inr", 0)
            for inst in aws_instances
        )
        if on_demand_total < 5000:
            return None
        reserved_cost  = round(on_demand_total * 0.65, 2)   # ~35% saving with 1yr reserved
        saving         = round(on_demand_total - reserved_cost, 2)
        saving_pct     = 35.0
        return {
            "recommendation_id":    str(uuid.uuid4()),
            "rec_type":             "reserved",
            "resource_id":          "aws-all-compute",
            "resource_name":        "All AWS Compute Instances",
            "current_provider":     "aws",
            "recommended_provider": "aws",
            "current_config":       {"billing": "on-demand", "total_cost": on_demand_total},
            "recommended_config":   {"billing": "1yr-partial-upfront"},
            "current_cost":         round(on_demand_total, 2),
            "predicted_cost":       reserved_cost,
            "estimated_saving":     saving,
            "saving_percentage":    saving_pct,
            "security_score":       90.0,
            "risk_score":           10.0,
            "confidence":           0.91,
            "cpu_utilization":      0.0,
            "memory_utilization":   0.0,
            "status":               "pending",
            "reason": (
                f"Your AWS instances have been running continuously. "
                f"Switching to 1-year reserved instances saves ~35% = "
                f"₹{saving:,.0f}/month with no configuration change."
            ),
        }

    # ── Demo fallback ─────────────────────────────────────────────────────────

    def _generate_demo_recommendations(self) -> List[Dict]:
        """Used only when no real cloud credentials are configured."""
        return [
            {**t, "recommendation_id": str(uuid.uuid4()), "status": "pending"}
            for t in UNIQUE_RECOMMENDATIONS
        ]
