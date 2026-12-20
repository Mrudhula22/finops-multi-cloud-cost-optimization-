"""
Task 6 — Sandbox apply/rollback with state-hash comparison (LocalStack)
======================================================================
Retires the "plan-level validation only" limitation when executed against a
local LocalStack AWS emulator with the Terraform CLI installed:

  1. Generate the twin plans for a rightsizing action.
  2. terraform init + apply the FORWARD plan.
  3. Hash the resulting state (canonical resource dump).
  4. terraform apply the ROLLBACK plan.
  5. Hash the state again and assert ZERO DRIFT (equal hashes).

Requires on PATH: terraform. Requires LocalStack reachable at
LOCALSTACK_ENDPOINT (default http://localhost:4566), started e.g. with:
    docker run -d -p 4566:4566 localstack/localstack

When either dependency is absent the task records status=skipped with the
exact requirements, so CI can run it opportunistically.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from typing import Any, Dict, List

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import warnings as _warnings
_warnings.filterwarnings("ignore", category=DeprecationWarning)
logging.basicConfig(level=logging.ERROR)

from terraform.terraform_generator import TerraformTwinPlanGenerator

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
LOCALSTACK_ENDPOINT = os.environ.get("LOCALSTACK_ENDPOINT", "http://localhost:4566")

AWS_PROVIDER_OVERRIDE = '''
provider "aws" {{
  access_key = "test"
  secret_key = "test"
  region     = "us-east-1"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  endpoints {{ ec2 = "{endpoint}" }}
}}
'''


def _tf_available() -> bool:
    return shutil.which("terraform") is not None


def _localstack_available() -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{LOCALSTACK_ENDPOINT}/_localstack/health", timeout=3):
            return True
    except Exception:
        return False


def _run(cmd: List[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=300)


def _state_hash(workdir: str) -> str:
    show = _run(["terraform", "show", "-json"], cwd=workdir)
    if show.returncode != 0:
        raise RuntimeError(f"terraform show failed: {show.stderr[:300]}")
    state = json.loads(show.stdout)
    resources = state.get("values", {}).get("root_module", {}).get("resources", []) or []
    canonical = json.dumps(
        [{k: r.get(k) for k in ("address", "type", "values")}
         for r in sorted(resources, key=lambda r: r.get("address", ""))],
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _write_plan(workdir: str, hcl: str) -> str:
    path = os.path.join(workdir, "main.tf")
    if 'provider "aws"' not in hcl:
        hcl = hcl + "\n" + AWS_PROVIDER_OVERRIDE.format(endpoint=LOCALSTACK_ENDPOINT)
    with open(path, "w") as f:
        f.write(hcl)
    return path


def run() -> Dict[str, Any]:
    print("=" * 78)
    print("TASK 6 — Sandbox apply/rollback with state-hash comparison")
    print("=" * 78)
    tf_ok = _tf_available()
    ls_ok = _localstack_available()
    print(f"terraform binary : {'FOUND' if tf_ok else 'NOT FOUND'}")
    print(f"LocalStack       : {'REACHABLE at ' + LOCALSTACK_ENDPOINT if ls_ok else 'NOT REACHABLE'}")

    if not (tf_ok and ls_ok):
        out = {
            "generated_at": datetime.utcnow().isoformat(),
            "status": "skipped",
            "terraform_binary_found": tf_ok,
            "localstack_reachable": ls_ok,
            "requirements": [
                "Install the Terraform CLI on PATH.",
                f"Start LocalStack: docker run -d -p 4566:4566 localstack/localstack "
                f"(or set LOCALSTACK_ENDPOINT; current={LOCALSTACK_ENDPOINT}).",
            ],
            "procedure": [
                "Generate twin plans for a rightsizing action",
                "terraform init; apply forward plan",
                "Hash state (canonical resource dump)",
                "Apply rollback plan",
                "Hash state again and assert zero drift",
            ],
        }
        os.makedirs(RESULTS_DIR, exist_ok=True)
        path = os.path.join(RESULTS_DIR, "task6_sandbox.json")
        with open(path, "w") as f:
            json.dump(out, f, indent=2)
        print("SKIPPED — requirements recorded. Results saved ->", path)
        return out

    gate = TerraformTwinPlanGenerator().generate({
        "recommendation_id": "sandbox-rightsizing-001",
        "rec_type": "rightsizing",
        "current_provider": "aws",
        "resource_id": "i-sandbox-001",
        "current_config": {"instance_type": "t3.large"},
        "recommended_config": {"instance_type": "t3.medium"},
    })

    timings: Dict[str, float] = {}
    hashes: Dict[str, str] = {}
    with tempfile.TemporaryDirectory() as d:
        steps = []
        for phase, plan in (("forward", gate.forward_plan.hcl_code),
                            ("rollback", gate.rollback_plan.hcl_code)):
            _write_plan(d, plan)
            t0 = time.time()
            init = _run(["terraform", "init", "-input=false", "-no-color"], cwd=d)
            if init.returncode != 0:
                raise RuntimeError(f"terraform init ({phase}) failed: {init.stderr[:300]}")
            apply = _run(["terraform", "apply", "-auto-approve", "-input=false", "-no-color"], cwd=d)
            if apply.returncode != 0:
                raise RuntimeError(f"terraform apply ({phase}) failed: {apply.stderr[:500]}")
            timings[f"{phase}_apply_seconds"] = round(time.time() - t0, 1)
            hashes[f"{phase}_state_sha256"] = _state_hash(d)
            steps.append(f"{phase}: applied and hashed")

    zero_drift = hashes["forward_state_sha256"] == hashes["rollback_state_sha256"]
    out = {
        "generated_at": datetime.utcnow().isoformat(),
        "status": "executed",
        "infrastructure": f"LocalStack ({LOCALSTACK_ENDPOINT})",
        "action": "aws rightsizing twin-plan apply/rollback",
        "reversibility_class": gate.reversibility_class.value,
        "hashes": hashes,
        "timings": timings,
        "zero_drift_after_rollback": zero_drift,
        "conclusion": (
            "Rollback restored an identical resource state (hashes equal) — "
            "reversibility demonstrated by apply/rollback execution, not only "
            "structurally."
            if zero_drift else
            "Post-rollback state differs from post-forward state — investigate "
            "drift before claiming reversibility."
        ),
    }
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, "task6_sandbox.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(json.dumps({k: out[k] for k in ("status", "hashes", "zero_drift_after_rollback")}, indent=2))
    print("Results saved ->", path)
    return out


if __name__ == "__main__":
    run()
