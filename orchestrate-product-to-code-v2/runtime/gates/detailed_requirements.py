from typing import Any

from runtime.gates._quality_guards import find_synthetic_token_errors
from runtime.gates.master_prd import ATTRIBUTE_TABLE_COLUMNS, _markdown_table_rows


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors = [
        {"code": "REQUIREMENT_TRACE_REQUIRED", "id": item.get("id")}
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
        if item.get("kind") in {"FR", "FIELD", "RULE"} and not item.get("upstream_ids")
    ]
    field_ids = [
        item.get("id") for item in artifact.get("semantic_manifest", {}).get("elements", [])
        if item.get("kind") == "FIELD"
    ]
    rows = _markdown_table_rows(artifact.get("document", ""), ATTRIBUTE_TABLE_COLUMNS)
    if field_ids and not rows:
        errors.append({"code": "REQUIREMENT_FIELD_TABLE_REQUIRED"})
    for field_id in field_ids:
        row = rows.get(field_id)
        if not row or any(not cell or cell in {"-", "—", "待确认"} for cell in row):
            errors.append({"code": "REQUIREMENT_FIELD_TABLE_ROW_INCOMPLETE", "id": field_id})
        elif row[4].strip("` ") in {"SOURCE_UNSPECIFIED", "UNKNOWN", "UNSPECIFIED"}:
            errors.append({"code": "REQUIREMENT_FIELD_EXPERT_TYPE_REQUIRED", "id": field_id})
    errors.extend(find_synthetic_token_errors(artifact, "REQUIREMENT_FORBIDDEN_SYNTHETIC_TOKEN"))
    return errors
