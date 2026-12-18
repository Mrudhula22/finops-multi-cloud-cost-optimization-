"""Evaluation harnesses for the Intelligent Cloud Cost Optimizer.

Standalone scripts (no pytest dependency) that exercise the real backend
pieces (EAFDecisionPipeline, SecurityAgent, BudgetGate, PolicyEngine,
TerraformTwinPlanGenerator, RollbackEngine, PlannerAgent) on synthetic or
mock inputs and report honest numbers.

Run individually:
    python backend/evals/task1_pipeline.py
    python backend/evals/task2_terraform.py
    python backend/evals/task3_planner.py
    python backend/evals/task4_rollback.py
Or all at once:
    python backend/evals/run_all.py
"""
