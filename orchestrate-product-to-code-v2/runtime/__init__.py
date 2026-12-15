"""Deterministic runtime for orchestrate-product-to-code-v2."""

PASSING_STATUSES = {"PASS", "PASS_WITH_DEBT"}
AUXILIARY_SETTLED_STATUSES = PASSING_STATUSES | {"REWORK_ROUTED"}
TERMINAL_STATUSES = PASSING_STATUSES | {"BLOCKED", "FAILED", "TIMED_OUT", "DIAGNOSIS_REQUIRED"}
ROLE_FLOWS = {"author-only", "author-reviewer", "author-reviewer-rework"}
KNOWLEDGE_REVIEW_FLOWS = {"expert-only", "expert-reviewer"}
COMPLETION_POLICIES = {"strict", "pass-or-debt"}

# Public Runtime state vocabulary.  Keep orchestration state separate from
# provider/job vocabulary (for example QUEUED); unknown values are contract
# violations rather than silently tolerated extension points.
ROLE_STATUSES = {
    "PENDING", "WAITING_FOR_AGENT", "PASS", "PASS_WITH_DEBT", "REWORK_ROUTED",
    "PROVIDER_REJECTED", "DIAGNOSIS_REQUIRED", "BLOCKED", "FAILED", "TIMED_OUT",
}
UNIT_STATUSES = {
    "PENDING", "WAITING_FOR_AGENT", "REVIEW_PENDING", "REWORK_PENDING",
    "REGRESSION_PENDING", "PASS", "PASS_WITH_DEBT", "PROVIDER_REJECTED",
    "DIAGNOSIS_REQUIRED", "BLOCKED", "FAILED", "TIMED_OUT",
}
STAGE_STATUSES = {
    "RUNNING", "UNITS_COMPLETED", "READY_FOR_APPROVAL", "PASS", "PASS_WITH_DEBT",
    "BLOCKED", "DIAGNOSIS_REQUIRED", "FAILED", "TIMED_OUT",
}
EXECUTION_STATUSES = {"READY", "WAITING", "ACTIVE", "COMPLETED", "STOPPED"}
QUALITY_STATUSES = {
    "NOT_EVALUATED", "PASS", "PASS_WITH_DEBT", "REWORK_REQUIRED", "BLOCKED", "FAILED",
}
