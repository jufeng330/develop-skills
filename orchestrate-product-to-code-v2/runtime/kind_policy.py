from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from runtime.semantic_unit_engine import RuntimeContractError, read_json, sha256_value


STAGES = {
    "master-prd",
    "userstory",
    "detailed-requirements",
    "webui",
    "technical-design",
    "operations-manual",
    "spring-cloud-code",
    "web-frontend-code",
    "fullstack-integration",
}
STAGE_ORDER = [
    "master-prd", "userstory", "detailed-requirements", "webui",
    "technical-design", "operations-manual", "spring-cloud-code",
    "web-frontend-code", "fullstack-integration",
]
TIERS = {"CORE", "P0", "P1", "DERIVED", "QUARANTINE"}
STORAGES = {"ARTIFACT", "SOURCE_LEDGER", "KNOWLEDGE_LEDGER", "GOVERNANCE_LEDGER", "TRACE_DERIVED"}
PROFILE_BUCKETS = {"stage_required", "unit_required", "inherited_required", "conditional", "governance"}


def kind_from_id(identifier: str) -> str | None:
    if not isinstance(identifier, str) or "-" not in identifier:
        return None
    return identifier.split("-", 1)[0]


def load_kind_catalog(skill_root: Path) -> dict[str, Any]:
    path = skill_root / "contracts/capabilities/semantic-kinds.json"
    policy = read_json(path)
    if policy.get("schema_version") != 1 or policy.get("unknown_kind_policy") != "BLOCK":
        raise RuntimeContractError("SEMANTIC_KIND_POLICY_HEADER_INVALID")
    kinds = policy.get("kinds")
    if not isinstance(kinds, dict) or not kinds:
        raise RuntimeContractError("SEMANTIC_KIND_POLICY_EMPTY")
    prefixes: set[str] = set()
    for kind, spec in kinds.items():
        if not isinstance(kind, str) or not kind.isupper() or not kind.isalnum():
            raise RuntimeContractError(f"SEMANTIC_KIND_NAME_INVALID:{kind}")
        if not isinstance(spec, dict):
            raise RuntimeContractError(f"SEMANTIC_KIND_SPEC_INVALID:{kind}")
        expected_fields = {
            "prefix", "tier", "storage", "authorable", "producer_stages",
            "allowed_upstream", "requires_upstream",
        }
        if not expected_fields <= set(spec):
            raise RuntimeContractError(f"SEMANTIC_KIND_FIELDS_MISSING:{kind}")
        if spec["prefix"] != kind or spec["prefix"] in prefixes:
            raise RuntimeContractError(f"SEMANTIC_KIND_PREFIX_INVALID:{kind}")
        prefixes.add(spec["prefix"])
        if spec["tier"] not in TIERS or spec["storage"] not in STORAGES:
            raise RuntimeContractError(f"SEMANTIC_KIND_CLASSIFICATION_INVALID:{kind}")
        if not isinstance(spec["authorable"], bool) or not isinstance(spec["requires_upstream"], bool):
            raise RuntimeContractError(f"SEMANTIC_KIND_BOOLEAN_INVALID:{kind}")
        stages = spec["producer_stages"]
        upstream = spec["allowed_upstream"]
        if not isinstance(stages, list) or len(stages) != len(set(stages)) or not set(stages) <= STAGES:
            raise RuntimeContractError(f"SEMANTIC_KIND_STAGES_INVALID:{kind}")
        if not isinstance(upstream, list) or len(upstream) != len(set(upstream)):
            raise RuntimeContractError(f"SEMANTIC_KIND_UPSTREAM_INVALID:{kind}")
        downstream = spec.get("required_downstream", [])
        if not isinstance(downstream, list) or len(downstream) != len(set(downstream)):
            raise RuntimeContractError(f"SEMANTIC_KIND_DOWNSTREAM_INVALID:{kind}")
        required_attributes = spec.get("required_attributes", {})
        if not isinstance(required_attributes, dict) or any(
            not isinstance(attribute, str)
            or not attribute
            or not isinstance(values, list)
            or not values
            or len(values) != len(set(values))
            or any(not isinstance(value, (str, int, float, bool)) for value in values)
            for attribute, values in required_attributes.items()
        ):
            raise RuntimeContractError(f"SEMANTIC_KIND_REQUIRED_ATTRIBUTES_INVALID:{kind}")
    unknown_upstream = sorted(
        {
            value
            for spec in kinds.values()
            for value in [*spec["allowed_upstream"], *spec.get("required_downstream", [])]
        }
        - set(kinds)
    )
    if unknown_upstream:
        raise RuntimeContractError(f"SEMANTIC_KIND_UPSTREAM_UNKNOWN:{','.join(unknown_upstream)}")
    for kind, spec in kinds.items():
        inherited = spec.get("inherited_upstream_by_stage", {})
        if not isinstance(inherited, dict):
            raise RuntimeContractError(f"SEMANTIC_KIND_INHERITED_UPSTREAM_INVALID:{kind}")
        for target_stage, sources in inherited.items():
            if target_stage not in spec["producer_stages"] or not isinstance(sources, dict):
                raise RuntimeContractError(f"SEMANTIC_KIND_INHERITED_UPSTREAM_INVALID:{kind}:{target_stage}")
            for source_kind, origin_stages in sources.items():
                if (
                    source_kind not in kinds or not isinstance(origin_stages, list)
                    or not origin_stages or len(origin_stages) != len(set(origin_stages))
                    or any(
                        origin not in kinds[source_kind]["producer_stages"]
                        or STAGE_ORDER.index(origin) >= STAGE_ORDER.index(target_stage)
                        for origin in origin_stages
                    )
                ):
                    raise RuntimeContractError(
                        f"SEMANTIC_KIND_INHERITED_UPSTREAM_INVALID:{kind}:{target_stage}:{source_kind}"
                    )
    policy["catalog_sha256"] = sha256_value({key: value for key, value in policy.items() if key != "catalog_sha256"})
    return policy


def inherited_upstream_allowed(
    catalog: dict[str, Any], target_kind: str, target_stage: str,
    source_id: str, source: dict[str, Any] | None, target_unit_id: str,
) -> bool:
    """Accept an exceptional edge only from a formal earlier-stage Handoff."""
    matrix = compile_edge_matrix(catalog)
    rule = matrix.get((target_stage, target_kind))
    return _formal_inherited_edge_allowed(rule, source_id, source, target_unit_id)


def compile_edge_matrix(catalog: dict[str, Any]) -> dict[tuple[str | None, str], dict[str, Any]]:
    """Compile every producer-stage edge from the existing kind catalog.

    This is a Runtime-only view: it is not appended to Agent prompts, Request
    business context, or Artifact schemas. Host and Trace consume the same rows.
    """
    kinds = catalog["kinds"]
    matrix: dict[tuple[str | None, str], dict[str, Any]] = {}
    for target_kind, specification in kinds.items():
        allowed = frozenset(specification["allowed_upstream"])
        for target_stage in (None, *specification["producer_stages"]):
            exceptions = specification.get("inherited_upstream_by_stage", {}).get(target_stage, {})
            matrix[(target_stage, target_kind)] = {
                "allowed_upstream": allowed,
                "generated_upstream": frozenset(
                    source_kind for source_kind in allowed
                    if target_stage in kinds[source_kind]["producer_stages"]
                    and kinds[source_kind]["storage"] == "ARTIFACT"
                    and kinds[source_kind]["authorable"]
                ),
                "inherited_origin_stages": {
                    source_kind: frozenset(origin_stages)
                    for source_kind, origin_stages in exceptions.items()
                },
            }
    return matrix


def _formal_inherited_edge_allowed(
    rule: dict[str, Any] | None, source_id: str,
    source: dict[str, Any] | None, target_unit_id: str,
) -> bool:
    if not isinstance(source, dict):
        return False
    source_kind = kind_from_id(source_id)
    origin_stages = (rule or {}).get("inherited_origin_stages", {}).get(source_kind, ())
    if (
        not origin_stages or source.get("inherited") is not True
        or source.get("kind") != source_kind
        or source.get("unit_id") != target_unit_id
    ):
        return False
    return any(
        isinstance(item, dict)
        and item.get("stage") in origin_stages
        and item.get("source_collection") == "elements"
        and item.get("kind") == source_kind
        and item.get("unit_id") == target_unit_id
        and isinstance(item.get("handoff_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", item["handoff_sha256"]) is not None
        for item in source.get("handoff_projection_history", [])
    )


def edge_allowed(
    matrix: dict[tuple[str | None, str], dict[str, Any]],
    target_stage: str | None, target_kind: str,
    source_id: str, source_kind: str | None,
    source: dict[str, Any] | None, target_unit_id: str,
    *, source_is_local: bool,
) -> bool:
    """One decision for Host external-ID projection and Gate/Stage Trace."""
    rule = matrix.get((target_stage, target_kind))
    if rule is None:
        return False
    if source_kind in rule["allowed_upstream"]:
        return True
    return (
        not source_is_local
        and source_kind == kind_from_id(source_id)
        and _formal_inherited_edge_allowed(rule, source_id, source, target_unit_id)
    )


def validate_profile_kind_policy(profile: dict[str, Any], catalog: dict[str, Any]) -> None:
    policy = profile.get("kind_policy")
    if not isinstance(policy, dict) or set(policy) != PROFILE_BUCKETS:
        raise RuntimeContractError(f"PROFILE_KIND_POLICY_INVALID:{profile.get('stage')}")
    known = set(catalog["kinds"])
    for bucket in PROFILE_BUCKETS:
        values = policy[bucket]
        if not isinstance(values, list) or len(values) != len(set(values)):
            raise RuntimeContractError(f"PROFILE_KIND_BUCKET_INVALID:{profile.get('stage')}:{bucket}")
        unknown = sorted(set(values) - known)
        if unknown:
            raise RuntimeContractError(f"PROFILE_KIND_UNKNOWN:{profile.get('stage')}:{bucket}:{','.join(unknown)}")
    if profile.get("required_kinds") != policy["unit_required"]:
        raise RuntimeContractError(f"PROFILE_REQUIRED_KINDS_DRIFT:{profile.get('stage')}")
    assigned: dict[str, str] = {}
    for bucket in PROFILE_BUCKETS:
        for kind in policy[bucket]:
            if kind in assigned:
                raise RuntimeContractError(
                    f"PROFILE_KIND_BUCKET_OVERLAP:{profile.get('stage')}:{kind}:"
                    f"{assigned[kind]}:{bucket}"
                )
            assigned[kind] = bucket
    for kind in set(policy["stage_required"]) | set(policy["unit_required"]):
        spec = catalog["kinds"][kind]
        if spec["storage"] != "ARTIFACT" or profile["stage"] not in spec["producer_stages"]:
            raise RuntimeContractError(f"PROFILE_KIND_NOT_PRODUCIBLE:{profile.get('stage')}:{kind}")
    for kind in policy["governance"]:
        if catalog["kinds"][kind]["storage"] == "ARTIFACT":
            raise RuntimeContractError(f"PROFILE_GOVERNANCE_KIND_IS_ARTIFACT:{profile.get('stage')}:{kind}")
    expected_authorable = set(authorable_kinds(catalog, profile["stage"]))
    declared_authorable = (
        set(policy["stage_required"])
        | set(policy["unit_required"])
        | set(policy["conditional"])
    )
    if expected_authorable != declared_authorable:
        missing = sorted(expected_authorable - declared_authorable)
        excess = sorted(declared_authorable - expected_authorable)
        raise RuntimeContractError(
            f"PROFILE_AUTHORABLE_KIND_COVERAGE_INVALID:{profile.get('stage')}:"
            f"missing={','.join(missing)}:excess={','.join(excess)}"
        )


def authorable_kinds(catalog: dict[str, Any], stage: str) -> list[str]:
    return sorted(
        kind
        for kind, spec in catalog["kinds"].items()
        if spec["storage"] == "ARTIFACT" and spec["authorable"] and stage in spec["producer_stages"]
    )


def validate_artifact_kinds(
    artifact: dict[str, Any],
    profile: dict[str, Any],
    catalog: dict[str, Any],
    known_external_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    elements = artifact.get("semantic_manifest", {}).get("elements", [])
    internal_ids = {item.get("id") for item in elements if isinstance(item, dict)}
    known_ids = internal_ids | set(known_external_ids or set())
    kinds = catalog["kinds"]
    actual_kinds: set[str] = set()
    for element in elements:
        identifier = element.get("id", "")
        kind = element.get("kind", "")
        actual_kinds.add(kind)
        spec = kinds.get(kind)
        if spec is None:
            errors.append({"code": "SEMANTIC_KIND_UNKNOWN", "id": identifier, "kind": kind})
            continue
        if kind_from_id(identifier) != spec["prefix"]:
            errors.append({"code": "SEMANTIC_KIND_PREFIX_MISMATCH", "id": identifier, "kind": kind, "expected_prefix": spec["prefix"]})
        if spec["storage"] != "ARTIFACT" or not spec["authorable"]:
            errors.append({"code": "SEMANTIC_KIND_NOT_AUTHORABLE", "id": identifier, "kind": kind, "storage": spec["storage"]})
        if profile["stage"] not in spec["producer_stages"]:
            errors.append({"code": "SEMANTIC_KIND_STAGE_FORBIDDEN", "id": identifier, "kind": kind, "stage": profile["stage"]})
        upstream_ids = element.get("upstream_ids", [])
        if spec["requires_upstream"] and not upstream_ids:
            errors.append({"code": "SEMANTIC_KIND_UPSTREAM_REQUIRED", "id": identifier, "kind": kind})
        required_attributes = spec.get("required_attributes", {})
        for attribute, allowed_values in required_attributes.items():
            if element.get(attribute) not in allowed_values:
                errors.append({
                    "code": "SEMANTIC_KIND_ATTRIBUTE_INVALID", "id": identifier, "kind": kind,
                    "attribute": attribute, "allowed_values": allowed_values,
                })
    unit_required = set(profile["kind_policy"]["unit_required"])
    for missing in sorted(unit_required - actual_kinds):
        errors.append({"code": "REQUIRED_KIND_MISSING", "kind": missing, "scope": "UNIT"})
    applicability = artifact.get("semantic_manifest", {}).get("kind_applicability", [])
    rows: dict[str, dict[str, Any]] = {}
    for row in applicability:
        kind = row.get("kind")
        if kind in rows:
            errors.append({"code": "CONDITIONAL_KIND_DISPOSITION_DUPLICATE", "kind": kind})
        rows[kind] = row
        if kind not in profile["kind_policy"]["conditional"]:
            errors.append({"code": "CONDITIONAL_KIND_NOT_DECLARED", "kind": kind})
        if row.get("status") == "APPLICABLE" and kind not in actual_kinds:
            errors.append({"code": "CONDITIONAL_KIND_APPLICABLE_MISSING", "kind": kind})
        if row.get("status") == "NOT_APPLICABLE" and kind in actual_kinds:
            errors.append({"code": "CONDITIONAL_KIND_CONTRADICTION", "kind": kind})
        unknown_evidence = sorted(set(row.get("evidence_ids", [])) - known_ids)
        if unknown_evidence:
            errors.append({"code": "CONDITIONAL_KIND_EVIDENCE_UNKNOWN", "kind": kind, "ids": unknown_evidence})
    for kind in profile["kind_policy"]["conditional"]:
        if kind not in actual_kinds and kind not in rows:
            errors.append({"code": "CONDITIONAL_KIND_DISPOSITION_MISSING", "kind": kind})
    return errors


def validate_stage_kind_coverage(
    artifacts: list[dict[str, Any]], profile: dict[str, Any], catalog: dict[str, Any]
) -> list[dict[str, Any]]:
    actual = {
        item.get("kind")
        for artifact in artifacts
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
    }
    return [
        {"code": "STAGE_REQUIRED_KIND_MISSING", "kind": kind}
        for kind in profile["kind_policy"]["stage_required"]
        if kind not in actual
    ]


def validate_inherited_kind_coverage(
    profile: dict[str, Any],
    external_ids: set[str] | list[str],
    external_elements: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Verify that every mandatory upstream kind is available by stable ID.

    Handoffs carry explicit element metadata in v2.  Typed legacy external IDs
    remain accepted, but an untyped identifier cannot satisfy a kind contract.
    """
    actual = {
        item.get("kind")
        for item in (external_elements or {}).values()
        if isinstance(item, dict) and isinstance(item.get("kind"), str)
    }
    actual.update(
        kind
        for identifier in external_ids
        if (kind := kind_from_id(identifier)) is not None
    )
    return [
        {"code": "INHERITED_KIND_MISSING", "kind": kind, "scope": "UPSTREAM_HANDOFF"}
        for kind in profile["kind_policy"]["inherited_required"]
        if kind not in actual
    ]
