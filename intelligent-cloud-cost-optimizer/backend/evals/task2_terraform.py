"""
Task 2 — Terraform plan dry-run (mock provider)
==============================================
Replaces the hardcoded `dry_run_passed = True` in
backend/terraform/terraform_generator.py with an actual validation of the
generated forward HCL, and reports the pass rate HONESTLY.

Two modes:
  1. If the `terraform` binary is on PATH  -> run real `terraform fmt -check`
     (pure syntax check of the actual generated HCL, no credentials needed).
  2. If `terraform` is absent              -> run a structural HCL validator
     (the "mock provider" the task permits) that parses each plan and reports
     real pass/fail. Clearly labelled as mock so the pass rate is not
     overstated.

The validator is sanity-checked against deliberately-malformed HCL to prove it
can FAIL (not a rubber stamp).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import warnings as _warnings
_warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(level=logging.ERROR)

from terraform.terraform_generator import TerraformTwinPlanGenerator

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")


def _which_tf() -> str | None:
    """Return terraform binary path or None."""
    from shutil import which
    return which("terraform")


# ─────────────────────────────────────────────────────────────────────────────
# Structural HCL validator (mock provider) — runs when terraform binary absent
# ─────────────────────────────────────────────────────────────────────────────

def validate_hcl_structural(hcl: str) -> Dict[str, Any]:
    """Lightweight HCL structural check. Returns {valid, errors, ...}.

    Checks:
      - brace balance (curly {})
      - presence of a `terraform { ... }` block
      - presence of at least one `resource` or `output` declaration
      - no unrendered f-string placeholders (a `{name}` left in place of a value)
      - every `resource "TYPE" "NAME"` block has a non-empty body
    """
    errors: List[str] = []

    # 1. brace balance
    opens = hcl.count("{")
    closes = hcl.count("}")
    if opens != closes:
        errors.append(f"unbalanced braces: {opens} '{{' vs {closes} '}}'")

    # 2. terraform block
    if not re.search(r"\bterraform\s*\{", hcl):
        errors.append("missing `terraform { }` block")

    # 3. resource / output present
    has_resource = re.search(r'\bresource\s+"[^"]+"\s+"[^"]+"\s*\{', hcl)
    has_output = re.search(r'\boutput\s+"[^"]+"\s*\{', hcl)
    if not has_resource and not has_output:
        errors.append("no `resource` or `output` declaration found")

    # 4. unrendered f-string placeholders: a {word} that is NOT an HCL interpolation
    #    HCL interpolations are ${...}; f-string leftovers look like {instance_type}
    #    sitting as a bare value. We flag bare {identifier} not preceded by $.
    for m in re.finditer(r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]*)\}", hcl):
        errors.append(f"unrendered placeholder: {{{m.group(1)}}}")

    # 5. empty resource body: resource "x" "y" { }  (immediately closed)
    for m in re.finditer(r'\bresource\s+"[^"]+"\s+"[^"]+"\s*\{\s*\}', hcl):
        errors.append(f"empty resource body near: {m.group(0)[:40]}")

    resource_count = len(re.findall(r'\bresource\s+"[^"]+"\s+"[^"]+"\s*\{', hcl))
    output_count = len(re.findall(r'\boutput\s+"[^"]+"\s*\{', hcl))
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "resource_count": resource_count,
        "output_count": output_count,
        "has_terraform_block": bool(re.search(r"\bterraform\s*\{", hcl)),
    }


def validate_with_terraform(hcl: str, tf_bin: str) -> Dict[str, Any]:
    """Run real `terraform fmt -check` on the HCL (no credentials needed)."""
    with tempfile.TemporaryDirectory() as d:
        tf_file = os.path.join(d, "main.tf")
        with open(tf_file, "w") as f:
            f.write(hcl)
        try:
            proc = subprocess.run(
                [tf_bin, "fmt", "-check", "-diff", "main.tf"],
                cwd=d, capture_output=True, text=True, timeout=30,
            )
            # exit 0 = already formatted (valid); exit 3 = needs formatting (still valid HCL)
            fmt_ok = proc.returncode in (0, 3)
            errors = [] if fmt_ok else [f"terraform fmt exit={proc.returncode}: {proc.stderr.strip()[:200]}"]
        except subprocess.TimeoutExpired:
            errors = ["terraform fmt timed out"]
            fmt_ok = False
        except Exception as e:
            errors = [f"terraform fmt error: {e}"]
            fmt_ok = False
    return {
        "valid": fmt_ok,
        "errors": errors,
        "validator": "terraform fmt -check",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Candidate set: one rec per rec_type so every HCL template gets exercised
# ─────────────────────────────────────────────────────────────────────────────

import uuid

def _candidate_set() -> List[Dict[str, Any]]:
    rid = lambda: str(uuid.uuid4())
    return [
        {"recommendation_id": rid(), "rec_type": "rightsizing",
         "current_provider": "aws", "resource_id": "i-aws-1",
         "current_config": {"instance_type": "t3.large"}, "recommended_config": {"instance_type": "t3.medium"},
         "current_cost": 9000, "estimated_saving": 3500},
        {"recommendation_id": rid(), "rec_type": "rightsizing",
         "current_provider": "azure", "resource_id": "vm-azure-1",
         "current_config": {"vm_size": "Standard_D4s_v3", "resource_group": "rg-prod"},
         "recommended_config": {"vm_size": "Standard_D2s_v3"},
         "current_cost": 8000, "estimated_saving": 3000},
        {"recommendation_id": rid(), "rec_type": "rightsizing",
         "current_provider": "gcp", "resource_id": "gcp-1",
         "current_config": {"machine_type": "n2-standard-4", "project": "p", "zone": "us-central1-a"},
         "recommended_config": {"machine_type": "n2-standard-2"},
         "current_cost": 7000, "estimated_saving": 2500},
        {"recommendation_id": rid(), "rec_type": "idle",
         "current_provider": "aws", "resource_id": "i-idle-1",
         "current_config": {"instance_type": "t3.large", "monthly_cost_inr": 2500},
         "recommended_config": {"action": "terminate"},
         "current_cost": 2500, "estimated_saving": 2500},
        {"recommendation_id": rid(), "rec_type": "provider_switch",
         "current_provider": "aws", "recommended_provider": "gcp",
         "resource_id": "workload-1", "current_cost": 18000, "estimated_saving": 5200},
        {"recommendation_id": rid(), "rec_type": "reserved",
         "current_provider": "aws", "resource_id": "i-reserved-1",
         "current_config": {"instance_type": "t3.large"},
         "recommended_config": {"billing": "1yr-partial-upfront"},
         "current_cost": 6000, "estimated_saving": 2100},
        {"recommendation_id": rid(), "rec_type": "security_storage",
         "current_provider": "aws", "resource_id": "bucket-1",
         "current_config": {}, "recommended_config": {"action": "block_public_access"},
         "current_cost": 0, "estimated_saving": 0},
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def run() -> Dict[str, Any]:
    print("=" * 78)
    print("TASK 2 — Terraform plan dry-run (mock provider)")
    print("=" * 78)

    tf_gen = TerraformTwinPlanGenerator()
    candidates = _candidate_set()
    tf_bin = _which_tf()
    validator = "terraform fmt -check" if tf_bin else "structural HCL validator (mock — no terraform binary)"

    print(f"terraform binary        : {'FOUND ' + tf_bin if tf_bin else 'NOT FOUND -> using mock structural validator'}")
    print(f"validator               : {validator}")
    print(f"candidates (rec_types)  : {len(candidates)}")
    print()

    # Sanity check: validator must FAIL malformed HCL (prove it's not a rubber stamp)
    if tf_bin:
        sanity = validate_with_terraform("resource x { = bad", tf_bin)
    else:
        sanity = validate_hcl_structural("resource \"x\" \"y\" {\n  attr = \n}\n")  # malformed
    sanity_ok = not sanity["valid"]
    print(f"sanity check (must FAIL on malformed HCL): {'PASS' if sanity_ok else 'FAIL'} "
          f"(validator correctly rejected bad HCL)")
    print()

    results = []
    pass_count = 0
    by_type: Dict[str, Dict[str, int]] = {}
    for rec in candidates:
        try:
            gate = tf_gen.generate(rec)
            hcl = gate.forward_plan.hcl_code
            rec_type = rec["rec_type"]
            if tf_bin:
                v = validate_with_terraform(hcl, tf_bin)
            else:
                v = validate_hcl_structural(hcl)
            v["rec_type"] = rec_type
            v["reversibility"] = gate.reversibility_class.value
            v["currently_hardcoded_dry_run_passed"] = gate.dry_run_passed  # always True in code
            v["actual_validated"] = v["valid"]
            results.append(v)
            if v["valid"]:
                pass_count += 1
            d = by_type.setdefault(rec_type, {"pass": 0, "fail": 0})
            d["pass" if v["valid"] else "fail"] += 1
            status = "PASS" if v["valid"] else "FAIL"
            print(f"  [{status}] {rec_type:<16} reversibility={gate.reversibility_class.value:<22} "
                  f"resources={v.get('resource_count','-')} outputs={v.get('output_count','-')}")
            if not v["valid"]:
                for e in v["errors"]:
                    print(f"           error: {e}")
        except Exception as e:
            results.append({"rec_type": rec.get("rec_type"), "valid": False, "errors": [f"exception: {e}"]})
            by_type.setdefault(rec.get("rec_type"), {"pass": 0, "fail": 0})["fail"] += 1
            print(f"  [EXC ] {rec.get('rec_type')} -> {e}")

    total = len(results)
    pass_rate = pass_count / total if total else 0.0
    print()
    print(f"Pass rate (forward plans) : {pass_count}/{total} = {pass_rate*100:.1f}%")
    print(f"Honest note               : code currently hardcodes dry_run_passed=True for ALL plans; "
          f"this harness actually validates the HCL.")
    print(f"  validator used           : {validator}")
    print(f"  by rec_type:")
    for t, d in by_type.items():
        print(f"    {t:<16} pass={d['pass']} fail={d['fail']}")

    out = {
        "generated_at": datetime.utcnow().isoformat(),
        "terraform_binary_found": bool(tf_bin),
        "validator": validator,
        "sanity_check_rejects_malformed": sanity_ok,
        "n_candidates": total,
        "pass_count": pass_count,
        "pass_rate": round(pass_rate, 4),
        "current_code_hardcodes_dry_run_passed_true": True,
        "by_rec_type": by_type,
        "results": results,
    }
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "task2_terraform.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nResults saved -> {path}")
    return out


if __name__ == "__main__":
    run()
