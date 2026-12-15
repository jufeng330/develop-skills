from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from runtime import PASSING_STATUSES
from runtime.semantic_unit_engine import (
    RuntimeContractError,
    atomic_write_json,
    load_profile,
    read_json,
    record_event,
    sha256_file,
    sha256_value,
)
from runtime.trace_engine import build_trace
from runtime.gate_engine import (
    _common_artifact_errors,
    _markdown_heading_blocks,
    validate_schema_file,
)
from runtime.knowledge_engine import validate_registry_integrity
from runtime.kind_policy import load_kind_catalog, validate_stage_kind_coverage


def _record(path: str, **extra: Any) -> dict[str, Any]:
    target = Path(path)
    return {**extra, "path": str(target.resolve()), "sha256": sha256_file(target)}


def _knowledge_delivery(state: dict[str, Any]) -> dict[str, Any]:
    inherited: dict[str, Any] = {}
    for handoff in state.get("upstream_handoffs", []):
        knowledge = handoff.get("knowledge", {})
        if knowledge:
            inherited = knowledge
    baseline = state.get("source_object_baseline") or inherited.get("source_object_baseline")
    standards = state.get("standard_applicability") or inherited.get("standard_applicability")
    expert_contracts = list(inherited.get("expert_contracts", []))
    if state.get("stage") == "master-prd":
        latest_by_unit: dict[str, dict[str, Any]] = {}
        for item in state.get("stage_roles", []):
            if item["role"] in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"} and item["status"] in PASSING_STATUSES:
                latest_by_unit[item["unit_id"]] = _record(item["response_path"], unit_id=item["unit_id"])
        expert_contracts = list(latest_by_unit.values())
    registries = [
        _record(unit["knowledge_registry_path"], unit_id=unit["unit_id"], registry_sha256=unit["knowledge_registry_sha256"])
        for unit in state["units"].values()
        if unit.get("knowledge_registry_path")
    ]
    return {
        "source_object_baseline": baseline,
        "standard_applicability": standards,
        "expert_contracts": expert_contracts,
        "registries": registries,
    }


def _knowledge_trace_elements(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Materialize governance ledgers as inherited trace nodes.

    Local gates can see their request-scoped knowledge context. Assembly runs
    later and therefore must reconstruct the same typed nodes from immutable
    state records; otherwise a valid FACT/REX/NOBL edge becomes a false missing
    upstream error.
    """
    result: dict[str, dict[str, Any]] = {}

    def add(identifier: str | None, kind: str, name: str | None = None) -> None:
        if identifier:
            result[identifier] = {
                "kind": kind,
                "name": name,
                "authority": [],
                "unit_id": None,
                "inherited": True,
            }

    baseline_record = state.get("source_object_baseline")
    if baseline_record and Path(baseline_record["path"]).is_file():
        baseline = read_json(Path(baseline_record["path"]))
        for source in baseline.get("sources", []):
            add(source.get("source_id"), "SRC", source.get("name"))
        for fact in baseline.get("facts", []):
            add(fact.get("fact_id"), "FACT", fact.get("statement"))
        for gap in baseline.get("gaps", []):
            add(gap.get("gap_id"), "GAP", gap.get("statement"))
            add(gap.get("open_id"), "OPEN", gap.get("statement"))

    standards_record = state.get("standard_applicability")
    if standards_record and Path(standards_record["path"]).is_file():
        standards = read_json(Path(standards_record["path"]))
        for standard in standards.get("standards", []):
            add(standard.get("standard_id"), "NORM", standard.get("name"))
            for obligation in standard.get("obligations", []):
                add(obligation.get("obligation_id"), "NOBL", obligation.get("requirement"))

    for role in state.get("stage_roles", []):
        if role.get("role") not in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"} or role.get("status") not in PASSING_STATUSES:
            continue
        response = read_json(Path(role["response_path"]))
        for review in response.get("artifact", {}).get("object_reviews", []):
            for candidate in review.get("candidates", []):
                add(candidate.get("candidate_id"), "REX", candidate.get("recommendation"))

    for unit in state.get("units", {}).values():
        registry_path = unit.get("knowledge_registry_path")
        if not registry_path or not Path(registry_path).is_file():
            continue
        registry = read_json(Path(registry_path))
        for item in registry.get("knowledge_recommendations", []):
            add(item.get("krec_id"), "KREC", item.get("recommendation"))
        for item in registry.get("normative_projections", []):
            add(item.get("nproj_id"), "NPROJ", item.get("obligation_id"))
    return result


def _registry_error_finding_ids(registry: dict[str, Any]) -> set[str]:
    """Return the stable Local Gate finding IDs for unresolved registry errors."""
    return {
        f"FIND-LOCAL-{sha256_value(error)[:12].upper()}"
        for error in registry.get("errors", [])
    }


_MARKDOWN_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _markdown_cell(value: Any) -> str:
    text = str(value or "").replace("\n", " ").replace("|", "\\|").strip()
    return text or "—"


def _unit_title(artifact: dict[str, Any], state: dict[str, Any]) -> str:
    unit_id = artifact["unit_id"]
    candidates = list(artifact.get("semantic_manifest", {}).get("elements", []))
    external = state.get("external_elements", {}).get(unit_id)
    if isinstance(external, dict):
        candidates.append({"id": unit_id, **external})
    match = next((item for item in candidates if item.get("id") == unit_id and item.get("name")), None)
    return f"{unit_id} {match['name']}" if match else unit_id


def _render_unit_document(artifact: dict[str, Any], state: dict[str, Any]) -> str:
    """Nest one Agent document under a deterministic stage/unit hierarchy.

    Agent documents historically mixed an optional unit H1 with H1/H2 section
    headings.  Concatenating them below the stage H1 produced malformed output
    and could make the first unit visually disappear.  Assembly owns document
    hierarchy, so it strips only a proven unit-title H1 and shifts every other
    heading below the generated H2 without changing prose.
    """
    document = artifact["document"].strip()
    lines = document.splitlines()
    title = _unit_title(artifact, state)
    unit_id = artifact["unit_id"]
    first_content = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first_content is not None:
        match = _MARKDOWN_HEADING.fullmatch(lines[first_content].strip())
        if match and len(match.group(1)) == 1 and (
            unit_id in match.group(2) or match.group(2).strip() == title
        ):
            title = match.group(2).strip()
            del lines[first_content]
    levels = [len(match.group(1)) for line in lines if (match := _MARKDOWN_HEADING.fullmatch(line.strip()))]
    shift = max(0, 3 - min(levels)) if levels else 0
    rendered: list[str] = [f"## {title}", ""]
    for line in lines:
        match = _MARKDOWN_HEADING.fullmatch(line.strip())
        if match:
            level = min(6, len(match.group(1)) + shift)
            rendered.append(f"{'#' * level} {match.group(2)}")
        else:
            rendered.append(line)
    return "\n".join(rendered).rstrip()


def _semantic_rows(elements: list[dict[str, Any]]) -> str:
    lines = ["| Stable ID | 名称/定义 | 上游 | 权威 |", "|---|---|---|---|"]
    for item in sorted(elements, key=lambda value: value.get("id", "")):
        upstream = ", ".join(f"`{value}`" for value in item.get("upstream_ids", [])) or "—"
        authority = ", ".join(item.get("authority", [])) or "—"
        lines.append(
            f"| `{_markdown_cell(item.get('id'))}` | {_markdown_cell(item.get('name'))} | {upstream} | {_markdown_cell(authority)} |"
        )
    return "\n".join(lines)


def _assembly_source_units(state: dict[str, Any], target_unit_id: str) -> set[str]:
    scope_map = state.get("scope_map") or {}
    mappings = [
        item for item in scope_map.get("mappings", [])
        if item.get("target_unit_id") == target_unit_id
    ]
    if len(mappings) > 1:
        raise RuntimeContractError(f"ASSEMBLY_SCOPE_MAP_DUPLICATE_TARGET:{target_unit_id}")
    source_units = {target_unit_id}
    if mappings:
        source_units.update(
            item["unit_id"] for item in mappings[0].get("upstream", []) if item.get("unit_id")
        )
    return source_units


def _render_semantic_appendix(
    artifacts: list[dict[str, Any]], profile: dict[str, Any], state: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    projection = profile.get("assembly_projection", {})
    if not projection.get("semantic_appendix", False):
        return "", {"enabled": False, "local_elements": 0, "inherited_elements": 0}
    inherited_kinds = set(profile.get("kind_policy", {}).get("inherited_required", []))
    inherited_kinds.update(projection.get("additional_inherited_kinds", []))
    external = state.get("external_elements", {})
    lines = ["## 确定性语义附录", "", "本附录由 Runtime 从已验收 Semantic Manifest 与正式 Handoff 确定性投影，不新增业务语义。"]
    local_count = 0
    inherited_count = 0
    for artifact in artifacts:
        unit_id = artifact["unit_id"]
        source_units = _assembly_source_units(state, unit_id)
        local = list(artifact.get("semantic_manifest", {}).get("elements", []))
        inherited = [
            {"id": identifier, **item}
            for identifier, item in external.items()
            if item.get("kind") in inherited_kinds and item.get("unit_id") in source_units
        ]
        local_count += len(local)
        inherited_count += len(inherited)
        lines.extend(["", f"### {_unit_title(artifact, state)}"])
        for title, values in (("本阶段定义", local), ("继承语义基线", inherited)):
            lines.extend(["", f"#### {title}"])
            if not values:
                lines.extend(["", "- 无。"])
                continue
            by_kind: dict[str, list[dict[str, Any]]] = {}
            for item in values:
                by_kind.setdefault(item.get("kind", "UNKNOWN"), []).append(item)
            for kind in sorted(by_kind):
                lines.extend(["", f"##### {kind}", "", _semantic_rows(by_kind[kind])])
    return "\n".join(lines).rstrip(), {
        "enabled": True,
        "local_elements": local_count,
        "inherited_elements": inherited_count,
        "inherited_kinds": sorted(inherited_kinds),
        "additional_inherited_kinds": sorted(set(projection.get("additional_inherited_kinds", []))),
    }


def _finalizer_document(state: dict[str, Any], expected_role: str) -> tuple[str, str]:
    matches = [
        item for item in state.get("stage_roles", [])
        if item.get("role") == expected_role
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"STAGE_FINALIZER_CARDINALITY_INVALID:{expected_role}:{len(matches)}")
    role = matches[0]
    if role.get("status") not in PASSING_STATUSES or not role.get("response_path"):
        raise RuntimeContractError(f"STAGE_FINALIZER_NOT_PASSED:{expected_role}")
    path = Path(role["response_path"])
    if not path.is_file():
        raise RuntimeContractError(f"STAGE_FINALIZER_RESPONSE_MISSING:{expected_role}")
    response = read_json(path)
    document = response.get("artifact", {}).get("document")
    if not isinstance(document, str) or not document.strip():
        raise RuntimeContractError(f"STAGE_FINALIZER_DOCUMENT_MISSING:{expected_role}")
    return document.strip(), sha256_file(path)


def _master_hierarchy_facts(baseline: dict[str, Any]) -> tuple[list[dict[str, Any]], tuple[str, str, str]]:
    """Resolve a frozen hierarchy; SCOPE slash locators require explicit L3/L4 markers."""
    hierarchy_facts: list[dict[str, Any]] = []
    paths: list[tuple[str, str, str]] = []
    for fact in baseline.get("facts", []):
        category = fact.get("category")
        locator = str(fact.get("source_locator", ""))
        if category in {"SCOPE_HIERARCHY", "层级与范围", "层级确认"} and ">" in locator:
            parts = [part.strip() for part in locator.split(">")]
            if len(parts) < 3:
                continue
        elif category in {"SCOPE", "SCOPE_HIERARCHY", "层级与范围", "层级确认"}:
            parts = [part.strip() for part in locator.split("/")]
            if len(parts) < 4 or not re.match(r"^\[L3\]\s*\S", parts[2]) or not re.match(r"^L4\s*:\s*\S", parts[3]):
                continue
        else:
            continue
        names = tuple(
            re.sub(r"^(?:§\S+|\d+(?:\.\d+)*\.?|\[L\d+\])\s*", "", part).strip()
            for part in parts[:3]
        )
        if not all(names):
            continue
        hierarchy_facts.append(fact)
        paths.append(names)
    if not hierarchy_facts:
        raise RuntimeContractError("MASTER_STAGE_ANCHOR_SOURCE_HIERARCHY_MISSING")
    if len(set(paths)) != 1:
        raise RuntimeContractError("MASTER_STAGE_ANCHOR_SOURCE_HIERARCHY_AMBIGUOUS")
    return hierarchy_facts, paths[0]


def _master_stage_anchor_artifact(
    session_dir: Path, state: dict[str, Any], artifacts: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Materialize source-declared L1-L3/TERM anchors owned by the stage, not an L4."""
    present = {
        item.get("kind")
        for artifact in artifacts
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
    }
    missing = {"TERM", "L1", "L2", "L3"} - present
    if not missing:
        return None
    baseline_record = state.get("source_object_baseline") or {}
    baseline_path = Path(str(baseline_record.get("path", "")))
    if not baseline_path.is_file() or sha256_file(baseline_path) != baseline_record.get("sha256"):
        raise RuntimeContractError("MASTER_STAGE_ANCHOR_BASELINE_INVALID")
    baseline = read_json(baseline_path)
    hierarchy_facts, (l1_name, l2_name, l3_name) = _master_hierarchy_facts(baseline)
    fact_ids = sorted({item["fact_id"] for item in hierarchy_facts})
    source_ids = sorted({item["source_id"] for item in hierarchy_facts})
    l3_ids = sorted({
        capability.get("parent_capability_id")
        for artifact in artifacts
        for capability in artifact.get("business_semantic_model", {}).get("capability", {}).get("capabilities", [])
        if str(capability.get("parent_capability_id", "")).startswith("L3-")
    })
    if len(l3_ids) > 1:
        raise RuntimeContractError(f"MASTER_STAGE_ANCHOR_L3_ID_NOT_UNIQUE:{len(l3_ids)}")
    l1_id = f"L1-{sha256_value({'name': l1_name})[:12].upper()}"
    l2_id = f"L2-{sha256_value({'parent': l1_id, 'name': l2_name})[:12].upper()}"
    l3_id = l3_ids[0] if l3_ids else f"L3-{sha256_value({'parent': l2_id, 'name': l3_name})[:12].upper()}"
    term_id = f"TERM-{sha256_value({'name': l3_name})[:12].upper()}"

    def element(identifier: str, kind: str, name: str, upstream: list[str]) -> dict[str, Any]:
        return {
            "id": identifier, "kind": kind, "name": name,
            "authority": ["FACT"], "upstream_ids": upstream,
            "knowledge_links": {
                "source_fact_ids": fact_ids,
                "expert_candidate_ids": [],
                "normative_obligation_ids": [],
            },
        }

    anchors = [
        element(term_id, "TERM", l3_name, [fact_ids[0]]),
        element(l1_id, "L1", l1_name, [source_ids[0]]),
        element(l2_id, "L2", l2_name, [l1_id]),
        element(l3_id, "L3", l3_name, [l2_id]),
    ]
    artifact = {
        "unit_id": "__stage__",
        "document": "\n".join(f"{item['id']} {item['name']}" for item in anchors),
        "sections": [],
        "semantic_manifest": {"elements": anchors, "kind_applicability": []},
    }
    path = session_dir / "stage-artifacts" / "master-stage-semantic-anchors.json"
    atomic_write_json(path, artifact)
    state["master_stage_semantic_anchors"] = {
        "path": str(path.resolve()),
        "sha256": sha256_file(path),
        "value_sha256": sha256_value(artifact),
        "source_baseline_sha256": baseline_record["sha256"],
    }
    record_event(state, "MASTER_STAGE_SEMANTIC_ANCHORS_MATERIALIZED", {
        **state["master_stage_semantic_anchors"],
        "element_ids": [item["id"] for item in anchors],
    })
    return artifact


def _master_index_table(elements: list[dict[str, Any]]) -> str:
    if not elements:
        return "- 无。"
    lines = ["| Stable ID | 类型 | 名称/定义 | 所属 L4 | 来源 |", "|---|---|---|---|---|"]
    for item in sorted(elements, key=lambda value: (value.get("kind", ""), value.get("id", ""))):
        sources = ", ".join(f"`{value}`" for value in item.get("source_ids", [])) or "—"
        lines.append(
            f"| `{_markdown_cell(item.get('id'))}` | {_markdown_cell(item.get('kind'))} | "
            f"{_markdown_cell(item.get('name'))} | `{_markdown_cell(item.get('_unit_id'))}` | {sources} |"
        )
    return "\n".join(lines)


def _render_master_object_models(artifacts: list[dict[str, Any]]) -> str:
    """Render every accepted object attribute/value without semantic summarization."""
    lines: list[str] = []
    seen_objects: set[str] = set()
    for artifact in artifacts:
        model = artifact.get("object_model")
        if not isinstance(model, dict):
            raise RuntimeContractError(
                f"MASTER_ASSEMBLY_OBJECT_MODEL_MISSING:{artifact.get('unit_id')}"
            )
        for item in model.get("objects", []):
            object_id = item.get("object_id")
            if object_id in seen_objects:
                raise RuntimeContractError(f"MASTER_ASSEMBLY_OBJECT_DUPLICATE:{object_id}")
            seen_objects.add(object_id)
            classification = item.get("classification", {}).get("name")
            aggregate_role = item.get("aggregate_role", {}).get("name")
            lines.extend([
                f"### `{_markdown_cell(object_id)}` {_markdown_cell(item.get('name'))}",
                "",
                f"- 定义：{_markdown_cell(item.get('definition'))}",
                f"- 对象分类：`{_markdown_cell(classification)}`",
                f"- 聚合角色：`{_markdown_cell(aggregate_role)}`",
                f"- 权威：{_markdown_cell(', '.join(item.get('authority', [])))}",
                f"- 来源：{_markdown_cell(', '.join(item.get('source_ids', [])))}",
                "",
                "#### 属性明细",
                "",
                "| 属性标识 | 业务名称 | 英文标识 | 来源类型 | 专家候选类型 | 必填性建议 | 候选值域/代码表 |",
                "|---|---|---|---|---|---|---|",
            ])
            for attribute in item.get("attributes", []):
                source_contract = attribute.get("source_contract") or {}
                candidate = attribute.get("expert_candidate") or {}
                source_type = source_contract.get("semantic_type") or attribute.get("semantic_type", {}).get("name")
                candidate_type = candidate.get("semantic_type", {}).get("name") or attribute.get("semantic_type", {}).get("name")
                requiredness = candidate.get("requiredness") or attribute.get("requiredness")
                candidate_domains = candidate.get("value_domain_ids", []) or attribute.get("value_domain_ids", [])
                domain_text = ", ".join(candidate_domains) or "不适用（开放类型）"
                lines.append(
                    f"| `{_markdown_cell(attribute.get('attribute_id'))}` | {_markdown_cell(attribute.get('name'))} | "
                    f"`{_markdown_cell(attribute.get('code'))}` | `{_markdown_cell(source_type)}` | "
                    f"`{_markdown_cell(candidate_type)}` | {_markdown_cell(requiredness)} | "
                    f"{_markdown_cell(domain_text)} |"
                )
            lines.extend(["", "#### 有限值域明细", ""])
            domains = item.get("value_domains", [])
            if not domains:
                lines.append("- 本对象没有声明有限值域；不据此否定开放专业类型。")
            for domain in domains:
                lines.extend([
                    f"##### `{_markdown_cell(domain.get('domain_id'))}` {_markdown_cell(domain.get('name'))}",
                    "",
                    f"- 绑定属性：{_markdown_cell(', '.join(domain.get('bound_attribute_ids', [])))}",
                    f"- 未知值策略：{_markdown_cell(domain.get('unknown_value_policy'))}",
                    f"- 状态：{_markdown_cell(domain.get('definition_status'))} / {_markdown_cell(domain.get('approval_status'))}",
                    "",
                    "| 代码 | 名称 | 含义 | 适用条件 |",
                    "|---|---|---|---|",
                ])
                for value in domain.get("values", []):
                    lines.append(
                        f"| `{_markdown_cell(value.get('code'))}` | {_markdown_cell(value.get('name'))} | "
                        f"{_markdown_cell(value.get('meaning'))} | {_markdown_cell(value.get('applicable_when'))} |"
                    )
            lines.append("")
        lines.extend(["### 对象关系、基数与所有权", ""])
        relationships = model.get("relationships", [])
        if not relationships:
            applicability = model.get("relationship_applicability", {})
            lines.append(
                f"- { _markdown_cell(applicability.get('status')) }："
                f"{ _markdown_cell(applicability.get('rationale')) }"
            )
        else:
            lines.extend([
                "| 关系 ID | 名称 | 类型 | 源对象 | 源基数 | 目标对象 | 目标基数 | 方向 | 所有权 | 生命周期依赖 | 状态 |",
                "|---|---|---|---|---|---|---|---|---|---|---|",
            ])
            for relationship in relationships:
                lines.append(
                    f"| `{_markdown_cell(relationship.get('relationship_id'))}` | "
                    f"{_markdown_cell(relationship.get('name'))} | "
                    f"{_markdown_cell(relationship.get('semantic_type', {}).get('name'))} | "
                    f"`{_markdown_cell(relationship.get('source_object_id'))}` | "
                    f"{_markdown_cell(relationship.get('source_cardinality', {}).get('name'))} | "
                    f"`{_markdown_cell(relationship.get('target_object_id'))}` | "
                    f"{_markdown_cell(relationship.get('target_cardinality', {}).get('name'))} | "
                    f"{_markdown_cell(relationship.get('direction', {}).get('name'))} | "
                    f"{_markdown_cell(relationship.get('ownership', {}).get('name'))} | "
                    f"{_markdown_cell(relationship.get('lifecycle_dependency'))} | "
                    f"{_markdown_cell(relationship.get('definition_status'))} / "
                    f"{_markdown_cell(relationship.get('approval_status'))} |"
                )
        lines.extend(["", "### 聚合边界与不变量", ""])
        aggregates = model.get("aggregate_boundaries", [])
        if not aggregates:
            applicability = model.get("aggregate_applicability", {})
            lines.append(
                f"- { _markdown_cell(applicability.get('status')) }："
                f"{ _markdown_cell(applicability.get('rationale')) }"
            )
        for aggregate in aggregates:
            lines.extend([
                f"#### `{_markdown_cell(aggregate.get('aggregate_id'))}` {_markdown_cell(aggregate.get('name'))}",
                "",
                f"- 聚合根：`{_markdown_cell(aggregate.get('root_object_id'))}`",
                f"- 成员：{_markdown_cell(', '.join(aggregate.get('member_object_ids', [])))}",
                f"- 跨聚合引用策略：{_markdown_cell(aggregate.get('cross_aggregate_reference_policy'))}",
                f"- 状态：{_markdown_cell(aggregate.get('definition_status'))} / {_markdown_cell(aggregate.get('approval_status'))}",
                "- 不变量：",
            ])
            lines.extend(f"  - {_markdown_cell(value)}" for value in aggregate.get("invariants", []))
        lines.append("")
    rendered = "\n".join(lines).rstrip() or "- 无。"
    for artifact in artifacts:
        for item in artifact.get("object_model", {}).get("objects", []):
            required_tokens = [item.get("object_id")]
            required_tokens.extend(attribute.get("attribute_id") for attribute in item.get("attributes", []))
            required_tokens.extend(domain.get("domain_id") for domain in item.get("value_domains", []))
            if any(token not in rendered for token in required_tokens if token):
                raise RuntimeContractError(
                    f"MASTER_ASSEMBLY_OBJECT_MODEL_LOSS:{artifact.get('unit_id')}"
                )
        model = artifact.get("object_model", {})
        relation_tokens = [
            item.get("relationship_id") for item in model.get("relationships", [])
        ]
        aggregate_tokens = [
            item.get("aggregate_id") for item in model.get("aggregate_boundaries", [])
        ]
        if any(token not in rendered for token in relation_tokens + aggregate_tokens if token):
            raise RuntimeContractError(
                f"MASTER_ASSEMBLY_RELATIONSHIP_MODEL_LOSS:{artifact.get('unit_id')}"
            )
    return rendered


def _render_master_goal_models(artifacts: list[dict[str, Any]]) -> str:
    """Render goal→outcome→signal chains without reducing measurable details."""
    lines: list[str] = []
    seen: set[str] = set()
    for artifact in artifacts:
        model = artifact.get("goal_model")
        if not isinstance(model, dict):
            raise RuntimeContractError(f"MASTER_ASSEMBLY_GOAL_MODEL_MISSING:{artifact.get('unit_id')}")
        if not model.get("goals"):
            applicability = model.get("applicability", {})
            lines.append(f"- `{_markdown_cell(artifact.get('unit_id'))}`：{_markdown_cell(applicability.get('status'))}；{_markdown_cell(applicability.get('rationale'))}")
            continue
        outcomes_by_goal: dict[str, list[dict[str, Any]]] = {}
        for outcome in model.get("outcomes", []):
            outcomes_by_goal.setdefault(outcome.get("goal_id"), []).append(outcome)
        signals_by_outcome: dict[str, list[dict[str, Any]]] = {}
        for signal in model.get("signals", []):
            signals_by_outcome.setdefault(signal.get("outcome_id"), []).append(signal)
        for goal in model.get("goals", []):
            goal_id = goal.get("goal_id")
            if goal_id in seen:
                raise RuntimeContractError(f"MASTER_ASSEMBLY_GOAL_DUPLICATE:{goal_id}")
            seen.add(goal_id)
            lines.extend([
                f"### `{_markdown_cell(goal_id)}` {_markdown_cell(goal.get('name'))}", "",
                f"- 待解决问题：{_markdown_cell(goal.get('problem'))}",
                f"- 受益者：{_markdown_cell(', '.join(goal.get('beneficiaries', [])))}",
                f"- 期望改变：{_markdown_cell(goal.get('desired_change'))}",
                f"- 边界：{_markdown_cell(goal.get('boundary'))}", "",
            ])
            for outcome in outcomes_by_goal.get(goal_id, []):
                outcome_id = outcome.get("outcome_id")
                lines.extend([
                    f"#### `{_markdown_cell(outcome_id)}` {_markdown_cell(outcome.get('name'))}", "",
                    f"- 结果定义：{_markdown_cell(outcome.get('definition'))}",
                    f"- 成功条件：{_markdown_cell(outcome.get('success_condition'))}",
                    f"- 时间范围：{_markdown_cell(outcome.get('time_horizon'))}", "",
                    "| 信号 ID | 名称 | 指标类型 | 指标定义 | 测量方法 | 单位 | 方向 | 基线 | 目标 | 周期 | 可证伪条件 |",
                    "|---|---|---|---|---|---|---|---|---|---|---|",
                ])
                for signal in signals_by_outcome.get(outcome_id, []):
                    lines.append(
                        f"| `{_markdown_cell(signal.get('signal_id'))}` | {_markdown_cell(signal.get('name'))} | "
                        f"{_markdown_cell(signal.get('metric_type', {}).get('name'))} | {_markdown_cell(signal.get('metric_definition'))} | "
                        f"{_markdown_cell(signal.get('measurement_method'))} | {_markdown_cell(signal.get('unit'))} | "
                        f"{_markdown_cell(signal.get('direction'))} | {_markdown_cell(signal.get('baseline'))} | "
                        f"{_markdown_cell(signal.get('target'))} | {_markdown_cell(signal.get('measurement_period'))} | "
                        f"{_markdown_cell(signal.get('falsification_condition'))} |"
                    )
                lines.append("")
    rendered = "\n".join(lines).rstrip() or "- 无。"
    for artifact in artifacts:
        model = artifact.get("goal_model", {})
        ids = [item.get("goal_id") for item in model.get("goals", [])]
        ids.extend(item.get("outcome_id") for item in model.get("outcomes", []))
        ids.extend(item.get("signal_id") for item in model.get("signals", []))
        if any(identifier not in rendered for identifier in ids if identifier):
            raise RuntimeContractError(f"MASTER_ASSEMBLY_GOAL_MODEL_LOSS:{artifact.get('unit_id')}")
    return rendered


def _render_business_semantic_models(artifacts: list[dict[str, Any]]) -> str:
    """Losslessly render all typed business semantic objects."""
    specifications = [
        ("业务能力与功能边界", "capability", [("capabilities", "capability_id")]),
        ("业务参与者、角色与权限范围", "role", [("roles", "role_id")]),
        ("业务规则与决策合同", "rule", [("rules", "rule_id")]),
        ("业务流程、分支与恢复入口", "process", [("processes", "process_id")]),
        ("状态与生命周期迁移", "lifecycle", [("states", "state_id"), ("transitions", "transition_id")]),
        ("业务命令与领域事件", "behavior", [("commands", "command_id"), ("events", "event_id")]),
        ("业务异常与恢复合同", "exception_recovery", [("exceptions", "exception_id"), ("recoveries", "recovery_id")]),
    ]
    lines: list[str] = []
    all_ids: list[str] = []
    for title, section_name, collections in specifications:
        lines.extend([f"## {title}", ""])
        section_has_items = False
        for artifact in artifacts:
            model = artifact.get("business_semantic_model")
            if not isinstance(model, dict):
                raise RuntimeContractError(f"MASTER_ASSEMBLY_BUSINESS_MODEL_MISSING:{artifact.get('unit_id')}")
            section = model.get(section_name, {})
            for collection_name, id_key in collections:
                for item in section.get(collection_name, []):
                    section_has_items = True
                    identifier = item.get(id_key)
                    all_ids.append(identifier)
                    lines.extend([
                        f"### `{_markdown_cell(identifier)}` {_markdown_cell(item.get('name'))}", "",
                        "| 合同字段 | 结构化值 |", "|---|---|",
                    ])
                    for key, value in item.items():
                        if key in {id_key, "name"}:
                            continue
                        rendered_value = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list, bool)) else str(value)
                        lines.append(f"| `{_markdown_cell(key)}` | {_markdown_cell(rendered_value)} |")
                    lines.append("")
        if not section_has_items:
            rationales = []
            for artifact in artifacts:
                section = artifact.get("business_semantic_model", {}).get(section_name, {})
                applicability = section.get("applicability", {})
                rationales.append(
                    f"`{artifact.get('unit_id')}`={applicability.get('status')}：{applicability.get('rationale')}"
                )
            lines.append("- " + "；".join(rationales))
            lines.append("")
    rendered = "\n".join(lines).rstrip()
    if any(identifier not in rendered for identifier in all_ids if identifier):
        raise RuntimeContractError("MASTER_ASSEMBLY_BUSINESS_SEMANTIC_MODEL_LOSS")
    return rendered


def _render_master_indexes(artifacts: list[dict[str, Any]], state: dict[str, Any]) -> str:
    elements = [
        {**item, "_unit_id": artifact.get("unit_id")}
        for artifact in artifacts
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
    ]
    domain = [item for item in elements if item.get("kind") in {"OBJ", "ATTR", "FIELD", "ENUM", "REL", "STATE", "TRANS", "CAP"}]
    rules = [item for item in elements if item.get("kind") in {"RULE", "ALGO"}]
    levels = [item for item in elements if item.get("kind") in {"L1", "L2", "L3", "L4", "L5"}]
    risks = [item for item in elements if item.get("kind") == "RISK"]
    debt_lines = [
        f"| `{_markdown_cell(item.get('debt_id'))}` | {_markdown_cell(item.get('scope'))} | "
        f"{_markdown_cell(item.get('status'))} | {_markdown_cell(item.get('reason') or item.get('resolution'))} |"
        for item in state.get("stage_debt", [])
    ]
    risk_text = _master_index_table(risks)
    if debt_lines:
        risk_text += "\n\n### 阶段债务\n\n| 债务 ID | 范围 | 状态 | 原因/关闭依据 |\n|---|---|---|---|\n" + "\n".join(debt_lines)
    baseline_record = state.get("source_object_baseline")
    sources: list[dict[str, Any]] = []
    if baseline_record:
        path = Path(baseline_record.get("path", ""))
        if not path.is_file() or sha256_file(path) != baseline_record.get("sha256"):
            raise RuntimeContractError("MASTER_SOURCE_BASELINE_HASH_DRIFT")
        sources = read_json(path).get("sources", [])
    source_lines = ["| 来源 ID | 名称 | 文件哈希 |", "|---|---|---|"]
    for item in sorted(sources, key=lambda value: value.get("source_id", "")):
        source_lines.append(
            f"| `{_markdown_cell(item.get('source_id'))}` | {_markdown_cell(item.get('name'))} | "
            f"`{_markdown_cell(item.get('sha256'))}` |"
        )
    if len(source_lines) == 2:
        source_lines.append("| — | 无独立来源记录 | — |")
    return "\n\n".join([
        "## 业务目标、结果与可观察信号\n\n" + _render_master_goal_models(artifacts),
        "## 领域模型与对象注册表\n\n" + _master_index_table(domain)
        + "\n\n" + _render_master_object_models(artifacts),
        "## 业务规则注册表\n\n" + _master_index_table(rules),
        "## L5 分级与执行账本\n\n" + _master_index_table(levels),
        "## 风险与债务注册表\n\n" + risk_text,
        "## 来源索引\n\n" + "\n".join(source_lines),
        _render_business_semantic_models(artifacts),
    ])


def _validate_stage_assembly(document: str, profile: dict[str, Any]) -> None:
    headings = [
        match.group(2).strip()
        for line in document.splitlines()
        if (match := _MARKDOWN_HEADING.fullmatch(line.strip())) and len(match.group(1)) == 2
    ]
    missing = [item for item in profile.get("assembly_required_sections", []) if item not in headings]
    if missing:
        raise RuntimeContractError("STAGE_ASSEMBLY_SECTION_MISSING:" + ",".join(missing))
    forbidden = set(profile.get("forbidden_master_headings", []))
    conflicts = sorted(forbidden & set(headings))
    if conflicts:
        raise RuntimeContractError("STAGE_ASSEMBLY_FORBIDDEN_HEADING:" + ",".join(conflicts))
    blocks = _markdown_heading_blocks(document)
    semantic_contract = profile.get("_semantic_requirement_contract", {})
    for requirement in semantic_contract.get("requirements", []):
        requirement_id = requirement["requirement_id"]
        heading = requirement["assembly_heading"]
        matches = [
            item for item in blocks
            if item["level"] == 2 and item["title"] == heading
        ]
        if len(matches) != 1:
            raise RuntimeContractError(
                f"STAGE_ASSEMBLY_SEMANTIC_REQUIREMENT_CARDINALITY_INVALID:"
                f"{requirement_id}:{heading}:{len(matches)}"
            )
        if not matches[0]["body"].strip():
            raise RuntimeContractError(
                f"STAGE_ASSEMBLY_SEMANTIC_REQUIREMENT_EMPTY:{requirement_id}:{heading}"
            )
    minimum = profile.get("quality_contract", {}).get(
        "minimum_finalizer_section_chars", 40
    )
    for section in profile.get("finalizer_required_sections", []):
        matches = [
            item for item in blocks
            if item["level"] == 2 and item["title"] == section
        ]
        if len(matches) != 1:
            raise RuntimeContractError(
                f"STAGE_ASSEMBLY_SECTION_CARDINALITY_INVALID:{section}:{len(matches)}"
            )
        if len(matches[0]["body"]) < minimum:
            raise RuntimeContractError(
                f"STAGE_ASSEMBLY_SECTION_CONTENT_TOO_SHORT:{section}:{minimum}"
            )


def _validate_unit_section_assembly(
    artifacts: list[dict[str, Any]], profile: dict[str, Any]
) -> None:
    """Fail closed if an accepted unit cannot be losslessly assembled.

    Gate evidence remains authoritative, but assembly independently rechecks
    every required H2 section to catch stale or manually altered artifacts
    before a formal delivery is written. H3 is readability-only at this layer.
    """
    structural_codes = {
        "REQUIRED_SECTION_MISSING",
        "DOCUMENT_SECTION_HEADING_MISSING",
        "DOCUMENT_SECTION_HEADING_DUPLICATE",
        "DOCUMENT_SECTION_CONTENT_TOO_SHORT",
    }
    for artifact in artifacts:
        errors = [
            item for item in _common_artifact_errors(
                artifact, profile, artifact.get("unit_id", "")
            )
            if item.get("code") in structural_codes
        ]
        if errors:
            raise RuntimeContractError(
                f"STAGE_ASSEMBLY_UNIT_SECTION_INVALID:{artifact.get('unit_id')}:"
                + ",".join(sorted({item['code'] for item in errors}))
            )


def render_stage_document(
    template: str, artifacts: list[dict[str, Any]], trace: dict[str, Any], profile: dict[str, Any], state: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Render the formal Markdown and return its deterministic projection receipt."""
    _validate_unit_section_assembly(artifacts, profile)
    if template.count("{{UNITS}}") != 1 or template.count("{{TRACE}}") != 1:
        raise RuntimeContractError("TEMPLATE_ASSEMBLY_SLOT_INVALID")
    units = "\n\n".join(_render_unit_document(artifact, state) for artifact in artifacts)
    appendix, receipt = _render_semantic_appendix(artifacts, profile, state)
    trace_text = "\n".join(
        f"- `{edge['from']}` → `{edge['to']}`" for edge in trace["edges"]
    ) or "- 本阶段无上游边。"
    finalizer_sha256 = None
    finalizer_role = (
        "MASTER_PRD_FINALIZER"
        if profile.get("stage") == "master-prd"
        else "STAGE_FINALIZER"
        if "STAGE_FINALIZER" in profile.get("post_roles", [])
        else None
    )
    if finalizer_role:
        required_slots = ("{{FINALIZER}}", "{{MASTER_INDEXES}}", "{{SEMANTIC_APPENDIX}}")
        if profile.get("stage") != "master-prd":
            required_slots = ("{{FINALIZER}}", "{{SEMANTIC_APPENDIX}}")
        if any(template.count(slot) != 1 for slot in required_slots):
            raise RuntimeContractError("STAGE_TEMPLATE_ASSEMBLY_SLOT_INVALID")
        finalizer, finalizer_sha256 = _finalizer_document(state, finalizer_role)
        document = (
            template.replace("{{FINALIZER}}", finalizer)
            .replace("{{UNITS}}", units.rstrip())
            .replace("{{SEMANTIC_APPENDIX}}", appendix)
            .replace("{{TRACE}}", trace_text)
        )
        if profile.get("stage") == "master-prd":
            document = document.replace("{{MASTER_INDEXES}}", _render_master_indexes(artifacts, state))
        _validate_stage_assembly(document, profile)
    else:
        if appendix:
            units = f"{units}\n\n{appendix}"
        document = template.replace("{{UNITS}}", units.rstrip()).replace("{{TRACE}}", trace_text)
    return document.rstrip() + "\n", {
        **receipt,
        "unit_heading_normalization": True,
        "unit_count": len(artifacts),
        "finalizer_response_sha256": finalizer_sha256,
    }


def _validate_knowledge_registry_binding(unit: dict[str, Any], registry: dict[str, Any]) -> None:
    unit_id = unit["unit_id"]
    if registry.get("candidate_sha256") != unit.get("artifact_sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_NOT_BOUND:{unit_id}")
    if registry.get("registry_sha256") != unit.get("knowledge_registry_sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_HASH_MISMATCH:{unit_id}")
    if registry.get("status") == "PASS":
        return
    required = _registry_error_finding_ids(registry)
    accepted = {
        finding_id
        for debt in unit.get("debt", [])
        if debt.get("status") == "OPEN"
        for finding_id in debt.get("finding_ids", [])
    }
    if unit.get("status") != "PASS_WITH_DEBT" or not required or not required <= accepted:
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_DEBT_NOT_COVERED:{unit_id}")


def rebind_knowledge_registry(session_dir: Path, state: dict[str, Any], unit_id: str, reason: str) -> dict[str, Any]:
    """Repair stale state metadata from an immutable, integrity-checked Gate/registry pair."""
    if not reason.strip():
        raise RuntimeContractError("KNOWLEDGE_REGISTRY_REBIND_REASON_REQUIRED")
    unit = state.get("units", {}).get(unit_id)
    if not unit:
        raise RuntimeContractError(f"UNKNOWN_UNIT:{unit_id}")
    if unit.get("status") not in PASSING_STATUSES:
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_REQUIRES_PASSING_UNIT:{unit_id}")
    gate_path = Path(unit.get("gate_path") or session_dir / "evidence" / f"{unit_id}-gate.json")
    if not gate_path.is_file():
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_GATE_MISSING:{unit_id}")
    gate = read_json(gate_path)
    registry_path = Path(gate.get("knowledge_registry_path") or "")
    if not registry_path.is_file():
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_REGISTRY_MISSING:{unit_id}")
    registry = read_json(registry_path)
    validate_registry_integrity(registry)
    if gate.get("candidate_sha256") != unit.get("artifact_sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_CANDIDATE_MISMATCH:{unit_id}")
    if registry.get("candidate_sha256") != unit.get("artifact_sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_REGISTRY_CANDIDATE_MISMATCH:{unit_id}")
    if gate.get("knowledge_registry_sha256") != registry.get("registry_sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_REBIND_GATE_HASH_MISMATCH:{unit_id}")
    unit["knowledge_registry_path"] = str(registry_path.resolve())
    unit["knowledge_registry_sha256"] = registry["registry_sha256"]
    record_event(state, "KNOWLEDGE_REGISTRY_REBOUND", {
        "unit_id": unit_id,
        "reason": reason,
        "gate_path": str(gate_path.resolve()),
        "registry_path": str(registry_path.resolve()),
        "registry_sha256": registry["registry_sha256"],
    })
    return {
        "status": "PASS",
        "unit_id": unit_id,
        "knowledge_registry_path": unit["knowledge_registry_path"],
        "knowledge_registry_sha256": unit["knowledge_registry_sha256"],
        "controller_model_calls": 0,
    }


def assemble_stage(skill_root: Path, session_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    if not state["units"] or any(item["status"] not in PASSING_STATUSES for item in state["units"].values()):
        raise RuntimeContractError("ALL_UNITS_MUST_PASS_BEFORE_ASSEMBLY")
    profile = load_profile(skill_root, state["stage"])
    if profile.get("stage") == "master-prd":
        # Enforce the formal sequence: all L4 pass -> Finalizer pass -> assembly.
        _finalizer_document(state, "MASTER_PRD_FINALIZER")
    elif "STAGE_FINALIZER" in profile.get("post_roles", []):
        _finalizer_document(state, "STAGE_FINALIZER")
    artifacts: list[dict[str, Any]] = []
    engineering_artifacts: list[dict[str, Any]] = []
    for unit in state["units"].values():
        if not unit.get("artifact_path"):
            raise RuntimeContractError(f"UNIT_ARTIFACT_MISSING:{unit['unit_id']}")
        artifact = read_json(Path(unit["artifact_path"]))
        if sha256_value(artifact) != unit.get("artifact_sha256"):
            raise RuntimeContractError(f"UNIT_ARTIFACT_HASH_DRIFT:{unit['unit_id']}")
        artifacts.append(artifact)
        if profile.get("execution_class") == "CODE" and not state.get("code_execution_contract", {}).get("fixture_waiver"):
            from runtime.code_execution import verify_code_evidence_binding

            engineering_artifacts.append(verify_code_evidence_binding(skill_root, state, unit))
        if profile.get("knowledge_registry"):
            registry_path = Path(unit.get("knowledge_registry_path") or "")
            if not registry_path.is_file():
                raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_MISSING:{unit['unit_id']}")
            registry = read_json(registry_path)
            if validate_schema_file(registry, skill_root / "schemas/semantic/knowledge-registry.schema.json"):
                raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_SCHEMA_INVALID:{unit['unit_id']}")
            validate_registry_integrity(registry)
            _validate_knowledge_registry_binding(unit, registry)
    if profile.get("execution_class") == "CODE" and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        from runtime.code_execution import verify_code_workspace_aggregate

        verify_code_workspace_aggregate(skill_root, state)
    kind_catalog = load_kind_catalog(skill_root)
    stage_anchor = (
        _master_stage_anchor_artifact(session_dir, state, artifacts)
        if profile.get("stage") == "master-prd" else None
    )
    trace_artifacts = json.loads(json.dumps(artifacts)) if stage_anchor else artifacts
    if stage_anchor:
        l3_ids = [
            item["id"]
            for item in stage_anchor["semantic_manifest"]["elements"]
            if item["kind"] == "L3"
        ]
        if len(l3_ids) != 1:
            raise RuntimeContractError("MASTER_STAGE_ANCHOR_L3_CARDINALITY_INVALID")
        for artifact in trace_artifacts:
            for element in artifact.get("semantic_manifest", {}).get("elements", []):
                if element.get("kind") == "L4":
                    element["upstream_ids"] = list(dict.fromkeys([
                        *element.get("upstream_ids", []), l3_ids[0],
                    ]))
        trace_artifacts.append(stage_anchor)
    coverage_errors = validate_stage_kind_coverage(trace_artifacts, profile, kind_catalog)
    if coverage_errors:
        raise RuntimeContractError(
            "STAGE_KIND_COVERAGE_FAILED:" + ",".join(item["kind"] for item in coverage_errors)
        )
    trace_external_elements = dict(state.get("external_elements", {}))
    trace_external_elements.update(_knowledge_trace_elements(state))
    local_ids = {
        item.get("id")
        for artifact in trace_artifacts
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
    }
    for identifier in local_ids:
        trace_external_elements.pop(identifier, None)
    trace_external_ids = set(state.get("external_ids", [])) | set(trace_external_elements)
    trace = build_trace(
        trace_artifacts,
        trace_external_ids,
        trace_external_elements,
        kind_catalog,
        profile["stage"],
    )
    trace_path = session_dir / "delivery" / "delivery-trace.json"
    atomic_write_json(trace_path, trace)
    if trace["status"] != "PASS":
        raise RuntimeContractError("DELIVERY_TRACE_FAILED")
    if trace.get("warnings"):
        identity = {
            "stage": state["stage"],
            "trace_sha256": sha256_file(trace_path),
            "warning_codes": [item.get("code") for item in trace["warnings"]],
        }
        debt = {
            "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
            "status": "OPEN",
            "scope": "stage",
            "stage": state["stage"],
            "role": "delivery_trace",
            "decision": "PASS_WITH_DEBT",
            "resolution": "TRACE_NAME_VARIANTS_RETAINED",
            "trace_path": str(trace_path.resolve()),
            "trace_sha256": identity["trace_sha256"],
            "warnings": trace["warnings"],
            "reason": "同一 Stable ID 与 kind 存在显示名变体；全部原名已保留并进入审计债务。",
        }
        if debt["debt_id"] not in {item.get("debt_id") for item in state.get("stage_debt", [])}:
            state.setdefault("stage_debt", []).append(debt)
    template = (skill_root / profile["assembly_template"]).read_text(encoding="utf-8")
    document, projection_receipt = render_stage_document(template, artifacts, trace, profile, state)
    output_path = session_dir / "output" / f"{state['stage']}.md"
    output_path.write_text(document, encoding="utf-8")
    has_debt = bool(state.get("stage_debt")) or any(unit.get("debt") for unit in state["units"].values())
    manifest = {
        "schema_version": 1,
        "stage": state["stage"],
        "status": "PASS_WITH_DEBT" if has_debt else "PASS",
        "output_path": str(output_path.resolve()),
        "output_sha256": sha256_file(output_path),
        "trace_path": str(trace_path.resolve()),
        "trace_sha256": sha256_file(trace_path),
        "content_projection": projection_receipt,
        "units": [
            {
                "unit_id": item["unit_id"],
                "artifact_path": item["artifact_path"],
                "artifact_sha256": item["artifact_sha256"],
                "knowledge_registry_path": item.get("knowledge_registry_path"),
                "knowledge_registry_sha256": item.get("knowledge_registry_sha256"),
            }
            for item in state["units"].values()
        ],
        "engineering_artifacts": engineering_artifacts,
    }
    manifest_path = session_dir / "delivery" / "assembly-manifest.json"
    atomic_write_json(manifest_path, manifest)
    state["assembled"] = {**manifest, "manifest_path": str(manifest_path.resolve()), "manifest_sha256": sha256_file(manifest_path)}
    state["status"] = "READY_FOR_APPROVAL"
    record_event(state, "STAGE_ASSEMBLED", {"output_path": str(output_path.resolve())})
    return state["assembled"]


def approve_stage(state: dict[str, Any], decision: str, approver: str, comment: str) -> dict[str, Any]:
    if state.get("status") != "READY_FOR_APPROVAL" or not state.get("assembled"):
        raise RuntimeContractError("STAGE_NOT_READY_FOR_APPROVAL")
    if decision not in {"PASS", "PASS_WITH_DEBT", "REJECT"}:
        raise RuntimeContractError(f"APPROVAL_DECISION_INVALID:{decision}")
    if not approver.strip():
        raise RuntimeContractError("APPROVER_REQUIRED")
    has_debt = bool(state.get("stage_debt")) or any(
        unit["status"] == "PASS_WITH_DEBT" or bool(unit.get("debt"))
        for unit in state["units"].values()
    )
    if decision == "PASS" and has_debt:
        decision = "PASS_WITH_DEBT"
    if decision == "PASS_WITH_DEBT" and not has_debt:
        raise RuntimeContractError("APPROVAL_DEBT_WITHOUT_OPEN_DEBT")
    approval = {
        "schema_version": 1,
        "decision": decision,
        "approver": approver,
        "comment": comment,
        "candidate_sha256": state["assembled"]["output_sha256"],
    }
    state["approval"] = approval
    state["status"] = "BLOCKED" if decision == "REJECT" else decision
    record_event(state, "STAGE_APPROVED", {"decision": decision, "approver": approver})
    return approval


def create_handoff(skill_root: Path, session_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    if state.get("status") not in PASSING_STATUSES or not state.get("approval"):
        raise RuntimeContractError("APPROVED_PASSING_STAGE_REQUIRED")
    if state["approval"].get("candidate_sha256") != state["assembled"].get("output_sha256"):
        raise RuntimeContractError("APPROVAL_CANDIDATE_HASH_MISMATCH")
    trace = read_json(Path(state["assembled"]["trace_path"]))
    open_debt = list(state.get("stage_debt", [])) + [
        debt for unit in state["units"].values() for debt in unit.get("debt", [])
    ]
    def unit_entry(unit: dict[str, Any]) -> dict[str, Any]:
        artifact_path = Path(unit["artifact_path"])
        artifact = read_json(artifact_path)
        contract_names = (
            "object_model", "goal_model", "business_semantic_model"
        )
        contracts = [
            {"name": name, "value_sha256": sha256_value(artifact[name])}
            for name in contract_names if name in artifact
        ]
        return {
            "role": "unit_artifact", "unit_id": unit["unit_id"],
            "path": unit["artifact_path"], "sha256": sha256_file(artifact_path),
            "value_sha256": unit["artifact_sha256"],
            "semantic_contracts": contracts,
            "semantic_contract_set_sha256": sha256_value(contracts),
        }

    unit_entries = [unit_entry(unit) for unit in state["units"].values()]

    if state["stage"] == "master-prd":
        requirement_path = skill_root / state.get("profile", {}).get(
            "semantic_requirement_contract_path",
            "contracts/quality/master-prd-semantic-requirements.json",
        )
        requirement_sha256 = (
            sha256_file(requirement_path) if requirement_path.is_file() else None
        )
        semantic_spine = {
            "schema_version": 1,
            "origin_stage": "master-prd",
            "requirement_contract_path": str(requirement_path.resolve()),
            "requirement_contract_sha256": requirement_sha256,
            "units": [
                item for item in unit_entries
                if {binding["name"] for binding in item["semantic_contracts"]}
                == {"object_model", "goal_model", "business_semantic_model"}
            ],
        }
    else:
        inherited_spines = [
            item.get("semantic_spine") for item in state.get("upstream_handoffs", [])
            if isinstance(item.get("semantic_spine"), dict)
        ]
        semantic_spine = inherited_spines[0] if inherited_spines else None
        for candidate in inherited_spines[1:]:
            if sha256_value(candidate) != sha256_value(semantic_spine):
                raise RuntimeContractError("UPSTREAM_SEMANTIC_SPINE_CONFLICT")

    semantic_requirement_coverage = []
    if isinstance(semantic_spine, dict):
        requirement_path = Path(semantic_spine.get("requirement_contract_path", ""))
        if (
            not requirement_path.is_file()
            or sha256_file(requirement_path)
            != semantic_spine.get("requirement_contract_sha256")
        ):
            raise RuntimeContractError("SEMANTIC_REQUIREMENT_CONTRACT_HASH_DRIFT")
        requirement_contract = read_json(requirement_path)
        for requirement in requirement_contract.get("requirements", []):
            semantic_requirement_coverage.append({
                "requirement_id": requirement["requirement_id"],
                "artifact_contracts": requirement["artifact_contracts"],
                "handoff_contracts": requirement["handoff_contracts"],
                "gate_family": requirement["gate_family"],
                "assembly_heading": requirement["assembly_heading"],
                "status": "HASH_BOUND_AND_ASSEMBLED",
            })

    stage_summary = None
    finalizer_artifact_entries: list[dict[str, Any]] = []
    finalizer_role_name = (
        "MASTER_PRD_FINALIZER" if state["stage"] == "master-prd" else "STAGE_FINALIZER"
    )
    finalizer_matches = [
        item for item in state.get("stage_roles", [])
        if item.get("role") == finalizer_role_name
        and item.get("status") in PASSING_STATUSES
        and isinstance(item.get("response_path"), str)
        and Path(item["response_path"]).is_file()
    ]
    if finalizer_matches:
        fin_path = Path(finalizer_matches[-1]["response_path"]).resolve()
        fin_resp = read_json(fin_path)
        fin_art = fin_resp.get("artifact", {}) if isinstance(fin_resp, dict) else {}
        fin_doc = fin_art.get("document", "") if isinstance(fin_art, dict) else ""
        if isinstance(fin_doc, str) and fin_doc.strip():
            fin_file_sha = sha256_file(fin_path)
            fin_doc_sha = sha256_value(fin_doc)
            stage_summary = {
                "role": finalizer_role_name,
                "response_path": str(fin_path),
                "response_sha256": fin_file_sha,
                "document_sha256": fin_doc_sha,
                "sections": list(fin_art.get("sections", [])),
            }
            finalizer_artifact_entries.append({
                "role": "stage_finalizer_summary",
                "finalizer_role": finalizer_role_name,
                "path": str(fin_path),
                "sha256": fin_file_sha,
                "document_sha256": fin_doc_sha,
            })

    handoff = {
        "schema_version": 1,
        "stage": state["stage"],
        "status": state["status"],
        "formal": True,
        "semantic_contract_policy": "HASH_BOUND_UNIT_MODELS_V1",
        "semantic_requirement_coverage": semantic_requirement_coverage,
        "semantic_spine": semantic_spine,
        "stage_summary": stage_summary,
        "artifacts": [
            {
                "role": "primary_document",
                "path": state["assembled"]["output_path"],
                "sha256": state["assembled"]["output_sha256"],
            },
            {
                "role": "delivery_trace",
                "path": state["assembled"]["trace_path"],
                "sha256": state["assembled"]["trace_sha256"],
            },
        ] + finalizer_artifact_entries + unit_entries + [
            {
                "role": "source_manifest",
                "unit_id": item["unit_id"],
                "path": item["source_manifest_path"],
                "sha256": item["source_manifest_sha256"],
                "source_root": item["source_root"],
            }
            for item in state.get("assembled", {}).get("engineering_artifacts", [])
        ] + [
            {
                "role": "code_execution_receipt",
                "unit_id": item["unit_id"],
                "path": item["execution_receipt_path"],
                "sha256": item["execution_receipt_sha256"],
            }
            for item in state.get("assembled", {}).get("engineering_artifacts", [])
        ],
        "trace": trace,
        "approval": state["approval"],
        "open_debt": open_debt,
        "knowledge": _knowledge_delivery(state),
    }
    handoff_path = session_dir / "delivery" / "handoff.json"
    atomic_write_json(handoff_path, handoff)
    state["handoff"] = {"path": str(handoff_path.resolve()), "sha256": sha256_file(handoff_path)}
    record_event(state, "HANDOFF_CREATED", {"path": str(handoff_path.resolve()), "status": state["status"]})
    return handoff


def publish_readable(session_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    if not state.get("handoff") or state.get("status") not in PASSING_STATUSES:
        raise RuntimeContractError("FORMAL_HANDOFF_REQUIRED_FOR_READABLE_PUBLICATION")
    source_path = Path(state["assembled"]["output_path"])
    if sha256_file(source_path) != state["assembled"]["output_sha256"]:
        raise RuntimeContractError("READABLE_SOURCE_HASH_DRIFT")
    publication_dir = session_dir / "output" / "readable" / state["stage"]
    publication_dir.mkdir(parents=True, exist_ok=True)
    main_path = publication_dir / "main.md"
    main_path.write_text(
        "<!-- Non-authoritative readable projection; formal handoff remains the machine authority. -->\n\n"
        + source_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    index_path = publication_dir / "index.md"
    index_path.write_text(
        f"# {state['stage']} 阅读导航\n\n"
        f"- [连续主册](main.md)\n"
        f"- 工程交付状态：`{state['status']}`\n"
        f"- 正式 Handoff：`{state['handoff']['path']}`\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 1,
        "status": state["status"],
        "authority": "NON_AUTHORITATIVE_READABLE_PROJECTION",
        "source_path": str(source_path.resolve()),
        "source_sha256": state["assembled"]["output_sha256"],
        "main_path": str(main_path.resolve()),
        "main_sha256": sha256_file(main_path),
        "index_path": str(index_path.resolve()),
        "index_sha256": sha256_file(index_path),
        "handoff_path": state["handoff"]["path"],
        "handoff_sha256": state["handoff"]["sha256"],
    }
    manifest_path = publication_dir / "publication-manifest.json"
    atomic_write_json(manifest_path, manifest)
    state["readable_publication"] = {**manifest, "manifest_path": str(manifest_path.resolve())}
    record_event(state, "READABLE_PUBLISHED", {"manifest_path": str(manifest_path.resolve())})
    return state["readable_publication"]
