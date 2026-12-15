from typing import Any


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors = [
        {"code": "OPERATION_TRACE_REQUIRED", "id": item.get("id")}
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
        if item.get("kind") in {"TASK", "STEP"} and not item.get("upstream_ids")
    ]
    document = artifact.get("document", "")
    forbidden_disclaimers = (
        "未携带已审批 PAGE", "未携带已审批页面", "无法确定菜单或按钮名称",
        "不得在本手册虚构具体菜单或按钮名称",
    )
    for phrase in forbidden_disclaimers:
        if phrase in document:
            errors.append({"code": "OPERATION_APPROVED_WEBUI_DISCLAIMER_FORBIDDEN", "phrase": phrase})
    if "PAGE-" not in document or not any(token in document for token in ("BUTTON-", "CONTROL-", "ACT-")):
        errors.append({"code": "OPERATION_WEBUI_REFERENCE_REQUIRED"})
    return errors
