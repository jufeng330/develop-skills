#!/usr/bin/env python3
"""Codex CLI semantic Host for the event-driven stage driver.

This process transports frozen model invocations. It never authors semantic
values; the Codex model returns each strict envelope. The stage driver waits
for this process completion, not for controller-side Agent polling.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from runtime.gate_engine import validate_schema
from runtime.semantic_unit_engine import RuntimeContractError, atomic_write_json, read_json
from scripts import agent_host_adapter, author_chunk_adapter


def _prompt(messages: list[dict]) -> str:
    if not messages or any(item.get("role") not in {"system", "user"} or not isinstance(item.get("content"), str) for item in messages):
        raise RuntimeContractError("CODEX_CLI_MESSAGES_INVALID")
    return "\n\n".join(f"<{item['role']}>\n{item['content']}\n</{item['role']}>" for item in messages)


def _tool_events(events: str) -> list[str]:
    forbidden = {"command_execution", "file_change", "mcp_tool_call", "web_search", "tool_call"}
    found: list[str] = []
    for line in events.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if isinstance(item, dict) and item.get("type") in forbidden:
            found.append(str(item["type"]))
    return found


def _extract_telemetry(events_text: str, duration_ms: int) -> dict[str, Any]:
    provider_request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    for line in events_text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"]:
            provider_request_id = event["thread_id"]
        elif event_type == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                in_tok = usage.get("input_tokens")
                out_tok = usage.get("output_tokens")
                if (
                    isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0
                    and isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0
                ):
                    input_tokens = in_tok
                    output_tokens = out_tok
    if provider_request_id is None or input_tokens is None or output_tokens is None or duration_ms < 0:
        return {
            "provider_request_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "duration_ms": None,
        }
    return {
        "provider_request_id": provider_request_id,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "duration_ms": duration_ms,
    }


def _atomic_write_compact_json(path: Path, value: Any) -> None:
    """Write single-line compact JSON atomically with restricted permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def invoke_codex(invocation: dict, output: Path, *, codex_binary: str | None = None) -> dict[str, Any]:
    """Make one tool-free structured Codex invocation and preserve raw evidence."""
    binary = codex_binary or shutil.which("codex")
    if not binary:
        raise RuntimeContractError("CODEX_CLI_NOT_AVAILABLE")
    if invocation.get("tool_call_budget") != 0 or invocation.get("model_interaction_budget") != 1:
        raise RuntimeContractError("CODEX_CLI_INVOCATION_BUDGET_INVALID")
    structured = invocation.get("structured_output")
    schema = structured.get("schema") if isinstance(structured, dict) else None
    if not isinstance(schema, dict):
        raise RuntimeContractError("CODEX_CLI_SCHEMA_MISSING")
    output.parent.mkdir(parents=True, exist_ok=True)
    schema_path = output.with_name(output.name + ".schema.json")
    raw_path = output.with_name(output.name + ".raw.txt")
    events_path = output.with_name(output.name + ".events.jsonl")
    _atomic_write_compact_json(schema_path, schema)
    codex_model = os.environ.get("PTC_V2_CODEX_MODEL", "").strip()
    command = [binary, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only"]
    if codex_model:
        command.extend(["--model", codex_model])
    command.extend(["--output-schema", str(schema_path), "--output-last-message", str(raw_path), "--json", "-"])
    environment = {**os.environ, "PTC_V2_CODEX_REQUEST_ID": str(invocation.get("request_id", ""))}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ptc-v2-codex-iso-") as isolated_cwd:
        result = subprocess.run(command, input=_prompt(invocation["messages"]), text=True,
                                capture_output=True, cwd=isolated_cwd, env=environment, check=False)
    duration_ms = max(0, int(round((time.monotonic() - started) * 1000)))
    events_path.write_text(result.stdout, encoding="utf-8")
    if result.returncode:
        raise RuntimeContractError(f"CODEX_CLI_EXIT:{result.returncode}:{result.stderr[-500:]}")
    tool_events = _tool_events(result.stdout)
    if tool_events:
        raise RuntimeContractError("CODEX_CLI_TOOL_BUDGET_EXCEEDED:" + ",".join(tool_events))
    if not raw_path.is_file():
        raise RuntimeContractError("CODEX_CLI_OUTPUT_MISSING")
    try:
        envelope = json.loads(raw_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeContractError(f"CODEX_CLI_OUTPUT_NOT_JSON:{exc.msg}") from exc
    errors = validate_schema(envelope, schema, schema_path)
    if errors:
        raise RuntimeContractError("CODEX_CLI_SCHEMA_INVALID:" + "|".join(errors[:8]))
    atomic_write_json(output, envelope)
    return _extract_telemetry(result.stdout, duration_ms)


def execute(request_path: Path, response_path: Path) -> dict:
    request_path, response_path = request_path.resolve(), response_path.resolve()
    if not request_path.is_file():
        raise RuntimeContractError(f"CODEX_CLI_REQUEST_MISSING:{request_path}")
    session = request_path.parent.parent
    if request_path.parent.name != "requests" or not response_path.is_relative_to(session):
        raise RuntimeContractError("CODEX_CLI_PATH_OUTSIDE_SESSION")
    request = read_json(request_path)
    if response_path.exists():
        raise RuntimeContractError("CODEX_CLI_RESPONSE_ALREADY_EXISTS")
    control = session / "control" / "stage-driver"
    control.mkdir(parents=True, exist_ok=True)
    stem = request["request_id"]
    invocation_path = control / f"{stem}.codex-cli.invocation.json"
    agent_host_adapter.prepare(argparse.Namespace(request=str(request_path), output=str(invocation_path)))
    invocation = read_json(invocation_path)
    chunk_plan = request.get("author_chunk_plan")
    telemetry_records: list[dict[str, Any]] = []
    if isinstance(chunk_plan, dict) and chunk_plan.get("mode") == "MASTER_AUTHOR_BOUNDED_OUTPUT_V1":
        directory = control / f"{stem}.codex-cli.chunks"
        for index in range(request["model_interaction_budget"]):
            part_invocation_path = control / f"{stem}.codex-cli.part-{index:02d}.invocation.json"
            author_chunk_adapter.prepare_part(argparse.Namespace(
                request=str(request_path), invocation=str(invocation_path),
                fragments_dir=str(directory), index=index, output=str(part_invocation_path),
            ))
            part = read_json(part_invocation_path)
            telemetry_records.append(invoke_codex(part, Path(part["output_path"])) or {})
        envelope_path = control / f"{stem}.codex-cli.envelope.json"
        author_chunk_adapter.assemble(argparse.Namespace(
            request=str(request_path), fragments_dir=str(directory), output=str(envelope_path),
        ))
    else:
        envelope_path = control / f"{stem}.codex-cli.envelope.json"
        telemetry_records.append(invoke_codex(invocation, envelope_path) or {})
    check = agent_host_adapter.preflight(argparse.Namespace(request=str(request_path), envelope=str(envelope_path)))
    if check["status"] != "PASS":
        raise RuntimeContractError("CODEX_CLI_PREFLIGHT_FAILED:" + "|".join(check["errors"][:8]))
    if telemetry_records and all(
        rec.get("provider_request_id") is not None
        and rec.get("input_tokens") is not None
        and rec.get("output_tokens") is not None
        and rec.get("duration_ms") is not None
        for rec in telemetry_records
    ):
        telemetry_kwargs = {
            "provider_request_id": str(telemetry_records[-1]["provider_request_id"]),
            "input_tokens": sum(int(rec["input_tokens"]) for rec in telemetry_records),
            "output_tokens": sum(int(rec["output_tokens"]) for rec in telemetry_records),
            "duration_ms": sum(int(rec["duration_ms"]) for rec in telemetry_records),
        }
    else:
        telemetry_kwargs = {
            "provider_request_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "duration_ms": None,
        }
    return agent_host_adapter.unwrap(argparse.Namespace(
        request=str(request_path), envelope=str(envelope_path), output=str(response_path),
        **telemetry_kwargs,
    ))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--response", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = execute(args.request, args.response)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (RuntimeContractError, ValueError, KeyError, OSError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
