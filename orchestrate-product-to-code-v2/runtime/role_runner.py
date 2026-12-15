from __future__ import annotations

import json
import copy
import re
import uuid
from pathlib import Path
from typing import Any

from runtime import PASSING_STATUSES
from runtime.gate_engine import (
    HARD_ERROR_CODES,
    _markdown_heading_blocks,
    run_artifact_gate,
    validate_schema,
    validate_schema_file,
)
from runtime.host_schema import build_host_response_contract
from runtime.kind_policy import authorable_kinds, compile_edge_matrix, edge_allowed, load_kind_catalog
from runtime.model_input_projection import nested_omission_pointers
from runtime.compilation.content_compiler import compile_prompt, compile_template
from runtime.knowledge_engine import (
    project_inherited_registry_plan,
    project_master_registry_plan,
    settle_registry,
    validate_expert_contract,
    validate_registry_plan,
    validate_source_inventory,
    write_registry,
)
from runtime.rework_engine import _pointer_value, _record_paths, apply_patches, canonicalize_findings, canonicalize_patches
from runtime.semantic_unit_engine import (
    RuntimeContractError,
    available_agent_slots,
    atomic_write_json,
    build_reissue_correction_context,
    get_unit,
    load_profile,
    pending_stage_role,
    ready_stage_roles,
    read_json,
    record_event,
    refresh_stage_status,
    sha256_file,
    sha256_value,
    unresolved_findings,
    verify_upstream_handoffs,
    waiting_agent_request_count,
)


def _verified_json(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    path = Path(record["path"])
    if not path.is_file() or sha256_file(path) != record.get("sha256"):
        raise RuntimeContractError(f"KNOWLEDGE_ARTIFACT_HASH_DRIFT:{path}")
    value = read_json(path)
    for hash_key in ("baseline_sha256", "applicability_sha256", "registry_sha256"):
        if hash_key in value:
            payload = {key: item for key, item in value.items() if key != hash_key}
            if value[hash_key] != sha256_value(payload):
                raise RuntimeContractError(f"KNOWLEDGE_CONTENT_HASH_MISMATCH:{path}:{hash_key}")
    return value


def _gate_trace_external_context(
    state: dict[str, Any],
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Project immutable source-index entries into the Local Gate trace closure."""
    external_ids = set(state.get("external_ids", []))
    external_elements = json.loads(json.dumps(state.get("external_elements", {})))
    baseline = _verified_json(state.get("source_object_baseline"))
    for source in (baseline or {}).get("sources", []):
        source_id = source.get("source_id")
        if not isinstance(source_id, str) or not source_id.startswith("SRC-"):
            raise RuntimeContractError(f"SOURCE_TRACE_ID_INVALID:{source_id}")
        projected = {
            "unit_id": None,
            "kind": "SRC",
            "name": source.get("name"),
            "authority": ["SOURCE"],
            "inherited": True,
        }
        existing = external_elements.get(source_id)
        if existing is not None and existing.get("kind") not in {None, "SRC"}:
            raise RuntimeContractError(f"SOURCE_TRACE_KIND_CONFLICT:{source_id}")
        external_ids.add(source_id)
        external_elements[source_id] = {**projected, **(existing or {}), "kind": "SRC"}
    return external_ids, external_elements


def _mapped_upstream_units(state: dict[str, Any], target_unit_id: str, stage: str | None = None) -> list[str]:
    """Resolve an explicit target→upstream unit mapping, with L4 identity fallback."""
    scope_map = state.get("scope_map")
    if not scope_map:
        if state.get("unit_kind", "L4") != "L4" and state.get("upstream_handoffs"):
            raise RuntimeContractError(f"SCOPE_MAP_REQUIRED_FOR_UNIT_KIND:{state.get('unit_kind')}")
        return [target_unit_id]
    path = Path(scope_map.get("path", ""))
    if not path.is_file() or sha256_file(path) != scope_map.get("sha256"):
        raise RuntimeContractError("SCOPE_MAP_HASH_DRIFT")
    payload = read_json(path)
    if sha256_value(payload) != scope_map.get("value_sha256"):
        raise RuntimeContractError("SCOPE_MAP_VALUE_DRIFT")
    matches = [item for item in scope_map.get("mappings", []) if item.get("target_unit_id") == target_unit_id]
    if len(matches) != 1:
        raise RuntimeContractError(f"SCOPE_MAP_TARGET_NOT_UNIQUE:{target_unit_id}:{len(matches)}")
    units = [
        item["unit_id"] for item in matches[0].get("upstream", [])
        if stage is None or item.get("stage") == stage
    ]
    if stage is not None and not units:
        raise RuntimeContractError(f"SCOPE_MAP_STAGE_MISSING:{target_unit_id}:{stage}")
    return list(dict.fromkeys(units))


def _semantic_handoffs(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return only the profile-declared immediate semantic handoffs.

    Older sessions without the declaration retain their historical behavior.
    """
    records = list(state.get("upstream_handoffs", []))
    if state.get("semantic_handoff_waiver"):
        return records
    required = state.get("required_handoff_stages")
    if not required:
        return records
    selected = [item for stage in required for item in records if item.get("stage") == stage]
    for stage in required:
        count = sum(item.get("stage") == stage for item in selected)
        if count != 1:
            raise RuntimeContractError(f"SEMANTIC_HANDOFF_NOT_UNIQUE:{stage}:{count}")
    return selected


def _knowledge_context(state: dict[str, Any], unit_id: str) -> dict[str, Any]:
    baseline = _verified_json(state.get("source_object_baseline"))
    standards = _verified_json(state.get("standard_applicability"))
    expert_contracts: list[dict[str, Any]] = []
    parent_registries: list[dict[str, Any]] = []
    source_unit_ids: list[str] = [unit_id]
    if state.get("stage") == "master-prd":
        accepted_experts = [
            role
            for role in state.get("stage_roles", [])
            if role["role"] in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}
            and role.get("unit_id") == unit_id
            and role["status"] in PASSING_STATUSES
        ]
        for role in accepted_experts[-1:]:
                response_path = role.get("response_path")
                if not isinstance(response_path, str) or not Path(response_path).is_file():
                    raise RuntimeContractError(f"DOMAIN_EXPERT_RESPONSE_MISSING:{unit_id}")
                response = read_json(Path(response_path))
                if not isinstance(response.get("artifact"), dict):
                    raise RuntimeContractError(f"DOMAIN_EXPERT_RESPONSE_ARTIFACT_MISSING:{unit_id}")
                expert_contracts.append(response["artifact"])
    else:
        seen_experts: set[str] = set()
        seen_registries: set[str] = set()
        for handoff in _semantic_handoffs(state):
            knowledge = handoff.get("knowledge", {})
            mapped_units = _mapped_upstream_units(state, unit_id, handoff.get("stage"))
            source_unit_ids.extend(mapped_units)
            baseline = baseline or _verified_json(knowledge.get("source_object_baseline"))
            standards = standards or _verified_json(knowledge.get("standard_applicability"))
            for record in knowledge.get("expert_contracts", []):
                if record.get("unit_id") in mapped_units:
                    response = _verified_json(record)
                    contract = response.get("artifact", response)
                    fingerprint = sha256_value(contract)
                    if fingerprint not in seen_experts:
                        expert_contracts.append(contract)
                        seen_experts.add(fingerprint)
            for record in knowledge.get("registries", []):
                if record.get("unit_id") in mapped_units:
                    registry = _verified_json(record)
                    fingerprint = registry.get("registry_sha256") or sha256_value(registry)
                    if fingerprint not in seen_registries:
                        parent_registries.append(registry)
                        seen_registries.add(fingerprint)
    expert_sha = sha256_value(expert_contracts) if expert_contracts else None
    parent = parent_registries[-1] if parent_registries else None
    source_unit_ids = list(dict.fromkeys(source_unit_ids if state.get("stage") == "master-prd" else source_unit_ids[1:]))
    source_unit_set = set(source_unit_ids)
    local_objects = [
        item for item in (baseline or {}).get("items", [])
        if item.get("stable_l4_id") in source_unit_set
    ]
    source_relationships = [
        item for item in (baseline or {}).get("source_relationships", [])
        if item.get("stable_l4_id") in source_unit_set
    ]
    local_object_ids = {item["object_id"] for item in local_objects}
    referenced_object_ids = {
        endpoint
        for relationship in source_relationships
        for endpoint in (relationship.get("source_object_id"), relationship.get("target_object_id"))
        if endpoint not in local_object_ids
    }
    global_objects = {
        item["object_id"]: item for item in (baseline or {}).get("items", [])
    }
    if not referenced_object_ids <= global_objects.keys():
        raise RuntimeContractError("SOURCE_RELATIONSHIP_EXTERNAL_OBJECT_UNREGISTERED")
    external_object_refs = [
        {
            "object_id": item["object_id"],
            "stable_l4_id": item["stable_l4_id"],
            "name": item["name"],
        }
        for item in (baseline or {}).get("items", [])
        if item["object_id"] in referenced_object_ids
    ]
    projected_standards: list[dict[str, Any]] = []
    for source_standard in (standards or {}).get("standards", []):
        targets = source_standard.get("target_l4_ids", [])
        if targets and not source_unit_set.intersection(targets):
            continue
        standard = json.loads(json.dumps(source_standard))
        if targets:
            standard["target_l4_ids"] = [item for item in targets if item in source_unit_set]
        obligations = []
        for source_obligation in standard.get("obligations", []):
            obligation_targets = source_obligation.get("target_l4_ids", [])
            if obligation_targets and not source_unit_set.intersection(obligation_targets):
                continue
            obligation = json.loads(json.dumps(source_obligation))
            if obligation_targets:
                obligation["target_l4_ids"] = [item for item in obligation_targets if item in source_unit_set]
            obligations.append(obligation)
        standard["obligations"] = obligations
        projected_standards.append(standard)
    return {
        "unit_id": unit_id,
        "source_unit_ids": source_unit_ids,
        "facts": [item for item in (baseline or {}).get("facts", []) if item.get("stable_l4_id") in source_unit_set],
        "objects": local_objects,
        "external_object_refs": external_object_refs,
        "source_relationships": source_relationships,
        "source_goals": [
            item for item in (baseline or {}).get("source_goals", [])
            if item.get("stable_l4_id") in source_unit_set
        ],
        "source_semantics": [
            item for item in (baseline or {}).get("source_semantics", [])
            if item.get("stable_l4_id") in source_unit_set
        ],
        "standards": projected_standards,
        "expert_contracts": expert_contracts,
        "parent_registry": parent,
        "parent_registry_sha256": parent.get("registry_sha256") if parent else None,
        "source_baseline_sha256": (baseline or {}).get("baseline_sha256"),
        "expert_contract_sha256": expert_sha,
        "standard_applicability_sha256": (standards or {}).get("applicability_sha256"),
    }


def _project_parent_registry_for_role(
    context: dict[str, Any], role: str, profile: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Project prior-stage knowledge settlement to the current role's actual need.

    The complete hash-bound Registry remains in the formal Handoff.  Registrar
    receives prior decisions needed to reason about inheritance; Author receives
    only open debt and still-effective recommendations/projections.  Runtime
    Gate always reloads the complete Registry from the Handoff when settling the
    new Candidate.
    """
    if not profile.get("role_scoped_parent_registry"):
        return context, "FULL"
    parent = context.get("parent_registry")
    if not isinstance(parent, dict):
        return context, "NONE"
    if role not in {"KNOWLEDGE_REGISTRAR", "AUTHOR", "AUTHOR_REWORK"}:
        return context, "FULL"

    projection = {
        "schema_version": 1,
        "stage": parent.get("stage"),
        "unit_id": parent.get("unit_id"),
        "status": parent.get("status"),
        "registry_sha256": parent.get("registry_sha256"),
        "parent_registry_sha256": parent.get("parent_registry_sha256"),
        "open_items": json.loads(json.dumps(parent.get("open_items", []))),
        "knowledge_recommendations": json.loads(json.dumps([
            item for item in parent.get("knowledge_recommendations", [])
            if role == "KNOWLEDGE_REGISTRAR"
            or item.get("disposition") in {"APPLIED", "INHERITED"}
        ])),
        "normative_projections": json.loads(
            json.dumps(parent.get("normative_projections", []))
        ),
    }
    mode = "AUTHOR_OPEN_DEBT_AND_ACTIVE_KNOWLEDGE_V1"
    if role == "KNOWLEDGE_REGISTRAR":
        projection["inherited_assertions"] = [
            {
                key: json.loads(json.dumps(assertion.get(key)))
                for key in (
                    "assertion_id", "lens", "source_ids", "target_kinds", "disposition",
                )
            }
            for assertion in parent.get("assertions", [])
            if isinstance(assertion, dict)
        ]
        mode = "REGISTRAR_INHERITANCE_DECISIONS_V1"
    projected = json.loads(json.dumps(context))
    projected["parent_registry"] = projection
    return projected, mode


def _stage_semantic_index(state: dict[str, Any]) -> dict[str, Any]:
    """Build the one-time Oracle denominator without raw source or role history."""
    baseline = _verified_json(state.get("source_object_baseline"))
    standards = _verified_json(state.get("standard_applicability"))
    if baseline is None or standards is None:
        for handoff in _semantic_handoffs(state):
            knowledge = handoff.get("knowledge", {})
            baseline = baseline or _verified_json(knowledge.get("source_object_baseline"))
            standards = standards or _verified_json(knowledge.get("standard_applicability"))
    expected_units = set(state.get("units", {}))
    return {
        "expected_units": list(state.get("units", {})),
        "facts": [
            item for item in (baseline or {}).get("facts", [])
            if item.get("stable_l4_id") in expected_units
        ],
        "objects": [
            item for item in (baseline or {}).get("items", [])
            if item.get("stable_l4_id") in expected_units
        ],
        "standards": list((standards or {}).get("standards", [])),
        "upstream_elements": [
            {"id": identifier, **item}
            for identifier, item in sorted(state.get("external_elements", {}).items())
            if item.get("unit_id") in expected_units or item.get("unit_id") is None
        ],
        "source_baseline_sha256": (baseline or {}).get("baseline_sha256"),
        "standard_applicability_sha256": (standards or {}).get("applicability_sha256"),
    }


def _stage_finalizer_context(state: dict[str, Any], role: str) -> dict[str, Any]:
    """Project only accepted unit artifacts and debt into a post-stage finalizer."""
    if role == "MASTER_PRD_FINALIZER" and state.get("stage") != "master-prd":
        raise RuntimeContractError("MASTER_PRD_FINALIZER_STAGE_INVALID")
    if role == "STAGE_FINALIZER" and state.get("stage") == "master-prd":
        raise RuntimeContractError("STAGE_FINALIZER_MASTER_PRD_FORBIDDEN")
    artifacts: list[dict[str, Any]] = []
    for unit_id, unit in state.get("units", {}).items():
        if unit.get("status") not in PASSING_STATUSES:
            raise RuntimeContractError(f"STAGE_FINALIZER_UNIT_NOT_PASSING:{unit_id}")
        path = Path(unit.get("artifact_path") or "")
        if not path.is_file():
            raise RuntimeContractError(f"STAGE_FINALIZER_ARTIFACT_MISSING:{unit_id}")
        artifact = read_json(path)
        if sha256_value(artifact) != unit.get("artifact_sha256"):
            raise RuntimeContractError(f"STAGE_FINALIZER_ARTIFACT_HASH_DRIFT:{unit_id}")
        artifacts.append({
            "unit_id": unit_id,
            "artifact_sha256": unit["artifact_sha256"],
            "artifact": artifact,
            "debt": json.loads(json.dumps(unit.get("debt", []))),
        })
    return {
        "projection_mode": (
            "ACCEPTED_MASTER_PRD_L4_ARTIFACTS_V1"
            if role == "MASTER_PRD_FINALIZER"
            else "ACCEPTED_STAGE_UNIT_ARTIFACTS_V1"
        ),
        "stage": state.get("stage"),
        "artifacts": artifacts,
        "stage_debt": json.loads(json.dumps(state.get("stage_debt", []))),
        "external_elements": json.loads(json.dumps(state.get("external_elements", {}))),
    }


def _read_inputs(
    state: dict[str, Any], *, include_content: bool, allowed_names: set[str] | None = None
) -> list[dict[str, Any]]:
    """Return verified inputs while separating audit scope from model scope."""
    result: list[dict[str, Any]] = []
    for item in state.get("audit_inputs", state.get("inputs", [])):
        if allowed_names is not None and item.get("name") not in allowed_names:
            continue
        path = Path(item["path"])
        if sha256_file(path) != item["sha256"]:
            raise RuntimeContractError(f"INPUT_HASH_DRIFT:{item['name']}")
        # Whitelist fields so a legacy/migrated state cannot smuggle a cached
        # `content` field into a non-source model request.
        record = {
            key: item[key] for key in ("name", "source_id", "path", "sha256") if key in item
        }
        record["model_visibility"] = "FULL_CONTENT" if include_content else "AUDIT_ONLY"
        if include_content:
            record["content"] = path.read_text(encoding="utf-8")
        result.append(record)
    return result


def _technical_webui_projection(artifact: dict[str, Any]) -> dict[str, Any]:
    """Keep only the UI identity graph needed to bind technical APIs to ACTs.

    Detailed Requirements is the authoritative Technical Design content input.
    WebUI remains a secondary interaction index; its prose, visual layout and
    duplicated requirement narrative must not be copied into every technical
    request.
    """
    allowed_kinds = {"PAGE", "CONTROL", "BUTTON", "ACT"}
    manifest = artifact.get("semantic_manifest", {})
    elements = [
        json.loads(json.dumps(item))
        for item in manifest.get("elements", [])
        if item.get("kind") in allowed_kinds
    ]
    retained_ids = {item.get("id") for item in elements}
    return {
        "unit_id": artifact.get("unit_id"),
        "projection_mode": "TECHNICAL_INTERACTION_BINDINGS_V1",
        "semantic_manifest": {
            "elements": elements,
            "kind_applicability": [
                json.loads(json.dumps(item))
                for item in manifest.get("kind_applicability", [])
                if item.get("kind") in allowed_kinds
                or retained_ids.intersection(item.get("evidence_ids", []))
            ],
        },
    }


def _verified_registrar_response(
    state: dict[str, Any], role: dict[str, Any]
) -> tuple[dict[str, Any], Path]:
    response_path = Path(str(role.get("response_path", "")))
    if not response_path.is_file():
        raise RuntimeContractError("KNOWLEDGE_REGISTRAR_RESPONSE_MISSING")
    response = read_json(response_path)
    receipt_value = role.get("deterministic_projection_receipt_path")
    if receipt_value:
        receipt_path = Path(str(receipt_value))
        if (
            not receipt_path.is_file()
            or sha256_file(receipt_path)
            != role.get("deterministic_projection_receipt_sha256")
        ):
            raise RuntimeContractError(
                "DETERMINISTIC_REGISTRAR_RECEIPT_HASH_DRIFT"
            )
        receipt = read_json(receipt_path)
        if (
            receipt.get("response_path") != str(response_path.resolve())
            or receipt.get("response_sha256") != sha256_file(response_path)
            or receipt.get("plan_sha256")
            != sha256_value(response.get("artifact"))
        ):
            raise RuntimeContractError(
                "DETERMINISTIC_REGISTRAR_RESPONSE_BINDING_INVALID"
            )
        contract_path = (
            Path(state["skill_root"])
            / "contracts/capabilities/knowledge-stage-projection.json"
        )
        if (
            not contract_path.is_file()
            or receipt.get("projection_contract_sha256")
            != sha256_value(read_json(contract_path))
        ):
            raise RuntimeContractError(
                "DETERMINISTIC_REGISTRAR_POLICY_HASH_DRIFT"
            )
    return response, response_path


def _verified_upstream_unit_artifacts(
    state: dict[str, Any], unit_id: str, role: str | None = None
) -> list[dict[str, Any]]:
    """Load only current-L4 artifacts from hash-bound formal handoffs.

    New handoffs bind unit artifacts directly. Older v2 handoffs are accepted
    only when the legacy assembly record is anchored by the formal primary
    document and delivery trace.
    """
    # The Registrar settles three-lens knowledge. It does not author or review
    # the technical contract, so formal Handoff verification is sufficient and
    # copying upstream product artifacts into its model context has no value.
    if role == "KNOWLEDGE_REGISTRAR":
        return []

    result: list[dict[str, Any]] = []
    for handoff_record in _semantic_handoffs(state):
        handoff_path = Path(handoff_record["path"])
        handoff = read_json(handoff_path)
        mapped_units = _mapped_upstream_units(state, unit_id, handoff_record.get("stage"))
        candidates = [
            item for item in handoff.get("artifacts", [])
            if item.get("role") == "unit_artifact" and item.get("unit_id") in mapped_units
        ]
        compatibility_mode = False
        if not candidates:
            manifest_path = handoff_path.parent / "assembly-manifest.json"
            if manifest_path.is_file():
                manifest = read_json(manifest_path)
                candidates = [item for item in manifest.get("units", []) if item.get("unit_id") in mapped_units]
                compatibility_mode = bool(candidates)
        if not candidates:
            raise RuntimeContractError(
                f"UPSTREAM_UNIT_ARTIFACT_MISSING:{handoff_record.get('stage')}:{unit_id}"
            )
        candidate_units = [item.get("unit_id") for item in candidates]
        if len(candidate_units) != len(set(candidate_units)) or set(candidate_units) != set(mapped_units):
            raise RuntimeContractError(
                f"UPSTREAM_UNIT_ARTIFACT_SET_MISMATCH:{handoff_record.get('stage')}:{unit_id}"
            )
        for candidate in candidates:
            source_unit_id = candidate.get("unit_id")
            artifact_path = Path(candidate.get("path") or candidate.get("artifact_path") or "")
            expected_sha = candidate.get("sha256") or candidate.get("artifact_sha256")
            artifact = read_json(artifact_path) if artifact_path.is_file() else None
            actual_sha = sha256_file(artifact_path) if candidate.get("sha256") else sha256_value(artifact)
            if artifact is None or actual_sha != expected_sha:
                raise RuntimeContractError(f"UPSTREAM_UNIT_ARTIFACT_HASH_DRIFT:{artifact_path}")
            if candidate.get("value_sha256") and sha256_value(artifact) != candidate["value_sha256"]:
                raise RuntimeContractError(f"UPSTREAM_UNIT_ARTIFACT_VALUE_HASH_DRIFT:{artifact_path}")
            if artifact.get("unit_id") != source_unit_id or source_unit_id not in mapped_units:
                raise RuntimeContractError(
                    f"UPSTREAM_UNIT_ARTIFACT_SCOPE_MISMATCH:{artifact.get('unit_id')}:{source_unit_id}"
                )
            semantic_contracts = candidate.get("semantic_contracts", [])
            if handoff.get("semantic_contract_policy") == "HASH_BOUND_UNIT_MODELS_V1":
                if candidate.get("semantic_contract_set_sha256") != sha256_value(semantic_contracts):
                    raise RuntimeContractError(
                        f"UPSTREAM_SEMANTIC_CONTRACT_SET_HASH_DRIFT:{source_unit_id}"
                    )
                names = [item.get("name") for item in semantic_contracts]
                if len(names) != len(set(names)):
                    raise RuntimeContractError(
                        f"UPSTREAM_SEMANTIC_CONTRACT_DUPLICATE:{source_unit_id}"
                    )
                if handoff_record.get("stage") == "master-prd" and set(names) != {
                    "object_model", "goal_model", "business_semantic_model"
                }:
                    raise RuntimeContractError(
                        f"UPSTREAM_MASTER_SEMANTIC_CONTRACT_SET_MISMATCH:{source_unit_id}"
                    )
                for binding in semantic_contracts:
                    name = binding.get("name")
                    if name not in artifact or sha256_value(artifact[name]) != binding.get("value_sha256"):
                        raise RuntimeContractError(
                            f"UPSTREAM_SEMANTIC_CONTRACT_HASH_DRIFT:{source_unit_id}:{name}"
                        )
            if compatibility_mode:
                primary = [item for item in handoff.get("artifacts", []) if item.get("role") == "primary_document"]
                if len(primary) != 1:
                    raise RuntimeContractError(f"UPSTREAM_PRIMARY_DOCUMENT_MISSING:{unit_id}")
                primary_path = Path(primary[0].get("path", ""))
                if not primary_path.is_file() or sha256_file(primary_path) != primary[0].get("sha256"):
                    raise RuntimeContractError(f"UPSTREAM_PRIMARY_DOCUMENT_HASH_DRIFT:{primary_path}")
                document = artifact.get("document")
                if not isinstance(document, str) or document.rstrip() not in primary_path.read_text(encoding="utf-8"):
                    raise RuntimeContractError(f"UPSTREAM_UNIT_ARTIFACT_NOT_IN_FORMAL_DOCUMENT:{source_unit_id}")
                trace_elements = handoff.get("trace", {}).get("elements", {})
                for element in artifact.get("semantic_manifest", {}).get("elements", []):
                    traced = trace_elements.get(element.get("id"))
                    if not isinstance(traced, dict) or traced.get("unit_id") != source_unit_id:
                        raise RuntimeContractError(
                            f"UPSTREAM_UNIT_ARTIFACT_TRACE_MISMATCH:{element.get('id')}"
                        )
            projected_artifact = artifact
            projection_mode = "FULL_CURRENT_L4_ARTIFACT"
            if (
                state.get("stage") == "technical-design"
                and handoff_record.get("stage") == "webui"
            ):
                projected_artifact = _technical_webui_projection(artifact)
                projection_mode = "TECHNICAL_INTERACTION_BINDINGS_V1"
            result.append({
                "stage": handoff_record.get("stage"),
                "target_unit_id": unit_id,
                "unit_id": source_unit_id,
                "artifact_path": str(artifact_path.resolve()),
                "artifact_sha256": sha256_value(projected_artifact),
                "source_artifact_sha256": sha256_value(artifact),
                "file_sha256": sha256_file(artifact_path),
                "binding": "HANDOFF_UNIT_ARTIFACT" if not compatibility_mode else "LEGACY_HANDOFF_VERIFIED_PROJECTION",
                "projection_mode": projection_mode,
                "semantic_contracts": semantic_contracts,
                "semantic_contract_set_sha256": candidate.get("semantic_contract_set_sha256"),
                "artifact": projected_artifact,
            })
        stage_summary = handoff_record.get("stage_summary")
        if (
            isinstance(stage_summary, dict)
            and isinstance(stage_summary.get("response_path"), str)
            and result
            and result[-1].get("stage") == handoff_record.get("stage")
        ):
            summary_path = Path(stage_summary["response_path"])
            if (
                summary_path.is_file()
                and sha256_file(summary_path) == stage_summary.get("response_sha256")
            ):
                summary_resp = read_json(summary_path)
                summary_art = summary_resp.get("artifact", {}) if isinstance(summary_resp, dict) else {}
                summary_doc = str(summary_art.get("document", "")) if isinstance(summary_art, dict) else ""
                if summary_doc.strip():
                    from runtime.model_input_projection import _extract_all_h2_excerpts
                    excerpts = _extract_all_h2_excerpts(summary_doc, max_chars=240)
                    if excerpts:
                        result[-1]["stage_summary_excerpts"] = excerpts
                        result[-1]["stage_summary_sha256"] = stage_summary.get("document_sha256")
    # Preserve the approved Master PRD semantic spine transitively.  Immediate
    # stage artifacts remain the primary stage input; this projection adds only
    # the three structured business contracts, never the old Master Markdown.
    seen_spine_units: set[tuple[str, str]] = set()
    for handoff_record in _semantic_handoffs(state):
        if handoff_record.get("stage") == "master-prd":
            continue
        spine = handoff_record.get("semantic_spine")
        if not isinstance(spine, dict):
            continue
        mapped_units = set(
            _mapped_upstream_units(state, unit_id, handoff_record.get("stage"))
        )
        for spine_unit in spine.get("units", []):
            source_unit_id = spine_unit.get("unit_id")
            if source_unit_id not in mapped_units:
                continue
            artifact_path = Path(spine_unit.get("path", ""))
            artifact = read_json(artifact_path) if artifact_path.is_file() else None
            if (
                artifact is None
                or sha256_file(artifact_path) != spine_unit.get("sha256")
                or sha256_value(artifact) != spine_unit.get("value_sha256")
            ):
                raise RuntimeContractError(
                    f"UPSTREAM_SEMANTIC_SPINE_ARTIFACT_HASH_DRIFT:{source_unit_id}"
                )
            projection = {
                "unit_id": source_unit_id,
                "semantic_manifest": {"elements": [], "kind_applicability": []},
                "object_model": artifact["object_model"],
                "goal_model": artifact["goal_model"],
                "business_semantic_model": artifact["business_semantic_model"],
            }
            projection_sha = sha256_value(projection)
            identity = (source_unit_id, projection_sha)
            if identity in seen_spine_units:
                continue
            seen_spine_units.add(identity)
            result.append({
                "stage": "master-prd-semantic-spine",
                "via_stage": handoff_record.get("stage"),
                "target_unit_id": unit_id,
                "unit_id": source_unit_id,
                "artifact_path": str(artifact_path.resolve()),
                "artifact_sha256": projection_sha,
                "source_artifact_sha256": sha256_value(artifact),
                "file_sha256": sha256_file(artifact_path),
                "binding": "TRANSITIVE_HASH_BOUND_MASTER_SEMANTIC_SPINE",
                "projection_mode": "MASTER_STRUCTURED_SEMANTIC_CONTRACTS_ONLY_V1",
                "semantic_contracts": spine_unit.get("semantic_contracts", []),
                "semantic_contract_set_sha256": spine_unit.get(
                    "semantic_contract_set_sha256"
                ),
                "semantic_requirement_coverage": handoff_record.get(
                    "semantic_requirement_coverage", []
                ),
                "artifact": projection,
            })
    return result


def _stage_artifacts(
    session_dir: Path,
    state: dict[str, Any],
    request_unit_id: str,
    current_role: str,
    current_shard_id: str | None,
) -> list[dict[str, Any]]:
    allowed_roles = {"KNOWLEDGE_REGISTRAR", "ORACLE_STAGE"} if current_role == "AUTHOR" else set()
    latest: dict[str, dict[str, Any]] = {}
    for role in state.get("stage_roles", []):
        role_name = role.get("role")
        if role_name not in allowed_roles:
            continue
        if role.get("unit_id", "__stage__") not in {"__stage__", request_unit_id}:
            continue
        if role.get("status") not in PASSING_STATUSES or not role.get("response_path"):
            continue
        response_path = Path(role["response_path"])
        response = (
            _verified_registrar_response(state, role)[0]
            if role_name == "KNOWLEDGE_REGISTRAR"
            else read_json(response_path)
        )
        if role_name == "ORACLE_STAGE":
            latest[role_name] = {
                "role": role_name,
                "unit_id": "__stage__",
                "projection": {
                    "expectations": response.get("artifact", {}).get("expectations", []),
                },
                "response_sha256": sha256_file(response_path),
                "projection_mode": "AUTHOR_INVARIANTS_ONLY",
            }
        else:
            artifact = response.get("artifact", {})
            latest[role_name] = {
                "role": role_name,
                "unit_id": role.get("unit_id", "__stage__"),
                "shard_id": role.get("shard_id"),
                "projection": {
                    "stage": artifact.get("stage"),
                    "unit_id": artifact.get("unit_id"),
                    "parent_registry_sha256": artifact.get("parent_registry_sha256"),
                    "source_baseline_sha256": artifact.get("source_baseline_sha256"),
                    "expert_contract_sha256": artifact.get("expert_contract_sha256"),
                    "standard_applicability_sha256": artifact.get("standard_applicability_sha256"),
                    "assertions": artifact.get("assertions", []),
                },
                "response_sha256": sha256_file(response_path),
                "projection_mode": "AUTHOR_REGISTRAR_ASSERTIONS_ONLY",
            }
    return [latest[name] for name in ("ORACLE_STAGE", "KNOWLEDGE_REGISTRAR") if name in latest]


DEFAULT_CONTEXT_BUDGET_BYTES = {
    "inputs_full": 8 * 1024 * 1024,
    "inputs_audit": 256 * 1024,
    "knowledge_context": 1024 * 1024,
    "upstream_context": 4 * 1024 * 1024,
    "stage_context": 2 * 1024 * 1024,
    "stage_artifacts": 1024 * 1024,
    "current_artifact": 4 * 1024 * 1024,
    "findings": 1024 * 1024,
    "compiled_instructions": 1024 * 1024,
    "total_context": 12 * 1024 * 1024,
    "structured_output_schema": 2 * 1024 * 1024,
    "semantic_context_with_schema": 14 * 1024 * 1024,
}


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _context_budget_receipt(
    skill_root: Path, profile: dict[str, Any], role: str, prompt: str, template: str, inputs: list[dict[str, Any]],
    knowledge: dict[str, Any], upstream: list[dict[str, Any]], stage_context: dict[str, Any] | None,
    stage_artifacts: list[dict[str, Any]], current_artifact: dict[str, Any] | None,
    findings: list[dict[str, Any]],
) -> tuple[dict[str, int], dict[str, int]]:
    budget = {**DEFAULT_CONTEXT_BUDGET_BYTES, **profile.get("context_budget_bytes", {})}
    model_contexts = {
        "knowledge_context": json.loads(json.dumps(knowledge)),
        "stage_context": json.loads(json.dumps(stage_context)),
    }
    artifact_count = len(stage_context.get("artifacts", [])) if isinstance(stage_context, dict) else 0
    for pointer in nested_omission_pointers(
        skill_root, profile["stage"], role, finalizer_artifact_count=artifact_count
    ):
        parts = pointer.split("/")[1:]
        parent: object = model_contexts
        for part in parts[:-1]:
            if isinstance(parent, dict) and part in parent:
                parent = parent[part]
            elif isinstance(parent, list) and part.isdigit() and int(part) < len(parent):
                parent = parent[int(part)]
            else:
                parent = None
                break
        if isinstance(parent, dict):
            parent.pop(parts[-1], None)
    sizes = {
        "inputs_full" if role == "SOURCE_ANALYST" else "inputs_audit": _json_bytes(inputs),
        "knowledge_context": _json_bytes(model_contexts["knowledge_context"]),
        "upstream_context": _json_bytes(upstream),
        "stage_context": _json_bytes(model_contexts["stage_context"]),
        "stage_artifacts": _json_bytes(stage_artifacts),
        "current_artifact": _json_bytes(current_artifact),
        "findings": _json_bytes(findings),
        "compiled_instructions": len(prompt.encode("utf-8")) + len(template.encode("utf-8")),
    }
    sizes["total_context"] = sum(sizes.values())
    for name, size in sizes.items():
        if size > budget[name]:
            raise RuntimeContractError(f"MODEL_CONTEXT_BUDGET_EXCEEDED:{name}:{size}:{budget[name]}")
    return sizes, budget


def _bind_structured_output_budget(
    sizes: dict[str, int], budget: dict[str, int], host_response_schema: dict[str, Any]
) -> None:
    """Account for the Provider schema, which is model input outside messages."""
    sizes["structured_output_schema"] = _json_bytes(host_response_schema)
    sizes["semantic_context_with_schema"] = (
        sizes["total_context"] + sizes["structured_output_schema"]
    )
    for name in ("structured_output_schema", "semantic_context_with_schema"):
        if sizes[name] > budget[name]:
            raise RuntimeContractError(
                f"MODEL_CONTEXT_BUDGET_EXCEEDED:{name}:{sizes[name]}:{budget[name]}"
            )


def _master_author_chunk_plan(
    profile: dict[str, Any], role: str, knowledge_context: dict[str, Any],
    *,
    force_enable: bool = False,
) -> dict[str, Any] | None:
    """Select bounded output shards only when chunking is explicitly enabled."""
    if profile["stage"] != "master-prd" or role != "AUTHOR":
        return None
    if not force_enable and not profile.get("author_chunking_enabled", False):
        return None
    objects = (
        knowledge_context.get("frozen_author_baseline", {})
        .get("models", {}).get("object_model", {}).get("objects", [])
    )
    attribute_count = sum(len(item.get("attributes", [])) for item in objects)
    threshold = profile.get("author_chunk_attribute_threshold", 8)
    model_bytes_threshold = profile.get("author_chunk_frozen_model_bytes_threshold", 12288)
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
        raise RuntimeContractError("AUTHOR_CHUNK_THRESHOLD_INVALID")
    if isinstance(model_bytes_threshold, bool) or not isinstance(model_bytes_threshold, int) or model_bytes_threshold < 1:
        raise RuntimeContractError("AUTHOR_CHUNK_MODEL_BYTES_THRESHOLD_INVALID")
    model_bytes = _json_bytes(knowledge_context["frozen_author_baseline"]["models"]["object_model"])
    if attribute_count <= threshold and model_bytes <= model_bytes_threshold:
        return None
    sections = list(profile["required_sections"])
    parts = [
        {
            "kind": "structured_models",
            "names": ["goal_model", "business_semantic_model"],
        },
        {
            "kind": "section_bodies",
            "names": sections,
        },
    ]
    return {
        "mode": "MASTER_AUTHOR_BOUNDED_OUTPUT_V1",
        "attribute_count": attribute_count,
        "frozen_object_model_bytes": model_bytes,
        "parts": parts,
    }


def _validate_request_context_contract(request: dict[str, Any]) -> None:
    role = request["role"]
    inputs = request.get("inputs", [])
    if request.get("context_policy", {}).get("semantic_scope") == "CURRENT_L4_ONLY":
        if request.get("expected_units") != [request.get("unit_id")]:
            raise RuntimeContractError("CURRENT_L4_EXPECTED_UNITS_NOT_ISOLATED")
    if role == "SOURCE_ANALYST":
        if not inputs or any(item.get("model_visibility") != "FULL_CONTENT" or not isinstance(item.get("content"), str) for item in inputs):
            raise RuntimeContractError("SOURCE_ANALYST_FULL_INPUTS_REQUIRED")
    elif any("content" in item or item.get("model_visibility") != "AUDIT_ONLY" for item in inputs):
        raise RuntimeContractError(f"NON_SOURCE_RAW_INPUT_FORBIDDEN:{role}")
    if role == "ORACLE_STAGE":
        if request.get("unit_id") != "__stage__" or not isinstance(request.get("stage_context"), dict):
            raise RuntimeContractError("ORACLE_STAGE_CONTEXT_REQUIRED")
        if request.get("upstream_context") or request.get("stage_artifacts"):
            raise RuntimeContractError("ORACLE_UNSCOPED_CONTEXT_FORBIDDEN")
    elif role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}:
        context = request.get("stage_context")
        expected_mode = (
            "ACCEPTED_MASTER_PRD_L4_ARTIFACTS_V1"
            if role == "MASTER_PRD_FINALIZER"
            else "ACCEPTED_STAGE_UNIT_ARTIFACTS_V1"
        )
        if (
            request.get("unit_id") != "__stage__"
            or not isinstance(context, dict)
            or context.get("projection_mode") != expected_mode
            or not context.get("artifacts")
        ):
            raise RuntimeContractError("STAGE_FINALIZER_CONTEXT_REQUIRED")
        if request.get("upstream_context") or request.get("stage_artifacts"):
            raise RuntimeContractError("STAGE_FINALIZER_UNSCOPED_CONTEXT_FORBIDDEN")
    elif request.get("stage_context") is not None:
        raise RuntimeContractError(f"NON_ORACLE_STAGE_CONTEXT_FORBIDDEN:{role}")
    if request.get("unit_id") != "__stage__":
        knowledge = request.get("knowledge_context", {})
        if knowledge.get("unit_id") != request["unit_id"]:
            raise RuntimeContractError("KNOWLEDGE_CONTEXT_TARGET_UNIT_MISMATCH")
        for item in request.get("upstream_context", []):
            if item.get("target_unit_id") != request["unit_id"]:
                raise RuntimeContractError("UPSTREAM_CONTEXT_TARGET_UNIT_MISMATCH")
    if role != "AUTHOR" and request.get("stage_artifacts"):
        raise RuntimeContractError(f"STAGE_ARTIFACTS_FORBIDDEN_FOR_ROLE:{role}")


def _source_inventory_schema(expected_units: list[str], source_records: list[dict[str, Any]]) -> dict[str, Any]:
    text = {"type": "string", "minLength": 1}
    source_ids = [item["source_id"] for item in source_records]
    source_attribute = {
        "type": "object",
        "required": [
            "attribute_id", "name", "source_name", "semantic_type", "requiredness",
            "description", "fact_ids", "source_locator",
        ],
        "properties": {
            "attribute_id": {"type": "string", "pattern": "^ATTR-"},
            "name": text,
            "source_name": text,
            "semantic_type": text,
            "requiredness": {"enum": ["SOURCE_UNSPECIFIED", "REQUIRED", "OPTIONAL", "CONDITIONAL"]},
            "description": text,
            "fact_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^FACT-"},
                "minItems": 1, "uniqueItems": True,
            },
            "source_locator": text,
        },
        "additionalProperties": False,
    }
    source_relationship = {
        "type": "object",
        "required": [
            "relationship_id", "stable_l4_id", "name", "source_object_id",
            "target_object_id", "source_cardinality", "target_cardinality",
            "ownership", "description", "fact_ids", "source_locator",
        ],
        "properties": {
            "relationship_id": {"type": "string", "pattern": "^REL-"},
            "stable_l4_id": {"type": "string", "enum": expected_units},
            "name": text,
            "source_object_id": {"type": "string", "pattern": "^OBJ-"},
            "target_object_id": {"type": "string", "pattern": "^OBJ-"},
            "source_cardinality": text,
            "target_cardinality": text,
            "ownership": text,
            "description": text,
            "fact_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^FACT-"},
                "minItems": 1, "uniqueItems": True,
            },
            "source_locator": text,
        },
        "additionalProperties": False,
    }
    source_goal = {
        "type": "object",
        "required": [
            "goal_id", "stable_l4_id", "name", "problem", "beneficiaries",
            "desired_change", "fact_ids", "source_locator",
        ],
        "properties": {
            "goal_id": {"type": "string", "pattern": "^GOAL-"},
            "stable_l4_id": {"type": "string", "enum": expected_units},
            "name": text,
            "problem": text,
            "beneficiaries": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
            "desired_change": text,
            "fact_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^FACT-"},
                "minItems": 1, "uniqueItems": True,
            },
            "source_locator": text,
        },
        "additionalProperties": False,
    }
    source_semantic = {
        "type": "object",
        "required": [
            "semantic_id", "stable_l4_id", "kind", "name", "statement",
            "subject_ids", "fact_ids", "source_locator", "extensions",
        ],
        "properties": {
            "semantic_id": {"type": "string", "pattern": "^(CAP|ROLE|RULE|PROC|STATE|TRANS|CMD|EVENT|BEXC|RECOVERY)-"},
            "stable_l4_id": {"type": "string", "enum": expected_units},
            "kind": {"enum": ["CAP", "ROLE", "RULE", "PROC", "STATE", "TRANS", "CMD", "EVENT", "BEXC", "RECOVERY"]},
            "name": text, "statement": text,
            "subject_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
            "fact_ids": {"type": "array", "items": {"type": "string", "pattern": "^FACT-"}, "minItems": 1, "uniqueItems": True},
            "source_locator": text, "extensions": _semantic_extensions_schema(),
        }, "additionalProperties": False,
    }
    return {
        "type": "object",
        "required": [
            "facts", "gaps", "object_candidates", "source_relationships", "source_goals", "source_semantics",
            "semantic_inventory", "standard_applicability",
        ],
        "properties": {
            "facts": {"type": "array", "minItems": 1, "items": {
                "type": "object", "required": ["fact_id", "stable_l4_id", "source_id", "category", "statement", "source_locator"],
                "properties": {
                    "fact_id": {"type": "string", "pattern": "^FACT-"},
                    "stable_l4_id": {"type": "string", "enum": expected_units},
                    "source_id": {"type": "string", "enum": source_ids},
                    "category": text, "statement": text, "source_locator": text,
                }, "additionalProperties": False,
            }},
            "gaps": {"type": "array", "items": {
                "type": "object",
                "required": ["gap_id", "stable_l4_id", "source_ids", "category", "statement", "status", "open_id", "owner", "closure_condition"],
                "properties": {
                    "gap_id": {"type": "string", "pattern": "^GAP-"},
                    "stable_l4_id": {"type": "string", "enum": expected_units},
                    "source_ids": {"type": "array", "items": {"type": "string", "enum": source_ids}, "minItems": 1, "uniqueItems": True},
                    "category": text, "statement": text,
                    "status": {"const": "OPEN"},
                    "open_id": {"type": "string", "pattern": "^OPEN-"},
                    "owner": text, "closure_condition": text,
                }, "additionalProperties": False,
            }},
            "object_candidates": {"type": "array", "minItems": 1, "items": {
                "type": "object", "required": ["object_id", "stable_l4_id", "name", "fact_ids", "source_attributes"],
                "properties": {
                    "object_id": {"type": "string", "pattern": "^OBJ-"},
                    "stable_l4_id": {"type": "string", "enum": expected_units},
                    "name": text,
                    "fact_ids": {"type": "array", "items": {"type": "string", "pattern": "^FACT-"}, "minItems": 1, "uniqueItems": True},
                    "source_attributes": {"type": "array", "items": source_attribute},
                }, "additionalProperties": False,
            }},
            "source_relationships": {"type": "array", "items": source_relationship},
            "source_goals": {"type": "array", "items": source_goal},
            "source_semantics": {"type": "array", "items": source_semantic},
            "semantic_inventory": {
                "type": "object", "required": [
                    "l4_ids", "source_ids", "fact_ids", "gap_ids", "open_ids",
                    "object_ids", "relationship_ids", "goal_ids", "semantic_ids", "standard_ids",
                ],
                "properties": {
                    "l4_ids": {"type": "array", "const": expected_units},
                    "source_ids": {"type": "array", "const": source_ids},
                    "fact_ids": {"type": "array", "items": {"type": "string", "pattern": "^FACT-"}, "uniqueItems": True},
                    "gap_ids": {"type": "array", "items": {"type": "string", "pattern": "^GAP-"}, "uniqueItems": True},
                    "open_ids": {"type": "array", "items": {"type": "string", "pattern": "^OPEN-"}, "uniqueItems": True},
                    "object_ids": {"type": "array", "items": {"type": "string", "pattern": "^OBJ-"}, "uniqueItems": True},
                    "relationship_ids": {"type": "array", "items": {"type": "string", "pattern": "^REL-"}, "uniqueItems": True},
                    "goal_ids": {"type": "array", "items": {"type": "string", "pattern": "^GOAL-"}, "uniqueItems": True},
                    "semantic_ids": {"type": "array", "items": {"type": "string", "pattern": "^(CAP|ROLE|RULE|PROC|STATE|TRANS|CMD|EVENT|BEXC|RECOVERY)-"}, "uniqueItems": True},
                    "standard_ids": {"type": "array", "items": {"type": "string", "pattern": "^NORM-"}, "uniqueItems": True},
                }, "additionalProperties": False,
            },
            "standard_applicability": {"type": "array", "items": {
                "type": "object",
                "required": ["standard_id", "source_id", "code", "name", "issuer", "version", "status", "applicability", "target_l4_ids", "source_locator", "obligations"],
                "properties": {
                    "standard_id": {"type": "string", "pattern": "^NORM-"},
                    "source_id": {"type": "string", "enum": source_ids},
                    "code": text, "name": text,
                    "issuer": text, "version": text,
                    "status": {"enum": ["CURRENT", "STATUS_UNVERIFIED", "SUPERSEDED", "WITHDRAWN"]},
                    "applicability": {"enum": ["APPLICABLE", "NOT_APPLICABLE", "OPEN"]},
                    "target_l4_ids": {"type": "array", "items": {"type": "string", "enum": expected_units}, "uniqueItems": True},
                    "source_locator": text,
                    "obligations": {"type": "array", "items": {
                        "type": "object", "required": ["obligation_id", "clause_locator", "requirement", "target_l4_ids", "dimensions"],
                        "properties": {
                            "obligation_id": {"type": "string", "pattern": "^NOBL-"},
                            "clause_locator": text, "requirement": text,
                            "target_l4_ids": {"type": "array", "items": {"type": "string", "enum": expected_units}, "uniqueItems": True},
                            "dimensions": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
                        }, "additionalProperties": False,
                    }},
                }, "additionalProperties": False,
            }},
        },
        "additionalProperties": False,
}


def _semantic_extensions_schema() -> dict[str, Any]:
    text = {"type": "string", "minLength": 1}
    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["namespace", "key", "value_type", "value"],
            "properties": {
                "namespace": text,
                "key": text,
                "value_type": text,
                "value": text,
            },
            "additionalProperties": False,
        },
    }


def _object_definition_schema(
    object_ids: list[str], *, require_complete_candidate: bool = False,
    required_source_attribute_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Open-vocabulary business object contract with a strict transport shape."""
    text = {"type": "string", "minLength": 1}
    evidence_ids = {
        "type": "array",
        "items": {"type": "string", "pattern": "^(FACT|REX|NOBL)-"},
        "minItems": 1,
        "uniqueItems": True,
    }
    semantic_term = {
        "type": "object",
        "required": ["name", "known_convention", "rationale", "extensions"],
        "properties": {
            "name": text,
            "known_convention": {"type": "boolean"},
            "rationale": text,
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    source_contract = {
        "type": "object",
        "required": ["semantic_type", "requiredness", "source_name", "source_locator"],
        "properties": {
            "semantic_type": text,
            "requiredness": text,
            "source_name": text,
            "source_locator": text,
        },
        "additionalProperties": False,
    }
    expert_candidate = {
        "type": "object",
        "required": [
            "candidate_id", "semantic_type", "requiredness", "constraints",
            "value_domain_ids", "rationale", "definition_status", "approval_status",
        ],
        "properties": {
            "candidate_id": {"type": "string", "pattern": "^REX-"},
            "semantic_type": semantic_term,
            "requiredness": text,
            "constraints": {"type": "array", "items": text, "minItems": 1},
            "value_domain_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^ENUM-"},
                "uniqueItems": True,
            },
            "rationale": text,
            "definition_status": (
                {"const": "COMPLETE"} if require_complete_candidate
                else {"enum": ["COMPLETE", "PARTIAL"]}
            ),
            "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
        },
        "additionalProperties": False,
    }
    attribute = {
        "type": "object",
        "required": [
            "attribute_id", "name", "code", "semantic_type", "requiredness",
            "authority", "source_ids", "definition_status",
            "approval_status", "value_domain_ids", "source_contract",
            "expert_candidate", "extensions",
        ],
        "properties": {
            "attribute_id": {"type": "string", "pattern": "^ATTR-"},
            "name": text,
            "code": text,
            "semantic_type": semantic_term,
            "requiredness": text,
            "authority": {
                "type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]},
                "minItems": 1, "uniqueItems": True,
            },
            "source_ids": evidence_ids,
            "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
            "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
            "value_domain_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^ENUM-"},
                "uniqueItems": True,
            },
            "source_contract": {"anyOf": [source_contract, {"type": "null"}]},
            "expert_candidate": {"anyOf": [expert_candidate, {"type": "null"}]},
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    value = {
        "type": "object",
        "required": ["code", "name", "meaning", "applicable_when", "extensions"],
        "properties": {
            "code": text,
            "name": text,
            "meaning": text,
            "applicable_when": text,
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    value_domain = {
        "type": "object",
        "required": [
            "domain_id", "name", "bound_attribute_ids", "values", "unknown_value_policy",
            "authority", "source_ids", "definition_status", "approval_status", "extensions",
        ],
        "properties": {
            "domain_id": {"type": "string", "pattern": "^ENUM-"},
            "name": text,
            "bound_attribute_ids": {
                "type": "array", "items": {"type": "string", "pattern": "^ATTR-"},
                "minItems": 1, "uniqueItems": True,
            },
            "values": {"type": "array", "minItems": 2, "items": value},
            "unknown_value_policy": text,
            "authority": {
                "type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]},
                "minItems": 1, "uniqueItems": True,
            },
            "source_ids": evidence_ids,
            "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
            "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    attributes_schema: dict[str, Any] = {"type": "array", "minItems": 1, "items": attribute}
    required_source_attribute_ids = list(dict.fromkeys(required_source_attribute_ids or []))
    if required_source_attribute_ids:
        # Runtime and Domain Expert contract validation perform exact ID membership checks
        # without compiling one JSON Schema contains/allOf FSM branch per attribute.
        attributes_schema["minItems"] = len(required_source_attribute_ids)
    return {
        "type": "object",
        "required": [
            "contract_version", "object_id", "name", "definition", "classification", "aggregate_role",
            "authority", "source_ids", "attributes", "value_domains",
            "normative_constraints", "extensions",
        ],
        "properties": {
            "contract_version": {"const": 2},
            "object_id": (
                {"type": "string", "enum": object_ids}
                if object_ids else {"type": "string", "pattern": "^OBJ-"}
            ),
            "name": text,
            "definition": text,
            "classification": semantic_term,
            "aggregate_role": semantic_term,
            "authority": {
                "type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]},
                "minItems": 1, "uniqueItems": True,
            },
            "source_ids": evidence_ids,
            "attributes": attributes_schema,
            "value_domains": {"type": "array", "items": value_domain},
            "normative_constraints": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["obligation_id", "constraint", "target_attribute_ids"],
                    "properties": {
                        "obligation_id": {"type": "string", "pattern": "^NOBL-"},
                        "constraint": text,
                        "target_attribute_ids": {
                            "type": "array", "items": {"type": "string", "pattern": "^ATTR-"},
                            "uniqueItems": True,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }


def _object_model_schema(
    object_ids: list[str], relationship_object_ids: list[str] | None = None,
) -> dict[str, Any]:
    relationship_object_ids = relationship_object_ids or object_ids
    text = {"type": "string", "minLength": 1}
    semantic_term = {
        "type": "object",
        "required": ["name", "known_convention", "rationale", "extensions"],
        "properties": {
            "name": text,
            "known_convention": {"type": "boolean"},
            "rationale": text,
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    authority = {
        "type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]},
        "minItems": 1, "uniqueItems": True,
    }
    evidence_ids = {
        "type": "array", "items": {"type": "string", "pattern": "^(FACT|REX|NOBL)-"},
        "minItems": 1, "uniqueItems": True,
    }
    relationship = {
        "type": "object",
        "required": [
            "relationship_id", "name", "semantic_type", "source_object_id",
            "target_object_id", "direction", "source_cardinality",
            "target_cardinality", "ownership", "lifecycle_dependency",
            "description", "authority", "source_ids", "definition_status",
            "approval_status", "normative_constraints", "extensions",
        ],
        "properties": {
            "relationship_id": {"type": "string", "pattern": "^REL-"},
            "name": text,
            "semantic_type": semantic_term,
            "source_object_id": {"type": "string", "enum": relationship_object_ids},
            "target_object_id": {"type": "string", "enum": relationship_object_ids},
            "direction": semantic_term,
            "source_cardinality": semantic_term,
            "target_cardinality": semantic_term,
            "ownership": semantic_term,
            "lifecycle_dependency": text,
            "description": text,
            "authority": authority,
            "source_ids": evidence_ids,
            "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
            "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
            "normative_constraints": {"type": "array", "items": text},
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    aggregate = {
        "type": "object",
        "required": [
            "aggregate_id", "name", "root_object_id", "member_object_ids",
            "invariants", "cross_aggregate_reference_policy", "authority",
            "source_ids", "definition_status", "approval_status", "extensions",
        ],
        "properties": {
            "aggregate_id": {"type": "string", "pattern": "^AGG-"},
            "name": text,
            "root_object_id": {"type": "string", "enum": object_ids},
            "member_object_ids": {
                "type": "array", "items": {"type": "string", "enum": object_ids},
                "minItems": 1, "uniqueItems": True,
            },
            "invariants": {"type": "array", "items": text, "minItems": 1},
            "cross_aggregate_reference_policy": text,
            "authority": authority,
            "source_ids": evidence_ids,
            "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
            "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
            "extensions": _semantic_extensions_schema(),
        },
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "required": [
            "contract_version", "semantic_principle", "objects",
            "relationship_applicability", "relationships",
            "aggregate_applicability", "aggregate_boundaries",
        ],
        "properties": {
            "contract_version": {"const": 2},
            "semantic_principle": {"const": "FACT_INHERITANCE_EXPERT_EXTENSION_NORMATIVE_CONSTRAINT"},
            "objects": {
                "type": "array", "minItems": 1, "items": _object_definition_schema(object_ids),
            },
            "relationship_applicability": {
                "type": "object", "required": ["status", "rationale"],
                "properties": {
                    "status": {"enum": ["APPLICABLE", "NOT_APPLICABLE"]},
                    "rationale": text,
                }, "additionalProperties": False,
            },
            "relationships": {"type": "array", "items": relationship},
            "aggregate_applicability": {
                "type": "object", "required": ["status", "rationale"],
                "properties": {
                    "status": {"enum": ["APPLICABLE", "NOT_APPLICABLE"]},
                    "rationale": text,
                }, "additionalProperties": False,
            },
            "aggregate_boundaries": {"type": "array", "items": aggregate},
        },
        "additionalProperties": False,
    }


def _frozen_author_semantic_baseline(
    knowledge_context: dict[str, Any],
) -> dict[str, Any] | None:
    """Project the accepted Expert contract into the Author-owned artifact shape."""
    contracts = knowledge_context.get("expert_contracts", [])
    if not contracts:
        return None
    if len(contracts) != 1:
        raise RuntimeContractError(
            f"AUTHOR_FROZEN_EXPERT_CONTRACT_COUNT_INVALID:{len(contracts)}"
        )
    contract = contracts[0]
    reviews = contract.get("object_reviews", [])
    objects = [review.get("object_definition") for review in reviews]
    if not objects or any(not isinstance(item, dict) for item in objects):
        raise RuntimeContractError("AUTHOR_FROZEN_OBJECT_MODEL_MISSING")
    object_ids = [item.get("object_id") for item in objects]
    if any(not isinstance(item, str) or not item for item in object_ids):
        raise RuntimeContractError("AUTHOR_FROZEN_OBJECT_ID_MISSING")
    if len(object_ids) != len(set(object_ids)):
        raise RuntimeContractError("AUTHOR_FROZEN_OBJECT_ID_DUPLICATE")
    relationship_model = contract.get("relationship_model")
    if not isinstance(relationship_model, dict):
        raise RuntimeContractError("AUTHOR_FROZEN_RELATIONSHIP_MODEL_MISSING")
    object_model = {
        "contract_version": relationship_model.get("contract_version"),
        "semantic_principle": relationship_model.get("semantic_principle"),
        "objects": objects,
        "relationship_applicability": relationship_model.get("relationship_applicability"),
        "relationships": relationship_model.get("relationships"),
        "aggregate_applicability": relationship_model.get("aggregate_applicability"),
        "aggregate_boundaries": relationship_model.get("aggregate_boundaries"),
    }
    models = {"object_model": object_model}
    return {
        "policy": "EXPERT_OBJECT_MODEL_FROZEN_FOR_AUTHOR_V2",
        "expert_contract_sha256": knowledge_context.get("expert_contract_sha256"),
        "models_sha256": sha256_value(models),
        "models": models,
    }


def _frozen_model_records(models: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index every frozen business-semantic record by its stable identifier."""
    records: dict[str, dict[str, Any]] = {}

    def add(items: list[dict[str, Any]], id_key: str) -> None:
        for item in items:
            identifier = item.get(id_key)
            if isinstance(identifier, str) and identifier:
                records[identifier] = item

    object_model = models.get("object_model", {})
    add(object_model.get("objects", []), "object_id")
    for item in object_model.get("objects", []):
        add(item.get("attributes", []), "attribute_id")
        add(item.get("value_domains", []), "domain_id")
    add(object_model.get("relationships", []), "relationship_id")
    add(object_model.get("aggregate_boundaries", []), "aggregate_id")
    goal_model = models.get("goal_model", {})
    add(goal_model.get("goals", []), "goal_id")
    add(goal_model.get("outcomes", []), "outcome_id")
    add(goal_model.get("signals", []), "signal_id")
    business = models.get("business_semantic_model", {})
    for section_name, lists in {
        "capability": (("capabilities", "capability_id"),),
        "role": (("roles", "role_id"),),
        "rule": (("rules", "rule_id"),),
        "process": (("processes", "process_id"),),
        "lifecycle": (("states", "state_id"), ("transitions", "transition_id")),
        "behavior": (("commands", "command_id"), ("events", "event_id")),
        "exception_recovery": (("exceptions", "exception_id"), ("recoveries", "recovery_id")),
    }.items():
        section = business.get(section_name, {})
        for list_name, id_key in lists:
            add(section.get(list_name, []), id_key)
    return records


def _materialize_frozen_author_contract(
    skill_root: Path,
    knowledge_context: dict[str, Any],
    registry_plan: dict[str, Any] | None,
    artifact: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Materialize immutable Expert semantics and legal trace before Local Gate.

    This is a deterministic projection of already accepted evidence.  It does
    not create business semantics and therefore must not consume a model turn.
    """
    baseline = knowledge_context.get("frozen_author_baseline")
    if not baseline:
        return artifact, None
    candidate = json.loads(json.dumps(artifact))
    before_sha256 = sha256_value(candidate)
    models = baseline["models"]
    for model_name, value in models.items():
        candidate[model_name] = json.loads(json.dumps(value))

    records = _frozen_model_records(models)
    catalog = load_kind_catalog(skill_root)
    prefix_to_kind = {
        specification["prefix"]: kind
        for kind, specification in catalog["kinds"].items()
    }
    assertions = (registry_plan or {}).get("assertions", [])
    expert_contract_ids = [
        candidate["candidate_id"]
        for contract in knowledge_context.get("expert_contracts", [])
        for review in contract.get("object_reviews", [])
        for candidate in review.get("candidates", [])
        if candidate.get("disposition") != "NOT_APPLICABLE"
    ]
    registry_evidence: dict[tuple[str, str], set[str]] = {}
    for assertion in assertions:
        lens = assertion.get("lens")
        if lens not in {"SOURCE", "EXPERT", "NORMATIVE"}:
            continue
        for kind in assertion.get("target_kinds", []):
            registry_evidence.setdefault((lens, kind), set()).update(assertion.get("source_ids", []))

    # Only explicit model foreign keys are safe to project into Trace.  An
    # invalid Agent edge remains visible to the Gate; silently deleting it or
    # connecting a capability to every goal invents business relationships.
    explicit_parents = {
        attribute["attribute_id"]: obj["object_id"]
        for obj in models.get("object_model", {}).get("objects", [])
        for attribute in obj.get("attributes", [])
        if attribute.get("attribute_id") and obj.get("object_id")
    }
    explicit_parents.update({
        item["outcome_id"]: item["goal_id"]
        for item in candidate.get("goal_model", {}).get("outcomes", [])
        if item.get("outcome_id") and item.get("goal_id")
    })
    explicit_parents.update({
        item["signal_id"]: item["outcome_id"]
        for item in candidate.get("goal_model", {}).get("signals", [])
        if item.get("signal_id") and item.get("outcome_id")
    })
    projected_edges: list[dict[str, str]] = []
    enriched_links = 0
    elements = candidate.get("semantic_manifest", {}).get("elements", [])
    for element in elements:
        kind = element.get("kind")
        specification = catalog["kinds"].get(kind, {})
        allowed = set(specification.get("allowed_upstream", []))
        upstream_ids = list(dict.fromkeys(element.get("upstream_ids", [])))
        parent = explicit_parents.get(element.get("id"))
        if parent and parent not in upstream_ids:
            parent_kind = prefix_to_kind.get(parent.split("-", 1)[0])
            if parent_kind in allowed:
                upstream_ids.append(parent)
                projected_edges.append({"from": parent, "to": str(element.get("id"))})
        element["upstream_ids"] = upstream_ids

        record = records.get(element.get("id"), {})
        source_ids = record.get("source_ids", [])
        links = element.setdefault("knowledge_links", {
            "source_fact_ids": [], "expert_candidate_ids": [],
            "normative_obligation_ids": [],
        })
        lens_fields = {
            "SOURCE": ("FACT", "source_fact_ids", "FACT-"),
            "EXPERT": ("EXPERT", "expert_candidate_ids", "REX-"),
            "NORMATIVE": ("NORMATIVE", "normative_obligation_ids", "NOBL-"),
        }
        authorities = set(element.get("authority", []))
        for lens, (authority, field, prefix) in lens_fields.items():
            values = list(links.get(field, []))
            values.extend(item for item in source_ids if str(item).startswith(prefix))
            if authority in authorities and not values:
                values.extend(sorted(registry_evidence.get((lens, kind), set())))
            if authority == "EXPERT" and not values:
                values.extend(expert_contract_ids)
            normalized = list(dict.fromkeys(values))
            if normalized != links.get(field, []):
                links[field] = normalized
                enriched_links += 1

    # Render only missing human-readable projections.  Testing for the entire
    # JSON serialization made every frozen record appear missing and dumped a
    # second machine document into the PRD on every Author pass.
    from runtime.delivery_engine import _render_master_goal_models, _render_master_object_models
    from runtime.gates.master_prd import validate_object_model

    projection_errors = validate_object_model(candidate, knowledge_context)
    object_document_codes = {
        "MASTER_ATTRIBUTE_DOCUMENT_MISSING", "MASTER_ATTRIBUTE_TABLE_REQUIRED",
        "MASTER_ATTRIBUTE_TABLE_ROW_INCOMPLETE", "MASTER_VALUE_DOMAIN_DOCUMENT_MISSING",
        "MASTER_RELATIONSHIP_DOCUMENT_MISSING", "MASTER_AGGREGATE_DOCUMENT_MISSING",
    }
    goal_document_codes = {
        "MASTER_GOAL_DOCUMENT_MISSING", "MASTER_OUTCOME_DOCUMENT_MISSING",
        "MASTER_SIGNAL_DOCUMENT_MISSING",
    }
    frozen_index = sorted({
        error.get("id") for error in projection_errors
        if error.get("code") in object_document_codes and error.get("id")
    })
    if any(error.get("code") in object_document_codes for error in projection_errors):
        candidate["document"] = (
            candidate.get("document", "").rstrip()
            + "\n\n### 冻结对象合同投影\n\n"
            + _render_master_object_models([candidate]) + "\n"
        )
    if any(error.get("code") in goal_document_codes for error in projection_errors):
        candidate["document"] = (
            candidate.get("document", "").rstrip()
            + "\n\n### 目标结果与信号投影\n\n"
            + _render_master_goal_models([candidate]) + "\n"
        )
    generated_records = _frozen_model_records({
        name: candidate.get(name, {})
        for name in ("goal_model", "business_semantic_model")
    })
    missing_generated = [
        (identifier, str(item.get("name") or identifier))
        for identifier, item in generated_records.items()
        if identifier not in candidate.get("document", "")
        or str(item.get("name") or identifier) not in candidate.get("document", "")
    ]
    if missing_generated:
        lines = ["", "### 派生业务语义索引（结构化模型投影）", "", "| Stable ID | 名称 |", "| --- | --- |"]
        lines.extend(
            f"| `{identifier}` | {name.replace('|', chr(92) + '|')} |"
            for identifier, name in missing_generated
        )
        candidate["document"] = candidate.get("document", "").rstrip() + "\n" + "\n".join(lines) + "\n"
    after_sha256 = sha256_value(candidate)
    return candidate, {
        "policy": "FROZEN_EXPERT_OBJECT_MATERIALIZATION_V2",
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "frozen_models_sha256": baseline["models_sha256"],
        "projected_explicit_edges": projected_edges,
        "enriched_knowledge_links": enriched_links,
        "indexed_missing_semantics": frozen_index,
        "indexed_frozen_records": frozen_index,
        "indexed_generated_records": [item[0] for item in missing_generated],
    }


def _relationship_model_schema(
    object_ids: list[str], relationship_object_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Relationship/aggregate slice without duplicating full object definitions."""
    schema = _object_model_schema(object_ids, relationship_object_ids)
    schema["required"] = [
        "contract_version", "semantic_principle", "relationship_applicability",
        "relationships", "aggregate_applicability", "aggregate_boundaries",
    ]
    schema["properties"].pop("objects")
    return schema


def _goal_model_schema() -> dict[str, Any]:
    """Measurable business-goal contract with open metric vocabulary."""
    text = {"type": "string", "minLength": 1}
    authority = {"type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]}, "minItems": 1, "uniqueItems": True}
    evidence = {"type": "array", "items": {"type": "string", "pattern": "^(FACT|REX|NOBL)-"}, "minItems": 1, "uniqueItems": True}
    common = {
        "authority": authority, "source_ids": evidence,
        "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
        "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
        "extensions": _semantic_extensions_schema(),
    }
    goal = {
        "type": "object",
        "required": ["goal_id", "name", "problem", "beneficiaries", "desired_change", "boundary", *common],
        "properties": {
            "goal_id": {"type": "string", "pattern": "^GOAL-"}, "name": text,
            "problem": text, "beneficiaries": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
            "desired_change": text, "boundary": text, **common,
        }, "additionalProperties": False,
    }
    outcome = {
        "type": "object",
        "required": ["outcome_id", "goal_id", "name", "definition", "success_condition", "time_horizon", *common],
        "properties": {
            "outcome_id": {"type": "string", "pattern": "^OUTCOME-"},
            "goal_id": {"type": "string", "pattern": "^GOAL-"}, "name": text,
            "definition": text, "success_condition": text, "time_horizon": text, **common,
        }, "additionalProperties": False,
    }
    metric_type = {
        "type": "object", "required": ["name", "known_convention", "rationale", "extensions"],
        "properties": {"name": text, "known_convention": {"type": "boolean"}, "rationale": text, "extensions": _semantic_extensions_schema()},
        "additionalProperties": False,
    }
    signal = {
        "type": "object",
        "required": [
            "signal_id", "outcome_id", "name", "metric_type", "metric_definition",
            "measurement_method", "unit", "direction", "baseline", "target",
            "measurement_period", "falsification_condition", *common,
        ],
        "properties": {
            "signal_id": {"type": "string", "pattern": "^SIGNAL-"},
            "outcome_id": {"type": "string", "pattern": "^OUTCOME-"},
            "name": text, "metric_type": metric_type, "metric_definition": text,
            "measurement_method": text, "unit": text, "direction": text,
            "baseline": text, "target": text, "measurement_period": text,
            "falsification_condition": text, **common,
        }, "additionalProperties": False,
    }
    return {
        "type": "object",
        "required": ["contract_version", "semantic_principle", "applicability", "goals", "outcomes", "signals"],
        "properties": {
            "contract_version": {"const": 1},
            "semantic_principle": {"const": "FACT_INHERITANCE_EXPERT_EXTENSION_NORMATIVE_CONSTRAINT"},
            "applicability": {
                "type": "object", "required": ["status", "rationale"],
                "properties": {"status": {"enum": ["APPLICABLE", "NOT_APPLICABLE"]}, "rationale": text},
                "additionalProperties": False,
            },
            "goals": {"type": "array", "items": goal},
            "outcomes": {"type": "array", "items": outcome},
            "signals": {"type": "array", "items": signal},
        }, "additionalProperties": False,
    }


def _business_semantic_model_schema(object_ids: list[str]) -> dict[str, Any]:
    """Typed business semantics; strict shape with open professional vocabulary."""
    text = {"type": "string", "minLength": 1}
    texts = {"type": "array", "items": text, "uniqueItems": True}
    authority = {"type": "array", "items": {"enum": ["FACT", "EXPERT", "NORMATIVE"]}, "minItems": 1, "uniqueItems": True}
    evidence = {"type": "array", "items": {"type": "string", "pattern": "^(FACT|REX|NOBL)-"}, "minItems": 1, "uniqueItems": True}
    term = {
        "type": "object", "required": ["name", "known_convention", "rationale", "extensions"],
        "properties": {"name": text, "known_convention": {"type": "boolean"}, "rationale": text, "extensions": _semantic_extensions_schema()},
        "additionalProperties": False,
    }
    common = {
        "authority": authority, "source_ids": evidence,
        "definition_status": {"enum": ["COMPLETE", "PARTIAL"]},
        "approval_status": {"enum": ["ADOPTED_FOR_DESIGN", "APPROVED", "PROJECT_OPEN"]},
        "extensions": _semantic_extensions_schema(),
    }
    def record(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
        return {"type": "object", "required": [*required, *common], "properties": {**properties, **common}, "additionalProperties": False}
    applicability = {
        "type": "object", "required": ["status", "rationale"],
        "properties": {"status": {"enum": ["APPLICABLE", "NOT_APPLICABLE"]}, "rationale": text},
        "additionalProperties": False,
    }
    capability = record(
        ["capability_id", "name", "semantic_type", "purpose", "level", "parent_capability_id", "business_boundary", "service_objects", "inputs", "outputs", "dependencies", "l4_ids", "l5_ids"],
        {
            "capability_id": {"type": "string", "pattern": "^CAP-"}, "name": text,
            "semantic_type": term, "purpose": text, "level": text,
            "parent_capability_id": {"anyOf": [text, {"type": "null"}]}, "business_boundary": text,
            "service_objects": {"type": "array", "items": {"type": "string", "enum": object_ids}, "uniqueItems": True},
            "inputs": texts, "outputs": texts, "dependencies": texts,
            "l4_ids": {"type": "array", "items": {"type": "string", "pattern": "^L4-"}, "minItems": 1, "uniqueItems": True},
            "l5_ids": {"type": "array", "items": {"type": "string", "pattern": "^L5-"}, "uniqueItems": True},
        },
    )
    role = record(
        ["role_id", "name", "actor_type", "responsibilities", "allowed_commands", "forbidden_commands", "data_scope", "delegation_policy", "segregation_constraints"],
        {
            "role_id": {"type": "string", "pattern": "^ROLE-"}, "name": text,
            "actor_type": term, "responsibilities": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
            "allowed_commands": texts, "forbidden_commands": texts, "data_scope": text,
            "delegation_policy": text, "segregation_constraints": texts,
        },
    )
    rule = record(
        ["rule_id", "name", "rule_type", "applies_to_ids", "trigger", "condition", "decision", "success_result", "failure_result", "priority", "conflict_policy", "error_message"],
        {
            "rule_id": {"type": "string", "pattern": "^RULE-"}, "name": text,
            "rule_type": term, "applies_to_ids": {"type": "array", "items": text, "minItems": 1, "uniqueItems": True},
            "trigger": text, "condition": text, "decision": text, "success_result": text,
            "failure_result": text, "priority": text, "conflict_policy": text, "error_message": text,
        },
    )
    step = {
        "type": "object", "required": ["step_id", "name", "actor_role_id", "action", "rule_ids", "input_ids", "output_ids"],
        "properties": {
            "step_id": {"type": "string", "pattern": "^STEP-"}, "name": text,
            "actor_role_id": {"type": "string", "pattern": "^ROLE-"}, "action": text,
            "rule_ids": {"type": "array", "items": {"type": "string", "pattern": "^RULE-"}, "uniqueItems": True},
            "input_ids": texts, "output_ids": texts,
        }, "additionalProperties": False,
    }
    process = record(
        ["process_id", "name", "objective", "trigger", "preconditions", "participants", "inputs", "outputs", "main_steps", "alternative_paths", "exception_paths", "completion_condition"],
        {
            "process_id": {"type": "string", "pattern": "^PROC-"}, "name": text,
            "objective": text, "trigger": text, "preconditions": texts,
            "participants": {"type": "array", "items": {"type": "string", "pattern": "^ROLE-"}, "minItems": 1, "uniqueItems": True},
            "inputs": texts, "outputs": texts, "main_steps": {"type": "array", "items": step, "minItems": 1},
            "alternative_paths": {"type": "array", "items": text, "minItems": 1},
            "exception_paths": {"type": "array", "items": text, "minItems": 1},
            "completion_condition": text,
        },
    )
    state = record(
        ["state_id", "object_id", "name", "state_type", "definition", "initial", "terminal"],
        {
            "state_id": {"type": "string", "pattern": "^STATE-"},
            "object_id": {"type": "string", "enum": object_ids}, "name": text,
            "state_type": term, "definition": text, "initial": {"type": "boolean"}, "terminal": {"type": "boolean"},
        },
    )
    transition = record(
        ["transition_id", "name", "object_id", "from_state_id", "to_state_id", "trigger_command_id", "actor_role_id", "guard_rule_ids", "failure_result", "reversible"],
        {
            "transition_id": {"type": "string", "pattern": "^TRANS-"},
            "name": text,
            "object_id": {"type": "string", "enum": object_ids},
            "from_state_id": {"type": "string", "pattern": "^STATE-"},
            "to_state_id": {"type": "string", "pattern": "^STATE-"},
            "trigger_command_id": {"type": "string", "pattern": "^CMD-"},
            "actor_role_id": {"type": "string", "pattern": "^ROLE-"},
            "guard_rule_ids": {"type": "array", "items": {"type": "string", "pattern": "^RULE-"}, "uniqueItems": True},
            "failure_result": text, "reversible": {"type": "boolean"},
        },
    )
    command = record(
        ["command_id", "name", "actor_role_id", "target_object_id", "purpose", "precondition_rule_ids", "input_contract", "idempotency_policy", "resulting_transition_ids", "emitted_event_ids"],
        {
            "command_id": {"type": "string", "pattern": "^CMD-"}, "name": text,
            "actor_role_id": {"type": "string", "pattern": "^ROLE-"},
            "target_object_id": {"type": "string", "enum": object_ids}, "purpose": text,
            "precondition_rule_ids": {"type": "array", "items": {"type": "string", "pattern": "^RULE-"}, "uniqueItems": True},
            "input_contract": text, "idempotency_policy": text,
            "resulting_transition_ids": {"type": "array", "items": {"type": "string", "pattern": "^TRANS-"}, "uniqueItems": True},
            "emitted_event_ids": {"type": "array", "items": {"type": "string", "pattern": "^EVENT-"}, "uniqueItems": True},
        },
    )
    event = record(
        ["event_id", "name", "source_command_id", "subject_object_id", "fact_statement", "payload_contract", "occurred_when", "consumers"],
        {
            "event_id": {"type": "string", "pattern": "^EVENT-"}, "name": text,
            "source_command_id": {"type": "string", "pattern": "^CMD-"},
            "subject_object_id": {"type": "string", "enum": object_ids},
            "fact_statement": text, "payload_contract": text, "occurred_when": text, "consumers": texts,
        },
    )
    exception = record(
        ["exception_id", "name", "source_process_id", "source_step_id", "detection_condition", "business_impact", "severity", "recoverable", "recovery_id", "escalation_path"],
        {
            "exception_id": {"type": "string", "pattern": "^BEXC-"}, "name": text,
            "source_process_id": {"type": "string", "pattern": "^PROC-"},
            "source_step_id": {"type": "string", "pattern": "^STEP-"},
            "detection_condition": text, "business_impact": text, "severity": text,
            "recoverable": {"type": "boolean"}, "recovery_id": {"type": "string", "pattern": "^RECOVERY-"},
            "escalation_path": text,
        },
    )
    recovery = record(
        ["recovery_id", "name", "strategy", "retry_policy", "compensation_actions", "manual_takeover_role_id", "result_state_id", "completion_condition", "audit_requirement"],
        {
            "recovery_id": {"type": "string", "pattern": "^RECOVERY-"}, "name": text,
            "strategy": term, "retry_policy": text, "compensation_actions": {"type": "array", "items": text, "minItems": 1},
            "manual_takeover_role_id": {"type": "string", "pattern": "^ROLE-"},
            "result_state_id": {"type": "string", "pattern": "^STATE-"},
            "completion_condition": text, "audit_requirement": text,
        },
    )
    def section(items: dict[str, Any]) -> dict[str, Any]:
        return {"type": "object", "required": ["applicability", *items], "properties": {"applicability": applicability, **items}, "additionalProperties": False}
    return {
        "type": "object",
        "required": ["contract_version", "semantic_principle", "capability", "role", "rule", "process", "lifecycle", "behavior", "exception_recovery"],
        "properties": {
            "contract_version": {"const": 1},
            "semantic_principle": {"const": "FACT_INHERITANCE_EXPERT_EXTENSION_NORMATIVE_CONSTRAINT"},
            "capability": section({"capabilities": {"type": "array", "items": capability}}),
            "role": section({"roles": {"type": "array", "items": role}}),
            "rule": section({"rules": {"type": "array", "items": rule}}),
            "process": section({"processes": {"type": "array", "items": process}}),
            "lifecycle": section({"states": {"type": "array", "items": state}, "transitions": {"type": "array", "items": transition}}),
            "behavior": section({"commands": {"type": "array", "items": command}, "events": {"type": "array", "items": event}}),
            "exception_recovery": section({"exceptions": {"type": "array", "items": exception}, "recoveries": {"type": "array", "items": recovery}}),
        }, "additionalProperties": False,
    }


def _expert_contract_schema(
    unit_id: str, object_ids: list[str], relationship_object_ids: list[str] | None = None,
    required_source_attribute_ids_by_object: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    text = {"type": "string", "minLength": 1}
    text_list = {"type": "array", "items": text, "uniqueItems": True}
    candidate = {
        "type": "object",
        "required": ["candidate_id", "category", "subject_ids", "target_ids", "recommendation", "basis_fact_ids", "normative_ids", "disposition", "risk", "reversible", "rationale"],
        "properties": {
            "candidate_id": {"type": "string", "pattern": "^REX-"},
            "category": {"enum": ["OBJECT_NATURE", "ATTRIBUTE", "VALUE_DOMAIN", "RELATIONSHIP", "RULE", "LIFECYCLE", "STATE_TRANSITION", "EXCEPTION_RECOVERY", "ALGORITHM", "RISK_REVERSIBILITY"]},
            "subject_ids": {"type": "array", "items": {"type": "string", "enum": object_ids}, "minItems": 1, "uniqueItems": True},
            "target_ids": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
            "recommendation": text,
            "basis_fact_ids": {"type": "array", "items": {"type": "string", "pattern": "^FACT-"}, "uniqueItems": True},
            "normative_ids": {"type": "array", "items": {"type": "string", "pattern": "^(NORM|NOBL)-"}, "uniqueItems": True},
            "disposition": {"enum": ["APPLIED", "NOT_APPLICABLE", "PROJECT_OPEN", "BLOCKED"]},
            "risk": {"enum": ["LOW", "MEDIUM", "HIGH", "CRITICAL"]},
            "reversible": {"type": "boolean"}, "rationale": text,
        }, "additionalProperties": False,
    }
    schema = {
        "type": "object",
        "required": [
            "schema_version", "stage", "unit_id", "object_ids", "object_reviews",
            "relationship_model", "reconciliation",
        ],
        "properties": {
            "schema_version": {"const": 1}, "stage": {"const": "master-prd"}, "unit_id": {"const": unit_id},
            "object_ids": {"type": "array", "const": object_ids},
            "object_reviews": {"type": "array", "minItems": 1, "items": {
                "type": "object", "required": ["object_id", "current_context_summary", "business_expert_review", "architecture_expert_review", "object_operability_contract", "object_definition", "candidates"],
                "properties": {
                    "object_id": {"type": "string", "enum": object_ids}, "current_context_summary": text,
                    "business_expert_review": {
                        "type": "object",
                        "required": ["business_purpose", "authority_boundary", "formation_mechanism", "manual_create_allowed", "manual_update_allowed", "necessary_attributes", "business_rules", "lifecycle", "exception_and_recovery"],
                        "properties": {
                            "business_purpose": text, "authority_boundary": text, "formation_mechanism": text,
                            "manual_create_allowed": {"type": "boolean"}, "manual_update_allowed": {"type": "boolean"},
                            "necessary_attributes": text_list, "business_rules": text_list,
                            "lifecycle": text_list, "exception_and_recovery": text_list,
                        },
                        "additionalProperties": False,
                    },
                    "architecture_expert_review": {
                        "type": "object",
                        "required": ["decision", "final_object_nature", "modeling_decision", "local_write_policy", "downstream_constraints"],
                        "properties": {
                            "decision": {"enum": ["ACCEPT", "REJECT", "PROJECT_OPEN"]},
                            "final_object_nature": text, "modeling_decision": text,
                            "local_write_policy": text, "downstream_constraints": text_list,
                        },
                        "additionalProperties": False,
                    },
                    "object_operability_contract": {
                        "type": "object",
                        "required": ["object_nature", "authority_system", "formation_mechanism", "local_write_policy", "allowed_commands", "forbidden_commands", "conflict_strategy", "target_ids"],
                        "properties": {
                            "object_nature": text, "authority_system": text, "formation_mechanism": text,
                            "local_write_policy": text, "allowed_commands": text_list,
                            "forbidden_commands": text_list, "conflict_strategy": text,
                            "target_ids": {"type": "array", "items": {"type": "string", "enum": object_ids}, "minItems": 1, "uniqueItems": True},
                        },
                        "additionalProperties": False,
                    },
                    "object_definition": _object_definition_schema(
                        object_ids,
                        require_complete_candidate=True,
                        required_source_attribute_ids=(
                            next(iter((required_source_attribute_ids_by_object or {}).values()), [])
                            if len(object_ids) == 1 else []
                        ),
                    ),
                    "candidates": {"type": "array", "minItems": 1, "items": candidate},
                }, "additionalProperties": False,
            }},
            "relationship_model": _relationship_model_schema(object_ids, relationship_object_ids),
            "reconciliation": {"type": "object", "required": ["status", "unresolved_candidate_ids"], "properties": {"status": {"enum": ["PASS", "OPEN", "BLOCKED"]}, "unresolved_candidate_ids": {"type": "array", "items": {"type": "string", "pattern": "^REX-"}, "uniqueItems": True}}, "additionalProperties": False},
        }, "additionalProperties": False,
    }
    if object_ids:
        reviews = schema["properties"]["object_reviews"]
        reviews["minItems"] = len(object_ids)
        reviews["maxItems"] = len(object_ids)
    return schema


def _registry_plan_schema(
    stage: str,
    unit_id: str,
    context: dict[str, Any],
    allowed_target_kinds: list[str],
) -> dict[str, Any]:
    catalog = {
        "SOURCE": [item["fact_id"] for item in context.get("facts", [])],
        "EXPERT": [candidate["candidate_id"] for contract in context.get("expert_contracts", []) for review in contract.get("object_reviews", []) for candidate in review.get("candidates", [])],
        "NORMATIVE": [
            obligation["obligation_id"]
            for standard in context.get("standards", [])
            if standard.get("status") == "CURRENT" and standard.get("applicability") == "APPLICABLE"
            for obligation in standard.get("obligations", [])
        ],
    }
    assertion_required = [
        "assertion_id", "lens", "subject_ids", "source_ids",
        "target_kinds", "disposition", "rationale",
    ]
    assertion_variants = []
    for lens in ("SOURCE", "EXPERT", "NORMATIVE"):
        lens_ids = sorted(set(catalog[lens]))
        if not lens_ids:
            continue
        assertion_variants.append({
            "type": "object",
            "required": assertion_required,
            "properties": {
                "assertion_id": {"type": "string", "pattern": "^KASSERT-"},
                "lens": {"type": "string", "const": lens},
                "subject_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "uniqueItems": True},
                "source_ids": {"type": "array", "items": {"type": "string", "enum": lens_ids}, "minItems": 1, "uniqueItems": True},
                "target_kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": allowed_target_kinds},
                    "minItems": 1,
                    "uniqueItems": True,
                },
                "disposition": {"enum": ["APPLIED", "INHERITED", "NOT_APPLICABLE", "PROJECT_OPEN"]},
                "rationale": {"type": "string", "minLength": 1, "maxLength": 320},
            },
            "additionalProperties": False,
        })
    assertions_schema = (
        {"type": "array", "items": {"oneOf": assertion_variants}}
        if assertion_variants
        else {
            "type": "array",
            "items": {
                "type": "object", "required": [], "properties": {},
                "additionalProperties": False,
            },
            "maxItems": 0,
        }
    )
    return {
        "type": "object", "required": ["stage", "unit_id", "parent_registry_sha256", "source_baseline_sha256", "expert_contract_sha256", "standard_applicability_sha256", "assertions"],
        "properties": {
            "stage": {"const": stage}, "unit_id": {"const": unit_id},
            "parent_registry_sha256": {"const": context.get("parent_registry_sha256")},
            "source_baseline_sha256": {"const": context.get("source_baseline_sha256")},
            "expert_contract_sha256": {"const": context.get("expert_contract_sha256")},
            "standard_applicability_sha256": {"const": context.get("standard_applicability_sha256")},
            "assertions": assertions_schema,
        }, "additionalProperties": False,
    }


def _provider_value_shapes(value: Any) -> list[dict[str, Any]]:
    """Describe JSON shapes already present in a Candidate for strict patch transport."""
    shapes: list[dict[str, Any]] = []

    def _unique(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            key = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result

    def shape(item: Any) -> dict[str, Any]:
        if item is None:
            return {"type": "null"}
        if isinstance(item, bool):
            return {"type": "boolean"}
        if isinstance(item, int):
            return {"type": "integer"}
        if isinstance(item, float):
            return {"type": "number"}
        if isinstance(item, str):
            return {"type": "string"}
        if isinstance(item, list):
            variants = _unique([shape(child) for child in item]) or [{"type": "string"}]
            return {
                "type": "array",
                "items": variants[0] if len(variants) == 1 else {"anyOf": variants},
            }
        if isinstance(item, dict):
            return {
                "type": "object",
                "properties": {key: shape(child) for key, child in item.items()},
                "required": sorted(item),
                "additionalProperties": False,
            }
        return {"type": "string"}

    def visit(item: Any) -> None:
        shapes.append(shape(item))
        if isinstance(item, dict):
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    if value is not None:
        visit(value)
    return _unique(shapes) or [{"type": "string"}]


def _author_artifact_schema(
    skill_root: Path,
    profile: dict[str, Any],
    request_unit_id: str,
    external_ids: set[str] | None = None,
    object_ids: list[str] | None = None,
    frozen_semantic_baseline: dict[str, Any] | None = None,
    external_elements: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile the exact Author artifact contract once for Author and Rework."""
    artifact_schema = json.loads((skill_root / profile["artifact_schema"]).read_text(encoding="utf-8"))
    manifest_schema = json.loads(
        (skill_root / "schemas/semantic/semantic-manifest.schema.json").read_text(encoding="utf-8")
    )
    kind_catalog = load_kind_catalog(skill_root)
    edge_matrix = compile_edge_matrix(kind_catalog)
    stage_kinds = authorable_kinds(kind_catalog, profile["stage"])
    manifest_schema["properties"]["elements"]["items"]["properties"]["kind"] = {
        "type": "string",
        "enum": stage_kinds,
    }
    manifest_schema["properties"]["kind_applicability"]["items"]["properties"]["kind"] = {
        "type": "string",
        "enum": profile["kind_policy"]["conditional"],
    }
    item_schema = manifest_schema["properties"]["elements"]["items"]
    if profile.get("knowledge_registry"):
        item_schema["required"] = sorted(set(item_schema["required"]) | {"knowledge_links"})
    else:
        item_schema["properties"].pop("knowledge_links", None)

    variants: list[dict[str, Any]] = []
    kind_by_prefix = {
        specification["prefix"]: kind
        for kind, specification in kind_catalog["kinds"].items()
    }
    # Every stage, including Master PRD, must reject an illegal edge before the
    # Provider spends a complete turn producing a Candidate.  The Gate remains
    # authoritative; this is its legal-edge projection into Structured Output.
    per_kind_upstream_contract = external_ids is not None
    legacy_upstream_variants: list[dict[str, Any]] = []
    if external_ids is not None and not per_kind_upstream_contract:
        if external_ids:
            legacy_upstream_variants.append({
                "type": "string", "enum": sorted(external_ids),
            })
        prefixes = sorted(
            {kind_catalog["kinds"][kind]["prefix"] for kind in stage_kinds}
        )
        if prefixes:
            prefix_pattern = "|".join(re.escape(prefix) for prefix in prefixes)
            legacy_upstream_variants.append({
                "type": "string",
                "pattern": rf"^(?:{prefix_pattern})(?:-[A-Z0-9]+)+$",
            })
    for kind in stage_kinds:
        variant = json.loads(json.dumps(item_schema))
        variant["properties"]["kind"] = {"type": "string", "const": kind}
        variant["properties"]["id"] = {
            "type": "string",
            "pattern": f"^{re.escape(kind)}(?:-[A-Z0-9]+)+$",
        }
        required_attributes = kind_catalog["kinds"][kind].get("required_attributes", {})
        for attribute, allowed in required_attributes.items():
            variant["properties"][attribute] = {"type": "string", "enum": allowed}
        variant["required"] = sorted(set(variant["required"]) | set(required_attributes))
        if external_ids is not None and per_kind_upstream_contract:
            edge_rule = edge_matrix[(profile["stage"], kind)]
            allowed_external_ids = sorted(
                identifier
                for identifier in external_ids
                if edge_allowed(
                    edge_matrix, profile["stage"], kind, identifier,
                    kind_by_prefix.get(identifier.split("-", 1)[0]),
                    (external_elements or {}).get(identifier), request_unit_id,
                    source_is_local=False,
                )
            )
            generated_prefixes = sorted(
                kind_catalog["kinds"][upstream_kind]["prefix"]
                for upstream_kind in edge_rule["generated_upstream"]
            )
            upstream_variants: list[dict[str, Any]] = []
            if allowed_external_ids:
                upstream_variants.append({"type": "string", "enum": allowed_external_ids})
            if generated_prefixes:
                prefix_pattern = "|".join(re.escape(prefix) for prefix in generated_prefixes)
                upstream_variants.append({
                    "type": "string",
                    "pattern": rf"^(?:{prefix_pattern})(?:-[A-Z0-9]+)+$",
                })
            if upstream_variants:
                variant["properties"]["upstream_ids"]["items"] = (
                    upstream_variants[0]
                    if len(upstream_variants) == 1
                    else {"anyOf": upstream_variants}
                )
        elif legacy_upstream_variants:
            variant["properties"]["upstream_ids"]["items"] = (
                legacy_upstream_variants[0]
                if len(legacy_upstream_variants) == 1
                else {"anyOf": legacy_upstream_variants}
            )
        variant["additionalProperties"] = False
        variants.append(variant)
    manifest_schema["properties"]["elements"]["items"] = {"anyOf": variants}
    artifact_schema["properties"]["semantic_manifest"] = manifest_schema
    artifact_schema["properties"]["unit_id"] = {"type": "string", "const": request_unit_id}
    if profile["stage"] == "master-prd":
        local_object_ids = list(object_ids or []) or sorted(
            identifier for identifier in (external_ids or set())
            if identifier.startswith("OBJ-")
        )
        frozen_relationships = (
            (frozen_semantic_baseline or {}).get("models", {})
            .get("object_model", {}).get("relationships", [])
        )
        relationship_object_ids = list(dict.fromkeys([
            *local_object_ids,
            *[
                endpoint
                for relationship in frozen_relationships
                for endpoint in (
                    relationship.get("source_object_id"), relationship.get("target_object_id")
                )
                if isinstance(endpoint, str)
            ],
        ]))
        artifact_schema["properties"]["object_model"] = _object_model_schema(
            local_object_ids, relationship_object_ids,
        )
        artifact_schema["properties"]["goal_model"] = _goal_model_schema()
        artifact_schema["properties"]["business_semantic_model"] = _business_semantic_model_schema(
            list(object_ids or []) or sorted(
                identifier for identifier in (external_ids or set())
                if identifier.startswith("OBJ-")
            )
        )
        artifact_schema["required"] = sorted(
            set(artifact_schema["required"]) | {
                "object_model", "goal_model", "business_semantic_model",
            }
        )
        if frozen_semantic_baseline:
            frozen_models = frozen_semantic_baseline.get("models", {})
            for model_name in ("object_model",):
                if model_name not in frozen_models:
                    raise RuntimeContractError(
                        f"AUTHOR_FROZEN_MODEL_MISSING:{model_name}"
                    )
                artifact_schema["properties"][model_name]["const"] = frozen_models[model_name]
    if profile["stage"] in {"spring-cloud-code", "web-frontend-code"}:
        artifact_schema["properties"]["execution_evidence"] = {
            "type": "object",
            "required": ["status", "authority"],
            "properties": {
                "status": {"const": "VERIFIED"},
                "authority": {"const": "PTC_RUNTIME_COMMAND_EXECUTION"},
            },
            "additionalProperties": False,
        }
        artifact_schema["properties"]["build_exit_code"] = {"type": "integer", "const": 0}
        artifact_schema["required"] = sorted(set(artifact_schema["required"]) | {"build_exit_code"})
    elif profile["stage"] == "fullstack-integration":
        artifact_schema["properties"]["execution_evidence"] = {
            "type": "object",
            "required": ["status", "authority"],
            "properties": {
                "status": {"const": "VERIFIED"},
                "authority": {"const": "PTC_RUNTIME_COMMAND_EXECUTION"},
            },
            "additionalProperties": False,
        }
        artifact_schema["properties"]["contract_diff"] = {"type": "array", "maxItems": 0}
        artifact_schema["properties"]["test_exit_code"] = {"type": "integer", "const": 0}
        artifact_schema["required"] = sorted(
            set(artifact_schema["required"]) | {"contract_diff", "test_exit_code"}
        )
    return artifact_schema


def _registered_semantic_ids(value: Any) -> set[str]:
    """Collect already registered stable IDs from typed Request context."""
    result: set[str] = set()
    if isinstance(value, dict):
        for item in value.values():
            result.update(_registered_semantic_ids(item))
    elif isinstance(value, list):
        for item in value:
            result.update(_registered_semantic_ids(item))
    elif isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+", value):
        result.add(value)
    return result


def _current_l4_external_ids(
    request_unit_id: str,
    kind_catalog: dict[str, Any],
    external_elements: dict[str, dict[str, Any]],
    knowledge_context: dict[str, Any],
    upstream_context: list[dict[str, Any]],
    stage_artifacts: list[dict[str, Any]],
    current_artifact: dict[str, Any] | None,
) -> set[str]:
    """Return only IDs visible in the frozen current-L4 semantic partitions.

    The global trace ledger remains available to Local Gate after acceptance.
    It must not be copied into a per-L4 Provider schema because doing so leaks
    unrelated units and multiplies every allowed ID across each kind variant.
    """
    identifiers = {
        request_unit_id,
        *(
            identifier
            for identifier, element in external_elements.items()
            if element.get("unit_id") == request_unit_id
        ),
    }
    for partition in (
        knowledge_context,
        upstream_context,
        stage_artifacts,
        current_artifact,
    ):
        identifiers.update(_registered_semantic_ids(partition))
    semantic_prefixes = {
        specification["prefix"] for specification in kind_catalog["kinds"].values()
    }
    return {
        identifier
        for identifier in identifiers
        if identifier.split("-", 1)[0] in semantic_prefixes
    }


def _schema_at_artifact_pointer(schema: dict[str, Any], pointer: str, value: Any) -> dict[str, Any] | None:
    """Resolve the schema for a canonical Candidate Artifact pointer."""
    node: dict[str, Any] = schema
    current = value
    for raw in [item for item in pointer.split("/") if item]:
        token = raw.replace("~1", "/").replace("~0", "~")
        if "anyOf" in node:
            branches = node["anyOf"]
            if isinstance(current, dict) and current.get("kind"):
                selected = [
                    branch for branch in branches
                    if branch.get("properties", {}).get("kind", {}).get("const") == current.get("kind")
                ]
                node = selected[0] if selected else node
        if node.get("type") == "object" or "properties" in node:
            node = node.get("properties", {}).get(token)
            current = current.get(token) if isinstance(current, dict) else None
        elif node.get("type") == "array" or "items" in node:
            node = node.get("items")
            if token != "-" and isinstance(current, list) and token.isdigit() and int(token) < len(current):
                current = current[int(token)]
            else:
                current = None
        else:
            return None
        if not isinstance(node, dict):
            return None
    if "anyOf" in node and isinstance(current, dict) and current.get("kind"):
        selected = [
            branch for branch in node["anyOf"]
            if branch.get("properties", {}).get("kind", {}).get("const") == current.get("kind")
        ]
        if selected:
            node = selected[0]
    return json.loads(json.dumps(node))


def _rework_patch_targets(
    artifact_schema: dict[str, Any],
    current_artifact: dict[str, Any],
    pointer: str,
) -> list[tuple[str, dict[str, Any]]]:
    """Return exact, typed patch targets; never authorize an untyped subtree."""
    targets: list[tuple[str, dict[str, Any]]] = []
    root_schema = _schema_at_artifact_pointer(artifact_schema, pointer, current_artifact)
    if root_schema:
        targets.append((pointer, root_schema))
        if root_schema.get("type") == "array" or "items" in root_schema:
            targets.append((f"{pointer}/-", json.loads(json.dumps(root_schema["items"]))))
    if pointer == "/semantic_manifest":
        for suffix in ("/elements", "/kind_applicability"):
            child_pointer = pointer + suffix
            child_schema = _schema_at_artifact_pointer(artifact_schema, child_pointer, current_artifact)
            if child_schema:
                targets.append((child_pointer, child_schema))
                targets.append((f"{child_pointer}/-", json.loads(json.dumps(child_schema["items"]))))
    return targets


def _role_response_schema(
    skill_root: Path,
    profile: dict[str, Any],
    role: str,
    request_id: str,
    role_instance_id: str,
    object_ids: list[str],
    request_unit_id: str,
    expected_units: list[str],
    source_records: list[dict[str, Any]] | None = None,
    findings: list[dict[str, Any]] | None = None,
    knowledge_context: dict[str, Any] | None = None,
    current_artifact: dict[str, Any] | None = None,
    external_ids: set[str] | None = None,
    external_elements: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the generation contract from the same shapes enforced on acceptance."""
    schema = json.loads((skill_root / profile["response_schema"]).read_text(encoding="utf-8"))
    properties = schema["properties"]
    registered_ids = set(external_ids or set()) | _registered_semantic_ids(knowledge_context or {})
    constrain_upstream = registered_ids if (external_ids is not None or registered_ids) else None
    properties["request_id"] = {"type": "string", "const": request_id}
    properties["role_instance_id"] = {"type": "string", "const": role_instance_id}
    properties["role"] = {"type": "string", "const": role}
    semantic_change = role in {"AUTHOR_REWORK", "DOMAIN_EXPERT_REWORK"}
    properties["semantic_change"] = {"type": "boolean", "const": semantic_change}

    required = set(schema["required"])
    decision_values: list[str]
    if role in {"SOURCE_ANALYST", "DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK", "KNOWLEDGE_REGISTRAR", "ORACLE_STAGE", "MASTER_PRD_FINALIZER", "STAGE_FINALIZER", "AUTHOR", "AUTHOR_REWORK"}:
        decision_values = ["ACCEPTED", "PASS"] if role not in {"AUTHOR", "AUTHOR_REWORK"} else ["ACCEPTED"]
    else:
        decision_values = ["PASS", "PASS_WITH_DEBT", "REWORK_REQUIRED", "BLOCKED"]
    properties["decision"] = {"type": "string", "enum": decision_values}

    if role == "SOURCE_ANALYST":
        required.add("artifact")
        properties["artifact"] = _source_inventory_schema(expected_units, source_records or [])
    elif role in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}:
        required.add("artifact")
        relationship_object_ids = list(dict.fromkeys([
            *object_ids,
            *[
                item["object_id"]
                for item in (knowledge_context or {}).get("external_object_refs", [])
            ],
        ]))
        required_source_attribute_ids_by_object = {
            item.get("object_id"): [
                attribute.get("attribute_id")
                for attribute in item.get("source_attributes", [])
                if attribute.get("attribute_id")
            ]
            for item in (knowledge_context or {}).get("objects", [])
            if item.get("object_id")
        }
        properties["artifact"] = _expert_contract_schema(
            request_unit_id,
            object_ids,
            relationship_object_ids,
            required_source_attribute_ids_by_object,
        )
    elif role in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        required.update({"artifact", "findings"})
        properties["artifact"] = {
            "type": "object",
            "required": ["reviewed", "unit_id", "object_ids", "expert_contract_sha256"],
            "properties": {
                "reviewed": {"type": "boolean", "const": True},
                "unit_id": {"const": request_unit_id},
                "object_ids": {"type": "array", "const": object_ids},
                "expert_contract_sha256": {"const": (knowledge_context or {}).get("expert_contract_sha256")},
            },
            "additionalProperties": False,
        }
    elif role == "KNOWLEDGE_REGISTRAR":
        required.add("artifact")
        properties["artifact"] = _registry_plan_schema(
            profile["stage"],
            request_unit_id,
            knowledge_context or {},
            authorable_kinds(load_kind_catalog(skill_root), profile["stage"]),
        )
    elif role == "ORACLE_STAGE":
        required.add("artifact")
        required_sections = list(profile.get("required_sections", []))
        expectation_variants = [
            {
                "type": "object",
                "required": ["json_pointer", "expected"],
                "properties": {
                    "json_pointer": {"type": "string", "const": "/sections"},
                    "expected": {
                        "type": "array",
                        "items": {"type": "string"},
                        "const": required_sections,
                    },
                },
                "additionalProperties": False,
            }
        ]
        expectation_variants.extend(
            {
                "type": "object",
                "required": ["json_pointer", "expected"],
                "properties": {
                    "json_pointer": {"type": "string", "const": f"/sections/{index}"},
                    "expected": {"type": "string", "const": section},
                },
                "additionalProperties": False,
            }
            for index, section in enumerate(required_sections)
        )
        properties["artifact"] = {
            "type": "object",
            "required": ["expectations"],
            "properties": {
                "expectations": {
                    "type": "array",
                    "items": {"anyOf": expectation_variants},
                }
            },
            "additionalProperties": True,
        }
    elif role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}:
        required.add("artifact")
        finalizer_sections = list(profile.get("finalizer_required_sections", []))
        properties["artifact"] = {
            "type": "object",
            "required": ["document", "sections"],
            "properties": {
                "document": {"type": "string", "minLength": 600},
                "sections": {
                    "type": "array",
                    "items": {"type": "string"},
                    "const": finalizer_sections,
                },
            },
            "additionalProperties": False,
        }
    elif role == "AUTHOR":
        required.add("artifact")
        properties["artifact"] = _author_artifact_schema(
            skill_root, profile, request_unit_id, constrain_upstream,
            [item["object_id"] for item in (knowledge_context or {}).get("objects", [])],
            (knowledge_context or {}).get("frozen_author_baseline"),
            external_elements,
        )
    elif role in {"REVIEWER", "REVIEWER_REGRESSION"}:
        required.add("findings")
        registry_debt = _registry_debt_finding_ids(findings or [])
        if registry_debt:
            properties["decision"]["enum"] = [
                item for item in properties["decision"]["enum"] if item != "PASS"
            ]
            properties["findings"]["items"]["properties"]["status"] = {
                "type": "string", "enum": ["OPEN", "PARTIAL"]
            }
    elif role == "AUTHOR_REWORK":
        required.add("patches")
        base_patch_schema = json.loads(
            (skill_root / "schemas/review/rework-patch.schema.json").read_text(encoding="utf-8")
        )
        base_patch_schema["properties"]["value"]["x-provider-schema"] = {"type": "string"}
        allowed_roots = sorted(
            {
                pointer
                for finding in findings or []
                if finding.get("status", "OPEN") in {"OPEN", "PARTIAL"}
                for pointer in finding.get("json_pointers", [])
            }
        )
        artifact_schema = _author_artifact_schema(
            skill_root, profile, request_unit_id, constrain_upstream,
            [item["object_id"] for item in (knowledge_context or {}).get("objects", [])],
            (knowledge_context or {}).get("frozen_author_baseline"),
            external_elements,
        )
        patch_variants: list[dict[str, Any]] = []
        for pointer in allowed_roots:
            permitted_finding_ids = sorted(
                finding["finding_id"]
                for finding in findings or []
                if finding.get("status", "OPEN") in {"OPEN", "PARTIAL"}
                and any(
                    candidate == pointer
                    or candidate.startswith(pointer.rstrip("/") + "/")
                    for candidate in finding.get("json_pointers", [])
                )
            )
            targets = _rework_patch_targets(artifact_schema, current_artifact or {}, pointer)
            if not targets:
                targets = [(pointer, {"x-provider-schema": _provider_value_shapes(current_artifact)[0]})]
            for target_pointer, value_schema in targets:
                patch_schema = json.loads(json.dumps(base_patch_schema))
                wrapper_pointer = f"/current_artifact{target_pointer}"
                patch_schema["properties"]["path"] = {
                    "anyOf": [
                        {"type": "string", "const": target_pointer},
                        {"type": "string", "const": wrapper_pointer},
                    ]
                }
                patch_schema["properties"]["value"] = value_schema
                patch_schema["properties"]["finding_ids"] = {
                    "type": "array",
                    "items": {"type": "string", "enum": permitted_finding_ids},
                    "minItems": 1,
                    "uniqueItems": True,
                }
                patch_variants.append(patch_schema)
        patch_item_schema = (
            patch_variants[0]
            if len(patch_variants) == 1
            else ({"anyOf": patch_variants} if patch_variants else base_patch_schema)
        )
        properties["patches"] = {"type": "array", "items": patch_item_schema, "minItems": 1}
    schema["required"] = sorted(required)
    return schema


def _request_target(
    state: dict[str, Any], unit_id: str | None, stage_target: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any], str]:
    if stage_target is not None:
        if stage_target not in ready_stage_roles(state):
            raise RuntimeContractError("STAGE_TARGET_NOT_PREPARABLE")
        return "stage", stage_target, stage_target.get("unit_id", "__stage__")
    stage_role = pending_stage_role(state)
    if state.get("stage") == "master-prd" and not state.get("inventory_approval"):
        source_roles = [item for item in state.get("stage_roles", []) if item.get("role") == "SOURCE_ANALYST"]
        if source_roles and all(item.get("status") in PASSING_STATUSES for item in source_roles):
            raise RuntimeContractError("SEMANTIC_INVENTORY_APPROVAL_REQUIRED")
    if stage_role is not None:
        if (
            state.get("stage") == "master-prd"
            and stage_role["role"] in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK", "DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION", "KNOWLEDGE_REGISTRAR", "ORACLE_STAGE"}
            and not state.get("inventory_approval")
        ):
            raise RuntimeContractError("SEMANTIC_INVENTORY_APPROVAL_REQUIRED")
        if stage_role["status"] == "WAITING_FOR_AGENT":
            raise RuntimeContractError(f"STAGE_ROLE_ALREADY_WAITING:{stage_role['role']}")
        if stage_role["status"] != "PENDING":
            raise RuntimeContractError(f"STAGE_ROLE_NOT_PREPARABLE:{stage_role['status']}")
        return "stage", stage_role, stage_role.get("unit_id", "__stage__")
    if not unit_id:
        if state.get("automation_policy", {}).get("continue_independent_units"):
            candidates = [
                item for item in state["units"].values()
                if item["status"] in {"PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
            ]
        else:
            candidates = [item for item in state["units"].values() if item["status"] not in PASSING_STATUSES]
        if not candidates:
            raise RuntimeContractError("NO_PENDING_UNIT")
        unit_id = candidates[0]["unit_id"]
    unit = get_unit(state, unit_id)
    if unit["status"] == "WAITING_FOR_AGENT":
        raise RuntimeContractError(f"UNIT_ALREADY_WAITING:{unit_id}")
    if unit["status"] in PASSING_STATUSES:
        raise RuntimeContractError(f"UNIT_ALREADY_COMPLETE:{unit_id}")
    if unit["status"] in {"BLOCKED", "DIAGNOSIS_REQUIRED", "FAILED", "TIMED_OUT"}:
        raise RuntimeContractError(f"UNIT_NOT_PREPARABLE:{unit['status']}")
    if not unit.get("next_role"):
        raise RuntimeContractError(f"UNIT_NEXT_ROLE_MISSING:{unit_id}")
    return "unit", unit, unit_id


def _settle_deterministic_registrar(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    profile: dict[str, Any],
    scope: str,
    target: dict[str, Any],
    request_unit_id: str,
) -> dict[str, Any] | None:
    """Settle an inherited Registrar projection locally or request a semantic Delta.

    A deterministic projection is legal only for downstream stages with a
    hash-valid parent Registry that already settled every current evidence ID.
    Runtime never invents a disposition: any drift or ambiguity leaves the role
    pending so the existing Agent Registrar path handles the Delta.
    """
    registrar_mode = profile.get("knowledge_registrar_mode")
    if (
        scope != "stage"
        or target.get("role") != "KNOWLEDGE_REGISTRAR"
        or registrar_mode not in {
            "deterministic-inherit-with-delta",
            "deterministic-master-with-delta",
        }
    ):
        return None
    context = _knowledge_context(state, request_unit_id)
    try:
        authorable = set(authorable_kinds(load_kind_catalog(skill_root), state["stage"]))
        if registrar_mode == "deterministic-master-with-delta":
            plan, projection = project_master_registry_plan(
                skill_root,
                request_unit_id,
                context,
                authorable,
            )
        else:
            plan, projection = project_inherited_registry_plan(
                skill_root,
                state["stage"],
                request_unit_id,
                context,
                authorable,
            )
    except RuntimeContractError as exc:
        detail = str(exc)
        if not detail.startswith("KNOWLEDGE_DELTA_REQUIRED:"):
            raise
        if target.get("deterministic_projection_delta") != detail:
            target["deterministic_projection_delta"] = detail
            record_event(state, "KNOWLEDGE_REGISTRAR_DELTA_REQUIRED", {
                "stage": state["stage"],
                "unit_id": request_unit_id,
                "reason": detail,
                "parent_registry_sha256": context.get("parent_registry_sha256"),
            })
        return None

    identity = {
        "session_id": state["session_id"],
        "stage": state["stage"],
        "unit_id": request_unit_id,
        "plan_sha256": sha256_value(plan),
        **projection,
    }
    receipt_id = f"KPR-{sha256_value(identity)[:20].upper()}"
    response = {
        "schema_version": 1,
        "request_id": f"DREG-{sha256_value(identity)[:24].upper()}",
        "role_instance_id": (
            f"ROLE-{state['stage'].upper()}-{request_unit_id.upper()}-"
            "KNOWLEDGE_REGISTRAR-DETERMINISTIC"
        ),
        "role": "KNOWLEDGE_REGISTRAR",
        "decision": "PASS",
        "semantic_change": False,
        "artifact": plan,
    }
    response_errors = validate_schema_file(
        response, skill_root / "schemas/execution/agent-response.schema.json"
    )
    if response_errors:
        raise RuntimeContractError(
            "DETERMINISTIC_REGISTRAR_RESPONSE_SCHEMA_INVALID:"
            + "|".join(response_errors)
        )
    response_path = (
        session_dir / "responses"
        / f"{request_unit_id}-KNOWLEDGE_REGISTRAR-DETERMINISTIC.json"
    )
    if response_path.exists() and read_json(response_path) != response:
        raise RuntimeContractError(
            f"DETERMINISTIC_REGISTRAR_RESPONSE_CONFLICT:{response_path.resolve()}"
        )
    atomic_write_json(response_path, response)
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "policy": projection["mode"],
        **identity,
        "response_path": str(response_path.resolve()),
        "response_sha256": sha256_file(response_path),
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    }
    receipt_path = (
        session_dir / "evidence" / "knowledge-projections" / f"{receipt_id}.json"
    )
    if receipt_path.exists() and read_json(receipt_path) != receipt:
        raise RuntimeContractError(
            f"DETERMINISTIC_REGISTRAR_RECEIPT_CONFLICT:{receipt_id}"
        )
    atomic_write_json(receipt_path, receipt)
    target["status"] = "PASS"
    target["agent_decision"] = "PASS"
    target["request_path"] = None
    target["response_path"] = str(response_path.resolve())
    target["deterministic_projection_receipt_path"] = str(receipt_path.resolve())
    target["deterministic_projection_receipt_sha256"] = sha256_file(receipt_path)
    target.pop("deterministic_projection_delta", None)
    record_event(state, "KNOWLEDGE_REGISTRAR_PROJECTED_DETERMINISTICALLY", {
        "stage": state["stage"],
        "unit_id": request_unit_id,
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": target["deterministic_projection_receipt_sha256"],
        "response_sha256": receipt["response_sha256"],
        "parent_registry_sha256": projection["parent_registry_sha256"],
        "projection_contract_sha256": projection["projection_contract_sha256"],
        "provider_model_calls": 0,
    })
    refresh_stage_status(state)
    return {
        "status": "PASS",
        "scope": "stage",
        "unit_id": request_unit_id,
        "role": "KNOWLEDGE_REGISTRAR",
        "deterministic": True,
        "response_path": str(response_path.resolve()),
        "receipt_path": str(receipt_path.resolve()),
        "provider_model_calls": 0,
        "model_calls_by_controller": 0,
    }


def prepare_request(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str | None = None,
    stage_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from runtime.code_execution import is_code_stage

    if is_code_stage(state.get("stage", "")) and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        raise RuntimeContractError("CODE_STAGE_REQUIRES_PREPARE_CODE")
    verify_upstream_handoffs(state)
    if state.get("missing_inputs"):
        raise RuntimeContractError(f"REQUIRED_INPUTS_MISSING:{','.join(state['missing_inputs'])}")
    if state.get("missing_semantic_handoffs"):
        raise RuntimeContractError(
            f"REQUIRED_SEMANTIC_HANDOFFS_MISSING:{','.join(state['missing_semantic_handoffs'])}"
        )
    if state.get("missing_inherited_kinds"):
        raise RuntimeContractError(
            f"INHERITED_KINDS_MISSING:{','.join(state['missing_inherited_kinds'])}"
        )
    profile = load_profile(skill_root, state["stage"])
    kind_catalog = load_kind_catalog(skill_root)
    scope, target, request_unit_id = _request_target(state, unit_id, stage_target)
    role = target["role"] if scope == "stage" else target["next_role"]
    deterministic = _settle_deterministic_registrar(
        skill_root,
        session_dir,
        state,
        profile,
        scope,
        target,
        request_unit_id,
    )
    if deterministic is not None:
        return deterministic
    if available_agent_slots(state) < 1:
        configured = state.get("max_concurrency", 3)
        waiting = waiting_agent_request_count(state)
        raise RuntimeContractError(f"CONCURRENCY_WINDOW_FULL:{waiting}/{configured}")
    attempt = int(target.get("attempt", 0)) + 1
    prompt, prompt_receipt = compile_prompt(skill_root, profile, role)
    semantic_scope = "CURRENT_L4_ONLY" if request_unit_id != "__stage__" else "STAGE"
    template, template_receipt = compile_template(
        skill_root, profile, semantic_scope=semantic_scope, role=role
    )
    request_id = f"REQ-{uuid.uuid4().hex.upper()}"
    shard_suffix = f"-{target['shard_id']}" if scope == "stage" and target.get("shard_id") else ""
    cycle_suffix = f"-CYCLE-{target['rework_cycle']}" if target.get("rework_cycle") else ""
    role_instance_id = f"ROLE-{state['stage'].upper()}-{request_unit_id.upper()}-{role}{shard_suffix}{cycle_suffix}-{attempt}"
    current_artifact = None
    if scope == "unit" and target.get("artifact_path"):
        current_artifact = read_json(Path(target["artifact_path"]))
        if sha256_value(current_artifact) != target.get("artifact_sha256"):
            raise RuntimeContractError(f"ARTIFACT_HASH_DRIFT:{request_unit_id}")
    request_findings = unresolved_findings(target) if scope == "unit" else list(target.get("findings", []))
    knowledge_context = _knowledge_context(state, request_unit_id) if request_unit_id != "__stage__" else {
        "unit_id": "__stage__",
        "facts": [],
        "objects": [],
        "standards": [],
        "expert_contracts": [],
        "parent_registry": None,
        "parent_registry_sha256": None,
        "source_baseline_sha256": None,
        "expert_contract_sha256": None,
        "standard_applicability_sha256": None,
    }
    knowledge_context, parent_registry_projection = _project_parent_registry_for_role(
        knowledge_context, role, profile
    )
    if (
        profile["stage"] == "master-prd"
        and role in {"AUTHOR", "AUTHOR_REWORK"}
    ):
        frozen_baseline = _frozen_author_semantic_baseline(knowledge_context)
        if frozen_baseline is None:
            raise RuntimeContractError("AUTHOR_FROZEN_EXPERT_BASELINE_REQUIRED")
        knowledge_context = json.loads(json.dumps(knowledge_context))
        knowledge_context["frozen_author_baseline"] = frozen_baseline
    if role == "AUTHOR_REWORK" and scope == "unit":
        normalized_findings, changes = canonicalize_findings(
            target.get("findings", []), current_artifact
        )
        if changes:
            target["findings"] = normalized_findings
            record_event(
                state,
                "ARTIFACT_POINTERS_NORMALIZED",
                {"unit_id": request_unit_id, "role": role, "changes": changes, "source": "persisted_findings"},
            )
        request_findings = unresolved_findings(target)
    if role == "DOMAIN_EXPERT_REWORK":
        expert_contracts = knowledge_context.get("expert_contracts", [])
        if len(expert_contracts) != 1:
            raise RuntimeContractError(
                f"DOMAIN_EXPERT_REWORK_SUBJECT_COUNT_INVALID:{len(expert_contracts)}"
            )
        current_artifact = expert_contracts[0]
        knowledge_context = json.loads(json.dumps(knowledge_context))
        knowledge_context["expert_contracts"] = []
        knowledge_context["expert_contract_in_current_artifact"] = True
    source_access = role == "SOURCE_ANALYST"
    source_partitioned = source_access and bool(target.get("shard_id"))
    effective_expected_units = (
        list(target.get("source_unit_ids", []))
        if source_partitioned
        else [request_unit_id]
        if request_unit_id != "__stage__"
        else list(state["units"])
    )
    input_payloads = _read_inputs(
        state,
        include_content=source_access,
        allowed_names=set(target.get("input_names", [])) if source_partitioned else None,
    )
    stage_context = (
        _stage_semantic_index(state)
        if role == "ORACLE_STAGE"
        else _stage_finalizer_context(state, role)
        if role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}
        else None
    )
    upstream_context = (
        _verified_upstream_unit_artifacts(state, request_unit_id, role)
        if request_unit_id != "__stage__" and state.get("upstream_handoffs")
        else []
    )
    stage_artifacts = _stage_artifacts(
        session_dir,
        state,
        request_unit_id,
        role,
        target.get("shard_id") if scope == "stage" else None,
    )
    context_policy = {
        "schema_version": 1,
        "raw_inputs": "FULL_CONTENT" if source_access else "AUDIT_MANIFEST_ONLY",
        "semantic_scope": (
            "SOURCE_PARTITION" if source_partitioned
            else "ALL_EXPECTED_UNITS" if source_access
            else "STAGE_INDEX_ONLY" if role == "ORACLE_STAGE"
            else "ACCEPTED_STAGE_ARTIFACTS" if role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}
            else "CURRENT_L4_ONLY"
        ),
        "unit_id": request_unit_id,
        "upstream_context": "NONE" if not upstream_context else "FORMAL_L4_ARTIFACTS",
        "stage_artifact_roles": [item["role"] for item in stage_artifacts],
        "forbid_unscoped_source_reuse": not source_access,
        "semantic_input_policy": state.get("semantic_input_policy", "FORMAL_HANDOFF_ONLY"),
        "source_unit_ids": knowledge_context.get("source_unit_ids", []),
        "parent_registry_projection": parent_registry_projection,
    }
    context_sizes, context_budget = _context_budget_receipt(
        skill_root, profile, role, prompt, template, input_payloads, knowledge_context, upstream_context,
        stage_context, stage_artifacts, current_artifact, request_findings,
    )
    if (
        profile["stage"] in {"userstory", "detailed-requirements", "webui", "technical-design"}
        and request_unit_id != "__stage__"
    ):
        request_external_ids = _current_l4_external_ids(
            request_unit_id,
            kind_catalog,
            state.get("external_elements", {}),
            knowledge_context,
            upstream_context,
            stage_artifacts,
            current_artifact,
        )
    else:
        request_external_ids, _ = _gate_trace_external_context(state)
    response_schema = _role_response_schema(
        skill_root,
        profile,
        role,
        request_id,
        role_instance_id,
        target.get("object_ids", []) if scope == "stage" else [],
        request_unit_id,
        effective_expected_units,
        input_payloads,
        request_findings,
        knowledge_context,
        current_artifact,
        request_external_ids or None,
        state.get("external_elements", {}),
    )
    if profile["stage"] == "master-prd" and role == "AUTHOR":
        frozen_object_model = knowledge_context["frozen_author_baseline"]["models"]["object_model"]
        object_schema = response_schema["properties"]["artifact"]["properties"]["object_model"]
        frozen_errors = validate_schema(frozen_object_model, object_schema, skill_root)
        if frozen_errors:
            raise RuntimeContractError(
                "AUTHOR_FROZEN_MODEL_SCHEMA_INCOMPATIBLE:"
                + "|".join(frozen_errors[:8])
            )
    required_finding_ids = (
        [item["finding_id"] for item in request_findings]
        if role in {"REVIEWER", "REVIEWER_REGRESSION", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"} and request_findings
        else []
    )
    review_finding_contract = (
        {
            "mode": "IDENTITY_KEYED_SLOTS_V1",
            "required_finding_ids": required_finding_ids,
            "existing_findings_field": "finding_reviews",
            "new_findings_field": "new_findings",
        }
        if required_finding_ids
        else None
    )
    review_subject = None
    if role in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        expert_contracts = knowledge_context.get("expert_contracts", [])
        if len(expert_contracts) != 1:
            raise RuntimeContractError(
                f"DOMAIN_ARCHITECT_REVIEW_SUBJECT_COUNT_INVALID:{len(expert_contracts)}"
            )
        expert_contract = expert_contracts[0]
        expected_objects = list(target.get("object_ids", []))
        if expert_contract.get("unit_id") != request_unit_id:
            raise RuntimeContractError("DOMAIN_ARCHITECT_REVIEW_SUBJECT_UNIT_MISMATCH")
        if expert_contract.get("object_ids") != expected_objects:
            raise RuntimeContractError("DOMAIN_ARCHITECT_REVIEW_SUBJECT_OBJECT_SET_MISMATCH")
        review_subject = {
            "kind": "DOMAIN_EXPERT_CONTRACT",
            "json_pointer": "/knowledge_context/expert_contracts/0",
            "subject_sha256": sha256_value(expert_contract),
            "collection_sha256": knowledge_context.get("expert_contract_sha256"),
            "unit_id": request_unit_id,
            "object_ids": expected_objects,
            "finding_pointer_namespace": "REVIEW_SUBJECT_ROOT",
            "current_artifact_required": False,
        }
    host_response_schema, host_schema_projection = build_host_response_contract(
        response_schema,
        required_finding_ids,
        author_sections=(
            list(profile["required_sections"])
            if role == "AUTHOR"
            and profile["stage"] in {
                "master-prd", "userstory", "detailed-requirements", "webui",
                "technical-design", "operations-manual",
            }
            else (
                list(profile["finalizer_required_sections"])
                if role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"} else None
            )
        ),
        compact_domain_expert=(role in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}),
    )
    _bind_structured_output_budget(context_sizes, context_budget, host_response_schema)
    author_chunk_plan = _master_author_chunk_plan(
        profile, role, knowledge_context,
        force_enable=bool(target.get("force_author_chunking")),
    )
    reissue_context = target.get("pending_reissue_context")
    if reissue_context:
        receipt_path = Path(str(reissue_context.get("receipt_path", "")))
        if not receipt_path.is_file() or sha256_file(receipt_path) != reissue_context.get("receipt_sha256"):
            raise RuntimeContractError("REISSUE_CORRECTION_RECEIPT_HASH_DRIFT")
        if sha256_value(reissue_context.get("base_response")) != reissue_context.get("base_response_value_sha256"):
            raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_VALUE_DRIFT")
    rework_receipt = None
    if scope == "unit" and role == "REVIEWER_REGRESSION" and target.get("rework_count", 0):
        receipt_path = (
            session_dir / "evidence"
            / f"{request_unit_id}-rework-{target['rework_count']}.json"
        )
        if receipt_path.is_file():
            receipt = read_json(receipt_path)
            if current_artifact is not None and receipt.get("after_sha256") != sha256_value(current_artifact):
                raise RuntimeContractError("REWORK_RECEIPT_CANDIDATE_HASH_MISMATCH")
            rework_receipt = {
                "path": str(receipt_path.resolve()),
                "sha256": sha256_file(receipt_path),
                "receipt": receipt,
            }
    request = {
        "schema_version": 1,
        "request_id": request_id,
        "role_instance_id": role_instance_id,
        "stage": state["stage"],
        "unit_id": request_unit_id,
        "expected_units": effective_expected_units,
        "all_expected_units": list(state["units"]),
        "role": role,
        "role_flow": state["role_flow"],
        "knowledge_review_flow": state.get("knowledge_review_flow", "expert-reviewer"),
        "max_reworks": state["max_reworks"],
        "author_gate_rework_limit": _author_gate_rework_limit(state),
        "knowledge_max_reworks": _knowledge_rework_limit(state),
        "max_concurrency": state.get("max_concurrency", 3),
        "quality_debt_mode": state.get("quality_debt_mode", "manual"),
        "completion_policy": state.get("completion_policy", "strict"),
        "model_interaction_budget": (
            0
            if reissue_context
            and reissue_context.get("recovery_source") == "ACCEPTED_AUTHOR_GATE_HARD_BLOCK"
            else len(author_chunk_plan["parts"]) if author_chunk_plan else 1
        ),
        "author_chunk_plan": author_chunk_plan,
        "tool_call_budget": 0,
        "prompt": prompt,
        "prompt_receipt": prompt_receipt,
        "template": template,
        "template_receipt": template_receipt,
        "quality_contract": profile["quality_contract"],
        "required_sections": profile["required_sections"],
        "required_subsections": profile.get("required_subsections", {}),
        "finalizer_required_sections": profile.get("finalizer_required_sections", []),
        "required_kinds": profile["required_kinds"],
        "kind_policy": profile["kind_policy"],
        "kind_contract": {
            kind: kind_catalog["kinds"][kind]
            for kind in sorted(
                set(profile["kind_policy"]["stage_required"])
                | set(profile["kind_policy"]["unit_required"])
                | set(profile["kind_policy"]["inherited_required"])
                | set(profile["kind_policy"]["conditional"])
                | set(profile["kind_policy"]["governance"])
            )
        },
        "kind_catalog_sha256": kind_catalog["catalog_sha256"],
        "inputs": input_payloads,
        "stage_artifacts": stage_artifacts,
        "stage_context": stage_context,
        "upstream_context": upstream_context,
        "context_policy": context_policy,
        "context_sizes": context_sizes,
        "context_budget_bytes": context_budget,
        "knowledge_context": knowledge_context,
        "required_source_attributes": (
            {
                item.get("object_id"): [
                    dict(attribute)
                    for attribute in item.get("source_attributes", [])
                ]
                for item in (knowledge_context or {}).get("objects", [])
                if item.get("object_id")
            }
            if role in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}
            else {},
        ),
        "object_ids": target.get("object_ids", []) if scope == "stage" else [],
        "shard_id": target.get("shard_id") if scope == "stage" else None,
        "current_artifact": current_artifact,
        "rework_receipt": rework_receipt,
        "review_subject": review_subject,
        "findings": request_findings,
        "review_finding_contract": review_finding_contract,
        "artifact_pointer_contract": (
            {
                "namespace": "REVIEW_SUBJECT_ROOT",
                "candidate_request_field": "review_subject.json_pointer",
                "canonical_examples": ["/object_reviews/0", "/object_reviews/0/candidates/0", "/reconciliation"],
                "forbidden_request_roots": ["/inputs", "/stage_artifacts", "/current_artifact", "/document"],
            }
            if role in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}
            else {
                "namespace": "ARTIFACT_ROOT",
                "candidate_request_field": "current_artifact",
                "canonical_examples": ["/document", "/sections", "/semantic_manifest"],
                "forbidden_request_roots": ["/inputs", "/stage_artifacts"],
            }
        ),
        "response_schema": response_schema,
        "host_response_schema": host_response_schema,
        "host_schema_projection": host_schema_projection,
        "reissue_context": json.loads(json.dumps(reissue_context)) if reissue_context else None,
    }
    stable_prefix = {
        "stage": request["stage"],
        "unit_id": request["unit_id"],
        "expected_units": request["expected_units"],
        "role": request["role"],
        "role_flow": request["role_flow"],
        "knowledge_review_flow": request["knowledge_review_flow"],
        "max_reworks": request["max_reworks"],
        "knowledge_max_reworks": request["knowledge_max_reworks"],
        "max_concurrency": request["max_concurrency"],
        "prompt": request["prompt"],
        "template": request["template"],
        "prompt_receipt": request["prompt_receipt"],
        "template_receipt": request["template_receipt"],
        "quality_contract": request["quality_contract"],
        "quality_debt_mode": request["quality_debt_mode"],
        "completion_policy": request["completion_policy"],
        "required_sections": request["required_sections"],
        "required_subsections": request["required_subsections"],
        "required_kinds": request["required_kinds"],
        "kind_policy": request["kind_policy"],
        "kind_contract": request["kind_contract"],
        "kind_catalog_sha256": request["kind_catalog_sha256"],
        "response_schema": request["response_schema"],
        "host_response_schema": request["host_response_schema"],
        "host_schema_projection": request["host_schema_projection"],
        "required_source_attributes": request["required_source_attributes"],
        "review_finding_contract": request["review_finding_contract"],
        "review_subject": request["review_subject"],
        "reissue_context": request["reissue_context"],
        "knowledge_context_sha256": sha256_value(request["knowledge_context"]),
        "upstream_context_sha256": sha256_value(request["upstream_context"]),
        "stage_context_sha256": sha256_value(request["stage_context"]),
        "context_policy": request["context_policy"],
        "input_hashes": [{"name": item["name"], "sha256": item["sha256"]} for item in request["inputs"]],
    }
    request["prompt_cache_key"] = sha256_value(stable_prefix)
    request["input_fingerprint"] = sha256_value({key: value for key, value in request.items() if key != "input_fingerprint"})
    _validate_request_context_contract(request)
    request_schema = skill_root / "schemas/execution/agent-request.schema.json"
    errors = validate_schema_file(request, request_schema)
    if errors:
        raise RuntimeContractError(f"REQUEST_SCHEMA_INVALID:{'|'.join(errors)}")
    file_scope = request_unit_id + (f"-{target['shard_id']}" if scope == "stage" and target.get("shard_id") else "")
    request_path = session_dir / "requests" / f"{file_scope}-{role}{cycle_suffix}-{attempt}.json"
    if request_path.exists():
        raise RuntimeContractError(f"REQUEST_PATH_COLLISION:{request_path.resolve()}")
    atomic_write_json(request_path, request)
    target["attempt"] = attempt
    target["status"] = "WAITING_FOR_AGENT"
    target["request_path"] = str(request_path.resolve())
    record_event(
        state,
        "AGENT_REQUEST_READY",
        {
            "scope": scope,
            "unit_id": request_unit_id,
            "role": role,
            "request_id": request_id,
            "request_path": str(request_path.resolve()),
            "reissue_correction_receipt_id": (
                reissue_context.get("receipt_id") if reissue_context else None
            ),
        },
    )
    return {
        "status": "WAITING_FOR_AGENT",
        "scope": scope,
        "unit_id": request_unit_id,
        "role": role,
        "request_id": request_id,
        "request_path": str(request_path.resolve()),
        "model_calls_by_controller": 0,
    }


def prepare_batch(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    limit: int | None = None,
) -> dict[str, Any]:
    configured = state.get("max_concurrency", 3)
    requested = configured if limit is None else limit
    if isinstance(requested, bool) or not isinstance(requested, int) or not 1 <= requested <= configured:
        raise RuntimeContractError(f"BATCH_LIMIT_MUST_BE_1_TO_SESSION_MAX:{configured}")
    waiting = waiting_agent_request_count(state)
    capacity = requested - waiting
    if capacity < 1:
        deterministic_settlements: list[dict[str, Any]] = []
        profile = load_profile(skill_root, state["stage"])
        for item in ready_stage_roles(state):
            scope = "stage"
            result = _settle_deterministic_registrar(
                skill_root,
                session_dir,
                state,
                profile,
                scope,
                item,
                item.get("unit_id", "__stage__"),
            )
            if result is not None:
                deterministic_settlements.append(result)
        if deterministic_settlements:
            return {
                "status": "PASS",
                "batch_size": 0,
                "requests": [],
                "completion_barrier": [],
                "deterministic_settlements": deterministic_settlements,
                "controller_model_calls": 0,
            }
        raise RuntimeContractError(f"CONCURRENCY_WINDOW_FULL:{waiting}/{requested}")
    requests: list[dict[str, Any]] = []
    deterministic_settlements: list[dict[str, Any]] = []
    while not requests:
        stage_frontier = ready_stage_roles(state)
        if stage_frontier:
            progressed = False
            for item in stage_frontier:
                if len(requests) >= capacity:
                    break
                prepared = prepare_request(
                    skill_root, session_dir, state, stage_target=item
                )
                if prepared["status"] == "WAITING_FOR_AGENT":
                    requests.append(prepared)
                else:
                    deterministic_settlements.append(prepared)
                    progressed = True
            if requests:
                break
            if progressed:
                continue
            raise RuntimeContractError("NO_READY_STAGE_ROLE_FRONTIER")
        if pending_stage_role(state) is not None:
            raise RuntimeContractError("NO_READY_STAGE_ROLE_FRONTIER")
        ready_statuses = {"PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
        ready_units = [
            unit["unit_id"]
            for unit in state["units"].values()
            if unit["status"] in ready_statuses
        ][:capacity]
        if not ready_units:
            if deterministic_settlements:
                break
            raise RuntimeContractError("NO_READY_WORK_FOR_BATCH")
        requests = [
            prepare_request(skill_root, session_dir, state, unit_id)
            for unit_id in ready_units
        ]
    return {
        "status": "WAITING_FOR_AGENT" if requests else "PASS",
        "batch_size": len(requests),
        "requests": requests,
        "completion_barrier": [item["request_id"] for item in requests],
        "deterministic_settlements": deterministic_settlements,
        "controller_model_calls": 0,
    }


def _find_target(state: dict[str, Any], request: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    for item in state["stage_roles"]:
        if item.get("request_path") and Path(item["request_path"]) == Path(request["_path"]):
            return "stage", item
    if request["unit_id"] == "__stage__":
        raise RuntimeContractError("STAGE_REQUEST_NOT_CURRENT")
    unit = get_unit(state, request["unit_id"])
    if not unit.get("request_path") or Path(unit["request_path"]) != Path(request["_path"]):
        raise RuntimeContractError("UNIT_REQUEST_NOT_CURRENT")
    return "unit", unit


def _validate_response_identity(response: dict[str, Any], request: dict[str, Any]) -> None:
    for key in ("request_id", "role_instance_id", "role"):
        if response.get(key) != request.get(key):
            raise RuntimeContractError(f"RESPONSE_IDENTITY_MISMATCH:{key}")
    expected_change = request["role"] in {"AUTHOR_REWORK", "DOMAIN_EXPERT_REWORK"}
    if response.get("semantic_change") is not expected_change:
        raise RuntimeContractError("RESPONSE_SEMANTIC_CHANGE_MISMATCH")
    metrics = response.get("metrics")
    if metrics is not None:
        if metrics.get("provider_calls") not in {None, request.get("model_interaction_budget", 1)}:
            raise RuntimeContractError("ROLE_PROVIDER_CALL_BUDGET_EXCEEDED")
        if metrics.get("tool_calls") not in {None, 0}:
            raise RuntimeContractError("ROLE_TOOL_CALL_BUDGET_EXCEEDED")
        for key in ("input_tokens", "output_tokens", "duration_ms"):
            value = metrics.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise RuntimeContractError(f"ROLE_METRIC_INVALID:{key}")


def _pointer_tokens(pointer: str) -> list[str]:
    if not isinstance(pointer, str) or not pointer.startswith("/") or pointer == "/":
        raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_INVALID:{pointer}")
    return [token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")]


def _replace_pointer(document: Any, pointer: str, expected_before: Any, replacement: Any) -> None:
    tokens = _pointer_tokens(pointer)
    current = document
    for token in tokens[:-1]:
        if isinstance(current, list) and token.isdigit() and int(token) < len(current):
            current = current[int(token)]
        elif isinstance(current, dict) and token in current:
            current = current[token]
        else:
            raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_NOT_FOUND:{pointer}")
    final = tokens[-1]
    if isinstance(current, list) and final.isdigit() and int(final) < len(current):
        index = int(final)
        actual = current[index]
        if actual != expected_before:
            raise RuntimeContractError(f"REISSUE_CORRECTION_BEFORE_MISMATCH:{pointer}")
        current[index] = json.loads(json.dumps(replacement))
    elif isinstance(current, dict) and final in current:
        actual = current[final]
        if actual != expected_before:
            raise RuntimeContractError(f"REISSUE_CORRECTION_BEFORE_MISMATCH:{pointer}")
        current[final] = json.loads(json.dumps(replacement))
    else:
        raise RuntimeContractError(f"REISSUE_CORRECTION_POINTER_NOT_FOUND:{pointer}")


def _first_difference(expected: Any, actual: Any, pointer: str = "") -> str:
    if type(expected) is not type(actual):
        return pointer or "/"
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            child = f"{pointer}/{str(key).replace('~', '~0').replace('/', '~1')}"
            if key not in expected or key not in actual:
                return child
            difference = _first_difference(expected[key], actual[key], child)
            if difference:
                return difference
        return ""
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return pointer or "/"
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual, strict=True)):
            difference = _first_difference(expected_item, actual_item, f"{pointer}/{index}")
            if difference:
                return difference
        return ""
    return "" if expected == actual else (pointer or "/")


def _validate_exact_reissue_response(request: dict[str, Any], response: dict[str, Any]) -> None:
    context = request.get("reissue_context")
    if context is None:
        return
    if context.get("mode") != "EXACT_RESPONSE_PATCH_V1" or context.get("preserve_all_other_response_fields") is not True:
        raise RuntimeContractError("REISSUE_CORRECTION_CONTEXT_INVALID")
    receipt_path = Path(str(context.get("receipt_path", "")))
    if not receipt_path.is_file() or sha256_file(receipt_path) != context.get("receipt_sha256"):
        raise RuntimeContractError("REISSUE_CORRECTION_RECEIPT_HASH_DRIFT")
    base_response = context.get("base_response")
    if not isinstance(base_response, dict) or sha256_value(base_response) != context.get("base_response_value_sha256"):
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_VALUE_DRIFT")
    expected = json.loads(json.dumps(base_response))
    for change in context.get("allowed_changes", []):
        _replace_pointer(expected, change["json_pointer"], change.get("before"), change.get("after"))
    expected["request_id"] = request["request_id"]
    expected["role_instance_id"] = request["role_instance_id"]
    expected.pop("metrics", None)
    actual = json.loads(json.dumps(response))
    actual.pop("metrics", None)
    difference = _first_difference(expected, actual)
    if difference:
        raise RuntimeContractError(f"REISSUE_UNAUTHORIZED_RESPONSE_DRIFT:{difference}")


def _validate_findings(skill_root: Path, findings: list[dict[str, Any]]) -> None:
    schema = skill_root / "schemas/review/finding.schema.json"
    ids: set[str] = set()
    for finding in findings:
        errors = validate_schema_file(finding, schema)
        if errors:
            raise RuntimeContractError(f"FINDING_SCHEMA_INVALID:{'|'.join(errors)}")
        if finding["finding_id"] in ids:
            raise RuntimeContractError(f"FINDING_ID_DUPLICATE:{finding['finding_id']}")
        ids.add(finding["finding_id"])


def _validate_stage_role_payload(skill_root: Path, request: dict[str, Any], response: dict[str, Any]) -> None:
    artifact = response.get("artifact")
    if not isinstance(artifact, dict):
        raise RuntimeContractError("STAGE_ROLE_ARTIFACT_REQUIRED")
    if request["role"] == "SOURCE_ANALYST":
        schema_errors = validate_schema_file(artifact, skill_root / "schemas/semantic/source-inventory.schema.json")
        if schema_errors:
            raise RuntimeContractError(f"SOURCE_INVENTORY_SCHEMA_INVALID:{'|'.join(schema_errors)}")
        validate_source_inventory(artifact, request["expected_units"], request.get("inputs", []))
    if request["role"] in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"}:
        schema_errors = validate_schema_file(artifact, skill_root / "schemas/semantic/domain-expert-contract.schema.json")
        if schema_errors:
            raise RuntimeContractError(f"DOMAIN_EXPERT_SCHEMA_INVALID:{'|'.join(schema_errors)}")
        validate_expert_contract(
            artifact,
            request["unit_id"],
            request["object_ids"],
            request.get("knowledge_context", {}),
        )
    if request["role"] in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        _validate_findings(skill_root, response.get("findings", []))
        _validate_review_payload({"findings": request.get("findings", [])}, response)
        if response["decision"] not in {"PASS", "PASS_WITH_DEBT", "REWORK_REQUIRED", "BLOCKED"}:
            raise RuntimeContractError("DOMAIN_ARCHITECT_REVIEW_DECISION_INVALID")
    elif request["role"] == "KNOWLEDGE_REGISTRAR":
        validate_registry_plan(
            artifact,
            request["stage"],
            request["unit_id"],
            request.get("knowledge_context", {}),
            set(authorable_kinds(load_kind_catalog(skill_root), request["stage"])),
        )
    elif request["role"] == "ORACLE_STAGE":
        expectations = artifact.get("expectations")
        if not isinstance(expectations, list):
            raise RuntimeContractError("ORACLE_EXPECTATIONS_REQUIRED")
        required_sections = request.get("required_sections", [])
        seen: set[str] = set()
        for expectation in expectations:
            if not isinstance(expectation, dict):
                raise RuntimeContractError("ORACLE_EXPECTATION_OBJECT_REQUIRED")
            pointer = expectation.get("json_pointer")
            expected = expectation.get("expected")
            if not isinstance(pointer, str):
                raise RuntimeContractError("ORACLE_EXPECTATION_POINTER_REQUIRED")
            if pointer in seen:
                raise RuntimeContractError(f"ORACLE_EXPECTATION_POINTER_DUPLICATE:{pointer}")
            seen.add(pointer)
            if pointer == "/sections":
                if not isinstance(expected, list):
                    raise RuntimeContractError(f"ORACLE_EXPECTATION_POINTER_TYPE_MISMATCH:{pointer}:array")
                if expected != required_sections:
                    raise RuntimeContractError(f"ORACLE_EXPECTATION_VALUE_MISMATCH:{pointer}")
                continue
            match = re.fullmatch(r"/sections/(\d+)", pointer)
            if match is None:
                raise RuntimeContractError(f"ORACLE_EXPECTATION_POINTER_INVALID:{pointer}")
            if not isinstance(expected, str):
                raise RuntimeContractError(f"ORACLE_EXPECTATION_POINTER_TYPE_MISMATCH:{pointer}:string")
            index = int(match.group(1))
            if index >= len(required_sections) or expected != required_sections[index]:
                raise RuntimeContractError(f"ORACLE_EXPECTATION_VALUE_MISMATCH:{pointer}")
    elif request["role"] in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}:
        if request["role"] == "MASTER_PRD_FINALIZER" and request.get("stage") != "master-prd":
            raise RuntimeContractError("MASTER_PRD_FINALIZER_STAGE_INVALID")
        if request["role"] == "STAGE_FINALIZER" and request.get("stage") == "master-prd":
            raise RuntimeContractError("STAGE_FINALIZER_MASTER_PRD_FORBIDDEN")
        sections = request.get("finalizer_required_sections", [])
        if artifact.get("sections") != sections:
            raise RuntimeContractError("STAGE_FINALIZER_SECTIONS_MISMATCH")
        document = artifact.get("document")
        if not isinstance(document, str) or len(document.strip()) < 600:
            raise RuntimeContractError("STAGE_FINALIZER_DOCUMENT_TOO_SHORT")
        headings = [
            match.group(1).strip()
            for line in document.splitlines()
            if (match := re.fullmatch(r"##\s+(.+?)\s*", line.strip()))
        ]
        if headings != sections:
            raise RuntimeContractError("STAGE_FINALIZER_HEADINGS_MISMATCH")
        heading_blocks = _markdown_heading_blocks(document)
        minimum = request.get("quality_contract", {}).get(
            "minimum_finalizer_section_chars", 40
        )
        for section in sections:
            matches = [
                item for item in heading_blocks
                if item["level"] == 2 and item["title"] == section
            ]
            if len(matches) != 1:
                raise RuntimeContractError(
                    f"STAGE_FINALIZER_SECTION_CARDINALITY_INVALID:{section}:{len(matches)}"
                )
            if len(matches[0]["body"]) < minimum:
                raise RuntimeContractError(
                    f"STAGE_FINALIZER_SECTION_CONTENT_TOO_SHORT:{section}:{minimum}"
                )
        if request["role"] == "MASTER_PRD_FINALIZER":
            forbidden = {"产品操作说明", "页面功能与交互", "操作按钮明细"}
            all_headings = {
                match.group(1).strip()
                for line in document.splitlines()
                if (match := re.fullmatch(r"#{1,6}\s+(.+?)\s*", line.strip()))
            }
            conflicts = sorted(forbidden & all_headings)
            if conflicts:
                raise RuntimeContractError(
                    "MASTER_PRD_FINALIZER_FORBIDDEN_HEADING:" + ",".join(conflicts)
                )
    elif request["role"] not in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"} and response["decision"] not in {"ACCEPTED", "PASS"}:
        raise RuntimeContractError("STAGE_ROLE_DECISION_INVALID")


def _new_domain_rework_role(
    role: str,
    unit_id: str,
    object_ids: list[str],
    cycle: int,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "role": role,
        "unit_id": unit_id,
        "shard_id": None,
        "object_ids": list(object_ids),
        "rework_cycle": cycle,
        "findings": json.loads(json.dumps(findings)),
        "status": "PENDING",
        "attempt": 0,
        "request_path": None,
        "response_path": None,
        "debt": [],
    }


def _completed_domain_rework_cycles(state: dict[str, Any], unit_id: str) -> int:
    return sum(
        1
        for item in state.get("stage_roles", [])
        if item.get("role") == "DOMAIN_EXPERT_REWORK"
        and item.get("unit_id") == unit_id
        and item.get("status") in PASSING_STATUSES
    )


def _knowledge_rework_limit(state: dict[str, Any]) -> int:
    """Keep the knowledge-review budget independent from the AUTHOR topology.

    Legacy sessions did not persist ``knowledge_max_reworks``.  Their frozen
    ``max_reworks`` value remains the compatibility fallback, so loading a
    historical session never invents a new retry budget.
    """
    return state.get("knowledge_max_reworks", state.get("max_reworks", 0))


def _knowledge_review_boundary_debt_resolution(
    state: dict[str, Any], response: dict[str, Any], rework_exhausted: bool
) -> str | None:
    if not rework_exhausted or state.get("completion_policy", "strict") != "pass-or-debt":
        return None
    findings = [
        item for item in response.get("findings", [])
        if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    ]
    if not findings or any(item.get("severity") == "P0" for item in findings):
        return None
    return "AUTO_ACCEPT_KNOWLEDGE_FINDINGS_AT_FLOW_BOUNDARY"


def _project_open_reconciliation_debt_candidates(
    request: dict[str, Any], response: dict[str, Any]
) -> list[str] | None:
    """Return the bounded PROJECT_OPEN candidates eligible for automatic debt.

    This deliberately recognizes only a bookkeeping mismatch: every open
    Finding must point to one or more PROJECT_OPEN candidate dispositions and
    the reconciliation ledger, with no P0 Finding and no additional semantic
    pointer. Business, compliance, architecture, safety, schema and acceptance
    defects therefore remain on the normal diagnosis path.
    """
    if request.get("role") != "DOMAIN_ARCHITECT_REVIEWER_REGRESSION":
        return None
    if response.get("decision") != "REWORK_REQUIRED":
        return None
    findings = [
        item for item in response.get("findings", [])
        if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    ]
    if not findings or any(item.get("severity") == "P0" for item in findings):
        return None
    contracts = request.get("knowledge_context", {}).get("expert_contracts", [])
    if len(contracts) != 1:
        return None
    contract = contracts[0]
    unresolved = set(contract.get("reconciliation", {}).get("unresolved_candidate_ids", []))
    candidates_by_pointer: dict[str, dict[str, Any]] = {}
    for review_index, review in enumerate(contract.get("object_reviews", [])):
        for candidate_index, candidate in enumerate(review.get("candidates", [])):
            candidates_by_pointer[
                f"/object_reviews/{review_index}/candidates/{candidate_index}/disposition"
            ] = candidate

    eligible_ids: set[str] = set()
    for finding in findings:
        pointers = finding.get("json_pointers", [])
        candidate_pointers = [pointer for pointer in pointers if pointer in candidates_by_pointer]
        reconciliation_pointers = [
            pointer for pointer in pointers
            if pointer == "/reconciliation" or pointer.startswith("/reconciliation/")
        ]
        if (
            not candidate_pointers
            or not reconciliation_pointers
            or len(candidate_pointers) + len(reconciliation_pointers) != len(pointers)
        ):
            return None
        stable_ids = set(finding.get("stable_ids", []))
        for pointer in candidate_pointers:
            candidate = candidates_by_pointer[pointer]
            candidate_id = candidate.get("candidate_id")
            if (
                not isinstance(candidate_id, str)
                or candidate.get("disposition") != "PROJECT_OPEN"
                or candidate_id not in stable_ids
            ):
                return None
            if candidate_id not in unresolved:
                eligible_ids.add(candidate_id)
    return sorted(eligible_ids) or None


def _route_domain_review_rework(
    state: dict[str, Any], target: dict[str, Any], response: dict[str, Any]
) -> str:
    findings = response.get("findings", [])
    if not [item for item in findings if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}]:
        raise RuntimeContractError("REWORK_REQUIRES_OPEN_FINDINGS")
    completed_cycles = _completed_domain_rework_cycles(state, target["unit_id"])
    knowledge_limit = _knowledge_rework_limit(state)
    if completed_cycles >= knowledge_limit:
        target["status"] = "DIAGNOSIS_REQUIRED"
        target["findings"] = json.loads(json.dumps(findings))
        state["status"] = "DIAGNOSIS_REQUIRED"
        record_event(
            state,
            "DOMAIN_EXPERT_REWORK_EXHAUSTED",
            {
                "unit_id": target["unit_id"],
                "completed_cycles": completed_cycles,
                "knowledge_max_reworks": knowledge_limit,
            },
        )
        return "DIAGNOSIS_REQUIRED"
    cycle = completed_cycles + 1
    target["status"] = "REWORK_ROUTED"
    target["findings"] = json.loads(json.dumps(findings))
    insertion = state["stage_roles"].index(target) + 1
    roles = [
        _new_domain_rework_role("DOMAIN_EXPERT_REWORK", target["unit_id"], target["object_ids"], cycle, findings),
        _new_domain_rework_role("DOMAIN_ARCHITECT_REVIEWER_REGRESSION", target["unit_id"], target["object_ids"], cycle, findings),
    ]
    state["stage_roles"][insertion:insertion] = roles
    state["status"] = "RUNNING"
    record_event(
        state,
        "DOMAIN_EXPERT_REWORK_ROUTED",
        {"unit_id": target["unit_id"], "cycle": cycle, "finding_ids": [item["finding_id"] for item in findings]},
    )
    return "DOMAIN_EXPERT_REWORK_PENDING"


def route_existing_domain_review_rework(
    state: dict[str, Any], role: str, unit_id: str, reason: str
) -> dict[str, Any]:
    """Resume a legitimately accepted REWORK_REQUIRED review from an older router.

    The original Request and Response remain immutable.  This only replaces the
    obsolete BLOCKED controller projection with the now-supported bounded route.
    """
    if role not in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        raise RuntimeContractError(f"DOMAIN_REWORK_ROUTE_ROLE_INVALID:{role}")
    if not reason.strip():
        raise RuntimeContractError("DOMAIN_REWORK_ROUTE_REASON_REQUIRED")
    matches = [
        item
        for item in state.get("stage_roles", [])
        if item.get("role") == role and item.get("unit_id") == unit_id and item.get("status") == "BLOCKED"
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"DOMAIN_REWORK_ROUTE_TARGET_NOT_UNIQUE:{role}:{unit_id}")
    target = matches[0]
    response_path = Path(target.get("response_path") or "")
    if not response_path.is_file():
        raise RuntimeContractError("DOMAIN_REWORK_ROUTE_RESPONSE_MISSING")
    response = read_json(response_path)
    if response.get("decision") != "REWORK_REQUIRED":
        raise RuntimeContractError(f"DOMAIN_REWORK_ROUTE_DECISION_INVALID:{response.get('decision')}")
    status = _route_domain_review_rework(state, target, response)
    record_event(
        state,
        "LEGACY_DOMAIN_REVIEW_BLOCK_PROJECTION_REPAIRED",
        {"role": role, "unit_id": unit_id, "response_path": str(response_path.resolve()), "reason": reason},
    )
    return {"status": status, "role": role, "unit_id": unit_id, "controller_model_calls": 0}


def settle_existing_domain_review_diagnosis(
    session_dir: Path, state: dict[str, Any], unit_id: str, reason: str
) -> dict[str, Any]:
    """Project an accepted, non-P0 legacy knowledge diagnosis to bounded debt.

    The provider Request/Response and every Finding stay immutable.  The
    settlement receipt binds their hashes and records only the Runtime status
    projection authorized by ``completion_policy=pass-or-debt``.
    """
    if not reason.strip():
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_REASON_REQUIRED")
    if state.get("completion_policy", "strict") != "pass-or-debt":
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_PASS_OR_DEBT_REQUIRED")
    matches = [
        item for item in state.get("stage_roles", [])
        if item.get("unit_id") == unit_id
        and item.get("role") in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}
        and item.get("status") == "DIAGNOSIS_REQUIRED"
    ]
    if len(matches) != 1:
        raise RuntimeContractError(
            f"KNOWLEDGE_DIAGNOSIS_SETTLEMENT_TARGET_NOT_UNIQUE:{unit_id}:{len(matches)}"
        )
    target = matches[0]
    request_path = Path(str(target.get("request_path", "")))
    response_path = Path(str(target.get("response_path", "")))
    if not request_path.is_file() or not response_path.is_file():
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_EVIDENCE_MISSING")
    request = read_json(request_path)
    response = read_json(response_path)
    if request.get("request_id") != response.get("request_id"):
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_IDENTITY_MISMATCH")
    if response.get("decision") != "REWORK_REQUIRED":
        raise RuntimeContractError(
            f"KNOWLEDGE_DIAGNOSIS_SETTLEMENT_DECISION_INVALID:{response.get('decision')}"
        )
    findings = [
        item for item in response.get("findings", [])
        if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    ]
    if not findings:
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_OPEN_FINDINGS_REQUIRED")
    if any(item.get("severity") == "P0" for item in findings):
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_P0_FORBIDDEN")
    completed_cycles = _completed_domain_rework_cycles(state, unit_id)
    knowledge_limit = _knowledge_rework_limit(state)
    if completed_cycles < knowledge_limit:
        raise RuntimeContractError("KNOWLEDGE_DIAGNOSIS_SETTLEMENT_REWORK_NOT_EXHAUSTED")

    old_state_sha = sha256_value(state)
    identity = {
        "session_id": state["session_id"],
        "stage": state["stage"],
        "unit_id": unit_id,
        "role": target["role"],
        "request_id": request["request_id"],
        "response_sha256": sha256_file(response_path),
        "old_state_sha256": old_state_sha,
        "resolution": "LEGACY_KNOWLEDGE_FLOW_BOUNDARY_DEBT",
    }
    receipt_id = f"KDS-{sha256_value(identity)[:16].upper()}"
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        **identity,
        "request_path": str(request_path.resolve()),
        "request_sha256": sha256_file(request_path),
        "response_path": str(response_path.resolve()),
        "finding_ids": [item["finding_id"] for item in findings],
        "findings_sha256": sha256_value(findings),
        "completion_policy": state["completion_policy"],
        "completed_rework_cycles": completed_cycles,
        "knowledge_max_reworks": knowledge_limit,
        "reason": reason,
    }
    receipt_path = (
        session_dir.resolve() / "evidence" / "knowledge-diagnosis-settlements" / f"{receipt_id}.json"
    )
    if receipt_path.exists() and read_json(receipt_path) != receipt:
        raise RuntimeContractError(f"KNOWLEDGE_DIAGNOSIS_SETTLEMENT_RECEIPT_CONFLICT:{receipt_id}")
    atomic_write_json(receipt_path, receipt)

    debt = _reviewer_debt_record(
        state,
        request,
        response,
        response_path,
        "stage",
        "LEGACY_KNOWLEDGE_FLOW_BOUNDARY_DEBT",
    )
    debt.update({
        "settlement_receipt_id": receipt_id,
        "settlement_receipt_path": str(receipt_path.resolve()),
        "settlement_receipt_sha256": sha256_file(receipt_path),
    })
    target.setdefault("debt", []).append(debt)
    state.setdefault("stage_debt", []).append(debt)
    target["status"] = "PASS_WITH_DEBT"
    state["last_error"] = None
    if any(item.get("status") == "BLOCKED" for item in state.get("stage_roles", [])):
        state["status"] = "BLOCKED"
    elif any(item.get("status") == "DIAGNOSIS_REQUIRED" for item in state.get("stage_roles", [])):
        state["status"] = "DIAGNOSIS_REQUIRED"
    else:
        state["status"] = "RUNNING"
    record_event(state, "LEGACY_KNOWLEDGE_DIAGNOSIS_SETTLED_AS_DEBT", {
        "unit_id": unit_id,
        "role": target["role"],
        "debt_id": debt["debt_id"],
        "receipt_id": receipt_id,
        "receipt_sha256": debt["settlement_receipt_sha256"],
        "finding_ids": debt["finding_ids"],
    })
    return {
        "status": "PASS_WITH_DEBT",
        "unit_id": unit_id,
        "role": target["role"],
        "debt_id": debt["debt_id"],
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": debt["settlement_receipt_sha256"],
        "controller_model_calls": 0,
    }


def _registry_debt_finding_ids(findings: list[dict[str, Any]]) -> set[str]:
    codes = ("EXPERT_CANDIDATE_OPEN", "KNOWLEDGE_ASSERTION_OPEN")
    return {
        item["finding_id"]
        for item in findings
        if any(code in str(item.get("message", "")) for code in codes)
    }


def _validate_review_payload(unit: dict[str, Any], response: dict[str, Any]) -> None:
    findings = response.get("findings", [])
    previous_ids = {item["finding_id"] for item in unit.get("findings", [])}
    current_ids = {item["finding_id"] for item in findings}
    missing_ids = sorted(previous_ids - current_ids)
    if missing_ids:
        raise RuntimeContractError(f"REVIEW_FINDING_IDENTITY_LOST:{','.join(missing_ids)}")
    open_items = [item for item in findings if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}]
    registry_debt_ids = _registry_debt_finding_ids(unit.get("findings", []))
    open_ids = {item["finding_id"] for item in open_items}
    if registry_debt_ids and not registry_debt_ids <= open_ids:
        raise RuntimeContractError(
            "REVIEW_CANNOT_CLOSE_REGISTRY_DEBT:" + ",".join(sorted(registry_debt_ids - open_ids))
        )
    decision = response["decision"]
    if decision == "PASS" and registry_debt_ids:
        raise RuntimeContractError("PASS_WITH_REGISTRY_DEBT")
    if decision == "PASS" and open_items:
        raise RuntimeContractError("PASS_WITH_OPEN_FINDINGS")
    if decision == "REWORK_REQUIRED" and not open_items:
        raise RuntimeContractError("REWORK_REQUIRES_OPEN_FINDINGS")
    if decision not in {"PASS", "PASS_WITH_DEBT", "REWORK_REQUIRED", "BLOCKED"}:
        raise RuntimeContractError(f"REVIEW_DECISION_INVALID:{decision}")


def _persist_artifact(session_dir: Path, unit: dict[str, Any], artifact: dict[str, Any]) -> Path:
    path = session_dir / "artifacts" / f"{unit['unit_id']}.json"
    atomic_write_json(path, artifact)
    unit["artifact_path"] = str(path.resolve())
    unit["artifact_sha256"] = sha256_value(artifact)
    return path


def _local_gate_precise_pointer(error: dict[str, Any], artifact: dict[str, Any] | None) -> str | None:
    if not isinstance(artifact, dict):
        return None
    code, identifier = error.get("code"), error.get("id")
    if not isinstance(identifier, str) or not identifier:
        return None
    paths = [
        path for path in _record_paths(artifact, identifier)
        if (record := _pointer_value(artifact, path)[1])
        and isinstance(record, dict)
        and (record.get("id") == identifier or any(
            record.get(key) == identifier
            for key in (
                "capability_id", "role_id", "rule_id", "process_id", "state_id",
                "transition_id", "command_id", "event_id", "exception_id", "recovery_id",
            )
        ))
    ]
    if code in {"MASTER_TYPED_SEMANTIC_DRIFT", "MASTER_EXPERT_TYPED_FIELD_DRIFT"}:
        model_paths = [path for path in paths if path.startswith("/business_semantic_model/")]
        if model_paths:
            return model_paths[0] + ("/name" if code == "MASTER_TYPED_SEMANTIC_DRIFT" else "")
    if code in {"SEMANTIC_KIND_UPSTREAM_REQUIRED", "TRACE_UPSTREAM_MISSING"} or (
        isinstance(code, str) and code.endswith("_MANIFEST_MISSING")
    ):
        manifest_paths = [path for path in paths if path.startswith("/semantic_manifest/elements/")]
        if manifest_paths:
            return manifest_paths[0] if code.endswith("_MANIFEST_MISSING") else manifest_paths[0] + "/upstream_ids"
        if isinstance(code, str) and code.endswith("_MANIFEST_MISSING"):
            return "/semantic_manifest/elements/-"
    return None


def _local_gate_findings(
    gate: dict[str, Any], *, hard_only: bool = False, artifact: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for error in gate.get("errors", []):
        code = str(error.get("code", "LOCAL_GATE_FINDING"))
        if hard_only and code not in HARD_ERROR_CODES:
            continue
        identity = sha256_value(error)[:12].upper()
        pointer = "/document"
        semantic_codes = (
            "EXPERT_",
            "KNOWLEDGE_",
            "SEMANTIC_",
            "STABLE_ID_",
            "TRACE_",
        )
        if code.startswith("DOCUMENT_") or (code.startswith("MASTER_") and "DOCUMENT" in code):
            pointer = "/document"
        elif code.startswith((
            "MASTER_EXPERT_OBJECT_", "MASTER_EXPERT_RELATIONSHIP_",
            "MASTER_EXPERT_AGGREGATE_", "MASTER_ATTRIBUTE_",
            "MASTER_RELATIONSHIP_", "MASTER_AGGREGATE_",
        )):
            pointer = "/object_model"
        elif code.startswith((
            "MASTER_EXPERT_GOAL_", "MASTER_EXPERT_OUTCOME_",
            "MASTER_EXPERT_SIGNAL_", "MASTER_GOAL_", "MASTER_OUTCOME_",
            "MASTER_SIGNAL_",
        )):
            pointer = "/goal_model"
        elif code.startswith("MASTER_EXPERT_TYPED_FIELD_DRIFT"):
            pointer = "/business_semantic_model"
        elif "section" in error:
            pointer = "/sections"
        elif code.startswith(semantic_codes) or "kind" in error or "id" in error:
            pointer = "/semantic_manifest"
        pointer = _local_gate_precise_pointer(error, artifact) or pointer
        stable_ids = [error["id"]] if isinstance(error.get("id"), str) and error["id"] else []
        findings.append(
            {
                "finding_id": f"FIND-LOCAL-{identity}",
                "severity": "P1",
                "status": "OPEN",
                "message": f"Local Gate reported {code}: {json.dumps(error, ensure_ascii=False, sort_keys=True)}",
                "stable_ids": stable_ids,
                "evidence_locators": [f"local-gate:{gate['path']}"],
                "json_pointers": [pointer],
            }
        )
    return findings


def _refresh_stale_local_gate_findings(state: dict[str, Any], unit: dict[str, Any]) -> None:
    if unit.get("local_gate_route") != "HARD_BLOCK":
        return
    gate_path = unit.get("gate_path")
    if not isinstance(gate_path, str) or not Path(gate_path).is_file():
        return
    gate = read_json(Path(gate_path))
    gate["path"] = str(Path(gate_path).resolve())
    artifact_path = Path(str(unit.get("artifact_path", "")))
    artifact = read_json(artifact_path) if artifact_path.is_file() else None
    expected = _local_gate_findings(gate, hard_only=True, artifact=artifact)
    current = unit.get("findings", [])
    expected_pointers = {item["finding_id"]: item.get("json_pointers", []) for item in expected}
    current_pointers = {item.get("finding_id"): item.get("json_pointers", []) for item in current}
    if expected_pointers == current_pointers:
        return
    unit["findings"] = expected
    record_event(state, "LOCAL_GATE_FINDING_POINTERS_REFRESHED", {
        "unit_id": unit["unit_id"],
        "gate_path": str(Path(gate_path).resolve()),
        "before": current_pointers,
        "after": expected_pointers,
    })
    raise RuntimeContractError("LOCAL_GATE_FINDING_POINTER_STALE")


def _oracle_expectations(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return accepted legacy Oracle evidence or the profile-derived invariant set.

    New profiles may declare ``deterministic_oracle`` when every legal Oracle
    value is already a const projection of ``required_sections``.  Historical
    sessions keep their accepted Agent response as the higher-priority source.
    """
    for item in state.get("stage_roles", []):
        if item["role"] == "ORACLE_STAGE" and item["status"] in PASSING_STATUSES and item.get("response_path"):
            response = read_json(Path(item["response_path"]))
            return response.get("artifact", {}).get("expectations", [])
    profile = load_profile(Path(state["skill_root"]), state["stage"])
    if profile.get("deterministic_oracle"):
        sections = list(profile.get("required_sections", []))
        return [
            {"json_pointer": "/sections", "expected": sections},
            *(
                {"json_pointer": f"/sections/{index}", "expected": section}
                for index, section in enumerate(sections)
            ),
        ]
    return []


def _registry_plan(state: dict[str, Any], unit_id: str) -> dict[str, Any] | None:
    for item in state.get("stage_roles", []):
        if (
            item["role"] == "KNOWLEDGE_REGISTRAR"
            and item.get("unit_id") == unit_id
            and item["status"] in PASSING_STATUSES
            and item.get("response_path")
        ):
            return _verified_registrar_response(state, item)[0].get("artifact")
    return None


def _route_author_gate_failure(
    session_dir: Path,
    state: dict[str, Any],
    unit: dict[str, Any],
    artifact: dict[str, Any],
    gate: dict[str, Any],
) -> None:
    """Preserve a failed candidate and route a bounded, auditable Author rework."""
    _persist_artifact(session_dir, unit, artifact)
    unit["gate_path"] = gate["path"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["findings"] = _local_gate_findings(gate, hard_only=True, artifact=artifact)
    unit["local_gate_route"] = gate.get("route")
    unit["status"] = "REWORK_PENDING"
    unit["next_role"] = "AUTHOR_REWORK"


def _author_gate_rework_limit(state: dict[str, Any]) -> int:
    """Bound hard-Gate correction independently from the configured review flow."""
    if state.get("role_flow") == "author-only":
        return 1
    if state.get("role_flow") == "author-reviewer-rework":
        return int(state.get("max_reworks", 0))
    return 0


def _author_gate_rework_available(state: dict[str, Any], unit: dict[str, Any]) -> bool:
    return int(unit.get("rework_count", 0)) < _author_gate_rework_limit(state)


def _frozen_contract_gate_failure(gate: dict[str, Any]) -> bool:
    """An Author patch cannot change the accepted Master expert/source baseline."""
    return any(
        error.get("code") in {"MASTER_SOURCE_ATTRIBUTE_TYPE_DRIFT", "MASTER_EXPERT_OBJECT_FIELD_DRIFT"}
        for error in gate.get("errors", [])
    )


def _authoritative_persisted_gate_candidate(
    unit: dict[str, Any],
    gate: dict[str, Any],
    error_prefix: str,
) -> tuple[dict[str, Any], Path, str]:
    """Resolve the exact materialized candidate that the Local Gate evaluated.

    The accepted Author Response is immutable evidence, but Master PRD may
    deterministically materialize its frozen expert contract before running the
    Gate.  Recovery must therefore use the persisted Unit artifact, whose value
    hash is independently bound by both Unit state and Gate evidence, instead
    of assuming that the raw Response artifact is the Gate candidate.
    """
    artifact_path = Path(str(unit.get("artifact_path", "")))
    if not artifact_path.is_file():
        raise RuntimeContractError(f"{error_prefix}_PERSISTED_ARTIFACT_MISSING")
    artifact = read_json(artifact_path)
    if not isinstance(artifact, dict):
        raise RuntimeContractError(f"{error_prefix}_PERSISTED_ARTIFACT_REQUIRED")
    candidate_sha256 = sha256_value(artifact)
    if unit.get("artifact_sha256") != candidate_sha256:
        raise RuntimeContractError(f"{error_prefix}_PERSISTED_ARTIFACT_HASH_MISMATCH")
    if gate.get("candidate_sha256") != candidate_sha256:
        raise RuntimeContractError(f"{error_prefix}_CANDIDATE_HASH_MISMATCH")
    return artifact, artifact_path, candidate_sha256


def route_existing_author_gate_rework(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
) -> dict[str, Any]:
    """Recover a candidate accepted by an older Runtime that hard-blocked Local Gate failures."""
    if not reason.strip():
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"AUTHOR_GATE_RECOVERY_REQUIRES_BLOCKED:{unit.get('status')}")
    if not _author_gate_rework_available(state, unit):
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_REWORK_NOT_AVAILABLE")
    history = unit.get("history", [])
    if not history or history[-1].get("role") != "AUTHOR":
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_AUTHOR_HISTORY_REQUIRED")
    response_path = Path(history[-1].get("response_path", ""))
    if not response_path.is_file():
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_RESPONSE_MISSING")
    response = read_json(response_path)
    if (
        response.get("request_id") != history[-1].get("request_id")
        or response.get("role") != "AUTHOR"
        or response.get("decision") != "ACCEPTED"
        or not isinstance(response.get("artifact"), dict)
    ):
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_ARTIFACT_REQUIRED")
    gate_path = session_dir / "evidence" / f"{unit_id}-gate.json"
    if not gate_path.is_file():
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_GATE_MISSING")
    gate = read_json(gate_path)
    if gate.get("status") != "FAIL" or gate.get("route") != "HARD_BLOCK":
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_HARD_BLOCK_REQUIRED")
    if _frozen_contract_gate_failure(gate):
        raise RuntimeContractError("AUTHOR_GATE_RECOVERY_FROZEN_CONTRACT_FAILURE")
    artifact, artifact_path, candidate_sha256 = _authoritative_persisted_gate_candidate(
        unit, gate, "AUTHOR_GATE_RECOVERY",
    )
    gate["path"] = str(gate_path.resolve())
    _route_author_gate_failure(session_dir, state, unit, artifact, gate)
    unit["request_path"] = None
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "AUTHOR_GATE_FAILURE_ROUTED_TO_REWORK", {
        "unit_id": unit_id,
        "reason": reason,
        "gate_path": str(gate_path.resolve()),
        "candidate_path": str(artifact_path.resolve()),
        "candidate_sha256": candidate_sha256,
        "raw_response_artifact_sha256": sha256_value(response["artifact"]),
        "rework_limit": _author_gate_rework_limit(state),
    })
    refresh_stage_status(state)
    return {
        "status": unit["status"],
        "unit_id": unit_id,
        "next_role": unit["next_role"],
        "controller_model_calls": 0,
    }


def replay_existing_author_gate(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
) -> dict[str, Any]:
    """Replay an accepted Author Response through a repaired deterministic Gate."""
    if not reason.strip():
        raise RuntimeContractError("GATE_REPLAY_REASON_REQUIRED")
    if state.get("role_flow") != "author-only":
        raise RuntimeContractError("GATE_REPLAY_AUTHOR_ONLY_REQUIRED")
    if state.get("completion_policy") != "pass-or-debt":
        raise RuntimeContractError("GATE_REPLAY_PASS_OR_DEBT_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"GATE_REPLAY_REQUIRES_BLOCKED:{unit.get('status')}")
    history = unit.get("history", [])
    if not history or history[-1].get("role") != "AUTHOR":
        raise RuntimeContractError("GATE_REPLAY_AUTHOR_HISTORY_REQUIRED")
    if any(item.get("request_id") == history[-1].get("request_id") for item in state.get("gate_replays", [])):
        raise RuntimeContractError(f"GATE_REPLAY_ALREADY_RECORDED:{history[-1].get('request_id')}")

    request_path = Path(history[-1].get("request_path", ""))
    response_path = Path(history[-1].get("response_path", ""))
    if not request_path.is_file():
        raise RuntimeContractError("GATE_REPLAY_REQUEST_MISSING")
    if not response_path.is_file():
        raise RuntimeContractError("GATE_REPLAY_RESPONSE_MISSING")
    request = read_json(request_path)
    response = read_json(response_path)
    if request.get("request_id") != history[-1].get("request_id"):
        raise RuntimeContractError("GATE_REPLAY_REQUEST_ID_MISMATCH")
    if response.get("request_id") != request.get("request_id") or response.get("role") != "AUTHOR":
        raise RuntimeContractError("GATE_REPLAY_RESPONSE_IDENTITY_MISMATCH")
    if response.get("decision") != "ACCEPTED" or not isinstance(response.get("artifact"), dict):
        raise RuntimeContractError("GATE_REPLAY_ACCEPTED_ARTIFACT_REQUIRED")
    raw_response_artifact = response["artifact"]

    gate_path = session_dir / "evidence" / f"{unit_id}-gate.json"
    if not gate_path.is_file():
        raise RuntimeContractError("GATE_REPLAY_PRIOR_GATE_MISSING")
    prior_gate = read_json(gate_path)
    if prior_gate.get("status") != "FAIL" or prior_gate.get("route") != "HARD_BLOCK":
        raise RuntimeContractError("GATE_REPLAY_PRIOR_HARD_BLOCK_REQUIRED")
    artifact, artifact_path, candidate_sha256 = _authoritative_persisted_gate_candidate(
        unit, prior_gate, "GATE_REPLAY",
    )
    if not any(
        item.get("code") == "TRACE_UPSTREAM_MISSING"
        and str(item.get("from", "")).startswith("SRC-")
        for item in prior_gate.get("errors", [])
    ):
        raise RuntimeContractError("GATE_REPLAY_FROZEN_SOURCE_TRACE_FAILURE_REQUIRED")

    baseline_record = state.get("source_object_baseline")
    baseline = _verified_json(baseline_record)
    if not baseline_record or baseline is None:
        raise RuntimeContractError("GATE_REPLAY_SOURCE_BASELINE_REQUIRED")
    trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
    response_sha256 = sha256_file(response_path)
    request_sha256 = sha256_file(request_path)
    prior_gate_sha256 = sha256_file(gate_path)
    identity = {
        "session_id": state["session_id"],
        "stage": state["stage"],
        "unit_id": unit_id,
        "request_id": request["request_id"],
        "request_sha256": request_sha256,
        "response_sha256": response_sha256,
        "prior_gate_sha256": prior_gate_sha256,
        "source_baseline_sha256": baseline_record["sha256"],
        "reason": reason,
    }
    receipt_id = f"GRR-{sha256_value(identity)[:16].upper()}"
    receipt_dir = session_dir / "evidence" / "gate-replays"
    receipt_path = receipt_dir / f"{receipt_id}.json"
    before_path = receipt_dir / f"{receipt_id}.before-gate.json"
    after_path = receipt_dir / f"{receipt_id}.after-gate.json"
    if any(path.exists() for path in (receipt_path, before_path, after_path)):
        raise RuntimeContractError(f"GATE_REPLAY_RECEIPT_CONFLICT:{receipt_id}")
    atomic_write_json(before_path, prior_gate)
    if sha256_file(before_path) != prior_gate_sha256:
        raise RuntimeContractError("GATE_REPLAY_PRIOR_GATE_SNAPSHOT_MISMATCH")

    unit_before_sha256 = sha256_value(unit)
    profile = load_profile(skill_root, state["stage"])
    gate = run_artifact_gate(
        skill_root,
        session_dir,
        profile,
        unit_id,
        artifact,
        _oracle_expectations(state),
        trace_external_ids,
        _registry_plan(state, unit_id),
        _knowledge_context(state, unit_id),
        trace_external_elements,
    )
    replayed_gate = read_json(Path(gate["path"]))
    atomic_write_json(after_path, replayed_gate)
    if sha256_file(response_path) != response_sha256:
        raise RuntimeContractError("GATE_REPLAY_RESPONSE_HASH_DRIFT")

    unit["gate_path"] = gate["path"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["local_gate_route"] = gate.get("route")
    unit["findings"] = (
        _local_gate_findings(
            gate,
            hard_only=gate.get("route") == "HARD_BLOCK",
            artifact=artifact,
        )
        if gate["status"] != "PASS"
        else []
    )
    unit["next_role"] = None
    if gate["status"] == "PASS":
        _persist_artifact(session_dir, unit, artifact)
        unit["status"] = "PASS"
    elif gate.get("route") == "REVIEW_WITH_FINDINGS":
        _persist_artifact(session_dir, unit, artifact)
        debt = _local_gate_debt_record(state, unit, gate)
        unit.setdefault("debt", []).append(debt)
        unit["status"] = "PASS_WITH_DEBT"
    else:
        unit["status"] = "BLOCKED"

    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "policy": "IMMUTABLE_AUTHOR_RESPONSE_GATE_REPLAY_V1",
        "session_id": state["session_id"],
        "stage": state["stage"],
        "unit_id": unit_id,
        "reason": reason,
        "request_id": request["request_id"],
        "request_path": str(request_path.resolve()),
        "request_sha256": request_sha256,
        "response_path": str(response_path.resolve()),
        "response_sha256": response_sha256,
        "candidate_path": str(artifact_path.resolve()),
        "candidate_sha256": candidate_sha256,
        "raw_response_artifact_sha256": sha256_value(raw_response_artifact),
        "source_baseline_path": str(Path(baseline_record["path"]).resolve()),
        "source_baseline_sha256": baseline_record["sha256"],
        "frozen_source_ids": sorted(
            item["source_id"] for item in baseline.get("sources", [])
        ),
        "prior_gate_path": str(before_path.resolve()),
        "prior_gate_sha256": sha256_file(before_path),
        "replayed_gate_path": str(after_path.resolve()),
        "replayed_gate_sha256": sha256_file(after_path),
        "canonical_gate_path": str(Path(gate["path"]).resolve()),
        "canonical_gate_sha256": sha256_file(Path(gate["path"])),
        "transition": {
            "before_status": "BLOCKED",
            "after_status": unit["status"],
            "unit_before_sha256": unit_before_sha256,
            "unit_after_sha256": sha256_value(unit),
        },
        "provider_model_calls": 0,
    }
    atomic_write_json(receipt_path, receipt)
    binding = {
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "request_id": request["request_id"],
        "unit_id": unit_id,
        "response_sha256": response_sha256,
        "replayed_gate_sha256": receipt["replayed_gate_sha256"],
        "result_status": unit["status"],
    }
    state.setdefault("gate_replays", []).append(binding)
    state["last_error"] = None
    refresh_stage_status(state)
    record_event(state, "AUTHOR_GATE_REPLAYED", binding)
    return {
        "status": unit["status"],
        "unit_id": unit_id,
        **binding,
        "controller_model_calls": 0,
    }


def replay_existing_rework_base(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
) -> dict[str, Any]:
    """Restore the frozen pre-rework Artifact and replay the repaired Gate.

    Runtime versions before 1.6.27 committed a hard-failed rework candidate.
    The immutable Rework Request already contains the exact pre-rework Artifact,
    so recovery needs no model call and does not guess business content.
    """
    if not reason.strip():
        raise RuntimeContractError("REWORK_BASE_REPLAY_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") not in {"BLOCKED", "PROVIDER_REJECTED"}:
        raise RuntimeContractError(
            f"REWORK_BASE_REPLAY_REQUIRES_BLOCKED_OR_REJECTED:{unit.get('status')}"
        )
    request_path = Path(str(unit.get("request_path", "")))
    if not request_path.is_file():
        history = unit.get("history", [])
        if not history or history[-1].get("role") != "AUTHOR_REWORK":
            raise RuntimeContractError("REWORK_BASE_REPLAY_REQUEST_MISSING")
        request_path = Path(str(history[-1].get("request_path", "")))
    if not request_path.is_file():
        raise RuntimeContractError("REWORK_BASE_REPLAY_REQUEST_MISSING")
    request = read_json(request_path)
    if request.get("role") != "AUTHOR_REWORK" or request.get("unit_id") != unit_id:
        raise RuntimeContractError("REWORK_BASE_REPLAY_REQUEST_IDENTITY_INVALID")
    base = request.get("current_artifact")
    if not isinstance(base, dict) or base.get("unit_id") != unit_id:
        raise RuntimeContractError("REWORK_BASE_REPLAY_FROZEN_ARTIFACT_REQUIRED")
    current_path = Path(str(unit.get("artifact_path", "")))
    gate_path = Path(str(unit.get("gate_path", "")))
    if not current_path.is_file() or not gate_path.is_file():
        raise RuntimeContractError("REWORK_BASE_REPLAY_CURRENT_EVIDENCE_MISSING")
    receipt_id = f"RBR-{sha256_value({'request_id': request['request_id'], 'reason': reason})[:16].upper()}"
    evidence_dir = session_dir / "evidence" / "rework-base-replays"
    receipt_path = evidence_dir / f"{receipt_id}.json"
    before_artifact_path = evidence_dir / f"{receipt_id}.before-artifact.json"
    before_gate_path = evidence_dir / f"{receipt_id}.before-gate.json"
    if any(path.exists() for path in (receipt_path, before_artifact_path, before_gate_path)):
        raise RuntimeContractError(f"REWORK_BASE_REPLAY_RECEIPT_CONFLICT:{receipt_id}")
    current_artifact = read_json(current_path)
    current_gate = read_json(gate_path)
    atomic_write_json(before_artifact_path, current_artifact)
    atomic_write_json(before_gate_path, current_gate)

    profile = load_profile(skill_root, state["stage"])
    knowledge_context = _knowledge_context(state, unit_id)
    if profile["stage"] == "master-prd":
        knowledge_context["frozen_author_baseline"] = _frozen_author_semantic_baseline(
            knowledge_context
        )
    trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
    gate = run_artifact_gate(
        skill_root, session_dir, profile, unit_id, base,
        _oracle_expectations(state), trace_external_ids,
        _registry_plan(state, unit_id), knowledge_context, trace_external_elements,
    )
    _persist_artifact(session_dir, unit, base)
    unit["gate_path"] = gate["path"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["local_gate_route"] = gate.get("route")
    unit["findings"] = (
        _local_gate_findings(
            gate,
            hard_only=gate.get("route") == "HARD_BLOCK",
            artifact=base,
        )
        if gate["status"] != "PASS"
        else []
    )
    provider_failure_active = unit.get("status") == "PROVIDER_REJECTED"
    if provider_failure_active:
        # The Gate is refreshed, but the rejected Request remains immutable and
        # must still be explicitly retired with `reissue`.
        unit["status"] = "PROVIDER_REJECTED"
        unit["next_role"] = "AUTHOR_REWORK"
    elif gate["status"] == "PASS":
        unit["status"] = "PASS"
        unit["next_role"] = None
    elif gate.get("route") == "REVIEW_WITH_FINDINGS" and state.get("completion_policy") == "pass-or-debt":
        debt = _local_gate_debt_record(state, unit, gate)
        unit.setdefault("debt", []).append(debt)
        unit["status"] = "PASS_WITH_DEBT"
        unit["next_role"] = None
    else:
        unit["status"] = "REWORK_PENDING"
        unit["next_role"] = "AUTHOR_REWORK"
    receipt = {
        "schema_version": 1,
        "receipt_id": receipt_id,
        "policy": "FROZEN_REWORK_BASE_GATE_REPLAY_V1",
        "unit_id": unit_id,
        "request_id": request["request_id"],
        "request_path": str(request_path.resolve()),
        "request_sha256": sha256_file(request_path),
        "reason": reason,
        "replaced_artifact_path": str(before_artifact_path.resolve()),
        "replaced_artifact_sha256": sha256_file(before_artifact_path),
        "replaced_gate_path": str(before_gate_path.resolve()),
        "replaced_gate_sha256": sha256_file(before_gate_path),
        "restored_artifact_sha256": unit["artifact_sha256"],
        "replayed_gate_path": gate["path"],
        "replayed_gate_sha256": sha256_file(Path(gate["path"])),
        "result_status": unit["status"],
        "provider_failure_preserved": provider_failure_active,
        "provider_model_calls": 0,
    }
    atomic_write_json(receipt_path, receipt)
    state.setdefault("rework_base_replays", []).append({
        "receipt_id": receipt_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "unit_id": unit_id,
        "request_id": request["request_id"],
        "result_status": unit["status"],
    })
    refresh_stage_status(state)
    record_event(state, "REWORK_BASE_GATE_REPLAYED", {
        "unit_id": unit_id,
        "request_id": request["request_id"],
        "receipt_path": str(receipt_path.resolve()),
        "result_status": unit["status"],
    })
    return {
        "status": unit["status"],
        "unit_id": unit_id,
        "gate_status": gate["status"],
        "gate_route": gate["route"],
        "error_count": len(gate["errors"]),
        "warning_count": len(gate.get("warnings", [])),
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "controller_model_calls": 0,
        "provider_model_calls": 0,
    }


def replay_existing_frozen_author_contract(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
) -> dict[str, Any]:
    """Replay an exhausted Author candidate through deterministic frozen materialization."""
    if not reason.strip():
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_REASON_REQUIRED")
    if state.get("role_flow") != "author-only":
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_AUTHOR_ONLY_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"FROZEN_AUTHOR_REPLAY_REQUIRES_BLOCKED:{unit.get('status')}")
    history = unit.get("history", [])
    if not history or history[-1].get("role") not in {"AUTHOR", "AUTHOR_REWORK"}:
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_HISTORY_REQUIRED")
    artifact_path = Path(str(unit.get("artifact_path", "")))
    gate_path = Path(str(unit.get("gate_path", "")))
    if not artifact_path.is_file() or not gate_path.is_file():
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_EVIDENCE_MISSING")
    artifact = read_json(artifact_path)
    prior_gate = read_json(gate_path)
    prior_gate_sha256 = sha256_file(gate_path)
    receipt_path = session_dir / "evidence" / f"{unit_id}-frozen-author-replay.json"
    if receipt_path.exists():
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_ALREADY_RECORDED")
    if prior_gate.get("status") != "FAIL" or prior_gate.get("route") != "HARD_BLOCK":
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_HARD_BLOCK_REQUIRED")
    if unit.get("artifact_sha256") != sha256_value(artifact):
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_ARTIFACT_HASH_MISMATCH")
    knowledge_context = _knowledge_context(state, unit_id)
    frozen = _frozen_author_semantic_baseline(knowledge_context)
    if frozen is None:
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_BASELINE_REQUIRED")
    knowledge_context["frozen_author_baseline"] = frozen
    candidate, materialization = _materialize_frozen_author_contract(
        skill_root, knowledge_context, _registry_plan(state, unit_id), artifact,
    )
    profile = load_profile(skill_root, state["stage"])
    candidate, section_recovery = _recover_misrouted_document_section(
        candidate, profile, prior_gate,
    )
    materialized_change = bool(
        materialization
        and materialization["before_sha256"] != materialization["after_sha256"]
    )
    if not materialized_change and section_recovery is None:
        raise RuntimeContractError("FROZEN_AUTHOR_REPLAY_NO_DETERMINISTIC_CHANGE")
    trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
    gate = run_artifact_gate(
        skill_root, session_dir, profile, unit_id, candidate,
        _oracle_expectations(state), trace_external_ids,
        _registry_plan(state, unit_id), knowledge_context, trace_external_elements,
    )
    _persist_artifact(session_dir, unit, candidate)
    unit["gate_path"] = gate["path"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["local_gate_route"] = gate.get("route")
    unit["findings"] = _local_gate_findings(gate) if gate["status"] != "PASS" else []
    unit["next_role"] = None
    if gate["status"] == "PASS":
        unit["status"] = "PASS"
    elif gate.get("route") == "REVIEW_WITH_FINDINGS" and state.get("completion_policy") == "pass-or-debt":
        debt = _local_gate_debt_record(state, unit, gate)
        unit.setdefault("debt", []).append(debt)
        unit["status"] = "PASS_WITH_DEBT"
    else:
        unit["status"] = "BLOCKED"
    receipt = {
        **(materialization or {
            "policy": "FROZEN_EXPERT_OBJECT_MATERIALIZATION_V2",
            "before_sha256": sha256_value(artifact),
            "after_sha256": sha256_value(artifact),
        }),
        "reason": reason,
        "unit_id": unit_id,
        "document_section_recovery": section_recovery,
        "prior_gate_sha256": prior_gate_sha256,
        "result_gate_path": gate["path"],
        "result_gate_sha256": sha256_file(Path(gate["path"])),
        "result_status": unit["status"],
        "provider_model_calls": 0,
    }
    atomic_write_json(receipt_path, receipt)
    state["last_error"] = None
    refresh_stage_status(state)
    record_event(state, "FROZEN_AUTHOR_CONTRACT_REPLAYED", {
        "unit_id": unit_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "result_status": unit["status"],
    })
    return {
        "status": unit["status"], "unit_id": unit_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "controller_model_calls": 0, "provider_model_calls": 0,
    }


def _recover_misrouted_document_section(
    artifact: dict[str, Any],
    profile: dict[str, Any],
    prior_gate: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Move one legacy document repair accidentally appended to sections.

    Older Finding projection routed DOCUMENT_SUBSECTION_* to ``/sections``.
    Recovery is allowed only when the candidate contains the exact required
    section denominator plus one textual item and the same Gate proves both the
    subsection failure and the resulting /sections Oracle mismatch.
    """
    errors = prior_gate.get("errors", [])
    subsection_errors = [
        item for item in errors
        if item.get("code") == "DOCUMENT_SUBSECTION_CONTENT_TOO_SHORT"
    ]
    oracle_errors = [
        item for item in errors
        if item.get("code") == "ACCURACY_ORACLE_MISMATCH"
        and item.get("json_pointer") == "/sections"
    ]
    if len(subsection_errors) != 1 or len(oracle_errors) != 1:
        return artifact, None
    expected = list(profile.get("required_sections", []))
    actual = artifact.get("sections")
    if not isinstance(actual, list) or actual[:len(expected)] != expected or len(actual) != len(expected) + 1:
        return artifact, None
    moved_text = actual[-1]
    if not isinstance(moved_text, str) or not moved_text.strip():
        return artifact, None
    section = subsection_errors[0].get("section")
    subsection = subsection_errors[0].get("subsection")
    if not isinstance(section, str) or not isinstance(subsection, str):
        return artifact, None
    document = artifact.get("document")
    if not isinstance(document, str) or moved_text in document:
        return artifact, None
    section_heading = f"## {section}"
    subsection_heading = f"### {subsection}"
    section_start = document.find(section_heading)
    subsection_start = document.find(subsection_heading, section_start)
    if section_start < 0 or subsection_start < 0:
        return artifact, None
    following_section = document.find("\n## ", subsection_start + len(subsection_heading))
    insertion_limit = len(document) if following_section < 0 else following_section
    next_subsection = document.find("\n### ", subsection_start + len(subsection_heading), insertion_limit)
    insertion_at = insertion_limit if next_subsection < 0 else next_subsection
    candidate = json.loads(json.dumps(artifact))
    candidate["sections"] = expected
    candidate["document"] = (
        document[:insertion_at].rstrip()
        + "\n\n"
        + moved_text.strip()
        + "\n"
        + document[insertion_at:]
    )
    return candidate, {
        "policy": "MISROUTED_DOCUMENT_SECTION_RECOVERY_V1",
        "source_pointer": f"/sections/{len(expected)}",
        "target_section": section,
        "target_subsection": subsection,
        "moved_text_sha256": sha256_value(moved_text),
        "before_sha256": sha256_value(artifact),
        "after_sha256": sha256_value(candidate),
    }


def route_existing_author_rework_review(
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    reason: str,
) -> dict[str, Any]:
    """Route an older Runtime's blocked soft Local Gate result to regression review."""
    if not reason.strip():
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"AUTHOR_REWORK_REVIEW_RECOVERY_REQUIRES_BLOCKED:{unit.get('status')}")
    history = unit.get("history", [])
    if not history or history[-1].get("role") != "AUTHOR_REWORK":
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_HISTORY_REQUIRED")
    gate_path = unit.get("gate_path")
    if not isinstance(gate_path, str) or not Path(gate_path).is_file():
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_GATE_MISSING")
    gate = read_json(Path(gate_path))
    if gate.get("status") != "FAIL" or gate.get("route") != "REVIEW_WITH_FINDINGS":
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_SOFT_GATE_REQUIRED")
    artifact_path = unit.get("artifact_path")
    if not isinstance(artifact_path, str) or not Path(artifact_path).is_file():
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_ARTIFACT_MISSING")
    artifact = read_json(Path(artifact_path))
    if gate.get("candidate_sha256") != sha256_value(artifact):
        raise RuntimeContractError("AUTHOR_REWORK_REVIEW_RECOVERY_CANDIDATE_HASH_MISMATCH")
    gate["path"] = str(Path(gate_path).resolve())
    unit["findings"] = _local_gate_findings(gate)
    unit["local_gate_route"] = gate["route"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["status"] = "REGRESSION_PENDING"
    unit["next_role"] = "REVIEWER_REGRESSION"
    unit["request_path"] = None
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "AUTHOR_REWORK_SOFT_GATE_ROUTED_TO_REVIEW", {
        "unit_id": unit_id,
        "reason": reason,
        "gate_path": str(Path(gate_path).resolve()),
        "candidate_sha256": gate["candidate_sha256"],
    })
    refresh_stage_status(state)
    return {
        "status": unit["status"], "unit_id": unit_id,
        "next_role": unit["next_role"], "controller_model_calls": 0,
    }


def route_existing_registry_debt_review(
    state: dict[str, Any], unit_id: str, reason: str,
) -> dict[str, Any]:
    """Reopen a historical PASS that incorrectly closed deterministic registry debt."""
    if not reason.strip():
        raise RuntimeContractError("REGISTRY_DEBT_REVIEW_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "PASS":
        raise RuntimeContractError(f"REGISTRY_DEBT_REVIEW_REQUIRES_PASS:{unit.get('status')}")
    registry_path = Path(unit.get("knowledge_registry_path") or "")
    gate_path = Path(unit.get("gate_path") or "")
    artifact_path = Path(unit.get("artifact_path") or "")
    if not registry_path.is_file() or not gate_path.is_file() or not artifact_path.is_file():
        raise RuntimeContractError("REGISTRY_DEBT_REVIEW_EVIDENCE_MISSING")
    registry = read_json(registry_path)
    gate = read_json(gate_path)
    artifact = read_json(artifact_path)
    if registry.get("status") != "FAIL" or not registry.get("errors"):
        raise RuntimeContractError("REGISTRY_DEBT_REVIEW_FAILED_REGISTRY_REQUIRED")
    if gate.get("candidate_sha256") != sha256_value(artifact):
        raise RuntimeContractError("REGISTRY_DEBT_REVIEW_CANDIDATE_HASH_MISMATCH")
    gate["path"] = str(gate_path.resolve())
    findings = _local_gate_findings(gate)
    required_ids = {
        f"FIND-LOCAL-{sha256_value(error)[:12].upper()}" for error in registry["errors"]
    }
    finding_ids = {item["finding_id"] for item in findings}
    if not required_ids <= finding_ids:
        raise RuntimeContractError("REGISTRY_DEBT_REVIEW_FINDING_COVERAGE_MISSING")
    unit["findings"] = findings
    unit["status"] = "REGRESSION_PENDING"
    unit["next_role"] = "REVIEWER_REGRESSION"
    unit["request_path"] = None
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "REGISTRY_DEBT_REVIEW_REOPENED", {
        "unit_id": unit_id, "reason": reason,
        "registry_path": str(registry_path.resolve()),
        "finding_ids": sorted(required_ids),
    })
    refresh_stage_status(state)
    return {
        "status": unit["status"], "unit_id": unit_id,
        "next_role": unit["next_role"], "controller_model_calls": 0,
    }


def route_existing_reviewer_blocked_rework(
    state: dict[str, Any], unit_id: str, reason: str,
) -> dict[str, Any]:
    """Repair an older router that made a bounded, non-P0 Reviewer block permanent."""
    if not reason.strip():
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_REASON_REQUIRED")
    unit = get_unit(state, unit_id)
    if unit.get("status") != "BLOCKED":
        raise RuntimeContractError(f"REVIEWER_BLOCK_RECOVERY_REQUIRES_BLOCKED:{unit.get('status')}")
    if state.get("quality_debt_mode") != "auto-accept-after-two-reworks":
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_AUTO_DEBT_MODE_REQUIRED")
    if state.get("role_flow") != "author-reviewer-rework":
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_REWORK_FLOW_REQUIRED")
    if unit.get("rework_count", 0) >= state.get("max_reworks", 0):
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_REWORK_LIMIT_EXHAUSTED")
    history = unit.get("history", [])
    if not history or history[-1].get("role") not in {"REVIEWER", "REVIEWER_REGRESSION"}:
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_HISTORY_REQUIRED")
    response_path = Path(history[-1].get("response_path") or "")
    if not response_path.is_file():
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_RESPONSE_MISSING")
    response = read_json(response_path)
    if response.get("decision") != "BLOCKED":
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_BLOCKED_DECISION_REQUIRED")
    findings = unresolved_findings(unit)
    if not findings:
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_OPEN_FINDINGS_REQUIRED")
    if any(item.get("severity") == "P0" for item in findings):
        raise RuntimeContractError("REVIEWER_BLOCK_RECOVERY_P0_FORBIDDEN")
    unit["status"] = "REWORK_PENDING"
    unit["next_role"] = "AUTHOR_REWORK"
    unit["request_path"] = None
    state["status"] = "RUNNING"
    state["last_error"] = None
    record_event(state, "REVIEWER_BLOCK_ROUTED_TO_BOUNDED_REWORK", {
        "unit_id": unit_id,
        "reason": reason,
        "response_path": str(response_path.resolve()),
        "rework_count": unit.get("rework_count", 0),
        "max_reworks": state.get("max_reworks", 0),
    })
    refresh_stage_status(state)
    return {
        "status": unit["status"], "unit_id": unit_id,
        "next_role": unit["next_role"], "controller_model_calls": 0,
    }


def _reviewer_debt_record(
    state: dict[str, Any],
    request: dict[str, Any],
    response: dict[str, Any],
    formal_response_path: Path,
    scope: str,
    resolution: str | None = None,
) -> dict[str, Any]:
    findings = response.get("findings", [])
    finding_ids = [item["finding_id"] for item in findings]
    reason = "; ".join(item["message"] for item in findings if item.get("message"))
    if not reason:
        reason = "Reviewer passed with debt without structured findings."
    identity = {
        "stage": state["stage"],
        "unit_id": request["unit_id"],
        "role": request["role"],
        "request_id": request["request_id"],
        "finding_ids": finding_ids,
    }
    return {
        "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
        "status": "OPEN",
        "scope": scope,
        "stage": state["stage"],
        "unit_id": request["unit_id"],
        "role": request["role"],
        "decision": "PASS_WITH_DEBT",
        "reviewer_decision": response.get("decision"),
        "resolution": resolution or (
            "AUTO_ACCEPT_AFTER_TWO_REWORKS"
            if response.get("decision") != "PASS_WITH_DEBT"
            else "REVIEWER_PASS_WITH_DEBT"
        ),
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "finding_ids": finding_ids,
        "findings": findings,
        "reason": reason,
        "response_path": str(formal_response_path.resolve()),
        "response_sha256": sha256_file(formal_response_path),
    }


def _review_auto_debt_resolution(
    state: dict[str, Any], unit: dict[str, Any], response: dict[str, Any]
) -> str | None:
    """Return the audited automatic-debt reason for debt-eligible review findings."""
    findings = [
        item for item in response.get("findings", [])
        if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    ]
    if not findings or any(item.get("severity") == "P0" for item in findings):
        return None
    decision = response.get("decision")
    legacy_auto_debt = (
        state.get("quality_debt_mode") == "auto-accept-after-two-reworks"
        and unit.get("rework_count", 0) >= 2
        and decision in {"REWORK_REQUIRED", "BLOCKED"}
    )
    if legacy_auto_debt:
        return "AUTO_ACCEPT_AFTER_TWO_REWORKS"
    flow_boundary_debt = (
        state.get("completion_policy", "strict") == "pass-or-debt"
        and decision == "REWORK_REQUIRED"
        and (
            state.get("role_flow") != "author-reviewer-rework"
            or unit.get("rework_count", 0) >= state.get("max_reworks", 0)
        )
    )
    if flow_boundary_debt:
        return "AUTO_ACCEPT_QUALITY_FINDINGS_AT_FLOW_BOUNDARY"
    return None


def _local_gate_debt_record(
    state: dict[str, Any], unit: dict[str, Any], gate: dict[str, Any]
) -> dict[str, Any]:
    """Bind an author-only soft Gate failure to an immutable quality-debt record."""
    gate_path = Path(str(gate.get("path", "")))
    if not gate_path.is_file():
        raise RuntimeContractError("LOCAL_GATE_DEBT_EVIDENCE_MISSING")
    findings = _local_gate_findings(gate)
    identity = {
        "stage": state["stage"],
        "unit_id": unit["unit_id"],
        "candidate_sha256": gate.get("candidate_sha256"),
        "gate_sha256": sha256_file(gate_path),
        "finding_ids": [item["finding_id"] for item in findings],
    }
    return {
        "debt_id": f"DEBT-{sha256_value(identity)[:16].upper()}",
        "status": "OPEN",
        "scope": "unit",
        "stage": state["stage"],
        "unit_id": unit["unit_id"],
        "role": "AUTHOR",
        "decision": "PASS_WITH_DEBT",
        "resolution": "AUTHOR_ONLY_SOFT_GATE_DEBT",
        "candidate_sha256": gate.get("candidate_sha256"),
        "gate_status": gate.get("status"),
        "gate_route": gate.get("route"),
        "gate_path": str(gate_path.resolve()),
        "gate_sha256": sha256_file(gate_path),
        "finding_ids": [item["finding_id"] for item in findings],
        "findings": findings,
        "reason": "; ".join(item["message"] for item in findings),
    }


def _review_transition(
    state: dict[str, Any],
    unit: dict[str, Any],
    response: dict[str, Any],
    debt_record: dict[str, Any] | None = None,
) -> None:
    decision = response["decision"]
    findings = response.get("findings", [])
    _validate_review_payload(unit, response)
    unit["findings"] = findings
    auto_debt_resolution = _review_auto_debt_resolution(state, unit, response)
    if auto_debt_resolution:
        if debt_record is None:
            raise RuntimeContractError("REVIEWER_DEBT_RECORD_REQUIRED")
        unit.setdefault("debt", []).append(debt_record)
        unit["status"] = "PASS_WITH_DEBT"
        unit["next_role"] = None
    elif decision == "PASS":
        if unresolved_findings(unit):
            raise RuntimeContractError("PASS_WITH_OPEN_FINDINGS")
        unit["status"] = "PASS"
        unit["next_role"] = None
    elif decision == "PASS_WITH_DEBT":
        if debt_record is None:
            raise RuntimeContractError("REVIEWER_DEBT_RECORD_REQUIRED")
        unit.setdefault("debt", []).append(debt_record)
        unit["status"] = "PASS_WITH_DEBT"
        unit["next_role"] = None
    elif decision == "REWORK_REQUIRED":
        if not unresolved_findings(unit):
            raise RuntimeContractError("REWORK_REQUIRES_OPEN_FINDINGS")
        if state["role_flow"] == "author-reviewer-rework" and unit["rework_count"] < state["max_reworks"]:
            unit["status"] = "REWORK_PENDING"
            unit["next_role"] = "AUTHOR_REWORK"
        else:
            unit["status"] = "DIAGNOSIS_REQUIRED"
            unit["next_role"] = None
    elif decision == "BLOCKED":
        auto_rework = (
            state.get("quality_debt_mode") == "auto-accept-after-two-reworks"
            and state.get("role_flow") == "author-reviewer-rework"
            and bool(unresolved_findings(unit))
            and all(item.get("severity") != "P0" for item in unresolved_findings(unit))
            and unit.get("rework_count", 0) < state.get("max_reworks", 0)
        )
        if auto_rework:
            unit["status"] = "REWORK_PENDING"
            unit["next_role"] = "AUTHOR_REWORK"
        else:
            unit["status"] = "BLOCKED"
            unit["next_role"] = None
    else:
        raise RuntimeContractError(f"REVIEW_DECISION_INVALID:{decision}")


def accept_response(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    response_path: Path,
) -> dict[str, Any]:
    from runtime.code_execution import is_code_stage

    if is_code_stage(state.get("stage", "")) and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        raise RuntimeContractError("CODE_STAGE_REQUIRES_ACCEPT_CODE")
    response = read_json(response_path.resolve())
    response_errors = validate_schema_file(response, skill_root / "schemas/execution/agent-response.schema.json")
    if response_errors:
        raise RuntimeContractError(f"RESPONSE_SCHEMA_INVALID:{'|'.join(response_errors)}")
    request_path: Path | None = None
    for item in state.get("stage_roles", []):
        if item.get("status") == "WAITING_FOR_AGENT" and item.get("request_path"):
            candidate = read_json(Path(item["request_path"]))
            if candidate.get("request_id") == response.get("request_id"):
                request_path = Path(item["request_path"])
                break
    if request_path is None:
        for unit in state["units"].values():
            if unit.get("status") == "WAITING_FOR_AGENT" and unit.get("request_path"):
                candidate = read_json(Path(unit["request_path"]))
                if candidate.get("request_id") == response.get("request_id"):
                    request_path = Path(unit["request_path"])
                    break
    if request_path is None:
        raise RuntimeContractError("RESPONSE_REQUEST_NOT_ACTIVE")
    request = read_json(request_path)
    request["_path"] = str(request_path.resolve())
    runtime_errors = validate_schema(response, request["response_schema"], skill_root)
    if runtime_errors:
        raise RuntimeContractError(f"RUNTIME_RESPONSE_SCHEMA_INVALID:{'|'.join(runtime_errors)}")
    _validate_response_identity(response, request)
    _validate_exact_reissue_response(request, response)
    scope, target = _find_target(state, request)
    role = request["role"]
    profile = load_profile(skill_root, state["stage"])
    if scope == "stage":
        _validate_stage_role_payload(skill_root, request, response)
    elif role == "AUTHOR":
        if response["decision"] != "ACCEPTED" or not isinstance(response.get("artifact"), dict):
            raise RuntimeContractError("AUTHOR_ARTIFACT_REQUIRED")
    elif role in {"REVIEWER", "REVIEWER_REGRESSION"}:
        response["findings"], pointer_changes = canonicalize_findings(
            response.get("findings", []), request.get("current_artifact")
        )
        if pointer_changes:
            record_event(
                state,
                "ARTIFACT_POINTERS_NORMALIZED",
                {"unit_id": request["unit_id"], "role": role, "changes": pointer_changes, "source": "reviewer_response"},
            )
        _validate_findings(skill_root, response.get("findings", []))
        _validate_review_payload(target, response)
    elif role == "AUTHOR_REWORK":
        if response["decision"] != "ACCEPTED":
            raise RuntimeContractError("REWORK_DECISION_MUST_BE_ACCEPTED")
        target["findings"], finding_pointer_changes = canonicalize_findings(
            target.get("findings", []), read_json(Path(target["artifact_path"]))
        )
        response["patches"], patch_pointer_changes = canonicalize_patches(response.get("patches", []))
        pointer_changes = finding_pointer_changes + patch_pointer_changes
        if pointer_changes:
            record_event(
                state,
                "ARTIFACT_POINTERS_NORMALIZED",
                {"unit_id": request["unit_id"], "role": role, "changes": pointer_changes, "source": "rework_response"},
            )
        patch_schema = skill_root / "schemas/review/rework-patch.schema.json"
        for patch in response.get("patches", []):
            errors = validate_schema_file(patch, patch_schema)
            if errors:
                raise RuntimeContractError(f"PATCH_SCHEMA_INVALID:{'|'.join(errors)}")
        required_finding_ids = {
            item["finding_id"]
            for item in target.get("findings", [])
            if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
        }
        covered_finding_ids = {
            finding_id
            for patch in response.get("patches", [])
            for finding_id in patch.get("finding_ids", [])
        }
        missing_finding_ids = sorted(required_finding_ids - covered_finding_ids)
        if missing_finding_ids:
            raise RuntimeContractError(
                "REWORK_FINDING_COVERAGE_MISSING:" + ",".join(missing_finding_ids)
            )
        apply_patches(read_json(Path(target["artifact_path"])), target["findings"], response.get("patches", []))
    else:
        raise RuntimeContractError(f"UNSUPPORTED_CORE_ROLE:{role}")
    response_scope = request["unit_id"] + (f"-{target['shard_id']}" if scope == "stage" and target.get("shard_id") else "")
    response_cycle_suffix = f"-CYCLE-{target['rework_cycle']}" if target.get("rework_cycle") else ""
    formal_response_path = session_dir / "responses" / f"{response_scope}-{request['role']}{response_cycle_suffix}-{target['attempt']}.json"
    if formal_response_path.exists() and formal_response_path.resolve() != response_path.resolve():
        raise RuntimeContractError(f"RESPONSE_PATH_COLLISION:{formal_response_path.resolve()}")
    atomic_write_json(formal_response_path, response)
    # Provider decision is evidence, not Runtime state.  Persist both axes
    # independently so ACCEPTED can never be confused with PASS.
    target["agent_decision"] = response["decision"]
    if scope == "stage":
        decision = response["decision"]
        if request["role"] in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
            target["findings"] = json.loads(json.dumps(response.get("findings", [])))
            if decision == "PASS_WITH_DEBT":
                debt = _reviewer_debt_record(state, request, response, formal_response_path, "stage")
                target.setdefault("debt", []).append(debt)
                state.setdefault("stage_debt", []).append(debt)
                target["status"] = "PASS_WITH_DEBT"
                record_event(
                    state,
                    "STAGE_ROLE_DEBT_RECORDED",
                    {"role": request["role"], "unit_id": request["unit_id"], "debt_id": debt["debt_id"]},
                )
            elif decision == "REWORK_REQUIRED":
                target["response_path"] = str(formal_response_path.resolve())
                eligible_candidates = _project_open_reconciliation_debt_candidates(request, response)
                rework_exhausted = (
                    _completed_domain_rework_cycles(state, request["unit_id"])
                    >= _knowledge_rework_limit(state)
                )
                debt_resolution = None
                if rework_exhausted and eligible_candidates:
                    debt_resolution = "AUTO_ACCEPT_PROJECT_OPEN_RECONCILIATION_DEBT"
                elif rework_exhausted:
                    debt_resolution = _knowledge_review_boundary_debt_resolution(
                        state, response, rework_exhausted
                    )
                if debt_resolution:
                    debt = _reviewer_debt_record(
                        state,
                        request,
                        response,
                        formal_response_path,
                        "stage",
                        debt_resolution,
                    )
                    if eligible_candidates:
                        debt["candidate_ids"] = eligible_candidates
                    target.setdefault("debt", []).append(debt)
                    state.setdefault("stage_debt", []).append(debt)
                    target["status"] = "PASS_WITH_DEBT"
                    state["status"] = "RUNNING"
                    state["last_error"] = None
                    record_event(state, "KNOWLEDGE_REVIEW_DEBT_AUTO_ACCEPTED", {
                        "unit_id": request["unit_id"],
                        "role": request["role"],
                        "debt_id": debt["debt_id"],
                        "resolution": debt_resolution,
                        "candidate_ids": eligible_candidates or [],
                        "finding_ids": debt["finding_ids"],
                        "response_sha256": debt["response_sha256"],
                    })
                    record_event(state, "STAGE_ROLE_ACCEPTED", {
                        "request_id": request["request_id"],
                        "role_instance_id": request["role_instance_id"],
                        "unit_id": request["unit_id"],
                        "role": request["role"],
                        "decision": decision,
                        "effective_decision": "PASS_WITH_DEBT",
                        "metrics": response.get("metrics"),
                    })
                    return {"status": "PASS_WITH_DEBT", "scope": "stage", "role": request["role"]}
                routed_status = _route_domain_review_rework(state, target, response)
                state["last_error"] = None
                record_event(state, "STAGE_ROLE_ACCEPTED", {"request_id": request["request_id"], "role_instance_id": request["role_instance_id"], "unit_id": request["unit_id"], "role": request["role"], "decision": decision, "metrics": response.get("metrics")})
                return {"status": routed_status, "scope": "stage", "role": request["role"]}
            elif decision != "PASS":
                target["status"] = "BLOCKED"
                state["status"] = "BLOCKED"
            else:
                target["status"] = "PASS"
        elif decision not in {"ACCEPTED", "PASS"}:
            target["status"] = "BLOCKED"
            state["status"] = "BLOCKED"
        else:
            target["status"] = "PASS"
        target["response_path"] = str(formal_response_path.resolve())
        state["last_error"] = None
        record_event(state, "STAGE_ROLE_ACCEPTED", {"request_id": request["request_id"], "role_instance_id": request["role_instance_id"], "unit_id": request["unit_id"], "role": request["role"], "decision": decision, "metrics": response.get("metrics")})
        refresh_stage_status(state)
        return {"status": target["status"], "scope": "stage", "role": request["role"]}

    unit = target
    if role == "AUTHOR":
        artifact = response["artifact"]
        gate_knowledge_context = _knowledge_context(state, unit["unit_id"])
        if profile["stage"] == "master-prd":
            gate_knowledge_context["frozen_author_baseline"] = (
                _frozen_author_semantic_baseline(gate_knowledge_context)
            )
            artifact, materialization = _materialize_frozen_author_contract(
                skill_root, gate_knowledge_context, _registry_plan(state, unit["unit_id"]), artifact,
            )
            if materialization and materialization["before_sha256"] != materialization["after_sha256"]:
                receipt_path = session_dir / "evidence" / f"{request['request_id']}-author-materialization.json"
                atomic_write_json(receipt_path, materialization)
                record_event(state, "FROZEN_AUTHOR_CONTRACT_MATERIALIZED", {
                    "unit_id": unit["unit_id"], "request_id": request["request_id"],
                    "receipt_path": str(receipt_path.resolve()),
                    "receipt_sha256": sha256_file(receipt_path),
                })
        trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
        candidate_gate_name = f"{unit['unit_id']}-{request['request_id']}-candidate-gate.json"
        gate = run_artifact_gate(
            skill_root,
            session_dir,
            profile,
            unit["unit_id"],
            artifact,
            _oracle_expectations(state),
            trace_external_ids,
            _registry_plan(state, unit["unit_id"]),
            gate_knowledge_context,
            trace_external_elements,
        )
        if gate["status"] != "PASS" and gate.get("route") == "HARD_BLOCK":
            if _author_gate_rework_available(state, unit) and not _frozen_contract_gate_failure(gate):
                _route_author_gate_failure(session_dir, state, unit, artifact, gate)
            else:
                _persist_artifact(session_dir, unit, artifact)
                unit["gate_path"] = gate["path"]
                unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
                unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
                unit["findings"] = _local_gate_findings(gate, hard_only=True, artifact=artifact)
                unit["local_gate_route"] = gate.get("route")
                unit["status"] = "BLOCKED"
                unit["next_role"] = None
        elif (
            gate["status"] != "PASS"
            and state["role_flow"] == "author-only"
            and state.get("completion_policy", "strict") != "pass-or-debt"
        ):
            unit["status"] = "BLOCKED"
            unit["next_role"] = None
        else:
            _persist_artifact(session_dir, unit, artifact)
            unit["gate_path"] = gate["path"]
            unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
            unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
            unit["findings"] = _local_gate_findings(gate) if gate["status"] != "PASS" else []
            if state["role_flow"] == "author-only":
                if gate["status"] == "PASS":
                    unit["status"] = "PASS"
                elif state.get("completion_policy", "strict") == "pass-or-debt":
                    debt = _local_gate_debt_record(state, unit, gate)
                    unit.setdefault("debt", []).append(debt)
                    unit["status"] = "PASS_WITH_DEBT"
                    record_event(state, "AUTHOR_ONLY_GATE_DEBT_RECORDED", {
                        "unit_id": unit["unit_id"],
                        "debt_id": debt["debt_id"],
                        "gate_path": debt["gate_path"],
                        "gate_sha256": debt["gate_sha256"],
                    })
                else:
                    unit["status"] = "BLOCKED"
                unit["next_role"] = None
            else:
                unit["status"] = "REVIEW_PENDING"
                unit["next_role"] = "REVIEWER"
    elif role in {"REVIEWER", "REVIEWER_REGRESSION"}:
        auto_debt_resolution = _review_auto_debt_resolution(state, unit, response)
        debt = (
            _reviewer_debt_record(
                state,
                request,
                response,
                formal_response_path,
                "unit",
                auto_debt_resolution,
            )
            if response["decision"] == "PASS_WITH_DEBT" or auto_debt_resolution
            else None
        )
        _review_transition(state, unit, response, debt)
        if debt is not None:
            if auto_debt_resolution:
                record_event(state, "QUALITY_DEBT_AUTO_ACCEPTED", {
                    "unit_id": unit["unit_id"], "role": role,
                    "original_decision": response["decision"], "debt_id": debt["debt_id"],
                    "resolution": auto_debt_resolution,
                })
            record_event(
                state,
                "UNIT_REVIEWER_DEBT_RECORDED",
                {"unit_id": unit["unit_id"], "role": role, "debt_id": debt["debt_id"]},
            )
    elif role == "AUTHOR_REWORK":
        _refresh_stale_local_gate_findings(state, unit)
        artifact = read_json(Path(unit["artifact_path"]))
        candidate, receipt = apply_patches(artifact, unit["findings"], response.get("patches", []))
        gate_knowledge_context = _knowledge_context(state, unit["unit_id"])
        if profile["stage"] == "master-prd":
            gate_knowledge_context["frozen_author_baseline"] = (
                _frozen_author_semantic_baseline(gate_knowledge_context)
            )
            candidate, materialization = _materialize_frozen_author_contract(
                skill_root, gate_knowledge_context, _registry_plan(state, unit["unit_id"]), candidate,
            )
            if materialization and materialization["before_sha256"] != materialization["after_sha256"]:
                materialization_path = session_dir / "evidence" / f"{request['request_id']}-author-materialization.json"
                atomic_write_json(materialization_path, materialization)
                record_event(state, "FROZEN_AUTHOR_CONTRACT_MATERIALIZED", {
                    "unit_id": unit["unit_id"], "request_id": request["request_id"],
                    "receipt_path": str(materialization_path.resolve()),
                    "receipt_sha256": sha256_file(materialization_path),
                })
        trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
        candidate_gate_name = f"{unit['unit_id']}-{request['request_id']}-candidate-gate.json"
        gate = run_artifact_gate(
            skill_root,
            session_dir,
            profile,
            unit["unit_id"],
            candidate,
            _oracle_expectations(state),
            trace_external_ids,
            _registry_plan(state, unit["unit_id"]),
            gate_knowledge_context,
            trace_external_elements,
            persist_registry=False,
            evidence_name=candidate_gate_name,
        )
        unit["rework_count"] += 1
        if gate["status"] != "PASS" and gate.get("route") == "HARD_BLOCK":
            rejected_path = (
                session_dir / "evidence"
                / f"{unit['unit_id']}-rework-{unit['rework_count']}-rejected-candidate.json"
            )
            atomic_write_json(rejected_path, candidate)
            rejection = {
                "schema_version": 1,
                "status": "REJECTED",
                "reason": "HARD_GATE_FAILED_BEFORE_COMMIT",
                "unit_id": unit["unit_id"],
                "request_id": request["request_id"],
                "candidate_path": str(rejected_path.resolve()),
                "candidate_sha256": sha256_file(rejected_path),
                "candidate_gate_path": gate["path"],
                "candidate_gate_sha256": sha256_file(Path(gate["path"])),
                "preserved_artifact_path": unit["artifact_path"],
                "preserved_artifact_sha256": sha256_file(Path(unit["artifact_path"])),
            }
            rejection_path = (
                session_dir / "evidence"
                / f"{unit['unit_id']}-rework-{unit['rework_count']}-rejection.json"
            )
            atomic_write_json(rejection_path, rejection)
            unit.setdefault("rejected_rework_candidates", []).append({
                "request_id": request["request_id"],
                "candidate_path": rejection["candidate_path"],
                "candidate_sha256": rejection["candidate_sha256"],
                "gate_path": rejection["candidate_gate_path"],
                "gate_sha256": rejection["candidate_gate_sha256"],
                "receipt_path": str(rejection_path.resolve()),
                "receipt_sha256": sha256_file(rejection_path),
            })
            if _author_gate_rework_available(state, unit) and not _frozen_contract_gate_failure(gate):
                unit["status"] = "REWORK_PENDING"
                unit["next_role"] = "AUTHOR_REWORK"
            else:
                unit["status"] = "BLOCKED"
                unit["next_role"] = None
            record_event(state, "AUTHOR_REWORK_CANDIDATE_REJECTED", {
                "unit_id": unit["unit_id"],
                "request_id": request["request_id"],
                "candidate_gate_path": gate["path"],
                "rejection_receipt_path": str(rejection_path.resolve()),
                "preserved_artifact_sha256": rejection["preserved_artifact_sha256"],
            })
        else:
            # Commit-capable candidates rerun the deterministic Gate so the
            # canonical Gate and knowledge registry are updated atomically with
            # the accepted Artifact.  A hard-failed candidate never reaches here.
            gate = run_artifact_gate(
                skill_root,
                session_dir,
                profile,
                unit["unit_id"],
                candidate,
                _oracle_expectations(state),
                trace_external_ids,
                _registry_plan(state, unit["unit_id"]),
                gate_knowledge_context,
                trace_external_elements,
            )
        if gate["status"] != "PASS" and gate.get("route") == "HARD_BLOCK":
            pass
        elif gate["status"] != "PASS":
            if gate.get("route") == "REVIEW_WITH_FINDINGS" and state["role_flow"] == "author-only":
                _persist_artifact(session_dir, unit, candidate)
                unit["gate_path"] = gate["path"]
                unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
                unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
                unit["findings"] = _local_gate_findings(gate)
                unit["local_gate_route"] = gate.get("route")
                if state.get("completion_policy", "strict") == "pass-or-debt":
                    debt = _local_gate_debt_record(state, unit, gate)
                    unit.setdefault("debt", []).append(debt)
                    unit["status"] = "PASS_WITH_DEBT"
                else:
                    unit["status"] = "BLOCKED"
                unit["next_role"] = None
            elif gate.get("route") == "REVIEW_WITH_FINDINGS":
                _persist_artifact(session_dir, unit, candidate)
                unit["gate_path"] = gate["path"]
                unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
                unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
                unit["findings"] = _local_gate_findings(gate)
                unit["local_gate_route"] = gate.get("route")
                unit["status"] = "REGRESSION_PENDING"
                unit["next_role"] = "REVIEWER_REGRESSION"
            elif _author_gate_rework_available(state, unit) and not _frozen_contract_gate_failure(gate):
                _route_author_gate_failure(session_dir, state, unit, candidate, gate)
            else:
                _persist_artifact(session_dir, unit, candidate)
                unit["gate_path"] = gate["path"]
                unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
                unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
                unit["findings"] = _local_gate_findings(gate, hard_only=True, artifact=candidate)
                unit["local_gate_route"] = gate.get("route")
                unit["status"] = "BLOCKED"
                unit["next_role"] = None
        else:
            _persist_artifact(session_dir, unit, candidate)
            unit["gate_path"] = gate["path"]
            unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
            unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
            if state["role_flow"] == "author-only":
                unit["findings"] = []
                unit["local_gate_route"] = gate.get("route")
                unit["status"] = "PASS"
                unit["next_role"] = None
            else:
                unit["status"] = "REGRESSION_PENDING"
                unit["next_role"] = "REVIEWER_REGRESSION"
        receipt_path = session_dir / "evidence" / f"{unit['unit_id']}-rework-{unit['rework_count']}.json"
        atomic_write_json(receipt_path, receipt)
    else:
        raise RuntimeContractError(f"UNSUPPORTED_CORE_ROLE:{role}")
    unit["history"].append(
        {
            "role": role,
            "request_id": request["request_id"],
            "request_path": str(request_path.resolve()),
            "response_path": str(formal_response_path.resolve()),
            "decision": response["decision"],
        }
    )
    record_event(
        state,
        "AGENT_RESPONSE_ACCEPTED",
        {"request_id": request["request_id"], "role_instance_id": request["role_instance_id"], "unit_id": unit["unit_id"], "role": role, "decision": response["decision"], "unit_status": unit["status"], "metrics": response.get("metrics")},
    )
    state["last_error"] = None
    refresh_stage_status(state)
    return {"status": unit["status"], "scope": "unit", "unit_id": unit["unit_id"], "next_role": unit["next_role"]}


def apply_exact_reissue_without_model(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    request_id: str,
    reason: str,
) -> dict[str, Any]:
    """Materialize and accept one authorized accepted-Author Gate correction locally."""
    if not request_id.strip() or not reason.strip():
        raise RuntimeContractError("EXACT_GATE_CORRECTION_FIELDS_REQUIRED")
    matches: list[tuple[dict[str, Any], dict[str, Any], Path]] = []
    for unit in state.get("units", {}).values():
        request_path = Path(str(unit.get("request_path", "")))
        if unit.get("status") != "WAITING_FOR_AGENT" or not request_path.is_file():
            continue
        request = read_json(request_path)
        if request.get("request_id") == request_id:
            matches.append((unit, request, request_path))
    if len(matches) != 1:
        raise RuntimeContractError(f"EXACT_GATE_CORRECTION_ACTIVE_REQUEST_NOT_FOUND:{request_id}")
    unit, request, request_path = matches[0]
    context = request.get("reissue_context")
    if (
        request.get("role") != "AUTHOR"
        or request.get("model_interaction_budget") != 0
        or not isinstance(context, dict)
        or context.get("recovery_source") != "ACCEPTED_AUTHOR_GATE_HARD_BLOCK"
    ):
        raise RuntimeContractError("EXACT_GATE_CORRECTION_CONTEXT_REQUIRED")
    receipt_path = Path(str(context.get("receipt_path", "")))
    if not receipt_path.is_file() or sha256_file(receipt_path) != context.get("receipt_sha256"):
        raise RuntimeContractError("REISSUE_CORRECTION_RECEIPT_HASH_DRIFT")
    prior_gate_path = Path(str(context.get("prior_gate_path", "")))
    if not prior_gate_path.is_file() or sha256_file(prior_gate_path) != context.get("prior_gate_sha256"):
        raise RuntimeContractError("EXACT_GATE_CORRECTION_PRIOR_GATE_HASH_DRIFT")
    response = json.loads(json.dumps(context.get("base_response")))
    if not isinstance(response, dict):
        raise RuntimeContractError("REISSUE_CORRECTION_BASE_RESPONSE_VALUE_DRIFT")
    for change in context.get("allowed_changes", []):
        _replace_pointer(response, change["json_pointer"], change.get("before"), change.get("after"))
    response["request_id"] = request["request_id"]
    response["role_instance_id"] = request["role_instance_id"]
    response.pop("metrics", None)
    materialized_dir = session_dir.resolve() / "evidence" / "accepted-gate-corrections"
    materialized_path = materialized_dir / f"{request_id}.response.json"
    if materialized_path.exists():
        raise RuntimeContractError(f"EXACT_GATE_CORRECTION_RESPONSE_EXISTS:{request_id}")
    atomic_write_json(materialized_path, response)
    original_history_sha256 = sha256_value(unit.get("history", []))
    accepted = accept_response(skill_root, session_dir, state, materialized_path)
    history = unit.get("history", [])
    if not history or history[-1].get("request_id") != request_id:
        raise RuntimeContractError("EXACT_GATE_CORRECTION_HISTORY_BINDING_MISSING")
    corrected_response_path = Path(history[-1]["response_path"])
    corrected_gate_path = session_dir.resolve() / "evidence" / f"{unit['unit_id']}-gate.json"
    if not corrected_gate_path.is_file():
        raise RuntimeContractError("EXACT_GATE_CORRECTION_REPLAYED_GATE_MISSING")
    identity = {
        "request_id": request_id,
        "request_sha256": sha256_file(request_path),
        "corrected_response_sha256": sha256_file(corrected_response_path),
        "corrected_gate_sha256": sha256_file(corrected_gate_path),
        "correction_receipt_id": context["receipt_id"],
    }
    transaction_id = f"AGC-{sha256_value(identity)[:24].upper()}"
    transaction_path = materialized_dir / f"{transaction_id}.json"
    transaction = {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "status": "PASS",
        "mode": "ACCEPTED_AUTHOR_GATE_EXACT_CORRECTION_V1",
        "unit_id": unit["unit_id"],
        "base_request_id": context["base_request_id"],
        "base_response_path": context["accepted_response_path"],
        "base_response_sha256": context["accepted_response_sha256"],
        "prior_history_sha256": original_history_sha256,
        "prior_gate_path": context["prior_gate_path"],
        "prior_gate_sha256": context["prior_gate_sha256"],
        "correction_receipt_id": context["receipt_id"],
        "correction_receipt_path": context["receipt_path"],
        "correction_receipt_sha256": context["receipt_sha256"],
        "allowed_changes": context["allowed_changes"],
        "corrected_request_id": request_id,
        "corrected_request_path": str(request_path.resolve()),
        "corrected_request_sha256": identity["request_sha256"],
        "materialized_response_path": str(materialized_path.resolve()),
        "materialized_response_sha256": sha256_file(materialized_path),
        "corrected_response_path": str(corrected_response_path.resolve()),
        "corrected_response_sha256": identity["corrected_response_sha256"],
        "corrected_gate_path": str(corrected_gate_path.resolve()),
        "corrected_gate_sha256": identity["corrected_gate_sha256"],
        "resulting_unit_status": accepted["status"],
        "provider_model_calls": 0,
        "controller_model_calls": 0,
        "preserve_all_other_response_fields": True,
        "reason": reason,
    }
    atomic_write_json(transaction_path, transaction)
    binding = {
        "transaction_id": transaction_id,
        "transaction_path": str(transaction_path.resolve()),
        "transaction_sha256": sha256_file(transaction_path),
        "unit_id": unit["unit_id"],
        "request_id": request_id,
    }
    state.setdefault("accepted_gate_corrections", []).append(binding)
    record_event(state, "ACCEPTED_AUTHOR_GATE_EXACT_CORRECTION_APPLIED", {
        **binding,
        "resulting_unit_status": accepted["status"],
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    })
    return {
        **accepted,
        **binding,
        "response_path": str(corrected_response_path.resolve()),
        "gate_path": str(corrected_gate_path.resolve()),
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    }


def apply_exact_registrar_correction_without_model(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    unit_id: str,
    correction_path: Path,
    reason: str,
) -> dict[str, Any]:
    """Correct one accepted Registrar response and replay its Author Gate without a model."""
    if not unit_id.strip() or not reason.strip():
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_FIELDS_REQUIRED")
    session_dir = session_dir.resolve()
    unit = get_unit(state, unit_id)
    matches = [
        item
        for item in state.get("stage_roles", [])
        if item.get("role") == "KNOWLEDGE_REGISTRAR"
        and item.get("unit_id") == unit_id
        and item.get("status") in PASSING_STATUSES
    ]
    if len(matches) != 1:
        raise RuntimeContractError(f"REGISTRAR_EXACT_CORRECTION_ROLE_NOT_UNIQUE:{unit_id}")
    registrar = matches[0]
    request_path = Path(str(registrar.get("request_path", ""))).resolve()
    response_path = Path(str(registrar.get("response_path", ""))).resolve()
    if not request_path.is_file():
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_REQUEST_MISSING")
    if not response_path.is_file():
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_RESPONSE_MISSING")
    request = read_json(request_path)
    if request.get("role") != "KNOWLEDGE_REGISTRAR" or request.get("unit_id") != unit_id:
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_IDENTITY_MISMATCH")
    base_request_id = request.get("request_id")
    if not isinstance(base_request_id, str):
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_REQUEST_ID_MISSING")
    gate_path = Path(str(unit.get("gate_path") or session_dir / "evidence" / f"{unit_id}-gate.json"))
    if not gate_path.is_file():
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_GATE_MISSING")
    prior_gate = read_json(gate_path)
    if not any(item.get("code") == "KNOWLEDGE_REGISTRY_INVALID" for item in prior_gate.get("errors", [])):
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_GATE_ERROR_REQUIRED")
    artifact_path = Path(str(unit.get("artifact_path", ""))).resolve()
    if not artifact_path.is_file():
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_ARTIFACT_MISSING")
    artifact = read_json(artifact_path)
    if sha256_value(artifact) != unit.get("artifact_sha256"):
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_ARTIFACT_HASH_DRIFT")

    correction_contract = read_json(Path(correction_path).resolve())
    if Path(str(correction_contract.get("base_response_path", ""))).resolve() != response_path:
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_BASE_RESPONSE_MISMATCH")
    correction_context = build_reissue_correction_context(
        session_dir,
        state,
        base_request_id,
        reason,
        correction_path,
    )
    corrected_response = json.loads(json.dumps(correction_context["base_response"]))
    for change in correction_context["allowed_changes"]:
        _replace_pointer(
            corrected_response,
            change["json_pointer"],
            change.get("before"),
            change.get("after"),
        )
    response_errors = validate_schema_file(
        corrected_response,
        skill_root / "schemas/execution/agent-response.schema.json",
    )
    if response_errors:
        raise RuntimeContractError(
            f"REGISTRAR_EXACT_CORRECTION_RESPONSE_SCHEMA_INVALID:{'|'.join(response_errors)}"
        )
    runtime_errors = validate_schema(corrected_response, request["response_schema"], skill_root)
    if runtime_errors:
        raise RuntimeContractError(
            f"REGISTRAR_EXACT_CORRECTION_RUNTIME_SCHEMA_INVALID:{'|'.join(runtime_errors)}"
        )
    _validate_response_identity(corrected_response, request)
    _validate_stage_role_payload(skill_root, request, corrected_response)

    transaction_dir = session_dir / "evidence" / "accepted-registrar-corrections"
    materialized_path = transaction_dir / f"{base_request_id}.response.json"
    prior_gate_path = transaction_dir / f"{base_request_id}.before-gate.json"
    after_gate_path = transaction_dir / f"{base_request_id}.after-gate.json"
    if any(path.exists() for path in (materialized_path, prior_gate_path, after_gate_path)):
        raise RuntimeContractError(f"REGISTRAR_EXACT_CORRECTION_TRANSACTION_EXISTS:{base_request_id}")
    atomic_write_json(materialized_path, corrected_response)
    atomic_write_json(prior_gate_path, prior_gate)
    original_response_sha256 = sha256_file(response_path)
    if original_response_sha256 != correction_context["base_response_sha256"]:
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_ORIGINAL_RESPONSE_HASH_DRIFT")

    prior_unit_sha256 = sha256_value(unit)
    prior_debt = json.loads(json.dumps(unit.get("debt", [])))
    profile = load_profile(skill_root, state["stage"])
    trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
    gate = run_artifact_gate(
        skill_root,
        session_dir,
        profile,
        unit_id,
        artifact,
        _oracle_expectations(state),
        trace_external_ids,
        corrected_response["artifact"],
        _knowledge_context(state, unit_id),
        trace_external_elements,
    )
    atomic_write_json(after_gate_path, read_json(Path(gate["path"])))
    registrar["response_path"] = str(materialized_path.resolve())
    unit["gate_path"] = gate["path"]
    unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
    unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
    unit["local_gate_route"] = gate.get("route")
    unit["findings"] = _local_gate_findings(gate) if gate["status"] != "PASS" else []
    unit["next_role"] = None
    unit["debt"] = [
        item
        for item in unit.get("debt", [])
        if not (
            item.get("role") == "AUTHOR"
            and item.get("resolution") == "AUTHOR_ONLY_SOFT_GATE_DEBT"
            and item.get("gate_path") == str(gate_path.resolve())
        )
    ]
    if gate["status"] == "PASS":
        unit["status"] = "PASS_WITH_DEBT" if unit.get("debt") else "PASS"
    elif gate.get("route") == "REVIEW_WITH_FINDINGS" and state.get("completion_policy") == "pass-or-debt":
        debt = _local_gate_debt_record(state, unit, gate)
        unit.setdefault("debt", []).append(debt)
        unit["status"] = "PASS_WITH_DEBT"
    else:
        unit["status"] = "BLOCKED"
    state["last_error"] = (
        None
        if unit["status"] in PASSING_STATUSES
        else {
            "error": "REGISTRAR_EXACT_CORRECTION_GATE_HARD_BLOCK",
            "failure_class": "REGISTRAR_EXACT_CORRECTION_GATE_HARD_BLOCK",
            "blocked": True,
            "recoverable": False,
            "unit_id": unit_id,
            "gate_path": str(Path(gate["path"]).resolve()),
            "gate_sha256": sha256_file(Path(gate["path"])),
            "controller_model_calls": 0,
        }
    )
    refresh_stage_status(state)

    identity = {
        "request_id": base_request_id,
        "original_response_sha256": original_response_sha256,
        "corrected_response_sha256": sha256_file(materialized_path),
        "correction_receipt_id": correction_context["receipt_id"],
        "replayed_gate_sha256": sha256_file(Path(gate["path"])),
    }
    transaction_id = f"RGC-{sha256_value(identity)[:24].upper()}"
    transaction_path = transaction_dir / f"{transaction_id}.json"
    transaction = {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "status": "PASS" if unit["status"] in PASSING_STATUSES else "BLOCKED",
        "mode": "ACCEPTED_REGISTRAR_EXACT_CORRECTION_V1",
        "stage": state["stage"],
        "unit_id": unit_id,
        "request_id": base_request_id,
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "original_response_path": str(response_path),
        "original_response_sha256": original_response_sha256,
        "materialized_response_path": str(materialized_path.resolve()),
        "materialized_response_sha256": sha256_file(materialized_path),
        "correction_receipt_id": correction_context["receipt_id"],
        "correction_receipt_path": correction_context["receipt_path"],
        "correction_receipt_sha256": correction_context["receipt_sha256"],
        "allowed_changes": correction_context["allowed_changes"],
        "preserve_all_other_response_fields": True,
        "prior_gate_path": str(prior_gate_path.resolve()),
        "prior_gate_sha256": sha256_file(prior_gate_path),
        "replayed_gate_path": str(after_gate_path.resolve()),
        "replayed_gate_sha256": sha256_file(after_gate_path),
        "canonical_gate_path": str(Path(gate["path"]).resolve()),
        "canonical_gate_sha256": sha256_file(Path(gate["path"])),
        "knowledge_registry_path": gate.get("knowledge_registry_path"),
        "knowledge_registry_sha256": gate.get("knowledge_registry_sha256"),
        "prior_unit_sha256": prior_unit_sha256,
        "prior_debt_sha256": sha256_value(prior_debt),
        "resulting_unit_sha256": sha256_value(unit),
        "resulting_unit_status": unit["status"],
        "provider_model_calls": 0,
        "controller_model_calls": 0,
        "reason": reason,
    }
    atomic_write_json(transaction_path, transaction)
    if sha256_file(response_path) != original_response_sha256:
        raise RuntimeContractError("REGISTRAR_EXACT_CORRECTION_ORIGINAL_RESPONSE_MUTATED")
    binding = {
        "transaction_id": transaction_id,
        "transaction_path": str(transaction_path.resolve()),
        "transaction_sha256": sha256_file(transaction_path),
        "unit_id": unit_id,
        "request_id": base_request_id,
    }
    state.setdefault("accepted_registrar_corrections", []).append(binding)
    record_event(state, "ACCEPTED_REGISTRAR_EXACT_CORRECTION_APPLIED", {
        **binding,
        "resulting_unit_status": unit["status"],
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    })
    return {
        "status": unit["status"],
        **binding,
        "response_path": str(materialized_path.resolve()),
        "gate_path": str(Path(gate["path"]).resolve()),
        "knowledge_registry_path": gate.get("knowledge_registry_path"),
        "knowledge_registry_sha256": gate.get("knowledge_registry_sha256"),
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    }


def apply_exact_trace_correction_without_model(
    skill_root: Path,
    session_dir: Path,
    state: dict[str, Any],
    correction_path: Path,
    reason: str,
) -> dict[str, Any]:
    """Add only authorized local edges required by a failed Delivery Trace."""
    if not reason.strip():
        raise RuntimeContractError("TRACE_CORRECTION_REASON_REQUIRED")
    session_dir = session_dir.resolve()
    resolved_contract = correction_path.resolve()
    try:
        resolved_contract.relative_to(session_dir)
    except ValueError as exc:
        raise RuntimeContractError("TRACE_CORRECTION_MUST_BE_SESSION_LOCAL") from exc
    contract = read_json(resolved_contract)
    schema_errors = validate_schema_file(
        contract,
        skill_root / "schemas/execution/authorized-trace-correction.schema.json",
    )
    if schema_errors:
        raise RuntimeContractError(
            "TRACE_CORRECTION_SCHEMA_INVALID:" + "|".join(schema_errors)
        )
    trace_path = Path(contract["base_trace_path"]).resolve()
    expected_trace_path = session_dir / "delivery" / "delivery-trace.json"
    if trace_path != expected_trace_path or not trace_path.is_file():
        raise RuntimeContractError("TRACE_CORRECTION_BASE_TRACE_INVALID")
    if sha256_file(trace_path) != contract["base_trace_sha256"]:
        raise RuntimeContractError("TRACE_CORRECTION_BASE_TRACE_HASH_DRIFT")
    base_trace = read_json(trace_path)
    if base_trace.get("status") != "FAIL":
        raise RuntimeContractError("TRACE_CORRECTION_REQUIRES_FAILED_TRACE")
    missing_requirements = {
        (item.get("id"), downstream_kind)
        for item in base_trace.get("errors", [])
        if item.get("code") == "TRACE_REQUIRED_DOWNSTREAM_MISSING"
        and isinstance(item.get("id"), str)
        for downstream_kind in item.get("required_downstream", [])
        if isinstance(downstream_kind, str)
    }
    if not missing_requirements:
        raise RuntimeContractError("TRACE_CORRECTION_NO_MISSING_DOWNSTREAM_REQUIREMENTS")
    unit_changes = contract["unit_changes"]
    unit_ids = [item["unit_id"] for item in unit_changes]
    if len(unit_ids) != len(set(unit_ids)):
        raise RuntimeContractError("TRACE_CORRECTION_UNIT_DUPLICATE")

    contract_sha256 = sha256_file(resolved_contract)
    transaction_id = f"ATC-{sha256_value({'contract_sha256': contract_sha256, 'reason': reason})[:24].upper()}"
    transaction_dir = session_dir / "evidence" / "trace-corrections" / transaction_id
    staged_dir = transaction_dir / "staged"
    profile = load_profile(skill_root, state["stage"])
    trace_external_ids, trace_external_elements = _gate_trace_external_context(state)
    prepared: list[dict[str, Any]] = []
    covered_requirements: set[tuple[str, str]] = set()
    for unit_change in unit_changes:
        unit = get_unit(state, unit_change["unit_id"])
        if unit.get("status") not in PASSING_STATUSES:
            raise RuntimeContractError(
                f"TRACE_CORRECTION_REQUIRES_PASSING_UNIT:{unit['unit_id']}:{unit.get('status')}"
            )
        artifact_path = Path(unit.get("artifact_path", "")).resolve()
        if artifact_path != Path(unit_change["base_artifact_path"]).resolve():
            raise RuntimeContractError(f"TRACE_CORRECTION_ARTIFACT_PATH_MISMATCH:{unit['unit_id']}")
        if not artifact_path.is_file() or sha256_file(artifact_path) != unit_change["base_artifact_file_sha256"]:
            raise RuntimeContractError(f"TRACE_CORRECTION_ARTIFACT_FILE_HASH_DRIFT:{unit['unit_id']}")
        artifact = read_json(artifact_path)
        if sha256_value(artifact) != unit_change["base_artifact_value_sha256"] or sha256_value(artifact) != unit.get("artifact_sha256"):
            raise RuntimeContractError(f"TRACE_CORRECTION_ARTIFACT_VALUE_HASH_DRIFT:{unit['unit_id']}")
        candidate = json.loads(json.dumps(artifact))
        for change in unit_change["allowed_changes"]:
            pointer = change["json_pointer"]
            match = re.fullmatch(r"/semantic_manifest/elements/(\d+)/upstream_ids", pointer)
            if not match:
                raise RuntimeContractError(f"TRACE_CORRECTION_POINTER_FORBIDDEN:{pointer}")
            index = int(match.group(1))
            elements = candidate.get("semantic_manifest", {}).get("elements", [])
            if index >= len(elements):
                raise RuntimeContractError(f"TRACE_CORRECTION_POINTER_NOT_FOUND:{pointer}")
            target = elements[index]
            before = change["before"]
            after = change["after"]
            additions = [item for item in after if item not in before]
            if any(item not in after for item in before) or len(additions) != 1:
                raise RuntimeContractError(f"TRACE_CORRECTION_MUST_ADD_ONE_EDGE:{unit['unit_id']}:{pointer}")
            added = additions[0]
            requirement = (added, target.get("kind"))
            if requirement not in missing_requirements:
                raise RuntimeContractError(
                    f"TRACE_CORRECTION_EDGE_NOT_IN_FAILED_TRACE:{added}:{target.get('kind')}"
                )
            local_sources = [item for item in elements if item.get("id") == added]
            if len(local_sources) != 1:
                raise RuntimeContractError(
                    f"TRACE_CORRECTION_LOCAL_SOURCE_NOT_UNIQUE:{unit['unit_id']}:{added}"
                )
            _replace_pointer(candidate, pointer, before, after)
            covered_requirements.add(requirement)
        staged_gate = run_artifact_gate(
            skill_root,
            staged_dir / unit["unit_id"],
            profile,
            unit["unit_id"],
            candidate,
            _oracle_expectations(state),
            trace_external_ids,
            _registry_plan(state, unit["unit_id"]),
            _knowledge_context(state, unit["unit_id"]),
            trace_external_elements,
        )
        if staged_gate.get("route") == "HARD_BLOCK":
            raise RuntimeContractError(f"TRACE_CORRECTION_LOCAL_GATE_HARD_BLOCK:{unit['unit_id']}")
        prepared.append({
            "unit": unit,
            "artifact": artifact,
            "artifact_path": artifact_path,
            "candidate": candidate,
            "changes": unit_change["allowed_changes"],
        })
    if covered_requirements != missing_requirements:
        missing = sorted(
            f"{source_id}->{downstream_kind}"
            for source_id, downstream_kind in missing_requirements - covered_requirements
        )
        raise RuntimeContractError(
            "TRACE_CORRECTION_MISSING_EDGE_DENOMINATOR_MISMATCH:"
            + ",".join(missing)
        )

    results: list[dict[str, Any]] = []
    for item in prepared:
        unit = item["unit"]
        prior_gate_path = Path(unit.get("gate_path") or session_dir / "evidence" / f"{unit['unit_id']}-gate.json")
        prior_registry_path = Path(unit.get("knowledge_registry_path") or "")
        prior_artifact_snapshot = transaction_dir / f"{unit['unit_id']}.prior-artifact.json"
        atomic_write_json(prior_artifact_snapshot, item["artifact"])
        prior_gate_snapshot = None
        if prior_gate_path.is_file():
            prior_gate_snapshot = transaction_dir / f"{unit['unit_id']}.prior-gate.json"
            atomic_write_json(prior_gate_snapshot, read_json(prior_gate_path))
        prior_registry_snapshot = None
        if prior_registry_path.is_file():
            prior_registry_snapshot = transaction_dir / f"{unit['unit_id']}.prior-registry.json"
            atomic_write_json(prior_registry_snapshot, read_json(prior_registry_path))
        _persist_artifact(session_dir, unit, item["candidate"])
        gate = run_artifact_gate(
            skill_root,
            session_dir,
            profile,
            unit["unit_id"],
            item["candidate"],
            _oracle_expectations(state),
            trace_external_ids,
            _registry_plan(state, unit["unit_id"]),
            _knowledge_context(state, unit["unit_id"]),
            trace_external_elements,
        )
        if gate.get("route") == "HARD_BLOCK":
            raise RuntimeContractError(f"TRACE_CORRECTION_CANONICAL_GATE_HARD_BLOCK:{unit['unit_id']}")
        unit["gate_path"] = gate["path"]
        unit["knowledge_registry_path"] = gate.get("knowledge_registry_path")
        unit["knowledge_registry_sha256"] = gate.get("knowledge_registry_sha256")
        unit["findings"] = _local_gate_findings(gate) if gate.get("status") != "PASS" else []
        if gate.get("status") != "PASS":
            debt = _local_gate_debt_record(state, unit, gate)
            if debt["debt_id"] not in {entry.get("debt_id") for entry in unit.get("debt", [])}:
                unit.setdefault("debt", []).append(debt)
        unit["status"] = "PASS_WITH_DEBT" if unit.get("debt") else "PASS"
        unit["next_role"] = None
        results.append({
            "unit_id": unit["unit_id"],
            "prior_artifact_path": str(prior_artifact_snapshot.resolve()),
            "prior_artifact_sha256": sha256_file(prior_artifact_snapshot),
            "prior_gate_path": str(prior_gate_snapshot.resolve()) if prior_gate_snapshot else None,
            "prior_gate_sha256": sha256_file(prior_gate_snapshot) if prior_gate_snapshot else None,
            "prior_registry_path": str(prior_registry_snapshot.resolve()) if prior_registry_snapshot else None,
            "prior_registry_sha256": sha256_file(prior_registry_snapshot) if prior_registry_snapshot else None,
            "changes": item["changes"],
            "corrected_artifact_path": unit["artifact_path"],
            "corrected_artifact_value_sha256": unit["artifact_sha256"],
            "corrected_artifact_file_sha256": sha256_file(Path(unit["artifact_path"])),
            "corrected_gate_path": gate["path"],
            "corrected_gate_sha256": sha256_file(Path(gate["path"])),
            "resulting_status": unit["status"],
        })
    state["last_error"] = None
    refresh_stage_status(state)
    transaction = {
        "schema_version": 1,
        "transaction_id": transaction_id,
        "status": "PASS",
        "mode": "AUTHORIZED_EXACT_TRACE_CORRECTION_V1",
        "correction_contract_path": str(resolved_contract),
        "correction_contract_sha256": contract_sha256,
        "base_trace_path": str(trace_path),
        "base_trace_sha256": contract["base_trace_sha256"],
        "unit_results": results,
        "provider_model_calls": 0,
        "controller_model_calls": 0,
        "preserve_all_other_artifact_fields": True,
        "reason": reason,
    }
    transaction_path = transaction_dir / f"{transaction_id}.json"
    atomic_write_json(transaction_path, transaction)
    binding = {
        "transaction_id": transaction_id,
        "transaction_path": str(transaction_path.resolve()),
        "transaction_sha256": sha256_file(transaction_path),
        "unit_ids": unit_ids,
        "provider_model_calls": 0,
        "controller_model_calls": 0,
    }
    state.setdefault("trace_corrections", []).append(binding)
    record_event(state, "AUTHORIZED_EXACT_TRACE_CORRECTION_APPLIED", binding)
    return {"status": state["status"], **binding, "unit_results": results}
