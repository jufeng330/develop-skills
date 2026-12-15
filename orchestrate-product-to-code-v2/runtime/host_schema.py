from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any


# OpenAI Structured Outputs intentionally supports a conservative JSON Schema
# subset.  Runtime contracts remain full JSON Schema; only the transport copy is
# projected through this allow-list.
_COMMON_PROVIDER_KEYWORDS = {"type", "enum", "const", "description", "$ref"}
_PROVIDER_KEYWORDS_BY_TYPE = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"pattern", "format"},
    "number": {"multipleOf", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "integer": {"multipleOf", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "boolean": set(),
    "null": set(),
}
_COMPOSITION_KEYWORDS = {"anyOf", "$defs"}


def _json_type(value: Any) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return None


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _record_drop(dropped: list[dict[str, str]], path: str, keyword: str) -> None:
    dropped.append({"path": path or "/", "keyword": keyword})


def _provider_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _pattern_uses_lookaround(value: Any) -> bool:
    return isinstance(value, str) and any(
        token in value for token in ("(?=", "(?!", "(?<=", "(?<!")
    )


def _array_const_items(values: list[Any]) -> dict[str, Any]:
    """Build a Provider-valid item schema for a Runtime array constant."""
    if not values:
        return {"type": "string"}
    inferred = {_json_type(value) for value in values}
    if len(inferred) == 1 and None not in inferred and "array" not in inferred and "object" not in inferred:
        item_type = inferred.pop()
        return {"type": item_type, "enum": list(dict.fromkeys(values))}
    scalar_types = sorted(item for item in inferred if item not in {None, "array", "object"})
    if scalar_types and len(scalar_types) == len(inferred):
        return {"anyOf": [{"type": item_type} for item_type in scalar_types]}
    # Composite heterogeneous constants are rare in role contracts. Keep the
    # transport structurally valid and leave exact validation to Runtime Schema.
    return {"type": "string"}


def _is_semantic_manifest_element_anyof(node: dict[str, Any]) -> bool:
    """Detect per-kind cloned semantic_manifest.elements unions for transport folding."""
    variants = node.get("anyOf")
    if not isinstance(variants, list) or len(variants) < 2:
        return False
    for variant in variants:
        if not isinstance(variant, dict):
            return False
        if variant.get("additionalProperties") is not False:
            return False
        props = variant.get("properties")
        if not isinstance(props, dict):
            return False
        if not {"id", "kind", "name", "upstream_ids", "authority"} <= set(props):
            return False
        if {"operation", "path", "json_pointer"} & set(props):
            return False
        kind_schema = props.get("kind")
        if not isinstance(kind_schema, dict) or not isinstance(kind_schema.get("const"), str) or not kind_schema["const"]:
            return False
    return True


def _compact_semantic_manifest_element_schema(variants: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse N cloned per-kind element schemas into one closed transport object."""
    kinds = list(dict.fromkeys(v["properties"]["kind"]["const"] for v in variants))
    base_props = variants[0]["properties"]
    kind_alt = "|".join(re.escape(k) for k in kinds)
    props: dict[str, Any] = {
        "id": {"type": "string", "pattern": f"^(?:{kind_alt})(?:-[A-Z0-9]+)+$"},
        "kind": {"type": "string", "enum": kinds} if len(kinds) > 1 else {"type": "string", "const": kinds[0]},
        "name": copy.deepcopy(base_props["name"]),
        "upstream_ids": {"type": "array", "items": {"type": "string"}},
        "authority": copy.deepcopy(base_props["authority"]),
    }
    if all("knowledge_links" in (v.get("properties") or {}) for v in variants):
        props["knowledge_links"] = copy.deepcopy(base_props["knowledge_links"])
    common_extra = set.intersection(*(set((v.get("properties") or {}).keys()) for v in variants)) - set(props)
    for key in sorted(common_extra):
        props[key] = copy.deepcopy(base_props[key])
    return {
        "type": "object",
        "required": sorted(props),
        "properties": props,
        "additionalProperties": False,
    }


def _compile_node(
    source: Any,
    dropped: list[dict[str, str]],
    path: str = "",
) -> Any:
    if not isinstance(source, dict):
        return copy.deepcopy(source)
    provider_override = source.get("x-provider-schema")
    if isinstance(provider_override, dict):
        _record_drop(dropped, path, "x-provider-schema")
        return _compile_node(provider_override, dropped, path)
    if _is_semantic_manifest_element_anyof(source):
        _record_drop(dropped, path, "anyOf:semantic_manifest_elements_compact")
        return _compile_node(_compact_semantic_manifest_element_schema(source["anyOf"]), dropped, path)
    result: dict[str, Any] = {}
    composite_const = source.get("const")
    schema_type = source.get("type")
    if not isinstance(schema_type, str) and isinstance(composite_const, list):
        schema_type = "array"
    allowed = set(_COMMON_PROVIDER_KEYWORDS) | set(_COMPOSITION_KEYWORDS)
    if isinstance(schema_type, str):
        allowed.update(_PROVIDER_KEYWORDS_BY_TYPE.get(schema_type, set()))
    elif isinstance(source.get("properties"), dict):
        allowed.update(_PROVIDER_KEYWORDS_BY_TYPE["object"])
    elif isinstance(source.get("items"), dict):
        allowed.update(_PROVIDER_KEYWORDS_BY_TYPE["array"])

    # oneOf is not accepted by the Provider but every branch is still useful as
    # an anyOf transport discriminator. Exact-one semantics remain authoritative
    # in the untouched Runtime Schema.
    if "oneOf" in source:
        if "anyOf" not in source:
            result["anyOf"] = [
                _compile_node(item, dropped, f"{path}/oneOf/{index}")
                for index, item in enumerate(source["oneOf"])
            ]
        _record_drop(dropped, path, "oneOf")

    for key, value in source.items():
        if key == "oneOf":
            continue
        if key not in allowed:
            _record_drop(dropped, path, key)
            continue
        result[key] = copy.deepcopy(value)
    if "const" in result and not _provider_scalar(result["const"]):
        result.pop("const")
        _record_drop(dropped, path, "const")
    if "enum" in result and (
        not isinstance(result["enum"], list)
        or not all(_provider_scalar(value) for value in result["enum"])
    ):
        result.pop("enum")
        _record_drop(dropped, path, "enum")
    if _pattern_uses_lookaround(result.get("pattern")):
        result.pop("pattern")
        _record_drop(dropped, path, "pattern:unsupported_lookaround")
    if isinstance(composite_const, list):
        result.setdefault("type", "array")
        result.setdefault("items", _array_const_items(composite_const))
        result.setdefault("minItems", len(composite_const))
        result.setdefault("maxItems", len(composite_const))
    if result.get("type") == "array" and "items" not in result and result.get("maxItems") == 0:
        # An empty-only Runtime array still needs an item schema for the Provider;
        # the item type is unreachable because maxItems is zero.
        result["items"] = {"type": "string"}
    if "const" in result and "type" not in result:
        inferred = _json_type(result["const"])
        if inferred:
            result["type"] = inferred
    if "enum" in result and "type" not in result:
        inferred_types = {_json_type(value) for value in result["enum"]}
        if len(inferred_types) == 1 and None not in inferred_types:
            result["type"] = inferred_types.pop()
    if "anyOf" in result:
        result["anyOf"] = [
            _compile_node(item, dropped, f"{path}/anyOf/{index}")
            for index, item in enumerate(result["anyOf"])
        ]
    if "$defs" in result:
        result["$defs"] = {
            name: _compile_node(item, dropped, f"{path}/$defs/{name}")
            for name, item in result["$defs"].items()
        }
    if result.get("type") == "array" and isinstance(result.get("items"), dict):
        result["items"] = _compile_node(result["items"], dropped, f"{path}/items")
    if result.get("type") == "object":
        properties = result.get("properties", {})
        required = set(result.get("required", []))
        compiled_properties: dict[str, Any] = {}
        for name, schema in properties.items():
            compiled = _compile_node(schema, dropped, f"{path}/properties/{name}")
            compiled_properties[name] = compiled if name in required else _nullable(compiled)
        result["properties"] = compiled_properties
        result["required"] = sorted(compiled_properties)
        result["additionalProperties"] = False
    return result


def _finding_identity_transport(
    runtime_response_schema: dict[str, Any],
    required_finding_ids: list[str],
) -> dict[str, Any]:
    """Replace the lossy Reviewer finding array with identity-keyed slots."""
    transport = copy.deepcopy(runtime_response_schema)
    properties = transport.get("properties", {})
    findings_schema = properties.get("findings", {})
    finding_schema = findings_schema.get("items")
    if not isinstance(finding_schema, dict):
        raise ValueError("REVIEW_FINDING_SCHEMA_MISSING")
    if len(required_finding_ids) != len(set(required_finding_ids)):
        raise ValueError("REVIEW_FINDING_CONTRACT_ID_DUPLICATE")

    slots: dict[str, Any] = {}
    for finding_id in required_finding_ids:
        slot = copy.deepcopy(finding_schema)
        slot.setdefault("properties", {})["finding_id"] = {
            "type": "string",
            "const": finding_id,
        }
        slots[finding_id] = slot

    new_finding = copy.deepcopy(finding_schema)
    new_id_schema = new_finding.setdefault("properties", {}).setdefault(
        "finding_id", {"type": "string"}
    )
    new_id_schema["not"] = {"enum": required_finding_ids}

    properties.pop("findings", None)
    properties["finding_reviews"] = {
        "type": "object",
        "required": list(required_finding_ids),
        "properties": slots,
        "additionalProperties": False,
    }
    properties["new_findings"] = {
        "type": "array",
        "items": new_finding,
    }
    required = set(transport.get("required", []))
    required.discard("findings")
    required.update({"finding_reviews", "new_findings"})
    transport["required"] = sorted(required)
    return transport


def _author_canonical_transport(
    runtime_response_schema: dict[str, Any],
    author_sections: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Remove deterministic Author projections from the Provider contract."""
    transport = copy.deepcopy(runtime_response_schema)
    response_properties = transport.get("properties", {})
    role = response_properties.get("role", {}).get("const")
    if role not in {"AUTHOR", "MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}:
        return transport, {"mode": "RUNTIME_RESPONSE_V1"}
    artifact = response_properties.get("artifact")
    if not isinstance(artifact, dict):
        raise ValueError("AUTHOR_ARTIFACT_SCHEMA_MISSING")
    artifact_properties = artifact.get("properties", {})
    artifact_required = set(artifact.get("required", []))
    response_required = set(transport.get("required", []))
    sections = author_sections or artifact_properties.get("sections", {}).get("const")
    if not isinstance(sections, list) or not sections or not all(
        isinstance(item, str) and item for item in sections
    ):
        return transport, {"mode": "RUNTIME_RESPONSE_V1"}
    document_schema = copy.deepcopy(artifact_properties.get("document", {"type": "string"}))
    if role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}:
        document_schema["minLength"] = 1
    section_body_schema = {
        "type": "object",
        "required": list(sections),
        "properties": {section: document_schema for section in sections},
        "additionalProperties": False,
    }
    artifact_properties.pop("document", None)
    artifact_properties.pop("sections", None)
    if role == "AUTHOR":
        artifact_properties.pop("unit_id", None)
    artifact_required.difference_update({"document", "sections", "unit_id"})
    frozen_object_model = artifact_properties.get("object_model", {}).get("const")
    if isinstance(frozen_object_model, dict):
        artifact_properties.pop("object_model", None)
        artifact_required.discard("object_model")
    synthesize_manifest = (
        role == "AUTHOR"
        and "goal_model" in artifact_properties
        and "business_semantic_model" in artifact_properties
        and "semantic_manifest" in artifact_properties
    )
    if synthesize_manifest:
        artifact_properties.pop("semantic_manifest", None)
        artifact_required.discard("semantic_manifest")
    artifact_properties["section_bodies"] = section_body_schema
    artifact_required.add("section_bodies")
    artifact["required"] = sorted(artifact_required)
    for field in (
        "schema_version", "request_id", "role_instance_id", "role", "decision", "semantic_change"
    ):
        response_properties.pop(field, None)
        response_required.discard(field)
    transport["required"] = sorted(response_required)
    return transport, {
        "mode": (
            "AUTHOR_CANONICAL_SECTIONS_V1" if role == "AUTHOR"
            else "MASTER_PRD_FINALIZER_CANONICAL_SECTIONS_V1" if role == "MASTER_PRD_FINALIZER"
            else "STAGE_FINALIZER_CANONICAL_SECTIONS_V1"
        ),
        "sections": list(sections),
        "restored_top_level_fields": [
            "schema_version", "request_id", "role_instance_id", "role", "decision", "semantic_change"
        ],
        "restored_artifact_fields": [
            *(["unit_id"] if role == "AUTHOR" else []), "document", "sections",
            *(["object_model"] if isinstance(frozen_object_model, dict) else []),
            *(["semantic_manifest"] if synthesize_manifest else []),
        ],
    }


def _domain_expert_compact_transport(
    runtime_response_schema: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile Domain Expert host contract to object IDs + Markdown reviews (~1 KB)."""
    transport = copy.deepcopy(runtime_response_schema)
    response_properties = transport.get("properties", {})
    role = response_properties.get("role", {}).get("const")
    if role not in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}:
        return transport, {"mode": "RUNTIME_RESPONSE_V1"}
    artifact = response_properties.get("artifact")
    if not isinstance(artifact, dict):
        return transport, {"mode": "RUNTIME_RESPONSE_V1"}
    artifact_props = artifact.get("properties", {})
    object_ids = list(artifact_props.get("object_ids", {}).get("const") or [])
    text = {"type": "string", "minLength": 1}
    review_item = {
        "type": "object",
        "required": ["object_id", "content_markdown", "candidate_ids"],
        "properties": {
            "object_id": (
                {"type": "string", "enum": object_ids}
                if object_ids else {"type": "string", "pattern": "^OBJ-"}
            ),
            "content_markdown": text,
            "candidate_ids": {
                "type": "array",
                "items": {"type": "string", "pattern": "^REX-"},
                "minItems": 1,
            },
        },
        "additionalProperties": False,
    }
    reviews_schema: dict[str, Any] = {
        "type": "array",
        "minItems": len(object_ids) or 1,
        "items": review_item,
    }
    if object_ids:
        reviews_schema["maxItems"] = len(object_ids)
    response_properties["artifact"] = {
        "type": "object",
        "required": ["unit_id", "object_reviews", "reconciliation"],
        "properties": {
            "unit_id": copy.deepcopy(artifact_props.get("unit_id", text)),
            "object_reviews": reviews_schema,
            "reconciliation": copy.deepcopy(artifact_props.get("reconciliation", {
                "type": "object",
                "required": ["status", "unresolved_candidate_ids"],
                "properties": {
                    "status": {"type": "string", "enum": ["PASS", "OPEN", "BLOCKED"]},
                    "unresolved_candidate_ids": {
                        "type": "array",
                        "items": {"type": "string", "pattern": "^REX-"},
                    },
                },
                "additionalProperties": False,
            })),
        },
        "additionalProperties": False,
    }
    for field in (
        "schema_version", "request_id", "role_instance_id", "role", "decision", "semantic_change"
    ):
        response_properties.pop(field, None)
    transport["required"] = ["artifact"]
    return transport, {
        "mode": "DOMAIN_EXPERT_COMPACT_MARKDOWN_V1",
        "object_ids": object_ids,
        "restored_top_level_fields": [
            "schema_version", "request_id", "role_instance_id", "role", "decision", "semantic_change"
        ],
        "restored_artifact_fields": [
            "schema_version", "stage", "object_ids", "object_reviews", "relationship_model"
        ],
    }


def assert_openai_host_schema(schema: dict[str, Any]) -> list[str]:
    """Return paths of keywords that escaped the conservative Provider subset."""
    errors: list[str] = []

    def inspect(node: Any, path: str = "") -> None:
        if not isinstance(node, dict):
            return
        schema_type = node.get("type")
        if not isinstance(schema_type, str) and "anyOf" not in node and "$ref" not in node:
            errors.append(f"{path or '/'}:schema_type:missing")
        allowed = set(_COMMON_PROVIDER_KEYWORDS) | set(_COMPOSITION_KEYWORDS)
        if isinstance(schema_type, str):
            allowed.update(_PROVIDER_KEYWORDS_BY_TYPE.get(schema_type, set()))
        if "anyOf" in node:
            allowed.add("anyOf")
        for key, value in node.items():
            if key not in allowed:
                errors.append(f"{path or '/'}:{key}")
                continue
            if key == "const" and not _provider_scalar(value):
                errors.append(f"{path or '/'}:const:value")
            if key == "enum" and (
                not isinstance(value, list) or not all(_provider_scalar(item) for item in value)
            ):
                errors.append(f"{path or '/'}:enum:value")
            if key == "pattern" and _pattern_uses_lookaround(value):
                errors.append(f"{path or '/'}:pattern:unsupported_lookaround")
            if key == "properties" and isinstance(value, dict):
                for name, child in value.items():
                    inspect(child, f"{path}/properties/{name}")
            elif key == "$defs" and isinstance(value, dict):
                for name, child in value.items():
                    inspect(child, f"{path}/$defs/{name}")
            elif key in {"items"}:
                inspect(value, f"{path}/{key}")
            elif key == "anyOf" and isinstance(value, list):
                for index, child in enumerate(value):
                    inspect(child, f"{path}/anyOf/{index}")
        if schema_type == "array" and not isinstance(node.get("items"), dict):
            errors.append(f"{path or '/'}:items:missing")
        if schema_type == "object":
            properties = node.get("properties")
            required = node.get("required")
            if not isinstance(properties, dict):
                errors.append(f"{path or '/'}:properties:missing")
            if node.get("additionalProperties") is not False:
                errors.append(f"{path or '/'}:additionalProperties:not_false")
            if not isinstance(required, list) or not isinstance(properties, dict) or set(required) != set(properties):
                errors.append(f"{path or '/'}:required:not_all_properties")

    inspect(schema)
    return errors


def build_host_response_contract(
    runtime_response_schema: dict[str, Any],
    required_finding_ids: list[str] | None = None,
    author_sections: list[str] | None = None,
    *,
    compact_domain_expert: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile one runtime role contract into a direct strict Host envelope.

    Runtime-only optional top-level fields are not exposed to the model. Nested
    optional fields become required nullable transport fields and are removed by
    the adapter before final runtime validation.
    """
    runtime = (
        _finding_identity_transport(runtime_response_schema, required_finding_ids)
        if required_finding_ids
        else copy.deepcopy(runtime_response_schema)
    )
    if compact_domain_expert and runtime.get("properties", {}).get("role", {}).get("const") in {
        "DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"
    }:
        runtime, transport_projection = _domain_expert_compact_transport(runtime)
    else:
        runtime, transport_projection = _author_canonical_transport(runtime, author_sections)
    required = set(runtime.get("required", []))
    runtime["properties"] = {
        name: schema
        for name, schema in runtime.get("properties", {}).items()
        if name in required
    }
    runtime["required"] = sorted(runtime["properties"])
    dropped: list[dict[str, str]] = []
    compiled = _compile_node(runtime, dropped, "/response")
    host = {
        "type": "object",
        "required": ["response"],
        "properties": {"response": compiled},
        "additionalProperties": False,
    }
    errors = assert_openai_host_schema(host)
    if errors:
        raise ValueError("OPENAI_HOST_SCHEMA_UNSUPPORTED:" + "|".join(errors))
    receipt = {
        "profile": "OPENAI_STRUCTURED_OUTPUTS_SUBSET_V1",
        "transport_projection": transport_projection,
        "lossless": not dropped,
        "dropped_constraints": sorted(
            dropped, key=lambda item: (item["path"], item["keyword"])
        ),
    }
    return host, receipt


def build_host_response_schema(
    runtime_response_schema: dict[str, Any],
    required_finding_ids: list[str] | None = None,
) -> dict[str, Any]:
    return build_host_response_contract(runtime_response_schema, required_finding_ids)[0]


def strip_optional_transport_nulls(
    value: Any,
    runtime_schema: dict[str, Any],
) -> Any:
    """Remove only nulls introduced for optional strict-output transport fields."""
    runtime_schema = _matching_runtime_schema(value, runtime_schema)
    if isinstance(value, dict):
        required = set(runtime_schema.get("required", []))
        properties = runtime_schema.get("properties", {})
        result: dict[str, Any] = {}
        for name, item in value.items():
            schema = properties.get(name, {})
            if item is None and name not in required:
                continue
            result[name] = strip_optional_transport_nulls(item, schema)
        return result
    if isinstance(value, list):
        item_schema = runtime_schema.get("items", {})
        return [strip_optional_transport_nulls(item, item_schema) for item in value]
    return value


def _runtime_type_matches(value: Any, expected: Any) -> bool:
    expected_types = {expected} if isinstance(expected, str) else set(expected or [])
    if not expected_types:
        return True
    actual = (
        "null" if value is None else
        "boolean" if isinstance(value, bool) else
        "integer" if isinstance(value, int) else
        "number" if isinstance(value, float) else
        "string" if isinstance(value, str) else
        "array" if isinstance(value, list) else
        "object" if isinstance(value, dict) else
        "unknown"
    )
    return actual in expected_types or (actual == "integer" and "number" in expected_types)


def _runtime_schema_matches(value: Any, schema: dict[str, Any]) -> bool:
    """Select a structural branch without weakening authoritative validation."""
    if (
        "const" in schema
        and not isinstance(schema["const"], (dict, list))
        and value != schema["const"]
    ):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if not _runtime_type_matches(value, schema.get("type")):
        return False
    variants = schema.get("anyOf") or schema.get("oneOf")
    if variants and not any(_runtime_schema_matches(value, item) for item in variants):
        return False
    if isinstance(value, dict):
        required = set(schema.get("required", []))
        if not required <= set(value):
            return False
        properties = schema.get("properties", {})
        for name, item in value.items():
            child_schema = properties.get(name)
            if item is None and name not in required:
                continue
            if isinstance(child_schema, dict) and not _runtime_schema_matches(item, child_schema):
                return False
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        if not all(_runtime_schema_matches(item, schema["items"]) for item in value):
            return False
    return True


def _runtime_schema_specificity(value: Any, schema: dict[str, Any]) -> tuple[int, int, int]:
    """Prefer discriminated branches over generic structurally compatible ones."""
    const_score = int("const" in schema and value == schema.get("const"))
    enum_score = int("enum" in schema and value in schema.get("enum", []))
    property_score = 0
    if isinstance(value, dict):
        for name, child in schema.get("properties", {}).items():
            if name in value:
                property_score += 1
                if isinstance(child, dict):
                    property_score += _runtime_schema_specificity(value[name], child)[0] * 4
    return const_score, enum_score, property_score


def _matching_runtime_schema(value: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve anyOf/oneOf before removing nullable transport placeholders.

    Runtime Rework schemas discriminate patch variants by operation and JSON
    Pointer.  Walking an unresolved union makes every nested property appear
    optional and can incorrectly delete required null business fields.
    """
    variants = schema.get("anyOf") or schema.get("oneOf")
    if not isinstance(variants, list):
        return schema
    matches = [item for item in variants if _runtime_schema_matches(value, item)]
    if not matches:
        return schema
    return max(matches, key=lambda item: _runtime_schema_specificity(value, item))


def restore_dropped_composite_consts(
    value: Any,
    runtime_schema: dict[str, Any],
    pointer: str = "",
) -> tuple[Any, list[dict[str, Any]]]:
    """Restore immutable object/array consts omitted from Provider transport."""
    schema = _matching_runtime_schema(value, runtime_schema)
    frozen = schema.get("const")
    if isinstance(frozen, (dict, list)):
        if value == frozen:
            return value, []
        canonical = lambda item: json.dumps(
            item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        restored = copy.deepcopy(frozen)
        return restored, [{
            "operation": "RESTORE_DROPPED_COMPOSITE_CONST",
            "json_pointer": pointer or "/",
            "before_sha256": hashlib.sha256(canonical(value)).hexdigest(),
            "after_sha256": hashlib.sha256(canonical(restored)).hexdigest(),
        }]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        changes: list[dict[str, Any]] = []
        properties = schema.get("properties", {})
        for name, item in value.items():
            escaped = name.replace("~", "~0").replace("/", "~1")
            restored, child_changes = restore_dropped_composite_consts(
                item, properties.get(name, {}), f"{pointer}/{escaped}",
            )
            result[name] = restored
            changes.extend(child_changes)
        return result, changes
    if isinstance(value, list):
        result = []
        changes: list[dict[str, Any]] = []
        item_schema = schema.get("items", {})
        for index, item in enumerate(value):
            restored, child_changes = restore_dropped_composite_consts(
                item, item_schema, f"{pointer}/{index}",
            )
            result.append(restored)
            changes.extend(child_changes)
        return result, changes
    return value, []
