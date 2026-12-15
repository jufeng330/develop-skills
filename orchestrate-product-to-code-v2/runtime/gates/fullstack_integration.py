from typing import Any


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors = []
    evidence = artifact.get("execution_evidence")
    if not isinstance(evidence, dict) or evidence.get("status") != "VERIFIED" or evidence.get("authority") != "PTC_RUNTIME_COMMAND_EXECUTION":
        errors.append({"code": "CODE_EXECUTION_EVIDENCE_REQUIRED"})
    for item in artifact.get("semantic_manifest", {}).get("elements", []):
        if item.get("kind") in {"TEST", "EVIDENCE"} and not item.get("upstream_ids"):
            errors.append({"code": "INTEGRATION_EVIDENCE_TRACE_REQUIRED", "id": item.get("id")})
    if artifact.get("contract_diff") != []:
        errors.append({"code": "FULLSTACK_CONTRACT_DIFF", "detail": artifact.get("contract_diff")})
    if artifact.get("test_exit_code") != 0:
        errors.append({"code": "FULLSTACK_TEST_FAILED", "exit_code": artifact.get("test_exit_code")})
    return errors
