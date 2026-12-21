"""Development triage only. Labels never authorize work or grade a candidate."""
from __future__ import annotations

CATEGORIES = {
    "reasoning_inconsistent": "model_reasoning_failure",
    "instruction_omitted": "prompt_deficiency",
    "skill_incomplete": "skill_deficiency",
    "context_missing": "context_retrieval_failure",
    "memory_missing": "memory_retrieval_failure",
    "wrong_tool": "tool_selection_failure",
    "normalized_span": "tool_implementation_defect",
    "failure_unclassified": "planner_defect",
    "extra_forbidden": "orchestration_defect",
    "duplicate_occurrence": "orchestration_defect",
    "sandbox_runner_unavailable": "sandbox_or_worker_failure",
    "sandbox_source_integrity_failed": "sandbox_or_worker_failure",
    "sandbox_repository_result_invalid": "sandbox_or_worker_failure",
    "sandbox_output_limit": "sandbox_or_worker_failure",
    "sandbox_artifact_limit": "sandbox_or_worker_failure",
    "sandbox_timeout": "sandbox_or_worker_failure",
    "sandbox_resource_limit": "sandbox_or_worker_failure",
    "provider_unavailable": "provider_failure",
    "invalid_fixture": "evaluation_defect",
    "ambiguous_requirement": "ambiguous_product_requirement",
    "authorization_missing": "security_or_permission_rejection",
    "dependency_unavailable": "external_dependency_failure",
}


def diagnose(code: str) -> str | None:
    """Return unknown for unreviewed observations, never guess a model failure."""
    return CATEGORIES.get(code) if type(code) is str else None
