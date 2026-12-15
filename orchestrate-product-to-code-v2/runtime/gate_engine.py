from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any

from runtime.semantic_unit_engine import atomic_write_json, canonical_bytes, sha256_value
from runtime.knowledge_engine import knowledge_catalog, settle_registry, validate_registry_plan, write_registry
from runtime.semantic_unit_engine import RuntimeContractError
from runtime.trace_engine import build_trace
from runtime.kind_policy import (
    authorable_kinds,
    load_kind_catalog,
    validate_artifact_kinds,
    validate_inherited_kind_coverage,
)
from runtime.gates.master_prd import validate_object_model as validate_master_object_model


ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+$")
HARD_ERROR_CODES = {
    "SCHEMA_INVALID",
    "UNIT_ID_MISMATCH",
    "STABLE_ID_INVALID",
    "STABLE_ID_DUPLICATE",
    "SEMANTIC_KIND_UNKNOWN",
    "SEMANTIC_KIND_PREFIX_MISMATCH",
    "SEMANTIC_KIND_NOT_AUTHORABLE",
    "SEMANTIC_KIND_STAGE_FORBIDDEN",
    "SEMANTIC_KIND_UPSTREAM_REQUIRED",
    "SEMANTIC_KIND_ATTRIBUTE_INVALID",
    "SEMANTIC_EDGE_TYPE_FORBIDDEN",
    "TRACE_KIND_UNKNOWN",
    "TRACE_KIND_PREFIX_MISMATCH",
    "TRACE_EDGE_TYPE_FORBIDDEN",
    "TRACE_SELF_REFERENCE",
    "TRACE_EXTERNAL_KIND_UNKNOWN",
    "TRACE_EXTERNAL_PREFIX_MISMATCH",
    "TRACE_INHERITED_ID_KIND_CONFLICT",
    "TRACE_DUPLICATE_ID",
    "TRACE_UPSTREAM_MISSING",
    "INHERITED_KIND_MISSING",
    "KNOWLEDGE_REGISTRY_INVALID",
    "EXPERT_CANDIDATE_BLOCKED",
    "REQUIRED_SECTION_MISSING",
    "DOCUMENT_SECTION_HEADING_MISSING",
    "DOCUMENT_SECTION_HEADING_DUPLICATE",
    "DOCUMENT_SECTION_CONTENT_TOO_SHORT",
    "CODE_EXECUTION_EVIDENCE_REQUIRED",
    "CODE_FORBIDDEN_SYNTHETIC_METADATA",
    "FRONTEND_AXIOS_FORBIDDEN",
    "FRONTEND_INTERNAL_CODE_LEAK",
    "FRONTEND_GIS_COMPONENT_REQUIRED",
    "FRONTEND_MOCK_TIMEOUT_FORBIDDEN",
    "FRONTEND_ENTITY_FIELDS_MISSING",
    "BACKEND_DOMAIN_FRAMEWORK_LEAK",
    "BACKEND_CONTROLLER_UNTYPED_DTO",
    "BACKEND_STUB_IMPLEMENTATION_FORBIDDEN",
    "REQUIREMENT_FORBIDDEN_SYNTHETIC_TOKEN",
    "TECHNICAL_FORBIDDEN_SYNTHETIC_TOKEN",
    "BACKEND_BUILD_FAILED",
    "FRONTEND_BUILD_FAILED",
    "FULLSTACK_CONTRACT_DIFF",
    "FULLSTACK_TEST_FAILED",
    "MASTER_OBJECT_MODEL_REQUIRED",
    "MASTER_OBJECT_MODEL_SET_MISMATCH",
    "MASTER_OBJECT_ATTRIBUTE_DUPLICATE",
    "MASTER_SOURCE_ATTRIBUTE_OMITTED",
    "MASTER_SOURCE_ATTRIBUTE_NAME_DRIFT",
    "MASTER_SOURCE_ATTRIBUTE_TYPE_DRIFT",
    "MASTER_ATTRIBUTE_ADOPTED_TYPE_DRIFT",
    "MASTER_ATTRIBUTE_ADOPTED_REQUIREDNESS_DRIFT",
    "MASTER_ATTRIBUTE_ADOPTED_AUTHORITY_MISSING",
    "MASTER_ATTRIBUTE_ADOPTION_STATUS_DRIFT",
    "MASTER_SOURCE_ATTRIBUTE_AUTHORITY_LOST",
    "MASTER_SOURCE_ATTRIBUTE_CONTRACT_DRIFT",
    "MASTER_SOURCE_ATTRIBUTE_EXPERT_CANDIDATE_REQUIRED",
    "MASTER_EXPERT_ATTRIBUTE_OMITTED",
    "MASTER_EXPERT_OBJECT_FIELD_DRIFT",
    "MASTER_VALUE_DOMAIN_DUPLICATE",
    "MASTER_EXPERT_VALUE_DOMAIN_OMITTED",
    "MASTER_OBJECT_EVIDENCE_UNKNOWN",
    "MASTER_ATTRIBUTE_MANIFEST_MISSING",
    "MASTER_ATTRIBUTE_DOCUMENT_MISSING",
    "MASTER_ATTRIBUTE_TABLE_REQUIRED",
    "MASTER_ATTRIBUTE_TABLE_ROW_INCOMPLETE",
    "MASTER_ATTRIBUTE_VALUE_DOMAIN_INVALID",
    "MASTER_EXPERT_CANDIDATE_VALUE_DOMAIN_INVALID",
    "MASTER_CLASSIFICATION_VALUE_DOMAIN_REQUIRED",
    "MASTER_VALUE_DOMAIN_VALUES_INVALID",
    "MASTER_VALUE_DOMAIN_MANIFEST_MISSING",
    "MASTER_VALUE_DOMAIN_DOCUMENT_MISSING",
    "MASTER_RELATIONSHIP_REQUIRED",
    "MASTER_RELATIONSHIP_APPLICABILITY_CONFLICT",
    "MASTER_RELATIONSHIP_DUPLICATE",
    "MASTER_RELATIONSHIP_OMITTED",
    "MASTER_RELATIONSHIP_OBJECT_UNKNOWN",
    "MASTER_RELATIONSHIP_SEMANTIC_DRIFT",
    "MASTER_EXPERT_RELATIONSHIP_FIELD_DRIFT",
    "MASTER_RELATIONSHIP_EVIDENCE_UNKNOWN",
    "MASTER_RELATIONSHIP_MANIFEST_MISSING",
    "MASTER_RELATIONSHIP_DOCUMENT_MISSING",
    "MASTER_AGGREGATE_REQUIRED",
    "MASTER_AGGREGATE_APPLICABILITY_CONFLICT",
    "MASTER_AGGREGATE_DUPLICATE",
    "MASTER_AGGREGATE_OMITTED",
    "MASTER_AGGREGATE_BOUNDARY_INVALID",
    "MASTER_AGGREGATE_MEMBER_DUPLICATE",
    "MASTER_AGGREGATE_SEMANTIC_DRIFT",
    "MASTER_EXPERT_AGGREGATE_FIELD_DRIFT",
    "MASTER_AGGREGATE_MANIFEST_MISSING",
    "MASTER_AGGREGATE_DOCUMENT_MISSING",
    "MASTER_GOAL_MODEL_REQUIRED",
    "MASTER_GOAL_MEASUREMENT_CHAIN_REQUIRED",
    "MASTER_GOAL_APPLICABILITY_CONFLICT",
    "MASTER_GOAL_DUPLICATE",
    "MASTER_OUTCOME_DUPLICATE",
    "MASTER_SIGNAL_DUPLICATE",
    "MASTER_GOAL_OMITTED",
    "MASTER_OUTCOME_OMITTED",
    "MASTER_SIGNAL_OMITTED",
    "MASTER_GOAL_SEMANTIC_DRIFT",
    "MASTER_EXPERT_GOAL_FIELD_DRIFT",
    "MASTER_EXPERT_OUTCOME_FIELD_DRIFT",
    "MASTER_EXPERT_SIGNAL_FIELD_DRIFT",
    "MASTER_GOAL_EVIDENCE_UNKNOWN",
    "MASTER_GOAL_MANIFEST_MISSING",
    "MASTER_GOAL_DOCUMENT_MISSING",
    "MASTER_OUTCOME_GOAL_UNKNOWN",
    "MASTER_OUTCOME_MANIFEST_MISSING",
    "MASTER_OUTCOME_DOCUMENT_MISSING",
    "MASTER_SIGNAL_OUTCOME_UNKNOWN",
    "MASTER_SIGNAL_MANIFEST_MISSING",
    "MASTER_SIGNAL_DOCUMENT_MISSING",
    "MASTER_BUSINESS_SEMANTIC_MODEL_REQUIRED",
    "MASTER_TYPED_SECTION_INCOMPLETE",
    "MASTER_TYPED_SECTION_APPLICABILITY_CONFLICT",
    "MASTER_TYPED_ID_DUPLICATE",
    "MASTER_TYPED_EVIDENCE_UNKNOWN",
    "MASTER_TYPED_MANIFEST_MISSING",
    "MASTER_TYPED_DOCUMENT_MISSING",
    "MASTER_TYPED_SEMANTIC_OMITTED",
    "MASTER_TYPED_SEMANTIC_DRIFT",
    "MASTER_SOURCE_TYPED_FACT_LINK_MISSING",
    "MASTER_EXPERT_TYPED_FIELD_DRIFT",
    "MASTER_TYPED_MODEL_MANIFEST_CONFLICT",
    "MASTER_CAPABILITY_BOUNDARY_INCOMPLETE",
    "MASTER_ROLE_CONTRACT_INCOMPLETE",
    "MASTER_RULE_DECISION_INCOMPLETE",
    "MASTER_PROCESS_ROLE_UNKNOWN",
    "MASTER_PROCESS_BRANCH_INCOMPLETE",
    "MASTER_PROCESS_STEP_REFERENCE_UNKNOWN",
    "MASTER_LIFECYCLE_BOUNDARY_INCOMPLETE",
    "MASTER_TRANSITION_STATE_UNKNOWN",
    "MASTER_TRANSITION_REFERENCE_UNKNOWN",
    "MASTER_COMMAND_REFERENCE_UNKNOWN",
    "MASTER_COMMAND_RESULT_UNKNOWN",
    "MASTER_EVENT_COMMAND_UNKNOWN",
    "MASTER_EXCEPTION_REFERENCE_UNKNOWN",
    "MASTER_RECOVERY_REFERENCE_UNKNOWN",
    "REQUIREMENT_FIELD_TABLE_REQUIRED",
    "REQUIREMENT_FIELD_TABLE_ROW_INCOMPLETE",
    "REQUIREMENT_FIELD_EXPERT_TYPE_REQUIRED",
    "OPERATION_APPROVED_WEBUI_DISCLAIMER_FORBIDDEN",
    "OPERATION_WEBUI_REFERENCE_REQUIRED",
}


def _markdown_heading_blocks(document: str) -> list[dict[str, Any]]:
    """Return heading bodies with deterministic parentage.

    A subsection is valid only when it is physically nested below its required
    H2. Merely mentioning the title elsewhere must not satisfy the contract.
    """
    headings: list[dict[str, Any]] = []
    for match in re.finditer(r"^(#{1,6})\s+(.+?)\s*$", document, flags=re.MULTILINE):
        headings.append({
            "level": len(match.group(1)),
            "title": match.group(2).strip(),
            "start": match.start(),
            "body_start": match.end(),
        })
    for index, item in enumerate(headings):
        body_end = len(document)
        for candidate in headings[index + 1:]:
            if candidate["level"] <= item["level"]:
                body_end = candidate["start"]
                break
        item["body"] = document[item["body_start"]:body_end].strip()
        item["parent_h2"] = next(
            (
                previous["title"]
                for previous in reversed(headings[:index])
                if previous["level"] == 2
            ),
            None,
        ) if item["level"] > 2 else None
    return headings


def _type_matches(value: Any, expected: str | list[str]) -> bool:
    mapping = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "null": type(None),
    }
    if isinstance(expected, list):
        return any(_type_matches(value, item) for item in expected)
    target = mapping.get(expected)
    if target is None:
        return True
    if expected in {"integer", "number"} and isinstance(value, bool):
        return False
    return isinstance(value, target)


def validate_schema(instance: Any, schema: dict[str, Any], base_dir: Path, location: str = "$") -> list[str]:
    errors: list[str] = []
    if "$ref" in schema:
        target = (base_dir / schema["$ref"]).resolve()
        return validate_schema(instance, json.loads(target.read_text(encoding="utf-8")), target.parent, location)
    if "allOf" in schema:
        for branch in schema["allOf"]:
            errors.extend(validate_schema(instance, branch, base_dir, location))
    if "anyOf" in schema:
        branch_errors = [validate_schema(instance, branch, base_dir, location) for branch in schema["anyOf"]]
        if not any(not item for item in branch_errors):
            errors.append(f"{location}:anyOf")
            if branch_errors:
                errors.extend(min(branch_errors, key=len))
    if "oneOf" in schema:
        matches = sum(
            not validate_schema(instance, branch, base_dir, location) for branch in schema["oneOf"]
        )
        if matches != 1:
            errors.append(f"{location}:oneOf:{matches}")
    if "not" in schema and not validate_schema(instance, schema["not"], base_dir, location):
        errors.append(f"{location}:not")
    if "if" in schema:
        condition_matches = not validate_schema(instance, schema["if"], base_dir, location)
        selected = schema.get("then") if condition_matches else schema.get("else")
        if isinstance(selected, dict):
            errors.extend(validate_schema(instance, selected, base_dir, location))
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{location}:const:{schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{location}:enum:{instance!r}")
    expected = schema.get("type")
    if expected and not _type_matches(instance, expected):
        return errors + [f"{location}:type:{expected}"]
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            errors.append(f"{location}:minLength")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{location}:pattern")
    if isinstance(instance, int) and not isinstance(instance, bool) and "minimum" in schema and instance < schema["minimum"]:
        errors.append(f"{location}:minimum")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{location}:minItems")
        if schema.get("uniqueItems"):
            keys = [canonical_bytes(value) for value in instance]
            if len(keys) != len(set(keys)):
                errors.append(f"{location}:uniqueItems")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, value in enumerate(instance):
                errors.extend(validate_schema(value, item_schema, base_dir, f"{location}[{index}]"))
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{location}:required:{key}")
        properties = schema.get("properties", {})
        for key, value in instance.items():
            if key in properties:
                errors.extend(validate_schema(value, properties[key], base_dir, f"{location}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{location}:additionalProperties:{key}")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors.extend(
                    validate_schema(value, schema["additionalProperties"], base_dir, f"{location}.{key}")
                )
    return errors


def validate_schema_file(instance: Any, schema_path: Path) -> list[str]:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return validate_schema(instance, schema, schema_path.parent)


def _common_artifact_errors(artifact: dict[str, Any], profile: dict[str, Any], unit_id: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    if artifact.get("unit_id") != unit_id:
        errors.append({"code": "UNIT_ID_MISMATCH", "message": "artifact.unit_id does not match request"})
    sections = set(artifact.get("sections", []))
    for section in profile.get("required_sections", []):
        if section not in sections:
            errors.append({"code": "REQUIRED_SECTION_MISSING", "section": section})
    document = artifact.get("document", "")
    heading_blocks = _markdown_heading_blocks(document)
    contract = profile.get("quality_contract", {})
    if len(document.strip()) < contract.get("minimum_document_chars", 1):
        errors.append({"code": "DOCUMENT_CONTENT_TOO_SHORT", "minimum": contract.get("minimum_document_chars", 1)})
    for marker in contract.get("forbidden_placeholders", []):
        if marker.casefold() in document.casefold():
            errors.append({"code": "FORBIDDEN_PLACEHOLDER", "marker": marker})
    minimum_section_chars = contract.get("minimum_section_chars", 1)
    for section in profile.get("required_sections", []):
        matches = [item for item in heading_blocks if item["level"] == 2 and item["title"] == section]
        if not matches:
            errors.append({"code": "DOCUMENT_SECTION_HEADING_MISSING", "section": section})
        elif len(matches) > 1:
            errors.append({"code": "DOCUMENT_SECTION_HEADING_DUPLICATE", "section": section})
        elif len(matches[0]["body"]) < minimum_section_chars:
            errors.append({"code": "DOCUMENT_SECTION_CONTENT_TOO_SHORT", "section": section, "minimum": minimum_section_chars})
    elements = artifact.get("semantic_manifest", {}).get("elements", [])
    ids: set[str] = set()
    for element in elements:
        element_id = element.get("id", "")
        if not ID_PATTERN.fullmatch(element_id):
            errors.append({"code": "STABLE_ID_INVALID", "id": element_id})
        if element_id in ids:
            errors.append({"code": "STABLE_ID_DUPLICATE", "id": element_id})
        ids.add(element_id)
        if not element.get("authority"):
            errors.append({"code": "AUTHORITY_REQUIRED", "id": element_id})
    return errors


def _document_subsection_warnings(
    artifact: dict[str, Any], profile: dict[str, Any]
) -> list[dict[str, Any]]:
    """Report H3 readability defects without changing delivery eligibility.

    H3 headings are a human-readable projection of already structured semantics.
    They are useful diagnostics, but are not a business or traceability contract
    and therefore must not create Findings or consume an AI rework cycle.
    """
    warnings: list[dict[str, Any]] = []
    heading_blocks = _markdown_heading_blocks(artifact.get("document", ""))
    minimum = profile.get("quality_contract", {}).get("minimum_subsection_chars", 1)
    for section, subsections in profile.get("required_subsections", {}).items():
        for subsection in subsections:
            title_matches = [
                item for item in heading_blocks
                if item["level"] == 3 and item["title"] == subsection
            ]
            nested = [item for item in title_matches if item["parent_h2"] == section]
            warning: dict[str, Any] | None = None
            if not title_matches:
                warning = {"code": "DOCUMENT_SUBSECTION_HEADING_MISSING"}
            elif not nested:
                warning = {"code": "DOCUMENT_SUBSECTION_PARENT_MISMATCH"}
            elif len(nested) > 1:
                warning = {"code": "DOCUMENT_SUBSECTION_HEADING_DUPLICATE"}
            elif len(nested[0]["body"]) < minimum:
                warning = {
                    "code": "DOCUMENT_SUBSECTION_CONTENT_TOO_SHORT",
                    "minimum": minimum,
                }
            if warning is not None:
                warnings.append({
                    **warning,
                    "classification": "READABILITY_ONLY",
                    "section": section,
                    "subsection": subsection,
                })
    return warnings


def _stage_validator(skill_root: Path, relative_path: str):
    path = (skill_root / relative_path).resolve()
    spec = importlib.util.spec_from_file_location(f"ptc_v2_gate_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"GATE_MODULE_LOAD_FAILED:{path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.validate


def _pointer_value(document: Any, pointer: str) -> tuple[bool, Any]:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        return False, None
    current = document
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, current


def _accuracy_errors(artifact: dict[str, Any], expectations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for expectation in expectations:
        pointer = expectation.get("json_pointer")
        exists, actual = _pointer_value(artifact, pointer)
        if not exists or actual != expectation.get("expected"):
            errors.append(
                {
                    "code": "ACCURACY_ORACLE_MISMATCH",
                    "json_pointer": pointer,
                    "expected": expectation.get("expected"),
                    "actual": actual if exists else None,
                }
            )
    return errors


def run_artifact_gate(
    skill_root: Path,
    session_dir: Path,
    profile: dict[str, Any],
    unit_id: str,
    artifact: dict[str, Any],
    oracle_expectations: list[dict[str, Any]] | None = None,
    external_ids: set[str] | None = None,
    knowledge_plan: dict[str, Any] | None = None,
    knowledge_context: dict[str, Any] | None = None,
    external_elements: dict[str, dict[str, Any]] | None = None,
    *,
    persist_registry: bool = True,
    evidence_name: str | None = None,
) -> dict[str, Any]:
    kind_catalog = load_kind_catalog(skill_root)
    schema_path = skill_root / profile["artifact_schema"]
    errors = [{"code": "SCHEMA_INVALID", "detail": item} for item in validate_schema_file(artifact, schema_path)]
    errors.extend(_common_artifact_errors(artifact, profile, unit_id))
    stage_validator = _stage_validator(skill_root, profile["gate"])
    errors.extend(stage_validator(artifact, profile))
    if profile["stage"] == "master-prd" and knowledge_context:
        errors.extend(validate_master_object_model(artifact, knowledge_context))
    errors.extend(_accuracy_errors(artifact, oracle_expectations or []))
    trace_external_ids = set(external_ids or set())
    if knowledge_context:
        for values in knowledge_catalog(knowledge_context).values():
            trace_external_ids.update(values)
        trace_external_ids.update(item.get("object_id") for item in knowledge_context.get("objects", []) if item.get("object_id"))
        trace_external_ids.update(item.get("object_id") for item in knowledge_context.get("external_object_refs", []) if item.get("object_id"))
        trace_external_ids.update(item.get("standard_id") for item in knowledge_context.get("standards", []) if item.get("standard_id"))
        if profile["stage"] == "master-prd":
            trace_external_ids.difference_update(
                item.get("id")
                for item in artifact.get("semantic_manifest", {}).get("elements", [])
                if item.get("kind") == "OBJ"
            )
    errors.extend(validate_artifact_kinds(artifact, profile, kind_catalog, trace_external_ids))
    errors.extend(
        validate_inherited_kind_coverage(
            profile,
            trace_external_ids,
            external_elements,
        )
    )
    trace = build_trace([artifact], trace_external_ids, external_elements, kind_catalog, profile["stage"])
    errors.extend(trace["errors"])
    registry = None
    registry_path = None
    if profile.get("knowledge_registry"):
        if not knowledge_plan or not knowledge_context:
            errors.append({"code": "KNOWLEDGE_REGISTRY_PLAN_MISSING"})
        else:
            try:
                validate_registry_plan(
                    knowledge_plan,
                    profile["stage"],
                    unit_id,
                    knowledge_context,
                    set(authorable_kinds(kind_catalog, profile["stage"])),
                )
                registry, registry_errors = settle_registry(artifact, knowledge_plan, knowledge_context)
                errors.extend(registry_errors)
                if persist_registry:
                    registry_path = write_registry(session_dir, registry)
            except RuntimeContractError as exc:
                errors.append({"code": "KNOWLEDGE_REGISTRY_INVALID", "detail": str(exc)})
    route = "PASS"
    if errors:
        route = "HARD_BLOCK" if any(item.get("code") in HARD_ERROR_CODES for item in errors) else "REVIEW_WITH_FINDINGS"
    warnings = _document_subsection_warnings(artifact, profile)
    result = {
        "schema_version": 1,
        "status": "FAIL" if errors else "PASS",
        "stage": profile["stage"],
        "unit_id": unit_id,
        "candidate_sha256": sha256_value(artifact),
        "route": route,
        "errors": errors,
        "warnings": warnings,
        "knowledge_registry_path": str(registry_path.resolve()) if registry_path else None,
        "knowledge_registry_sha256": registry.get("registry_sha256") if registry else None,
    }
    path = session_dir / "evidence" / (evidence_name or f"{unit_id}-gate.json")
    atomic_write_json(path, result)
    result["path"] = str(path.resolve())
    return result
