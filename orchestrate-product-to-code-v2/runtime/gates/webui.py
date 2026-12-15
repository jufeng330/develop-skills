from __future__ import annotations

import re
from typing import Any


PROTOTYPE_HEADINGS = [
    "原型目标与任务", "信息架构与任务流", "低保真原型", "原型状态故事板", "原型冻结与决策",
]
DETAIL_HEADINGS = [
    "页面与任务", "控件与字段", "按钮与动作", "状态与权限", "API 映射", "组件与数据契约", "UI 测试",
]


def _heading(document: str, title: str) -> re.Match[str] | None:
    return re.search(rf"^#{{1,6}}\s+{re.escape(title)}\s*$", document, flags=re.MULTILINE)


def _section(document: str, title: str) -> str:
    heading = _heading(document, title)
    if heading is None:
        return ""
    level = len(heading.group(0)) - len(heading.group(0).lstrip("#"))
    body_start = heading.end()
    following = re.search(rf"^#{{1,{level}}}\s+", document[body_start:], flags=re.MULTILINE)
    body_end = body_start + following.start() if following else len(document)
    return document[body_start:body_end]


def _has_identifier(text: str, prefix: str) -> bool:
    return re.search(rf"\b{re.escape(prefix)}-[A-Z0-9][A-Z0-9.-]*\b", text) is not None


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    document = str(artifact.get("document", ""))
    elements = artifact.get("semantic_manifest", {}).get("elements", [])

    for item in elements:
        if item.get("kind") in {"PAGE", "CONTROL", "BUTTON", "ACT"} and not item.get("upstream_ids"):
            errors.append({"code": "WEBUI_TRACE_REQUIRED", "id": item.get("id")})

    ordered_headings = PROTOTYPE_HEADINGS + DETAIL_HEADINGS
    positions = [(title, match.start()) for title in ordered_headings if (match := _heading(document, title))]
    if len(positions) == len(ordered_headings):
        actual = [title for title, _ in sorted(positions, key=lambda item: item[1])]
        if actual != ordered_headings:
            errors.append({"code": "WEBUI_PROTOTYPE_BEFORE_DETAIL_REQUIRED", "expected": ordered_headings, "actual": actual})

    detail_start = _heading(document, DETAIL_HEADINGS[0])
    prototype_text = document[: detail_start.start()] if detail_start else ""
    detail_text = document[detail_start.start() :] if detail_start else document
    for prefix, code in (
        ("PROTO-TASK", "WEBUI_PROTOTYPE_TASK_REQUIRED"),
        ("PROTO-FLOW", "WEBUI_PROTOTYPE_FLOW_REQUIRED"),
        ("PROTO-PAGE", "WEBUI_PROTOTYPE_PAGE_REQUIRED"),
        ("PROTO-STATE", "WEBUI_PROTOTYPE_STATE_REQUIRED"),
    ):
        if not _has_identifier(prototype_text, prefix):
            errors.append({"code": code})

    if not re.search(r"```(?:text)?\s*\n[\s\S]*?```", _section(document, "低保真原型")):
        errors.append({"code": "WEBUI_LOW_FIDELITY_WIREFRAME_REQUIRED"})

    for page in (item for item in elements if item.get("kind") == "PAGE"):
        page_id = str(page.get("id", ""))
        if page_id and page_id not in prototype_text:
            errors.append({"code": "WEBUI_PROTOTYPE_PAGE_CLOSURE", "id": page_id})
        if page_id and page_id not in detail_text:
            errors.append({"code": "WEBUI_DETAIL_PAGE_CLOSURE", "id": page_id})
        if not any(value.startswith(("US-", "FR-", "UIREQ-")) for value in page.get("upstream_ids", [])):
            errors.append({"code": "WEBUI_PAGE_REQUIREMENT_TRACE_REQUIRED", "id": page_id})

    for item in elements:
        kind = item.get("kind")
        upstream = item.get("upstream_ids", [])
        if kind in {"CONTROL", "BUTTON"} and not any(value.startswith("PAGE-") for value in upstream):
            errors.append({"code": "WEBUI_CONTROL_PAGE_TRACE_REQUIRED", "id": item.get("id")})
        if kind == "ACT" and not any(value.startswith(("PAGE-", "CONTROL-", "BUTTON-")) for value in upstream):
            errors.append({"code": "WEBUI_ACTION_UI_TRACE_REQUIRED", "id": item.get("id")})

    component_contract = _section(document, "组件与数据契约")
    for token, code in (
        ("UI-COMP-", "WEBUI_COMPONENT_CONTRACT_REQUIRED"),
        ("UI-DATA-", "WEBUI_DATA_OWNER_REQUIRED"),
        ("Props", "WEBUI_COMPONENT_PROPS_REQUIRED"),
        ("Events", "WEBUI_COMPONENT_EVENTS_REQUIRED"),
        ("Owner", "WEBUI_COMPONENT_STATE_OWNER_REQUIRED"),
        ("开发顺序", "WEBUI_COMPONENT_BUILD_ORDER_REQUIRED"),
    ):
        if token not in component_contract:
            errors.append({"code": code})

    if not _has_identifier(_section(document, "UI 测试"), "TEST"):
        errors.append({"code": "WEBUI_TEST_CLOSURE_REQUIRED"})
    if not any(item.get("kind") == "TEST" for item in elements):
        errors.append({"code": "WEBUI_TEST_SEMANTIC_REQUIRED"})
    return errors
