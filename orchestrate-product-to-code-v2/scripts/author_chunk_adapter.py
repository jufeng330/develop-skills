#!/usr/bin/env python3
"""Prepare and assemble bounded Author semantic calls; never call a model."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from runtime.author_chunks import fragment_value, merge_fragments, part_schema
from runtime.gate_engine import validate_schema
from runtime.host_schema import assert_openai_host_schema
from runtime.semantic_unit_engine import RuntimeContractError, atomic_write_json, read_json, sha256_file


def _fragment_path(directory: Path, index: int) -> Path:
    return directory / f"part-{index:02d}.json"


def _bounded_session_path(request_path: Path, target: Path) -> None:
    session_root = request_path.parent.parent if request_path.parent.name == "requests" else request_path.parent
    if not target.resolve().is_relative_to(session_root.resolve()):
        raise RuntimeContractError(f"AUTHOR_CHUNK_PATH_OUTSIDE_SESSION:{target}")


def prepare_part(args: argparse.Namespace) -> dict:
    request_path = Path(args.request).resolve()
    invocation_path = Path(args.invocation).resolve()
    directory = Path(args.fragments_dir).resolve()
    _bounded_session_path(request_path, directory)
    _bounded_session_path(request_path, Path(args.output))
    request, invocation = read_json(request_path), read_json(invocation_path)
    if invocation.get("request_sha256") != sha256_file(request_path):
        raise RuntimeContractError("AUTHOR_CHUNK_INVOCATION_REQUEST_DRIFT")
    if invocation.get("model_interaction_budget") != request.get("model_interaction_budget"):
        raise RuntimeContractError("AUTHOR_CHUNK_INVOCATION_BUDGET_DRIFT")
    if invocation.get("role_instance_id") != request.get("role_instance_id"):
        raise RuntimeContractError("AUTHOR_CHUNK_INVOCATION_ROLE_DRIFT")
    index = args.index
    schema = part_schema(request, index)
    errors = assert_openai_host_schema(schema)
    if errors:
        raise RuntimeContractError("AUTHOR_CHUNK_HOST_SCHEMA_UNSUPPORTED:" + "|".join(errors[:8]))
    prior: list[dict] = []
    for prior_index in range(index):
        path = _fragment_path(directory, prior_index)
        if not path.is_file():
            raise RuntimeContractError(f"AUTHOR_CHUNK_PRIOR_MISSING:{prior_index}")
        envelope = read_json(path)
        fragment_value(request, prior_index, envelope, SKILL_ROOT)
        prior.append({
            "part_index": prior_index,
            "sha256": sha256_file(path),
            "artifact": envelope["response"]["artifact"],
        })
    part = request["author_chunk_plan"]["parts"][index]
    messages = list(invocation["messages"])
    messages.append({
        "role": "user",
        "content": json.dumps({
            "part_index": index,
            "part_count": request["model_interaction_budget"],
            "current_part": part,
            "accepted_prior_parts": prior,
            "instruction": (
                "Complete only current_part (" + str(index + 1)
                + " of " + str(request["model_interaction_budget"])
                + ") matching structured_output.schema. Reuse Stable IDs and meaning "
                "from accepted_prior_parts; do not call tools."
            ),
        }, ensure_ascii=False),
    })
    result = {
        "request_id": request["request_id"],
        "role_instance_id": request["role_instance_id"],
        "part_index": index,
        "part_count": request["model_interaction_budget"],
        "output_path": str(_fragment_path(directory, index)),
        "messages": messages,
        "structured_output": {
            "name": f"ptc_author_part_{index:02d}", "strict": True, "schema": schema,
        },
        "tool_call_budget": 0,
        "model_interaction_budget": 1,
    }
    atomic_write_json(Path(args.output).resolve(), result)
    return {"status": "PASS", "part_index": index, "output": str(Path(args.output).resolve())}


def assemble(args: argparse.Namespace) -> dict:
    request_path = Path(args.request).resolve()
    directory = Path(args.fragments_dir).resolve()
    output_path = Path(args.output).resolve()
    _bounded_session_path(request_path, directory)
    _bounded_session_path(request_path, output_path)
    request = read_json(request_path)
    count = request["model_interaction_budget"]
    paths = [_fragment_path(directory, index) for index in range(count)]
    if any(not path.is_file() for path in paths):
        raise RuntimeContractError("AUTHOR_CHUNK_FRAGMENTS_INCOMPLETE")
    merged = merge_fragments(request, [read_json(path) for path in paths], SKILL_ROOT)
    errors = validate_schema(merged, request["host_response_schema"], SKILL_ROOT)
    if errors:
        raise RuntimeContractError("AUTHOR_CHUNK_FULL_SCHEMA_INVALID:" + "|".join(errors[:8]))
    if output_path.exists() and read_json(output_path) != merged:
        raise RuntimeContractError("AUTHOR_CHUNK_ENVELOPE_CONFLICT")
    atomic_write_json(output_path, merged)
    receipt = {
        "schema_version": 1,
        "mode": "MASTER_AUTHOR_BOUNDED_OUTPUT_V1",
        "request_id": request["request_id"],
        "request_sha256": sha256_file(request_path),
        "envelope_path": str(output_path),
        "envelope_sha256": sha256_file(output_path),
        "fragment_paths": [str(path) for path in paths],
        "fragment_sha256": [sha256_file(path) for path in paths],
        "provider_calls": count,
        "model_calls_by_adapter": 0,
    }
    receipt_path = output_path.with_name(output_path.name + ".chunks.json")
    if receipt_path.exists() and read_json(receipt_path) != receipt:
        raise RuntimeContractError("AUTHOR_CHUNK_RECEIPT_CONFLICT")
    atomic_write_json(receipt_path, receipt)
    return {"status": "PASS", "output": str(output_path), "receipt": str(receipt_path)}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare-part")
    prepare.add_argument("--request", required=True)
    prepare.add_argument("--invocation", required=True)
    prepare.add_argument("--fragments-dir", required=True)
    prepare.add_argument("--index", type=int, required=True)
    prepare.add_argument("--output", required=True)
    assemble_parser = sub.add_parser("assemble")
    assemble_parser.add_argument("--request", required=True)
    assemble_parser.add_argument("--fragments-dir", required=True)
    assemble_parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare_part(args) if args.command == "prepare-part" else assemble(args), ensure_ascii=False))
        return 0
    except (RuntimeContractError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
