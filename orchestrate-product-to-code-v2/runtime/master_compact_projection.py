"""Deterministic compact-transport projections for Master PRD.

This module eliminates redundant JSON schema repetition and duplicate manifest
echoes by translating compact Markdown/structured model contracts at the Host
Adapter boundary without making any model calls.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from runtime.gate_engine import validate_schema_file
from runtime.kind_policy import compile_edge_matrix, edge_allowed, kind_from_id, load_kind_catalog
from runtime.semantic_unit_engine import RuntimeContractError


EXPERT_CATEGORIES = (
    "OBJECT_NATURE",
    "ATTRIBUTE",
    "VALUE_DOMAIN",
    "RELATIONSHIP",
    "RULE",
    "LIFECYCLE",
    "STATE_TRANSITION",
    "EXCEPTION_RECOVERY",
    "ALGORITHM",
    "RISK_REVERSIBILITY",
)
_CATEGORY_ALIASES = {
    "OBJECT_NATURE": "OBJECT_NATURE",
    "对象性质": "OBJECT_NATURE",
    "ATTRIBUTE": "ATTRIBUTE",
    "属性": "ATTRIBUTE",
    "VALUE_DOMAIN": "VALUE_DOMAIN",
    "值域": "VALUE_DOMAIN",
    "候选值域": "VALUE_DOMAIN",
    "RELATIONSHIP": "RELATIONSHIP",
    "关系": "RELATIONSHIP",
    "对象关系": "RELATIONSHIP",
    "RULE": "RULE",
    "规则": "RULE",
    "业务规则": "RULE",
    "LIFECYCLE": "LIFECYCLE",
    "生命周期": "LIFECYCLE",
    "STATE_TRANSITION": "STATE_TRANSITION",
    "状态迁移": "STATE_TRANSITION",
    "EXCEPTION_RECOVERY": "EXCEPTION_RECOVERY",
    "异常恢复": "EXCEPTION_RECOVERY",
    "异常与恢复": "EXCEPTION_RECOVERY",
    "ALGORITHM": "ALGORITHM",
    "算法": "ALGORITHM",
    "RISK_REVERSIBILITY": "RISK_REVERSIBILITY",
    "风险": "RISK_REVERSIBILITY",
    "风险可逆性": "RISK_REVERSIBILITY",
    "风险与可逆性": "RISK_REVERSIBILITY",
}
_DISPOSITION_ALIASES = {
    "APPLIED": "APPLIED",
    "ADOPTED_FOR_DESIGN": "APPLIED",
    "APPROVED": "APPLIED",
    "ADOPTED": "APPLIED",
    "采用": "APPLIED",
    "已采用": "APPLIED",
    "应用": "APPLIED",
    "NOT_APPLICABLE": "NOT_APPLICABLE",
    "不适用": "NOT_APPLICABLE",
    "PROJECT_OPEN": "PROJECT_OPEN",
    "OPEN": "PROJECT_OPEN",
    "待确认": "PROJECT_OPEN",
    "待定": "PROJECT_OPEN",
    "项目待决": "PROJECT_OPEN",
    "BLOCKED": "BLOCKED",
    "REJECTED": "BLOCKED",
    "阻断": "BLOCKED",
}
_RISK_ALIASES = {
    "LOW": "LOW",
    "低": "LOW",
    "MEDIUM": "MEDIUM",
    "中": "MEDIUM",
    "HIGH": "HIGH",
    "高": "HIGH",
    "CRITICAL": "CRITICAL",
    "极高": "CRITICAL",
    "严重": "CRITICAL",
}
_REQUIREDNESS_ALIASES = {
    "REQUIRED": "REQUIRED",
    "必填": "REQUIRED",
    "建议必填": "REQUIRED",
    "必须": "REQUIRED",
    "必需": "REQUIRED",
    "是": "REQUIRED",
    "OPTIONAL": "OPTIONAL",
    "可选": "OPTIONAL",
    "选填": "OPTIONAL",
    "建议选填": "OPTIONAL",
    "建议可选": "OPTIONAL",
    "非必填": "OPTIONAL",
    "否": "OPTIONAL",
    "CONDITIONAL": "CONDITIONAL",
    "条件必填": "CONDITIONAL",
    "建议条件必填": "CONDITIONAL",
    "条件": "CONDITIONAL",
    "SOURCE_UNSPECIFIED": "SOURCE_UNSPECIFIED",
}
_KNOWN_TYPES = {"Text", "Integer", "Decimal", "Boolean", "Date", "DateTime", "Enum"}
_UNSPECIFIED_MARKERS = {"", "-", "—", "N/A", "无", "待确认", "SOURCE_UNSPECIFIED", "UNKNOWN", "UNSPECIFIED"}


def _clean_cell(value: str) -> str:
    return value.strip().strip("`").strip()


def _term(name: str, rationale: str) -> dict[str, Any]:
    cleaned = name.strip() or "UNSPECIFIED"
    return {
        "name": cleaned,
        "known_convention": cleaned in _KNOWN_TYPES or cleaned in {
            "ENTITY", "VALUE_OBJECT", "AGGREGATE_ROOT", "AGGREGATE_ROOT_CANDIDATE",
        },
        "rationale": rationale.strip() or cleaned,
        "extensions": [],
    }


def _split_markdown_sections(markdown: str) -> dict[str, str]:
    """Split object markdown by H2-H4 headings."""
    headings: list[tuple[str, int, int]] = []
    for match in re.finditer(r"^#{2,4}\s+(.+?)\s*$", markdown, flags=re.MULTILINE):
        raw_title = match.group(1).strip().strip("`")
        norm = re.sub(r"^(?:\d+(?:\.\d+)*\.?|[一二三四五六七八九十]+、)\s*", "", raw_title).strip()
        headings.append((norm, match.start(), match.end()))
    sections: dict[str, str] = {}
    for index, (title, _start, body_start) in enumerate(headings):
        body_end = headings[index + 1][1] if index + 1 < len(headings) else len(markdown)
        sections[title] = markdown[body_start:body_end].strip()
    return sections


def _find_section(sections: dict[str, str], *candidates: str) -> str:
    for key in candidates:
        if key in sections:
            return sections[key]
    for title, body in sections.items():
        if any(key in title for key in candidates):
            return body
    return ""


def _parse_markdown_tables(section_text: str) -> list[tuple[list[str], list[list[str]]]]:
    tables: list[tuple[list[str], list[list[str]]]] = []
    lines = section_text.splitlines()
    index = 0
    while index + 1 < len(lines):
        line = lines[index].strip()
        next_line = lines[index + 1].strip()
        if line.startswith("|") and next_line.startswith("|"):
            headers = [_clean_cell(c) for c in line.strip("|").split("|")]
            sep = [c.strip() for c in next_line.strip("|").split("|")]
            if len(sep) == len(headers) and all(re.fullmatch(r":?-{2,}:?", c) for c in sep):
                rows: list[list[str]] = []
                cursor = index + 2
                while cursor < len(lines) and lines[cursor].strip().startswith("|"):
                    row = [_clean_cell(c) for c in lines[cursor].strip().strip("|").split("|")]
                    if len(row) == len(headers):
                        rows.append(row)
                    cursor += 1
                tables.append((headers, rows))
                index = cursor
                continue
        index += 1
    return tables


def _parse_bullets(section_text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in section_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("|") or line.startswith("#"):
            continue
        cleaned = re.sub(r"^[-*•]\s+", "", line)
        match = re.match(r"^\*{0,2}`?([^:`：*]+?)`?\*{0,2}\s*[：:]\s*(.+)$", cleaned)
        if match:
            key = match.group(1).strip()
            val = match.group(2).strip()
            values[key] = val
    return values


def _split_list(value: str | None, default: list[str]) -> list[str]:
    if not value or value.strip() in {"-", "—", "无", "N/A", ""}:
        return list(default)
    parts = [item.strip().strip("`") for item in re.split(r"[、,，;；]+", value) if item.strip()]
    return parts or list(default)


def _parse_bool(value: str | None, default: bool) -> bool:
    if not value:
        return default
    lowered = value.strip().casefold()
    if lowered in {"true", "是", "允许", "可", "y", "yes", "1", "可逆"}:
        return True
    if lowered in {"false", "否", "禁止", "不可", "不允许", "n", "no", "0", "不可逆"}:
        return False
    return default


def _snake_case(text: str, fallback: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]+", text)
    if tokens:
        return "_".join(tokens).lower()
    return fallback.lower().replace("-", "_")


def _parse_candidates(
    section_text: str, object_id: str, valid_facts: list[str],
) -> list[dict[str, Any]]:
    tables = _parse_markdown_tables(section_text)
    if not tables:
        raise RuntimeContractError(f"EXPERT_COMPACT_CANDIDATES_TABLE_MISSING:{object_id}")
    _headers, rows = tables[0]
    if not rows:
        raise RuntimeContractError(f"EXPERT_COMPACT_CANDIDATES_EMPTY:{object_id}")
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if len(row) < 9:
            continue
        cand_id = (re.findall(r"REX-[A-Z0-9-]+", row[0]) or [row[0]])[0]
        raw_cat = row[1].strip()
        category = _CATEGORY_ALIASES.get(raw_cat.upper()) or _CATEGORY_ALIASES.get(raw_cat) or raw_cat.upper()
        targets = re.findall(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+", row[2])
        if not targets:
            targets = [object_id]
        raw_disp = row[3].strip()
        disposition = _DISPOSITION_ALIASES.get(raw_disp.upper()) or _DISPOSITION_ALIASES.get(raw_disp) or raw_disp.upper()
        raw_risk = row[4].strip()
        risk = _RISK_ALIASES.get(raw_risk.upper()) or _RISK_ALIASES.get(raw_risk) or raw_risk.upper()
        reversible = _parse_bool(row[5], True)
        basis_facts = list(dict.fromkeys(re.findall(r"FACT-[A-Z0-9-]+", row[6])))
        if not basis_facts and disposition != "NOT_APPLICABLE" and valid_facts:
            basis_facts = [valid_facts[0]]
        normative_ids = list(dict.fromkeys(re.findall(r"(?:NOBL|NORM)-[A-Z0-9-]+", row[7])))
        text_cell = row[8].strip()
        if "；理由：" in text_cell:
            recommendation, rationale = [part.strip() for part in text_cell.split("；理由：", 1)]
        elif "; 理由:" in text_cell:
            recommendation, rationale = [part.strip() for part in text_cell.split("; 理由:", 1)]
        elif "理由：" in text_cell:
            recommendation, rationale = [part.strip() for part in text_cell.split("理由：", 1)]
        else:
            recommendation = text_cell or f"{category} candidate for {object_id}"
            rationale = text_cell or f"Expert assessment for {category} on {object_id}"
        candidates.append({
            "candidate_id": cand_id,
            "category": category,
            "subject_ids": [object_id],
            "target_ids": list(dict.fromkeys(targets)),
            "recommendation": recommendation or f"{category} recommendation",
            "basis_fact_ids": basis_facts,
            "normative_ids": normative_ids,
            "disposition": disposition,
            "risk": risk,
            "reversible": reversible,
            "rationale": rationale or f"Expert rationale for {cand_id}",
        })
    return candidates


def _parse_value_domains(
    section_text: str,
    object_id: str,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    tables = _parse_markdown_tables(section_text)
    if not tables:
        return []
    _headers, rows = tables[0]
    if not rows:
        return []
    vd_candidates = [
        c for c in candidates
        if c.get("category") == "VALUE_DOMAIN" and c.get("disposition") != "NOT_APPLICABLE"
    ] or [c for c in candidates if c.get("category") == "VALUE_DOMAIN"] or candidates[:1]
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        if len(row) < 8:
            continue
        domain_ids = re.findall(r"ENUM-[A-Z0-9-]+", row[0])
        if not domain_ids:
            continue
        domain_id = domain_ids[0]
        domain_name = row[1].strip() or domain_id
        bound_attrs = re.findall(r"ATTR-[A-Z0-9-]+", row[2])
        code = row[3].strip()
        val_name = row[4].strip() or code
        meaning = row[5].strip() or val_name
        applicable_when = row[6].strip() or f"当取值等于 {code} 时适用"
        unknown_policy = row[7].strip()
        entry = grouped.setdefault(domain_id, {
            "domain_id": domain_id,
            "name": domain_name,
            "bound_attribute_ids": [],
            "values": [],
            "unknown_value_policy": "",
        })
        for attr_id in bound_attrs:
            if attr_id not in entry["bound_attribute_ids"]:
                entry["bound_attribute_ids"].append(attr_id)
        if code:
            entry["values"].append({
                "code": code,
                "name": val_name,
                "meaning": meaning,
                "applicable_when": applicable_when,
                "extensions": [],
            })
        if unknown_policy and not entry["unknown_value_policy"]:
            entry["unknown_value_policy"] = unknown_policy

    domains: list[dict[str, Any]] = []
    for domain_id, entry in grouped.items():
        matched_cand = next(
            (
                c for c in vd_candidates
                if domain_id in c.get("target_ids", [])
                or set(entry["bound_attribute_ids"]) & set(c.get("target_ids", []))
            ),
            vd_candidates[0] if vd_candidates else None,
        )
        source_ids = [matched_cand["candidate_id"]] if matched_cand else []
        approval = (
            "PROJECT_OPEN" if (matched_cand and matched_cand.get("disposition") == "PROJECT_OPEN")
            else "ADOPTED_FOR_DESIGN"
        )
        domains.append({
            "domain_id": domain_id,
            "name": entry["name"],
            "bound_attribute_ids": entry["bound_attribute_ids"],
            "values": entry["values"],
            "unknown_value_policy": entry["unknown_value_policy"] or "拒绝未登记编码并登记项目开放项",
            "authority": ["EXPERT"],
            "source_ids": source_ids,
            "definition_status": "COMPLETE",
            "approval_status": approval,
            "extensions": [],
        })
    return domains


def _parse_attributes(
    section_text: str,
    object_id: str,
    baseline: dict[str, Any],
    candidates: list[dict[str, Any]],
    value_domains: list[dict[str, Any]],
    unit_fact_ids: list[str],
) -> list[dict[str, Any]]:
    tables = _parse_markdown_tables(section_text)
    if not tables:
        raise RuntimeContractError(f"EXPERT_COMPACT_ATTRIBUTE_TABLE_MISSING:{object_id}")
    _headers, rows = tables[0]
    source_by_id = {
        item["attribute_id"]: item
        for item in baseline.get("source_attributes", [])
        if item.get("attribute_id")
    }
    attr_candidates = [
        c for c in candidates
        if c.get("category") == "ATTRIBUTE" and c.get("disposition") in {"APPLIED", "PROJECT_OPEN"}
    ]
    domain_by_id = {dom["domain_id"]: dom for dom in value_domains}
    attributes: list[dict[str, Any]] = []
    for row in rows:
        if len(row) < 7:
            continue
        raw_id = row[0].strip()
        attr_ids = re.findall(r"ATTR-[A-Z0-9-]+", raw_id)
        attr_id = attr_ids[0] if attr_ids else raw_id
        name = row[1].strip()
        code = row[2].strip() or _snake_case(name, attr_id)
        cand_type = row[4].strip()
        req_raw = row[5].strip()
        req_norm = (
            _REQUIREDNESS_ALIASES.get(req_raw.upper())
            or _REQUIREDNESS_ALIASES.get(req_raw)
            or req_raw.upper()
        )
        enum_ids = list(dict.fromkeys(re.findall(r"ENUM-[A-Z0-9-]+", row[6])))
        for dom in value_domains:
            if attr_id in dom.get("bound_attribute_ids", []) and dom["domain_id"] not in enum_ids:
                enum_ids.append(dom["domain_id"])
        for enum_id in enum_ids:
            dom = domain_by_id.get(enum_id)
            if dom and attr_id not in dom["bound_attribute_ids"]:
                dom["bound_attribute_ids"].append(attr_id)

        matched_cand = next(
            (c for c in attr_candidates if c.get("target_ids") == [attr_id]),
            None,
        ) or next(
            (c for c in attr_candidates if attr_id in c.get("target_ids", [])),
            None,
        ) or (attr_candidates[0] if attr_candidates else None)
        cand_id = matched_cand["candidate_id"] if matched_cand else ""
        cand_disp = matched_cand["disposition"] if matched_cand else "APPLIED"
        cand_approval = "PROJECT_OPEN" if cand_disp == "PROJECT_OPEN" else "ADOPTED_FOR_DESIGN"
        cand_rationale = matched_cand["rationale"] if matched_cand else "专家候选补全属性类型与必填性约束。"

        src = source_by_id.get(attr_id)
        if src is not None:
            src_type = src.get("semantic_type", "SOURCE_UNSPECIFIED")
            src_req = src.get("requiredness", "SOURCE_UNSPECIFIED")
            final_type = cand_type if src_type == "SOURCE_UNSPECIFIED" else src_type
            final_req = req_norm if src_req == "SOURCE_UNSPECIFIED" else src_req
            def_status = (
                "PARTIAL"
                if cand_type in _UNSPECIFIED_MARKERS or req_norm in _UNSPECIFIED_MARKERS
                else "COMPLETE"
            )
            source_ids = list(dict.fromkeys([
                *(src.get("fact_ids") or unit_fact_ids[:1]),
                *([cand_id] if cand_id else []),
            ]))
            attributes.append({
                "attribute_id": attr_id,
                "name": name,
                "code": code,
                "semantic_type": _term(final_type, f"设计采用类型：{final_type}"),
                "requiredness": final_req,
                "authority": ["FACT", "EXPERT"],
                "source_ids": source_ids,
                "definition_status": def_status,
                "approval_status": cand_approval,
                "value_domain_ids": enum_ids,
                "source_contract": {
                    "semantic_type": src_type,
                    "requiredness": src_req,
                    "source_name": src.get("source_name"),
                    "source_locator": src.get("source_locator"),
                },
                "expert_candidate": {
                    "candidate_id": cand_id,
                    "semantic_type": _term(cand_type, cand_rationale),
                    "requiredness": req_norm,
                    "constraints": [f"{name}须符合专家类型{cand_type}与必填性{req_norm}约束"],
                    "value_domain_ids": enum_ids,
                    "rationale": cand_rationale,
                    "definition_status": def_status,
                    "approval_status": cand_approval,
                },
                "extensions": [],
            })
        else:
            attributes.append({
                "attribute_id": attr_id,
                "name": name,
                "code": code,
                "semantic_type": _term(cand_type, cand_rationale),
                "requiredness": req_norm,
                "authority": ["EXPERT"],
                "source_ids": [cand_id] if cand_id else [],
                "definition_status": "COMPLETE",
                "approval_status": cand_approval,
                "value_domain_ids": enum_ids,
                "source_contract": None,
                "expert_candidate": {
                    "candidate_id": cand_id,
                    "semantic_type": _term(cand_type, cand_rationale),
                    "requiredness": req_norm,
                    "constraints": [f"{name}须符合专家类型{cand_type}与必填性{req_norm}约束"],
                    "value_domain_ids": enum_ids,
                    "rationale": cand_rationale,
                    "definition_status": "COMPLETE",
                    "approval_status": cand_approval,
                } if cand_id else None,
                "extensions": [],
            })
    return attributes


def _parse_relationships_and_aggregates(
    section_text: str,
    object_id: str,
    candidates: list[dict[str, Any]],
    source_relationships: dict[str, dict[str, Any]],
    unit_fact_ids: list[str],
) -> tuple[dict[str, str], list[dict[str, Any]], dict[str, str], list[dict[str, Any]]]:
    bullets = _parse_bullets(section_text)
    rel_app_raw = bullets.get("关系适用性", "")
    agg_app_raw = bullets.get("聚合适用性", "")

    def parse_app(raw: str, default_status: str, default_rationale: str) -> dict[str, str]:
        if not raw:
            return {"status": default_status, "rationale": default_rationale}
        status = (
            "APPLICABLE" if "APPLICABLE" in raw.upper() and "NOT_APPLICABLE" not in raw.upper()
            else "NOT_APPLICABLE" if "NOT_APPLICABLE" in raw.upper() or "不适用" in raw
            else default_status
        )
        rationale = re.sub(r"^(?:NOT_)?APPLICABLE\s*[|｜:：\-—]*\s*", "", raw, flags=re.IGNORECASE).strip()
        return {"status": status, "rationale": rationale or default_rationale}

    rel_cands = [c["candidate_id"] for c in candidates if c.get("category") == "RELATIONSHIP" and c.get("disposition") != "NOT_APPLICABLE"]
    obj_cands = [c["candidate_id"] for c in candidates if c.get("category") == "OBJECT_NATURE" and c.get("disposition") != "NOT_APPLICABLE"]

    relationships: list[dict[str, Any]] = []
    aggregates: list[dict[str, Any]] = []
    for headers, rows in _parse_markdown_tables(section_text):
        first = headers[0] if headers else ""
        if "关系" in first or any("源对象" in h for h in headers):
            for row in rows:
                if len(row) < 11:
                    continue
                rel_id = (re.findall(r"REL-[A-Z0-9-]+", row[0]) or [row[0]])[0]
                src_rel = source_relationships.get(rel_id)
                fact_ids = src_rel.get("fact_ids", []) if src_rel else []
                authority = ["FACT", "EXPERT"] if src_rel else ["EXPERT"]
                evidence = list(dict.fromkeys([*fact_ids, *rel_cands[:1]])) or unit_fact_ids[:1]
                relationships.append({
                    "relationship_id": rel_id,
                    "name": row[1].strip() or rel_id,
                    "semantic_type": _term(row[2].strip() or "Association", "领域对象关系"),
                    "source_object_id": (re.findall(r"OBJ-[A-Z0-9-]+", row[3]) or [row[3]])[0],
                    "target_object_id": (re.findall(r"OBJ-[A-Z0-9-]+", row[4]) or [row[4]])[0],
                    "direction": _term(row[5].strip() or "SourceToTarget", "关系方向"),
                    "source_cardinality": _term(row[6].strip() or "ONE", "源端基数"),
                    "target_cardinality": _term(row[7].strip() or "ZERO_OR_MORE", "目标端基数"),
                    "ownership": _term(row[8].strip() or "SOURCE_OWNS_REFERENCE", "所有权归属"),
                    "lifecycle_dependency": row[9].strip() or "独立生命周期引用",
                    "description": row[10].strip() or row[1].strip() or rel_id,
                    "authority": authority,
                    "source_ids": evidence,
                    "definition_status": "COMPLETE",
                    "approval_status": "ADOPTED_FOR_DESIGN",
                    "normative_constraints": [],
                    "extensions": [],
                })
        elif "聚合" in first or any("聚合根" in h for h in headers):
            for row in rows:
                if len(row) < 6:
                    continue
                agg_id = (re.findall(r"AGG-[A-Z0-9-]+", row[0]) or [row[0]])[0]
                root_id = (re.findall(r"OBJ-[A-Z0-9-]+", row[2]) or [object_id])[0]
                members = list(dict.fromkeys(re.findall(r"OBJ-[A-Z0-9-]+", row[3]))) or [root_id]
                invariants = _split_list(row[4], ["聚合内保持一致性不变量"])
                policy = row[5].strip() or "跨聚合仅通过稳定业务标识引用"
                evidence = obj_cands[:1] or unit_fact_ids[:1]
                aggregates.append({
                    "aggregate_id": agg_id,
                    "name": row[1].strip() or agg_id,
                    "root_object_id": root_id,
                    "member_object_ids": members,
                    "invariants": invariants,
                    "cross_aggregate_reference_policy": policy,
                    "authority": ["EXPERT"],
                    "source_ids": evidence,
                    "definition_status": "COMPLETE",
                    "approval_status": "ADOPTED_FOR_DESIGN",
                    "extensions": [],
                })

    rel_app = parse_app(
        rel_app_raw,
        "APPLICABLE" if relationships else "NOT_APPLICABLE",
        "存在已识别对象关系" if relationships else "当前对象闭集无额外对象关系",
    )
    agg_app = parse_app(
        agg_app_raw,
        "APPLICABLE" if aggregates else "NOT_APPLICABLE",
        "存在明确聚合边界" if aggregates else "当前对象未划分独立聚合边界",
    )
    return rel_app, relationships, agg_app, aggregates


def parse_compact_domain_expert_contract(
    response: dict[str, Any], request: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Expand DOMAIN_EXPERT_COMPACT_MARKDOWN_V1 into the full Runtime Expert contract."""
    role = request.get("role")
    if role not in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}:
        return response, []
    projection = request.get("host_schema_projection", {}).get("transport_projection", {})
    if projection.get("mode") != "DOMAIN_EXPERT_COMPACT_MARKDOWN_V1":
        return response, []
    artifact = response.get("artifact")
    if not isinstance(artifact, dict):
        raise RuntimeContractError("HOST_EXPERT_COMPACT_ARTIFACT_MISSING")
    reviews = artifact.get("object_reviews")
    if not isinstance(reviews, list):
        raise RuntimeContractError("HOST_EXPERT_COMPACT_REVIEWS_MISSING")
    if reviews and all(isinstance(item, dict) and "object_definition" in item for item in reviews):
        return response, []

    expected_object_ids = list(request.get("object_ids", []))
    actual_object_ids = [item.get("object_id") for item in reviews if isinstance(item, dict)]
    if artifact.get("unit_id") != request.get("unit_id"):
        raise RuntimeContractError("DOMAIN_EXPERT_OBJECT_CLOSED_SET_MISMATCH")
    if actual_object_ids != expected_object_ids:
        raise RuntimeContractError("DOMAIN_EXPERT_REVIEW_ORDER_OR_SET_MISMATCH")

    kc = request.get("knowledge_context", {})
    baseline_by_id = {
        item["object_id"]: item for item in kc.get("objects", []) if item.get("object_id")
    }
    unit_fact_ids = [item["fact_id"] for item in kc.get("facts", []) if item.get("fact_id")]
    source_relationships = {
        item["relationship_id"]: item
        for item in kc.get("source_relationships", [])
        if item.get("relationship_id")
    }
    applicable_obligations = [
        obligation
        for standard in kc.get("standards", [])
        if standard.get("status") == "CURRENT" and standard.get("applicability") == "APPLICABLE"
        for obligation in standard.get("obligations", [])
        if obligation.get("obligation_id")
    ]

    full_reviews: list[dict[str, Any]] = []
    merged_relationships: dict[str, dict[str, Any]] = {}
    merged_aggregates: dict[str, dict[str, Any]] = {}
    rel_apps: list[dict[str, str]] = []
    agg_apps: list[dict[str, str]] = []

    for review in reviews:
        object_id = review["object_id"]
        markdown = review.get("content_markdown", "")
        if not isinstance(markdown, str) or not markdown.strip():
            raise RuntimeContractError(f"EXPERT_COMPACT_MARKDOWN_EMPTY:{object_id}")
        sections = _split_markdown_sections(markdown)
        overview = _parse_bullets(_find_section(sections, "对象概览", "概览"))
        cand_sec = _find_section(sections, "专家候选", "候选")
        vd_sec = _find_section(sections, "候选值域", "值域")
        attr_sec = _find_section(sections, "属性定义", "属性")
        rel_agg_sec = _find_section(sections, "对象关系与聚合", "关系与聚合", "对象关系")

        candidates = _parse_candidates(cand_sec, object_id, unit_fact_ids)
        declared_cand_ids = review.get("candidate_ids", [])
        if declared_cand_ids and set(declared_cand_ids) != {c["candidate_id"] for c in candidates}:
            raise RuntimeContractError(f"EXPERT_COMPACT_CANDIDATE_IDS_MISMATCH:{object_id}")

        baseline = baseline_by_id.get(object_id, {})
        value_domains = _parse_value_domains(vd_sec, object_id, candidates)
        attributes = _parse_attributes(
            attr_sec, object_id, baseline, candidates, value_domains, unit_fact_ids
        )
        rel_app, relationships, agg_app, aggregates = _parse_relationships_and_aggregates(
            rel_agg_sec, object_id, candidates, source_relationships, unit_fact_ids
        )
        rel_apps.append(rel_app)
        agg_apps.append(agg_app)
        for rel in relationships:
            merged_relationships.setdefault(rel["relationship_id"], rel)
        for agg in aggregates:
            merged_aggregates.setdefault(agg["aggregate_id"], agg)

        obj_name = overview.get("对象名称", "").strip() or baseline.get("name", object_id)
        obj_def = overview.get("定义", "").strip() or f"{obj_name}的领域业务对象定义"
        classification = overview.get("对象分类", "").strip() or "ENTITY"
        aggregate_role = overview.get("聚合角色", "").strip() or "AGGREGATE_ROOT_CANDIDATE"
        nature_cands = [
            c["candidate_id"] for c in candidates
            if c.get("category") == "OBJECT_NATURE" and c.get("disposition") != "NOT_APPLICABLE"
        ]
        obj_sources = list(dict.fromkeys([
            *(baseline.get("basis_ids") or unit_fact_ids[:1]),
            *nature_cands[:1],
        ]))
        norm_constraints = [
            {
                "obligation_id": item["obligation_id"],
                "constraint": item.get("requirement", item["obligation_id"]),
                "target_attribute_ids": [],
            }
            for item in applicable_obligations
        ]
        necessary_names = [attr["name"] for attr in attributes if attr.get("name")]
        local_write_policy = overview.get("本地写策略", "").strip() or "CONTROLLED_WRITE"
        authority_system = overview.get("权威系统", "").strip() or "CURRENT_PRODUCT"
        formation_mech = overview.get("形成机制", "").strip() or "SOURCE_IDENTIFIED"

        full_reviews.append({
            "object_id": object_id,
            "current_context_summary": overview.get("当前上下文摘要", "").strip() or obj_def,
            "business_expert_review": {
                "business_purpose": overview.get("业务目的", "").strip() or obj_def,
                "authority_boundary": overview.get("权威边界", "").strip() or f"{obj_name}由当前系统按规则维护并保留来源证据",
                "formation_mechanism": formation_mech,
                "manual_create_allowed": _parse_bool(overview.get("人工创建"), False),
                "manual_update_allowed": _parse_bool(overview.get("人工更新"), True),
                "necessary_attributes": necessary_names,
                "business_rules": _split_list(overview.get("业务规则"), ["遵循来源属性校验与必填性约束"]),
                "lifecycle": _split_list(overview.get("生命周期"), ["草稿", "有效", "停用"]),
                "exception_and_recovery": _split_list(overview.get("异常与恢复"), ["校验异常退回并人工核验恢复"]),
            },
            "architecture_expert_review": {
                "decision": (overview.get("架构决定", "ACCEPT").strip().upper() if overview.get("架构决定", "").strip().upper() in {"ACCEPT", "REJECT", "PROJECT_OPEN"} else "ACCEPT"),
                "final_object_nature": classification,
                "modeling_decision": overview.get("建模决定", "").strip() or f"围绕 {object_id} 建立统一领域模型边界",
                "local_write_policy": local_write_policy,
                "downstream_constraints": _split_list(overview.get("下游约束"), [f"无损继承 {object_id} 属性与枚举定义"]),
            },
            "object_operability_contract": {
                "object_nature": classification,
                "authority_system": authority_system,
                "formation_mechanism": formation_mech,
                "local_write_policy": local_write_policy,
                "allowed_commands": _split_list(overview.get("允许命令"), ["CREATE", "UPDATE"]),
                "forbidden_commands": _split_list(overview.get("禁止命令"), ["PHYSICAL_DELETE"]),
                "conflict_strategy": overview.get("冲突策略", "").strip() or "REJECT_STALE_WRITE",
                "target_ids": [object_id],
            },
            "object_definition": {
                "contract_version": 2,
                "object_id": object_id,
                "name": obj_name,
                "definition": obj_def,
                "classification": _term(classification, f"对象分类：{classification}"),
                "aggregate_role": _term(aggregate_role, f"聚合角色：{aggregate_role}"),
                "authority": ["FACT", "EXPERT"] if baseline.get("basis_ids") else ["EXPERT"],
                "source_ids": obj_sources,
                "attributes": attributes,
                "value_domains": value_domains,
                "normative_constraints": norm_constraints,
                "extensions": [],
            },
            "candidates": candidates,
        })

    relationships_list = list(merged_relationships.values())
    aggregates_list = list(merged_aggregates.values())
    rel_status = "APPLICABLE" if relationships_list else "NOT_APPLICABLE"
    rel_rationale = next(
        (item["rationale"] for item in rel_apps if item["status"] == rel_status and item["rationale"]),
        "存在对象关系" if relationships_list else "当前对象闭集无对象关系",
    )
    agg_status = "APPLICABLE" if aggregates_list else "NOT_APPLICABLE"
    agg_rationale = next(
        (item["rationale"] for item in agg_apps if item["status"] == agg_status and item["rationale"]),
        "存在聚合边界" if aggregates_list else "当前对象未划分独立聚合边界",
    )
    if any(
        "AGGREGATE_ROOT" in str(r["object_definition"]["aggregate_role"].get("name", "")).upper()
        for r in full_reviews
    ) and not aggregates_list:
        raise RuntimeContractError(f"EXPERT_COMPACT_AGGREGATE_TABLE_MISSING:{request['unit_id']}")

    reconciliation = copy.deepcopy(artifact.get("reconciliation", {"status": "PASS", "unresolved_candidate_ids": []}))
    runtime_schema_props = request.get("response_schema", {}).get("properties", {})
    restored = {
        "schema_version": runtime_schema_props.get("schema_version", {}).get("const", 1),
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "role": role,
        "decision": "ACCEPTED",
        "semantic_change": role == "DOMAIN_EXPERT_REWORK",
        "artifact": {
            "schema_version": 1,
            "stage": "master-prd",
            "unit_id": request["unit_id"],
            "object_ids": expected_object_ids,
            "object_reviews": full_reviews,
            "relationship_model": {
                "contract_version": 2,
                "semantic_principle": "FACT_INHERITANCE_EXPERT_EXTENSION_NORMATIVE_CONSTRAINT",
                "relationship_applicability": {"status": rel_status, "rationale": rel_rationale},
                "relationships": relationships_list,
                "aggregate_applicability": {"status": agg_status, "rationale": agg_rationale},
                "aggregate_boundaries": aggregates_list,
            },
            "reconciliation": reconciliation,
        },
    }
    return restored, [{
        "policy": "DOMAIN_EXPERT_COMPACT_MARKDOWN_PARSE_V1",
        "operation": "PARSE_COMPACT_DOMAIN_EXPERT_MARKDOWN",
        "json_pointer": "/artifact",
        "object_ids": expected_object_ids,
        "parsed_attribute_count": sum(len(r["object_definition"]["attributes"]) for r in full_reviews),
        "parsed_candidate_count": sum(len(r["candidates"]) for r in full_reviews),
    }]


def _split_evidence_ids(source_ids: list[str]) -> dict[str, list[str]]:
    return {
        "source_fact_ids": list(dict.fromkeys(i for i in source_ids if i.startswith("FACT-"))),
        "expert_candidate_ids": list(dict.fromkeys(i for i in source_ids if i.startswith("REX-"))),
        "normative_obligation_ids": list(dict.fromkeys(i for i in source_ids if i.startswith("NOBL-"))),
    }


def _extract_named_tokens_from_section(text: str, prefix: str) -> list[tuple[str, str]]:
    """Extract (ID, human_name) pairs for optional IDs mentioned in Markdown."""
    found: dict[str, str] = {}
    pattern = re.compile(rf"`?({re.escape(prefix)}-[A-Z0-9-]+)`?")
    for line in text.splitlines():
        matches = list(pattern.finditer(line))
        if not matches:
            continue
        for match in matches:
            identifier = match.group(1)
            if identifier in found:
                continue
            name = ""
            stripped = line.strip()
            if stripped.startswith("|"):
                cells = [_clean_cell(c) for c in stripped.strip("|").split("|")]
                for idx, cell in enumerate(cells):
                    if identifier in cell and idx + 1 < len(cells) and cells[idx + 1]:
                        name = cells[idx + 1]
                        break
            if not name:
                after = line[match.end():].strip(" `：:|-*（）()[]【】，,；;")
                if after:
                    name = re.split(r"[|：:\n]", after)[0].strip(" `*-—")
            found[identifier] = name[:80] if name else identifier
    return list(found.items())


def synthesize_master_semantic_manifest(
    skill_root: Path, request: dict[str, Any], artifact: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministically compile semantic_manifest from Master Author models."""
    unit_id = artifact.get("unit_id") or request["unit_id"]
    kc = request.get("knowledge_context", {})
    fact_ids = [item["fact_id"] for item in kc.get("facts", []) if item.get("fact_id")]
    valid_fact_ids = set(fact_ids)
    valid_rex_ids = {
        cand["candidate_id"]
        for contract in kc.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for cand in review.get("candidates", [])
        if cand.get("candidate_id")
    }
    valid_nobl_ids = {
        obl["obligation_id"]
        for std in kc.get("standards", [])
        if std.get("status") == "CURRENT" and std.get("applicability") == "APPLICABLE"
        for obl in std.get("obligations", [])
        if obl.get("obligation_id")
    }
    applied_rex_ids = [
        cand["candidate_id"]
        for contract in kc.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for cand in review.get("candidates", [])
        if cand.get("disposition") in {"APPLIED", "INHERITED"}
    ]
    all_rex_by_cat: dict[str, list[str]] = {}
    for contract in kc.get("expert_contracts", []):
        for review in contract.get("object_reviews", []):
            for cand in review.get("candidates", []):
                if cand.get("disposition") != "NOT_APPLICABLE":
                    all_rex_by_cat.setdefault(cand.get("category", ""), []).append(cand["candidate_id"])

    catalog = load_kind_catalog(skill_root)
    matrix = compile_edge_matrix(catalog)
    elements: list[dict[str, Any]] = []
    elements_by_id: dict[str, dict[str, Any]] = {}

    def add_element(
        identifier: str,
        kind: str,
        name: str,
        authority: list[str],
        upstream: list[str],
        source_ids: list[str] | None = None,
        knowledge_links: dict[str, list[str]] | None = None,
    ) -> dict[str, Any] | None:
        if not identifier or identifier in elements_by_id:
            return elements_by_id.get(identifier)
        filtered_upstreams: list[str] = []
        for up in upstream:
            if not up or up == identifier or up in filtered_upstreams:
                continue
            up_kind = kind_from_id(up)
            if edge_allowed(
                matrix, "master-prd", kind, up, up_kind, None, unit_id, source_is_local=True,
            ):
                filtered_upstreams.append(up)
        raw_links = knowledge_links or _split_evidence_ids(source_ids or [])
        links = {
            "source_fact_ids": [i for i in dict.fromkeys(raw_links.get("source_fact_ids", [])) if i in valid_fact_ids],
            "expert_candidate_ids": [i for i in dict.fromkeys(raw_links.get("expert_candidate_ids", [])) if i in valid_rex_ids],
            "normative_obligation_ids": [i for i in dict.fromkeys(raw_links.get("normative_obligation_ids", [])) if i in valid_nobl_ids],
        }
        if not any(links.values()):
            if fact_ids:
                links["source_fact_ids"] = [fact_ids[0]]
            elif applied_rex_ids:
                links["expert_candidate_ids"] = [applied_rex_ids[0]]
            elif valid_rex_ids:
                links["expert_candidate_ids"] = [sorted(valid_rex_ids)[0]]
        clean_auth: list[str] = []
        if links["source_fact_ids"]:
            clean_auth.append("FACT")
        if links["expert_candidate_ids"]:
            clean_auth.append("EXPERT")
        if links["normative_obligation_ids"]:
            clean_auth.append("NORMATIVE")
        if not clean_auth:
            clean_auth = ["EXPERT"]
        el = {
            "id": identifier,
            "kind": kind,
            "name": name or identifier,
            "authority": clean_auth,
            "upstream_ids": filtered_upstreams,
            "knowledge_links": links,
        }
        elements.append(el)
        elements_by_id[identifier] = el
        return el

    obj_model = artifact.get("object_model", {})
    objects = obj_model.get("objects", [])
    l4_name = (
        (objects[0].get("name") if objects else None)
        or (kc.get("objects", [{}])[0].get("name") if kc.get("objects") else None)
        or unit_id
    )
    add_element(
        unit_id, "L4", l4_name, ["FACT"], [],
        knowledge_links={
            "source_fact_ids": list(fact_ids),
            "expert_candidate_ids": [],
            "normative_obligation_ids": [],
        },
    )

    first_obj_id = objects[0]["object_id"] if objects else None
    for obj in objects:
        obj_id = obj["object_id"]
        nobl_ids = [item["obligation_id"] for item in obj.get("normative_constraints", []) if item.get("obligation_id")]
        obj_sources = list(dict.fromkeys([*obj.get("source_ids", []), *nobl_ids]))
        add_element(obj_id, "OBJ", obj["name"], obj.get("authority", ["FACT"]), [unit_id, *obj_sources], obj_sources)
        for attr in obj.get("attributes", []):
            attr_sources = list(attr.get("source_ids", []))
            cand = attr.get("expert_candidate")
            if isinstance(cand, dict) and cand.get("candidate_id"):
                attr_sources.append(cand["candidate_id"])
            add_element(attr["attribute_id"], "ATTR", attr["name"], attr.get("authority", ["EXPERT"]), [obj_id], attr_sources)
        for dom in obj.get("value_domains", []):
            add_element(dom["domain_id"], "ENUM", dom["name"], dom.get("authority", ["EXPERT"]), dom.get("bound_attribute_ids", []), dom.get("source_ids", []))

    for rel in obj_model.get("relationships", []):
        add_element(
            rel["relationship_id"], "REL", rel["name"], rel.get("authority", ["EXPERT"]),
            [rel.get("source_object_id", ""), rel.get("target_object_id", "")], rel.get("source_ids", []),
        )
    for agg in obj_model.get("aggregate_boundaries", []):
        add_element(
            agg["aggregate_id"], "AGG", agg["name"], agg.get("authority", ["EXPERT"]),
            agg.get("member_object_ids", []), agg.get("source_ids", []),
        )

    goal_model = artifact.get("goal_model", {})
    goal_ids: list[str] = []
    for goal in goal_model.get("goals", []):
        gid = goal["goal_id"]
        goal_ids.append(gid)
        ups = [s for s in goal.get("source_ids", []) if s.startswith("FACT-")] or fact_ids[:1]
        add_element(gid, "GOAL", goal["name"], goal.get("authority", ["FACT"]), ups, goal.get("source_ids", []))
    outcome_ids: list[str] = []
    for outcome in goal_model.get("outcomes", []):
        oid = outcome["outcome_id"]
        outcome_ids.append(oid)
        add_element(oid, "OUTCOME", outcome["name"], outcome.get("authority", ["EXPERT"]), [outcome.get("goal_id", "")], outcome.get("source_ids", []))
    for signal in goal_model.get("signals", []):
        add_element(signal["signal_id"], "SIGNAL", signal["name"], signal.get("authority", ["EXPERT"]), [signal.get("outcome_id", "")], signal.get("source_ids", []))

    bmodel = artifact.get("business_semantic_model", {})
    doc = artifact.get("document", "")

    caps = bmodel.get("capability", {}).get("capabilities", [])
    l5_from_caps: list[str] = []
    cap_upstreams = goal_ids[:1] or outcome_ids[:1]
    for cap in caps:
        add_element(cap["capability_id"], "CAP", cap["name"], cap.get("authority", ["EXPERT"]), cap_upstreams, cap.get("source_ids", []))
        for l5_id in cap.get("l5_ids", []):
            if l5_id not in l5_from_caps:
                l5_from_caps.append(l5_id)

    l5_section = ""
    if "## L5 分级与升级依据" in doc:
        l5_section = doc.split("## L5 分级与升级依据", 1)[1].split("\n## ", 1)[0]
    extracted_l5 = dict(_extract_named_tokens_from_section(l5_section, "L5"))
    for l5_id in l5_from_caps + list(extracted_l5):
        if l5_id not in elements_by_id:
            l5_name = extracted_l5.get(l5_id, l5_id)
            add_element(
                l5_id, "L5", l5_name, ["EXPERT"], [unit_id],
                knowledge_links={
                    "source_fact_ids": fact_ids[:1],
                    "expert_candidate_ids": applied_rex_ids[:1],
                    "normative_obligation_ids": [],
                },
            )

    roles = bmodel.get("role", {}).get("roles", [])
    role_ids: list[str] = []
    for role_item in roles:
        rid = role_item["role_id"]
        role_ids.append(rid)
        ups = [*( [first_obj_id] if first_obj_id else [] ), *[s for s in role_item.get("source_ids", []) if s.startswith("FACT-")]]
        add_element(rid, "ROLE", role_item["name"], role_item.get("authority", ["EXPERT"]), ups, role_item.get("source_ids", []))

    rules = bmodel.get("rule", {}).get("rules", [])
    rule_ids: list[str] = []
    for rule_item in rules:
        rid = rule_item["rule_id"]
        rule_ids.append(rid)
        ups = [
            *rule_item.get("applies_to_ids", []),
            *[s for s in rule_item.get("source_ids", []) if s.startswith(("FACT-", "NOBL-"))],
            *( [first_obj_id] if first_obj_id else [] ),
        ]
        add_element(rid, "RULE", rule_item["name"], rule_item.get("authority", ["EXPERT"]), ups, rule_item.get("source_ids", []))

    procs = bmodel.get("process", {}).get("processes", [])
    step_to_proc: dict[str, str] = {}
    for proc in procs:
        pid = proc["process_id"]
        for step in proc.get("main_steps", []):
            if step.get("step_id"):
                step_to_proc[step["step_id"]] = pid
        ups = [unit_id, *proc.get("participants", []), *( [first_obj_id] if first_obj_id else [] )]
        add_element(pid, "PROC", proc["name"], proc.get("authority", ["EXPERT"]), ups, proc.get("source_ids", []))

    lifecycle = bmodel.get("lifecycle", {})
    for st in lifecycle.get("states", []):
        ups = [st.get("object_id", ""), *[s for s in st.get("source_ids", []) if s.startswith("FACT-")]]
        add_element(st["state_id"], "STATE", st["name"], st.get("authority", ["EXPERT"]), ups, st.get("source_ids", []))
    for tr in lifecycle.get("transitions", []):
        ups = [tr.get("from_state_id", ""), tr.get("to_state_id", ""), tr.get("actor_role_id", "")]
        add_element(tr["transition_id"], "TRANS", tr["name"], tr.get("authority", ["EXPERT"]), ups, tr.get("source_ids", []))

    behavior = bmodel.get("behavior", {})
    for cmd in behavior.get("commands", []):
        ups = [cmd.get("actor_role_id", ""), cmd.get("target_object_id", ""), *cmd.get("precondition_rule_ids", [])]
        add_element(cmd["command_id"], "CMD", cmd["name"], cmd.get("authority", ["EXPERT"]), ups, cmd.get("source_ids", []))
    for ev in behavior.get("events", []):
        ups = [ev.get("source_command_id", ""), ev.get("subject_object_id", "")]
        add_element(ev["event_id"], "EVENT", ev["name"], ev.get("authority", ["EXPERT"]), ups, ev.get("source_ids", []))

    exc_rec = bmodel.get("exception_recovery", {})
    bexc_by_rec: dict[str, list[str]] = {}
    for exc in exc_rec.get("exceptions", []):
        if exc.get("recovery_id"):
            bexc_by_rec.setdefault(exc["recovery_id"], []).append(exc["exception_id"])
        ups = [exc.get("source_process_id", "")]
        add_element(exc["exception_id"], "BEXC", exc["name"], exc.get("authority", ["EXPERT"]), ups, exc.get("source_ids", []))
    for rec in exc_rec.get("recoveries", []):
        rec_id = rec["recovery_id"]
        ups = [*bexc_by_rec.get(rec_id, []), rec.get("manual_takeover_role_id", ""), rec.get("result_state_id", "")]
        add_element(rec_id, "RECOVERY", rec["name"], rec.get("authority", ["EXPERT"]), ups, rec.get("source_ids", []))

    for algo_id, algo_name in _extract_named_tokens_from_section(doc, "ALGO"):
        algo_rex = all_rex_by_cat.get("ALGORITHM") or applied_rex_ids[:1]
        ups = rule_ids[:1] or algo_rex[:1]
        add_element(algo_id, "ALGO", algo_name, ["EXPERT"], ups, [*fact_ids[:1], *algo_rex[:1]])
    for risk_id, risk_name in _extract_named_tokens_from_section(doc, "RISK"):
        risk_rex = all_rex_by_cat.get("RISK_REVERSIBILITY") or applied_rex_ids[:1]
        ups = fact_ids[:1] or risk_rex[:1]
        add_element(risk_id, "RISK", risk_name, ["EXPERT"], ups, [*fact_ids[:1], *risk_rex[:1]])

    # Close every APPLIED/INHERITED assertion from KNOWLEDGE_REGISTRAR.
    assertions = [
        assertion
        for stage_art in request.get("stage_artifacts", [])
        if isinstance(stage_art, dict) and stage_art.get("role") == "KNOWLEDGE_REGISTRAR"
        for assertion in stage_art.get("projection", {}).get("assertions", [])
        if isinstance(assertion, dict) and assertion.get("disposition") in {"APPLIED", "INHERITED"}
    ]
    lens_to_field = {
        "SOURCE": ("FACT", "source_fact_ids"),
        "EXPERT": ("EXPERT", "expert_candidate_ids"),
        "NORMATIVE": ("NORMATIVE", "normative_obligation_ids"),
    }
    for assertion in assertions:
        lens = assertion.get("lens")
        if lens not in lens_to_field:
            continue
        auth_tag, link_field = lens_to_field[lens]
        ordered_kinds = [k for k in assertion.get("target_kinds", []) if isinstance(k, str)]
        target_kinds = set(ordered_kinds)
        eligible = [el for el in elements if el["kind"] in target_kinds]
        if not eligible:
            continue
        covered = {
            sid for el in eligible for sid in el["knowledge_links"].get(link_field, [])
        }
        missing = [sid for sid in assertion.get("source_ids", []) if sid not in covered]
        if not missing:
            continue
        preferred = next(
            (
                group
                for kind in ordered_kinds
                for group in ([el for el in eligible if el["kind"] == kind],)
                if group
            ),
            eligible,
        )
        subjects = set(assertion.get("subject_ids", []))
        anchor = next(
            (el for el in preferred if el["id"] in subjects or set(el["upstream_ids"]) & subjects),
            preferred[0],
        )
        links = anchor["knowledge_links"]
        links[link_field] = list(dict.fromkeys([*links.get(link_field, []), *missing]))
        if auth_tag not in anchor["authority"]:
            anchor["authority"].append(auth_tag)

    # Synthesize conditional kind_applicability.
    present_by_kind: dict[str, list[dict[str, Any]]] = {}
    for el in elements:
        present_by_kind.setdefault(el["kind"], []).append(el)
    default_evidence = fact_ids[:1] or applied_rex_ids[:1]
    section_app_rationales = {
        "CAP": bmodel.get("capability", {}).get("applicability", {}).get("rationale"),
        "STATE": lifecycle.get("applicability", {}).get("rationale"),
        "TRANS": lifecycle.get("applicability", {}).get("rationale"),
        "CMD": behavior.get("applicability", {}).get("rationale"),
        "EVENT": behavior.get("applicability", {}).get("rationale"),
        "BEXC": exc_rec.get("applicability", {}).get("rationale"),
        "RECOVERY": exc_rec.get("applicability", {}).get("rationale"),
        "REL": obj_model.get("relationship_applicability", {}).get("rationale"),
        "AGG": obj_model.get("aggregate_applicability", {}).get("rationale"),
        "FIELD": "本阶段使用 ATTR 表达业务属性，不另建技术 FIELD。",
    }
    kind_applicability: list[dict[str, Any]] = []
    for kind in request.get("kind_policy", {}).get("conditional", []):
        matching = present_by_kind.get(kind, [])
        if matching:
            ev_ids = list(dict.fromkeys([
                sid
                for el in matching
                for sid in (
                    *el["knowledge_links"]["source_fact_ids"],
                    *el["knowledge_links"]["expert_candidate_ids"],
                    *el["knowledge_links"]["normative_obligation_ids"],
                )
            ]))[:8] or default_evidence
            kind_applicability.append({
                "kind": kind,
                "status": "APPLICABLE",
                "rationale": f"已为当前 L4 创作 {len(matching)} 个 {kind} 语义元素并绑定证据。",
                "evidence_ids": ev_ids,
            })
        else:
            kind_applicability.append({
                "kind": kind,
                "status": "NOT_APPLICABLE",
                "rationale": section_app_rationales.get(kind) or f"当前 L4 经核验不适用 {kind} 语义类型。",
                "evidence_ids": default_evidence,
            })

    manifest = {
        "elements": elements,
        "kind_applicability": kind_applicability,
    }
    errors = validate_schema_file(manifest, skill_root / "schemas/semantic/semantic-manifest.schema.json")
    if errors:
        raise RuntimeContractError("SYNTHESIZED_MANIFEST_SCHEMA_INVALID:" + "|".join(errors[:8]))
    return manifest, {"element_count": len(elements), "kind_applicability_count": len(kind_applicability)}
