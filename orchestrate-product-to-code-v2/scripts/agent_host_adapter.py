#!/usr/bin/env python3
"""Build and unwrap strict Agent Host contracts without calling a model."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from runtime.gate_engine import validate_schema
from runtime.knowledge_engine import validate_expert_contract
from runtime.author_chunks import part_schema, verify_chunk_receipt
from runtime.host_schema import (
    assert_openai_host_schema,
    restore_dropped_composite_consts,
    strip_optional_transport_nulls,
)
from runtime.master_compact_projection import (
    parse_compact_domain_expert_contract,
    synthesize_master_semantic_manifest,
)
from runtime.model_input_projection import (
    compact_author_binding_contract,
    compact_downstream_author_context,
    compact_downstream_parent_registry,
    compact_master_author_context,
    compact_master_finalizer_context,
    compact_reviewer_context,
    compact_regression_context,
    compact_rework_context,
    compact_stage_finalizer_context,
    nested_omission_pointers,
    top_level_omissions,
)
from runtime.semantic_unit_engine import RuntimeContractError, atomic_write_json, read_json, sha256_file


CACHEABLE_MODEL_FIELDS = (
    "stage", "role", "role_flow", "max_reworks", "quality_debt_mode", "completion_policy",
    "prompt", "prompt_receipt", "template", "template_receipt", "quality_contract",
    "required_sections", "required_subsections", "required_kinds", "kind_policy", "kind_contract",
    "kind_catalog_sha256", "artifact_pointer_contract",
)


def validate_rework_coverage(request: dict, response: dict) -> None:
    """Reject incomplete repair before it becomes a formal Host response."""
    if request.get("role") != "AUTHOR_REWORK":
        return
    required = {
        finding["finding_id"] for finding in request.get("findings", [])
        if finding.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    }
    covered = {
        finding_id for patch in response.get("patches", [])
        for finding_id in patch.get("finding_ids", [])
    }
    missing = sorted(required - covered)
    if missing:
        raise RuntimeContractError("HOST_REWORK_FINDING_COVERAGE_MISSING:" + ",".join(missing))


def expert_candidate_id_errors(artifact: object) -> list[str]:
    """Check candidate definitions, not legitimate references to their IDs."""
    if not isinstance(artifact, dict):
        return []
    first_path: dict[str, str] = {}
    errors: list[str] = []
    reviews = artifact.get("object_reviews")
    if not isinstance(reviews, list):
        return []
    for review_index, review in enumerate(reviews):
        if not isinstance(review, dict):
            continue
        candidates = review.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate_index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                continue
            candidate_id = candidate.get("candidate_id")
            if not isinstance(candidate_id, str):
                continue
            path = f"/object_reviews/{review_index}/candidates/{candidate_index}"
            previous = first_path.setdefault(candidate_id, path)
            if previous != path:
                errors.append(f"EXPERT_CANDIDATE_ID_DUPLICATE:{candidate_id}:{previous}:{path}")
    return errors


def preflight(args: argparse.Namespace) -> dict:
    """Read-only Host/Expert validation before the immutable unwrap attempt."""
    request_path = Path(args.request).resolve()
    envelope_path = Path(args.envelope).resolve()
    request = read_json(request_path)
    envelope = read_json(envelope_path)
    host_schema = request.get("host_response_schema")
    if not isinstance(host_schema, dict):
        raise RuntimeContractError("REQUEST_HOST_RESPONSE_SCHEMA_MISSING")
    errors = [f"HOST_ADAPTER_SCHEMA_INVALID:{error}" for error in validate_schema(
        envelope, host_schema, request_path.parent
    )]
    response = envelope.get("response") if isinstance(envelope, dict) else None
    if response is None and isinstance(envelope, dict) and isinstance(envelope.get("response_json"), str):
        try:
            response = json.loads(envelope["response_json"])
        except json.JSONDecodeError as exc:
            errors.append(f"HOST_RESPONSE_JSON_INVALID:{exc.msg}")
    if request.get("role") in {"DOMAIN_EXPERT", "DOMAIN_EXPERT_REWORK"} and isinstance(response, dict):
        transport_mode = request.get("host_schema_projection", {}).get("transport_projection", {}).get("mode")
        checked_response = response
        if transport_mode == "DOMAIN_EXPERT_COMPACT_MARKDOWN_V1" and isinstance(response.get("artifact"), dict):
            try:
                checked_response, _ = parse_compact_domain_expert_contract(response, request)
            except RuntimeContractError as exc:
                errors.append(str(exc))
        artifact = checked_response.get("artifact")
        errors.extend(expert_candidate_id_errors(artifact))
        if not errors and isinstance(artifact, dict):
            try:
                checked_response, _ = normalize_domain_expert_candidate_links(checked_response, request)
                validate_expert_contract(
                    checked_response["artifact"], request["unit_id"], request["object_ids"],
                    request["knowledge_context"],
                )
            except RuntimeContractError as exc:
                errors.append(str(exc))
    return {
        "status": "ERROR" if errors else "PASS",
        "request_id": request.get("request_id"),
        "envelope_sha256": sha256_file(envelope_path),
        "errors": errors,
        "model_calls_by_adapter": 0,
    }


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _attempt_ledger_path(request_path: Path, request_id: str) -> Path:
    session_dir = request_path.resolve().parent.parent
    return session_dir / "evidence" / "host-attempt-ledger" / f"{request_id}.json"


def _exclusive_write_json(path: Path, value: dict) -> None:
    """Create an immutable claim without a check-then-write race."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _claim_host_attempt(request_path: Path, request: dict, invocation: dict) -> dict:
    request_sha256 = sha256_file(request_path)
    contract = {
        "messages": invocation["messages"],
        "structured_output": invocation["structured_output"],
        "runtime_response_contract": invocation["runtime_response_contract"],
        "model_interaction_budget": invocation["model_interaction_budget"],
        "tool_call_budget": invocation["tool_call_budget"],
    }
    host_contract_sha256 = sha256_text(canonical_json(contract))
    attempt_id = f"HAT-{sha256_text(canonical_json({
        'request_id': request['request_id'],
        'request_sha256': request_sha256,
        'host_contract_sha256': host_contract_sha256,
    }))[:24].upper()}"
    ledger_path = _attempt_ledger_path(request_path, request["request_id"])
    ledger = {
        "schema_version": 1,
        "attempt_id": attempt_id,
        "status": "PROVIDER_STARTED",
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "request_path": str(request_path.resolve()),
        "request_sha256": request_sha256,
        "host_contract_sha256": host_contract_sha256,
        "model_interaction_budget": invocation["model_interaction_budget"],
        "automatic_retry": False,
        "started_at": utc_now(),
    }
    try:
        _exclusive_write_json(ledger_path, ledger)
    except FileExistsError as exc:
        existing = read_json(ledger_path)
        if existing.get("request_sha256") != request_sha256:
            raise RuntimeContractError("HOST_ATTEMPT_LEDGER_REQUEST_HASH_DRIFT") from exc
        raise RuntimeContractError(
            f"HOST_ATTEMPT_ALREADY_CLAIMED:{request['request_id']}:{existing.get('status')}"
        ) from exc
    return {
        "attempt_id": attempt_id,
        "ledger_path": str(ledger_path.resolve()),
        "request_sha256": request_sha256,
        "host_contract_sha256": host_contract_sha256,
        "status": "PROVIDER_STARTED",
        "automatic_retry": False,
    }


def _bind_raw_provider_envelope(request_path: Path, request: dict, envelope_path: Path) -> dict | None:
    ledger_path = _attempt_ledger_path(request_path, request["request_id"])
    if not ledger_path.is_file():
        return None
    ledger = read_json(ledger_path)
    if ledger.get("request_sha256") != sha256_file(request_path):
        raise RuntimeContractError("HOST_ATTEMPT_LEDGER_REQUEST_HASH_DRIFT")
    envelope_path = envelope_path.resolve()
    if not envelope_path.is_file():
        raise RuntimeContractError(
            f"HOST_ATTEMPT_PROVIDER_ENVELOPE_MISSING:{request['request_id']}"
        )
    envelope_sha256 = sha256_file(envelope_path)
    if ledger.get("status") == "UNWRAPPED":
        raise RuntimeContractError(f"HOST_ATTEMPT_ALREADY_UNWRAPPED:{request['request_id']}")
    if ledger.get("status") == "RAW_RESPONSE_SAVED":
        if ledger.get("provider_envelope_sha256") != envelope_sha256:
            raise RuntimeContractError("HOST_ATTEMPT_PROVIDER_ENVELOPE_DRIFT")
        return ledger
    if ledger.get("status") != "PROVIDER_STARTED":
        raise RuntimeContractError(f"HOST_ATTEMPT_STATUS_INVALID:{ledger.get('status')}")
    ledger.update({
        "status": "RAW_RESPONSE_SAVED",
        "provider_envelope_path": str(envelope_path.resolve()),
        "provider_envelope_sha256": envelope_sha256,
        "raw_response_saved_at": utc_now(),
    })
    atomic_write_json(ledger_path, ledger)
    return ledger


def _complete_host_attempt(
    request_path: Path,
    request: dict,
    output_path: Path,
    provider_request_id: str | None,
) -> dict | None:
    ledger_path = _attempt_ledger_path(request_path, request["request_id"])
    if not ledger_path.is_file():
        return None
    ledger = read_json(ledger_path)
    if ledger.get("status") != "RAW_RESPONSE_SAVED":
        raise RuntimeContractError(f"HOST_ATTEMPT_NOT_READY_TO_UNWRAP:{ledger.get('status')}")
    ledger.update({
        "status": "UNWRAPPED",
        "output_path": str(output_path.resolve()),
        "output_sha256": sha256_file(output_path),
        "provider_request_id": provider_request_id,
        "provider_calls": request.get("model_interaction_budget", 1),
        "unwrapped_at": utc_now(),
    })
    atomic_write_json(ledger_path, ledger)
    return ledger


def model_body_omitted_fields(request: dict) -> tuple[str, ...]:
    """Keep immutable audit fields on disk without paying for them as model input."""
    return top_level_omissions(SKILL_ROOT, request.get("role", ""))


def _omit_model_json_pointer(model_request: dict, pointer: str) -> dict | None:
    """Remove one nested audit value and return its immutable hash receipt."""
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:]]
    if not parts:
        return None
    parent: object = model_request
    for part in parts[:-1]:
        if isinstance(parent, dict) and part in parent:
            parent = parent[part]
        elif isinstance(parent, list) and part.isdigit() and int(part) < len(parent):
            parent = parent[int(part)]
        else:
            return None
    if not isinstance(parent, dict) or parts[-1] not in parent:
        return None
    value = parent.pop(parts[-1])
    encoded = canonical_json(value).encode("utf-8")
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "utf8_bytes": len(encoded)}


def project_nested_model_context(request: dict, model_request: dict) -> dict[str, dict]:
    """Separate Runtime/Gate evidence from the minimum role-specific model input."""
    receipts: dict[str, dict] = {}
    stage_context = request.get("stage_context")
    artifact_count = len(stage_context.get("artifacts", [])) if isinstance(stage_context, dict) else 0
    for pointer in nested_omission_pointers(
        SKILL_ROOT, request.get("stage", ""), request.get("role", ""),
        finalizer_artifact_count=artifact_count,
    ):
        receipt = _omit_model_json_pointer(model_request, pointer)
        if receipt is not None:
            receipts[pointer] = receipt
    return receipts


def project_derived_role_context(request: dict, model_request: dict) -> dict[str, dict]:
    """Replace duplicate semantic wrappers with a hash-bound role working set."""
    receipts: dict[str, dict] = {}
    compact = compact_master_author_context(SKILL_ROOT, request)
    if compact is not None:
        source_fields = ("knowledge_context", "stage_artifacts")
        source_value = {field: request.get(field) for field in source_fields}
        for field in source_fields:
            model_request.pop(field, None)
        model_request.update(compact)
        receipts["master_author_evidence_packet"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(compact)),
            "derived_utf8_bytes": len(canonical_json(compact).encode("utf-8")),
        }
    downstream_author = compact_downstream_author_context(SKILL_ROOT, request)
    if downstream_author is not None:
        source_value = request.get("upstream_context")
        model_request.pop("upstream_context", None)
        model_request.update(downstream_author)
        receipts["downstream_author_semantic_packet"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(downstream_author)),
            "derived_utf8_bytes": len(canonical_json(downstream_author).encode("utf-8")),
        }
    author_binding = compact_author_binding_contract(request)
    if author_binding is not None:
        source_value = {
            "response_schema": request.get("response_schema"),
            "stage_artifacts": request.get("stage_artifacts"),
        }
        model_request.update(author_binding)
        receipts["author_binding_contract"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(author_binding)),
            "derived_utf8_bytes": len(canonical_json(author_binding).encode("utf-8")),
        }
        stage_artifacts = model_request.get("stage_artifacts")
        if (
            request.get("stage") != "master-prd"
            and request.get("role") == "AUTHOR"
            and isinstance(stage_artifacts, list)
            and stage_artifacts
            and all(isinstance(item, dict) and item.get("role") == "KNOWLEDGE_REGISTRAR" for item in stage_artifacts)
        ):
            source_sa = model_request.pop("stage_artifacts")
            receipts["downstream_registrar_projection"] = {
                "source_sha256": sha256_text(canonical_json(source_sa)),
                "source_utf8_bytes": len(canonical_json(source_sa).encode("utf-8")),
                "derived_sha256": sha256_text(canonical_json(author_binding)),
                "derived_utf8_bytes": len(canonical_json(author_binding).encode("utf-8")),
            }
    compact_pr = compact_downstream_parent_registry(request)
    if (
        compact_pr is not None
        and isinstance(model_request.get("knowledge_context"), dict)
        and "parent_registry" in model_request["knowledge_context"]
    ):
        source_pr = model_request["knowledge_context"]["parent_registry"]
        model_request["knowledge_context"]["parent_registry"] = compact_pr
        receipts["downstream_parent_registry"] = {
            "source_sha256": sha256_text(canonical_json(source_pr)),
            "source_utf8_bytes": len(canonical_json(source_pr).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(compact_pr)),
            "derived_utf8_bytes": len(canonical_json(compact_pr).encode("utf-8")),
        }
    reviewer = compact_reviewer_context(SKILL_ROOT, request)
    if reviewer is not None:
        source_fields = ("knowledge_context", "upstream_context", "stage_artifacts", "current_artifact")
        source_value = {field: request.get(field) for field in source_fields}
        for field in source_fields:
            model_request.pop(field, None)
        model_request.update(reviewer)
        receipts["reviewer_evidence_index"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(reviewer)),
            "derived_utf8_bytes": len(canonical_json(reviewer).encode("utf-8")),
        }
    rework = compact_rework_context(SKILL_ROOT, request)
    if rework is not None:
        source_fields = (
            "current_artifact", "findings", "knowledge_context", "upstream_context",
            "stage_artifacts",
        )
        source_value = {field: request.get(field) for field in source_fields}
        for field in source_fields:
            model_request.pop(field, None)
        model_request.update(rework)
        receipts["rework_repair_bundle"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(rework)),
            "derived_utf8_bytes": len(canonical_json(rework).encode("utf-8")),
        }
    regression = compact_regression_context(SKILL_ROOT, request)
    if regression is not None:
        source_fields = (
            "current_artifact", "findings", "rework_receipt", "knowledge_context",
            "upstream_context", "stage_artifacts",
        )
        source_value = {field: request.get(field) for field in source_fields}
        for field in source_fields:
            model_request.pop(field, None)
        model_request.update(regression)
        receipts["regression_diff_bundle"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(regression)),
            "derived_utf8_bytes": len(canonical_json(regression).encode("utf-8")),
        }
    master_finalizer = compact_master_finalizer_context(SKILL_ROOT, request)
    if master_finalizer is not None:
        source_value = request.get("stage_context")
        model_request.pop("stage_context", None)
        model_request.update(master_finalizer)
        receipts["master_finalizer_summary_packet"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(master_finalizer)),
            "derived_utf8_bytes": len(canonical_json(master_finalizer).encode("utf-8")),
        }
    stage_finalizer = compact_stage_finalizer_context(SKILL_ROOT, request)
    if stage_finalizer is not None:
        source_value = request.get("stage_context")
        model_request.pop("stage_context", None)
        model_request.update(stage_finalizer)
        receipts["stage_finalizer_summary_packet"] = {
            "source_sha256": sha256_text(canonical_json(source_value)),
            "source_utf8_bytes": len(canonical_json(source_value).encode("utf-8")),
            "derived_sha256": sha256_text(canonical_json(stage_finalizer)),
            "derived_utf8_bytes": len(canonical_json(stage_finalizer).encode("utf-8")),
        }
    return receipts


def _host_execution_attestation(args: argparse.Namespace) -> dict:
    capabilities_arg = getattr(args, "host_capabilities", None)
    require_attested = bool(getattr(args, "require_host_capabilities", False))
    if not capabilities_arg:
        if require_attested:
            raise RuntimeContractError("HOST_CAPABILITIES_REQUIRED")
        return {
            "attestation_status": "UNATTESTED_LEGACY",
            "host_backend": "unknown",
            "process_instance_id": None,
            "host_pid": None,
            "capabilities_path": None,
            "capabilities_sha256": None,
            "adapter_pid": os.getpid(),
            "adapter_parent_pid": os.getppid(),
        }
    capabilities_path = Path(capabilities_arg).resolve()
    capabilities = read_json(capabilities_path)
    schema_path = SKILL_ROOT / "schemas/execution/host-capabilities.schema.json"
    validate(capabilities, read_json(schema_path), schema_path)
    return {
        "attestation_status": "VERIFIED",
        "host_backend": capabilities["host_backend"],
        "process_instance_id": capabilities["process_instance_id"],
        "host_pid": capabilities["pid"],
        "capabilities_path": str(capabilities_path),
        "capabilities_sha256": sha256_file(capabilities_path),
        "adapter_pid": os.getpid(),
        "adapter_parent_pid": os.getppid(),
    }


def validate(value: object, schema: dict, schema_path: Path) -> None:
    errors = validate_schema(value, schema, schema_path.parent)
    if errors:
        raise RuntimeContractError("HOST_ADAPTER_SCHEMA_INVALID:" + "|".join(errors))


def restore_review_findings(response: dict, request: dict) -> dict:
    """Flatten strict identity-keyed Reviewer transport into Runtime findings."""
    contract = request.get("review_finding_contract")
    if not contract:
        return response
    if contract.get("mode") != "IDENTITY_KEYED_SLOTS_V1":
        raise RuntimeContractError("HOST_REVIEW_FINDING_CONTRACT_UNSUPPORTED")
    required_ids = contract.get("required_finding_ids")
    existing_field = contract.get("existing_findings_field")
    new_field = contract.get("new_findings_field")
    if not isinstance(required_ids, list) or not all(isinstance(item, str) for item in required_ids):
        raise RuntimeContractError("HOST_REVIEW_FINDING_CONTRACT_INVALID")
    finding_reviews = response.pop(existing_field, None)
    new_findings = response.pop(new_field, None)
    if not isinstance(finding_reviews, dict) or set(finding_reviews) != set(required_ids):
        raise RuntimeContractError("HOST_REVIEW_FINDING_SLOTS_MISMATCH")
    if not isinstance(new_findings, list):
        raise RuntimeContractError("HOST_REVIEW_NEW_FINDINGS_INVALID")
    restored = [finding_reviews[finding_id] for finding_id in required_ids]
    ids = [item.get("finding_id") for item in restored if isinstance(item, dict)]
    ids.extend(item.get("finding_id") for item in new_findings if isinstance(item, dict))
    if len(ids) != len(set(ids)):
        raise RuntimeContractError("HOST_REVIEW_FINDING_ID_DUPLICATE")
    response["findings"] = restored + new_findings
    return response


def restore_author_canonical_response(response: dict, request: dict) -> tuple[dict, list[dict]]:
    projection = request.get("host_schema_projection", {}).get("transport_projection", {})
    mode = projection.get("mode")
    if mode not in {"AUTHOR_CANONICAL_SECTIONS_V1", "STAGE_FINALIZER_CANONICAL_SECTIONS_V1", "MASTER_PRD_FINALIZER_CANONICAL_SECTIONS_V1"}:
        return response, []
    artifact = response.get("artifact")
    if not isinstance(artifact, dict):
        raise RuntimeContractError("HOST_AUTHOR_CANONICAL_ARTIFACT_MISSING")
    section_bodies = artifact.pop("section_bodies", None)
    sections = projection.get("sections")
    if not isinstance(section_bodies, dict) or not isinstance(sections, list):
        raise RuntimeContractError("HOST_AUTHOR_SECTION_BODIES_MISSING")
    provider_section_key_order = list(section_bodies)
    if (
        len(provider_section_key_order) != len(sections)
        or set(provider_section_key_order) != set(sections)
    ):
        missing = [section for section in sections if section not in section_bodies]
        extra = [section for section in provider_section_key_order if section not in set(sections)]
        raise RuntimeContractError(
            "HOST_AUTHOR_SECTION_KEYS_MISMATCH:"
            + canonical_json({"missing": missing, "extra": extra})
        )
    if mode in {"STAGE_FINALIZER_CANONICAL_SECTIONS_V1", "MASTER_PRD_FINALIZER_CANONICAL_SECTIONS_V1"}:
        empty = [section for section in sections if not isinstance(section_bodies[section], str) or not section_bodies[section].strip()]
        if empty:
            raise RuntimeContractError("HOST_FINALIZER_SECTION_BODY_EMPTY:" + canonical_json(empty))
    if mode == "AUTHOR_CANONICAL_SECTIONS_V1":
        artifact["unit_id"] = request["unit_id"]
    artifact["sections"] = list(sections)
    artifact["document"] = "\n\n".join(
        f"## {section}\n\n{section_bodies[section].strip()}" for section in sections
    )
    frozen = request.get("knowledge_context", {}).get("frozen_author_baseline", {}).get("models", {})
    if "object_model" in projection.get("restored_artifact_fields", []):
        object_model = frozen.get("object_model")
        if not isinstance(object_model, dict):
            raise RuntimeContractError("HOST_AUTHOR_FROZEN_OBJECT_MODEL_MISSING")
        artifact["object_model"] = copy.deepcopy(object_model)
    if "semantic_manifest" in projection.get("restored_artifact_fields", []):
        if "semantic_manifest" not in artifact:
            manifest, _ = synthesize_master_semantic_manifest(SKILL_ROOT, request, artifact)
            artifact["semantic_manifest"] = manifest
    restored = {
        "schema_version": request["response_schema"]["properties"]["schema_version"].get("const", 1),
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "role": request["role"],
        "decision": "ACCEPTED",
        "semantic_change": False,
        "artifact": artifact,
    }
    return restored, [{
        "operation": (
            "RESTORE_AUTHOR_DETERMINISTIC_PROJECTIONS"
            if mode == "AUTHOR_CANONICAL_SECTIONS_V1"
            else "RESTORE_FINALIZER_DETERMINISTIC_PROJECTIONS"
        ),
        "json_pointer": "/",
        "sections": list(sections),
        "provider_section_key_order": provider_section_key_order,
        "assembly_section_order": list(sections),
        "section_order_canonicalized": provider_section_key_order != sections,
        "restored_fields": projection.get("restored_top_level_fields", [])
        + [f"artifact.{item}" for item in projection.get("restored_artifact_fields", [])],
    }]


def normalize_source_analyst_response(response: dict, request: dict) -> tuple[dict, list[dict]]:
    """Apply only lossless or conservative deterministic Source Analyst fixes.

    The provider response is never edited on disk.  The returned copy is suitable
    for Host/Runtime validation and every change is described for an audit receipt.
    Membership changes, invented identifiers, and other semantic repairs remain
    hard failures.
    """
    normalized = copy.deepcopy(response)
    if request.get("role") != "SOURCE_ANALYST":
        return normalized, []
    artifact = normalized.get("artifact")
    if not isinstance(artifact, dict):
        return normalized, []
    changes: list[dict] = []
    inventory = artifact.get("semantic_inventory")
    expected_source_ids = [item.get("source_id") for item in request.get("inputs", [])]
    if isinstance(inventory, dict) and all(isinstance(item, str) for item in expected_source_ids):
        actual_source_ids = inventory.get("source_ids")
        if (
            isinstance(actual_source_ids, list)
            and actual_source_ids != expected_source_ids
            and len(actual_source_ids) == len(expected_source_ids)
            and len(actual_source_ids) == len(set(actual_source_ids))
            and set(actual_source_ids) == set(expected_source_ids)
        ):
            inventory["source_ids"] = list(expected_source_ids)
            changes.append({
                "policy": "SOURCE_ID_ORDER_CANONICALIZATION_V1",
                "json_pointer": "/artifact/semantic_inventory/source_ids",
                "before": actual_source_ids,
                "after": list(expected_source_ids),
            })
    standards = artifact.get("standard_applicability")
    if isinstance(standards, list):
        for index, standard in enumerate(standards):
            if not isinstance(standard, dict):
                continue
            if standard.get("status") == "STATUS_UNVERIFIED" and standard.get("applicability") == "APPLICABLE":
                standard["applicability"] = "OPEN"
                changes.append({
                    "policy": "UNVERIFIED_STANDARD_CONSERVATIVE_OPEN_V1",
                    "json_pointer": f"/artifact/standard_applicability/{index}/applicability",
                    "standard_id": standard.get("standard_id"),
                    "before": "APPLICABLE",
                    "after": "OPEN",
                })
    return normalized, changes


def normalize_domain_expert_candidate_links(response: dict, request: dict) -> tuple[dict, list[dict]]:
    """Project an already-defined REX identity onto its own new attribute.

    This only completes an ID edge proved by the nested candidate reference and
    the same object's ATTRIBUTE candidate targeting that exact attribute. It
    neither creates a candidate nor changes any business value or raw envelope.
    """
    normalized = copy.deepcopy(response)
    if request.get("role") != "DOMAIN_EXPERT":
        return normalized, []
    artifact = normalized.get("artifact")
    reviews = artifact.get("object_reviews") if isinstance(artifact, dict) else None
    if not isinstance(reviews, list):
        return normalized, []
    changes: list[dict] = []
    for review_index, review in enumerate(reviews):
        if not isinstance(review, dict):
            continue
        candidates = review.get("candidates")
        definition = review.get("object_definition")
        attributes = definition.get("attributes") if isinstance(definition, dict) else None
        if not isinstance(candidates, list) or not isinstance(attributes, list):
            continue
        eligible = {
            candidate.get("candidate_id"): candidate
            for candidate in candidates if isinstance(candidate, dict)
            and candidate.get("category") == "ATTRIBUTE"
            and candidate.get("disposition") in {"APPLIED", "PROJECT_OPEN"}
            and candidate.get("subject_ids") == [review.get("object_id")]
        }
        for attribute_index, attribute in enumerate(attributes):
            if not isinstance(attribute, dict) or attribute.get("source_contract") is not None:
                continue
            nested = attribute.get("expert_candidate")
            candidate_id = nested.get("candidate_id") if isinstance(nested, dict) else None
            candidate = eligible.get(candidate_id)
            source_ids = attribute.get("source_ids")
            if (
                not isinstance(candidate_id, str) or not isinstance(candidate, dict)
                or candidate.get("target_ids") != [attribute.get("attribute_id")]
                or not isinstance(source_ids, list)
                or not all(isinstance(item, str) for item in source_ids)
                or candidate_id in source_ids
            ):
                continue
            before = list(source_ids)
            attribute["source_ids"] = [*before, candidate_id]
            changes.append({
                "policy": "DOMAIN_EXPERT_EXPLICIT_CANDIDATE_LINK_V1",
                "operation": "APPEND_EXISTING_CANDIDATE_ID",
                "json_pointer": f"/artifact/object_reviews/{review_index}/object_definition/attributes/{attribute_index}/source_ids",
                "attribute_id": attribute["attribute_id"],
                "candidate_id": candidate_id,
                "before": before,
                "after": attribute["source_ids"],
            })
    return normalized, changes


def normalize_author_upstream_ids(response: dict, request: dict) -> tuple[dict, list[dict]]:
    """Remove exact duplicate ID references without changing their order or meaning.

    The raw Provider envelope remains immutable.  This is ID-coordinate
    canonicalization, not an Agent-authored semantic repair.
    """
    normalized = copy.deepcopy(response)
    if request.get("role") not in {"AUTHOR", "AUTHOR_REWORK"}:
        return normalized, []
    artifact = normalized.get("artifact")
    manifest = artifact.get("semantic_manifest") if isinstance(artifact, dict) else None
    elements = manifest.get("elements") if isinstance(manifest, dict) else None
    if not isinstance(elements, list):
        return normalized, []
    changes: list[dict] = []
    for index, element in enumerate(elements):
        if not isinstance(element, dict):
            continue
        before = element.get("upstream_ids")
        if not isinstance(before, list) or not all(isinstance(item, str) for item in before):
            continue
        after = list(dict.fromkeys(before))
        if after == before:
            continue
        element["upstream_ids"] = after
        changes.append({
            "policy": "AUTHOR_EXACT_UPSTREAM_ID_DEDUP_V1",
            "json_pointer": f"/artifact/semantic_manifest/elements/{index}/upstream_ids",
            "element_id": element.get("id"),
            "before": before,
            "after": after,
        })
    return normalized, changes


def _normalization_receipt_path(output_path: Path, receipt_id: str) -> Path:
    session_root = output_path.parent.parent if output_path.parent.name == "responses" else output_path.parent
    return session_root / "evidence" / "host-normalizations" / f"{receipt_id}.json"


def _write_immutable_receipt(path: Path, receipt: dict) -> None:
    if path.exists():
        if read_json(path) != receipt:
            raise RuntimeContractError(f"HOST_NORMALIZATION_RECEIPT_CONFLICT:{path}")
        return
    atomic_write_json(path, receipt)


def _author_upstream_hint(request: dict) -> str:
    """Expose the already frozen kind contract in a small actionable form."""
    if request.get("role") != "AUTHOR":
        return ""
    restored_fields = (
        request.get("host_schema_projection", {})
        .get("transport_projection", {})
        .get("restored_artifact_fields", [])
    )
    if "semantic_manifest" in restored_fields:
        return ""
    kinds = request.get("kind_contract", {})
    if not isinstance(kinds, dict):
        return ""
    active = set(request.get("kind_policy", {}).get("unit_required", []))
    active.update(request.get("kind_policy", {}).get("stage_required", []))
    active.update(request.get("kind_policy", {}).get("conditional", []))
    authorable_active = {kind for kind in active if kind in kinds and kinds[kind].get("authorable")}
    mappings = [
        f"{kind}<-{','.join(kinds[kind].get('allowed_upstream', [])) or 'NONE'}"
        for kind in sorted(authorable_active)
    ]
    if not mappings:
        return ""
    intra_chains = [
        f"{kind}->{'/'.join(ds)}"
        for kind in sorted(authorable_active)
        for ds in [[d for d in kinds[kind].get("required_downstream", []) if d in authorable_active]]
        if ds
    ]
    intra_note = (
        " Mandatory intra-stage parent->child links (every listed parent ID MUST appear in at least one child's upstream_ids): "
        + "; ".join(intra_chains) + "."
        if intra_chains else ""
    )
    stage_req = [
        k for k in request.get("kind_policy", {}).get("stage_required", [])
        if k in authorable_active
    ]
    stage_req_note = (
        f" Emit at least one element for each stage_required kind ({', '.join(stage_req)}) as well as unit_required kinds."
        if stage_req else ""
    )
    authority_note = (
        " For authority vs knowledge_links: if source_fact_ids/expert_candidate_ids/normative_obligation_ids are non-empty, "
        "set authority to matching FACT/EXPERT/NORMATIVE and NEVER include DESIGN_DERIVED; "
        'use ["DESIGN_DERIVED"] ONLY when all three knowledge_links arrays are empty. '
        "When an upstream OBJ/RULE/STATE/TRANS/ENUM/REL/API ID already exists in upstream_semantic_packet, "
        "reference it in upstream_ids rather than re-creating a duplicate ID with the same meaning."
    )
    return (
        " For semantic_manifest.elements, upstream_ids must use only these parent ID kinds "
        "from existing Request IDs or newly generated same-unit parent IDs: "
        + "; ".join(mappings) + "." + intra_note + stage_req_note + authority_note
    )


def prepare(args: argparse.Namespace) -> dict:
    request_path = Path(args.request).resolve()
    output_path = Path(args.output).resolve()
    request = read_json(request_path)
    request_schema_path = SKILL_ROOT / "schemas/execution/agent-request.schema.json"
    validate(request, read_json(request_schema_path), request_schema_path)
    runtime_schema = request.get("response_schema")
    host_schema = request.get("host_response_schema")
    if not isinstance(runtime_schema, dict):
        raise RuntimeContractError("REQUEST_RUNTIME_RESPONSE_SCHEMA_MISSING")
    if not isinstance(host_schema, dict):
        raise RuntimeContractError("REQUEST_HOST_RESPONSE_SCHEMA_MISSING")
    provider_schema_errors = assert_openai_host_schema(host_schema)
    if provider_schema_errors:
        raise RuntimeContractError(
            "OPENAI_HOST_SCHEMA_UNSUPPORTED:" + "|".join(provider_schema_errors)
        )
    projection = request.get("host_schema_projection")
    if not isinstance(projection, dict) or projection.get("profile") != "OPENAI_STRUCTURED_OUTPUTS_SUBSET_V1":
        raise RuntimeContractError("HOST_SCHEMA_PROJECTION_RECEIPT_MISSING_OR_INVALID")
    required_keys = sorted(runtime_schema.get("required", []))
    allowed_keys = sorted(runtime_schema.get("properties", {}))
    semantic_change = request.get("role") in {"AUTHOR_REWORK", "DOMAIN_EXPERT_REWORK"}
    direct_response = "response" in host_schema.get("properties", {})
    transport_mode = request.get("host_schema_projection", {}).get("transport_projection", {}).get("mode")
    author_transport = transport_mode == "AUTHOR_CANONICAL_SECTIONS_V1"
    expert_compact_transport = transport_mode == "DOMAIN_EXPERT_COMPACT_MARKDOWN_V1"
    finalizer_transport = transport_mode in {"STAGE_FINALIZER_CANONICAL_SECTIONS_V1", "MASTER_PRD_FINALIZER_CANONICAL_SECTIONS_V1"}
    restored_fields = request.get("host_schema_projection", {}).get("transport_projection", {}).get("restored_artifact_fields", [])
    system_instruction = (
        "Execute exactly one isolated semantic model interaction for this Agent Request. "
        "Do not call tools. Return exactly one JSON object matching structured_output.schema. "
        + (
            "The object has only the key response, whose value is the directly typed semantic response; "
            "do not serialize or escape it as JSON text. "
            if direct_response
            else "The legacy object has only the key response_json containing one JSON-encoded response string. "
        )
        + "Do not add outer status, artifacts, or issues keys. "
        + (
            "For AUTHOR, return artifact.section_bodies with exactly the section keys required by the schema; "
            "JSON object member order is irrelevant because Runtime assembles the document in the frozen Request order. "
            "Omit Runtime-owned "
            + (
                "identity, decision, semantic_change, unit_id, sections, document, frozen object_model, and synthesized semantic_manifest fields. "
                if "semantic_manifest" in restored_fields
                else "identity, decision, semantic_change, unit_id, sections, document, and frozen object_model fields. "
            )
            if author_transport
            else (
                "For DOMAIN_EXPERT compact transport, return artifact.unit_id, artifact.object_reviews "
                "(each with object_id, content_markdown, candidate_ids), and artifact.reconciliation. "
                "Follow the prompt Markdown heading and table contract inside content_markdown; "
                "Runtime deterministically expands it into full object_definition and candidates. "
                "Cover all 10 EXPERT_CATEGORIES across object_reviews (emit NOT_APPLICABLE rows for unapplicable categories such as VALUE_DOMAIN, RELATIONSHIP, or ALGORITHM). "
                "If any object's 聚合角色 contains AGGREGATE_ROOT (including AGGREGATE_ROOT_CANDIDATE), you MUST set 聚合适用性：APPLICABLE and emit the 6-column aggregate table (using the root object_id as 成员对象 for single-object aggregates). "
                "Omit Runtime-owned identity, decision, semantic_change, and full JSON object_definition fields. "
                if expert_compact_transport else (
                    "For the stage Finalizer, fill every required artifact.section_bodies key with a nonempty, "
                    "evidence-based summary for that exact heading. Never return an empty section, a heading-only "
                    "placeholder, or artifact.document; Runtime assembles the document in frozen section order. "
                    "Omit Runtime-owned identity, decision, semantic_change, sections, and document fields. "
                    if finalizer_transport else
                    "Copy request_id, role_instance_id, and role exactly; set semantic_change to the required constant. "
                )
            )
        )
        + "Do not emit Markdown or explanatory text."
    )
    system_instruction += (
        " The logical Agent Request is split across two consecutive user JSON objects: "
        "cacheable_contract and transaction. Merge their object fields before execution; neither wrapper changes semantics."
    )
    if request.get("review_finding_contract"):
        system_instruction += (
            " Preserve every input Finding exactly once by filling response.finding_reviews at its matching "
            "Finding-ID key; never merge or rename those keyed findings. Put only independently discovered "
            "findings in response.new_findings, using new IDs."
        )
    if request.get("role") in {"DOMAIN_ARCHITECT_REVIEWER", "DOMAIN_ARCHITECT_REVIEWER_REGRESSION"}:
        subject = request.get("review_subject")
        if not isinstance(subject, dict) or subject.get("kind") != "DOMAIN_EXPERT_CONTRACT":
            raise RuntimeContractError("HOST_DOMAIN_REVIEW_SUBJECT_MISSING_OR_INVALID")
        system_instruction += (
            " Review only the Domain Expert Contract bound by request.review_subject and located at "
            "request.knowledge_context.expert_contracts[0]. current_artifact is intentionally null before "
            "Author execution; never require it and never block merely because it is null. Finding JSON "
            "Pointers are relative to the Domain Expert Contract review-subject root."
        )
    system_instruction += _author_upstream_hint(request)
    chunked = request.get("author_chunk_plan", {}).get("mode") == "MASTER_AUTHOR_BOUNDED_OUTPUT_V1" if isinstance(request.get("author_chunk_plan"), dict) else False
    if chunked:
        system_instruction += (
            " This large Master Author uses a bounded multi-call output contract. "
            "For each index, run author_chunk_adapter.py prepare-part with this Request and invocation, "
            "send only that part's structured schema to the model, and save the exact part envelope. "
            "After all parts, run author_chunk_adapter.py assemble and unwrap its merged envelope. "
            "Do not treat the initial structured_output as the complete Author response."
        )
    omitted_field_names = model_body_omitted_fields(request)
    model_request = {
        key: json.loads(json.dumps(value))
        for key, value in request.items() if key not in omitted_field_names
    }
    omitted_json_pointers = project_nested_model_context(request, model_request)
    derived_contexts = project_derived_role_context(request, model_request)
    model_request_json = canonical_json(model_request)
    cacheable_contract = {
        key: model_request[key] for key in CACHEABLE_MODEL_FIELDS if key in model_request
    }
    transaction = {
        key: value for key, value in model_request.items() if key not in cacheable_contract
    }
    cacheable_json = canonical_json({"cacheable_contract": cacheable_contract})
    transaction_json = canonical_json({"transaction": transaction})
    omitted_fields = {
        field: {
            "sha256": sha256_text(canonical_json(request[field])),
            "utf8_bytes": len(canonical_json(request[field]).encode("utf-8")),
        }
        for field in omitted_field_names
    }
    invocation = {
        "schema_version": 1,
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "role": request["role"],
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "model_input_projection": {
            "schema_version": 1,
            "mode": "CACHE_PREFIX_AND_ROLE_CONTEXT_PROJECTION_V4",
            "source_request_sha256": sha256_file(request_path),
            "omitted_top_level_fields": list(omitted_field_names),
            "omitted_fields": omitted_fields,
            "omitted_json_pointers": omitted_json_pointers,
            "derived_contexts": derived_contexts,
            "projected_request_sha256": sha256_text(model_request_json),
            "projected_request_utf8_bytes": len(model_request_json.encode("utf-8")),
            "cacheable_fields": list(CACHEABLE_MODEL_FIELDS),
            "cacheable_prefix_sha256": sha256_text(cacheable_json),
            "cacheable_prefix_utf8_bytes": len(cacheable_json.encode("utf-8")),
            "transaction_sha256": sha256_text(transaction_json),
            "transaction_utf8_bytes": len(transaction_json.encode("utf-8")),
        },
        "model_interaction_budget": request.get("model_interaction_budget", 1),
        "tool_call_budget": 0,
        "structured_output": {
            "name": "ptc_agent_host_envelope",
            "strict": True,
            "schema": part_schema(request, 0) if chunked else host_schema,
        },
        "runtime_response_contract": {
            "required_top_level_keys": required_keys,
            "allowed_top_level_keys": allowed_keys,
            "identity_constants": {
                "request_id": request["request_id"],
                "role_instance_id": request["role_instance_id"],
                "role": request["role"],
            },
            "semantic_change": semantic_change,
            "forbidden_wrapper_keys": ["status", "artifacts", "issues"],
        },
        "host_execution": _host_execution_attestation(args),
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": cacheable_json},
            {"role": "user", "content": transaction_json},
        ],
    }
    invocation["execution_attempt"] = _claim_host_attempt(request_path, request, invocation)
    invocation_schema_path = SKILL_ROOT / "schemas/execution/agent-host-invocation.schema.json"
    validate(invocation, read_json(invocation_schema_path), invocation_schema_path)
    output_path = Path(args.output).resolve()
    atomic_write_json(output_path, invocation)
    return {
        "status": "PASS",
        "output": str(output_path),
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "model_interaction_budget": request.get("model_interaction_budget", 1),
        "tool_call_budget": 0,
        "model_calls_by_adapter": 0,
    }


def unwrap(args: argparse.Namespace) -> dict:
    envelope_path = Path(args.envelope).resolve()
    request_path = Path(args.request).resolve()
    envelope = read_json(envelope_path)
    request = read_json(request_path)
    # The documented read-only preflight is mandatory even when a Host omits
    # the separate CLI call.  Never turn an invalid envelope into a formal
    # Response or consume its immutable attempt as a successful unwrap.
    checked = preflight(argparse.Namespace(request=str(request_path), envelope=str(envelope_path)))
    if checked["status"] != "PASS":
        raise RuntimeContractError("HOST_PREFLIGHT_FAILED:" + "|".join(checked["errors"]))
    if isinstance(request.get("author_chunk_plan"), dict):
        receipt_path = envelope_path.with_name(envelope_path.name + ".chunks.json")
        if not receipt_path.is_file():
            raise RuntimeContractError("AUTHOR_CHUNK_RECEIPT_REQUIRED")
        verify_chunk_receipt(request_path, request, envelope_path, read_json(receipt_path))
    attempt = _bind_raw_provider_envelope(request_path, request, envelope_path)
    host_schema = request.get("host_response_schema")
    if not isinstance(host_schema, dict):
        raise RuntimeContractError("REQUEST_HOST_RESPONSE_SCHEMA_MISSING")
    if "response" in envelope:
        response = envelope["response"]
        payload_kind = "response"
    elif "response_json" in envelope:
        try:
            response = json.loads(envelope["response_json"])
        except json.JSONDecodeError as exc:
            raise RuntimeContractError(f"HOST_RESPONSE_JSON_INVALID:{exc.msg}") from exc
        payload_kind = "response_json"
    else:
        validate(envelope, host_schema, request_path)
        raise RuntimeContractError("HOST_RESPONSE_PAYLOAD_MISSING")
    if not isinstance(response, dict):
        raise RuntimeContractError("HOST_RESPONSE_JSON_MUST_BE_OBJECT")
    provider_response_sha256 = sha256_text(canonical_json(response))
    response, normalization_changes = normalize_source_analyst_response(response, request)
    response, expert_link_changes = normalize_domain_expert_candidate_links(response, request)
    normalization_changes.extend(expert_link_changes)
    response, author_id_changes = normalize_author_upstream_ids(response, request)
    normalization_changes.extend(author_id_changes)
    normalized_envelope = copy.deepcopy(envelope)
    if payload_kind == "response":
        normalized_envelope["response"] = response
    else:
        normalized_envelope["response_json"] = canonical_json(response)
    validate(normalized_envelope, host_schema, request_path)
    projection = request.get("host_schema_projection", {})
    if any(
        item.get("keyword") == "const"
        for item in projection.get("dropped_constraints", [])
        if isinstance(item, dict)
    ):
        response, const_changes = restore_dropped_composite_consts(
            response, request.get("response_schema", {}),
        )
        normalization_changes.extend(const_changes)
    normalized_business_sha256 = sha256_text(canonical_json(response))
    if projection.get("transport_projection", {}).get("mode") == "DOMAIN_EXPERT_COMPACT_MARKDOWN_V1":
        response, expert_compact_changes = parse_compact_domain_expert_contract(response, request)
        normalization_changes.extend(expert_compact_changes)
        response, post_compact_link_changes = normalize_domain_expert_candidate_links(response, request)
        normalization_changes.extend(post_compact_link_changes)
    response, author_projection_changes = restore_author_canonical_response(response, request)
    normalization_changes.extend(author_projection_changes)
    response = restore_review_findings(response, request)
    for key in ("request_id", "role_instance_id", "role"):
        if response.get(key) != request.get(key):
            raise RuntimeContractError(f"HOST_RESPONSE_IDENTITY_MISMATCH:{key}")
    # Provider telemetry is host authority, never model-authored data.  Some
    # hosts do not expose usage; omission is honest and remains measurable as
    # telemetry_exact=false, while a partially populated record is ambiguous.
    response.pop("metrics", None)
    telemetry_values = {
        "provider_request_id": args.provider_request_id,
        "input_tokens": args.input_tokens,
        "output_tokens": args.output_tokens,
        "duration_ms": args.duration_ms,
    }
    present = [value is not None for value in telemetry_values.values()]
    if any(present) and not all(present):
        raise RuntimeContractError("HOST_TELEMETRY_MUST_BE_COMPLETE_OR_OMITTED")
    telemetry_exact = all(present)
    if telemetry_exact:
        for key in ("input_tokens", "output_tokens", "duration_ms"):
            value = telemetry_values[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise RuntimeContractError(f"HOST_TELEMETRY_INVALID:{key}")
        response["metrics"] = {
            "provider_request_id": args.provider_request_id,
            "provider_calls": request.get("model_interaction_budget", 1),
            "tool_calls": 0,
            "input_tokens": args.input_tokens,
            "output_tokens": args.output_tokens,
            "duration_ms": args.duration_ms,
        }
    runtime_schema = request.get("response_schema")
    if not isinstance(runtime_schema, dict):
        raise RuntimeContractError("REQUEST_RUNTIME_RESPONSE_SCHEMA_MISSING")
    response = strip_optional_transport_nulls(response, runtime_schema)
    validate(response, runtime_schema, request_path)
    validate_rework_coverage(request, response)
    output_path = Path(args.output).resolve()
    normalization_binding = None
    if normalization_changes:
        receipt_seed = {
            "request_sha256": sha256_file(request_path),
            "envelope_sha256": sha256_file(envelope_path),
            "output_path": str(output_path),
            "provider_response_value_sha256": provider_response_sha256,
            "normalized_response_value_sha256": sha256_text(canonical_json(response)),
            "changes": normalization_changes,
        }
        receipt_id = f"HNR-{sha256_text(canonical_json(receipt_seed))[:24].upper()}"
        receipt_path = _normalization_receipt_path(output_path, receipt_id)
        receipt = {
            "schema_version": 1,
            "receipt_id": receipt_id,
            "policy": (
                "DOMAIN_EXPERT_COMPACT_MARKDOWN_PARSE_V1"
                if any(
                    item.get("policy") == "DOMAIN_EXPERT_COMPACT_MARKDOWN_PARSE_V1"
                    for item in normalization_changes
                )
                else (
                    "HOST_DROPPED_CONSTRAINT_NORMALIZATION_V1"
                    if any(
                        item.get("operation") == "RESTORE_DROPPED_COMPOSITE_CONST"
                        for item in normalization_changes
                    )
                    else (
                        "DOMAIN_EXPERT_EXPLICIT_CANDIDATE_LINK_V1"
                        if any(item.get("policy") == "DOMAIN_EXPERT_EXPLICIT_CANDIDATE_LINK_V1"
                               for item in normalization_changes)
                        else "SOURCE_ANALYST_DETERMINISTIC_NORMALIZATION_V1"
                    )
                )
            ),
            "request_id": request.get("request_id"),
            "request_path": str(request_path),
            "request_sha256": sha256_file(request_path),
            "provider_envelope_path": str(envelope_path),
            "provider_envelope_sha256": sha256_file(envelope_path),
            "provider_response_value_sha256": provider_response_sha256,
            "normalized_business_response_value_sha256": normalized_business_sha256,
            "emitted_response_value_sha256": sha256_text(canonical_json(response)),
            "output_path": str(output_path),
            "changes": normalization_changes,
        }
        _write_immutable_receipt(receipt_path, receipt)
        normalization_binding = {
            "receipt_id": receipt_id,
            "receipt_path": str(receipt_path.resolve()),
            "receipt_sha256": sha256_file(receipt_path),
            "change_count": len(normalization_changes),
        }
    atomic_write_json(output_path, response)
    completed_attempt = _complete_host_attempt(
        request_path, request, output_path, args.provider_request_id
    )
    result = {
        "status": "PASS",
        "output": str(output_path),
        "request_id": response["request_id"],
        "telemetry_exact": telemetry_exact,
        "provider_calls": request.get("model_interaction_budget", 1),
    }
    if normalization_binding:
        result["normalization_receipt"] = normalization_binding
    if completed_attempt:
        result["execution_attempt"] = {
            "attempt_id": completed_attempt["attempt_id"],
            "ledger_path": str(_attempt_ledger_path(request_path, request["request_id"]).resolve()),
            "status": completed_attempt["status"],
        }
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic v2 Agent Host contract adapter; it never calls a model.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--request", required=True)
    prepare_parser.add_argument("--output", required=True)
    prepare_parser.add_argument("--host-capabilities")
    prepare_parser.add_argument("--require-host-capabilities", action="store_true")
    preflight_parser = subparsers.add_parser("preflight")
    preflight_parser.add_argument("--request", required=True)
    preflight_parser.add_argument("--envelope", required=True)
    unwrap_parser = subparsers.add_parser("unwrap")
    unwrap_parser.add_argument("--envelope", required=True)
    unwrap_parser.add_argument("--request", required=True)
    unwrap_parser.add_argument("--output", required=True)
    unwrap_parser.add_argument("--provider-request-id")
    unwrap_parser.add_argument("--input-tokens", type=int)
    unwrap_parser.add_argument("--output-tokens", type=int)
    unwrap_parser.add_argument("--duration-ms", type=int)
    return parser


def main() -> int:
    try:
        args = build_parser().parse_args()
        result = {"prepare": prepare, "preflight": preflight, "unwrap": unwrap}[args.command](args)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] == "PASS" else 2
    except (RuntimeContractError, OSError, KeyError, ValueError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
