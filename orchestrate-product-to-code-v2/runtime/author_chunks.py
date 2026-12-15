"""Deterministic transport for a large Master Author's semantic output shards.

Each shard is still authored by the Agent.  This module only narrows schemas,
checks every returned shard, and joins their exact values into one Host envelope.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from runtime.gate_engine import validate_schema
from runtime.semantic_unit_engine import RuntimeContractError, sha256_file


MODE = "MASTER_AUTHOR_BOUNDED_OUTPUT_V1"


def _plan(request: dict[str, Any]) -> list[dict[str, Any]]:
    plan = request.get("author_chunk_plan")
    if not isinstance(plan, dict) or plan.get("mode") != MODE:
        raise RuntimeContractError("AUTHOR_CHUNK_PLAN_REQUIRED")
    parts = plan.get("parts")
    if not isinstance(parts, list) or not parts or len(parts) != request.get("model_interaction_budget"):
        raise RuntimeContractError("AUTHOR_CHUNK_BUDGET_MISMATCH")
    return parts


def part_schema(request: dict[str, Any], index: int) -> dict[str, Any]:
    parts = _plan(request)
    if not 0 <= index < len(parts):
        raise RuntimeContractError(f"AUTHOR_CHUNK_INDEX_INVALID:{index}")
    part = parts[index]
    kind, names = part.get("kind"), part.get("names")
    artifact = request["host_response_schema"]["properties"]["response"]["properties"]["artifact"]
    source = artifact["properties"]
    if not isinstance(names, list) or not names or len(names) != len(set(names)):
        raise RuntimeContractError("AUTHOR_CHUNK_NAMES_INVALID")
    if kind == "business_semantic_model":
        model = source[kind]
        if not set(names) <= set(model["properties"]) - {"contract_version", "semantic_principle"}:
            raise RuntimeContractError("AUTHOR_CHUNK_BUSINESS_FIELDS_INVALID")
        value_schema = {
            "type": "object", "required": names,
            "properties": {name: copy.deepcopy(model["properties"][name]) for name in names},
            "additionalProperties": False,
        }
    elif kind == "section_bodies":
        model = source[kind]
        if not set(names) <= set(model["properties"]):
            raise RuntimeContractError("AUTHOR_CHUNK_SECTION_FIELDS_INVALID")
        value_schema = {
            "type": "object", "required": names,
            "properties": {name: copy.deepcopy(model["properties"][name]) for name in names},
            "additionalProperties": False,
        }
    elif kind == "structured_models" and names == ["goal_model", "business_semantic_model"]:
        return {
            "type": "object", "required": ["response"],
            "properties": {"response": {
                "type": "object", "required": ["artifact"],
                "properties": {"artifact": {
                    "type": "object", "required": names,
                    "properties": {name: copy.deepcopy(source[name]) for name in names},
                    "additionalProperties": False,
                }}, "additionalProperties": False,
            }}, "additionalProperties": False,
        }
    elif kind in {"goal_model", "semantic_manifest"} and names == [kind]:
        value_schema = copy.deepcopy(source[kind])
    else:
        raise RuntimeContractError(f"AUTHOR_CHUNK_KIND_INVALID:{kind}")
    return {
        "type": "object", "required": ["response"],
        "properties": {"response": {
            "type": "object", "required": ["artifact"],
            "properties": {"artifact": {
                "type": "object", "required": [kind],
                "properties": {kind: value_schema}, "additionalProperties": False,
            }}, "additionalProperties": False,
        }}, "additionalProperties": False,
    }


def fragment_value(
    request: dict[str, Any], index: int, envelope: dict[str, Any], base_dir: Path,
) -> Any:
    errors = validate_schema(envelope, part_schema(request, index), base_dir)
    if errors:
        raise RuntimeContractError(
            f"AUTHOR_CHUNK_SCHEMA_INVALID:{index}:" + "|".join(errors[:8])
        )
    part = _plan(request)[index]
    kind = part["kind"]
    if kind == "structured_models":
        return {name: envelope["response"]["artifact"][name] for name in part["names"]}
    return envelope["response"]["artifact"][kind]


def merge_fragments(
    request: dict[str, Any], fragments: list[dict[str, Any]], base_dir: Path,
) -> dict[str, Any]:
    parts = _plan(request)
    if len(fragments) != len(parts):
        raise RuntimeContractError("AUTHOR_CHUNK_COUNT_MISMATCH")
    artifact: dict[str, Any] = {}
    business: dict[str, Any] = {}
    sections: dict[str, Any] = {}
    for index, envelope in enumerate(fragments):
        value = fragment_value(request, index, envelope, base_dir)
        kind = parts[index]["kind"]
        if kind == "structured_models":
            for name, item in value.items():
                if name in artifact:
                    raise RuntimeContractError(f"AUTHOR_CHUNK_DUPLICATE:{name}")
                artifact[name] = item
        elif kind in {"goal_model", "semantic_manifest"}:
            if kind in artifact:
                raise RuntimeContractError(f"AUTHOR_CHUNK_DUPLICATE:{kind}")
            artifact[kind] = value
        else:
            target = business if kind == "business_semantic_model" else sections
            for name, item in value.items():
                if name in target:
                    raise RuntimeContractError(f"AUTHOR_CHUNK_DUPLICATE:{kind}:{name}")
                target[name] = item
    if business:
        full_artifact = request["host_response_schema"]["properties"]["response"]["properties"]["artifact"]
        model_schema = full_artifact["properties"]["business_semantic_model"]
        cv_schema = model_schema["properties"].get("contract_version", {})
        sp_schema = model_schema["properties"].get("semantic_principle", {})
        if "const" in cv_schema:
            business["contract_version"] = cv_schema["const"]
        if "const" in sp_schema:
            business["semantic_principle"] = sp_schema["const"]
        artifact["business_semantic_model"] = business
    if sections:
        artifact["section_bodies"] = sections
    merged = {"response": {"artifact": artifact}}
    errors = validate_schema(merged, request["host_response_schema"], base_dir)
    if errors:
        raise RuntimeContractError("AUTHOR_CHUNK_MERGE_INVALID:" + "|".join(errors[:8]))
    return merged


def verify_chunk_receipt(
    request_path: Path, request: dict[str, Any], envelope_path: Path, receipt: dict[str, Any],
) -> None:
    if receipt.get("mode") != MODE or receipt.get("request_id") != request.get("request_id"):
        raise RuntimeContractError("AUTHOR_CHUNK_RECEIPT_IDENTITY_MISMATCH")
    if receipt.get("provider_calls") != len(_plan(request)):
        raise RuntimeContractError("AUTHOR_CHUNK_PROVIDER_CALL_COUNT_MISMATCH")
    if receipt.get("envelope_path") != str(envelope_path.resolve()):
        raise RuntimeContractError("AUTHOR_CHUNK_ENVELOPE_PATH_MISMATCH")
    if receipt.get("request_sha256") != sha256_file(request_path):
        raise RuntimeContractError("AUTHOR_CHUNK_REQUEST_HASH_DRIFT")
    if receipt.get("envelope_sha256") != sha256_file(envelope_path):
        raise RuntimeContractError("AUTHOR_CHUNK_ENVELOPE_HASH_DRIFT")
    paths = receipt.get("fragment_paths", [])
    hashes = receipt.get("fragment_sha256", [])
    if len(paths) != len(_plan(request)) or len(hashes) != len(paths):
        raise RuntimeContractError("AUTHOR_CHUNK_RECEIPT_COUNT_MISMATCH")
    for path, expected in zip(paths, hashes):
        if sha256_file(Path(path)) != expected:
            raise RuntimeContractError(f"AUTHOR_CHUNK_FRAGMENT_HASH_DRIFT:{path}")
