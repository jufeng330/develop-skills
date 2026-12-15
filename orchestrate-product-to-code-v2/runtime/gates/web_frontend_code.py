from typing import Any

from runtime.gates._quality_guards import audit_changed_code_sources, audit_code_against_spec_card


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors = []
    evidence = artifact.get("execution_evidence")
    if not isinstance(evidence, dict) or evidence.get("status") != "VERIFIED" or evidence.get("authority") != "PTC_RUNTIME_COMMAND_EXECUTION":
        errors.append({"code": "CODE_EXECUTION_EVIDENCE_REQUIRED"})
    for item in artifact.get("semantic_manifest", {}).get("elements", []):
        if item.get("kind") in {"CODE", "TEST", "EVIDENCE"} and not item.get("upstream_ids"):
            errors.append({"code": "FRONTEND_EVIDENCE_TRACE_REQUIRED", "id": item.get("id")})
    if artifact.get("build_exit_code") != 0:
        errors.append({"code": "FRONTEND_BUILD_FAILED", "exit_code": artifact.get("build_exit_code")})
    errors.extend(
        audit_changed_code_sources(
            artifact,
            forbid_axios=True,
            check_vue_internal_leaks=True,
        )
    )
    errors.extend(audit_code_against_spec_card(artifact, "web-frontend-code"))
    return errors
