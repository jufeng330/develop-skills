from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import shutil
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runtime import (
    AUXILIARY_SETTLED_STATUSES,
    COMPLETION_POLICIES,
    KNOWLEDGE_REVIEW_FLOWS,
    PASSING_STATUSES,
    ROLE_FLOWS,
    ROLE_STATUSES,
    STAGE_STATUSES,
    UNIT_STATUSES,
)


STATE_FILE = "state.json"
DATABASE_FILE = "runtime.db"
DEFAULT_MAX_CONCURRENCY = 3
MAX_CONCURRENCY = 32
FORMAL_STAGE_ORDER = (
    "master-prd",
    "userstory",
    "detailed-requirements",
    "webui",
    "technical-design",
    "operations-manual",
    "spring-cloud-code",
    "web-frontend-code",
    "fullstack-integration",
)


class RuntimeContractError(ValueError):
    """Raised when a deterministic runtime contract is violated."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_value(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _projection_history_entry(
    handoff_stage: str,
    handoff_sha256: str,
    source_collection: str,
    item: dict[str, Any],
) -> dict[str, Any]:
    return {
        "stage": handoff_stage,
        "handoff_sha256": handoff_sha256,
        "source_collection": source_collection,
        "unit_id": item.get("unit_id"),
        "kind": item.get("kind"),
        "name": item.get("name"),
        "authority": item.get("authority", []),
        "projects_inherited_id": (
            source_collection == "elements"
            and item.get("projects_inherited_id") is True
        ),
    }


def _append_unique_values(values: list[Any], additions: list[Any]) -> list[Any]:
    result = list(values)
    fingerprints = {sha256_value(item) for item in result}
    for item in additions:
        fingerprint = sha256_value(item)
        if fingerprint not in fingerprints:
            result.append(item)
            fingerprints.add(fingerprint)
    return result


def _merge_ordered_handoff_element(
    identifier: str,
    previous: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    if previous.get("kind") != current.get("kind"):
        raise RuntimeContractError(
            f"UPSTREAM_HANDOFF_ELEMENT_KIND_CONFLICT:{identifier}"
        )
    if previous.get("unit_id") != current.get("unit_id"):
        raise RuntimeContractError(
            f"UPSTREAM_HANDOFF_ELEMENT_UNIT_CONFLICT:{identifier}"
        )
    identity_keys = ("unit_id", "kind", "name", "authority")
    same_representation = all(
        previous.get(key) == current.get(key) for key in identity_keys
    )
    if not same_representation and current.get("projects_inherited_id") is not True:
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_ELEMENT_CONFLICT:{identifier}")

    # A later formal stage may refine the representation of the same Stable ID,
    # but never its kind or owning unit.  The latest explicit projection is the
    # current authority while all earlier byte-level representations remain in
    # the audit history.
    merged = copy.deepcopy(current if not same_representation else previous)
    merged["inherited"] = True
    names = [
        value
        for value in [
            *previous.get("name_variants", []),
            previous.get("name"),
            *current.get("name_variants", []),
            current.get("name"),
        ]
        if isinstance(value, str) and value
    ]
    merged["name_variants"] = list(dict.fromkeys(names))
    merged["handoff_projection_history"] = _append_unique_values(
        list(previous.get("handoff_projection_history", [])),
        list(current.get("handoff_projection_history", [])),
    )
    if not same_representation:
        merged["projects_inherited_id"] = True
    return merged


def _upstream_handoff_record(path: Path) -> tuple[dict[str, Any], set[str], dict[str, dict[str, Any]]]:
    resolved = path.resolve()
    handoff = read_json(resolved)
    if not isinstance(handoff, dict):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_INVALID:{resolved}")
    if handoff.get("formal") is not True:
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_NOT_FORMAL:{resolved}")
    if handoff.get("status") not in PASSING_STATUSES:
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_NOT_PASSING:{resolved}")
    trace = handoff.get("trace")
    if not isinstance(trace, dict) or not isinstance(trace.get("elements"), dict):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_TRACE_INVALID:{resolved}")
    if trace.get("status") != "PASS" or trace.get("errors") not in (None, []):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_TRACE_NOT_PASSING:{resolved}")
    external_ids = trace.get("external_ids", [])
    if not isinstance(external_ids, list) or any(not isinstance(item, str) or not item for item in external_ids):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_EXTERNAL_IDS_INVALID:{resolved}")
    external_elements = trace.get("external_elements", {})
    if not isinstance(external_elements, dict):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_EXTERNAL_ELEMENTS_INVALID:{resolved}")
    ids = set(trace["elements"].keys()) | set(external_ids)
    if any(not isinstance(item, str) or not item for item in ids):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_ELEMENT_IDS_INVALID:{resolved}")
    knowledge = handoff.get("knowledge", {})
    if knowledge and not isinstance(knowledge, dict):
        raise RuntimeContractError(f"UPSTREAM_HANDOFF_KNOWLEDGE_INVALID:{resolved}")
    for collection in ("expert_contracts", "registries"):
        for item in knowledge.get(collection, []):
            target = Path(item.get("path", ""))
            if not target.is_file() or sha256_file(target) != item.get("sha256"):
                raise RuntimeContractError(f"UPSTREAM_KNOWLEDGE_HASH_DRIFT:{target}")
    for key in ("source_object_baseline", "standard_applicability"):
        item = knowledge.get(key)
        if item:
            target = Path(item.get("path", ""))
            if not target.is_file() or sha256_file(target) != item.get("sha256"):
                raise RuntimeContractError(f"UPSTREAM_KNOWLEDGE_HASH_DRIFT:{target}")
    handoff_stage = handoff.get("stage")
    if handoff_stage not in FORMAL_STAGE_ORDER:
        raise RuntimeContractError(
            f"UPSTREAM_HANDOFF_STAGE_UNKNOWN:{handoff_stage}:{resolved}"
        )
    handoff_sha256 = sha256_file(resolved)
    semantic_spine = handoff.get("semantic_spine")
    if semantic_spine is not None:
        if (
            not isinstance(semantic_spine, dict)
            or semantic_spine.get("schema_version") != 1
            or semantic_spine.get("origin_stage") != "master-prd"
        ):
            raise RuntimeContractError(f"UPSTREAM_SEMANTIC_SPINE_INVALID:{resolved}")
        requirement_path = Path(semantic_spine.get("requirement_contract_path", ""))
        if (
            not requirement_path.is_file()
            or sha256_file(requirement_path)
            != semantic_spine.get("requirement_contract_sha256")
        ):
            raise RuntimeContractError(
                f"UPSTREAM_SEMANTIC_REQUIREMENT_CONTRACT_HASH_DRIFT:{resolved}"
            )
        requirement_contract = read_json(requirement_path)
        expected_coverage = {
            item["requirement_id"]: {
                "requirement_id": item["requirement_id"],
                "artifact_contracts": item["artifact_contracts"],
                "handoff_contracts": item["handoff_contracts"],
                "gate_family": item["gate_family"],
                "assembly_heading": item["assembly_heading"],
                "status": "HASH_BOUND_AND_ASSEMBLED",
            }
            for item in requirement_contract.get("requirements", [])
        }
        coverage = handoff.get("semantic_requirement_coverage", [])
        if (
            not isinstance(coverage, list)
            or len(coverage) != len(expected_coverage)
            or any(
                not isinstance(item, dict)
                or expected_coverage.get(item.get("requirement_id")) != item
                for item in coverage
            )
        ):
            raise RuntimeContractError(
                f"UPSTREAM_SEMANTIC_REQUIREMENT_COVERAGE_INVALID:{resolved}"
            )
        spine_units = semantic_spine.get("units")
        if not isinstance(spine_units, list):
            raise RuntimeContractError(f"UPSTREAM_SEMANTIC_SPINE_UNITS_INVALID:{resolved}")
        spine_unit_ids: list[str] = []
        for unit in spine_units:
            if not isinstance(unit, dict):
                raise RuntimeContractError(f"UPSTREAM_SEMANTIC_SPINE_UNIT_INVALID:{resolved}")
            unit_id = unit.get("unit_id")
            spine_unit_ids.append(unit_id)
            artifact_path = Path(unit.get("path", ""))
            artifact = read_json(artifact_path) if artifact_path.is_file() else None
            if (
                artifact is None
                or sha256_file(artifact_path) != unit.get("sha256")
                or sha256_value(artifact) != unit.get("value_sha256")
            ):
                raise RuntimeContractError(
                    f"UPSTREAM_SEMANTIC_SPINE_ARTIFACT_HASH_DRIFT:{unit_id}"
                )
            contracts = unit.get("semantic_contracts", [])
            if (
                unit.get("semantic_contract_set_sha256") != sha256_value(contracts)
                or {item.get("name") for item in contracts}
                != {"object_model", "goal_model", "business_semantic_model"}
            ):
                raise RuntimeContractError(
                    f"UPSTREAM_SEMANTIC_SPINE_CONTRACT_SET_INVALID:{unit_id}"
                )
            for binding in contracts:
                name = binding.get("name")
                if name not in artifact or sha256_value(artifact[name]) != binding.get("value_sha256"):
                    raise RuntimeContractError(
                        f"UPSTREAM_SEMANTIC_SPINE_CONTRACT_HASH_DRIFT:{unit_id}:{name}"
                    )
        if len(spine_unit_ids) != len(set(spine_unit_ids)):
            raise RuntimeContractError(f"UPSTREAM_SEMANTIC_SPINE_UNIT_DUPLICATE:{resolved}")
    combined_elements = {**external_elements, **trace["elements"]}
    inherited_elements: dict[str, dict[str, Any]] = {}
    for identifier, item in combined_elements.items():
        if identifier not in ids or not isinstance(item, dict):
            continue
        source_collection = (
            "elements" if identifier in trace["elements"] else "external_elements"
        )
        history = item.get("handoff_projection_history", [])
        if not isinstance(history, list) or any(
            not isinstance(entry, dict) for entry in history
        ):
            raise RuntimeContractError(
                f"UPSTREAM_HANDOFF_PROJECTION_HISTORY_INVALID:{identifier}"
            )
        names = item.get("name_variants", [])
        if not isinstance(names, list) or any(
            not isinstance(name, str) or not name for name in names
        ):
            raise RuntimeContractError(
                f"UPSTREAM_HANDOFF_NAME_VARIANTS_INVALID:{identifier}"
            )
        projection = {
            "unit_id": item.get("unit_id"),
            "kind": item.get("kind"),
            "name": item.get("name"),
            "authority": item.get("authority", []),
            # `inherited` describes the receiving session's point of view.  A
            # directly imported producer node and the same transitively
            # forwarded node must therefore normalize to the same identity.
            "inherited": True,
            "projects_inherited_id": (
                source_collection == "elements"
                and item.get("projects_inherited_id") is True
            ),
            "name_variants": list(dict.fromkeys([
                *names,
                *([item["name"]] if isinstance(item.get("name"), str) and item["name"] else []),
            ])),
            "handoff_projection_history": _append_unique_values(
                list(history),
                [
                    _projection_history_entry(
                        handoff_stage,
                        handoff_sha256,
                        source_collection,
                        item,
                    )
                ],
            ),
        }
        inherited_elements[identifier] = projection
    return (
        {
            "path": str(resolved),
            "sha256": handoff_sha256,
            "stage": handoff_stage,
            "formal_stage_order": FORMAL_STAGE_ORDER.index(handoff_stage),
            "status": handoff.get("status"),
            "imported_id_count": len(ids),
            "knowledge": knowledge,
            "semantic_spine": semantic_spine,
            "stage_summary": handoff.get("stage_summary"),
            "semantic_requirement_coverage": handoff.get(
                "semantic_requirement_coverage", []
            ),
        },
        ids,
        inherited_elements,
    )


def verify_upstream_handoffs(state: dict[str, Any]) -> None:
    for item in state.get("upstream_handoffs", []):
        path = Path(item["path"])
        if not path.is_file() or sha256_file(path) != item.get("sha256"):
            raise RuntimeContractError(f"UPSTREAM_HANDOFF_HASH_DRIFT:{path}")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeContractError(f"FILE_NOT_FOUND:{path}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeContractError(f"INVALID_JSON:{path}:{exc.msg}") from exc


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def atomic_copy_file(source: Path, destination: Path) -> None:
    """Copy bytes durably without exposing a partial destination."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with source.open("rb") as source_handle, os.fdopen(descriptor, "wb") as destination_handle:
            shutil.copyfileobj(source_handle, destination_handle)
            destination_handle.flush()
            os.fsync(destination_handle.fileno())
        os.replace(temporary_name, destination)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def load_profile(skill_root: Path, stage: str) -> dict[str, Any]:
    path = skill_root / "config/stages" / f"{stage}.yaml"
    profile = read_json(path)
    if profile.get("stage") != stage:
        raise RuntimeContractError(f"PROFILE_STAGE_MISMATCH:{stage}")
    required = {
        "unit_kind",
        "required_inputs",
        "required_handoff_stages",
        "default_role_flow",
        "default_knowledge_review_flow",
        "default_max_reworks",
        "default_completion_policy",
        "artifact_schema",
        "response_schema",
        "gate",
        "required_sections",
        "required_kinds",
        "kind_policy",
        "prompt_modules",
        "pre_role_prompts",
        "pre_role_modules",
        "template_modules",
        "assembly_template",
        "quality_contract_path",
    }
    missing = sorted(required - set(profile))
    if missing:
        raise RuntimeContractError(f"PROFILE_FIELDS_MISSING:{','.join(missing)}")
    quality_contract = read_json(skill_root / profile["quality_contract_path"])
    if quality_contract.get("stage") != stage:
        raise RuntimeContractError(f"QUALITY_CONTRACT_STAGE_MISMATCH:{stage}")
    if quality_contract.get("required_sections") != profile["required_sections"]:
        raise RuntimeContractError(f"QUALITY_CONTRACT_SECTIONS_MISMATCH:{stage}")
    if quality_contract.get("required_kinds") != profile["required_kinds"]:
        raise RuntimeContractError(f"QUALITY_CONTRACT_KINDS_MISMATCH:{stage}")
    if quality_contract.get("gate") != profile["gate"]:
        raise RuntimeContractError(f"QUALITY_CONTRACT_GATE_MISMATCH:{stage}")
    semantic_contract_path = profile.get("semantic_requirement_contract_path")
    if semantic_contract_path:
        semantic_contract = read_json(skill_root / semantic_contract_path)
        if semantic_contract.get("schema_version") != 1 or semantic_contract.get("stage") != stage:
            raise RuntimeContractError(f"SEMANTIC_REQUIREMENT_CONTRACT_INVALID:{stage}")
        requirements = semantic_contract.get("requirements")
        if not isinstance(requirements, list) or not requirements:
            raise RuntimeContractError(f"SEMANTIC_REQUIREMENT_CONTRACT_EMPTY:{stage}")
        consumer_roles = semantic_contract.get("consumer_roles")
        if (
            not isinstance(consumer_roles, list)
            or not consumer_roles
            or len(consumer_roles) != len(set(consumer_roles))
            or set(consumer_roles) != set(profile.get("semantic_core_roles", []))
        ):
            raise RuntimeContractError(
                f"SEMANTIC_REQUIREMENT_CONSUMER_ROLES_MISMATCH:{stage}"
            )
        identifiers = [item.get("requirement_id") for item in requirements]
        if any(not isinstance(item, str) or not item for item in identifiers) or len(identifiers) != len(set(identifiers)):
            raise RuntimeContractError(f"SEMANTIC_REQUIREMENT_ID_INVALID:{stage}")
        allowed_contracts = {
            "object_model", "goal_model", "business_semantic_model",
            "business_semantic_model.capability", "business_semantic_model.role",
            "business_semantic_model.rule", "business_semantic_model.process",
            "business_semantic_model.lifecycle", "business_semantic_model.behavior",
            "business_semantic_model.exception_recovery",
        }
        for requirement in requirements:
            if not requirement.get("prompt_modules") or not requirement.get("producer_roles"):
                raise RuntimeContractError(
                    f"SEMANTIC_REQUIREMENT_PRODUCER_MISSING:{requirement.get('requirement_id')}"
                )
            if not set(requirement["producer_roles"]) <= set(consumer_roles):
                raise RuntimeContractError(
                    f"SEMANTIC_REQUIREMENT_PRODUCER_ROLE_INVALID:{requirement.get('requirement_id')}"
                )
            if not set(requirement.get("artifact_contracts", [])) <= allowed_contracts:
                raise RuntimeContractError(
                    f"SEMANTIC_REQUIREMENT_ARTIFACT_PATH_INVALID:{requirement.get('requirement_id')}"
                )
            if not set(requirement.get("handoff_contracts", [])) <= {
                "object_model", "goal_model", "business_semantic_model"
            }:
                raise RuntimeContractError(
                    f"SEMANTIC_REQUIREMENT_HANDOFF_PATH_INVALID:{requirement.get('requirement_id')}"
                )
            if not isinstance(requirement.get("assembly_heading"), str) or not requirement["assembly_heading"].strip():
                raise RuntimeContractError(
                    f"SEMANTIC_REQUIREMENT_ASSEMBLY_HEADING_MISSING:{requirement.get('requirement_id')}"
                )
        # Keep the validated contract beside the profile in memory so Prompt,
        # Gate, Assembly and Handoff all consume one immutable requirement set.
        # The underscore key is runtime-only; the source profile remains the
        # versioned configuration of record.
        profile["_semantic_requirement_contract"] = semantic_contract
    minimum_subsection_chars = quality_contract.get("minimum_subsection_chars")
    if minimum_subsection_chars is not None:
        if not isinstance(minimum_subsection_chars, int) or minimum_subsection_chars < 1:
            raise RuntimeContractError(f"QUALITY_CONTRACT_SUBSECTION_MINIMUM_INVALID:{stage}")
        modules = profile.get("l4_template_modules")
        if not isinstance(modules, list) or len(modules) != 1:
            raise RuntimeContractError(f"SECTION_CONTRACT_REQUIRES_ONE_L4_TEMPLATE:{stage}")
        template_path = (skill_root / modules[0]).resolve()
        if skill_root.resolve() not in template_path.parents or not template_path.is_file():
            raise RuntimeContractError(f"SECTION_CONTRACT_TEMPLATE_MISSING:{stage}")
        section_order: list[str] = []
        required_subsections: dict[str, list[str]] = {}
        current_section: str | None = None
        for line in template_path.read_text(encoding="utf-8").splitlines():
            heading = re.fullmatch(r"(#{2,3})\s+(.+?)\s*", line.strip())
            if heading is None:
                continue
            title = heading.group(2).strip()
            if len(heading.group(1)) == 2:
                current_section = title
                section_order.append(title)
                required_subsections.setdefault(title, [])
            elif current_section is not None:
                required_subsections[current_section].append(title)
        if section_order != profile["required_sections"]:
            raise RuntimeContractError(f"L4_TEMPLATE_REQUIRED_SECTIONS_MISMATCH:{stage}")
        empty = [section for section, values in required_subsections.items() if not values]
        if empty:
            raise RuntimeContractError(
                f"L4_TEMPLATE_REQUIRED_SUBSECTIONS_MISSING:{stage}:{','.join(empty)}"
            )
        profile["required_subsections"] = required_subsections
    else:
        profile["required_subsections"] = {}
    registrar_mode = profile.get("knowledge_registrar_mode")
    if profile.get("knowledge_registry"):
        if registrar_mode not in {
            "semantic-agent",
            "deterministic-inherit-with-delta",
            "deterministic-master-with-delta",
        }:
            raise RuntimeContractError(
                f"PROFILE_KNOWLEDGE_REGISTRAR_MODE_INVALID:{stage}:{registrar_mode}"
            )
        if "KNOWLEDGE_REGISTRAR" not in profile.get("pre_roles", []):
            raise RuntimeContractError(
                f"PROFILE_KNOWLEDGE_REGISTRAR_ROLE_MISSING:{stage}"
            )
        if stage == "master-prd" and registrar_mode not in {
            "semantic-agent",
            "deterministic-master-with-delta",
        }:
            raise RuntimeContractError(
                "MASTER_PRD_REQUIRES_SEMANTIC_KNOWLEDGE_REGISTRAR"
            )
    elif registrar_mode is not None:
        raise RuntimeContractError(
            f"PROFILE_KNOWLEDGE_REGISTRAR_MODE_WITHOUT_REGISTRY:{stage}"
        )
    profile["quality_contract"] = quality_contract
    from runtime.kind_policy import load_kind_catalog, validate_profile_kind_policy

    validate_profile_kind_policy(profile, load_kind_catalog(skill_root))
    return profile


def _validate_role_flow(role_flow: str, max_reworks: int) -> tuple[str, int]:
    if role_flow not in ROLE_FLOWS:
        raise RuntimeContractError(f"UNKNOWN_ROLE_FLOW:{role_flow}")
    if isinstance(max_reworks, bool) or not isinstance(max_reworks, int) or max_reworks < 0:
        raise RuntimeContractError("MAX_REWORKS_MUST_BE_NON_NEGATIVE_INTEGER")
    if role_flow != "author-reviewer-rework":
        max_reworks = 0
    return role_flow, max_reworks


def _validate_knowledge_review_flow(flow: str) -> str:
    if flow not in KNOWLEDGE_REVIEW_FLOWS:
        raise RuntimeContractError(f"UNKNOWN_KNOWLEDGE_REVIEW_FLOW:{flow}")
    return flow


def _validate_knowledge_max_reworks(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RuntimeContractError("KNOWLEDGE_MAX_REWORKS_MUST_BE_NON_NEGATIVE_INTEGER")
    return value


def _validate_max_concurrency(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CONCURRENCY:
        raise RuntimeContractError(f"MAX_CONCURRENCY_MUST_BE_1_TO_{MAX_CONCURRENCY}")
    return value


def configured_pre_roles(profile: dict[str, Any], knowledge_review_flow: str) -> list[str]:
    """Project knowledge review independently from the AUTHOR role flow."""
    roles = list(profile.get("pre_roles", []))
    if knowledge_review_flow == "expert-only":
        roles = [role for role in roles if role != "DOMAIN_ARCHITECT_REVIEWER"]
    if profile.get("deterministic_oracle"):
        roles = [role for role in roles if role != "ORACLE_STAGE"]
    return roles


def configured_post_roles(profile: dict[str, Any]) -> list[str]:
    """Return stage roles that may run only after every business unit passed."""
    return list(profile.get("post_roles", []))


def _validate_completion_policy(completion_policy: str) -> str:
    if completion_policy not in COMPLETION_POLICIES:
        raise RuntimeContractError(f"UNKNOWN_COMPLETION_POLICY:{completion_policy}")
    return completion_policy


def _input_record(name: str, path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    if not resolved.is_file():
        raise RuntimeContractError(f"INPUT_NOT_FILE:{name}:{resolved}")
    digest = sha256_file(resolved)
    token = re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-") or "SOURCE"
    return {
        "name": name,
        "source_id": f"SRC-{token}",
        "path": str(resolved),
        "sha256": digest,
    }


def _scope_map_record(path: Path | None, unit_ids: list[str], unit_kind: str) -> dict[str, Any] | None:
    if path is None:
        return None
    resolved = path.resolve()
    payload = read_json(resolved)
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise RuntimeContractError("SCOPE_MAP_SCHEMA_INVALID")
    if payload.get("target_unit_kind") != unit_kind:
        raise RuntimeContractError(
            f"SCOPE_MAP_TARGET_KIND_MISMATCH:{payload.get('target_unit_kind')}:{unit_kind}"
        )
    mappings = payload.get("mappings")
    if not isinstance(mappings, list):
        raise RuntimeContractError("SCOPE_MAP_MAPPINGS_REQUIRED")
    seen: set[str] = set()
    for mapping in mappings:
        if not isinstance(mapping, dict) or not isinstance(mapping.get("target_unit_id"), str):
            raise RuntimeContractError("SCOPE_MAP_MAPPING_INVALID")
        target = mapping["target_unit_id"]
        if target in seen:
            raise RuntimeContractError(f"SCOPE_MAP_TARGET_DUPLICATE:{target}")
        seen.add(target)
        upstream = mapping.get("upstream")
        if not isinstance(upstream, list) or not upstream:
            raise RuntimeContractError(f"SCOPE_MAP_UPSTREAM_REQUIRED:{target}")
        identities: set[tuple[str, str]] = set()
        for item in upstream:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) and item[key].strip()
                for key in ("stage", "unit_id", "relation")
            ):
                raise RuntimeContractError(f"SCOPE_MAP_UPSTREAM_INVALID:{target}")
            identity = (item["stage"], item["unit_id"])
            if identity in identities:
                raise RuntimeContractError(f"SCOPE_MAP_UPSTREAM_DUPLICATE:{target}:{identity[0]}:{identity[1]}")
            identities.add(identity)
    missing = sorted(set(unit_ids) - seen)
    unknown = sorted(seen - set(unit_ids))
    if missing:
        raise RuntimeContractError(f"SCOPE_MAP_TARGETS_MISSING:{','.join(missing)}")
    if unknown:
        raise RuntimeContractError(f"SCOPE_MAP_TARGETS_UNKNOWN:{','.join(unknown)}")
    return {
        "path": str(resolved),
        "sha256": sha256_file(resolved),
        "value_sha256": sha256_value(payload),
        "target_unit_kind": unit_kind,
        "mappings": mappings,
    }


def _source_partition_record(
    path: Path | None, unit_ids: list[str], input_names: set[str]
) -> dict[str, Any] | None:
    if path is None:
        return None
    resolved = path.resolve()
    payload = read_json(resolved)
    partitions = payload.get("partitions") if isinstance(payload, dict) else None
    if payload.get("schema_version") != 1 or not isinstance(partitions, list) or len(partitions) < 2:
        raise RuntimeContractError("SOURCE_PARTITION_MANIFEST_INVALID")
    covered_units: list[str] = []
    covered_inputs: set[str] = set()
    shard_ids: set[str] = set()
    for item in partitions:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), list) and item[key] for key in ("unit_ids", "input_names")
        ) or not isinstance(item.get("shard_id"), str) or not item["shard_id"].strip():
            raise RuntimeContractError("SOURCE_PARTITION_ENTRY_INVALID")
        if item["shard_id"] in shard_ids:
            raise RuntimeContractError(f"SOURCE_PARTITION_SHARD_DUPLICATE:{item['shard_id']}")
        shard_ids.add(item["shard_id"])
        covered_units.extend(item["unit_ids"])
        covered_inputs.update(item["input_names"])
        if len(item["unit_ids"]) != len(set(item["unit_ids"])):
            raise RuntimeContractError(f"SOURCE_PARTITION_UNIT_DUPLICATE:{item['shard_id']}")
        unknown_inputs = sorted(set(item["input_names"]) - input_names)
        if unknown_inputs:
            raise RuntimeContractError(f"SOURCE_PARTITION_INPUT_UNKNOWN:{','.join(unknown_inputs)}")
    if len(covered_units) != len(set(covered_units)) or set(covered_units) != set(unit_ids):
        raise RuntimeContractError("SOURCE_PARTITION_UNIT_DENOMINATOR_MISMATCH")
    if covered_inputs != input_names:
        raise RuntimeContractError("SOURCE_PARTITION_INPUT_DENOMINATOR_MISMATCH")
    return {
        "path": str(resolved), "sha256": sha256_file(resolved),
        "value_sha256": sha256_value(payload), "partitions": partitions,
    }


def create_session(
    skill_root: Path,
    session_dir: Path,
    stage: str,
    unit_ids: list[str],
    role_flow: str | None = None,
    max_reworks: int | None = None,
    inputs: dict[str, Path] | None = None,
    external_ids: list[str] | None = None,
    mode: str = "guided",
    execution_mode: str = "serial",
    object_map: dict[str, list[str]] | None = None,
    upstream_handoffs: list[Path] | None = None,
    quality_debt_mode: str = "manual",
    completion_policy: str | None = None,
    scope_map_path: Path | None = None,
    allow_missing_semantic_handoffs: bool = False,
    source_partition_manifest_path: Path | None = None,
    knowledge_review_flow: str | None = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    knowledge_max_reworks: int | None = None,
    code_execution_contract_path: Path | None = None,
    allow_untrusted_code_fixture: bool = False,
) -> dict[str, Any]:
    if not unit_ids or any(not item.strip() for item in unit_ids):
        raise RuntimeContractError("UNITS_REQUIRED")
    if len(set(unit_ids)) != len(unit_ids):
        raise RuntimeContractError("DUPLICATE_UNIT_ID")
    profile = load_profile(skill_root, stage)
    unit_kind = profile.get("unit_kind", "L4")
    from runtime.code_execution import bind_code_execution_contract
    from runtime.kind_policy import load_kind_catalog, validate_inherited_kind_coverage

    code_execution_contract = bind_code_execution_contract(
        skill_root,
        code_execution_contract_path,
        stage,
        allow_untrusted_code_fixture,
    )

    kind_catalog = load_kind_catalog(skill_root)
    chosen_flow = role_flow or profile["default_role_flow"]
    requested_reworks = profile["default_max_reworks"] if max_reworks is None else max_reworks
    chosen_flow, chosen_reworks = _validate_role_flow(chosen_flow, requested_reworks)
    code_max_repairs = requested_reworks if profile.get("execution_class") == "CODE" else 0
    chosen_knowledge_review_flow = _validate_knowledge_review_flow(
        knowledge_review_flow or profile["default_knowledge_review_flow"]
    )
    requested_knowledge_reworks = (
        requested_reworks if knowledge_max_reworks is None else knowledge_max_reworks
    )
    chosen_knowledge_reworks = _validate_knowledge_max_reworks(requested_knowledge_reworks)
    if chosen_knowledge_review_flow == "expert-only":
        chosen_knowledge_reworks = 0
    chosen_max_concurrency = _validate_max_concurrency(max_concurrency)
    chosen_completion_policy = _validate_completion_policy(
        completion_policy or profile["default_completion_policy"]
    )
    if mode not in {"guided", "yolo", "headless"}:
        raise RuntimeContractError(f"UNKNOWN_MODE:{mode}")
    if execution_mode not in {"serial", "parallel-code"}:
        raise RuntimeContractError(f"UNKNOWN_EXECUTION_MODE:{execution_mode}")
    if quality_debt_mode not in {"manual", "auto-accept-after-two-reworks"}:
        raise RuntimeContractError(f"UNKNOWN_QUALITY_DEBT_MODE:{quality_debt_mode}")
    object_map = object_map or {}
    unknown_object_units = sorted(set(object_map) - set(unit_ids))
    if unknown_object_units:
        raise RuntimeContractError(f"OBJECT_MAP_UNKNOWN_UNITS:{','.join(unknown_object_units)}")
    session_dir = session_dir.resolve()
    state_path = session_dir / STATE_FILE
    if state_path.exists():
        raise RuntimeContractError(f"SESSION_ALREADY_EXISTS:{session_dir}")
    input_records = [_input_record(name, path) for name, path in sorted((inputs or {}).items())]
    supplied_names = {item["name"] for item in input_records}
    missing_inputs = sorted(set(profile.get("required_inputs", [])) - supplied_names)
    handoff_records: list[dict[str, Any]] = []
    imported_external_ids: set[str] = set(external_ids or [])
    imported_external_elements: dict[str, dict[str, Any]] = {}
    loaded_handoffs: list[
        tuple[dict[str, Any], set[str], dict[str, dict[str, Any]]]
    ] = []
    for handoff_path in upstream_handoffs or []:
        loaded_handoffs.append(_upstream_handoff_record(handoff_path))
    loaded_stages = [item[0]["stage"] for item in loaded_handoffs]
    if len(loaded_stages) != len(set(loaded_stages)):
        raise RuntimeContractError("UPSTREAM_HANDOFF_STAGE_DUPLICATE")
    loaded_handoffs.sort(key=lambda item: item[0]["formal_stage_order"])
    for record, imported_ids, inherited_elements in loaded_handoffs:
        handoff_records.append(record)
        imported_external_ids.update(imported_ids)
        for identifier, item in inherited_elements.items():
            previous = imported_external_elements.get(identifier)
            imported_external_elements[identifier] = (
                item
                if previous is None
                else _merge_ordered_handoff_element(identifier, previous, item)
            )
    required_handoff_stages = list(profile.get("required_handoff_stages", []))
    supplied_handoff_stages = {item.get("stage") for item in handoff_records}
    missing_semantic_handoffs = sorted(set(required_handoff_stages) - supplied_handoff_stages)
    if allow_missing_semantic_handoffs:
        missing_semantic_handoffs = []
    scope_map = _scope_map_record(scope_map_path, unit_ids, unit_kind)
    if handoff_records and unit_kind != "L4" and scope_map is None:
        raise RuntimeContractError(f"SCOPE_MAP_REQUIRED_FOR_UNIT_KIND:{unit_kind}")
    source_partitions = _source_partition_record(
        source_partition_manifest_path, unit_ids, supplied_names
    ) if stage == "master-prd" else None
    if source_partition_manifest_path is not None and stage != "master-prd":
        raise RuntimeContractError("SOURCE_PARTITION_MASTER_PRD_ONLY")
    state = {
        "schema_version": 1,
        "skill": "orchestrate-product-to-code-v2",
        "session_id": session_dir.name,
        "session_dir": str(session_dir),
        "skill_root": str(skill_root.resolve()),
        "stage": stage,
        "unit_kind": unit_kind,
        "profile_path": str((skill_root / "config/stages" / f"{stage}.yaml").resolve()),
        "profile_sha256": sha256_value(profile),
        "kind_catalog_sha256": kind_catalog["catalog_sha256"],
        "role_flow": chosen_flow,
        "knowledge_review_flow": chosen_knowledge_review_flow,
        "max_reworks": chosen_reworks,
        # Code repair is driven by Runtime verification, not by the semantic
        # AUTHOR/REVIEWER role flow.  Keep its bounded budget independent so
        # author-only does not accidentally disable deterministic repair.
        "code_max_repairs": code_max_repairs,
        "knowledge_max_reworks": chosen_knowledge_reworks,
        "max_concurrency": chosen_max_concurrency,
        "completion_policy": chosen_completion_policy,
        "mode": mode,
        "execution_mode": execution_mode,
        "quality_debt_mode": quality_debt_mode,
        "automation_policy": {
            "continue_independent_units": mode == "yolo",
            "auto_converge_non_p0_rework_exhaustion": (
                mode == "yolo" and chosen_completion_policy == "pass-or-debt"
            ),
            "provider_retry_budget": 0,
        },
        "status": "RUNNING",
        "missing_inputs": missing_inputs,
        "required_handoff_stages": required_handoff_stages,
        "missing_semantic_handoffs": missing_semantic_handoffs,
        # Test/support callers may explicitly waive missing formal handoffs while
        # exercising an isolated stage.  Persist the waiver so request projection
        # preserves the legacy fixture semantics without weakening the CLI path
        # (the public CLI never exposes this switch).
        "semantic_handoff_waiver": allow_missing_semantic_handoffs,
        "semantic_input_policy": "FORMAL_HANDOFF_ONLY",
        "inputs": input_records,
        "audit_inputs": input_records,
        "scope_map": scope_map,
        "source_partitions": source_partitions,
        "execution_class": profile.get("execution_class", "SEMANTIC"),
        "code_execution_contract": code_execution_contract,
        "external_ids": sorted(imported_external_ids),
        "external_elements": imported_external_elements,
        "missing_inherited_kinds": [
            item["kind"]
            for item in validate_inherited_kind_coverage(
                profile, imported_external_ids, imported_external_elements
            )
        ],
        "upstream_handoffs": handoff_records,
        "stage_roles": (
            _build_stage_roles(
                configured_pre_roles(profile, chosen_knowledge_review_flow), unit_ids, object_map, stage
            )
            + _build_stage_roles(
                configured_post_roles(profile), unit_ids, object_map, stage, requires_units_complete=True
            )
        ),
        "stage_debt": [],
        "provider_failures": {},
        "response_failures": {},
        "inventory_approval": None,
        "declared_object_map": object_map,
        "source_object_baseline": None,
        "standard_applicability": None,
        "units": {
            unit_id: {
                "unit_id": unit_id,
                "status": "PENDING",
                "next_role": "AUTHOR",
                "attempt": 0,
                "rework_count": 0,
                "request_path": None,
                "artifact_path": None,
                "artifact_sha256": None,
                "gate_path": None,
                "knowledge_registry_path": None,
                "knowledge_registry_sha256": None,
                "findings": [],
                "debt": [],
                "history": [],
            }
            for unit_id in unit_ids
        },
        "assembled": None,
        "approval": None,
        "handoff": None,
        "events": [],
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    if source_partitions:
        state["stage_roles"] = [
            {
                "role": "SOURCE_ANALYST", "unit_id": "__stage__", "shard_id": item["shard_id"],
                "source_unit_ids": list(item["unit_ids"]), "input_names": list(item["input_names"]),
                "object_ids": [], "status": "PENDING", "attempt": 0,
                "request_path": None, "response_path": None, "debt": [],
            }
            for item in source_partitions["partitions"]
        ]
    for name in ("requests", "responses", "artifacts", "evidence", "output", "stage-artifacts", "delivery"):
        (session_dir / name).mkdir(parents=True, exist_ok=True)
    record_event(state, "SESSION_CREATED", {"stage": stage, "unit_ids": unit_ids})
    if missing_inputs:
        record_event(state, "INPUTS_DECLARED_MISSING", {"names": missing_inputs})
    save_state(session_dir, state)
    return state


def set_quality_debt_mode(state: dict[str, Any], mode: str, reason: str) -> dict[str, Any]:
    if mode not in {"manual", "auto-accept-after-two-reworks"}:
        raise RuntimeContractError(f"UNKNOWN_QUALITY_DEBT_MODE:{mode}")
    if not reason.strip():
        raise RuntimeContractError("QUALITY_DEBT_MODE_REASON_REQUIRED")
    previous = state.get("quality_debt_mode", "manual")
    state["quality_debt_mode"] = mode
    record_event(state, "QUALITY_DEBT_MODE_CONFIGURED", {
        "previous": previous, "current": mode, "reason": reason,
    })
    return {"status": "PASS", "previous": previous, "quality_debt_mode": mode}


def _build_stage_roles(
    roles: list[str],
    unit_ids: list[str],
    object_map: dict[str, list[str]],
    stage: str,
    requires_units_complete: bool = False,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if stage == "master-prd" and "SOURCE_ANALYST" in roles and not object_map:
        roles = ["SOURCE_ANALYST"]
    for role in roles:
        if role in {"DOMAIN_EXPERT", "DOMAIN_ARCHITECT_REVIEWER", "KNOWLEDGE_REGISTRAR"}:
            for unit_id in unit_ids:
                result.append(
                    {
                        "role": role,
                        "unit_id": unit_id,
                        "shard_id": None,
                        "object_ids": list(object_map.get(unit_id, [])),
                        "status": "PENDING",
                        "attempt": 0,
                        "request_path": None,
                        "response_path": None,
                        "debt": [],
                        "requires_units_complete": requires_units_complete,
                    }
                )
        else:
            result.append(
                {
                    "role": role,
                    "unit_id": "__stage__",
                    "shard_id": None,
                    "object_ids": [],
                    "status": "PENDING",
                    "attempt": 0,
                    "request_path": None,
                    "response_path": None,
                    "debt": [],
                    "requires_units_complete": requires_units_complete,
                }
            )
    return result


def load_state(session_dir: Path) -> dict[str, Any]:
    session_dir = session_dir.resolve()
    state = read_json(session_dir / STATE_FILE)
    if state.get("skill") != "orchestrate-product-to-code-v2":
        raise RuntimeContractError("SESSION_SKILL_MISMATCH")
    database = session_dir / DATABASE_FILE
    if database.exists():
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute("SELECT state_sha256 FROM state_snapshot WHERE singleton = 1").fetchone()
        if row and row[0] != sha256_value(state):
            raise RuntimeContractError("STATE_PROJECTION_HASH_DRIFT")
    return state


def save_state(session_dir: Path, state: dict[str, Any]) -> None:
    refresh_failure_projection(state)
    refresh_status_axes(state)
    state["updated_at"] = utc_now()
    session_dir = session_dir.resolve()
    atomic_write_json(session_dir / STATE_FILE, state)
    _sync_runtime_database(session_dir, state)


def _status_axes(status: str) -> tuple[str, str]:
    if status in {"PASS", "PASS_WITH_DEBT"}:
        return "COMPLETED", status
    if status in {"REWORK_ROUTED", "REWORK_PENDING", "REGRESSION_PENDING"}:
        return "READY", "REWORK_REQUIRED"
    if status in {"PENDING", "REVIEW_PENDING", "UNITS_COMPLETED", "READY_FOR_APPROVAL"}:
        return "READY", "NOT_EVALUATED"
    if status == "WAITING_FOR_AGENT":
        return "WAITING", "NOT_EVALUATED"
    if status == "RUNNING":
        return "ACTIVE", "NOT_EVALUATED"
    if status in {"BLOCKED", "DIAGNOSIS_REQUIRED", "PROVIDER_REJECTED"}:
        return "STOPPED", "BLOCKED"
    if status in {"FAILED", "TIMED_OUT"}:
        return "STOPPED", "FAILED"
    raise RuntimeContractError(f"UNKNOWN_RUNTIME_STATUS:{status}")


def refresh_status_axes(state: dict[str, Any]) -> None:
    """Validate state vocabulary and maintain orthogonal execution/quality axes."""
    status = state.get("status")
    if status not in STAGE_STATUSES:
        raise RuntimeContractError(f"UNKNOWN_STAGE_STATUS:{status}")
    state["execution_status"], state["quality_status"] = _status_axes(status)
    for role in state.get("stage_roles", []):
        role_status = role.get("status")
        if role_status not in ROLE_STATUSES:
            raise RuntimeContractError(f"UNKNOWN_ROLE_STATUS:{role_status}")
        role["execution_status"], role["quality_status"] = _status_axes(role_status)
    for unit_id, unit in state.get("units", {}).items():
        unit_status = unit.get("status")
        if unit_status not in UNIT_STATUSES:
            raise RuntimeContractError(f"UNKNOWN_UNIT_STATUS:{unit_id}:{unit_status}")
        unit["execution_status"], unit["quality_status"] = _status_axes(unit_status)
    # Public status projection: keep legacy ``status`` for compatibility while
    # exposing one unambiguous three-axis view.  Semantic authority/disposition
    # stays on artifacts and knowledge records; it is never conflated with
    # execution or delivery state.
    targets = [*state.get("stage_roles", []), *state.get("units", {}).values()]
    delivery_status = status
    if status == "BLOCKED" and state.get("automation_policy", {}).get("continue_independent_units"):
        blocked = any(item.get("status") == "BLOCKED" for item in targets)
        active = any(item.get("status") == "WAITING_FOR_AGENT" for item in targets)
        pending_unit = any(
            item.get("status") in {"PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
            for item in state.get("units", {}).values()
        )
        if blocked and (active or bool(ready_stage_roles(state)) or pending_unit):
            delivery_status = "PARTIAL_BLOCKED"
    semantic_status = (
        "DESIGN_ADOPTED" if status in {"PASS", "PASS_WITH_DEBT"}
        else "DESIGN_PENDING" if state.get("assembled")
        else "EXPERT_RECOMMENDATION" if state.get("inventory_approval")
        else "SOURCE_FACT"
    )
    state["state_axes"] = {
        "semantic_status": semantic_status,
        "execution_status": state["execution_status"],
        "quality_status": state["quality_status"],
        "delivery_status": delivery_status,
    }
    for role in state.get("stage_roles", []):
        role_semantic_status = (
            "SOURCE_FACT" if role.get("role") == "SOURCE_ANALYST"
            else "EXPERT_RECOMMENDATION" if role.get("role") in {
                "DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK", "DOMAIN_ARCHITECT_REVIEWER",
                "DOMAIN_ARCHITECT_REVIEWER_REGRESSION", "KNOWLEDGE_REGISTRAR",
            }
            else "DESIGN_ADOPTED" if role.get("status") in {"PASS", "PASS_WITH_DEBT"}
            else "DESIGN_PENDING"
        )
        role["state_axes"] = {
            "semantic_status": role_semantic_status,
            "execution_status": role["execution_status"],
            "quality_status": role["quality_status"],
            "delivery_status": role.get("status"),
        }
    for unit in state.get("units", {}).values():
        unit["state_axes"] = {
            "semantic_status": (
                "DESIGN_ADOPTED" if unit.get("status") in {"PASS", "PASS_WITH_DEBT"}
                else "DESIGN_PENDING"
            ),
            "execution_status": unit["execution_status"],
            "quality_status": unit["quality_status"],
            "delivery_status": unit.get("status"),
        }
    if status in {"BLOCKED", "DIAGNOSIS_REQUIRED", "PROVIDER_REJECTED"} and state.get("automation_policy", {}).get("continue_independent_units"):
        waiting = any(
            item.get("status") == "WAITING_FOR_AGENT"
            for item in [*state.get("stage_roles", []), *state.get("units", {}).values()]
        )
        ready_units = {"PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
        runnable = bool(ready_stage_roles(state)) or (
            pending_stage_role(state) is None
            and any(item.get("status") in ready_units for item in state.get("units", {}).values())
        )
        if waiting or runnable:
            state["execution_status"] = "ACTIVE"
            state["state_axes"]["execution_status"] = "ACTIVE"


def migrate_legacy_state(
    session_dir: Path,
    state: dict[str, Any],
    completion_policy: str,
    reason: str,
) -> dict[str, Any]:
    """Explicitly upgrade legacy state; never infer policy during ordinary reads."""
    chosen = _validate_completion_policy(completion_policy)
    if not reason.strip():
        raise RuntimeContractError("STATE_MIGRATION_REASON_REQUIRED")
    existing = state.get("completion_policy")
    if existing is not None and existing != chosen:
        raise RuntimeContractError(f"STATE_MIGRATION_POLICY_CONFLICT:{existing}:{chosen}")
    axes_complete = all(
        item.get("execution_status") and item.get("quality_status")
        for item in [state, *state.get("stage_roles", []), *state.get("units", {}).values()]
    )
    if existing is not None and state.get("automation_policy") is not None and axes_complete:
        raise RuntimeContractError("STATE_MIGRATION_NOT_REQUIRED")
    old_sha = sha256_value(state)
    state["completion_policy"] = chosen
    state.setdefault("automation_policy", {
        "continue_independent_units": state.get("mode") == "yolo",
        "auto_converge_non_p0_rework_exhaustion": (
            state.get("mode") == "yolo" and chosen == "pass-or-debt"
        ),
        "provider_retry_budget": 0,
    })
    refresh_status_axes(state)
    identity = {"session_id": state["session_id"], "old_state_sha256": old_sha, "policy": chosen}
    receipt_id = f"SMR-{sha256_value(identity)[:16].upper()}"
    receipt = {
        "receipt_id": receipt_id,
        "session_id": state["session_id"],
        "old_state_sha256": old_sha,
        "completion_policy": chosen,
        "reason": reason,
        "migrated_at": utc_now(),
        "added_fields": ["completion_policy", "automation_policy", "execution_status", "quality_status"],
    }
    receipt_path = session_dir.resolve() / "evidence" / "state-migrations" / f"{receipt_id}.json"
    atomic_write_json(receipt_path, receipt)
    record = {
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "old_state_sha256": old_sha,
    }
    state.setdefault("state_migrations", []).append(record)
    record_event(state, "SESSION_STATE_MIGRATED", record)
    return {"status": "PASS", **record, "completion_policy": chosen}


def _sync_runtime_database(session_dir: Path, state: dict[str, Any]) -> None:
    database = session_dir / DATABASE_FILE
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS state_snapshot (singleton INTEGER PRIMARY KEY CHECK(singleton=1), state_json TEXT NOT NULL, state_sha256 TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS event_ledger (sequence INTEGER PRIMARY KEY, event_type TEXT NOT NULL, at TEXT NOT NULL, payload_json TEXT NOT NULL)"
        )
        payload = canonical_bytes(state).decode("utf-8")
        connection.execute(
            "INSERT INTO state_snapshot(singleton,state_json,state_sha256,updated_at) VALUES(1,?,?,?) ON CONFLICT(singleton) DO UPDATE SET state_json=excluded.state_json,state_sha256=excluded.state_sha256,updated_at=excluded.updated_at",
            (payload, sha256_value(state), state["updated_at"]),
        )
        for event in state.get("events", []):
            connection.execute(
                "INSERT OR IGNORE INTO event_ledger(sequence,event_type,at,payload_json) VALUES(?,?,?,?)",
                (event["sequence"], event["type"], event["at"], canonical_bytes(event["payload"]).decode("utf-8")),
            )
        connection.commit()


def record_event(state: dict[str, Any], event_type: str, payload: dict[str, Any]) -> None:
    state["events"].append(
        {
            "sequence": len(state["events"]) + 1,
            "type": event_type,
            "at": utc_now(),
            "payload": payload,
        }
    )


def pending_stage_role(state: dict[str, Any]) -> dict[str, Any] | None:
    for item in state.get("stage_roles", []):
        if item.get("status") == "WAITING_FOR_AGENT":
            return item
    ready = ready_stage_roles(state)
    if ready:
        return ready[0]
    if state.get("automation_policy", {}).get("continue_independent_units"):
        roles = state.get("stage_roles", [])
        for item in roles:
            if item["status"] == "WAITING_FOR_AGENT":
                return item
        for index, item in enumerate(roles):
            if item["status"] != "PENDING":
                continue
            if item.get("requires_units_complete") and not all_units_passed(state):
                continue
            earlier = roles[:index]
            unit_id = item.get("unit_id", "__stage__")
            dependencies = earlier if unit_id == "__stage__" else [
                prior for prior in earlier if prior.get("unit_id") in {"__stage__", unit_id}
            ]
            if all(prior["status"] in AUXILIARY_SETTLED_STATUSES for prior in dependencies):
                return item
    for item in state.get("stage_roles", []):
        if (
            item["status"] not in AUXILIARY_SETTLED_STATUSES
            and not (
                item.get("status") == "PENDING"
                and item.get("requires_units_complete")
                and not all_units_passed(state)
            )
        ):
            return item
    return None


def _stage_role_dependencies(state: dict[str, Any], index: int) -> list[dict[str, Any]]:
    roles = state.get("stage_roles", [])
    item = roles[index]
    if item.get("source_phase") == "MAP":
        return []
    if item.get("source_phase") == "REDUCE":
        return [role for role in roles if role.get("source_phase") == "MAP"]
    unit_id = item.get("unit_id", "__stage__")
    earlier = roles[:index]
    if unit_id == "__stage__":
        return earlier
    return [role for role in earlier if role.get("unit_id") in {"__stage__", unit_id}]


def ready_stage_roles(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the dependency-ready knowledge frontier without serializing peer L4s."""
    settled = AUXILIARY_SETTLED_STATUSES
    result: list[dict[str, Any]] = []
    for index, item in enumerate(state.get("stage_roles", [])):
        if item.get("status") != "PENDING":
            continue
        if item.get("requires_units_complete") and not all_units_passed(state):
            continue
        if all(role.get("status") in settled for role in _stage_role_dependencies(state, index)):
            result.append(item)
    return result


def waiting_agent_request_count(state: dict[str, Any]) -> int:
    """Count frozen requests that still occupy the session concurrency window."""
    return sum(
        item.get("status") == "WAITING_FOR_AGENT"
        for item in [*state.get("stage_roles", []), *state.get("units", {}).values()]
    )


def available_agent_slots(state: dict[str, Any]) -> int:
    """Return remaining slots without allowing a direct prepare to bypass the cap."""
    configured = _validate_max_concurrency(
        state.get("max_concurrency", DEFAULT_MAX_CONCURRENCY)
    )
    return max(0, configured - waiting_agent_request_count(state))


def get_unit(state: dict[str, Any], unit_id: str) -> dict[str, Any]:
    try:
        return state["units"][unit_id]
    except KeyError as exc:
        raise RuntimeContractError(f"UNKNOWN_UNIT:{unit_id}") from exc


def all_units_passed(state: dict[str, Any]) -> bool:
    return bool(state["units"]) and all(unit["status"] in PASSING_STATUSES for unit in state["units"].values())


def refresh_stage_status(state: dict[str, Any]) -> str:
    """Reduce all role/unit states into one deterministic stage projection."""
    actors = [*state.get("stage_roles", []), *state.get("units", {}).values()]
    statuses = {item.get("status") for item in actors}
    if "FAILED" in statuses:
        state["status"] = "FAILED"
    elif "TIMED_OUT" in statuses:
        state["status"] = "TIMED_OUT"
    elif statuses & {"BLOCKED", "PROVIDER_REJECTED"}:
        state["status"] = "BLOCKED"
    elif "DIAGNOSIS_REQUIRED" in statuses:
        state["status"] = "DIAGNOSIS_REQUIRED"
    elif all_units_passed(state) and all(
        item.get("status") in AUXILIARY_SETTLED_STATUSES
        for item in state.get("stage_roles", [])
    ):
        state["status"] = "UNITS_COMPLETED"
    else:
        state["status"] = "RUNNING"
    refresh_status_axes(state)
    return state["status"]


def unresolved_findings(unit: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in unit.get("findings", []) if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}]


def _request_targets(
    state: dict[str, Any], statuses: set[str]
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Return request targets in the selected deterministic Runtime states."""
    result: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for target in state.get("stage_roles", []):
        if target.get("status") in statuses and target.get("request_path"):
            result.append(("stage", target, read_json(Path(target["request_path"]))))
    for target in state.get("units", {}).values():
        if target.get("status") in statuses and target.get("request_path"):
            result.append(("unit", target, read_json(Path(target["request_path"]))))
    return result


def _active_request_targets(state: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Return active request targets together with their immutable request records."""
    return _request_targets(state, {"WAITING_FOR_AGENT"})


def bind_active_request(state: dict[str, Any], request_id: str | None = None) -> dict[str, Any] | None:
    """Resolve one active request without guessing between concurrently waiting roles."""
    active = _active_request_targets(state)
    matches = [item for item in active if item[2].get("request_id") == request_id] if request_id else active
    if len(matches) != 1:
        return None
    scope, target, request = matches[0]
    return {
        "scope": scope,
        "target": target,
        "request": request,
        "request_path": str(Path(target["request_path"]).resolve()),
    }


def _provider_failure_ledger(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ledger = state.setdefault("provider_failures", {})
    if not isinstance(ledger, dict):
        raise RuntimeContractError("PROVIDER_FAILURE_LEDGER_INVALID")
    return ledger


def _response_failure_ledger(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ledger = state.setdefault("response_failures", {})
    if not isinstance(ledger, dict):
        raise RuntimeContractError("RESPONSE_FAILURE_LEDGER_INVALID")
    return ledger


def _response_failure_targets(
    state: dict[str, Any], request_id: str | None = None,
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    targets = _request_targets(state, {"WAITING_FOR_AGENT", "BLOCKED"})
    if request_id is None:
        return targets
    return [item for item in targets if item[2].get("request_id") == request_id]


def _provider_failure_targets(
    state: dict[str, Any], request_id: str | None = None,
) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    targets = _request_targets(state, {"PROVIDER_REJECTED"})
    if request_id is None:
        return targets
    return [item for item in targets if item[2].get("request_id") == request_id]


def backfill_provider_failure_ledger(
    session_dir: Path,
    state: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Recover legacy concurrent Provider failures from immutable events."""
    session_dir = session_dir.resolve()
    ledger = _provider_failure_ledger(state)
    for scope, target, request in _provider_failure_targets(state):
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise RuntimeContractError("PROVIDER_FAILURE_TARGET_REQUEST_ID_INVALID")
        existing = ledger.get(request_id)
        if existing is not None:
            if not isinstance(existing, dict) or existing.get("request_id") != request_id:
                raise RuntimeContractError(f"PROVIDER_FAILURE_LEDGER_ENTRY_INVALID:{request_id}")
            continue
        matching_events = [
            event for event in state.get("events", [])
            if event.get("type") == "AGENT_PROVIDER_REQUEST_REJECTED"
            and event.get("payload", {}).get("request_id") == request_id
        ]
        if len(matching_events) != 1:
            raise RuntimeContractError(
                f"PROVIDER_FAILURE_LEGACY_EVENT_NOT_UNIQUE:{request_id}:{len(matching_events)}"
            )
        event = matching_events[0]
        failure = copy.deepcopy(event["payload"])
        if failure.get("failure_class") != "PROVIDER_REQUEST_FAILED":
            raise RuntimeContractError(f"PROVIDER_FAILURE_LEGACY_CLASS_INVALID:{request_id}")
        request_path = Path(str(target.get("request_path", ""))).resolve()
        evidence_path = Path(str(failure.get("evidence_path", ""))).resolve()
        if not request_path.is_file() or not evidence_path.is_file():
            raise RuntimeContractError(f"PROVIDER_FAILURE_LEGACY_EVIDENCE_MISSING:{request_id}")
        if read_json(request_path).get("request_id") != request_id:
            raise RuntimeContractError(f"PROVIDER_FAILURE_LEGACY_REQUEST_MISMATCH:{request_id}")
        receipt_seed = {
            "request_id": request_id,
            "event_sequence": event.get("sequence"),
            "request_sha256": sha256_file(request_path),
            "evidence_sha256": sha256_file(evidence_path),
        }
        receipt_id = f"PFL-{sha256_value(receipt_seed)[:24].upper()}"
        receipt_path = session_dir / "evidence" / "provider-failure-ledger" / f"{receipt_id}.json"
        receipt = {
            "schema_version": 1,
            "receipt_id": receipt_id,
            "status": "PASS",
            "purpose": "LEGACY_PROVIDER_FAILURE_LEDGER_BACKFILL",
            "session_id": state.get("session_id"),
            "request_id": request_id,
            "role_instance_id": request.get("role_instance_id"),
            "role": request.get("role"),
            "scope": scope,
            "unit_id": request.get("unit_id"),
            "event_sequence": event.get("sequence"),
            "event_payload_sha256": sha256_value(event.get("payload")),
            "request_path": str(request_path),
            "request_sha256": receipt_seed["request_sha256"],
            "evidence_path": str(evidence_path),
            "evidence_sha256": receipt_seed["evidence_sha256"],
            "failure": failure,
            "provider_model_calls": 0,
            "controller_model_calls": 0,
            "recovered_at": utc_now(),
        }
        if receipt_path.is_file():
            existing_receipt = read_json(receipt_path)
            comparable = {key: value for key, value in receipt.items() if key != "recovered_at"}
            existing_comparable = {
                key: value for key, value in existing_receipt.items() if key != "recovered_at"
            }
            if existing_comparable != comparable:
                raise RuntimeContractError(f"PROVIDER_FAILURE_LEDGER_RECEIPT_DRIFT:{request_id}")
        else:
            atomic_write_json(receipt_path, receipt)
        ledger[request_id] = {
            **failure,
            "request_path": str(request_path),
            "request_sha256": receipt_seed["request_sha256"],
            "evidence_sha256": receipt_seed["evidence_sha256"],
            "event_sequence": event.get("sequence"),
            "ledger_status": "ACTIVE",
            "legacy_backfill_receipt_id": receipt_id,
            "legacy_backfill_receipt_path": str(receipt_path.resolve()),
            "legacy_backfill_receipt_sha256": sha256_file(receipt_path),
        }
        record_event(state, "LEGACY_PROVIDER_FAILURE_LEDGER_BACKFILLED", {
            "request_id": request_id,
            "unit_id": request.get("unit_id"),
            "role": request.get("role"),
            "receipt_id": receipt_id,
            "receipt_path": str(receipt_path.resolve()),
            "receipt_sha256": sha256_file(receipt_path),
            "controller_model_calls": 0,
        })
    return ledger


def backfill_response_failure_ledger(
    session_dir: Path,
    state: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Recover pre-ledger Runtime Response failures from immutable events."""
    session_dir = session_dir.resolve()
    ledger = _response_failure_ledger(state)
    for scope, target, request in _response_failure_targets(state):
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise RuntimeContractError("RESPONSE_FAILURE_TARGET_REQUEST_ID_INVALID")
        existing = ledger.get(request_id)
        if existing is not None:
            if not isinstance(existing, dict) or existing.get("request_id") != request_id:
                raise RuntimeContractError(f"RESPONSE_FAILURE_LEDGER_ENTRY_INVALID:{request_id}")
            continue
        matching_events = [
            event for event in state.get("events", [])
            if event.get("type") == "AGENT_RESPONSE_REJECTED"
            and event.get("payload", {}).get("request_id") == request_id
            and event.get("payload", {}).get("failure_class")
            == "RUNTIME_RESPONSE_CONTRACT_REJECTED"
        ]
        if not matching_events:
            continue
        if len(matching_events) != 1:
            raise RuntimeContractError(
                f"RESPONSE_FAILURE_LEGACY_EVENT_NOT_UNIQUE:{request_id}:{len(matching_events)}"
            )
        event = matching_events[0]
        failure = copy.deepcopy(event["payload"])
        request_path = Path(str(target.get("request_path", ""))).resolve()
        response_path = Path(str(failure.get("response_path", ""))).resolve()
        if not request_path.is_file() or not response_path.is_file():
            raise RuntimeContractError(f"RESPONSE_FAILURE_LEGACY_EVIDENCE_MISSING:{request_id}")
        if read_json(request_path).get("request_id") != request_id:
            raise RuntimeContractError(f"RESPONSE_FAILURE_LEGACY_REQUEST_MISMATCH:{request_id}")
        response_sha256 = sha256_file(response_path)
        if failure.get("response_sha256") != response_sha256:
            raise RuntimeContractError(f"RESPONSE_FAILURE_LEGACY_RESPONSE_HASH_DRIFT:{request_id}")
        receipt_seed = {
            "request_id": request_id,
            "event_sequence": event.get("sequence"),
            "request_sha256": sha256_file(request_path),
            "response_sha256": response_sha256,
        }
        receipt_id = f"RFL-{sha256_value(receipt_seed)[:24].upper()}"
        receipt_path = session_dir / "evidence" / "response-failure-ledger" / f"{receipt_id}.json"
        receipt = {
            "schema_version": 1,
            "receipt_id": receipt_id,
            "status": "PASS",
            "purpose": "LEGACY_RESPONSE_FAILURE_LEDGER_BACKFILL",
            "session_id": state.get("session_id"),
            "request_id": request_id,
            "role_instance_id": request.get("role_instance_id"),
            "role": request.get("role"),
            "scope": scope,
            "unit_id": request.get("unit_id"),
            "event_sequence": event.get("sequence"),
            "event_payload_sha256": sha256_value(event.get("payload")),
            "request_path": str(request_path),
            "request_sha256": receipt_seed["request_sha256"],
            "response_path": str(response_path),
            "response_sha256": response_sha256,
            "failure": failure,
            "provider_model_calls": 0,
            "controller_model_calls": 0,
            "recovered_at": utc_now(),
        }
        if receipt_path.is_file():
            existing_receipt = read_json(receipt_path)
            comparable = {key: value for key, value in receipt.items() if key != "recovered_at"}
            existing_comparable = {
                key: value for key, value in existing_receipt.items() if key != "recovered_at"
            }
            if existing_comparable != comparable:
                raise RuntimeContractError(
                    f"RESPONSE_FAILURE_LEDGER_RECEIPT_DRIFT:{request_id}"
                )
        else:
            atomic_write_json(receipt_path, receipt)
        ledger[request_id] = {
            **failure,
            "request_path": str(request_path),
            "request_sha256": receipt_seed["request_sha256"],
            "response_path": str(response_path),
            "response_sha256": response_sha256,
            "event_sequence": event.get("sequence"),
            "ledger_status": "ACTIVE",
            "legacy_backfill_receipt_id": receipt_id,
            "legacy_backfill_receipt_path": str(receipt_path.resolve()),
            "legacy_backfill_receipt_sha256": sha256_file(receipt_path),
        }
        record_event(state, "LEGACY_RESPONSE_FAILURE_LEDGER_BACKFILLED", {
            "request_id": request_id,
            "unit_id": request.get("unit_id"),
            "role": request.get("role"),
            "receipt_id": receipt_id,
            "receipt_path": str(receipt_path.resolve()),
            "receipt_sha256": sha256_file(receipt_path),
            "controller_model_calls": 0,
        })
    return ledger


def _provider_failure_for_request(
    state: dict[str, Any], request_id: str,
) -> dict[str, Any] | None:
    entry = _provider_failure_ledger(state).get(request_id)
    if entry is None:
        return None
    if not isinstance(entry, dict) or entry.get("request_id") != request_id:
        raise RuntimeContractError(f"PROVIDER_FAILURE_LEDGER_ENTRY_INVALID:{request_id}")
    if entry.get("ledger_status") != "ACTIVE":
        raise RuntimeContractError(f"PROVIDER_FAILURE_NOT_ACTIVE:{request_id}")
    matches = _provider_failure_targets(state, request_id)
    if len(matches) != 1:
        raise RuntimeContractError(f"PROVIDER_FAILURE_ACTIVE_REQUEST_NOT_FOUND:{request_id}")
    _, target, request = matches[0]
    request_path = Path(str(target.get("request_path", ""))).resolve()
    evidence_path = Path(str(entry.get("evidence_path", ""))).resolve()
    if (
        not request_path.is_file()
        or request_path != Path(str(entry.get("request_path", ""))).resolve()
        or sha256_file(request_path) != entry.get("request_sha256")
        or read_json(request_path).get("request_id") != request_id
    ):
        raise RuntimeContractError(f"PROVIDER_FAILURE_REQUEST_HASH_DRIFT:{request_id}")
    if not evidence_path.is_file() or sha256_file(evidence_path) != entry.get("evidence_sha256"):
        raise RuntimeContractError(f"PROVIDER_FAILURE_EVIDENCE_HASH_DRIFT:{request_id}")
    if request.get("role_instance_id") != entry.get("role_instance_id"):
        raise RuntimeContractError(f"PROVIDER_FAILURE_ROLE_INSTANCE_MISMATCH:{request_id}")
    return entry


def _response_failure_for_request(
    state: dict[str, Any], request_id: str,
) -> dict[str, Any] | None:
    entry = _response_failure_ledger(state).get(request_id)
    if entry is None:
        return None
    if not isinstance(entry, dict) or entry.get("request_id") != request_id:
        raise RuntimeContractError(f"RESPONSE_FAILURE_LEDGER_ENTRY_INVALID:{request_id}")
    if entry.get("ledger_status") != "ACTIVE":
        raise RuntimeContractError(f"RESPONSE_FAILURE_NOT_ACTIVE:{request_id}")
    matches = _response_failure_targets(state, request_id)
    if len(matches) != 1:
        raise RuntimeContractError(f"RESPONSE_FAILURE_ACTIVE_REQUEST_NOT_FOUND:{request_id}")
    _, target, request = matches[0]
    request_path = Path(str(target.get("request_path", ""))).resolve()
    response_path = Path(str(entry.get("response_path", ""))).resolve()
    if (
        not request_path.is_file()
        or request_path != Path(str(entry.get("request_path", ""))).resolve()
        or sha256_file(request_path) != entry.get("request_sha256")
        or read_json(request_path).get("request_id") != request_id
    ):
        raise RuntimeContractError(f"RESPONSE_FAILURE_REQUEST_HASH_DRIFT:{request_id}")
    if not response_path.is_file() or sha256_file(response_path) != entry.get("response_sha256"):
        raise RuntimeContractError(f"RESPONSE_FAILURE_RESPONSE_HASH_DRIFT:{request_id}")
    if request.get("role_instance_id") != entry.get("role_instance_id"):
        raise RuntimeContractError(f"RESPONSE_FAILURE_ROLE_INSTANCE_MISMATCH:{request_id}")
    return entry


def _latest_active_provider_failure(state: dict[str, Any]) -> dict[str, Any] | None:
    active = [
        item for item in _provider_failure_ledger(state).values()
        if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
    ]
    active.sort(key=lambda item: (str(item.get("failed_at", "")), str(item.get("request_id", ""))))
    return copy.deepcopy(active[-1]) if active else None


def refresh_provider_failure_projection(state: dict[str, Any]) -> dict[str, Any]:
    """Derive the Provider-specific summary from its per-request ledger."""
    active = [
        copy.deepcopy(item)
        for item in _provider_failure_ledger(state).values()
        if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
    ]
    active.sort(key=lambda item: (str(item.get("failed_at", "")), str(item.get("request_id", ""))))
    latest = active[-1] if active else None
    projection = {
        "source": "provider_failures",
        "active_count": len(active),
        "active_request_ids": [item["request_id"] for item in active],
        "latest_active_request_id": latest.get("request_id") if latest else None,
    }
    state["provider_failure_projection"] = projection
    return projection


def refresh_failure_projection(state: dict[str, Any]) -> dict[str, Any]:
    """Project both immutable failure ledgers into the legacy last_error view."""
    refresh_provider_failure_projection(state)
    response_active = [
        copy.deepcopy(item)
        for item in _response_failure_ledger(state).values()
        if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
    ]
    response_active.sort(
        key=lambda item: (str(item.get("failed_at", "")), str(item.get("request_id", "")))
    )
    response_projection = {
        "source": "response_failures",
        "active_count": len(response_active),
        "active_request_ids": [item["request_id"] for item in response_active],
        "latest_active_request_id": (
            response_active[-1].get("request_id") if response_active else None
        ),
    }
    state["response_failure_projection"] = response_projection
    provider_active = [
        copy.deepcopy(item)
        for item in _provider_failure_ledger(state).values()
        if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
    ]
    active = provider_active + response_active
    active.sort(key=lambda item: (str(item.get("failed_at", "")), str(item.get("request_id", ""))))
    latest = active[-1] if active else None
    projection = {
        "source": "failure_ledgers",
        "active_count": len(active),
        "active_request_ids": [item["request_id"] for item in active],
        "latest_active_request_id": latest.get("request_id") if latest else None,
    }
    state["failure_projection"] = projection
    if latest is not None:
        state["last_error"] = copy.deepcopy(latest)
    else:
        legacy_view = state.get("last_error")
        ledger_request_ids = set(_provider_failure_ledger(state)) | set(
            _response_failure_ledger(state)
        )
        if (
            isinstance(legacy_view, dict)
            and legacy_view.get("failure_class") in {
                "PROVIDER_REQUEST_FAILED",
                "RUNTIME_RESPONSE_CONTRACT_REJECTED",
            }
            and legacy_view.get("request_id") in ledger_request_ids
        ):
            state["last_error"] = None
    return projection


def record_runtime_response_failure(
    state: dict[str, Any], rejection: dict[str, Any]
) -> dict[str, Any]:
    """Persist one Runtime Response rejection under its immutable Request ID."""
    request_id = rejection.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise RuntimeContractError("RESPONSE_FAILURE_REQUEST_ID_REQUIRED")
    matches = _response_failure_targets(state, request_id)
    if len(matches) != 1:
        raise RuntimeContractError(f"RESPONSE_FAILURE_TARGET_NOT_FOUND:{request_id}")
    scope, target, request = matches[0]
    request_path = Path(str(target.get("request_path", ""))).resolve()
    response_path = Path(str(rejection.get("response_path", ""))).resolve()
    if not request_path.is_file() or not response_path.is_file():
        raise RuntimeContractError(f"RESPONSE_FAILURE_EVIDENCE_MISSING:{request_id}")
    if rejection.get("response_sha256") != sha256_file(response_path):
        raise RuntimeContractError(f"RESPONSE_FAILURE_RESPONSE_HASH_MISMATCH:{request_id}")
    ledger = _response_failure_ledger(state)
    if request_id in ledger:
        raise RuntimeContractError(f"RESPONSE_FAILURE_ALREADY_RECORDED:{request_id}")
    failure = {
        **copy.deepcopy(rejection),
        "scope": scope,
        "unit_id": request.get("unit_id"),
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "response_path": str(response_path),
        "response_sha256": sha256_file(response_path),
        "failed_at": rejection.get("failed_at") or utc_now(),
        "ledger_status": "ACTIVE",
    }
    ledger[request_id] = failure
    refresh_failure_projection(state)
    return failure


def record_provider_request_failure(
    state: dict[str, Any],
    request_id: str,
    error: str,
    evidence_path: str,
    provider_error_code: str,
    recoverable: bool,
) -> dict[str, Any]:
    """Persist a pre-response Provider failure without pretending an Agent replied."""
    if not all(value.strip() for value in (request_id, error, evidence_path, provider_error_code)):
        raise RuntimeContractError("PROVIDER_FAILURE_FIELDS_REQUIRED")
    matches = [
        item for item in _active_request_targets(state)
        if item[2].get("request_id") == request_id
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"PROVIDER_FAILURE_ACTIVE_REQUEST_NOT_FOUND:{request_id}")
    scope, target, request = matches[0]
    failure = {
        "error": error,
        "failure_class": "PROVIDER_REQUEST_FAILED",
        "provider_error_code": provider_error_code,
        "evidence_path": str(Path(evidence_path).resolve()),
        "recoverable": recoverable,
        "request_id": request_id,
        "role_instance_id": request.get("role_instance_id"),
        "role": request.get("role"),
        "scope": scope,
        "unit_id": request.get("unit_id"),
        "failed_at": utc_now(),
    }
    request_path = Path(str(target.get("request_path", ""))).resolve()
    evidence = Path(evidence_path).resolve()
    if not request_path.is_file() or not evidence.is_file():
        raise RuntimeContractError(f"PROVIDER_FAILURE_EVIDENCE_MISSING:{request_id}")
    ledger = _provider_failure_ledger(state)
    if request_id in ledger:
        raise RuntimeContractError(f"PROVIDER_FAILURE_ALREADY_RECORDED:{request_id}")
    ledger[request_id] = {
        **failure,
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "evidence_sha256": sha256_file(evidence),
        "ledger_status": "ACTIVE",
    }
    target["status"] = "PROVIDER_REJECTED"
    state["status"] = "BLOCKED"
    refresh_failure_projection(state)
    record_event(state, "AGENT_PROVIDER_REQUEST_REJECTED", failure)
    return failure


def recover_rework_cycle_path_collision(
    session_dir: Path,
    state: dict[str, Any],
    request_id: str,
    incident_path: Path,
    reason: str,
) -> dict[str, Any]:
    """Rebind one interrupted rework Request to a cycle-unique path with an immutable receipt."""
    if not request_id.strip() or not reason.strip():
        raise RuntimeContractError("REWORK_PATH_RECOVERY_REQUEST_AND_REASON_REQUIRED")
    session_dir = session_dir.resolve()
    incident_path = _session_local_file(session_dir, incident_path, "REWORK_PATH_RECOVERY_INCIDENT")
    failure = state.get("last_error")
    if state.get("status") != "BLOCKED" or not isinstance(failure, dict):
        raise RuntimeContractError("REWORK_PATH_RECOVERY_SESSION_NOT_BLOCKED")
    if failure.get("request_id") != request_id or failure.get("provider_error_code") != "HOST_ABORTED_AFTER_RUNTIME_IDENTITY_COLLISION":
        raise RuntimeContractError("REWORK_PATH_RECOVERY_FAILURE_MISMATCH")
    if Path(str(failure.get("evidence_path", ""))).resolve() != incident_path:
        raise RuntimeContractError("REWORK_PATH_RECOVERY_INCIDENT_MISMATCH")

    matches = [
        ("stage", target) for target in state.get("stage_roles", [])
        if target.get("status") == "PROVIDER_REJECTED" and target.get("request_path")
        and read_json(Path(target["request_path"])).get("request_id") == request_id
    ] + [
        ("unit", target) for target in state.get("units", {}).values()
        if target.get("status") == "PROVIDER_REJECTED" and target.get("request_path")
        and read_json(Path(target["request_path"])).get("request_id") == request_id
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"REWORK_PATH_RECOVERY_TARGET_NOT_UNIQUE:{request_id}")
    scope, target = matches[0]
    cycle = target.get("rework_cycle")
    attempt = target.get("attempt")
    if target.get("role") not in {"DOMAIN_EXPERT_REWORK", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        raise RuntimeContractError("REWORK_PATH_RECOVERY_ROLE_INVALID")
    if not isinstance(cycle, int) or cycle < 2 or not isinstance(attempt, int) or attempt < 1:
        raise RuntimeContractError("REWORK_PATH_RECOVERY_CYCLE_INVALID")

    old_request_path = _session_local_file(
        session_dir, Path(target["request_path"]), "REWORK_PATH_RECOVERY_REQUEST"
    )
    request = read_json(old_request_path)
    expected_role_instance = f"-CYCLE-{cycle}-{attempt}"
    if request.get("role_instance_id") != failure.get("role_instance_id") or not str(request.get("role_instance_id", "")).endswith(expected_role_instance):
        raise RuntimeContractError("REWORK_PATH_RECOVERY_ROLE_INSTANCE_MISMATCH")
    new_request_path = session_dir / "requests" / f"{target['unit_id']}-{target['role']}-CYCLE-{cycle}-{attempt}.json"
    if new_request_path.exists():
        raise RuntimeContractError(f"REWORK_PATH_RECOVERY_DESTINATION_EXISTS:{new_request_path}")

    receipt_id = f"RPR-{sha256_value({'request_id': request_id, 'incident_sha256': sha256_file(incident_path)})[:24].upper()}"
    recovery_dir = session_dir / "evidence" / "rework-path-recoveries" / receipt_id
    receipt_path = recovery_dir / "receipt.json"
    if receipt_path.exists():
        raise RuntimeContractError(f"REWORK_PATH_RECOVERY_ALREADY_EXISTS:{receipt_id}")

    old_stem = old_request_path.stem
    observed_paths = [old_request_path, incident_path]
    observed_paths.extend(sorted((session_dir / "evidence").glob(f"{old_stem}.*")))
    old_response_path = session_dir / "responses" / f"{old_stem}.json"
    if old_response_path.is_file():
        observed_paths.append(old_response_path)
    snapshots: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for source in observed_paths:
        source = source.resolve()
        if source in seen or not source.is_file():
            continue
        seen.add(source)
        relative = source.relative_to(session_dir)
        snapshot_path = recovery_dir / "observed" / relative
        atomic_copy_file(source, snapshot_path)
        snapshots.append({
            "original_path": str(source),
            "snapshot_path": str(snapshot_path.resolve()),
            "sha256": sha256_file(source),
            "byte_count": source.stat().st_size,
        })

    atomic_copy_file(old_request_path, new_request_path)
    if sha256_file(new_request_path) != sha256_file(old_request_path):
        raise RuntimeContractError("REWORK_PATH_RECOVERY_COPY_HASH_MISMATCH")
    previous_error = json.loads(json.dumps(failure))
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "status": "PASS_WITH_DEBT",
        "request_id": request_id,
        "role_instance_id": request.get("role_instance_id"),
        "unit_id": target.get("unit_id"),
        "role": target.get("role"),
        "rework_cycle": cycle,
        "attempt": attempt,
        "incident_path": str(incident_path),
        "incident_sha256": sha256_file(incident_path),
        "old_colliding_request_path": str(old_request_path),
        "new_cycle_unique_request_path": str(new_request_path.resolve()),
        "request_sha256": sha256_file(new_request_path),
        "observed_evidence_snapshots": snapshots,
        "unrecoverable_evidence": [
            {
                "cycle": cycle - 1,
                "kind": "REQUEST_AND_HOST_FILES_OVERWRITTEN_BEFORE_RUNTIME_FIX",
                "disposition": "OPEN_DEBT",
                "statement": "The prior cycle bytes absent from the collision paths cannot be reconstructed; accepted Response and state ledger remain authoritative.",
            }
        ],
        "previous_error": previous_error,
        "reason": reason,
        "recovered_at": utc_now(),
    }
    atomic_write_json(receipt_path, receipt)
    binding = {
        "receipt_id": receipt_id,
        "request_id": request_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
    }
    state.setdefault("rework_path_recoveries", []).append(binding)
    target["request_path"] = str(new_request_path.resolve())
    target["status"] = "WAITING_FOR_AGENT"
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "REWORK_CYCLE_PATH_COLLISION_RECOVERED", {
        **binding,
        "scope": scope,
        "unit_id": target.get("unit_id"),
        "role": target.get("role"),
        "rework_cycle": cycle,
        "attempt": attempt,
        "request_path": str(new_request_path.resolve()),
        "request_sha256": sha256_file(new_request_path),
    })
    return {
        "status": "WAITING_FOR_AGENT",
        **binding,
        "request_path": str(new_request_path.resolve()),
        "request_sha256": sha256_file(new_request_path),
    }


def _session_local_file(session_dir: Path, path: Path, code: str) -> Path:
    resolved = path.resolve()
    try:
        resolved.relative_to(session_dir.resolve())
    except ValueError as exc:
        raise RuntimeContractError(f"{code}_OUTSIDE_SESSION") from exc
    if not resolved.is_file():
        raise RuntimeContractError(f"{code}_MISSING")
    return resolved


def record_accepted_telemetry_correction(
    session_dir: Path,
    state: dict[str, Any],
    request_id: str,
    invocation_path: Path,
    host_events_path: Path,
    duration_evidence_path: Path,
    reason: str,
) -> dict[str, Any]:
    """Attach an immutable authoritative telemetry receipt to an accepted response."""
    if not request_id.strip() or not reason.strip():
        raise RuntimeContractError("TELEMETRY_CORRECTION_REQUEST_AND_REASON_REQUIRED")
    session_dir = session_dir.resolve()
    invocation_path = _session_local_file(session_dir, invocation_path, "TELEMETRY_INVOCATION")
    host_events_path = _session_local_file(session_dir, host_events_path, "TELEMETRY_HOST_EVENTS")
    duration_evidence_path = _session_local_file(
        session_dir, duration_evidence_path, "TELEMETRY_DURATION_EVIDENCE"
    )
    if not invocation_path.name.endswith(".invocation.json"):
        raise RuntimeContractError("TELEMETRY_INVOCATION_NAME_INVALID")
    stem = invocation_path.name[: -len(".invocation.json")]
    if host_events_path.name != f"{stem}.host-events.jsonl" or duration_evidence_path.name != f"{stem}.host-duration-ms.txt":
        raise RuntimeContractError("TELEMETRY_EVIDENCE_STEM_MISMATCH")
    invocation = read_json(invocation_path)
    if invocation.get("request_id") != request_id:
        raise RuntimeContractError("TELEMETRY_INVOCATION_REQUEST_MISMATCH")
    request_path = Path(str(invocation.get("request_path", ""))).resolve()
    if not request_path.is_file() or sha256_file(request_path) != invocation.get("request_sha256"):
        raise RuntimeContractError("TELEMETRY_REQUEST_HASH_DRIFT")
    request = read_json(request_path)
    if request.get("request_id") != request_id:
        raise RuntimeContractError("TELEMETRY_REQUEST_ID_MISMATCH")

    accepted_response_path: Path | None = None
    for target in state.get("stage_roles", []):
        if target.get("response_path") and target.get("request_path"):
            candidate_request = read_json(Path(target["request_path"]))
            if candidate_request.get("request_id") == request_id and target.get("status") in PASSING_STATUSES:
                accepted_response_path = Path(target["response_path"]).resolve()
                break
    if accepted_response_path is None:
        for unit in state.get("units", {}).values():
            for history in unit.get("history", []):
                if history.get("request_id") == request_id and history.get("response_path"):
                    accepted_response_path = Path(history["response_path"]).resolve()
                    break
            if accepted_response_path is not None:
                break
    if accepted_response_path is None or not accepted_response_path.is_file():
        raise RuntimeContractError("TELEMETRY_ACCEPTED_RESPONSE_NOT_FOUND")
    response = read_json(accepted_response_path)
    if response.get("request_id") != request_id or not isinstance(response.get("metrics"), dict):
        raise RuntimeContractError("TELEMETRY_ACCEPTED_RESPONSE_METRICS_MISSING")
    original_metrics = response["metrics"]

    parsed_events: list[dict[str, Any]] = []
    for line_number, line in enumerate(host_events_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.lstrip().startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeContractError(f"TELEMETRY_HOST_EVENT_JSON_INVALID:{line_number}") from exc
        if isinstance(item, dict):
            parsed_events.append(item)
    thread_ids = [item.get("thread_id") for item in parsed_events if item.get("type") == "thread.started"]
    completed = [item.get("usage") for item in parsed_events if item.get("type") == "turn.completed"]
    if len(thread_ids) != 1 or not isinstance(thread_ids[0], str) or not thread_ids[0]:
        raise RuntimeContractError("TELEMETRY_HOST_THREAD_ID_NOT_UNIQUE")
    if len(completed) != 1 or not isinstance(completed[0], dict):
        raise RuntimeContractError("TELEMETRY_HOST_USAGE_NOT_UNIQUE")
    usage = completed[0]
    for key in ("input_tokens", "output_tokens"):
        if isinstance(usage.get(key), bool) or not isinstance(usage.get(key), int) or usage[key] < 0:
            raise RuntimeContractError(f"TELEMETRY_HOST_USAGE_INVALID:{key}")
    try:
        duration_ms = int(duration_evidence_path.read_text(encoding="utf-8").strip())
    except ValueError as exc:
        raise RuntimeContractError("TELEMETRY_DURATION_INVALID") from exc
    if duration_ms < 0:
        raise RuntimeContractError("TELEMETRY_DURATION_INVALID")
    corrected_metrics = {
        "provider_request_id": thread_ids[0],
        "provider_calls": 1,
        "tool_calls": 0,
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "duration_ms": duration_ms,
    }
    if corrected_metrics == original_metrics:
        raise RuntimeContractError("TELEMETRY_CORRECTION_NO_CHANGE")
    existing = [item for item in state.get("telemetry_corrections", []) if item.get("request_id") == request_id]
    if existing:
        raise RuntimeContractError(f"TELEMETRY_CORRECTION_ALREADY_EXISTS:{request_id}")
    accepted_event_indexes = [
        index
        for index, event in enumerate(state.get("events", []))
        if event.get("type") in {"STAGE_ROLE_ACCEPTED", "AGENT_RESPONSE_ACCEPTED"}
        and event.get("payload", {}).get("role") == request.get("role")
        and event.get("payload", {}).get("metrics") == original_metrics
    ]
    if len(accepted_event_indexes) != 1:
        raise RuntimeContractError("TELEMETRY_ACCEPTED_EVENT_NOT_UNIQUE")
    receipt_seed = {
        "request_id": request_id,
        "response_sha256": sha256_file(accepted_response_path),
        "host_events_sha256": sha256_file(host_events_path),
        "corrected_metrics": corrected_metrics,
    }
    receipt_id = f"TCR-{sha256_value(receipt_seed)[:24].upper()}"
    receipt_path = session_dir / "evidence" / "telemetry-corrections" / f"{receipt_id}.json"
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "status": "PASS",
        "request_id": request_id,
        "role_instance_id": request.get("role_instance_id"),
        "role": request.get("role"),
        "unit_id": request.get("unit_id"),
        "accepted_event_index": accepted_event_indexes[0],
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "invocation_path": str(invocation_path),
        "invocation_sha256": sha256_file(invocation_path),
        "accepted_response_path": str(accepted_response_path),
        "accepted_response_sha256": sha256_file(accepted_response_path),
        "accepted_response_semantic_sha256": sha256_value(
            {key: value for key, value in response.items() if key != "metrics"}
        ),
        "host_events_path": str(host_events_path),
        "host_events_sha256": sha256_file(host_events_path),
        "duration_evidence_path": str(duration_evidence_path),
        "duration_evidence_sha256": sha256_file(duration_evidence_path),
        "original_metrics": original_metrics,
        "corrected_metrics": corrected_metrics,
        "reason": reason,
        "corrected_at": utc_now(),
    }
    atomic_write_json(receipt_path, receipt)
    binding = {
        "receipt_id": receipt_id,
        "request_id": request_id,
        "accepted_event_index": accepted_event_indexes[0],
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
    }
    state.setdefault("telemetry_corrections", []).append(binding)
    record_event(state, "ACCEPTED_RESPONSE_TELEMETRY_CORRECTED", {
        **binding,
        "corrected_metrics": corrected_metrics,
    })
    return {"status": "PASS", **binding, "corrected_metrics": corrected_metrics}


def resolved_accepted_metrics(state: dict[str, Any]) -> list[dict[str, Any] | None]:
    """Return accepted-event metrics after verifying immutable correction receipts."""
    accepted = [
        (index, event)
        for index, event in enumerate(state.get("events", []))
        if event.get("type") in {"STAGE_ROLE_ACCEPTED", "AGENT_RESPONSE_ACCEPTED"}
    ]
    corrections: dict[int, dict[str, Any]] = {}
    for binding in state.get("telemetry_corrections", []):
        receipt_path = Path(str(binding.get("receipt_path", "")))
        if not receipt_path.is_file() or sha256_file(receipt_path) != binding.get("receipt_sha256"):
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_RECEIPT_HASH_DRIFT:{binding.get('receipt_id')}")
        receipt = read_json(receipt_path)
        if receipt.get("receipt_id") != binding.get("receipt_id") or receipt.get("request_id") != binding.get("request_id"):
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_RECEIPT_ID_MISMATCH:{binding.get('receipt_id')}")
        event_index = binding.get("accepted_event_index")
        if not isinstance(event_index, int) or event_index < 0 or event_index >= len(state.get("events", [])):
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_EVENT_INDEX_INVALID:{binding.get('receipt_id')}")
        event = state["events"][event_index]
        if event.get("type") not in {"STAGE_ROLE_ACCEPTED", "AGENT_RESPONSE_ACCEPTED"}:
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_EVENT_TYPE_INVALID:{binding.get('receipt_id')}")
        if event.get("payload", {}).get("metrics") != receipt.get("original_metrics"):
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_ORIGINAL_METRICS_DRIFT:{binding.get('receipt_id')}")
        for path_key, hash_key, code in (
            ("request_path", "request_sha256", "TELEMETRY_CORRECTION_REQUEST_HASH_DRIFT"),
            ("invocation_path", "invocation_sha256", "TELEMETRY_CORRECTION_INVOCATION_HASH_DRIFT"),
            ("accepted_response_path", "accepted_response_sha256", "TELEMETRY_CORRECTION_RESPONSE_HASH_DRIFT"),
            ("host_events_path", "host_events_sha256", "TELEMETRY_CORRECTION_HOST_EVENTS_HASH_DRIFT"),
            ("duration_evidence_path", "duration_evidence_sha256", "TELEMETRY_CORRECTION_DURATION_HASH_DRIFT"),
        ):
            target = Path(str(receipt.get(path_key, "")))
            if not target.is_file() or sha256_file(target) != receipt.get(hash_key):
                raise RuntimeContractError(f"{code}:{binding.get('receipt_id')}")
        response = read_json(Path(receipt["accepted_response_path"]))
        semantic_sha = sha256_value({key: value for key, value in response.items() if key != "metrics"})
        if semantic_sha != receipt.get("accepted_response_semantic_sha256"):
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_SEMANTIC_DRIFT:{binding.get('receipt_id')}")
        if event_index in corrections:
            raise RuntimeContractError(f"TELEMETRY_CORRECTION_EVENT_DUPLICATE:{event_index}")
        corrections[event_index] = receipt["corrected_metrics"]
    return [corrections.get(index, event.get("payload", {}).get("metrics")) for index, event in accepted]


def rebind_recoverable_request_inputs(
    session_dir: Path,
    state: dict[str, Any],
    request_id: str,
    mapping_path: Path,
    reason: str,
) -> dict[str, Any]:
    """Rebind an oversized rejected request to audited Session-local inputs."""
    if not request_id.strip() or not reason.strip():
        raise RuntimeContractError("INPUT_REBIND_REQUEST_AND_REASON_REQUIRED")
    backfill_provider_failure_ledger(session_dir, state)
    rejection = _provider_failure_for_request(state, request_id) or state.get("last_error")
    if not isinstance(rejection, dict) or rejection.get("recoverable") is not True:
        raise RuntimeContractError("INPUT_REBIND_REQUIRES_RECOVERABLE_REJECTION")
    if rejection.get("request_id") != request_id:
        raise RuntimeContractError("INPUT_REBIND_REJECTION_REQUEST_MISMATCH")
    if rejection.get("provider_error_code") != "input_too_large":
        raise RuntimeContractError("INPUT_REBIND_REQUIRES_INPUT_TOO_LARGE")
    matches = [
        item for item in _request_targets(state, {"PROVIDER_REJECTED"})
        if item[2].get("request_id") == request_id
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"INPUT_REBIND_REJECTED_REQUEST_NOT_FOUND:{request_id}")
    _, target, request = matches[0]
    frozen_fingerprint = request.get("input_fingerprint")
    if not isinstance(frozen_fingerprint, str) or sha256_value(
        {key: value for key, value in request.items() if key != "input_fingerprint"}
    ) != frozen_fingerprint:
        raise RuntimeContractError("INPUT_REBIND_REJECTED_REQUEST_FINGERPRINT_DRIFT")
    if any(item.get("request_id") == request_id for item in state.get("input_rebindings", [])):
        raise RuntimeContractError(f"INPUT_REBIND_ALREADY_APPLIED:{request_id}")

    session_dir = session_dir.resolve()
    mapping_path = mapping_path.resolve()
    try:
        mapping_path.relative_to(session_dir)
    except ValueError as exc:
        raise RuntimeContractError("INPUT_REBIND_MAPPING_OUTSIDE_SESSION") from exc
    mapping = read_json(mapping_path)
    if not isinstance(mapping, dict) or mapping.get("schema_version") != 1:
        raise RuntimeContractError("INPUT_REBIND_MAPPING_SCHEMA_INVALID")
    if mapping.get("purpose") != "AUTHORIZED_SOURCE_ANALYST_REISSUE_COMPACT_INPUT_MAPPING":
        raise RuntimeContractError("INPUT_REBIND_MAPPING_PURPOSE_INVALID")
    records = mapping.get("records")
    current_inputs = state.get("inputs", [])
    request_inputs = request.get("inputs", [])
    if not isinstance(records, list) or mapping.get("registered_input_count") != len(records):
        raise RuntimeContractError("INPUT_REBIND_MAPPING_COUNT_INVALID")
    if len(records) != len(current_inputs) or len(request_inputs) != len(current_inputs):
        raise RuntimeContractError("INPUT_REBIND_INPUT_DENOMINATOR_MISMATCH")

    denominator_path = Path(str(mapping.get("source_denominator_inventory", ""))).resolve()
    try:
        denominator_path.relative_to(session_dir)
    except ValueError as exc:
        raise RuntimeContractError("INPUT_REBIND_DENOMINATOR_OUTSIDE_SESSION") from exc
    denominator = read_json(denominator_path)
    denominator_count = mapping.get("source_denominator_count")
    if (
        isinstance(denominator_count, bool)
        or not isinstance(denominator_count, int)
        or denominator_count < 1
        or denominator.get("file_count") != denominator_count
    ):
        raise RuntimeContractError("INPUT_REBIND_SOURCE_DENOMINATOR_INVALID")

    new_inputs: list[dict[str, Any]] = []
    compact_paths: set[str] = set()
    compact_characters = 0
    receipt_records: list[dict[str, Any]] = []
    for current, frozen, record in zip(current_inputs, request_inputs, records, strict=True):
        if not isinstance(frozen, dict) or not isinstance(record, dict):
            raise RuntimeContractError("INPUT_REBIND_RECORD_INVALID")
        expected_identity = {
            "name": current.get("name"),
            "source_id": current.get("source_id"),
            "original_path": current.get("path"),
            "original_sha256": current.get("sha256"),
        }
        if any(record.get(key) != value for key, value in expected_identity.items()):
            raise RuntimeContractError(f"INPUT_REBIND_ORIGINAL_IDENTITY_MISMATCH:{current.get('name')}")
        if any(frozen.get(key) != current.get(key) for key in ("name", "source_id", "path", "sha256")):
            raise RuntimeContractError(f"INPUT_REBIND_FROZEN_IDENTITY_MISMATCH:{current.get('name')}")
        frozen_content = frozen.get("content")
        if not isinstance(frozen_content, str):
            raise RuntimeContractError(f"INPUT_REBIND_FROZEN_CONTENT_INVALID:{current['name']}")
        original_path = Path(current["path"])
        current_original_sha256 = sha256_file(original_path) if original_path.is_file() else None
        current_original_status = (
            "UNCHANGED"
            if current_original_sha256 == current["sha256"]
            else ("DRIFTED_AFTER_REQUEST" if current_original_sha256 else "MISSING_AFTER_REQUEST")
        )
        compact_path = Path(str(record.get("compact_path", ""))).resolve()
        try:
            compact_path.relative_to(session_dir)
        except ValueError as exc:
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_PATH_OUTSIDE_SESSION:{current['name']}") from exc
        if not compact_path.is_file() or compact_path == original_path.resolve():
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_FILE_INVALID:{current['name']}")
        compact_key = str(compact_path)
        if compact_key in compact_paths:
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_PATH_DUPLICATE:{compact_key}")
        compact_paths.add(compact_key)
        compact_sha256 = record.get("compact_sha256")
        if not isinstance(compact_sha256, str) or sha256_file(compact_path) != compact_sha256:
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_HASH_DRIFT:{current['name']}")
        try:
            compact_text = compact_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_NOT_UTF8:{current['name']}") from exc
        if not compact_text.strip():
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_EMPTY:{current['name']}")
        required_headers = (
            f"SOURCE_ID: {current['source_id']}",
            f"SOURCE_NAME: {current['name']}",
            f"ORIGINAL_PATH: {current['path']}",
            f"ORIGINAL_SHA256: {current['sha256']}",
        )
        if any(header not in compact_text for header in required_headers):
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_RECEIPT_HEADER_MISSING:{current['name']}")
        frozen_lines = frozen_content.splitlines()
        line_receipts = 0
        for compact_line in compact_text.splitlines():
            match = re.match(r"^L([0-9]{6}): (.*)$", compact_line)
            if not match:
                continue
            line_number = int(match.group(1))
            if line_number < 1 or line_number > len(frozen_lines) or frozen_lines[line_number - 1] != match.group(2):
                raise RuntimeContractError(f"INPUT_REBIND_COMPACT_LINE_RECEIPT_INVALID:{current['name']}:{line_number}")
            line_receipts += 1
        if line_receipts < 1:
            raise RuntimeContractError(f"INPUT_REBIND_COMPACT_LINE_RECEIPT_MISSING:{current['name']}")
        compact_characters += len(compact_text)
        new_inputs.append({
            "name": current["name"],
            "source_id": current["source_id"],
            "path": compact_key,
            "sha256": compact_sha256,
        })
        receipt_records.append({
            **expected_identity,
            "compact_path": compact_key,
            "compact_sha256": compact_sha256,
            "compact_characters": len(compact_text),
            "line_receipt_count": line_receipts,
            "frozen_content_sha256": hashlib.sha256(frozen_content.encode("utf-8")).hexdigest(),
            "original_current_status": current_original_status,
            "original_current_sha256": current_original_sha256,
        })
    if mapping.get("total_compact_chars") != compact_characters:
        raise RuntimeContractError("INPUT_REBIND_COMPACT_CHARACTER_COUNT_MISMATCH")

    receipt_seed = {
        "request_id": request_id,
        "mapping_sha256": sha256_file(mapping_path),
        "bound_inputs_sha256": sha256_value(new_inputs),
    }
    receipt_id = f"IRB-{sha256_value(receipt_seed)[:24].upper()}"
    receipt_path = session_dir / "evidence" / "input-rebindings" / f"{receipt_id}.json"
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "status": "PASS",
        "request_id": request_id,
        "role_instance_id": request.get("role_instance_id"),
        "provider_error_code": rejection.get("provider_error_code"),
        "reason": reason,
        "rebound_at": utc_now(),
        "retired_request_path": str(Path(target["request_path"]).resolve()),
        "retired_request_sha256": sha256_file(Path(target["request_path"])),
        "retired_request_input_fingerprint": frozen_fingerprint,
        "mapping_path": str(mapping_path),
        "mapping_sha256": sha256_file(mapping_path),
        "source_denominator_path": str(denominator_path),
        "source_denominator_sha256": sha256_file(denominator_path),
        "source_denominator_count": denominator_count,
        "registered_input_count": len(new_inputs),
        "total_compact_characters": compact_characters,
        "original_inputs_sha256": sha256_value(current_inputs),
        "bound_inputs_sha256": sha256_value(new_inputs),
        "records": receipt_records,
        "automatic_reissue": False,
    }
    atomic_write_json(receipt_path, receipt)
    binding = {
        "receipt_id": receipt_id,
        "request_id": request_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "bound_inputs_sha256": receipt["bound_inputs_sha256"],
        "source_denominator_count": denominator_count,
        "registered_input_count": len(new_inputs),
    }
    state["inputs"] = new_inputs
    state["audit_inputs"] = json.loads(json.dumps(new_inputs))
    state.setdefault("input_rebindings", []).append(binding)
    record_event(state, "RECOVERABLE_REQUEST_INPUTS_REBOUND", binding)
    return {
        "status": "INPUTS_REBOUND",
        **binding,
        "total_compact_characters": compact_characters,
        "next_action": "reissue",
        "controller_model_calls": 0,
    }


def reissue_agent_request(
    state: dict[str, Any],
    request_id: str,
    reason: str,
    session_dir: Path | None = None,
    correction_path: Path | None = None,
    after_skill_fix: bool = False,
) -> dict[str, Any]:
    """Explicitly retire one rejected request so prepare can mint a new role instance.

    This operation never calls a model and never overwrites the rejected request or
    response. Ordinary reissue requires a recoverable rejection; the narrow
    after-skill-fix path also verifies the frozen old contract and fix predicate.
    """
    if not request_id.strip():
        raise RuntimeContractError("REISSUE_REQUEST_ID_REQUIRED")
    if not reason.strip():
        raise RuntimeContractError("REISSUE_REASON_REQUIRED")
    if after_skill_fix and correction_path is not None:
        raise RuntimeContractError("REISSUE_SKILL_FIX_CORRECTION_CONFLICT")
    if session_dir is not None:
        backfill_provider_failure_ledger(session_dir, state)
        backfill_response_failure_ledger(session_dir, state)
    provider_rejection = _provider_failure_for_request(state, request_id)
    response_rejection = _response_failure_for_request(state, request_id)
    if provider_rejection is not None and response_rejection is not None:
        raise RuntimeContractError(f"REISSUE_MULTIPLE_ACTIVE_FAILURES:{request_id}")
    rejection = provider_rejection or response_rejection
    if rejection is None:
        # Compatibility fallback for sessions created before either failure
        # ledger existed. New failures must never be resolved through this view.
        legacy_rejection = state.get("last_error")
        if isinstance(legacy_rejection, dict):
            rejection = legacy_rejection
    accepted_gate_recovery: dict[str, Any] | None = None
    if (
        provider_rejection is None
        and response_rejection is None
        and correction_path is not None
    ):
        if session_dir is None:
            raise RuntimeContractError("REISSUE_CORRECTION_SESSION_REQUIRED")
        matches = [
            item for item in _request_targets(state, {"BLOCKED"})
            if item[2].get("request_id") == request_id
        ]
        if len(matches) == 1:
            scope, target, accepted_request = matches[0]
            if scope != "unit" or accepted_request.get("role") != "AUTHOR":
                if isinstance(rejection, dict):
                    matches = []
                else:
                    raise RuntimeContractError("REISSUE_ACCEPTED_GATE_AUTHOR_REQUIRED")
        if len(matches) == 1:
            scope, target, accepted_request = matches[0]
            history = target.get("history", [])
            if (
                not history
                or history[-1].get("role") != "AUTHOR"
                or history[-1].get("request_id") != request_id
            ):
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_LATEST_AUTHOR_REQUIRED")
            response_path = Path(str(history[-1].get("response_path", ""))).resolve()
            if not response_path.is_file():
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_RESPONSE_MISSING")
            correction = read_json(Path(correction_path).resolve())
            correction_response_path = Path(str(correction.get("base_response_path", ""))).resolve()
            if correction_response_path != response_path:
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_BASE_RESPONSE_NOT_LATEST")
            gate_path = session_dir.resolve() / "evidence" / f"{accepted_request['unit_id']}-gate.json"
            if not gate_path.is_file():
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_EVIDENCE_MISSING")
            gate = read_json(gate_path)
            if gate.get("status") != "FAIL" or gate.get("route") != "HARD_BLOCK":
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_HARD_BLOCK_REQUIRED")
            base_response = read_json(response_path)
            artifact = base_response.get("artifact")
            if not isinstance(artifact, dict) or gate.get("candidate_sha256") != sha256_value(artifact):
                raise RuntimeContractError("REISSUE_ACCEPTED_GATE_CANDIDATE_HASH_MISMATCH")
            accepted_gate_recovery = {
                "scope": scope,
                "target": target,
                "request": accepted_request,
                "request_path": str(Path(target["request_path"]).resolve()),
                "response_path": str(response_path),
                "gate_path": str(gate_path.resolve()),
                "gate_sha256": sha256_file(gate_path),
                "gate": gate,
            }
    prehost_binding_recovery = (
        isinstance(rejection, dict)
        and rejection.get("provider_error_code") == "PRE_HOST_INVOCATION_CONTRACT_INVALID"
        and correction_path is not None
    )
    exact_response_correction_recovery = (
        isinstance(rejection, dict)
        and rejection.get("failure_class") == "RUNTIME_RESPONSE_CONTRACT_REJECTED"
        and rejection.get("blocked") is True
        and correction_path is not None
    )
    skill_fix_recovery = (
        after_skill_fix
        and (
            (
                provider_rejection is not None
                and provider_rejection.get("provider_error_code") in {
                    "OUTPUT_CAPACITY_BLOCK", "FROZEN_MODEL_SCHEMA_CONFLICT",
                    "CODEX_CLI_HOST_FAILED",
                }
                and provider_rejection.get("recoverable") is False
            )
            or (
                response_rejection is not None
                and response_rejection.get("recoverable") is False
                # These are legacy callback bookkeeping failures caused by
                # the pre-1.6.23 Runtime.  They contain no business correction;
                # explicit after-skill-fix reissue is the only permitted path.
                and any(
                    response_rejection.get("error", "").startswith(prefix)
                    for prefix in ("RESPONSE_PATH_COLLISION", "CODEX_CALLBACK_STATUS_INVALID")
                )
            )
        )
    )
    if accepted_gate_recovery is None and (not isinstance(rejection, dict) or (
        rejection.get("recoverable") is not True
        and not prehost_binding_recovery
        and not exact_response_correction_recovery
        and not skill_fix_recovery
    )):
        raise RuntimeContractError("REISSUE_REQUIRES_RECOVERABLE_REJECTION")
    bound_request_id = request_id if accepted_gate_recovery is not None else rejection.get("request_id")
    if bound_request_id is not None and bound_request_id != request_id:
        raise RuntimeContractError(f"REISSUE_REJECTION_REQUEST_MISMATCH:{bound_request_id}")
    if accepted_gate_recovery is not None:
        active = [(
            accepted_gate_recovery["scope"],
            accepted_gate_recovery["target"],
            accepted_gate_recovery["request"],
        )]
    else:
        active_statuses = {"WAITING_FOR_AGENT", "PROVIDER_REJECTED"}
        if exact_response_correction_recovery or skill_fix_recovery:
            active_statuses.add("BLOCKED")
        active = _request_targets(state, active_statuses)
    if bound_request_id is None and len(active) != 1:
        raise RuntimeContractError("REISSUE_LEGACY_REJECTION_AMBIGUOUS")
    matches = [item for item in active if item[2].get("request_id") == request_id]
    if len(matches) != 1:
        raise RuntimeContractError(f"REISSUE_ACTIVE_REQUEST_NOT_FOUND:{request_id}")
    scope, target, request = matches[0]
    skill_fix_receipt = None
    # Legacy callback bookkeeping failures have a Runtime Response evidence
    # file rather than a Provider-failure evidence file.  They are eligible
    # only for an explicit after-skill-fix reissue and must not enter the
    # Provider-specific repair branches below.
    if skill_fix_recovery and provider_rejection is None:
        if session_dir is None:
            raise RuntimeContractError("REISSUE_SKILL_FIX_SESSION_REQUIRED")
        request_path = Path(str(target["request_path"])).resolve()
        evidence_path = Path(str(response_rejection.get("response_path", ""))).resolve()
        if (
            not request_path.is_file() or not evidence_path.is_file()
            or sha256_file(request_path) != response_rejection.get("request_sha256")
            or sha256_file(evidence_path) != response_rejection.get("response_sha256")
        ):
            raise RuntimeContractError("REISSUE_SKILL_FIX_EVIDENCE_DRIFT")
        skill_root = Path(__file__).resolve().parents[1]
        skill_fix_receipt = {
            "schema_version": 1,
            "request_id": request_id,
            "failure_code": "LEGACY_CALLBACK_BOOKKEEPING",
            "old_request_sha256": sha256_file(request_path),
            "failure_evidence_sha256": sha256_file(evidence_path),
            "deployed_skill_sha256": sha256_file(skill_root / "SKILL.md"),
            "legacy_error": response_rejection.get("error"),
            "reason": reason,
        }
        receipt_path = session_dir / "evidence" / f"skill-fix-reissue-{request_id}.json"
        atomic_write_json(receipt_path, skill_fix_receipt)
        skill_fix_receipt = {"path": str(receipt_path.resolve()), "sha256": sha256_file(receipt_path)}
        skill_fix_recovery = False
    if skill_fix_recovery:
        if session_dir is None:
            raise RuntimeContractError("REISSUE_SKILL_FIX_SESSION_REQUIRED")
        request_path = Path(str(target["request_path"])).resolve()
        evidence_path = Path(str(provider_rejection.get("evidence_path", ""))).resolve()
        if (
            not request_path.is_file() or not evidence_path.is_file()
            or sha256_file(request_path) != provider_rejection.get("request_sha256")
            or sha256_file(evidence_path) != provider_rejection.get("evidence_sha256")
        ):
            raise RuntimeContractError("REISSUE_SKILL_FIX_EVIDENCE_DRIFT")
        skill_root = Path(__file__).resolve().parents[1]
        if (
            provider_rejection["provider_error_code"] == "CODEX_CLI_HOST_FAILED"
            and request.get("role") == "STAGE_FINALIZER"
        ):
            journal = read_json(evidence_path)
            raw_path = evidence_path.with_name(evidence_path.stem + ".codex-cli.envelope.json")
            old_projection = request.get("host_schema_projection", {}).get("transport_projection", {})
            if (
                journal.get("request_id") != request_id
                or journal.get("request_path") != str(request_path)
                or journal.get("request_sha256") != sha256_file(request_path)
                or journal.get("status") != "HOST_FAILED"
                or "HOST_ADAPTER_SCHEMA_INVALID:$.artifact.document:minLength"
                   not in str(journal.get("host_stderr_tail", ""))
                or old_projection.get("mode") != "RUNTIME_RESPONSE_V1"
                or not raw_path.is_file()
            ):
                raise RuntimeContractError("REISSUE_SKILL_FIX_FINALIZER_EVIDENCE_INVALID")
            envelope_response = read_json(raw_path).get("response")
            if (
                not isinstance(envelope_response, dict)
                or any(envelope_response.get(key) != request.get(key)
                       for key in ("request_id", "role_instance_id", "role"))
                or not isinstance(envelope_response.get("artifact"), dict)
                or envelope_response["artifact"].get("document") != ""
            ):
                raise RuntimeContractError("REISSUE_SKILL_FIX_FINALIZER_ENVELOPE_INVALID")
            from runtime.host_schema import build_host_response_contract
            profile = load_profile(skill_root, request["stage"])
            sections = profile.get("finalizer_required_sections")
            if sections != request.get("finalizer_required_sections"):
                raise RuntimeContractError("REISSUE_SKILL_FIX_FINALIZER_SECTIONS_DRIFT")
            _, new_projection = build_host_response_contract(
                request["response_schema"], author_sections=list(sections)
            )
            if new_projection["transport_projection"].get("mode") != "STAGE_FINALIZER_CANONICAL_SECTIONS_V1":
                raise RuntimeContractError("REISSUE_SKILL_FIX_FINALIZER_PROJECTION_MISSING")
            repair_evidence = {
                "raw_envelope_path": str(raw_path),
                "raw_envelope_sha256": sha256_file(raw_path),
                "new_transport_mode": "STAGE_FINALIZER_CANONICAL_SECTIONS_V1",
                "finalizer_prompt_sha256": sha256_file(skill_root / "references/prompts/roles/stage-finalizer.md"),
                "adapter_sha256": sha256_file(skill_root / "scripts/agent_host_adapter.py"),
            }
        elif provider_rejection["provider_error_code"] == "CODEX_CLI_HOST_FAILED":
            if request.get("stage") != "master-prd":
                raise RuntimeContractError("REISSUE_SKILL_FIX_DOMAIN_EXPERT_STAGE_REQUIRED")
            if request.get("role") != "DOMAIN_EXPERT":
                raise RuntimeContractError("REISSUE_SKILL_FIX_DOMAIN_EXPERT_REQUIRED")
            journal = read_json(evidence_path)
            raw_path = evidence_path.with_name(evidence_path.stem + ".codex-cli.envelope.json")
            if (
                journal.get("request_id") != request_id
                or journal.get("request_path") != str(request_path)
                or journal.get("request_sha256") != sha256_file(request_path)
                or journal.get("status") != "HOST_FAILED"
                or "CODEX_CLI_PREFLIGHT_FAILED:EXPERT_ATTRIBUTE_CANDIDATE_LINK_REQUIRED:"
                   not in str(journal.get("host_stderr_tail", ""))
                or not raw_path.is_file()
            ):
                raise RuntimeContractError("REISSUE_SKILL_FIX_DOMAIN_EXPERT_PREFLIGHT_EVIDENCE_INVALID")
            envelope_response = read_json(raw_path).get("response")
            if not isinstance(envelope_response, dict) or any(
                envelope_response.get(key) != request.get(key)
                for key in ("request_id", "role_instance_id", "role")
            ):
                raise RuntimeContractError("REISSUE_SKILL_FIX_DOMAIN_EXPERT_ENVELOPE_IDENTITY_MISMATCH")
            from scripts.agent_host_adapter import preflight
            from argparse import Namespace
            check = preflight(Namespace(request=str(request_path), envelope=str(raw_path)))
            if check.get("status") != "PASS":
                raise RuntimeContractError("REISSUE_SKILL_FIX_DOMAIN_EXPERT_PREFLIGHT_STILL_FAILS")
            repair_evidence = {
                "raw_envelope_path": str(raw_path),
                "raw_envelope_sha256": sha256_file(raw_path),
                "preflight_status_after_fix": check["status"],
                "expert_prompt_sha256": sha256_file(skill_root / "references/prompts/roles/domain-expert.md"),
                "adapter_sha256": sha256_file(skill_root / "scripts/agent_host_adapter.py"),
            }
        else:
            if request.get("stage") != "master-prd":
                raise RuntimeContractError("REISSUE_SKILL_FIX_MASTER_AUTHOR_STAGE_REQUIRED")
            if request.get("role") != "AUTHOR":
                raise RuntimeContractError("REISSUE_SKILL_FIX_MASTER_AUTHOR_REQUIRED")
            from runtime.role_runner import (
                _frozen_author_semantic_baseline, _master_author_chunk_plan,
                _object_model_schema,
            )
            from runtime.gate_engine import validate_schema
            profile = load_profile(skill_root, "master-prd")
            frozen = request.get("knowledge_context", {}).get("frozen_author_baseline", {}).get("models", {}).get("object_model")
            if not isinstance(frozen, dict):
                raise RuntimeContractError("REISSUE_SKILL_FIX_FROZEN_MODEL_MISSING")
            if request["knowledge_context"]["frozen_author_baseline"] != _frozen_author_semantic_baseline(request["knowledge_context"]):
                raise RuntimeContractError("REISSUE_SKILL_FIX_FROZEN_BASELINE_DRIFT")
            if provider_rejection["provider_error_code"] == "OUTPUT_CAPACITY_BLOCK":
                if _master_author_chunk_plan(
                    profile, "AUTHOR", request["knowledge_context"], force_enable=True,
                ) is None:
                    raise RuntimeContractError("REISSUE_SKILL_FIX_CHUNK_PLAN_NOT_AVAILABLE")
                unit_id = request.get("unit_id")
                if unit_id in state.get("units", {}):
                    state["units"][unit_id]["force_author_chunking"] = True
            else:
                object_ids = [item.get("object_id") for item in frozen.get("objects", [])]
                legacy_partial = any(
                    attribute.get("expert_candidate", {}).get("definition_status") == "PARTIAL"
                    and attribute.get("expert_candidate", {}).get("approval_status") == "PROJECT_OPEN"
                    for obj in frozen.get("objects", [])
                    for attribute in obj.get("attributes", [])
                    if isinstance(attribute.get("expert_candidate"), dict)
                )
                if not legacy_partial:
                    raise RuntimeContractError("REISSUE_SKILL_FIX_LEGACY_PARTIAL_NOT_FOUND")
                if validate_schema(frozen, _object_model_schema(object_ids), skill_root):
                    raise RuntimeContractError("REISSUE_SKILL_FIX_FROZEN_MODEL_STILL_INVALID")
            repair_evidence = {}
        skill_fix_receipt = {
            "schema_version": 1, "request_id": request_id,
            "failure_code": provider_rejection["provider_error_code"],
            "old_request_sha256": sha256_file(request_path),
            "failure_evidence_sha256": sha256_file(evidence_path),
            "deployed_skill_sha256": sha256_file(skill_root / "SKILL.md"),
            **repair_evidence,
            "reason": reason,
        }
        receipt_path = session_dir / "evidence" / f"skill-fix-reissue-{request_id}.json"
        atomic_write_json(receipt_path, skill_fix_receipt)
        skill_fix_receipt = {"path": str(receipt_path.resolve()), "sha256": sha256_file(receipt_path)}
    correction_context = None
    if correction_path is not None:
        if session_dir is None:
            raise RuntimeContractError("REISSUE_CORRECTION_SESSION_REQUIRED")
        correction_context = build_reissue_correction_context(
            session_dir, state, request_id, reason, correction_path
        )
        if accepted_gate_recovery is not None:
            receipt_path = Path(correction_context["receipt_path"])
            receipt = read_json(receipt_path)
            prior_gate_path = (
                receipt_path.parent / f"{correction_context['receipt_id']}.prior-gate.json"
            )
            atomic_write_json(prior_gate_path, accepted_gate_recovery["gate"])
            accepted_binding = {
                "recovery_source": "ACCEPTED_AUTHOR_GATE_HARD_BLOCK",
                "accepted_request_path": accepted_gate_recovery["request_path"],
                "accepted_request_sha256": sha256_file(Path(accepted_gate_recovery["request_path"])),
                "accepted_response_path": accepted_gate_recovery["response_path"],
                "accepted_response_sha256": sha256_file(Path(accepted_gate_recovery["response_path"])),
                "canonical_gate_path": accepted_gate_recovery["gate_path"],
                "canonical_gate_sha256_before": sha256_file(Path(accepted_gate_recovery["gate_path"])),
                "prior_gate_path": str(prior_gate_path.resolve()),
                "prior_gate_sha256": sha256_file(prior_gate_path),
                "provider_model_calls": 0,
            }
            receipt.update(accepted_binding)
            atomic_write_json(receipt_path, receipt)
            correction_context.update(accepted_binding)
            correction_context["receipt_sha256"] = sha256_file(receipt_path)
    old_request_path = str(Path(target["request_path"]).resolve())
    role = request.get("role")
    if scope == "stage":
        ready_status = "PENDING"
    else:
        ready_statuses = {
            "AUTHOR": "PENDING",
            "REVIEWER": "REVIEW_PENDING",
            "AUTHOR_REWORK": "REWORK_PENDING",
            "REVIEWER_REGRESSION": "REGRESSION_PENDING",
        }
        if role not in ready_statuses:
            raise RuntimeContractError(f"REISSUE_ROLE_UNSUPPORTED:{role}")
        ready_status = ready_statuses[role]
    recovery = {
        **(
            rejection
            if isinstance(rejection, dict)
            else {
                "error": "AUTHOR_LOCAL_GATE_HARD_BLOCK",
                "failure_class": "ACCEPTED_AUTHOR_GATE_HARD_BLOCK",
                "blocked": True,
                "recoverable": False,
                "gate_path": accepted_gate_recovery["gate_path"],
                "gate_sha256": accepted_gate_recovery["gate_sha256"],
            }
        ),
        "request_id": request_id,
        "role_instance_id": request.get("role_instance_id"),
        "role": role,
        "scope": scope,
        "unit_id": request.get("unit_id"),
        "retired_request_path": old_request_path,
        "reissue_reason": reason,
        "reissued_at": utc_now(),
    }
    if skill_fix_receipt:
        recovery["skill_fix_receipt"] = skill_fix_receipt
    if accepted_gate_recovery is not None:
        recovery.update({
            "response_path": accepted_gate_recovery["response_path"],
            "response_sha256": sha256_file(Path(accepted_gate_recovery["response_path"])),
            "correction_receipt_id": correction_context["receipt_id"],
            "correction_receipt_path": correction_context["receipt_path"],
            "correction_receipt_sha256": correction_context["receipt_sha256"],
        })
        state.setdefault("accepted_gate_correction_history", []).append(recovery)
    else:
        state.setdefault("rejection_history", []).append(recovery)
    target["status"] = ready_status
    target["request_path"] = None
    if accepted_gate_recovery is not None:
        target["next_role"] = "AUTHOR"
    if correction_context is not None:
        target["pending_reissue_context"] = correction_context
    if provider_rejection is not None:
        ledger_entry = _provider_failure_ledger(state)[request_id]
        ledger_entry.update({
            "ledger_status": "REISSUED",
            "reissued_at": recovery["reissued_at"],
            "reissue_reason": reason,
            "retired_request_path": old_request_path,
        })
    elif response_rejection is not None:
        ledger_entry = _response_failure_ledger(state)[request_id]
        ledger_entry.update({
            "ledger_status": "REISSUED",
            "reissued_at": recovery["reissued_at"],
            "reissue_reason": reason,
            "retired_request_path": old_request_path,
        })
    elif isinstance(rejection, dict) and rejection.get("request_id") in {None, request_id}:
        # Legacy-only sessions are allowed to retire their compatibility view.
        state["last_error"] = None
    refresh_failure_projection(state)
    refresh_stage_status(state)
    record_event(
        state,
        "AGENT_REQUEST_RETIRED_FOR_REISSUE",
        {
            "scope": scope,
            "unit_id": request.get("unit_id"),
            "role": role,
            "request_id": request_id,
            "role_instance_id": request.get("role_instance_id"),
            "retired_request_path": old_request_path,
            "reason": reason,
            "next_attempt": int(target.get("attempt", 0)) + 1,
            "reissue_correction_receipt_id": (
                correction_context.get("receipt_id") if correction_context else None
            ),
        },
    )
    if accepted_gate_recovery is not None:
        record_event(
            state,
            "ACCEPTED_AUTHOR_GATE_RESPONSE_RETIRED_FOR_EXACT_REISSUE",
            {
                "unit_id": request.get("unit_id"),
                "request_id": request_id,
                "response_sha256": recovery["response_sha256"],
                "gate_sha256": recovery["gate_sha256"],
                "correction_receipt_id": correction_context["receipt_id"],
                "correction_receipt_sha256": correction_context["receipt_sha256"],
                "provider_model_calls": 0,
            },
        )
    return {
        "status": ready_status,
        "scope": scope,
        "unit_id": request.get("unit_id"),
        "role": role,
        "retired_request_id": request_id,
        "retired_role_instance_id": request.get("role_instance_id"),
        "retired_request_path": old_request_path,
        "next_attempt": int(target.get("attempt", 0)) + 1,
        "reissue_correction_receipt_id": (
            correction_context.get("receipt_id") if correction_context else None
        ),
        "controller_model_calls": 0,
        "recovery_source": (
            "ACCEPTED_AUTHOR_GATE_HARD_BLOCK" if accepted_gate_recovery is not None else None
        ),
    }


def _json_pointer_tokens(pointer: str) -> list[str]:
    if not isinstance(pointer, str) or not pointer.startswith("/") or pointer == "/":
        raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_INVALID:{pointer}")
    return [token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")]


def _json_pointer_value(document: Any, pointer: str) -> Any:
    current = document
    for token in _json_pointer_tokens(pointer):
        if isinstance(current, list):
            if not token.isdigit() or int(token) >= len(current):
                raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_NOT_FOUND:{pointer}")
            current = current[int(token)]
        elif isinstance(current, dict) and token in current:
            current = current[token]
        else:
            raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_NOT_FOUND:{pointer}")
    return current


def build_reissue_correction_context(
    session_dir: Path,
    state: dict[str, Any],
    current_request_id: str,
    reason: str,
    correction_path: Path,
) -> dict[str, Any]:
    """Validate and freeze a human-authorized exact-response correction receipt."""
    session_dir = session_dir.resolve()
    correction_path = correction_path.resolve()
    try:
        correction_path.relative_to(session_dir)
    except ValueError as exc:
        raise RuntimeContractError("REISSUE_CORRECTION_OUTSIDE_SESSION") from exc
    correction = read_json(correction_path)
    if not isinstance(correction, dict) or correction.get("schema_version") != 1:
        raise RuntimeContractError("REISSUE_CORRECTION_SCHEMA_INVALID")
    if correction.get("purpose") != "AUTHORIZED_EXACT_RESPONSE_CORRECTION":
        raise RuntimeContractError("REISSUE_CORRECTION_PURPOSE_INVALID")
    if correction.get("current_request_id") != current_request_id:
        raise RuntimeContractError("REISSUE_CORRECTION_CURRENT_REQUEST_MISMATCH")
    if correction.get("preserve_all_other_response_fields") is not True:
        raise RuntimeContractError("REISSUE_CORRECTION_PRESERVATION_REQUIRED")
    base_response_path = Path(str(correction.get("base_response_path", ""))).resolve()
    try:
        base_response_path.relative_to(session_dir)
    except ValueError as exc:
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_OUTSIDE_SESSION") from exc
    if not base_response_path.is_file():
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_MISSING")
    base_response_sha256 = sha256_file(base_response_path)
    if correction.get("base_response_sha256") != base_response_sha256:
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_HASH_MISMATCH")
    base_response = read_json(base_response_path)
    base_request_id = correction.get("base_request_id")
    if base_response.get("request_id") != base_request_id:
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_REQUEST_MISMATCH")
    changes = correction.get("allowed_changes")
    if not isinstance(changes, list) or not changes:
        raise RuntimeContractError("REISSUE_CORRECTION_CHANGES_REQUIRED")
    pointers: list[str] = []
    normalized_changes: list[dict[str, Any]] = []
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"json_pointer", "before", "after"}:
            raise RuntimeContractError("REISSUE_CORRECTION_CHANGE_INVALID")
        pointer = change.get("json_pointer")
        if not isinstance(pointer, str) or not pointer.startswith("/artifact/"):
            raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_SCOPE_INVALID:{pointer}")
        if pointer in pointers:
            raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_DUPLICATE:{pointer}")
        if any(pointer.startswith(existing + "/") or existing.startswith(pointer + "/") for existing in pointers):
            raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_OVERLAP:{pointer}")
        if _json_pointer_value(base_response, pointer) != change.get("before"):
            raise RuntimeContractError(f"REISSUE_CORRECTION_BEFORE_MISMATCH:{pointer}")
        pointers.append(pointer)
        normalized_changes.append(json.loads(json.dumps(change)))
    seed = {
        "current_request_id": current_request_id,
        "base_request_id": base_request_id,
        "base_response_sha256": base_response_sha256,
        "correction_sha256": sha256_file(correction_path),
        "reason": reason,
    }
    receipt_id = f"RCR-{sha256_value(seed)[:24].upper()}"
    receipt_path = session_dir / "evidence" / "reissue-corrections" / f"{receipt_id}.json"
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "status": "PASS",
        "mode": "EXACT_RESPONSE_PATCH_V1",
        "current_request_id": current_request_id,
        "base_request_id": base_request_id,
        "base_response_path": str(base_response_path),
        "base_response_sha256": base_response_sha256,
        "base_response_value_sha256": sha256_value(base_response),
        "correction_path": str(correction_path),
        "correction_sha256": sha256_file(correction_path),
        "allowed_changes": normalized_changes,
        "preserve_all_other_response_fields": True,
        "reason": reason,
        "authorized_at": utc_now(),
    }
    atomic_write_json(receipt_path, receipt)
    return {
        "mode": "EXACT_RESPONSE_PATCH_V1",
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "base_request_id": base_request_id,
        "base_response_sha256": base_response_sha256,
        "base_response_value_sha256": receipt["base_response_value_sha256"],
        "base_response": base_response,
        "allowed_changes": normalized_changes,
        "preserve_all_other_response_fields": True,
        "reason": reason,
    }


def supersede_blocked_stage_role(
    state: dict[str, Any], role: str, unit_id: str, reason: str
) -> dict[str, Any]:
    """Retire one accepted BLOCKED auxiliary result after its contract was corrected."""
    if not all(value.strip() for value in (role, unit_id, reason)):
        raise RuntimeContractError("SUPERSEDE_STAGE_ROLE_FIELDS_REQUIRED")
    matches = [
        item
        for item in state.get("stage_roles", [])
        if item.get("role") == role and item.get("unit_id") == unit_id
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"SUPERSEDE_STAGE_ROLE_NOT_UNIQUE:{role}:{unit_id}")
    target = matches[0]
    if target.get("status") != "BLOCKED":
        raise RuntimeContractError(f"SUPERSEDE_STAGE_ROLE_REQUIRES_BLOCKED:{target.get('status')}")
    request_path = target.get("request_path")
    response_path = target.get("response_path")
    if not isinstance(request_path, str) or not Path(request_path).is_file():
        raise RuntimeContractError("SUPERSEDE_STAGE_ROLE_REQUEST_MISSING")
    if not isinstance(response_path, str) or not Path(response_path).is_file():
        raise RuntimeContractError("SUPERSEDE_STAGE_ROLE_RESPONSE_MISSING")
    request = read_json(Path(request_path))
    record = {
        "role": role,
        "unit_id": unit_id,
        "request_id": request.get("request_id"),
        "role_instance_id": request.get("role_instance_id"),
        "request_path": str(Path(request_path).resolve()),
        "request_sha256": sha256_file(Path(request_path)),
        "response_path": str(Path(response_path).resolve()),
        "response_sha256": sha256_file(Path(response_path)),
        "reason": reason,
        "superseded_at": utc_now(),
    }
    state.setdefault("superseded_stage_role_responses", []).append(record)
    target["status"] = "PENDING"
    target["request_path"] = None
    target["response_path"] = None
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "BLOCKED_STAGE_ROLE_SUPERSEDED", record)
    return {
        "status": "PENDING",
        "role": role,
        "unit_id": unit_id,
        "retired_request_id": request.get("request_id"),
        "retired_role_instance_id": request.get("role_instance_id"),
        "next_attempt": int(target.get("attempt", 0)) + 1,
    }


def accept_debt(state: dict[str, Any], unit_id: str, reason: str) -> dict[str, Any]:
    if state.get("execution_class") == "CODE" and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        raise RuntimeContractError("CODE_EXECUTION_DEBT_OVERRIDE_FORBIDDEN")
    if not reason.strip():
        raise RuntimeContractError("DEBT_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    targets: list[tuple[str, dict[str, Any]]] = []
    if unit.get("status") == "DIAGNOSIS_REQUIRED":
        targets.append(("unit", unit))
    targets.extend(
        ("stage", target)
        for target in state.get("stage_roles", [])
        if target.get("unit_id") == unit_id and target.get("status") == "DIAGNOSIS_REQUIRED"
    )
    if not targets:
        raise RuntimeContractError(f"DEBT_NOT_ALLOWED_FROM_STATUS:{unit['status']}")
    if len(targets) != 1:
        raise RuntimeContractError(f"DEBT_DIAGNOSIS_TARGET_NOT_UNIQUE:{unit_id}:{len(targets)}")
    scope, target = targets[0]
    findings = unresolved_findings(target)
    if not findings:
        raise RuntimeContractError("OPEN_FINDINGS_REQUIRED_FOR_DEBT")
    if scope == "unit":
        target["debt"] = [{**item, "accepted_reason": reason} for item in findings]
        target["status"] = "PASS_WITH_DEBT"
        target["next_role"] = None
        record_event(state, "UNIT_DEBT_ACCEPTED", {
            "unit_id": unit_id,
            "finding_ids": [item["finding_id"] for item in findings],
        })
        refresh_stage_status(state)
        return {"scope": scope, "unit_id": unit_id, "status": "PASS_WITH_DEBT"}

    request_path = Path(str(target.get("request_path", "")))
    response_path = Path(str(target.get("response_path", "")))
    if not request_path.is_file():
        raise RuntimeContractError("STAGE_DEBT_REQUEST_MISSING")
    if not response_path.is_file():
        raise RuntimeContractError("STAGE_DEBT_RESPONSE_MISSING")
    request = read_json(request_path)
    response = read_json(response_path)
    if request.get("request_id") != response.get("request_id"):
        raise RuntimeContractError("STAGE_DEBT_REQUEST_RESPONSE_ID_MISMATCH")
    identity = {
        "stage": state["stage"],
        "unit_id": unit_id,
        "role": target.get("role"),
        "request_id": request.get("request_id"),
        "finding_ids": [item["finding_id"] for item in findings],
        "resolution": "HUMAN_ACCEPTED_DIAGNOSIS",
    }
    debt = {
        "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
        "status": "OPEN",
        "scope": "stage",
        "stage": state["stage"],
        "unit_id": unit_id,
        "role": target.get("role"),
        "decision": "PASS_WITH_DEBT",
        "reviewer_decision": response.get("decision"),
        "resolution": "HUMAN_ACCEPTED_DIAGNOSIS",
        "request_id": request.get("request_id"),
        "role_instance_id": request.get("role_instance_id"),
        "finding_ids": [item["finding_id"] for item in findings],
        "findings": findings,
        "reason": reason,
        "response_path": str(response_path.resolve()),
        "response_sha256": sha256_file(response_path),
    }
    if any(item.get("debt_id") == debt["debt_id"] for item in state.get("stage_debt", [])):
        raise RuntimeContractError(f"STAGE_DEBT_ALREADY_ACCEPTED:{debt['debt_id']}")
    target.setdefault("debt", []).append(debt)
    state.setdefault("stage_debt", []).append(debt)
    target["status"] = "PASS_WITH_DEBT"
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "STAGE_ROLE_DEBT_ACCEPTED", {
        "debt_id": debt["debt_id"],
        "unit_id": unit_id,
        "role": target.get("role"),
        "request_id": request.get("request_id"),
        "response_sha256": debt["response_sha256"],
        "finding_ids": debt["finding_ids"],
    })
    refresh_stage_status(state)
    return {
        "scope": scope,
        "unit_id": unit_id,
        "role": target.get("role"),
        "status": "PASS_WITH_DEBT",
        "debt_id": debt["debt_id"],
    }


DEFERRABLE_LOCAL_GATE_DEBT_CODES = frozenset({
    "EXPERT_CANDIDATE_OPEN",
    "KNOWLEDGE_ASSERTION_OPEN",
    "MASTER_EXPERT_TYPED_FIELD_DRIFT",
    "MASTER_GOAL_DOCUMENT_MISSING",
    "MASTER_OUTCOME_DOCUMENT_MISSING",
    "MASTER_SIGNAL_DOCUMENT_MISSING",
})


def _local_gate_debt_error_codes(
    gate: dict[str, Any], findings: list[dict[str, Any]], gate_path: Path,
) -> list[str]:
    """Prove that an Author hard block contains only deferrable semantic debt."""
    if gate.get("status") != "FAIL" or gate.get("route") != "HARD_BLOCK":
        raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_HARD_BLOCK_REQUIRED")
    errors = gate.get("errors")
    if not isinstance(errors, list) or not errors:
        raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_ERRORS_REQUIRED")
    codes = [item.get("code") for item in errors if isinstance(item, dict)]
    if len(codes) != len(errors) or any(not isinstance(code, str) or not code for code in codes):
        raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_ERROR_CODE_REQUIRED")
    forbidden = sorted(set(codes) - DEFERRABLE_LOCAL_GATE_DEBT_CODES)
    if forbidden:
        raise RuntimeContractError(
            "BLOCKED_DEBT_LOCAL_GATE_ERROR_FORBIDDEN:" + ",".join(forbidden)
        )
    finding_codes: list[str] = []
    expected_locator = f"local-gate:{gate_path.resolve()}"
    for finding in findings:
        message = finding.get("message")
        prefix = "Local Gate reported "
        if not isinstance(message, str) or not message.startswith(prefix) or ":" not in message:
            raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_FINDING_FORMAT_INVALID")
        finding_codes.append(message[len(prefix):].split(":", 1)[0])
        if expected_locator not in finding.get("evidence_locators", []):
            raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_FINDING_EVIDENCE_MISMATCH")
    if sorted(finding_codes) != sorted(codes):
        raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_FINDING_SET_MISMATCH")
    return codes


def accept_blocked_as_debt(
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
    owner: str,
    closure_condition: str,
    must_close_before: str,
) -> dict[str, Any]:
    """Human-authorized, immutable conversion of bounded P1/P2 content debt.

    The accepted provider Response remains unchanged.  The receipt binds the
    exact request, response, candidate and Gate evidence used for the override.
    Reviewer BLOCKED evidence remains supported.  Author/Author-Rework Local
    Gate HARD_BLOCK evidence is accepted only for a closed allowlist of
    deferrable semantic-completeness codes; structural and authority failures
    remain fail-closed.
    """
    if state.get("execution_class") == "CODE" and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        raise RuntimeContractError("CODE_EXECUTION_DEBT_OVERRIDE_FORBIDDEN")
    if not all(value.strip() for value in (reason, owner, closure_condition, must_close_before)):
        raise RuntimeContractError("BLOCKED_DEBT_FIELDS_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"BLOCKED_DEBT_REQUIRES_BLOCKED:{unit.get('status')}")
    findings = unresolved_findings(unit)
    if not findings:
        raise RuntimeContractError("OPEN_FINDINGS_REQUIRED_FOR_BLOCKED_DEBT")
    if any(item.get("severity") == "P0" for item in findings):
        raise RuntimeContractError("P0_BLOCKED_DEBT_FORBIDDEN")
    history = unit.get("history", [])
    if not history:
        raise RuntimeContractError("BLOCKED_DEBT_REVIEW_EVIDENCE_REQUIRED")
    latest = history[-1]
    role = latest.get("role")
    if role in {"REVIEWER", "REVIEWER_REGRESSION"}:
        if latest.get("decision") != "BLOCKED":
            raise RuntimeContractError("BLOCKED_DEBT_REVIEW_DECISION_REQUIRED")
        evidence_mode = "REVIEWER_BLOCK"
        resolution = "HUMAN_ACCEPTED_BOUNDED_BLOCKED_DEBT"
    elif role in {"AUTHOR", "AUTHOR_REWORK"}:
        if latest.get("decision") != "ACCEPTED":
            raise RuntimeContractError("BLOCKED_DEBT_AUTHOR_DECISION_REQUIRED")
        evidence_mode = "LOCAL_GATE_HARD_BLOCK"
        resolution = "HUMAN_ACCEPTED_BOUNDED_LOCAL_GATE_DEBT"
    else:
        raise RuntimeContractError("BLOCKED_DEBT_REVIEW_EVIDENCE_REQUIRED")
    bound: dict[str, Any] = {}
    for name, raw in (
        ("request", latest.get("request_path")),
        ("response", latest.get("response_path")),
        ("candidate", unit.get("artifact_path")),
        ("gate", unit.get("gate_path")),
    ):
        path = Path(str(raw or ""))
        if not path.is_file():
            raise RuntimeContractError(f"BLOCKED_DEBT_{name.upper()}_EVIDENCE_MISSING")
        bound[f"{name}_path"] = str(path.resolve())
        bound[f"{name}_sha256"] = sha256_file(path)
    if sha256_value(read_json(Path(bound["candidate_path"]))) != unit.get("artifact_sha256"):
        raise RuntimeContractError("BLOCKED_DEBT_CANDIDATE_HASH_DRIFT")
    gate = read_json(Path(bound["gate_path"]))
    gate_error_codes: list[str] = []
    if evidence_mode == "LOCAL_GATE_HARD_BLOCK":
        if gate.get("candidate_sha256") != unit.get("artifact_sha256"):
            raise RuntimeContractError("BLOCKED_DEBT_LOCAL_GATE_CANDIDATE_HASH_DRIFT")
        gate_error_codes = _local_gate_debt_error_codes(
            gate, findings, Path(bound["gate_path"]),
        )
    pre_state_sha = sha256_value(state)
    identity = {
        "session_id": state["session_id"], "unit_id": unit_id,
        "response_sha256": bound["response_sha256"], "pre_state_sha256": pre_state_sha,
    }
    receipt_id = f"BDR-{sha256_value(identity)[:16].upper()}"
    receipt = {
        "receipt_id": receipt_id,
        "transition": "BLOCKED_TO_PASS_WITH_DEBT",
        "session_id": state["session_id"],
        "unit_id": unit_id,
        "pre_state_sha256": pre_state_sha,
        "finding_ids": [item["finding_id"] for item in findings],
        "evidence_mode": evidence_mode,
        "gate_error_codes": gate_error_codes,
        "owner": owner,
        "closure_condition": closure_condition,
        "must_close_before": must_close_before,
        "reason": reason,
        "accepted_at": utc_now(),
        **bound,
    }
    receipt_path = session_dir.resolve() / "evidence" / "status-transitions" / f"{receipt_id}.json"
    atomic_write_json(receipt_path, receipt)
    receipt_sha = sha256_file(receipt_path)
    debt = {
        "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
        "status": "OPEN", "scope": "unit", "stage": state["stage"], "unit_id": unit_id,
        "role": latest["role"], "decision": "PASS_WITH_DEBT",
        "agent_decision": latest.get("decision"),
        "reviewer_decision": "BLOCKED" if evidence_mode == "REVIEWER_BLOCK" else None,
        "resolution": resolution, "evidence_mode": evidence_mode,
        "gate_error_codes": gate_error_codes,
        "finding_ids": receipt["finding_ids"], "findings": findings, "reason": reason,
        "owner": owner, "closure_condition": closure_condition,
        "must_close_before": must_close_before,
        "receipt_path": str(receipt_path.resolve()), "receipt_sha256": receipt_sha,
    }
    unit.setdefault("debt", []).append(debt)
    unit["status"] = "PASS_WITH_DEBT"
    unit["next_role"] = None
    record_event(state, "BLOCKED_UNIT_DEBT_ACCEPTED", {
        "unit_id": unit_id, "debt_id": debt["debt_id"], "receipt_id": receipt_id,
        "receipt_sha256": receipt_sha, "finding_ids": receipt["finding_ids"],
    })
    refresh_stage_status(state)
    return {
        "status": "PASS_WITH_DEBT", "unit_id": unit_id, "debt_id": debt["debt_id"],
        "receipt_id": receipt_id, "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": receipt_sha,
    }


def set_max_reworks(state: dict[str, Any], max_reworks: int, reason: str) -> dict[str, Any]:
    """Change the future rework bound without rewriting completed role history."""
    if not reason.strip():
        raise RuntimeContractError("MAX_REWORKS_CHANGE_REASON_REQUIRED")
    _, validated = _validate_role_flow(state["role_flow"], max_reworks)
    previous = state.get("max_reworks")
    if previous == validated:
        raise RuntimeContractError(f"MAX_REWORKS_UNCHANGED:{validated}")
    record = {
        "previous_max_reworks": previous,
        "new_max_reworks": validated,
        "reason": reason,
        "effective_scope": "FUTURE_REWORK_ROUTING_ONLY",
        "historical_cycles_preserved": True,
        "changed_at": utc_now(),
    }
    state["max_reworks"] = validated
    if state.get("execution_class") == "CODE":
        state["code_max_repairs"] = max_reworks
    state.setdefault("max_reworks_changes", []).append(record)
    record_event(state, "MAX_REWORKS_CHANGED", record)
    return {"status": "PASS", **record}


def set_knowledge_max_reworks(
    state: dict[str, Any], knowledge_max_reworks: int, reason: str
) -> dict[str, Any]:
    """Change only future Domain Expert rework routing and preserve accepted evidence."""
    if not reason.strip():
        raise RuntimeContractError("KNOWLEDGE_MAX_REWORKS_CHANGE_REASON_REQUIRED")
    if state.get("knowledge_review_flow", "expert-reviewer") != "expert-reviewer":
        raise RuntimeContractError("KNOWLEDGE_MAX_REWORKS_REQUIRES_EXPERT_REVIEWER")
    validated = _validate_knowledge_max_reworks(knowledge_max_reworks)
    previous = state.get("knowledge_max_reworks", state.get("max_reworks", 0))
    if previous == validated:
        raise RuntimeContractError(f"KNOWLEDGE_MAX_REWORKS_UNCHANGED:{validated}")
    record = {
        "previous_knowledge_max_reworks": previous,
        "new_knowledge_max_reworks": validated,
        "reason": reason,
        "effective_scope": "FUTURE_DOMAIN_EXPERT_REWORK_ROUTING_ONLY",
        "historical_cycles_preserved": True,
        "changed_at": utc_now(),
    }
    state["knowledge_max_reworks"] = validated
    state.setdefault("knowledge_max_reworks_changes", []).append(record)
    record_event(state, "KNOWLEDGE_MAX_REWORKS_CHANGED", record)
    return {"status": "PASS", **record}


def set_max_concurrency(state: dict[str, Any], max_concurrency: int, reason: str) -> dict[str, Any]:
    """Change the future readiness window; active requests are never cancelled."""
    if not reason.strip():
        raise RuntimeContractError("MAX_CONCURRENCY_CHANGE_REASON_REQUIRED")
    validated = _validate_max_concurrency(max_concurrency)
    previous = state.get("max_concurrency", DEFAULT_MAX_CONCURRENCY)
    if previous == validated:
        raise RuntimeContractError(f"MAX_CONCURRENCY_UNCHANGED:{validated}")
    record = {
        "previous_max_concurrency": previous,
        "new_max_concurrency": validated,
        "reason": reason,
        "effective_scope": "FUTURE_REQUEST_PREPARATION_ONLY",
        "active_requests_preserved": True,
        "changed_at": utc_now(),
    }
    state["max_concurrency"] = validated
    state.setdefault("max_concurrency_changes", []).append(record)
    record_event(state, "MAX_CONCURRENCY_CHANGED", record)
    return {"status": "PASS", **record}


def _ordered_l4_union(values: list[list[str]], units: list[str], code: str) -> list[str]:
    combined = {item for group in values for item in group}
    unknown = combined - set(units)
    if unknown:
        raise RuntimeContractError(f"{code}:{','.join(sorted(unknown))}")
    return [unit_id for unit_id in units if unit_id in combined]


def _merge_standard_partition_records(
    standard_id: str, records: list[dict[str, Any]], units: list[str]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    source_ids = {item.get("source_id") for item in records}
    if len(source_ids) != 1:
        raise RuntimeContractError(f"SOURCE_PARTITION_STANDARD_SOURCE_CONFLICT:{standard_id}")
    merged = copy.deepcopy(records[0])
    variants: dict[str, list[Any]] = {}
    for field in ("code", "name", "issuer", "version"):
        values: list[Any] = []
        for record in records:
            value = record.get(field)
            if value not in values:
                values.append(value)
        if len(values) > 1:
            variants[field] = values
    locators: list[str] = []
    for record in records:
        locator = record.get("source_locator")
        if locator not in locators:
            locators.append(locator)
    merged["source_locator"] = " | ".join(locators)
    merged["target_l4_ids"] = _ordered_l4_union(
        [record.get("target_l4_ids", []) for record in records], units,
        f"SOURCE_PARTITION_STANDARD_UNKNOWN_L4:{standard_id}",
    )
    statuses = {record.get("status") for record in records}
    applicability = {record.get("applicability") for record in records}
    if variants or statuses != {"CURRENT"}:
        merged["status"] = "STATUS_UNVERIFIED"
        merged["applicability"] = "OPEN"
    elif len(applicability) == 1:
        merged["status"] = "CURRENT"
        merged["applicability"] = next(iter(applicability))
    else:
        merged["status"] = "CURRENT"
        merged["applicability"] = "OPEN"
    obligations_by_id: dict[str, dict[str, Any]] = {}
    for record in records:
        for obligation in record.get("obligations", []):
            obligation_id = obligation.get("obligation_id")
            previous = obligations_by_id.get(obligation_id)
            if previous is None:
                obligations_by_id[obligation_id] = copy.deepcopy(obligation)
                continue
            for field in ("clause_locator", "requirement"):
                if previous.get(field) != obligation.get(field):
                    raise RuntimeContractError(
                        f"SOURCE_PARTITION_OBLIGATION_CONFLICT:{standard_id}:{obligation_id}:{field}"
                    )
            previous["target_l4_ids"] = _ordered_l4_union(
                [previous.get("target_l4_ids", []), obligation.get("target_l4_ids", [])], units,
                f"SOURCE_PARTITION_OBLIGATION_UNKNOWN_L4:{obligation_id}",
            )
            previous["dimensions"] = list(dict.fromkeys(
                previous.get("dimensions", []) + obligation.get("dimensions", [])
            ))
    merged["obligations"] = list(obligations_by_id.values())
    if len(records) == 1:
        return merged, None
    receipt = {
        "kind": "STANDARD_RECORD_MERGE",
        "standard_id": standard_id,
        "record_count": len(records),
        "metadata_variants": variants,
        "input_statuses": [item.get("status") for item in records],
        "input_applicability": [item.get("applicability") for item in records],
        "result_status": merged["status"],
        "result_applicability": merged["applicability"],
        "target_l4_ids": merged["target_l4_ids"],
        "obligation_ids": list(obligations_by_id),
    }
    return merged, receipt


def _normalized_partition_object_id(stable_l4_id: str, original_id: str, reserved: set[str]) -> str:
    suffix = stable_l4_id[3:] if stable_l4_id.startswith("L4-") else stable_l4_id
    candidate = f"OBJ-{suffix}"
    if candidate not in reserved:
        return candidate
    digest = sha256_value({"stable_l4_id": stable_l4_id, "original_id": original_id})[:8].upper()
    candidate = f"OBJ-{suffix}-{digest}"
    if candidate in reserved:
        raise RuntimeContractError(f"SOURCE_PARTITION_OBJECT_ID_NORMALIZATION_COLLISION:{candidate}")
    return candidate


def _merge_source_partition_artifacts_with_receipt(
    state: dict[str, Any], source_roles: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    response_bindings = [
        {"path": str(Path(item["response_path"]).resolve()), "sha256": sha256_file(Path(item["response_path"]))}
        for item in source_roles
    ]
    artifacts = [copy.deepcopy(read_json(Path(item["response_path"]))["artifact"]) for item in source_roles]
    facts = [entry for artifact in artifacts for entry in artifact.get("facts", [])]
    gaps = [entry for artifact in artifacts for entry in artifact.get("gaps", [])]
    objects = [entry for artifact in artifacts for entry in artifact.get("object_candidates", [])]
    relationships = [
        entry for artifact in artifacts for entry in artifact.get("source_relationships", [])
    ]
    goals = [entry for artifact in artifacts for entry in artifact.get("source_goals", [])]
    semantics = [entry for artifact in artifacts for entry in artifact.get("source_semantics", [])]
    changes: list[dict[str, Any]] = []
    reserved_object_ids = {item.get("object_id") for item in objects}
    seen_object_ids: dict[str, str] = {}
    object_id_changes: dict[tuple[str, str], str] = {}
    for item in objects:
        original_id = item.get("object_id")
        stable_l4_id = item.get("stable_l4_id")
        previous_l4 = seen_object_ids.get(original_id)
        if previous_l4 is None:
            seen_object_ids[original_id] = stable_l4_id
            continue
        if previous_l4 == stable_l4_id:
            raise RuntimeContractError(f"SOURCE_PARTITION_ID_CONFLICT:object_id:{original_id}")
        normalized_id = _normalized_partition_object_id(stable_l4_id, original_id, reserved_object_ids)
        item["object_id"] = normalized_id
        object_id_changes[(stable_l4_id, original_id)] = normalized_id
        reserved_object_ids.add(normalized_id)
        seen_object_ids[normalized_id] = stable_l4_id
        changes.append({
            "kind": "CROSS_L4_OBJECT_ID_NAMESPACE",
            "stable_l4_id": stable_l4_id,
            "before": original_id,
            "after": normalized_id,
        })
    for relationship in relationships:
        stable_l4_id = relationship.get("stable_l4_id")
        for field in ("source_object_id", "target_object_id"):
            original_id = relationship.get(field)
            normalized_id = object_id_changes.get((stable_l4_id, original_id))
            if normalized_id:
                relationship[field] = normalized_id
                changes.append({
                    "kind": "CROSS_L4_RELATIONSHIP_ENDPOINT_NAMESPACE",
                    "stable_l4_id": stable_l4_id,
                    "relationship_id": relationship.get("relationship_id"),
                    "field": field,
                    "before": original_id,
                    "after": normalized_id,
                })
    standard_groups: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        for standard in artifact.get("standard_applicability", []):
            identifier = standard.get("standard_id")
            standard_groups.setdefault(identifier, []).append(standard)
    def ids(items: list[dict[str, Any]], key: str) -> list[str]:
        values = [item.get(key) for item in items]
        if len(values) != len(set(values)):
            raise RuntimeContractError(f"SOURCE_PARTITION_ID_CONFLICT:{key}")
        return values
    standard_values: list[dict[str, Any]] = []
    for identifier, records in standard_groups.items():
        standard, receipt = _merge_standard_partition_records(identifier, records, list(state["units"]))
        standard_values.append(standard)
        if receipt:
            changes.append(receipt)
    merged = {
        "facts": facts,
        "gaps": gaps,
        "object_candidates": objects,
        "source_relationships": relationships,
        "source_goals": goals,
        "source_semantics": semantics,
        "standard_applicability": standard_values,
        "semantic_inventory": {
            "l4_ids": list(state["units"]),
            "source_ids": [item["source_id"] for item in state.get("inputs", [])],
            "fact_ids": ids(facts, "fact_id"),
            "gap_ids": ids(gaps, "gap_id"),
            "open_ids": ids(gaps, "open_id"),
            "object_ids": ids(objects, "object_id"),
            "relationship_ids": ids(relationships, "relationship_id"),
            "goal_ids": ids(goals, "goal_id"),
            "semantic_ids": ids(semantics, "semantic_id"),
            "standard_ids": ids(standard_values, "standard_id"),
        },
    }
    from runtime.knowledge_engine import validate_source_inventory
    validate_source_inventory(merged, list(state["units"]), state.get("inputs", []))
    receipt = {
        "schema_version": 1,
        "policy": "SOURCE_PARTITION_DETERMINISTIC_MERGE_V1",
        "partition_count": len(source_roles),
        "partition_responses": response_bindings,
        "changes": changes,
        "merged_inventory_value_sha256": sha256_value(merged),
    }
    receipt["receipt_id"] = f"IPM-{sha256_value(receipt)[:24].upper()}"
    return merged, receipt


def _merge_source_partition_artifacts(
    state: dict[str, Any], source_roles: list[dict[str, Any]]
) -> dict[str, Any]:
    merged, _ = _merge_source_partition_artifacts_with_receipt(state, source_roles)
    return merged


def _materialize_inventory_gap_debts(
    state: dict[str, Any],
    source_artifact: dict[str, Any],
    inventory_sha256: str,
) -> list[dict[str, Any]]:
    """Project every approved Source GAP/OPEN pair into the stage debt ledger."""
    existing_by_id = {
        item.get("debt_id"): item
        for item in state.get("stage_debt", [])
        if isinstance(item, dict) and item.get("debt_id")
    }
    materialized: list[dict[str, Any]] = []
    for gap in source_artifact.get("gaps", []):
        identity = {
            "stage": "master-prd",
            "resolution": "INVENTORY_GAP_APPROVED_OPEN_DEBT",
            "inventory_sha256": inventory_sha256,
            "gap_id": gap["gap_id"],
            "open_id": gap["open_id"],
            "unit_id": gap["stable_l4_id"],
        }
        debt = {
            "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
            "status": "OPEN",
            "scope": "stage",
            "stage": "master-prd",
            "unit_id": gap["stable_l4_id"],
            "role": "SOURCE_ANALYST",
            "decision": "PASS_WITH_DEBT",
            "resolution": "INVENTORY_GAP_APPROVED_OPEN_DEBT",
            "gap_id": gap["gap_id"],
            "open_id": gap["open_id"],
            "owner": gap["owner"],
            "closure_condition": gap["closure_condition"],
            "source_ids": list(gap["source_ids"]),
            "inventory_sha256": inventory_sha256,
            "reason": gap["statement"],
        }
        existing = existing_by_id.get(debt["debt_id"])
        if existing is not None:
            if existing != debt:
                raise RuntimeContractError(
                    f"INVENTORY_GAP_DEBT_CONFLICT:{debt['debt_id']}"
                )
        else:
            state.setdefault("stage_debt", []).append(debt)
            existing_by_id[debt["debt_id"]] = debt
            record_event(state, "INVENTORY_GAP_DEBT_REGISTERED", {
                "debt_id": debt["debt_id"],
                "gap_id": debt["gap_id"],
                "open_id": debt["open_id"],
                "unit_id": debt["unit_id"],
                "inventory_sha256": inventory_sha256,
            })
        materialized.append(debt)
    return materialized


def approve_inventory(state: dict[str, Any], approver: str, comment: str) -> dict[str, Any]:
    if state.get("stage") != "master-prd":
        raise RuntimeContractError("INVENTORY_APPROVAL_ONLY_FOR_MASTER_PRD")
    source_roles = [item for item in state.get("stage_roles", []) if item["role"] == "SOURCE_ANALYST"]
    if not source_roles or any(item["status"] not in PASSING_STATUSES for item in source_roles):
        raise RuntimeContractError("SOURCE_ANALYST_MUST_PASS_BEFORE_INVENTORY_APPROVAL")
    if not approver.strip():
        raise RuntimeContractError("INVENTORY_APPROVER_REQUIRED")
    merge_receipt = None
    if len(source_roles) > 1:
        source_artifact, merge_receipt = _merge_source_partition_artifacts_with_receipt(state, source_roles)
    else:
        source_artifact = read_json(Path(source_roles[0]["response_path"]))["artifact"]
    from runtime.knowledge_engine import freeze_source_baseline

    baseline, standards = freeze_source_baseline(
        source_artifact,
        list(state["units"]),
        state.get("declared_object_map") or None,
        state.get("inputs", []),
    )
    # Validate any declared hierarchy before freezing the inventory and starting AI work.
    if any(
        fact.get("category") in {"SCOPE_HIERARCHY", "层级与范围", "层级确认"}
        or (fact.get("category") == "SCOPE" and "[L3]" in str(fact.get("source_locator", "")))
        for fact in baseline["facts"]
    ):
        from runtime.delivery_engine import _master_hierarchy_facts

        _master_hierarchy_facts(baseline)
    session_dir = Path(state["session_dir"])
    baseline_path = session_dir / "stage-artifacts" / "source-object-baseline.json"
    standards_path = session_dir / "stage-artifacts" / "standard-applicability.json"
    existing_approval = state.get("inventory_approval")
    if existing_approval:
        expected_identity = {
            "decision": "PASS",
            "approver": approver,
            "comment": comment,
            "inventory_sha256": baseline["source_inventory_sha256"],
            "object_set_sha256": baseline["object_set_sha256"],
        }
        if any(existing_approval.get(key) != value for key, value in expected_identity.items()):
            raise RuntimeContractError("SEMANTIC_INVENTORY_ALREADY_APPROVED")
        baseline_record = state.get("source_object_baseline") or {}
        standards_record = state.get("standard_applicability") or {}
        if (
            baseline_record.get("path") != str(baseline_path.resolve())
            or standards_record.get("path") != str(standards_path.resolve())
            or not baseline_path.is_file()
            or not standards_path.is_file()
            or baseline_record.get("sha256") != sha256_file(baseline_path)
            or standards_record.get("sha256") != sha256_file(standards_path)
            or read_json(baseline_path) != baseline
            or read_json(standards_path) != standards
        ):
            raise RuntimeContractError("APPROVED_INVENTORY_BASELINE_DRIFT")
        _materialize_inventory_gap_debts(
            state, source_artifact, existing_approval["inventory_sha256"]
        )
        return existing_approval
    atomic_write_json(baseline_path, baseline)
    atomic_write_json(standards_path, standards)
    state["source_object_baseline"] = {
        "path": str(baseline_path.resolve()),
        "sha256": sha256_file(baseline_path),
    }
    state["standard_applicability"] = {
        "path": str(standards_path.resolve()),
        "sha256": sha256_file(standards_path),
    }
    approval = {
        "decision": "PASS",
        "approver": approver,
        "comment": comment,
        "inventory_sha256": baseline["source_inventory_sha256"],
        "object_set_sha256": baseline["object_set_sha256"],
        "at": utc_now(),
    }
    state["inventory_approval"] = approval
    _materialize_inventory_gap_debts(
        state, source_artifact, approval["inventory_sha256"]
    )
    if len(source_roles) > 1:
        merged_path = session_dir / "stage-artifacts" / "source-inventory-merged.json"
        atomic_write_json(merged_path, source_artifact)
        receipt_path = session_dir / "evidence" / "inventory-partition-merges" / f"{merge_receipt['receipt_id']}.json"
        if receipt_path.exists() and read_json(receipt_path) != merge_receipt:
            raise RuntimeContractError(f"SOURCE_PARTITION_MERGE_RECEIPT_CONFLICT:{receipt_path}")
        atomic_write_json(receipt_path, merge_receipt)
        state["source_partition_merge"] = {
            "path": str(merged_path.resolve()), "sha256": sha256_file(merged_path),
            "partition_count": len(source_roles),
            "partition_response_sha256": [sha256_file(Path(item["response_path"])) for item in source_roles],
            "receipt_id": merge_receipt["receipt_id"],
            "receipt_path": str(receipt_path.resolve()),
            "receipt_sha256": sha256_file(receipt_path),
        }
    profile = load_profile(Path(state["skill_root"]), "master-prd")
    remaining_roles = [
        role for role in configured_pre_roles(
            profile,
            state.get("knowledge_review_flow", profile["default_knowledge_review_flow"]),
        )
        if role != "SOURCE_ANALYST"
    ]
    state["stage_roles"] = (
        source_roles
        + _build_stage_roles(
            remaining_roles, list(state["units"]), baseline["object_map"], "master-prd"
        )
        + _build_stage_roles(
            configured_post_roles(profile),
            list(state["units"]),
            baseline["object_map"],
            "master-prd",
            requires_units_complete=True,
        )
    )
    record_event(state, "SEMANTIC_INVENTORY_APPROVED", approval)
    return approval
