from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from runtime.semantic_unit_engine import (
    RuntimeContractError,
    atomic_write_json,
    read_json,
    sha256_value,
)


EXPERT_CATEGORIES = {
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
}
PASSING_DISPOSITIONS = {"APPLIED", "INHERITED", "NOT_APPLICABLE", "PROJECT_OPEN"}


def _source_text(source_records: list[dict[str, Any]], source_id: str) -> str:
    """Read an immutable source file for deterministic hierarchy projection."""
    for record in source_records:
        if record.get("source_id") != source_id:
            continue
        path = Path(str(record.get("path", "")))
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return ""


def _clean_heading(value: str) -> str:
    value = re.sub(r"^#+\s*", "", value.strip())
    value = re.sub(r"^[-*]\s*", "", value)
    return value.replace("**", "").strip()


def _project_source_hierarchy_locators(
    artifact: dict[str, Any], source_records: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Project source-declared hierarchy into stable Master anchor locators."""
    records = list(source_records or [])
    ddd = next((item for item in records if item.get("name") in {"ddd_scope", "scope"}), None)
    if not ddd:
        return artifact
    text = _source_text(records, str(ddd.get("source_id", "")))
    if not text:
        return artifact
    l1 = l2 = l3 = ""
    for raw in text.splitlines():
        line = raw.strip()
        if re.match(r"^#{3}\s+", line) and not re.match(r"^#{4}\s+", line):
            l1 = _clean_heading(line)
        elif re.match(r"^#{4}\s+", line) and not re.match(r"^#{5}\s+", line):
            l2 = _clean_heading(line)
        else:
            match = re.search(r"\[L3\]\s*([^*]+?)\s*\*+\s*$", line)
            if match:
                l3 = match.group(1).strip()
    if not all((l1, l2, l3)):
        return artifact
    names = {
        item.get("stable_l4_id"): item.get("name")
        for item in artifact.get("object_candidates", [])
        if item.get("stable_l4_id") and item.get("name")
    }
    copied = dict(artifact)
    facts = []
    changed = False
    for fact in artifact.get("facts", []):
        current = dict(fact)
        if fact.get("category") == "SCOPE_HIERARCHY" and fact.get("stable_l4_id") in names:
            locator = f"{l1}/{l2}/[L3] {l3}/L4: {names[fact['stable_l4_id']]}"
            if fact.get("source_locator") != locator:
                current["source_locator"] = locator
                changed = True
        facts.append(current)
    if changed:
        copied["facts"] = facts
    return copied


def _projection_contract(
    skill_root: Path,
    stage: str,
    allowed_target_kinds: set[str],
) -> tuple[dict[str, Any], str]:
    path = skill_root / "contracts/capabilities/knowledge-stage-projection.json"
    contract = read_json(path)
    if contract.get("schema_version") != 1:
        raise RuntimeContractError("KNOWLEDGE_PROJECTION_CONTRACT_VERSION_INVALID")
    stages = contract.get("stages")
    if not isinstance(stages, dict) or not isinstance(stages.get(stage), dict):
        raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:STAGE_POLICY_MISSING:{stage}")
    policy = stages[stage]
    if set(policy) != {"SOURCE", "EXPERT", "NORMATIVE"}:
        raise RuntimeContractError(f"KNOWLEDGE_PROJECTION_POLICY_INVALID:{stage}")
    expert = policy["EXPERT"]
    if not isinstance(expert, dict) or set(expert) != EXPERT_CATEGORIES:
        raise RuntimeContractError(f"KNOWLEDGE_PROJECTION_EXPERT_COVERAGE_INVALID:{stage}")
    mappings = [policy["SOURCE"], policy["NORMATIVE"], *expert.values()]
    if any(
        not isinstance(items, list)
        or not items
        or len(items) != len(set(items))
        or not set(items) <= allowed_target_kinds
        for items in mappings
    ):
        raise RuntimeContractError(f"KNOWLEDGE_PROJECTION_TARGET_KIND_INVALID:{stage}")
    return policy, sha256_value(contract)


def project_inherited_registry_plan(
    skill_root: Path,
    stage: str,
    unit_id: str,
    context: dict[str, Any],
    allowed_target_kinds: set[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Project an approved parent Registry without making a new semantic decision.

    The parent Registrar remains the authority for disposition.  Runtime only
    changes APPLIED to INHERITED and maps the already-classified evidence to the
    current stage's authorable kinds.  Any missing, conflicting or drifted
    decision is explicitly routed back to the Agent-based Delta Registrar.
    """
    parent = context.get("parent_registry")
    if not isinstance(parent, dict):
        raise RuntimeContractError("KNOWLEDGE_DELTA_REQUIRED:PARENT_REGISTRY_MISSING")
    try:
        validate_registry_integrity(parent)
    except RuntimeContractError as exc:
        raise RuntimeContractError(
            f"KNOWLEDGE_DELTA_REQUIRED:PARENT_REGISTRY_INVALID:{exc}"
        ) from exc
    for key in (
        "source_baseline_sha256",
        "expert_contract_sha256",
        "standard_applicability_sha256",
    ):
        if parent.get(key) != context.get(key):
            raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:HASH_DRIFT:{key}")

    policy, contract_sha256 = _projection_contract(
        skill_root, stage, allowed_target_kinds
    )
    decisions: dict[str, list[dict[str, Any]]] = {}
    for assertion in parent.get("assertions", []):
        if not isinstance(assertion, dict):
            raise RuntimeContractError("KNOWLEDGE_DELTA_REQUIRED:PARENT_ASSERTION_INVALID")
        disposition = assertion.get("disposition")
        if disposition not in PASSING_DISPOSITIONS:
            raise RuntimeContractError(
                f"KNOWLEDGE_DELTA_REQUIRED:PARENT_DISPOSITION_INVALID:{disposition}"
            )
        for source_id in assertion.get("source_ids", []):
            decisions.setdefault(source_id, []).append(assertion)

    candidate_by_id = {
        candidate["candidate_id"]: candidate
        for contract in context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for candidate in review.get("candidates", [])
    }
    object_subjects_by_fact: dict[str, list[str]] = {}
    for item in context.get("objects", []):
        for fact_id in item.get("basis_ids", []):
            object_subjects_by_fact.setdefault(fact_id, []).append(item["object_id"])

    catalog = knowledge_catalog(context)
    evidence_rows: list[dict[str, Any]] = []
    for lens in ("SOURCE", "EXPERT", "NORMATIVE"):
        for source_id in sorted(catalog[lens]):
            inherited = decisions.get(source_id, [])
            if not inherited:
                raise RuntimeContractError(
                    f"KNOWLEDGE_DELTA_REQUIRED:UNSETTLED_EVIDENCE:{source_id}"
                )
            dispositions = {item.get("disposition") for item in inherited}
            if len(dispositions) != 1:
                raise RuntimeContractError(
                    f"KNOWLEDGE_DELTA_REQUIRED:DISPOSITION_CONFLICT:{source_id}"
                )
            parent_disposition = next(iter(dispositions))
            disposition = (
                "INHERITED"
                if parent_disposition in {"APPLIED", "INHERITED"}
                else parent_disposition
            )
            if lens == "EXPERT":
                candidate = candidate_by_id.get(source_id)
                if not candidate:
                    raise RuntimeContractError(
                        f"KNOWLEDGE_DELTA_REQUIRED:EXPERT_EVIDENCE_MISSING:{source_id}"
                    )
                # The frozen candidate is authoritative about unresolved
                # adoption.  A broad parent Assertion must not silently turn
                # PROJECT_OPEN into an inherited design decision.
                if candidate.get("disposition") in {"PROJECT_OPEN", "NOT_APPLICABLE"}:
                    disposition = candidate["disposition"]
                category = candidate.get("category")
                target_kinds = policy["EXPERT"].get(category)
                fallback_subjects = candidate.get("subject_ids", [])
            else:
                target_kinds = policy[lens]
                fallback_subjects = (
                    object_subjects_by_fact.get(source_id, [])
                    if lens == "SOURCE"
                    else context.get("source_unit_ids", [])
                )
            if not target_kinds:
                raise RuntimeContractError(
                    f"KNOWLEDGE_DELTA_REQUIRED:TARGET_MAPPING_MISSING:{source_id}"
                )
            inherited_subjects = sorted({
                subject
                for item in inherited
                for subject in item.get("subject_ids", [])
                if isinstance(subject, str) and subject
            })
            subject_ids = inherited_subjects or sorted(set(fallback_subjects)) or [unit_id]
            inherited_rationales = sorted({
                item.get("rationale")
                for item in inherited
                if isinstance(item.get("rationale"), str) and item["rationale"].strip()
            })
            if disposition in {"PROJECT_OPEN", "NOT_APPLICABLE"}:
                if lens == "EXPERT" and candidate.get("disposition") == disposition:
                    rationale = candidate["rationale"]
                else:
                    if len(inherited_rationales) != 1:
                        raise RuntimeContractError(
                            f"KNOWLEDGE_DELTA_REQUIRED:RATIONALE_AMBIGUOUS:{source_id}"
                        )
                    rationale = inherited_rationales[0]
            else:
                rationale = (
                    "Inherit the approved parent disposition and project it "
                    f"through the {stage} stage policy."
                )
            evidence_rows.append({
                "lens": lens,
                "source_id": source_id,
                "subject_ids": subject_ids,
                "target_kinds": list(target_kinds),
                "disposition": disposition,
                "rationale": rationale,
            })

    grouped: dict[tuple[Any, ...], list[str]] = {}
    for row in evidence_rows:
        key = (
            row["lens"],
            tuple(row["subject_ids"]),
            tuple(row["target_kinds"]),
            row["disposition"],
            row["rationale"],
        )
        grouped.setdefault(key, []).append(row["source_id"])
    assertions: list[dict[str, Any]] = []
    for key, source_ids in sorted(grouped.items(), key=lambda item: item[0]):
        lens, subject_ids, target_kinds, disposition, rationale = key
        identity = {
            "stage": stage,
            "unit_id": unit_id,
            "lens": lens,
            "subject_ids": list(subject_ids),
            "source_ids": sorted(source_ids),
            "target_kinds": list(target_kinds),
            "disposition": disposition,
            "parent_registry_sha256": parent["registry_sha256"],
            "projection_contract_sha256": contract_sha256,
        }
        assertions.append({
            "assertion_id": f"KASSERT-{sha256_value(identity)[:20].upper()}",
            "lens": lens,
            "subject_ids": list(subject_ids),
            "source_ids": sorted(source_ids),
            "target_kinds": list(target_kinds),
            "disposition": disposition,
            "rationale": rationale,
        })
    plan = {
        "stage": stage,
        "unit_id": unit_id,
        "parent_registry_sha256": context.get("parent_registry_sha256"),
        "source_baseline_sha256": context.get("source_baseline_sha256"),
        "expert_contract_sha256": context.get("expert_contract_sha256"),
        "standard_applicability_sha256": context.get("standard_applicability_sha256"),
        "assertions": assertions,
    }
    validate_registry_plan(plan, stage, unit_id, context, allowed_target_kinds)
    return plan, {
        "mode": "INHERITED_DECISION_STAGE_PROJECTION_V1",
        "parent_registry_sha256": parent["registry_sha256"],
        "projection_contract_sha256": contract_sha256,
        "evidence_count": sum(len(items) for items in catalog.values()),
        "assertion_count": len(assertions),
    }


def project_master_registry_plan(
    skill_root: Path,
    unit_id: str,
    context: dict[str, Any],
    allowed_target_kinds: set[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministically settle Master PRD Knowledge Registrar from Source & Expert."""
    if not context.get("expert_contracts"):
        raise RuntimeContractError("KNOWLEDGE_DELTA_REQUIRED:EXPERT_CONTRACT_MISSING")
    policy, contract_sha256 = _projection_contract(
        skill_root, "master-prd", allowed_target_kinds
    )
    object_subjects_by_fact: dict[str, list[str]] = {}
    for item in context.get("objects", []):
        for fact_id in item.get("basis_ids", []):
            object_subjects_by_fact.setdefault(fact_id, []).append(item["object_id"])

    candidate_by_id: dict[str, dict[str, Any]] = {}
    for contract in context.get("expert_contracts", []):
        for review in contract.get("object_reviews", []):
            for candidate in review.get("candidates", []):
                cid = candidate.get("candidate_id")
                if cid:
                    candidate_by_id[cid] = candidate

    catalog = knowledge_catalog(context)
    evidence_rows: list[dict[str, Any]] = []
    for fact_id in sorted(catalog["SOURCE"]):
        subjects = sorted(set(object_subjects_by_fact.get(fact_id, []))) or [unit_id]
        evidence_rows.append({
            "lens": "SOURCE",
            "source_id": fact_id,
            "subject_ids": subjects,
            "target_kinds": list(policy["SOURCE"]),
            "disposition": "APPLIED",
            "rationale": "已冻结来源事实必须无损进入 Master PRD 业务语义与追溯清单。",
        })
    for rex_id in sorted(catalog["EXPERT"]):
        candidate = candidate_by_id.get(rex_id)
        if not candidate:
            raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:EXPERT_EVIDENCE_MISSING:{rex_id}")
        disposition = candidate.get("disposition")
        if disposition == "BLOCKED":
            raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:EXPERT_CANDIDATE_BLOCKED:{rex_id}")
        if disposition not in PASSING_DISPOSITIONS:
            raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:EXPERT_DISPOSITION_INVALID:{rex_id}")
        target_kinds = policy["EXPERT"].get(candidate.get("category"))
        if not target_kinds:
            raise RuntimeContractError(f"KNOWLEDGE_DELTA_REQUIRED:TARGET_MAPPING_MISSING:{rex_id}")
        subjects = sorted(set(candidate.get("subject_ids") or [unit_id]))
        rationale = str(candidate.get("rationale") or "").strip() or f"继承领域专家候选 {rex_id} 处置结果。"
        evidence_rows.append({
            "lens": "EXPERT",
            "source_id": rex_id,
            "subject_ids": subjects,
            "target_kinds": list(target_kinds),
            "disposition": disposition,
            "rationale": rationale,
        })
    for obl_id in sorted(catalog["NORMATIVE"]):
        evidence_rows.append({
            "lens": "NORMATIVE",
            "source_id": obl_id,
            "subject_ids": [unit_id],
            "target_kinds": list(policy["NORMATIVE"]),
            "disposition": "APPLIED",
            "rationale": "现行适用国家/行业规范义务必须投影为 Master PRD 强制约束。",
        })

    grouped: dict[tuple[Any, ...], list[str]] = {}
    for row in evidence_rows:
        key = (
            row["lens"],
            tuple(row["subject_ids"]),
            tuple(row["target_kinds"]),
            row["disposition"],
            row["rationale"],
        )
        grouped.setdefault(key, []).append(row["source_id"])

    assertions: list[dict[str, Any]] = []
    for key, source_ids in sorted(grouped.items(), key=lambda item: item[0]):
        lens, subject_ids, target_kinds, disposition, rationale = key
        identity = {
            "stage": "master-prd",
            "unit_id": unit_id,
            "lens": lens,
            "subject_ids": list(subject_ids),
            "source_ids": sorted(source_ids),
            "target_kinds": list(target_kinds),
            "disposition": disposition,
            "expert_contract_sha256": context.get("expert_contract_sha256"),
            "projection_contract_sha256": contract_sha256,
        }
        assertions.append({
            "assertion_id": f"KASSERT-{sha256_value(identity)[:20].upper()}",
            "lens": lens,
            "subject_ids": list(subject_ids),
            "source_ids": sorted(source_ids),
            "target_kinds": list(target_kinds),
            "disposition": disposition,
            "rationale": rationale,
        })
    plan = {
        "stage": "master-prd",
        "unit_id": unit_id,
        "parent_registry_sha256": None,
        "source_baseline_sha256": context.get("source_baseline_sha256"),
        "expert_contract_sha256": context.get("expert_contract_sha256"),
        "standard_applicability_sha256": context.get("standard_applicability_sha256"),
        "assertions": assertions,
    }
    validate_registry_plan(plan, "master-prd", unit_id, context, allowed_target_kinds)
    return plan, {
        "mode": "MASTER_EXPERT_DECISION_PROJECTION_V1",
        "parent_registry_sha256": None,
        "projection_contract_sha256": contract_sha256,
        "evidence_count": sum(len(items) for items in catalog.values()),
        "assertion_count": len(assertions),
    }


def _unique(values: list[str], code: str) -> None:
    if len(values) != len(set(values)):
        raise RuntimeContractError(code)


def validate_source_inventory(
    artifact: dict[str, Any], expected_units: list[str], source_records: list[dict[str, Any]] | None = None
) -> None:
    facts = artifact.get("facts")
    gaps = artifact.get("gaps")
    candidates = artifact.get("object_candidates")
    relationships = artifact.get("source_relationships")
    goals = artifact.get("source_goals")
    semantics = artifact.get("source_semantics")
    inventory = artifact.get("semantic_inventory")
    standards = artifact.get("standard_applicability")
    if not all(isinstance(value, list) for value in (facts, gaps, candidates, relationships, goals, semantics, standards)) or not isinstance(inventory, dict):
        raise RuntimeContractError("SOURCE_INVENTORY_STRUCTURE_INVALID")

    source_ids = [item.get("source_id") for item in (source_records or [])]
    fact_ids = [item.get("fact_id") for item in facts]
    gap_ids = [item.get("gap_id") for item in gaps]
    open_ids = [item.get("open_id") for item in gaps]
    object_ids = [item.get("object_id") for item in candidates]
    relationship_ids = [item.get("relationship_id") for item in relationships]
    goal_ids = [item.get("goal_id") for item in goals]
    semantic_ids = [item.get("semantic_id") for item in semantics]
    standard_ids = [item.get("standard_id") for item in standards]
    _unique(fact_ids, "SOURCE_FACT_ID_DUPLICATE")
    _unique(gap_ids, "SOURCE_GAP_ID_DUPLICATE")
    _unique(open_ids, "SOURCE_OPEN_ID_DUPLICATE")
    _unique(object_ids, "SOURCE_OBJECT_ID_DUPLICATE")
    _unique(relationship_ids, "SOURCE_RELATIONSHIP_ID_DUPLICATE")
    _unique(goal_ids, "SOURCE_GOAL_ID_DUPLICATE")
    _unique(semantic_ids, "SOURCE_SEMANTIC_ID_DUPLICATE")
    _unique(standard_ids, "STANDARD_ID_DUPLICATE")
    expected = set(expected_units)
    actual_l4 = {item.get("stable_l4_id") for item in facts + candidates}
    if not actual_l4 <= expected:
        raise RuntimeContractError("SOURCE_INVENTORY_UNKNOWN_L4")
    for unit_id in expected_units:
        if not any(item.get("stable_l4_id") == unit_id for item in facts):
            raise RuntimeContractError(f"SOURCE_FACT_MISSING_FOR_L4:{unit_id}")
        if not any(item.get("stable_l4_id") == unit_id for item in candidates):
            raise RuntimeContractError(f"SOURCE_OBJECT_MISSING_FOR_L4:{unit_id}")
    fact_set = set(fact_ids)
    if source_records:
        expected_sources = set(source_ids)
        if any(item.get("source_id") not in expected_sources for item in facts + standards):
            raise RuntimeContractError("SOURCE_REFERENCE_UNKNOWN")
        if any(not set(item.get("source_ids", [])) <= expected_sources for item in gaps):
            raise RuntimeContractError("SOURCE_GAP_REFERENCE_UNKNOWN")
    for gap in gaps:
        if gap.get("status") != "OPEN" or not str(gap.get("open_id", "")).startswith("OPEN-"):
            raise RuntimeContractError(f"SOURCE_GAP_OPEN_CONTRACT_INVALID:{gap.get('gap_id')}")
    for item in candidates:
        basis = item.get("fact_ids", [])
        if not basis or not set(basis) <= fact_set:
            raise RuntimeContractError(f"SOURCE_OBJECT_FACT_LINK_INVALID:{item.get('object_id')}")
        attributes = item.get("source_attributes")
        if not isinstance(attributes, list):
            raise RuntimeContractError(f"SOURCE_OBJECT_ATTRIBUTES_REQUIRED:{item.get('object_id')}")
        attribute_ids = [attribute.get("attribute_id") for attribute in attributes]
        _unique(attribute_ids, "SOURCE_ATTRIBUTE_ID_DUPLICATE")
        for attribute in attributes:
            if not set(attribute.get("fact_ids", [])) <= fact_set:
                raise RuntimeContractError(
                    f"SOURCE_ATTRIBUTE_FACT_LINK_INVALID:{attribute.get('attribute_id')}"
                )
            for key in ("semantic_type", "requiredness"):
                value = attribute.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise RuntimeContractError(
                        f"SOURCE_ATTRIBUTE_{key.upper()}_INVALID:{attribute.get('attribute_id')}"
                    )
                if value != "SOURCE_UNSPECIFIED" and any(
                    marker in value.upper()
                    for marker in ("未说明", "未规定", "未明确", "不详", "UNKNOWN", "UNSPECIFIED")
                ):
                    raise RuntimeContractError(
                        f"SOURCE_ATTRIBUTE_{key.upper()}_UNKNOWN_ALIAS:{attribute.get('attribute_id')}"
                    )
            if attribute["requiredness"] not in {
                "SOURCE_UNSPECIFIED", "REQUIRED", "OPTIONAL", "CONDITIONAL"
            }:
                raise RuntimeContractError(
                    f"SOURCE_ATTRIBUTE_REQUIREDNESS_INVALID:{attribute.get('attribute_id')}"
                )
    object_set = set(object_ids)
    for relationship in relationships:
        if relationship.get("stable_l4_id") not in expected:
            raise RuntimeContractError(
                f"SOURCE_RELATIONSHIP_UNKNOWN_L4:{relationship.get('relationship_id')}"
            )
        endpoints = {
            relationship.get("source_object_id"), relationship.get("target_object_id")
        }
        if not endpoints <= object_set:
            raise RuntimeContractError(
                f"SOURCE_RELATIONSHIP_OBJECT_UNKNOWN:{relationship.get('relationship_id')}"
            )
        if not set(relationship.get("fact_ids", [])) <= fact_set:
            raise RuntimeContractError(
                f"SOURCE_RELATIONSHIP_FACT_LINK_INVALID:{relationship.get('relationship_id')}"
            )
        for key in ("source_cardinality", "target_cardinality", "ownership"):
            value = relationship.get(key)
            if isinstance(value, str) and value != "SOURCE_UNSPECIFIED" and any(
                marker in value.upper()
                for marker in ("未说明", "未规定", "未明确", "不详", "UNKNOWN", "UNSPECIFIED")
            ):
                raise RuntimeContractError(
                    f"SOURCE_RELATIONSHIP_{key.upper()}_UNKNOWN_ALIAS:{relationship.get('relationship_id')}"
                )
    for goal in goals:
        if goal.get("stable_l4_id") not in expected:
            raise RuntimeContractError(f"SOURCE_GOAL_UNKNOWN_L4:{goal.get('goal_id')}")
        if not set(goal.get("fact_ids", [])) <= fact_set:
            raise RuntimeContractError(f"SOURCE_GOAL_FACT_LINK_INVALID:{goal.get('goal_id')}")
    for semantic in semantics:
        if semantic.get("stable_l4_id") not in expected:
            raise RuntimeContractError(f"SOURCE_SEMANTIC_UNKNOWN_L4:{semantic.get('semantic_id')}")
        if not set(semantic.get("fact_ids", [])) <= fact_set:
            raise RuntimeContractError(f"SOURCE_SEMANTIC_FACT_LINK_INVALID:{semantic.get('semantic_id')}")
        if not str(semantic.get("semantic_id", "")).startswith(f"{semantic.get('kind')}-"):
            raise RuntimeContractError(f"SOURCE_SEMANTIC_KIND_ID_MISMATCH:{semantic.get('semantic_id')}")
    obligation_ids: list[str] = []
    for standard in standards:
        if standard.get("applicability") == "APPLICABLE" and standard.get("status") != "CURRENT":
            raise RuntimeContractError(f"APPLICABLE_STANDARD_NOT_CURRENT:{standard.get('standard_id')}")
        if standard.get("applicability") == "APPLICABLE" and not standard.get("obligations"):
            raise RuntimeContractError(f"APPLICABLE_STANDARD_OBLIGATION_REQUIRED:{standard.get('standard_id')}")
        for obligation in standard.get("obligations", []):
            obligation_ids.append(obligation.get("obligation_id"))
            if not obligation.get("clause_locator"):
                raise RuntimeContractError(f"NORMATIVE_CLAUSE_LOCATOR_REQUIRED:{obligation.get('obligation_id')}")
    _unique(obligation_ids, "NORMATIVE_OBLIGATION_ID_DUPLICATE")
    if inventory.get("l4_ids") != expected_units:
        raise RuntimeContractError("SEMANTIC_INVENTORY_L4_SET_MISMATCH")
    if source_records and inventory.get("source_ids") != source_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_SOURCE_SET_MISMATCH")
    if inventory.get("fact_ids") != fact_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_FACT_SET_MISMATCH")
    if inventory.get("gap_ids") != gap_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_GAP_SET_MISMATCH")
    if inventory.get("open_ids") != open_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_OPEN_SET_MISMATCH")
    if inventory.get("object_ids") != object_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_OBJECT_SET_MISMATCH")
    if inventory.get("relationship_ids") != relationship_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_RELATIONSHIP_SET_MISMATCH")
    if inventory.get("goal_ids") != goal_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_GOAL_SET_MISMATCH")
    if inventory.get("semantic_ids") != semantic_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_TYPED_SET_MISMATCH")
    if inventory.get("standard_ids") != standard_ids:
        raise RuntimeContractError("SEMANTIC_INVENTORY_STANDARD_SET_MISMATCH")


def freeze_source_baseline(
    artifact: dict[str, Any],
    expected_units: list[str],
    declared_object_map: dict[str, list[str]] | None = None,
    source_records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    artifact = _project_source_hierarchy_locators(artifact, source_records)
    validate_source_inventory(artifact, expected_units, source_records)
    items = [
        {
            "object_id": item["object_id"],
            "stable_l4_id": item["stable_l4_id"],
            "name": item["name"],
            "origin": "SOURCE_IDENTIFIED",
            "basis_ids": list(item["fact_ids"]),
            "source_attributes": list(item["source_attributes"]),
        }
        for item in artifact["object_candidates"]
    ]
    object_map = {
        unit_id: [item["object_id"] for item in items if item["stable_l4_id"] == unit_id]
        for unit_id in expected_units
    }
    if declared_object_map:
        normalized = {unit_id: list(declared_object_map.get(unit_id, [])) for unit_id in expected_units}
        if normalized != object_map:
            raise RuntimeContractError("DECLARED_OBJECT_MAP_INVENTORY_MISMATCH")
    baseline = {
        "schema_version": 1,
        "status": "PASS",
        "frozen_by_stage": "master-prd",
        "source_inventory_sha256": sha256_value(artifact),
        "sources": list(source_records or []),
        "l4_ids": list(expected_units),
        "facts": artifact["facts"],
        "gaps": artifact["gaps"],
        "open_items": [
            {
                "open_id": item["open_id"],
                "gap_id": item["gap_id"],
                "owner": item["owner"],
                "closure_condition": item["closure_condition"],
            }
            for item in artifact["gaps"]
        ],
        "items": items,
        "source_relationships": artifact["source_relationships"],
        "source_goals": artifact["source_goals"],
        "source_semantics": artifact["source_semantics"],
        "object_map": object_map,
    }
    baseline["object_set_sha256"] = sha256_value([item["object_id"] for item in items])
    baseline["baseline_sha256"] = sha256_value(baseline)
    standards = {
        "schema_version": 1,
        "status": "PASS",
        "source_inventory_sha256": sha256_value(artifact),
        "standards": artifact["standard_applicability"],
    }
    standards["applicability_sha256"] = sha256_value(standards)
    return baseline, standards


def validate_expert_contract(
    artifact: dict[str, Any], unit_id: str, expected_object_ids: list[str], context: dict[str, Any]
) -> None:
    if artifact.get("unit_id") != unit_id or artifact.get("object_ids") != expected_object_ids:
        raise RuntimeContractError("DOMAIN_EXPERT_OBJECT_CLOSED_SET_MISMATCH")
    reviews = artifact.get("object_reviews")
    if not isinstance(reviews, list):
        raise RuntimeContractError("DOMAIN_EXPERT_OBJECT_REVIEWS_REQUIRED")
    review_ids = [item.get("object_id") for item in reviews]
    if review_ids != expected_object_ids:
        raise RuntimeContractError("DOMAIN_EXPERT_REVIEW_ORDER_OR_SET_MISMATCH")
    baseline_ids = {item["object_id"] for item in context.get("objects", [])}
    external_object_ids = {
        item["object_id"] for item in context.get("external_object_refs", [])
    }
    if set(review_ids) != baseline_ids:
        raise RuntimeContractError("DOMAIN_EXPERT_BASELINE_MISMATCH")
    candidate_ids: list[str] = []
    categories: set[str] = set()
    fact_ids = {item["fact_id"] for item in context.get("facts", [])}
    normative_ids = {
        value
        for standard in context.get("standards", [])
        if standard.get("status") == "CURRENT" and standard.get("applicability") == "APPLICABLE"
        for value in [standard.get("standard_id"), *[item.get("obligation_id") for item in standard.get("obligations", [])]]
        if value
    }
    relationship_model = artifact.get("relationship_model")
    if not isinstance(relationship_model, dict):
        raise RuntimeContractError("EXPERT_RELATIONSHIP_MODEL_REQUIRED")
    relationships = relationship_model.get("relationships", [])
    aggregates = relationship_model.get("aggregate_boundaries", [])
    relationship_applicability = relationship_model.get("relationship_applicability", {})
    aggregate_applicability = relationship_model.get("aggregate_applicability", {})
    aggregate_expected = any(
        "AGGREGATE_ROOT" in str(
            review.get("object_definition", {}).get("aggregate_role", {}).get("name", "")
        ).upper()
        for review in reviews
    )
    if relationship_applicability.get("status") == "APPLICABLE" and not relationships:
        raise RuntimeContractError("EXPERT_RELATIONSHIP_CANDIDATE_REQUIRED")
    if relationship_applicability.get("status") == "NOT_APPLICABLE" and relationships:
        raise RuntimeContractError("EXPERT_RELATIONSHIP_NOT_APPLICABLE_CONFLICT")
    if aggregate_applicability.get("status") == "APPLICABLE" and not aggregates:
        raise RuntimeContractError("EXPERT_AGGREGATE_CANDIDATE_REQUIRED")
    if aggregate_applicability.get("status") == "NOT_APPLICABLE" and aggregates:
        raise RuntimeContractError("EXPERT_AGGREGATE_NOT_APPLICABLE_CONFLICT")
    if aggregate_expected and aggregate_applicability.get("status") != "APPLICABLE":
        raise RuntimeContractError("EXPERT_AGGREGATE_APPLICABILITY_UNDERMODELED")
    relationship_ids = [item.get("relationship_id") for item in relationships]
    aggregate_ids = [item.get("aggregate_id") for item in aggregates]
    _unique(relationship_ids, "EXPERT_RELATIONSHIP_ID_DUPLICATE")
    _unique(aggregate_ids, "EXPERT_AGGREGATE_ID_DUPLICATE")
    source_relationships = {
        item.get("relationship_id"): item
        for item in context.get("source_relationships", [])
    }
    missing_source_relationships = sorted(
        set(source_relationships) - set(relationship_ids)
    )
    if missing_source_relationships:
        raise RuntimeContractError(
            "EXPERT_SOURCE_RELATIONSHIP_OMITTED:" + ",".join(missing_source_relationships)
        )
    for relationship in relationships:
        relationship_id = relationship.get("relationship_id")
        if {
            relationship.get("source_object_id"), relationship.get("target_object_id")
        } - (baseline_ids | external_object_ids):
            raise RuntimeContractError(
                f"EXPERT_RELATIONSHIP_OBJECT_UNKNOWN:{relationship_id}"
            )
        source = source_relationships.get(relationship_id)
        if source:
            for key in (
                "name", "source_object_id", "target_object_id",
            ):
                if relationship.get(key) != source.get(key):
                    raise RuntimeContractError(
                        f"EXPERT_SOURCE_RELATIONSHIP_DRIFT:{relationship_id}:{key}"
                    )
            if "FACT" not in relationship.get("authority", []):
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_RELATIONSHIP_AUTHORITY_LOST:{relationship_id}"
                )
    aggregate_members: set[str] = set()
    for aggregate in aggregates:
        root = aggregate.get("root_object_id")
        members = set(aggregate.get("member_object_ids", []))
        if root not in members or not members <= baseline_ids:
            raise RuntimeContractError(
                f"EXPERT_AGGREGATE_BOUNDARY_INVALID:{aggregate.get('aggregate_id')}"
            )
        overlap = aggregate_members & members
        if overlap:
            raise RuntimeContractError(
                "EXPERT_AGGREGATE_MEMBER_DUPLICATE:" + ",".join(sorted(overlap))
            )
        aggregate_members.update(members)
    # Goal, capability, role, rule, process, lifecycle, behavior and recovery
    # contracts are Author-owned.  The Master PRD gate validates those formal
    # models after Author generation; Domain Expert stays focused on object and
    # relationship review and may express other advice as REX candidates.
    for review in reviews:
        if not isinstance(review.get("business_expert_review"), dict):
            raise RuntimeContractError(f"BUSINESS_EXPERT_REVIEW_REQUIRED:{review.get('object_id')}")
        if not isinstance(review.get("architecture_expert_review"), dict):
            raise RuntimeContractError(f"ARCHITECTURE_EXPERT_REVIEW_REQUIRED:{review.get('object_id')}")
        if not isinstance(review.get("object_operability_contract"), dict):
            raise RuntimeContractError(f"OBJECT_OPERABILITY_CONTRACT_REQUIRED:{review.get('object_id')}")
        definition = review.get("object_definition")
        if not isinstance(definition, dict) or definition.get("object_id") != review.get("object_id"):
            raise RuntimeContractError(f"EXPERT_OBJECT_DEFINITION_REQUIRED:{review.get('object_id')}")
        if definition.get("contract_version") != 2:
            raise RuntimeContractError(f"EXPERT_OBJECT_CONTRACT_VERSION_REQUIRED:{review.get('object_id')}")
        baseline = next(
            item for item in context.get("objects", [])
            if item.get("object_id") == review.get("object_id")
        )
        attributes = definition.get("attributes", [])
        attribute_ids = [item.get("attribute_id") for item in attributes]
        _unique(attribute_ids, "EXPERT_ATTRIBUTE_ID_DUPLICATE")
        source_attributes = baseline.get("source_attributes", [])
        missing_source_attributes = sorted(
            {item.get("attribute_id") for item in source_attributes} - set(attribute_ids)
        )
        if missing_source_attributes:
            raise RuntimeContractError(
                "EXPERT_SOURCE_ATTRIBUTE_OMITTED:" + ",".join(missing_source_attributes)
            )
        attributes_by_id = {item.get("attribute_id"): item for item in attributes}
        for source_attribute in source_attributes:
            projected = attributes_by_id[source_attribute["attribute_id"]]
            if projected.get("name") != source_attribute.get("name"):
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_NAME_DRIFT:{source_attribute['attribute_id']}"
                )
            if "FACT" not in projected.get("authority", []):
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_AUTHORITY_LOST:{source_attribute['attribute_id']}"
                )
            expected_source_contract = {
                "semantic_type": source_attribute.get("semantic_type"),
                "requiredness": source_attribute.get("requiredness"),
                "source_name": source_attribute.get("source_name"),
                "source_locator": source_attribute.get("source_locator"),
            }
            if projected.get("source_contract") != expected_source_contract:
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_CONTRACT_DRIFT:{source_attribute['attribute_id']}"
                )
            candidate = projected.get("expert_candidate")
            candidate_type = (candidate or {}).get("semantic_type", {}).get("name")
            if (
                not isinstance(candidate, dict)
                or candidate_type in {None, "", "SOURCE_UNSPECIFIED", "UNKNOWN", "UNSPECIFIED"}
                or candidate.get("requiredness") in {None, "", "SOURCE_UNSPECIFIED", "UNKNOWN", "UNSPECIFIED"}
                or candidate.get("definition_status") != "COMPLETE"
                or candidate.get("approval_status") not in {"ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"}
            ):
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_CANDIDATE_REQUIRED:{source_attribute['attribute_id']}"
                )
            source_type = source_attribute.get("semantic_type")
            source_requiredness = source_attribute.get("requiredness")
            expected_type = candidate_type if source_type == "SOURCE_UNSPECIFIED" else source_type
            expected_requiredness = (
                candidate["requiredness"]
                if source_requiredness == "SOURCE_UNSPECIFIED" else source_requiredness
            )
            if projected.get("semantic_type", {}).get("name") != expected_type:
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_ADOPTED_TYPE_DRIFT:{source_attribute['attribute_id']}"
                )
            if projected.get("requiredness") != expected_requiredness:
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_ADOPTED_REQUIREDNESS_DRIFT:{source_attribute['attribute_id']}"
                )
            if source_type == "SOURCE_UNSPECIFIED" and "EXPERT" not in projected.get("authority", []):
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_ADOPTED_AUTHORITY_MISSING:{source_attribute['attribute_id']}"
                )
            if projected.get("approval_status") != candidate.get("approval_status"):
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_ADOPTION_STATUS_DRIFT:{source_attribute['attribute_id']}"
                )
        source_attribute_ids = {
            item.get("attribute_id") for item in source_attributes
        }
        expert_attributes = [
            item for item in attributes
            if item.get("attribute_id") not in source_attribute_ids
        ]
        attribute_candidates = {
            item.get("candidate_id"): item
            for item in review.get("candidates", [])
            if item.get("category") == "ATTRIBUTE"
            and item.get("disposition") in {"APPLIED", "PROJECT_OPEN"}
        }
        for source_attribute in source_attributes:
            candidate_id = (
                attributes_by_id[source_attribute["attribute_id"]]
                .get("expert_candidate", {})
                .get("candidate_id")
            )
            if candidate_id not in attribute_candidates:
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_CANDIDATE_LINK_REQUIRED:{source_attribute['attribute_id']}"
                )
            candidate_status = (
                attributes_by_id[source_attribute["attribute_id"]]
                .get("expert_candidate", {})
                .get("approval_status")
            )
            disposition = attribute_candidates[candidate_id].get("disposition")
            if (
                candidate_status in {"ADOPTED_FOR_DESIGN", "APPROVED"}
                and disposition != "APPLIED"
            ) or (candidate_status == "PROJECT_OPEN" and disposition != "PROJECT_OPEN"):
                raise RuntimeContractError(
                    f"EXPERT_SOURCE_ATTRIBUTE_ADOPTION_DISPOSITION_DRIFT:{source_attribute['attribute_id']}"
                )
        for attribute in expert_attributes:
            if "EXPERT" not in attribute.get("authority", []):
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_AUTHORITY_REQUIRED:{attribute.get('attribute_id')}"
                )
            if not set(attribute.get("source_ids", [])) & set(attribute_candidates):
                raise RuntimeContractError(
                    f"EXPERT_ATTRIBUTE_CANDIDATE_LINK_REQUIRED:{attribute.get('attribute_id')}"
                )
            if attribute.get("source_contract") is not None:
                raise RuntimeContractError(
                    f"EXPERT_NEW_ATTRIBUTE_SOURCE_CONTRACT_FORBIDDEN:{attribute.get('attribute_id')}"
                )
        necessary_attributes = review.get("business_expert_review", {}).get(
            "necessary_attributes", []
        )
        searchable = {
            str(value).strip().casefold()
            for attribute in attributes
            for value in (
                attribute.get("attribute_id"), attribute.get("name"), attribute.get("code")
            )
            if value
        }
        missing_necessary = sorted(
            value for value in necessary_attributes
            if str(value).strip().casefold() not in searchable
        )
        if missing_necessary:
            raise RuntimeContractError(
                "EXPERT_NECESSARY_ATTRIBUTE_UNMODELED:"
                + str(review.get("object_id"))
                + ":"
                + ",".join(missing_necessary)
            )
        value_domains = definition.get("value_domains", [])
        domain_ids = [item.get("domain_id") for item in value_domains]
        _unique(domain_ids, "EXPERT_VALUE_DOMAIN_ID_DUPLICATE")
        domains_by_id = {item.get("domain_id"): item for item in value_domains}
        known_attributes = set(attribute_ids)
        for domain in value_domains:
            if not set(domain.get("bound_attribute_ids", [])) <= known_attributes:
                raise RuntimeContractError(f"EXPERT_VALUE_DOMAIN_ATTRIBUTE_UNKNOWN:{domain.get('domain_id')}")
            values = domain.get("values", [])
            if len(values) < 2:
                raise RuntimeContractError(
                    f"EXPERT_VALUE_DOMAIN_VALUES_INSUFFICIENT:{domain.get('domain_id')}"
                )
            codes = [item.get("code") for item in values]
            names = [item.get("name") for item in values]
            _unique(codes, "EXPERT_VALUE_DOMAIN_CODE_DUPLICATE")
            _unique(names, "EXPERT_VALUE_DOMAIN_NAME_DUPLICATE")
        known_domains = set(domain_ids)
        for attribute in attributes:
            if not set(attribute.get("value_domain_ids", [])) <= known_domains:
                raise RuntimeContractError(f"EXPERT_ATTRIBUTE_VALUE_DOMAIN_UNKNOWN:{attribute.get('attribute_id')}")
            candidate = attribute.get("expert_candidate") or {}
            if not set(candidate.get("value_domain_ids", [])) <= known_domains:
                raise RuntimeContractError(
                    f"EXPERT_CANDIDATE_VALUE_DOMAIN_UNKNOWN:{attribute.get('attribute_id')}"
                )
            classification_key = " ".join(
                str(value or "")
                for value in (
                    attribute.get("name"),
                    attribute.get("code"),
                    candidate.get("semantic_type", {}).get("name"),
                )
            )
            enum_like = bool(re.search(
                r"(枚举|代码表|分类|等级|类型|状态|enum|enumeration|code\s*list|classification|category|level|status)",
                classification_key,
                flags=re.IGNORECASE,
            ))
            candidate_domain_ids = candidate.get("value_domain_ids", [])
            if enum_like and not candidate_domain_ids:
                raise RuntimeContractError(
                    f"EXPERT_CLASSIFICATION_VALUE_DOMAIN_REQUIRED:{attribute.get('attribute_id')}"
                )
            for domain_id in candidate_domain_ids:
                domain = domains_by_id[domain_id]
                if attribute.get("attribute_id") not in domain.get("bound_attribute_ids", []):
                    raise RuntimeContractError(
                        f"EXPERT_VALUE_DOMAIN_REVERSE_LINK_REQUIRED:{domain_id}:{attribute.get('attribute_id')}"
                    )
                if "EXPERT" not in domain.get("authority", []):
                    raise RuntimeContractError(
                        f"EXPERT_VALUE_DOMAIN_AUTHORITY_REQUIRED:{domain_id}"
                    )
        for candidate in review.get("candidates", []):
            candidate_ids.append(candidate.get("candidate_id"))
            categories.add(candidate.get("category"))
            if review["object_id"] not in candidate.get("subject_ids", []):
                raise RuntimeContractError(f"EXPERT_CANDIDATE_SUBJECT_MISMATCH:{candidate.get('candidate_id')}")
            if not set(candidate.get("basis_fact_ids", [])) <= fact_ids:
                raise RuntimeContractError(f"EXPERT_CANDIDATE_FACT_UNKNOWN:{candidate.get('candidate_id')}")
            if not set(candidate.get("normative_ids", [])) <= normative_ids:
                raise RuntimeContractError(f"EXPERT_CANDIDATE_NORM_UNKNOWN:{candidate.get('candidate_id')}")
            if (
                candidate.get("risk") in {"HIGH", "CRITICAL"}
                and candidate.get("reversible") is False
                and candidate.get("disposition") == "APPLIED"
            ):
                raise RuntimeContractError(f"EXPERT_CANDIDATE_HUMAN_DECISION_REQUIRED:{candidate.get('candidate_id')}")
    _unique(candidate_ids, "EXPERT_CANDIDATE_ID_DUPLICATE")
    missing = sorted(EXPERT_CATEGORIES - categories)
    if missing:
        raise RuntimeContractError(f"EXPERT_CATEGORIES_MISSING:{','.join(missing)}")
    valid_evidence = fact_ids | set(candidate_ids) | {
        item.get("obligation_id")
        for standard in context.get("standards", [])
        for item in standard.get("obligations", [])
    }
    structured_items = [*relationships, *aggregates]
    for item in structured_items:
        identifier = next(
            (value for key, value in item.items() if key.endswith("_id") and key not in {"source_command_id", "subject_object_id", "target_object_id", "root_object_id", "actor_role_id", "result_state_id", "source_process_id", "source_step_id", "recovery_id", "goal_id", "outcome_id", "object_id", "parent_capability_id"}),
            "UNKNOWN",
        )
        if not set(item.get("source_ids", [])) <= valid_evidence:
            raise RuntimeContractError(f"EXPERT_STRUCTURED_EVIDENCE_UNKNOWN:{identifier}")


def knowledge_catalog(context: dict[str, Any]) -> dict[str, set[str]]:
    facts = {item["fact_id"] for item in context.get("facts", [])}
    experts = {
        candidate["candidate_id"]
        for contract in context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for candidate in review.get("candidates", [])
    }
    obligations = {
        obligation["obligation_id"]
        for standard in context.get("standards", [])
        if standard.get("status") == "CURRENT" and standard.get("applicability") == "APPLICABLE"
        for obligation in standard.get("obligations", [])
    }
    return {"SOURCE": facts, "EXPERT": experts, "NORMATIVE": obligations}


def validate_registry_plan(
    plan: dict[str, Any],
    stage: str,
    unit_id: str,
    context: dict[str, Any],
    allowed_target_kinds: set[str] | None = None,
) -> None:
    if plan.get("stage") != stage or plan.get("unit_id") != unit_id:
        raise RuntimeContractError("KNOWLEDGE_REGISTRY_SCOPE_MISMATCH")
    for key in (
        "parent_registry_sha256",
        "source_baseline_sha256",
        "expert_contract_sha256",
        "standard_applicability_sha256",
    ):
        if plan.get(key) != context.get(key):
            raise RuntimeContractError(f"KNOWLEDGE_REGISTRY_HASH_MISMATCH:{key}")
    assertions = plan.get("assertions")
    if not isinstance(assertions, list):
        raise RuntimeContractError("KNOWLEDGE_ASSERTIONS_REQUIRED")
    assertion_ids = [item.get("assertion_id") for item in assertions]
    _unique(assertion_ids, "KNOWLEDGE_ASSERTION_ID_DUPLICATE")
    catalog = knowledge_catalog(context)
    present_lenses = {item.get("lens") for item in assertions}
    for lens in ("SOURCE", "EXPERT", "NORMATIVE"):
        if catalog[lens] and lens not in present_lenses:
            raise RuntimeContractError(f"KNOWLEDGE_LENS_MISSING:{lens}")
    for assertion in assertions:
        lens = assertion.get("lens")
        ids = assertion.get("source_ids", [])
        if lens not in catalog or not ids or not set(ids) <= catalog[lens]:
            raise RuntimeContractError(f"KNOWLEDGE_ASSERTION_SOURCE_INVALID:{assertion.get('assertion_id')}")
        if assertion.get("disposition") not in PASSING_DISPOSITIONS:
            raise RuntimeContractError(f"KNOWLEDGE_ASSERTION_NOT_CLOSABLE:{assertion.get('assertion_id')}")
        target_kinds = assertion.get("target_kinds")
        if (
            not isinstance(target_kinds, list)
            or not target_kinds
            or not all(isinstance(item, str) for item in target_kinds)
        ):
            raise RuntimeContractError(
                f"KNOWLEDGE_ASSERTION_TARGET_KINDS_INVALID:{assertion.get('assertion_id')}"
            )
        if allowed_target_kinds is not None and not set(target_kinds) <= allowed_target_kinds:
            raise RuntimeContractError(
                f"KNOWLEDGE_ASSERTION_TARGET_KIND_FORBIDDEN:{assertion.get('assertion_id')}"
            )
        if assertion.get("lens") == "SOURCE":
            rationale = str(assertion.get("rationale", ""))
            blocks_overlay = bool(re.search(
                r"(?:不得|禁止|不允许).{0,24}(?:补充|扩展).{0,24}(?:类型|必填|值域|枚举)"
                r"|(?:forbid|must not|do not).{0,32}(?:expert|candidate|type|required|domain|enum)",
                rationale,
                flags=re.IGNORECASE,
            ))
            explicitly_allows_candidate = bool(re.search(
                r"(?:允许|可|必须|应当).{0,20}(?:专家候选|候选层)"
                r"|(?:expert|candidate).{0,20}(?:allow|required|must)",
                rationale,
                flags=re.IGNORECASE,
            ))
            if blocks_overlay and not explicitly_allows_candidate:
                raise RuntimeContractError(
                    "KNOWLEDGE_SOURCE_ASSERTION_EXPERT_OVERLAY_FORBIDDEN:"
                    + str(assertion.get("assertion_id"))
                )


def settle_registry(
    artifact: dict[str, Any], plan: dict[str, Any], context: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    validate_registry_plan(plan, plan.get("stage", ""), artifact.get("unit_id", ""), context)
    catalog = knowledge_catalog(context)
    errors: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    consumed_by_kind: dict[str, dict[str, set[str]]] = {
        lens: {} for lens in ("SOURCE", "EXPERT", "NORMATIVE")
    }
    expert_by_id = {
        candidate["candidate_id"]: candidate
        for contract in context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for candidate in review.get("candidates", [])
    }
    if plan.get("stage") == "master-prd":
        expected_objects = [item["object_id"] for item in context.get("objects", [])]
        actual_objects = [
            item.get("id")
            for item in artifact.get("semantic_manifest", {}).get("elements", [])
            if item.get("kind") == "OBJ"
        ]
        if actual_objects != expected_objects:
            errors.append({"code": "MASTER_OBJECT_BASELINE_MISMATCH", "expected": expected_objects, "actual": actual_objects})
    for standard in context.get("standards", []):
        if standard.get("applicability") == "OPEN" or standard.get("status") == "STATUS_UNVERIFIED":
            errors.append({"code": "NORMATIVE_APPLICABILITY_OPEN", "standard_id": standard.get("standard_id")})
    for contract in context.get("expert_contracts", []):
        for review in contract.get("object_reviews", []):
            for candidate in review.get("candidates", []):
                if candidate.get("disposition") == "PROJECT_OPEN":
                    errors.append({"code": "EXPERT_CANDIDATE_OPEN", "candidate_id": candidate.get("candidate_id")})
                elif candidate.get("disposition") == "BLOCKED":
                    errors.append({"code": "EXPERT_CANDIDATE_BLOCKED", "candidate_id": candidate.get("candidate_id")})
    for assertion in plan.get("assertions", []):
        if assertion.get("disposition") == "PROJECT_OPEN":
            errors.append({"code": "KNOWLEDGE_ASSERTION_OPEN", "assertion_id": assertion.get("assertion_id")})
    for element in artifact.get("semantic_manifest", {}).get("elements", []):
        links = element.get("knowledge_links", {})
        source_ids = links.get("source_fact_ids", [])
        expert_ids = links.get("expert_candidate_ids", [])
        normative_ids = links.get("normative_obligation_ids", [])
        lens_values = {"SOURCE": source_ids, "EXPERT": expert_ids, "NORMATIVE": normative_ids}
        for lens, ids in lens_values.items():
            unknown = sorted(set(ids) - catalog[lens])
            if unknown:
                errors.append({"code": "KNOWLEDGE_REFERENCE_UNKNOWN", "target_id": element.get("id"), "lens": lens, "ids": unknown})
            consumed_by_kind[lens].setdefault(str(element.get("kind")), set()).update(ids)
        authorities = set(element.get("authority", []))
        if "DESIGN_DERIVED" in authorities:
            if len(authorities) != 1:
                errors.append({"code": "DESIGN_DERIVED_AUTHORITY_MIXED", "target_id": element.get("id")})
            if not element.get("upstream_ids"):
                errors.append({"code": "DESIGN_DERIVED_UPSTREAM_MISSING", "target_id": element.get("id")})
            if any(lens_values.values()):
                errors.append({"code": "DESIGN_DERIVED_DIRECT_EVIDENCE_INVALID", "target_id": element.get("id")})
        for authority, lens in (("FACT", "SOURCE"), ("EXPERT", "EXPERT"), ("NORMATIVE", "NORMATIVE")):
            if authority in authorities and not lens_values[lens]:
                errors.append({"code": "KNOWLEDGE_LENS_EVIDENCE_MISSING", "target_id": element.get("id"), "lens": lens})
        krec_ids = [f"KREC-{identifier[4:]}" for identifier in expert_ids]
        reviews.append(
            {
                "target_id": element.get("id"),
                "element_kind": element.get("kind"),
                "source_lens": {"disposition": "APPLIED" if source_ids else "NOT_APPLICABLE", "basis_ids": source_ids},
                "expert_lens": {
                    "disposition": (
                        "PROJECT_OPEN" if any(
                            expert_by_id[identifier].get("disposition") == "PROJECT_OPEN"
                            for identifier in expert_ids if identifier in expert_by_id
                        ) else "APPLIED" if krec_ids else "NOT_APPLICABLE"
                    ),
                    "recommendation_ids": krec_ids,
                },
                "normative_lens": {"disposition": "APPLIED" if normative_ids else "NOT_APPLICABLE", "obligation_ids": normative_ids},
                "semantic_closure": {"status": "OPEN" if any(
                    expert_by_id[identifier].get("disposition") == "PROJECT_OPEN"
                    for identifier in expert_ids if identifier in expert_by_id
                ) else "PASS"},
            }
        )
    for assertion in plan.get("assertions", []):
        if assertion["disposition"] in {"APPLIED", "INHERITED"}:
            eligible = set().union(*(
                consumed_by_kind[assertion["lens"]].get(kind, set())
                for kind in assertion["target_kinds"]
            ))
            missing = sorted(set(assertion["source_ids"]) - eligible)
            if missing:
                errors.append({
                    "code": "KNOWLEDGE_ASSERTION_NOT_PROJECTED",
                    "assertion_id": assertion["assertion_id"],
                    "ids": missing,
                    "target_kinds": assertion["target_kinds"],
                })
    targets_by_rex: dict[str, list[str]] = {}
    normative_projections: list[dict[str, Any]] = []
    for element in artifact.get("semantic_manifest", {}).get("elements", []):
        links = element.get("knowledge_links", {})
        for rex_id in links.get("expert_candidate_ids", []):
            targets_by_rex.setdefault(rex_id, []).append(element["id"])
        for obligation_id in links.get("normative_obligation_ids", []):
            projection_key = {
                "stage": plan["stage"], "unit_id": artifact["unit_id"],
                "obligation_id": obligation_id, "target_id": element["id"],
            }
            normative_projections.append({
                "nproj_id": f"NPROJ-{sha256_value(projection_key)[:16].upper()}",
                "obligation_id": obligation_id,
                "stage": plan["stage"],
                "unit_id": artifact["unit_id"],
                "target_id": element["id"],
                "target_kind": element["kind"],
                "disposition": "APPLIED",
            })
    knowledge_recommendations = []
    for rex_id, target_ids in sorted(targets_by_rex.items()):
        candidate = expert_by_id.get(rex_id)
        if candidate is None:
            # An Author may reference a REX that was not accepted by the
            # Registrar.  This is a deterministic knowledge-contract failure,
            # not a Python KeyError; preserve it for the Gate and recovery
            # ledger so the request can be rejected/reworked cleanly.
            errors.append({
                "code": "KNOWLEDGE_EXPERT_CANDIDATE_NOT_REGISTERED",
                "candidate_id": rex_id,
                "target_ids": sorted(set(target_ids)),
            })
            continue
        knowledge_recommendations.append({
            "krec_id": f"KREC-{rex_id[4:]}",
            "source_rex_id": rex_id,
            "stage": plan["stage"],
            "unit_id": artifact["unit_id"],
            "category": candidate["category"],
            "recommendation": candidate["recommendation"],
            "target_ids": sorted(set(target_ids)),
            "disposition": candidate["disposition"],
        })
    open_items = [
        {
            "open_id": f"OPEN-{assertion['assertion_id'][8:]}",
            "source_id": assertion["assertion_id"],
            "source_kind": "KASSERT",
            "status": "OPEN",
            "owner": "PROJECT_OWNER",
            "closure_condition": assertion["rationale"],
        }
        for assertion in plan.get("assertions", [])
        if assertion.get("disposition") == "PROJECT_OPEN"
    ]
    open_items.extend({
        "open_id": f"OPEN-{candidate['candidate_id']}",
        "source_id": candidate["candidate_id"],
        "source_kind": "REX",
        "status": "OPEN",
        "owner": "PROJECT_OWNER",
        "closure_condition": candidate["rationale"],
    } for candidate in expert_by_id.values() if candidate.get("disposition") == "PROJECT_OPEN")
    registry = {
        "schema_version": 1,
        "status": "FAIL" if errors else "PASS",
        "stage": plan["stage"],
        "unit_id": artifact["unit_id"],
        "parent_registry_sha256": plan.get("parent_registry_sha256"),
        "source_baseline_sha256": context.get("source_baseline_sha256"),
        "expert_contract_sha256": context.get("expert_contract_sha256"),
        "standard_applicability_sha256": context.get("standard_applicability_sha256"),
        "assertions": plan["assertions"],
        "knowledge_recommendations": knowledge_recommendations,
        "normative_projections": normative_projections,
        "open_items": open_items,
        "element_reviews": reviews,
        "errors": errors,
        "candidate_sha256": sha256_value(artifact),
    }
    registry["registry_sha256"] = sha256_value(registry)
    return registry, errors


def write_registry(session_dir: Path, registry: dict[str, Any]) -> Path:
    path = session_dir / "evidence" / f"{registry['unit_id']}-knowledge-registry.json"
    atomic_write_json(path, registry)
    return path


def validate_registry_integrity(registry: dict[str, Any]) -> None:
    declared = registry.get("registry_sha256")
    payload = {key: value for key, value in registry.items() if key != "registry_sha256"}
    if not isinstance(declared, str) or sha256_value(payload) != declared:
        raise RuntimeContractError("KNOWLEDGE_REGISTRY_CONTENT_HASH_MISMATCH")
