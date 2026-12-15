from typing import Any

from runtime.gates._quality_guards import find_synthetic_token_errors


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    elements = artifact.get("semantic_manifest", {}).get("elements", [])
    errors = [
        {"code": "TECHNICAL_TRACE_REQUIRED", "id": item.get("id")}
        for item in elements
        if item.get("kind") in {"ARCH", "AD", "API", "ERR", "TEST"} and not item.get("upstream_ids")
    ]
    present_kinds = {item.get("kind") for item in elements if isinstance(item, dict)}
    for required_kind in ("ARCH", "AD", "API", "ERR", "TEST"):
        if required_kind not in present_kinds:
            errors.append({"code": "TECHNICAL_CONTRACT_KIND_MISSING", "kind": required_kind})
    errors.extend(find_synthetic_token_errors(artifact, "TECHNICAL_FORBIDDEN_SYNTHETIC_TOKEN"))
    return errors
