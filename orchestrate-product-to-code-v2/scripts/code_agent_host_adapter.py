#!/usr/bin/env python3
"""Prepare and unwrap strict code-Agent Host contracts without calling a model."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any


SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from runtime.gate_engine import validate_schema
from runtime.code_execution import _git_changes
from runtime.code_spec_card import compile_l4_code_spec_card
from runtime.host_schema import (
    assert_openai_host_schema,
    build_host_response_contract,
    strip_optional_transport_nulls,
)
from runtime.model_input_projection import compact_upstream_context_entries
from runtime.semantic_unit_engine import (
    RuntimeContractError,
    atomic_write_json,
    read_json,
    sha256_file,
)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _contracts(request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    runtime_schema = request.get("result_schema")
    if not isinstance(runtime_schema, dict):
        raise RuntimeContractError("CODE_REQUEST_RESULT_SCHEMA_MISSING")
    compiled_schema, compiled_projection = build_host_response_contract(runtime_schema)
    host_schema = request.get("host_result_schema", compiled_schema)
    projection = request.get("host_schema_projection", compiled_projection)
    if host_schema != compiled_schema:
        raise RuntimeContractError("CODE_HOST_RESULT_SCHEMA_DRIFT")
    normalized_projection = dict(projection)
    if isinstance(normalized_projection.get("dropped_constraints"), list):
        normalized_projection["dropped_constraints"] = sorted(
            normalized_projection["dropped_constraints"],
            key=lambda item: (item.get("path", ""), item.get("keyword", "")),
        )
    if normalized_projection != compiled_projection:
        raise RuntimeContractError("CODE_HOST_SCHEMA_PROJECTION_DRIFT")
    errors = assert_openai_host_schema(host_schema)
    if errors:
        raise RuntimeContractError("OPENAI_CODE_HOST_SCHEMA_UNSUPPORTED:" + "|".join(errors))
    return runtime_schema, host_schema, compiled_projection


def _validate(value: Any, schema: dict[str, Any], base_path: Path, code: str) -> None:
    errors = validate_schema(value, schema, base_path)
    if errors:
        raise RuntimeContractError(code + ":" + "|".join(errors))


def _contract_sha256(request_path: Path, request: dict[str, Any]) -> str:
    """Resolve the Runtime-owned contract binding without trusting model output."""
    bound = request.get("contract_sha256")
    if isinstance(bound, str) and bound:
        return bound
    # Compatibility for immutable requests created before contract_sha256 was
    # embedded. Requests live at <session>/requests/<request-id>.json.
    state_path = request_path.parent.parent / "state.json"
    state = read_json(state_path)
    unit = state.get("units", {}).get(request.get("unit_id"), {})
    if Path(unit.get("request_path", "")).resolve() != request_path:
        raise RuntimeContractError("CODE_HOST_LEGACY_REQUEST_STATE_MISMATCH")
    if unit.get("code_request_sha256") != sha256_file(request_path):
        raise RuntimeContractError("CODE_HOST_LEGACY_REQUEST_HASH_MISMATCH")
    contract_sha = state.get("code_execution_contract", {}).get("sha256")
    if not isinstance(contract_sha, str) or not contract_sha:
        raise RuntimeContractError("CODE_HOST_CONTRACT_HASH_MISSING")
    return contract_sha


def _bind_runtime_identity(
    request_path: Path, request: dict[str, Any], response: dict[str, Any]
) -> dict[str, Any]:
    """Replace model-declared transport identity with Host-owned bindings."""
    bound = dict(response)
    bound.update({
        "request_id": request["request_id"],
        "unit_id": request["unit_id"],
        "stage": request["stage"],
        "request_sha256": sha256_file(request_path),
        "contract_sha256": _contract_sha256(request_path, request),
    })
    return bound


def _bind_workspace_changes(request: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    """Project the complete Git changeset from the bound worktree, not model claims."""
    project_root = Path(request["workspace"]["project_root"]).resolve()
    changed_files: list[dict[str, Any]] = []
    for path, operation in sorted(_git_changes(project_root).items()):
        target = (project_root / path).resolve()
        changed_files.append({
            "path": path,
            "operation": operation,
            "sha256": None if operation == "DELETE" else sha256_file(target),
        })
    bound = dict(response)
    bound["changed_files"] = changed_files
    return bound


def _load_stage_authoring_prompt(stage: str) -> str:
    prompt_path = SKILL_ROOT / "references" / "prompts" / "stages" / stage / "authoring.md"
    if not prompt_path.is_file():
        return ""
    return prompt_path.read_text(encoding="utf-8").strip()


def prepare(request_path: Path, output_path: Path) -> dict[str, Any]:
    request_path = request_path.resolve()
    request = read_json(request_path)
    if request.get("execution_class") != "CODE":
        raise RuntimeContractError("CODE_HOST_REQUEST_EXECUTION_CLASS_INVALID")
    if request.get("model_interaction_budget") != 1:
        raise RuntimeContractError("CODE_HOST_MODEL_BUDGET_INVALID")
    runtime_schema, host_schema, projection = _contracts(request)
    model_request = {
        key: value
        for key, value in request.items()
        if key not in {
            "result_schema", "host_result_schema", "host_schema_projection",
            "upstream_handoffs", "scope_map", "accepted_workspace_baseline",
        }
    }
    accepted_baseline = request.get("accepted_workspace_baseline")
    if isinstance(accepted_baseline, list):
        model_request["accepted_workspace_unit_count"] = len(accepted_baseline)
    stage_name = str(request.get("stage", ""))
    if isinstance(request.get("upstream_context"), list) and request["upstream_context"]:
        model_request.pop("upstream_context", None)
        model_request["upstream_semantic_packet"] = compact_upstream_context_entries(
            stage_name, request["upstream_context"]
        )
        if "l4_code_spec_card" not in model_request:
            model_request["l4_code_spec_card"] = compile_l4_code_spec_card(
                SKILL_ROOT, stage_name, str(request.get("unit_id", "")), request["upstream_context"]
            )
    request_json = canonical_json(model_request)
    stage_prompt = _load_stage_authoring_prompt(stage_name)
    system_content = (
        "Execute exactly one isolated code implementation task. Use tools only inside "
        "workspace.project_root and modify only workspace.allowed_write_roots. Never modify "
        "workspace.protected_paths. Treat l4_code_spec_card and upstream_semantic_packet as the "
        "sole product/design authority; NEVER copy entity fields, forms, or generic CRUD templates "
        "from other L4 pages in the repository. Do not run verification_commands; Runtime owns "
        "verification. Return exactly one JSON object matching structured_output.schema. The object "
        "has only the key response; its value is the code-task result. Do not emit Markdown or "
        "explanatory text."
    )
    if stage_prompt:
        system_content = f"{system_content}\n\n---\n{stage_prompt}"
    invocation = {
        "schema_version": 1,
        "request_id": request["request_id"],
        "unit_id": request["unit_id"],
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "model_interaction_budget": 1,
        "structured_output": {
            "name": "ptc_code_agent_host_envelope",
            "strict": True,
            "schema": host_schema,
        },
        "runtime_result_contract": {
            "result_schema_sha256": sha256_text(canonical_json(runtime_schema)),
            "host_result_schema_sha256": sha256_text(canonical_json(host_schema)),
            "projection_sha256": sha256_text(canonical_json(projection)),
        },
        "messages": [
            {"role": "system", "content": system_content},
            {"role": "user", "content": request_json},
        ],
    }
    atomic_write_json(output_path.resolve(), invocation)
    return {
        "status": "PASS",
        "output": str(output_path.resolve()),
        "request_id": request["request_id"],
        "unit_id": request["unit_id"],
        "model_calls_by_adapter": 0,
    }


def unwrap(request_path: Path, envelope_path: Path, output_path: Path) -> dict[str, Any]:
    request_path = request_path.resolve()
    envelope_path = envelope_path.resolve()
    request = read_json(request_path)
    envelope = read_json(envelope_path)
    runtime_schema, host_schema, _projection = _contracts(request)
    _validate(envelope, host_schema, request_path, "CODE_HOST_ENVELOPE_SCHEMA_INVALID")
    response = envelope.get("response")
    if not isinstance(response, dict):
        raise RuntimeContractError("CODE_HOST_RESPONSE_MISSING")
    response = strip_optional_transport_nulls(response, runtime_schema)
    response = _bind_runtime_identity(request_path, request, response)
    response = _bind_workspace_changes(request, response)
    _validate(response, runtime_schema, request_path, "CODE_HOST_RUNTIME_RESULT_SCHEMA_INVALID")
    atomic_write_json(output_path.resolve(), response)
    return {
        "status": "PASS",
        "output": str(output_path.resolve()),
        "output_sha256": sha256_file(output_path.resolve()),
        "request_id": request["request_id"],
        "unit_id": request["unit_id"],
        "model_calls_by_adapter": 0,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic strict-schema adapter for v2 code implementation Agents."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare_parser = subparsers.add_parser("prepare")
    prepare_parser.add_argument("--request", required=True)
    prepare_parser.add_argument("--output", required=True)
    unwrap_parser = subparsers.add_parser("unwrap")
    unwrap_parser.add_argument("--request", required=True)
    unwrap_parser.add_argument("--envelope", required=True)
    unwrap_parser.add_argument("--output", required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.command == "prepare":
            result = prepare(Path(args.request), Path(args.output))
        else:
            result = unwrap(Path(args.request), Path(args.envelope), Path(args.output))
    except RuntimeContractError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
