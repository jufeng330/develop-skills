import re
from typing import Any


ATTRIBUTE_TABLE_COLUMNS = [
    "属性标识", "业务名称", "英文标识", "来源类型", "专家候选类型", "必填性建议",
    "候选值域/代码表",
]
_UNSPECIFIED = {"", "SOURCE_UNSPECIFIED", "UNKNOWN", "UNSPECIFIED"}
_CLASSIFICATION_ATTRIBUTE = re.compile(
    r"(枚举|代码表|分类|等级|类型|状态|enum|enumeration|code\s*list|classification|category|level|status)",
    re.IGNORECASE,
)


def _markdown_table_rows(document: str, columns: list[str]) -> dict[str, list[str]]:
    """Return rows from the exact semantic attribute table, keyed by stable ID."""
    lines = document.splitlines()
    rows: dict[str, list[str]] = {}
    for index, line in enumerate(lines):
        cells = [item.strip() for item in line.strip().strip("|").split("|")]
        if cells != columns or index + 1 >= len(lines):
            continue
        separator = [item.strip() for item in lines[index + 1].strip().strip("|").split("|")]
        if len(separator) != len(columns) or not all(re.fullmatch(r":?-{3,}:?", item) for item in separator):
            continue
        for row_line in lines[index + 2:]:
            if not row_line.strip().startswith("|"):
                break
            row = [item.strip() for item in row_line.strip().strip("|").split("|")]
            if len(row) != len(columns):
                continue
            identifier = row[0].strip("` ")
            if identifier:
                rows[identifier] = row
    return rows


def _semantic_contains(current: Any, expected: Any) -> bool:
    """Whether current preserves every expert-authored semantic atom.

    Authors may add normative overlays or later-stage detail, but they may not
    weaken, rename, collapse or delete the accepted Domain Expert contract.
    Lists are treated as ordered only for scalar contracts; structured lists
    are matched by their stable ``*_id`` identity when available.
    """
    if isinstance(expected, dict):
        return isinstance(current, dict) and all(
            key in current and _semantic_contains(current[key], value)
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        if not isinstance(current, list):
            return False
        if all(isinstance(item, dict) for item in expected):
            for expected_item in expected:
                identity_key = next(
                    (key for key in expected_item if key.endswith("_id") and expected_item.get(key)),
                    None,
                )
                candidates = (
                    [item for item in current if item.get(identity_key) == expected_item.get(identity_key)]
                    if identity_key else current
                )
                if not any(_semantic_contains(item, expected_item) for item in candidates):
                    return False
            return True
        return all(item in current for item in expected)
    return current == expected


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    errors = []
    headings = {
        match.group(1).strip()
        for line in artifact.get("document", "").splitlines()
        if (match := re.fullmatch(r"#{1,6}\s+(.+?)\s*", line.strip()))
    }
    for heading in profile.get("forbidden_master_headings", []):
        if heading in headings:
            errors.append({"code": "MASTER_FORBIDDEN_HEADING", "heading": heading})
    for element in artifact.get("semantic_manifest", {}).get("elements", []):
        if element.get("kind") in {"OBJ", "RULE", "PROC"} and not element.get("upstream_ids"):
            errors.append({"code": "MASTER_ELEMENT_UPSTREAM_REQUIRED", "id": element.get("id")})
    return errors


def validate_object_model(
    artifact: dict[str, Any], knowledge_context: dict[str, Any]
) -> list[dict[str, Any]]:
    """Validate lossless object semantics without restricting domain vocabulary."""
    errors: list[dict[str, Any]] = []
    model = artifact.get("object_model")
    if not isinstance(model, dict):
        return [{"code": "MASTER_OBJECT_MODEL_REQUIRED"}]
    expected_objects = list(knowledge_context.get("objects", []))
    actual_objects = model.get("objects", [])
    expected_ids = [item.get("object_id") for item in expected_objects]
    actual_ids = [item.get("object_id") for item in actual_objects]
    if actual_ids != expected_ids:
        errors.append({
            "code": "MASTER_OBJECT_MODEL_SET_MISMATCH",
            "expected": expected_ids,
            "actual": actual_ids,
        })
        return errors

    elements = artifact.get("semantic_manifest", {}).get("elements", [])
    element_by_id = {item.get("id"): item for item in elements}
    document = artifact.get("document", "")
    attribute_rows = _markdown_table_rows(document, ATTRIBUTE_TABLE_COLUMNS)
    if not attribute_rows:
        errors.append({"code": "MASTER_ATTRIBUTE_TABLE_REQUIRED"})
    expert_by_object = {
        review.get("object_id"): review.get("object_definition", {})
        for contract in knowledge_context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
    }
    valid_evidence = {
        item.get("fact_id") for item in knowledge_context.get("facts", [])
    }
    valid_evidence.update(
        candidate.get("candidate_id")
        for contract in knowledge_context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for candidate in review.get("candidates", [])
    )
    valid_evidence.update(
        obligation.get("obligation_id")
        for standard in knowledge_context.get("standards", [])
        for obligation in standard.get("obligations", [])
    )

    for baseline, current in zip(expected_objects, actual_objects):
        object_id = current.get("object_id")
        attributes = current.get("attributes", [])
        attribute_ids = [item.get("attribute_id") for item in attributes]
        if len(attribute_ids) != len(set(attribute_ids)):
            errors.append({"code": "MASTER_OBJECT_ATTRIBUTE_DUPLICATE", "id": object_id})
        attribute_by_id = {item.get("attribute_id"): item for item in attributes}
        for source_attribute in baseline.get("source_attributes", []):
            attribute_id = source_attribute.get("attribute_id")
            projected = attribute_by_id.get(attribute_id)
            if not projected:
                errors.append({
                    "code": "MASTER_SOURCE_ATTRIBUTE_OMITTED",
                    "id": attribute_id,
                    "object_id": object_id,
                })
                continue
            if projected.get("name") != source_attribute.get("name"):
                errors.append({
                    "code": "MASTER_SOURCE_ATTRIBUTE_NAME_DRIFT", "id": attribute_id,
                })
            if "FACT" not in projected.get("authority", []):
                errors.append({
                    "code": "MASTER_SOURCE_ATTRIBUTE_AUTHORITY_LOST", "id": attribute_id,
                })
            if model.get("contract_version", 1) >= 2:
                source_contract = projected.get("source_contract")
                expected_source_contract = {
                    "semantic_type": source_attribute.get("semantic_type"),
                    "requiredness": source_attribute.get("requiredness"),
                    "source_name": source_attribute.get("source_name"),
                    "source_locator": source_attribute.get("source_locator"),
                }
                if source_contract != expected_source_contract:
                    errors.append({
                        "code": "MASTER_SOURCE_ATTRIBUTE_CONTRACT_DRIFT", "id": attribute_id,
                    })
                candidate = projected.get("expert_candidate")
                candidate_type = (candidate or {}).get("semantic_type", {}).get("name")
                source_type = source_attribute.get("semantic_type")
                source_requiredness = source_attribute.get("requiredness")
                expected_type = candidate_type if source_type == "SOURCE_UNSPECIFIED" else source_type
                expected_requiredness = (
                    (candidate or {}).get("requiredness")
                    if source_requiredness == "SOURCE_UNSPECIFIED" else source_requiredness
                )
                if projected.get("semantic_type", {}).get("name") != expected_type:
                    errors.append({"code": "MASTER_ATTRIBUTE_ADOPTED_TYPE_DRIFT", "id": attribute_id})
                if projected.get("requiredness") != expected_requiredness:
                    errors.append({"code": "MASTER_ATTRIBUTE_ADOPTED_REQUIREDNESS_DRIFT", "id": attribute_id})
                if source_type == "SOURCE_UNSPECIFIED" and "EXPERT" not in projected.get("authority", []):
                    errors.append({"code": "MASTER_ATTRIBUTE_ADOPTED_AUTHORITY_MISSING", "id": attribute_id})
                if isinstance(candidate, dict) and projected.get("approval_status") != candidate.get("approval_status"):
                    errors.append({"code": "MASTER_ATTRIBUTE_ADOPTION_STATUS_DRIFT", "id": attribute_id})
                frozen_expert_attribute = next(
                    (
                        item for item in expert_by_object.get(object_id, {}).get("attributes", [])
                        if item.get("attribute_id") == attribute_id
                    ),
                    None,
                )
                inherited_open_candidate = (
                    isinstance(candidate, dict)
                    and candidate.get("definition_status") == "PARTIAL"
                    and candidate.get("approval_status") == "PROJECT_OPEN"
                    and projected == frozen_expert_attribute
                    and candidate_type not in _UNSPECIFIED
                    and candidate.get("requiredness") not in _UNSPECIFIED
                )
                if inherited_open_candidate:
                    errors.append({
                        "code": "MASTER_FROZEN_EXPERT_CANDIDATE_PARTIAL",
                        "id": attribute_id,
                        "candidate_id": candidate.get("candidate_id"),
                    })
                elif (
                    not isinstance(candidate, dict)
                    or candidate_type in _UNSPECIFIED
                    or candidate.get("requiredness") in _UNSPECIFIED
                    or candidate.get("definition_status") != "COMPLETE"
                ):
                    errors.append({
                        "code": "MASTER_SOURCE_ATTRIBUTE_EXPERT_CANDIDATE_REQUIRED",
                        "id": attribute_id,
                    })
        expert = expert_by_object.get(object_id, {})
        if expert and not _semantic_contains(current, expert):
            errors.append({
                "code": "MASTER_EXPERT_OBJECT_FIELD_DRIFT",
                "object_id": object_id,
            })
        expected_expert_attributes = {
            item.get("attribute_id") for item in expert.get("attributes", [])
        }
        missing_expert = sorted(expected_expert_attributes - set(attribute_ids))
        if missing_expert:
            errors.append({
                "code": "MASTER_EXPERT_ATTRIBUTE_OMITTED",
                "object_id": object_id,
                "ids": missing_expert,
            })
        domains = current.get("value_domains", [])
        domain_ids = [item.get("domain_id") for item in domains]
        if len(domain_ids) != len(set(domain_ids)):
            errors.append({"code": "MASTER_VALUE_DOMAIN_DUPLICATE", "id": object_id})
        expected_domains = {
            item.get("domain_id") for item in expert.get("value_domains", [])
        }
        missing_domains = sorted(expected_domains - set(domain_ids))
        if missing_domains:
            errors.append({
                "code": "MASTER_EXPERT_VALUE_DOMAIN_OMITTED",
                "object_id": object_id,
                "ids": missing_domains,
            })
        domain_by_id = {item.get("domain_id"): item for item in domains}
        for attribute in attributes:
            attribute_id = attribute.get("attribute_id")
            if not set(attribute.get("source_ids", [])) <= valid_evidence:
                errors.append({"code": "MASTER_OBJECT_EVIDENCE_UNKNOWN", "id": attribute_id})
            manifest = element_by_id.get(attribute_id)
            if not manifest or manifest.get("kind") != "ATTR" or object_id not in manifest.get("upstream_ids", []):
                errors.append({"code": "MASTER_ATTRIBUTE_MANIFEST_MISSING", "id": attribute_id})
            if attribute.get("name") not in document or attribute_id not in document:
                errors.append({"code": "MASTER_ATTRIBUTE_DOCUMENT_MISSING", "id": attribute_id})
            row = attribute_rows.get(attribute_id)
            if not row or any(not cell or cell in {"-", "—", "待确认"} for cell in row):
                errors.append({"code": "MASTER_ATTRIBUTE_TABLE_ROW_INCOMPLETE", "id": attribute_id})
            for domain_id in attribute.get("value_domain_ids", []):
                domain = domain_by_id.get(domain_id)
                if not domain or attribute_id not in domain.get("bound_attribute_ids", []):
                    errors.append({
                        "code": "MASTER_ATTRIBUTE_VALUE_DOMAIN_INVALID",
                        "id": attribute_id,
                        "domain_id": domain_id,
                    })
            candidate = attribute.get("expert_candidate") or {}
            for domain_id in candidate.get("value_domain_ids", []):
                domain = domain_by_id.get(domain_id)
                if not domain or attribute_id not in domain.get("bound_attribute_ids", []):
                    errors.append({
                        "code": "MASTER_EXPERT_CANDIDATE_VALUE_DOMAIN_INVALID",
                        "id": attribute_id, "domain_id": domain_id,
                    })
            classification_key = " ".join(str(value or "") for value in (
                attribute.get("name"), attribute.get("code"),
                candidate.get("semantic_type", {}).get("name"),
            ))
            if model.get("contract_version", 1) >= 2 and _CLASSIFICATION_ATTRIBUTE.search(classification_key):
                candidate_domains = candidate.get("value_domain_ids", [])
                if not candidate_domains:
                    errors.append({
                        "code": "MASTER_CLASSIFICATION_VALUE_DOMAIN_REQUIRED", "id": attribute_id,
                    })
        for domain in domains:
            domain_id = domain.get("domain_id")
            values = domain.get("values", [])
            codes = [item.get("code") for item in values]
            if len(values) < 2 or len(codes) != len(set(codes)):
                errors.append({"code": "MASTER_VALUE_DOMAIN_VALUES_INVALID", "id": domain_id})
            manifest = element_by_id.get(domain_id)
            if not manifest or manifest.get("kind") != "ENUM":
                errors.append({"code": "MASTER_VALUE_DOMAIN_MANIFEST_MISSING", "id": domain_id})
            required_terms = [domain_id, domain.get("name"), *codes, *[item.get("name") for item in values]]
            if any(term not in document for term in required_terms if term):
                errors.append({"code": "MASTER_VALUE_DOMAIN_DOCUMENT_MISSING", "id": domain_id})

    relationship_status = model.get("relationship_applicability", {}).get("status")
    relationships = model.get("relationships", [])
    if relationship_status == "APPLICABLE" and not relationships:
        errors.append({"code": "MASTER_RELATIONSHIP_REQUIRED"})
    if relationship_status == "NOT_APPLICABLE" and relationships:
        errors.append({"code": "MASTER_RELATIONSHIP_APPLICABILITY_CONFLICT"})
    relationship_ids = [item.get("relationship_id") for item in relationships]
    if len(relationship_ids) != len(set(relationship_ids)):
        errors.append({"code": "MASTER_RELATIONSHIP_DUPLICATE"})
    expected_relationships = {
        item.get("relationship_id"): item
        for item in knowledge_context.get("source_relationships", [])
    }
    for contract in knowledge_context.get("expert_contracts", []):
        for item in contract.get("relationship_model", {}).get("relationships", []):
            expected_relationships[item.get("relationship_id")] = item
    missing_relationships = sorted(set(expected_relationships) - set(relationship_ids))
    if missing_relationships:
        errors.append({
            "code": "MASTER_RELATIONSHIP_OMITTED", "ids": missing_relationships,
        })
    known_objects = set(actual_ids) | {
        item["object_id"] for item in knowledge_context.get("external_object_refs", [])
    }
    for relationship in relationships:
        relationship_id = relationship.get("relationship_id")
        endpoints = {
            relationship.get("source_object_id"), relationship.get("target_object_id")
        }
        if not endpoints <= known_objects:
            errors.append({"code": "MASTER_RELATIONSHIP_OBJECT_UNKNOWN", "id": relationship_id})
        expected = expected_relationships.get(relationship_id)
        if expected and not _semantic_contains(relationship, expected):
            errors.append({
                "code": "MASTER_EXPERT_RELATIONSHIP_FIELD_DRIFT",
                "id": relationship_id,
            })
        if expected:
            for key in (
                "name", "source_object_id", "target_object_id",
                "source_cardinality", "target_cardinality", "ownership",
            ):
                expected_value = expected.get(key)
                actual_value = relationship.get(key)
                if isinstance(actual_value, dict):
                    actual_value = actual_value.get("name")
                if isinstance(expected_value, dict):
                    expected_value = expected_value.get("name")
                if actual_value != expected_value:
                    errors.append({
                        "code": "MASTER_RELATIONSHIP_SEMANTIC_DRIFT",
                        "id": relationship_id, "field": key,
                    })
        if not set(relationship.get("source_ids", [])) <= valid_evidence:
            errors.append({"code": "MASTER_RELATIONSHIP_EVIDENCE_UNKNOWN", "id": relationship_id})
        manifest = element_by_id.get(relationship_id)
        if not manifest or manifest.get("kind") != "REL" or not endpoints <= set(manifest.get("upstream_ids", [])):
            errors.append({"code": "MASTER_RELATIONSHIP_MANIFEST_MISSING", "id": relationship_id})
        required_terms = [
            relationship_id, relationship.get("name"),
            relationship.get("source_cardinality", {}).get("name"),
            relationship.get("target_cardinality", {}).get("name"),
            relationship.get("ownership", {}).get("name"),
        ]
        if any(term not in document for term in required_terms if term):
            errors.append({"code": "MASTER_RELATIONSHIP_DOCUMENT_MISSING", "id": relationship_id})

    aggregate_status = model.get("aggregate_applicability", {}).get("status")
    aggregates = model.get("aggregate_boundaries", [])
    if aggregate_status == "APPLICABLE" and not aggregates:
        errors.append({"code": "MASTER_AGGREGATE_REQUIRED"})
    if aggregate_status == "NOT_APPLICABLE" and aggregates:
        errors.append({"code": "MASTER_AGGREGATE_APPLICABILITY_CONFLICT"})
    aggregate_ids = [item.get("aggregate_id") for item in aggregates]
    if len(aggregate_ids) != len(set(aggregate_ids)):
        errors.append({"code": "MASTER_AGGREGATE_DUPLICATE"})
    expected_aggregates = {
        item.get("aggregate_id"): item
        for contract in knowledge_context.get("expert_contracts", [])
        for item in contract.get("relationship_model", {}).get("aggregate_boundaries", [])
    }
    missing_aggregates = sorted(set(expected_aggregates) - set(aggregate_ids))
    if missing_aggregates:
        errors.append({"code": "MASTER_AGGREGATE_OMITTED", "ids": missing_aggregates})
    occupied: set[str] = set()
    for aggregate in aggregates:
        aggregate_id = aggregate.get("aggregate_id")
        root = aggregate.get("root_object_id")
        members = set(aggregate.get("member_object_ids", []))
        if root not in members or not members <= known_objects:
            errors.append({"code": "MASTER_AGGREGATE_BOUNDARY_INVALID", "id": aggregate_id})
        if occupied & members:
            errors.append({
                "code": "MASTER_AGGREGATE_MEMBER_DUPLICATE",
                "id": aggregate_id, "members": sorted(occupied & members),
            })
        occupied.update(members)
        expected = expected_aggregates.get(aggregate_id)
        if expected and not _semantic_contains(aggregate, expected):
            errors.append({
                "code": "MASTER_EXPERT_AGGREGATE_FIELD_DRIFT",
                "id": aggregate_id,
            })
        if expected and (
            root != expected.get("root_object_id")
            or members != set(expected.get("member_object_ids", []))
        ):
            errors.append({"code": "MASTER_AGGREGATE_SEMANTIC_DRIFT", "id": aggregate_id})
        manifest = element_by_id.get(aggregate_id)
        if not manifest or manifest.get("kind") != "AGG" or not members <= set(manifest.get("upstream_ids", [])):
            errors.append({"code": "MASTER_AGGREGATE_MANIFEST_MISSING", "id": aggregate_id})
        required_terms = [aggregate_id, aggregate.get("name"), root, *aggregate.get("invariants", [])]
        if any(term not in document for term in required_terms if term):
            errors.append({"code": "MASTER_AGGREGATE_DOCUMENT_MISSING", "id": aggregate_id})

    goal_model = artifact.get("goal_model")
    if not isinstance(goal_model, dict):
        errors.append({"code": "MASTER_GOAL_MODEL_REQUIRED"})
        return errors
    goals = goal_model.get("goals", [])
    outcomes = goal_model.get("outcomes", [])
    signals = goal_model.get("signals", [])
    applicability = goal_model.get("applicability", {}).get("status")
    if applicability == "APPLICABLE" and (not goals or not outcomes or not signals):
        errors.append({"code": "MASTER_GOAL_MEASUREMENT_CHAIN_REQUIRED"})
    if applicability == "NOT_APPLICABLE" and (goals or outcomes or signals):
        errors.append({"code": "MASTER_GOAL_APPLICABILITY_CONFLICT"})
    goal_ids = [item.get("goal_id") for item in goals]
    outcome_ids = [item.get("outcome_id") for item in outcomes]
    signal_ids = [item.get("signal_id") for item in signals]
    if len(goal_ids) != len(set(goal_ids)):
        errors.append({"code": "MASTER_GOAL_DUPLICATE"})
    if len(outcome_ids) != len(set(outcome_ids)):
        errors.append({"code": "MASTER_OUTCOME_DUPLICATE"})
    if len(signal_ids) != len(set(signal_ids)):
        errors.append({"code": "MASTER_SIGNAL_DUPLICATE"})
    source_goals = {item.get("goal_id"): item for item in knowledge_context.get("source_goals", [])}
    expected_goals = dict(source_goals)
    expert_goals: dict[str, dict[str, Any]] = {}
    expected_outcomes: dict[str, dict[str, Any]] = {}
    expected_signals: dict[str, dict[str, Any]] = {}
    for contract in knowledge_context.get("expert_contracts", []):
        for item in contract.get("goal_model", {}).get("goals", []):
            expected_goals[item.get("goal_id")] = item
            expert_goals[item.get("goal_id")] = item
        for item in contract.get("goal_model", {}).get("outcomes", []):
            expected_outcomes[item.get("outcome_id")] = item
        for item in contract.get("goal_model", {}).get("signals", []):
            expected_signals[item.get("signal_id")] = item
    missing_goals = sorted(set(expected_goals) - set(goal_ids))
    if missing_goals:
        errors.append({"code": "MASTER_GOAL_OMITTED", "ids": missing_goals})
    missing_outcomes = sorted(set(expected_outcomes) - set(outcome_ids))
    if missing_outcomes:
        errors.append({"code": "MASTER_OUTCOME_OMITTED", "ids": missing_outcomes})
    missing_signals = sorted(set(expected_signals) - set(signal_ids))
    if missing_signals:
        errors.append({"code": "MASTER_SIGNAL_OMITTED", "ids": missing_signals})
    for goal in goals:
        goal_id = goal.get("goal_id")
        expected = expected_goals.get(goal_id)
        expert_expected = expert_goals.get(goal_id)
        if expert_expected and not _semantic_contains(goal, expert_expected):
            errors.append({
                "code": "MASTER_EXPERT_GOAL_FIELD_DRIFT", "id": goal_id,
            })
        if expected and any(goal.get(key) != expected.get(key) for key in ("name", "problem", "beneficiaries", "desired_change")):
            errors.append({"code": "MASTER_GOAL_SEMANTIC_DRIFT", "id": goal_id})
        if not set(goal.get("source_ids", [])) <= valid_evidence:
            errors.append({"code": "MASTER_GOAL_EVIDENCE_UNKNOWN", "id": goal_id})
        manifest = element_by_id.get(goal_id)
        if not manifest or manifest.get("kind") != "GOAL":
            errors.append({"code": "MASTER_GOAL_MANIFEST_MISSING", "id": goal_id})
        if any(value not in document for value in (goal_id, goal.get("name"), goal.get("problem"), goal.get("desired_change")) if value):
            errors.append({"code": "MASTER_GOAL_DOCUMENT_MISSING", "id": goal_id})
    goal_set = set(goal_ids)
    for outcome in outcomes:
        outcome_id = outcome.get("outcome_id")
        expected = expected_outcomes.get(outcome_id)
        if expected and not _semantic_contains(outcome, expected):
            errors.append({
                "code": "MASTER_EXPERT_OUTCOME_FIELD_DRIFT", "id": outcome_id,
            })
        if outcome.get("goal_id") not in goal_set:
            errors.append({"code": "MASTER_OUTCOME_GOAL_UNKNOWN", "id": outcome_id})
        manifest = element_by_id.get(outcome_id)
        if not manifest or manifest.get("kind") != "OUTCOME" or outcome.get("goal_id") not in manifest.get("upstream_ids", []):
            errors.append({"code": "MASTER_OUTCOME_MANIFEST_MISSING", "id": outcome_id})
        if any(value not in document for value in (outcome_id, outcome.get("success_condition"), outcome.get("time_horizon")) if value):
            errors.append({"code": "MASTER_OUTCOME_DOCUMENT_MISSING", "id": outcome_id})
    outcome_set = set(outcome_ids)
    for signal in signals:
        signal_id = signal.get("signal_id")
        expected = expected_signals.get(signal_id)
        if expected and not _semantic_contains(signal, expected):
            errors.append({
                "code": "MASTER_EXPERT_SIGNAL_FIELD_DRIFT", "id": signal_id,
            })
        if signal.get("outcome_id") not in outcome_set:
            errors.append({"code": "MASTER_SIGNAL_OUTCOME_UNKNOWN", "id": signal_id})
        manifest = element_by_id.get(signal_id)
        if not manifest or manifest.get("kind") != "SIGNAL" or signal.get("outcome_id") not in manifest.get("upstream_ids", []):
            errors.append({"code": "MASTER_SIGNAL_MANIFEST_MISSING", "id": signal_id})
        required_terms = [
            signal_id, signal.get("metric_type", {}).get("name"),
            signal.get("metric_definition"), signal.get("measurement_method"),
            signal.get("unit"), signal.get("baseline"), signal.get("target"),
            signal.get("measurement_period"), signal.get("falsification_condition"),
        ]
        if any(value not in document for value in required_terms if value):
            errors.append({"code": "MASTER_SIGNAL_DOCUMENT_MISSING", "id": signal_id})
    business_model = artifact.get("business_semantic_model")
    if not isinstance(business_model, dict):
        errors.append({"code": "MASTER_BUSINESS_SEMANTIC_MODEL_REQUIRED"})
        return errors
    section_contracts = {
        "capability": [("capabilities", "capability_id", "CAP")],
        "role": [("roles", "role_id", "ROLE")],
        "rule": [("rules", "rule_id", "RULE")],
        "process": [("processes", "process_id", "PROC")],
        "lifecycle": [("states", "state_id", "STATE"), ("transitions", "transition_id", "TRANS")],
        "behavior": [("commands", "command_id", "CMD"), ("events", "event_id", "EVENT")],
        "exception_recovery": [("exceptions", "exception_id", "BEXC"), ("recoveries", "recovery_id", "RECOVERY")],
    }
    items_by_id: dict[str, dict[str, Any]] = {}
    item_kind: dict[str, str] = {}
    for section_name, contracts in section_contracts.items():
        section = business_model.get(section_name, {})
        status = section.get("applicability", {}).get("status")
        all_items = [item for list_name, _, _ in contracts for item in section.get(list_name, [])]
        if status == "APPLICABLE" and any(not section.get(list_name, []) for list_name, _, _ in contracts):
            errors.append({"code": "MASTER_TYPED_SECTION_INCOMPLETE", "section": section_name})
        if status == "NOT_APPLICABLE" and all_items:
            errors.append({"code": "MASTER_TYPED_SECTION_APPLICABILITY_CONFLICT", "section": section_name})
        for list_name, id_key, kind in contracts:
            identifiers = [item.get(id_key) for item in section.get(list_name, [])]
            if len(identifiers) != len(set(identifiers)):
                errors.append({"code": "MASTER_TYPED_ID_DUPLICATE", "kind": kind})
            for item in section.get(list_name, []):
                identifier = item.get(id_key)
                items_by_id[identifier] = item
                item_kind[identifier] = kind
                if not set(item.get("source_ids", [])) <= valid_evidence:
                    errors.append({"code": "MASTER_TYPED_EVIDENCE_UNKNOWN", "id": identifier})
                manifest = element_by_id.get(identifier)
                if not manifest or manifest.get("kind") != kind:
                    errors.append({"code": "MASTER_TYPED_MANIFEST_MISSING", "id": identifier, "kind": kind})
                if identifier not in document or item.get("name") not in document:
                    errors.append({"code": "MASTER_TYPED_DOCUMENT_MISSING", "id": identifier})
        manifest_kinds = {item.get("kind") for item in elements}
        modeled_kinds = {kind for list_name, _, kind in contracts if section.get(list_name, [])}
        section_kinds = {kind for _, _, kind in contracts}
        if status == "NOT_APPLICABLE" and manifest_kinds & section_kinds:
            errors.append({
                "code": "MASTER_TYPED_MODEL_MANIFEST_CONFLICT",
                "section": section_name,
                "manifest_kinds": sorted(manifest_kinds & section_kinds),
            })
        if status == "APPLICABLE" and not modeled_kinds:
            errors.append({"code": "MASTER_TYPED_SECTION_INCOMPLETE", "section": section_name})
    source_items: dict[str, dict[str, Any]] = {
        item.get("semantic_id"): item for item in knowledge_context.get("source_semantics", [])
    }
    expected_items: dict[str, dict[str, Any]] = dict(source_items)
    for contract in knowledge_context.get("expert_contracts", []):
        expert_model = contract.get("business_semantic_model", {})
        for section_name, contracts in section_contracts.items():
            expert_section = expert_model.get(section_name, {})
            for list_name, id_key, _ in contracts:
                for item in expert_section.get(list_name, []):
                    expected_items[item.get(id_key)] = item
    missing_typed = sorted(set(expected_items) - set(items_by_id))
    if missing_typed:
        errors.append({"code": "MASTER_TYPED_SEMANTIC_OMITTED", "ids": missing_typed})
    for identifier, expected in source_items.items():
        current = items_by_id.get(identifier)
        if not current:
            continue
        if current.get("name") != expected.get("name"):
            errors.append({"code": "MASTER_TYPED_SEMANTIC_DRIFT", "id": identifier})
        # Source Analyst facts and Author's typed models have different
        # schemas.  Compare their shared identity and evidence, not the raw
        # Source Analyst record as if it were an expert-authored typed model.
        if not set(expected.get("fact_ids", [])) <= set(current.get("source_ids", [])):
            errors.append({"code": "MASTER_SOURCE_TYPED_FACT_LINK_MISSING", "id": identifier})
    for identifier, expected in expected_items.items():
        if identifier in source_items and expected is source_items[identifier]:
            continue
        current = items_by_id.get(identifier)
        if current and not _semantic_contains(current, expected):
            errors.append({
                "code": "MASTER_EXPERT_TYPED_FIELD_DRIFT", "id": identifier,
            })
    roles = set(identifier for identifier, kind in item_kind.items() if kind == "ROLE")
    rules = set(identifier for identifier, kind in item_kind.items() if kind == "RULE")
    processes = {identifier: item for identifier, item in items_by_id.items() if item_kind.get(identifier) == "PROC"}
    states = set(identifier for identifier, kind in item_kind.items() if kind == "STATE")
    transitions = set(identifier for identifier, kind in item_kind.items() if kind == "TRANS")
    commands = set(identifier for identifier, kind in item_kind.items() if kind == "CMD")
    events = set(identifier for identifier, kind in item_kind.items() if kind == "EVENT")
    recoveries = set(identifier for identifier, kind in item_kind.items() if kind == "RECOVERY")
    for capability in business_model.get("capability", {}).get("capabilities", []):
        if not capability.get("l4_ids") or not capability.get("purpose") or not capability.get("business_boundary"):
            errors.append({"code": "MASTER_CAPABILITY_BOUNDARY_INCOMPLETE", "id": capability.get("capability_id")})
    for role in business_model.get("role", {}).get("roles", []):
        if not role.get("responsibilities") or not role.get("data_scope"):
            errors.append({"code": "MASTER_ROLE_CONTRACT_INCOMPLETE", "id": role.get("role_id")})
    for rule in business_model.get("rule", {}).get("rules", []):
        if not all(rule.get(key) for key in ("trigger", "condition", "decision", "success_result", "failure_result", "conflict_policy")):
            errors.append({"code": "MASTER_RULE_DECISION_INCOMPLETE", "id": rule.get("rule_id")})
    known_steps: set[str] = set()
    for process in processes.values():
        if not set(process.get("participants", [])) <= roles:
            errors.append({"code": "MASTER_PROCESS_ROLE_UNKNOWN", "id": process.get("process_id")})
        if not process.get("alternative_paths") or not process.get("exception_paths"):
            errors.append({"code": "MASTER_PROCESS_BRANCH_INCOMPLETE", "id": process.get("process_id")})
        for step in process.get("main_steps", []):
            known_steps.add(step.get("step_id"))
            if step.get("actor_role_id") not in roles or not set(step.get("rule_ids", [])) <= rules:
                errors.append({"code": "MASTER_PROCESS_STEP_REFERENCE_UNKNOWN", "id": step.get("step_id")})
    lifecycle = business_model.get("lifecycle", {})
    if lifecycle.get("applicability", {}).get("status") == "APPLICABLE":
        if not any(item.get("initial") for item in lifecycle.get("states", [])) or not any(item.get("terminal") for item in lifecycle.get("states", [])):
            errors.append({"code": "MASTER_LIFECYCLE_BOUNDARY_INCOMPLETE"})
    for transition in lifecycle.get("transitions", []):
        if transition.get("from_state_id") not in states or transition.get("to_state_id") not in states:
            errors.append({"code": "MASTER_TRANSITION_STATE_UNKNOWN", "id": transition.get("transition_id")})
        if transition.get("trigger_command_id") not in commands or transition.get("actor_role_id") not in roles or not set(transition.get("guard_rule_ids", [])) <= rules:
            errors.append({"code": "MASTER_TRANSITION_REFERENCE_UNKNOWN", "id": transition.get("transition_id")})
    behavior = business_model.get("behavior", {})
    for command in behavior.get("commands", []):
        if command.get("actor_role_id") not in roles or not set(command.get("precondition_rule_ids", [])) <= rules:
            errors.append({"code": "MASTER_COMMAND_REFERENCE_UNKNOWN", "id": command.get("command_id")})
        if not set(command.get("resulting_transition_ids", [])) <= transitions or not set(command.get("emitted_event_ids", [])) <= events:
            errors.append({"code": "MASTER_COMMAND_RESULT_UNKNOWN", "id": command.get("command_id")})
    for event in behavior.get("events", []):
        if event.get("source_command_id") not in commands:
            errors.append({"code": "MASTER_EVENT_COMMAND_UNKNOWN", "id": event.get("event_id")})
    exception_model = business_model.get("exception_recovery", {})
    for exception in exception_model.get("exceptions", []):
        if exception.get("source_process_id") not in processes or exception.get("source_step_id") not in known_steps or exception.get("recovery_id") not in recoveries:
            errors.append({"code": "MASTER_EXCEPTION_REFERENCE_UNKNOWN", "id": exception.get("exception_id")})
    for recovery in exception_model.get("recoveries", []):
        if recovery.get("manual_takeover_role_id") not in roles or recovery.get("result_state_id") not in states:
            errors.append({"code": "MASTER_RECOVERY_REFERENCE_UNKNOWN", "id": recovery.get("recovery_id")})
    return errors
