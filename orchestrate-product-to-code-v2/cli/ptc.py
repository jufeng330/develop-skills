#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from runtime.delivery_engine import approve_stage, assemble_stage, create_handoff, publish_readable, rebind_knowledge_registry
from runtime.code_execution import (
    accept_code_result,
    is_code_stage,
    prepare_code_batch,
    prepare_code_task,
)
from runtime.gate_engine import validate_schema_file
from runtime.stage_driver import complete_codex_agent, drive_codex_session, drive_session
from runtime.role_runner import (
    apply_exact_registrar_correction_without_model,
    apply_exact_reissue_without_model,
    apply_exact_trace_correction_without_model,
    accept_response,
    prepare_batch,
    prepare_request,
    replay_existing_author_gate,
    replay_existing_frozen_author_contract,
    replay_existing_rework_base,
    route_existing_author_gate_rework,
    route_existing_author_rework_review,
    route_existing_registry_debt_review,
    route_existing_reviewer_blocked_rework,
    route_existing_domain_review_rework,
    settle_existing_domain_review_diagnosis,
)
from runtime.knowledge_engine import validate_registry_integrity
from runtime.semantic_unit_engine import (
    RuntimeContractError,
    atomic_write_json,
    available_agent_slots,
    accept_blocked_as_debt,
    accept_debt,
    approve_inventory,
    bind_active_request,
    load_state,
    load_profile,
    migrate_legacy_state,
    pending_stage_role,
    ready_stage_roles,
    read_json,
    rebind_recoverable_request_inputs,
    record_accepted_telemetry_correction,
    record_provider_request_failure,
    record_runtime_response_failure,
    refresh_failure_projection,
    recover_rework_cycle_path_collision,
    record_event,
    reissue_agent_request,
    save_state,
    set_knowledge_max_reworks,
    set_max_reworks,
    set_max_concurrency,
    resolved_accepted_metrics,
    set_quality_debt_mode,
    sha256_file,
    sha256_value,
    supersede_blocked_stage_role,
    create_session,
)


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _persist_contract_block(session: Path, state: dict[str, Any], error: Exception,
                            failure_class: str, event_type: str,
                            recovery_command: str) -> None:
    """Persist control-plane contract failures before re-raising."""
    failure = {
        "error": str(error),
        "failure_class": failure_class,
        "blocked": True,
        "recoverable": True,
        "recovery_command": recovery_command,
        "controller_model_calls": 0,
    }
    state["status"] = "BLOCKED"
    state["last_error"] = failure
    record_event(state, event_type, failure)
    save_state(session, state)


def parse_inputs(items: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for item in items:
        if "=" not in item:
            raise RuntimeContractError(f"INPUT_MUST_BE_NAME_PATH:{item}")
        name, raw_path = item.split("=", 1)
        if not name or not raw_path or name in result:
            raise RuntimeContractError(f"INPUT_INVALID_OR_DUPLICATE:{item}")
        result[name] = Path(raw_path)
    return result


def parse_units(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def parse_objects(items: list[str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for item in items:
        if "=" not in item:
            raise RuntimeContractError(f"OBJECT_MUST_BE_UNIT_ID:{item}")
        unit_id, object_id = item.split("=", 1)
        if not unit_id or not object_id:
            raise RuntimeContractError(f"OBJECT_INVALID:{item}")
        result.setdefault(unit_id, []).append(object_id)
    return result


def next_action(state: dict[str, Any]) -> dict[str, Any]:
    if is_code_stage(state.get("stage", "")) and not state.get("code_execution_contract", {}).get("fixture_waiver"):
        ready = [
            item for item in state.get("units", {}).values()
            if item.get("status") in {"PENDING", "REWORK_PENDING"}
        ]
        if ready and available_agent_slots(state) > 0:
            capacity = min(1, available_agent_slots(state), len(ready))
            if capacity == 1:
                return {"command": "prepare-code", "unit_id": ready[0]["unit_id"]}
            return {
                "command": "prepare-code-batch",
                "limit": capacity,
                "unit_ids": [item["unit_id"] for item in ready[:capacity]],
            }
        waiting = next(
            (item for item in state.get("units", {}).values() if item.get("status") == "WAITING_FOR_AGENT"),
            None,
        )
        if waiting:
            return {
                "command": "accept-code",
                "unit_id": waiting["unit_id"],
                "request_path": waiting.get("request_path"),
            }
    if state.get("stage") == "master-prd" and not state.get("inventory_approval"):
        source_roles = [item for item in state.get("stage_roles", []) if item.get("role") == "SOURCE_ANALYST"]
        if source_roles and all(item.get("status") in {"PASS", "PASS_WITH_DEBT"} for item in source_roles):
            return {
                "command": "approve-inventory",
                "scope": "stage",
                "status": "HUMAN_APPROVAL_REQUIRED",
            }
    role = pending_stage_role(state)
    if role is not None:
        if role["status"] == "PENDING":
            frontier = ready_stage_roles(state)
            capacity = min(state.get("max_concurrency", 3), len(frontier) or 1)
            if capacity == 1:
                target = frontier[0] if frontier else role
                return {
                    "command": "prepare", "scope": "stage", "role": target["role"],
                    "unit_id": target.get("unit_id"),
                }
            return {
                "command": "prepare-batch", "scope": "stage",
                "limit": capacity,
                "roles": [item["role"] for item in frontier],
                "unit_ids": [item.get("unit_id") for item in frontier],
            }
        if role["status"] == "WAITING_FOR_AGENT":
            return {"command": "accept", "scope": "stage", "role": role["role"], "unit_id": role.get("unit_id"), "request_path": role["request_path"]}
        return {"command": "inspect", "scope": "stage", "role": role["role"], "unit_id": role.get("unit_id"), "status": role["status"]}
    units = list(state["units"].values())
    if state.get("automation_policy", {}).get("continue_independent_units"):
        actionable = {"WAITING_FOR_AGENT", "PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
        units = [unit for unit in units if unit["status"] in actionable] + [
            unit for unit in units if unit["status"] not in actionable
        ]
    ready_statuses = {"PENDING", "REVIEW_PENDING", "REWORK_PENDING", "REGRESSION_PENDING"}
    if state.get("automation_policy", {}).get("continue_independent_units"):
        ready_units = [unit for unit in units if unit["status"] in ready_statuses]
    else:
        ready_units = []
        for unit in units:
            if unit["status"] in {"PASS", "PASS_WITH_DEBT"}:
                continue
            if unit["status"] not in ready_statuses:
                break
            ready_units.append(unit)
    available_slots = available_agent_slots(state)
    if ready_units and available_slots > 0:
        capacity = min(available_slots, len(ready_units))
        if capacity == 1:
            unit = ready_units[0]
            return {"command": "prepare", "unit_id": unit["unit_id"], "role": unit["next_role"]}
        return {
            "command": "prepare-batch",
            "limit": state.get("max_concurrency", 3),
            "unit_ids": [item["unit_id"] for item in ready_units[:capacity]],
        }
    for unit in units:
        if unit["status"] == "WAITING_FOR_AGENT":
            return {"command": "accept", "unit_id": unit["unit_id"], "role": unit["next_role"], "request_path": unit["request_path"]}
        if unit["status"] in {"DIAGNOSIS_REQUIRED", "BLOCKED", "FAILED", "TIMED_OUT", "PROVIDER_REJECTED"}:
            return {"command": "inspect", "unit_id": unit["unit_id"], "status": unit["status"]}
    if state["status"] == "UNITS_COMPLETED":
        return {"command": "assemble"}
    if state["status"] == "READY_FOR_APPROVAL":
        return {"command": "approve"}
    if state["status"] in {"PASS", "PASS_WITH_DEBT"} and not state.get("handoff"):
        return {"command": "handoff"}
    return {"command": "none", "status": state["status"]}


def state_summary(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "session_id": state["session_id"],
        "stage": state["stage"],
        "unit_kind": state.get("unit_kind", "L4"),
        "status": state["status"],
        "execution_status": state.get("execution_status"),
        "quality_status": state.get("quality_status"),
        "role_flow": state["role_flow"],
        "knowledge_review_flow": state.get("knowledge_review_flow", "expert-reviewer"),
        "max_reworks": state["max_reworks"],
        "code_max_repairs": state.get("code_max_repairs", 0),
        "knowledge_max_reworks": state.get("knowledge_max_reworks", state["max_reworks"]),
        "max_concurrency": state.get("max_concurrency", 3),
        "mode": state.get("mode", "guided"),
        "execution_mode": state.get("execution_mode", "serial"),
        "quality_debt_mode": state.get("quality_debt_mode", "manual"),
        "completion_policy": state.get("completion_policy", "strict"),
        "missing_inputs": state.get("missing_inputs", []),
        "required_handoff_stages": state.get("required_handoff_stages", []),
        "missing_semantic_handoffs": state.get("missing_semantic_handoffs", []),
        "scope_map": state.get("scope_map"),
        "execution_class": state.get("execution_class", "SEMANTIC"),
        "code_execution_contract": state.get("code_execution_contract"),
        "source_partitions": state.get("source_partitions"),
        "provider_failures": {
            "active": sum(
                1 for item in state.get("provider_failures", {}).values()
                if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
            ),
            "reissued": sum(
                1 for item in state.get("provider_failures", {}).values()
                if isinstance(item, dict) and item.get("ledger_status") == "REISSUED"
            ),
        },
        "response_failures": {
            "active": sum(
                1 for item in state.get("response_failures", {}).values()
                if isinstance(item, dict) and item.get("ledger_status") == "ACTIVE"
            ),
            "reissued": sum(
                1 for item in state.get("response_failures", {}).values()
                if isinstance(item, dict) and item.get("ledger_status") == "REISSUED"
            ),
        },
        "stage_roles": [
            {"role": item["role"], "unit_id": item.get("unit_id"), "status": item["status"],
             "execution_status": item.get("execution_status"), "quality_status": item.get("quality_status"),
             "agent_decision": item.get("agent_decision"), "debt_count": len(item.get("debt", []))}
            for item in state.get("stage_roles", [])
        ],
        "units": {
            key: {
                "status": value["status"],
                "execution_status": value.get("execution_status"),
                "quality_status": value.get("quality_status"),
                "agent_decision": value.get("agent_decision"),
                "next_role": value["next_role"],
                "rework_count": value["rework_count"],
                "artifact_sha256": value["artifact_sha256"],
                "open_findings": len([item for item in value.get("findings", []) if item.get("status") in {"OPEN", "PARTIAL"}]),
                "debt_count": len(value.get("debt", [])),
            }
            for key, value in state["units"].items()
        },
        "open_debt_count": len(state.get("stage_debt", []))
        + sum(len(value.get("debt", [])) for value in state["units"].values()),
        "assembled": state.get("assembled"),
        "approval": state.get("approval"),
        "handoff": state.get("handoff"),
        "readable_publication": state.get("readable_publication"),
        "next_action": next_action(state),
        "controller_model_calls": 0,
    }


def command_init(args: argparse.Namespace, prepare: bool = False) -> dict[str, Any]:
    state = create_session(
        SKILL_ROOT,
        Path(args.session),
        args.stage,
        parse_units(args.units),
        args.role_flow,
        args.max_reworks,
        parse_inputs(args.input),
        args.external_id,
        args.mode,
        args.execution_mode,
        parse_objects(args.object),
        args.upstream_handoff,
        args.quality_debt_mode,
        args.completion_policy,
        scope_map_path=args.scope_map,
        source_partition_manifest_path=args.source_partition_manifest,
        knowledge_review_flow=args.knowledge_review_flow,
        max_concurrency=args.max_concurrency,
        knowledge_max_reworks=args.knowledge_max_reworks,
        code_execution_contract_path=args.code_execution_contract,
    )
    if prepare:
        result = (
            prepare_code_batch(SKILL_ROOT, Path(args.session).resolve(), state)
            if is_code_stage(state.get("stage", ""))
            else prepare_batch(SKILL_ROOT, Path(args.session).resolve(), state)
        )
        save_state(Path(args.session), state)
        return result
    return state_summary(state)


def command_prepare(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = prepare_request(SKILL_ROOT, session, state, args.unit)
    save_state(session, state)
    return result


def command_prepare_batch(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = prepare_batch(SKILL_ROOT, session, state, args.limit)
    save_state(session, state)
    return result


def command_prepare_code(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = prepare_code_task(SKILL_ROOT, session, state, args.unit)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_prepare_code_batch(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = prepare_code_batch(SKILL_ROOT, session, state, args.limit)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_accept_code(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = accept_code_result(SKILL_ROOT, session, state, Path(args.result))
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_set_max_concurrency(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = set_max_concurrency(state, args.max_concurrency, args.reason)
    save_state(session, state)
    return result


def command_set_knowledge_max_reworks(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = set_knowledge_max_reworks(state, args.knowledge_max_reworks, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}




def command_accept(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    response_path = Path(args.response).resolve()
    try:
        result = accept_response(SKILL_ROOT, session, state, response_path)
    except RuntimeContractError as exc:
        response_identity = None
        if response_path.is_file():
            try:
                candidate_response = read_json(response_path)
                if isinstance(candidate_response, dict) and isinstance(candidate_response.get("request_id"), str):
                    response_identity = candidate_response["request_id"]
            except RuntimeContractError:
                pass
        active = bind_active_request(state, response_identity)
        if active is None and response_identity is None:
            active = bind_active_request(state)
        rejection = {
            "error": str(exc),
            "failure_class": "RUNTIME_RESPONSE_CONTRACT_REJECTED",
            "response_path": str(response_path),
            "response_sha256": sha256_file(response_path) if response_path.is_file() else None,
            "recoverable": str(exc).startswith(
                (
                    "PATCH_",
                    "ARTIFACT_POINTER_",
                    "FINDING_SCHEMA_",
                    "LOCAL_GATE_FINDING_",
                    "ORACLE_EXPECTATION_",
                    "RESPONSE_SCHEMA_",
                    "REVIEW_FINDING_IDENTITY_",
                    "REISSUE_",
                    "EXPERT_CANDIDATE_HUMAN_DECISION_REQUIRED",
                )
            ),
            "request_id": active["request"].get("request_id") if active else response_identity,
            "role_instance_id": active["request"].get("role_instance_id") if active else None,
            "role": active["request"].get("role") if active else None,
        }
        if rejection["recoverable"] is not True:
            rejection["blocked"] = True
            if active is not None:
                active["target"]["status"] = "BLOCKED"
                rejection["scope"] = active["scope"]
                rejection["unit_id"] = active["request"].get("unit_id")
            state["status"] = "BLOCKED"
        recorded_rejection = record_runtime_response_failure(state, rejection)
        record_event(state, "AGENT_RESPONSE_REJECTED", recorded_rejection)
        save_state(session, state)
        raise
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_reissue(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    correction = Path(args.correction).resolve() if getattr(args, "correction", None) else None
    result = reissue_agent_request(
        state,
        args.request_id,
        args.reason,
        session_dir=session,
        correction_path=correction,
        after_skill_fix=getattr(args, "after_skill_fix", False),
    )
    save_state(session, state)
    return {**result, "next_action": next_action(state)}






def command_rebind_inputs(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = rebind_recoverable_request_inputs(
        session, state, args.request_id, Path(args.mapping), args.reason,
    )
    save_state(session, state)
    return result


def command_fail_request(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    failure = record_provider_request_failure(
        state,
        args.request_id,
        args.error,
        args.evidence,
        args.provider_error_code,
        args.recoverable,
    )
    save_state(session, state)
    return {"status": "BLOCKED", "failure": failure, "next_action": next_action(state)}




















def command_set_quality_debt_mode(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = set_quality_debt_mode(state, args.mode, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}




def command_accept_debt(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = accept_debt(state, args.unit, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_accept_blocked_debt(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = accept_blocked_as_debt(
        session, state, args.unit, args.reason, args.owner, args.closure_condition,
        args.must_close_before,
    )
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_migrate_state(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = migrate_legacy_state(session, state, args.completion_policy, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_set_max_reworks(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = set_max_reworks(state, args.max_reworks, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}


def command_approve_inventory(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    try:
        approval = approve_inventory(state, args.approver, args.comment)
    except RuntimeContractError as exc:
        failure = {
            "error": str(exc),
            "failure_class": "INVENTORY_APPROVAL_CONTRACT_HARD_BLOCK",
            "blocked": True,
            "recoverable": str(exc).startswith("MASTER_STAGE_ANCHOR_"),
            "recovery_command": "replay-inventory-after-contract-fix",
            "controller_model_calls": 0,
        }
        state["status"] = "BLOCKED"
        state["last_error"] = failure
        record_event(state, "INVENTORY_APPROVAL_BLOCKED", failure)
        save_state(session, state)
        raise
    save_state(session, state)
    return {"status": "PASS", "inventory_approval": approval, "next_action": next_action(state)}


def command_metrics(args: argparse.Namespace) -> dict[str, Any]:
    state = load_state(Path(args.session).resolve())
    accepted = [event for event in state["events"] if event["type"] in {"STAGE_ROLE_ACCEPTED", "AGENT_RESPONSE_ACCEPTED"}]
    metrics = resolved_accepted_metrics(state)
    exact = bool(metrics) and all(
        isinstance(item, dict)
        and item.get("provider_request_id")
        and item.get("provider_calls") == 1
        and isinstance(item.get("input_tokens"), int)
        and isinstance(item.get("output_tokens"), int)
        for item in metrics
    )
    return {
        "status": "PASS",
        "accepted_role_instances": len(accepted),
        "provider_calls": sum(item["provider_calls"] for item in metrics) if exact else None,
        "input_tokens": sum(item["input_tokens"] for item in metrics) if exact else None,
        "output_tokens": sum(item["output_tokens"] for item in metrics) if exact else None,
        "duration_ms": sum(item.get("duration_ms", 0) for item in metrics) if exact else None,
        "telemetry_exact": exact,
        "controller_model_calls": 0,
    }


def command_correct_telemetry(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = record_accepted_telemetry_correction(
        session,
        state,
        args.request_id,
        Path(args.invocation),
        Path(args.host_events),
        Path(args.duration_evidence),
        args.reason,
    )
    save_state(session, state)
    return {**result, "controller_model_calls": 0}


def command_assemble(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    try:
        result = assemble_stage(SKILL_ROOT, session, state)
    except RuntimeContractError as exc:
        error = str(exc)
        if error == "DELIVERY_TRACE_FAILED":
            trace_path = session / "delivery" / "delivery-trace.json"
            failure = {
                "error": str(exc),
                "failure_class": "ASSEMBLY_DELIVERY_TRACE_HARD_BLOCK",
                "blocked": True,
                "recoverable": True,
                "trace_path": str(trace_path.resolve()),
                "trace_sha256": sha256_file(trace_path) if trace_path.is_file() else None,
                "recovery_command": "apply-trace-correction",
                "controller_model_calls": 0,
            }
            state["status"] = "BLOCKED"
            state["last_error"] = failure
            record_event(state, "ASSEMBLY_DELIVERY_TRACE_BLOCKED", failure)
            save_state(session, state)
        elif error.startswith("KNOWLEDGE_REGISTRY_"):
            unit_id = error.rsplit(":", 1)[-1] if ":" in error else None
            if unit_id in state.get("units", {}):
                state["units"][unit_id]["status"] = "BLOCKED"
                state["units"][unit_id]["next_role"] = None
            failure = {
                "error": error,
                "failure_class": "ASSEMBLY_KNOWLEDGE_REGISTRY_HARD_BLOCK",
                "blocked": True,
                "recoverable": error.startswith("KNOWLEDGE_REGISTRY_MISSING:"),
                "unit_id": unit_id if unit_id in state.get("units", {}) else None,
                "recovery_command": "apply-registrar-exact-correction",
                "controller_model_calls": 0,
            }
            state["status"] = "BLOCKED"
            state["last_error"] = failure
            record_event(state, "ASSEMBLY_KNOWLEDGE_REGISTRY_BLOCKED", failure)
            save_state(session, state)
        elif error.startswith("MASTER_STAGE_ANCHOR_"):
            baseline = state.get("source_object_baseline") or {}
            failure = {
                "error": error,
                "failure_class": "ASSEMBLY_MASTER_STAGE_ANCHOR_HARD_BLOCK",
                "blocked": True,
                "recoverable": error in {
                    "MASTER_STAGE_ANCHOR_SOURCE_HIERARCHY_MISSING",
                    "MASTER_STAGE_ANCHOR_SOURCE_HIERARCHY_AMBIGUOUS",
                },
                "source_baseline_path": baseline.get("path"),
                "source_baseline_sha256": baseline.get("sha256"),
                "recovery_command": "assemble-after-contract-fix",
                "controller_model_calls": 0,
            }
            state["status"] = "BLOCKED"
            state["last_error"] = failure
            record_event(state, "ASSEMBLY_MASTER_STAGE_ANCHOR_BLOCKED", failure)
            save_state(session, state)
        raise
    if (state.get("last_error") or {}).get("failure_class") == "ASSEMBLY_MASTER_STAGE_ANCHOR_HARD_BLOCK":
        record_event(state, "ASSEMBLY_MASTER_STAGE_ANCHOR_RECOVERED", {"previous_error": state["last_error"]["error"]})
        state["last_error"] = None
    save_state(session, state)
    return {**result, "next_action": next_action(state), "controller_model_calls": 0}








def command_rebind_knowledge_registry(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    result = rebind_knowledge_registry(session, state, args.unit, args.reason)
    save_state(session, state)
    return {**result, "next_action": next_action(state)}


def command_approve(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    try:
        approval = approve_stage(state, args.decision, args.approver, args.comment)
    except RuntimeContractError as exc:
        _persist_contract_block(session, state, exc, "STAGE_APPROVAL_CONTRACT_HARD_BLOCK",
                                "STAGE_APPROVAL_BLOCKED", "correct-approval-contract-and-retry")
        raise
    save_state(session, state)
    return {"status": state["status"], "approval": approval, "next_action": next_action(state)}


def command_handoff(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    try:
        handoff = create_handoff(SKILL_ROOT, session, state)
    except RuntimeContractError as exc:
        _persist_contract_block(session, state, exc, "HANDOFF_CONTRACT_HARD_BLOCK",
                                "HANDOFF_BLOCKED", "correct-approval-or-handoff-contract-and-retry")
        raise
    save_state(session, state)
    return {"status": handoff["status"], "handoff": handoff, "controller_model_calls": 0}


def command_publish(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    publication = publish_readable(session, state)
    save_state(session, state)
    return {"status": publication["status"], "publication": publication, "controller_model_calls": 0}


def command_drive(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    mode = args.agent_mode or ("external" if args.host_executable else "codex")
    if mode == "codex":
        if args.host_executable:
            raise RuntimeContractError("DRIVER_CODEX_MODE_FORBIDS_HOST_EXECUTABLE")
        return drive_codex_session(
            session, next_action,
            lambda: command_prepare_batch(argparse.Namespace(session=str(session), limit=None)),
            lambda: command_assemble(argparse.Namespace(session=str(session))),
            max_steps=args.max_steps,
            adopt_prepared=getattr(args, "adopt_prepared", False),
        )
    if mode == "codex-cli":
        if args.host_executable or getattr(args, "adopt_prepared", False):
            raise RuntimeContractError("DRIVER_CODEX_CLI_MODE_FORBIDS_EXTERNAL_HOST_OR_ADOPTION")
        host_executable = SKILL_ROOT / "scripts" / "codex_cli_host.py"
    else:
        host_executable = Path(args.host_executable) if args.host_executable else None
    if host_executable is None:
        raise RuntimeContractError("DRIVER_EXTERNAL_MODE_REQUIRES_HOST_EXECUTABLE")
    result = drive_session(
        session, host_executable, next_action,
        lambda: command_prepare_batch(argparse.Namespace(session=str(session), limit=None)),
        lambda response: command_accept(argparse.Namespace(session=str(session), response=str(response))),
        lambda: command_assemble(argparse.Namespace(session=str(session))),
        max_steps=args.max_steps,
    )
    if mode == "codex-cli" and result["status"] == "HOST_FAILED":
        failures = []
        for boundary in result.get("host_failures", [result["boundary"]]):
            existing = load_state(session).get("provider_failures", {}).get(boundary["request_id"])
            if isinstance(existing, dict) and existing.get("ledger_status") == "ACTIVE":
                if (existing.get("evidence_path") != boundary["journal_path"]
                        or existing.get("evidence_sha256") != sha256_file(Path(boundary["journal_path"]))):
                    raise RuntimeContractError(f"DRIVER_PROVIDER_FAILURE_EVIDENCE_DRIFT:{boundary['request_id']}")
                failures.append(existing)
                continue
            recorded = command_fail_request(argparse.Namespace(
                session=str(session), request_id=boundary["request_id"],
                error="Codex CLI Host failed; inspect the hash-bound driver journal and raw Host evidence.",
                evidence=boundary["journal_path"], provider_error_code="CODEX_CLI_HOST_FAILED",
                recoverable=False,
            ))
            failures.append(recorded["failure"])
        return {**result, "status": "BOUNDARY", "boundary": {
                    "status": "BLOCKED", "failures": failures,
                    "next_action": next_action(load_state(session)),
                },
                "controller_model_calls": 0}
    return result


def command_complete_agent(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    return complete_codex_agent(
        session, args.request_id, Path(args.response),
        lambda response: command_accept(argparse.Namespace(session=str(session), response=str(response))),
    )


def command_retry_agent_response(args: argparse.Namespace) -> dict[str, Any]:
    """Retry one immutable Response rejected solely by a repaired Runtime rule."""
    if not args.reason.strip():
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_REASON_REQUIRED")
    session = Path(args.session).resolve()
    state = load_state(session)
    failure = state.get("response_failures", {}).get(args.request_id)
    if not isinstance(failure, dict) or failure.get("ledger_status") != "ACTIVE":
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_ACTIVE_FAILURE_REQUIRED")
    if not failure.get("recoverable") or not str(failure.get("error", "")).startswith(
        ("PATCH_FINDING_PATH_MISMATCH:", "LOCAL_GATE_FINDING_POINTER_STALE")
    ):
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_SKILL_FIX_NOT_SUPPORTED")
    control = session / "control" / "stage-driver"
    journal_path = control / f"{args.request_id}.json"
    if not journal_path.is_file():
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_JOURNAL_MISSING")
    journal = read_json(journal_path)
    request_path = Path(str(journal.get("request_path", ""))).resolve()
    response_path = Path(str(journal.get("response_path", ""))).resolve()
    if (
        journal.get("status") != "RESPONSE_REJECTED"
        or journal.get("request_id") != args.request_id
        or not request_path.is_file()
        or not response_path.is_file()
        or sha256_file(request_path) != journal.get("request_sha256")
        or sha256_file(response_path) != journal.get("response_sha256")
        or failure.get("request_sha256") != journal.get("request_sha256")
        or failure.get("response_sha256") != journal.get("response_sha256")
    ):
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_EVIDENCE_DRIFT")
    attempt_path = session / "evidence" / "host-attempt-ledger" / f"{args.request_id}.json"
    if not attempt_path.is_file():
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_HOST_ATTEMPT_MISSING")
    attempt = read_json(attempt_path)
    if (
        attempt.get("status") != "UNWRAPPED"
        or attempt.get("request_sha256") != journal.get("request_sha256")
        or attempt.get("output_sha256") != journal.get("response_sha256")
    ):
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_HOST_ATTEMPT_INVALID")

    # Re-run the ordinary accept transaction without changing the immutable
    # Request, Response, envelope or Host attempt. If it still fails, the
    # existing failure journal remains authoritative.
    accepted = command_accept(argparse.Namespace(
        session=str(session), response=str(response_path),
    ))
    state = load_state(session)
    ledger = state.get("response_failures", {}).get(args.request_id)
    if not isinstance(ledger, dict):
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_LEDGER_LOST")
    ledger.update({
        "ledger_status": "RESOLVED_AFTER_SKILL_FIX",
        "resolved_reason": args.reason,
    })
    refresh_failure_projection(state)
    receipt = {
        "schema_version": 1,
        "policy": "IMMUTABLE_RESPONSE_RETRY_AFTER_SKILL_FIX_V1",
        "request_id": args.request_id,
        "request_path": str(request_path),
        "request_sha256": sha256_file(request_path),
        "response_path": str(response_path),
        "response_sha256": sha256_file(response_path),
        "host_attempt_path": str(attempt_path.resolve()),
        "host_attempt_sha256": sha256_file(attempt_path),
        "prior_error": failure["error"],
        "reason": args.reason,
        "deployed_skill_sha256": sha256_file(SKILL_ROOT / "SKILL.md"),
        "provider_model_calls": 0,
    }
    receipt_path = session / "evidence" / f"response-skill-fix-retry-{args.request_id}.json"
    if receipt_path.exists():
        raise RuntimeContractError("RETRY_AGENT_RESPONSE_RECEIPT_CONFLICT")
    atomic_write_json(receipt_path, receipt)
    journal["status"] = "ACCEPTED"
    journal["skill_fix_retry_receipt_path"] = str(receipt_path.resolve())
    journal["skill_fix_retry_receipt_sha256"] = sha256_file(receipt_path)
    atomic_write_json(journal_path, journal)
    record_event(state, "AGENT_RESPONSE_ACCEPTED_AFTER_SKILL_FIX", {
        "request_id": args.request_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
    })
    save_state(session, state)
    return {
        "status": "ACCEPTED",
        "request_id": args.request_id,
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": sha256_file(receipt_path),
        "next_action": next_action(state),
        "accepted": accepted,
        "controller_model_calls": 0,
        "provider_model_calls": 0,
    }


def command_deliver(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    # A wrong candidate hash is a rejected invocation, not a defect in the
    # already assembled stage.  Keep the approved candidate retryable.
    if state.get("status") == "READY_FOR_APPROVAL":
        if state.get("assembled", {}).get("output_sha256") != args.candidate_sha256:
            raise RuntimeContractError("DELIVERY_APPROVAL_CANDIDATE_HASH_MISMATCH")
        if not args.approver.strip():
            raise RuntimeContractError("APPROVER_REQUIRED")
        has_debt = bool(state.get("stage_debt")) or any(
            unit["status"] == "PASS_WITH_DEBT" or bool(unit.get("debt"))
            for unit in state["units"].values()
        )
        if args.decision == "PASS_WITH_DEBT" and not has_debt:
            raise RuntimeContractError("APPROVAL_DEBT_WITHOUT_OPEN_DEBT")
    elif state.get("status") in {"PASS", "PASS_WITH_DEBT"}:
        if state.get("approval", {}).get("candidate_sha256") != args.candidate_sha256:
            raise RuntimeContractError("DELIVERY_APPROVAL_CANDIDATE_HASH_MISMATCH")
    else:
        raise RuntimeContractError("DELIVERY_STAGE_NOT_APPROVED")
    try:
        if state.get("status") == "READY_FOR_APPROVAL":
            approve_stage(state, args.decision, args.approver, args.comment)
            save_state(session, state)
        if not state.get("handoff"):
            create_handoff(SKILL_ROOT, session, state)
            save_state(session, state)
        if args.publish and not state.get("readable_publication"):
            publish_readable(session, state)
            save_state(session, state)
    except RuntimeContractError as exc:
        _persist_contract_block(session, state, exc, "DELIVERY_CONTRACT_HARD_BLOCK",
                                "DELIVERY_BLOCKED", "correct-delivery-contract-and-retry")
        raise
    return {
        "status": state["status"], "approval": state["approval"],
        "handoff": state["handoff"], "publication": state.get("readable_publication"),
        "controller_model_calls": 0,
    }


def command_validate(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    errors = validate_schema_file(state, SKILL_ROOT / "schemas/execution/session-state.schema.json")
    for item in state.get("audit_inputs", state.get("inputs", [])):
        path = Path(item["path"])
        if not path.is_file() or sha256_file(path) != item["sha256"]:
            errors.append(f"INPUT_HASH_DRIFT:{item['name']}")
    for key, code in (("scope_map", "SCOPE_MAP"), ("source_partitions", "SOURCE_PARTITION_MANIFEST")):
        record = state.get(key)
        if record:
            path = Path(record.get("path", ""))
            if not path.is_file() or sha256_file(path) != record.get("sha256"):
                errors.append(f"{code}_HASH_DRIFT")
            elif sha256_value(read_json(path)) != record.get("value_sha256"):
                errors.append(f"{code}_VALUE_DRIFT")
    input_rebindings = state.get("input_rebindings", [])
    for binding in input_rebindings:
        receipt_path = Path(binding.get("receipt_path", ""))
        if not receipt_path.is_file() or sha256_file(receipt_path) != binding.get("receipt_sha256"):
            errors.append(f"INPUT_REBIND_RECEIPT_HASH_DRIFT:{binding.get('receipt_id')}")
            continue
        receipt = read_json(receipt_path)
        if receipt.get("receipt_id") != binding.get("receipt_id"):
            errors.append(f"INPUT_REBIND_RECEIPT_ID_MISMATCH:{binding.get('receipt_id')}")
        for path_key, hash_key, code in (
            ("mapping_path", "mapping_sha256", "INPUT_REBIND_MAPPING_HASH_DRIFT"),
            ("source_denominator_path", "source_denominator_sha256", "INPUT_REBIND_DENOMINATOR_HASH_DRIFT"),
            ("retired_request_path", "retired_request_sha256", "INPUT_REBIND_RETIRED_REQUEST_HASH_DRIFT"),
        ):
            target = Path(receipt.get(path_key, ""))
            if not target.is_file() or sha256_file(target) != receipt.get(hash_key):
                errors.append(f"{code}:{binding.get('receipt_id')}")
    if input_rebindings and input_rebindings[-1].get("bound_inputs_sha256") != sha256_value(state.get("inputs", [])):
        errors.append("INPUT_REBIND_ACTIVE_INPUT_SET_DRIFT")
    for binding in state.get("gate_replays", []):
        receipt_path = Path(binding.get("receipt_path", ""))
        if not receipt_path.is_file() or sha256_file(receipt_path) != binding.get("receipt_sha256"):
            errors.append(f"GATE_REPLAY_RECEIPT_HASH_DRIFT:{binding.get('receipt_id')}")
            continue
        receipt = read_json(receipt_path)
        if receipt.get("receipt_id") != binding.get("receipt_id"):
            errors.append(f"GATE_REPLAY_RECEIPT_ID_MISMATCH:{binding.get('receipt_id')}")
        if receipt.get("provider_model_calls") != 0:
            errors.append(f"GATE_REPLAY_MODEL_CALLS_INVALID:{binding.get('receipt_id')}")
        for path_key, hash_key, code in (
            ("request_path", "request_sha256", "GATE_REPLAY_REQUEST_HASH_DRIFT"),
            ("response_path", "response_sha256", "GATE_REPLAY_RESPONSE_HASH_DRIFT"),
            ("source_baseline_path", "source_baseline_sha256", "GATE_REPLAY_SOURCE_BASELINE_HASH_DRIFT"),
            ("prior_gate_path", "prior_gate_sha256", "GATE_REPLAY_PRIOR_GATE_HASH_DRIFT"),
            ("replayed_gate_path", "replayed_gate_sha256", "GATE_REPLAY_RESULT_GATE_HASH_DRIFT"),
        ):
            target = Path(receipt.get(path_key, ""))
            if not target.is_file() or sha256_file(target) != receipt.get(hash_key):
                errors.append(f"{code}:{binding.get('receipt_id')}")
    for binding in state.get("accepted_registrar_corrections", []):
        transaction_path = Path(binding.get("transaction_path", ""))
        transaction_id = binding.get("transaction_id")
        if not transaction_path.is_file() or sha256_file(transaction_path) != binding.get("transaction_sha256"):
            errors.append(f"REGISTRAR_CORRECTION_TRANSACTION_HASH_DRIFT:{transaction_id}")
            continue
        transaction = read_json(transaction_path)
        if transaction.get("transaction_id") != transaction_id:
            errors.append(f"REGISTRAR_CORRECTION_TRANSACTION_ID_MISMATCH:{transaction_id}")
        for path_key, hash_key, code in (
            ("request_path", "request_sha256", "REGISTRAR_CORRECTION_REQUEST_HASH_DRIFT"),
            ("original_response_path", "original_response_sha256", "REGISTRAR_CORRECTION_ORIGINAL_RESPONSE_HASH_DRIFT"),
            ("materialized_response_path", "materialized_response_sha256", "REGISTRAR_CORRECTION_DERIVED_RESPONSE_HASH_DRIFT"),
            ("correction_receipt_path", "correction_receipt_sha256", "REGISTRAR_CORRECTION_RECEIPT_HASH_DRIFT"),
            ("prior_gate_path", "prior_gate_sha256", "REGISTRAR_CORRECTION_PRIOR_GATE_HASH_DRIFT"),
            ("replayed_gate_path", "replayed_gate_sha256", "REGISTRAR_CORRECTION_REPLAY_GATE_HASH_DRIFT"),
            ("canonical_gate_path", "canonical_gate_sha256", "REGISTRAR_CORRECTION_CANONICAL_GATE_HASH_DRIFT"),
        ):
            target = Path(str(transaction.get(path_key, "")))
            if not target.is_file() or sha256_file(target) != transaction.get(hash_key):
                errors.append(f"{code}:{transaction_id}")
    try:
        resolved_accepted_metrics(state)
    except RuntimeContractError as exc:
        errors.append(str(exc))
    profile = load_profile(SKILL_ROOT, state["stage"])
    registry_required = bool(profile.get("knowledge_registry"))
    for unit in state["units"].values():
        if unit.get("artifact_path"):
            path = Path(unit["artifact_path"])
            if not path.is_file() or sha256_value(read_json(path)) != unit["artifact_sha256"]:
                errors.append(f"ARTIFACT_HASH_DRIFT:{unit['unit_id']}")
        if registry_required and unit.get("artifact_path") and not unit.get("knowledge_registry_path"):
            errors.append(f"KNOWLEDGE_REGISTRY_MISSING:{unit['unit_id']}")
        elif unit.get("knowledge_registry_path"):
            registry_path = Path(unit["knowledge_registry_path"])
            if not registry_path.is_file():
                errors.append(f"KNOWLEDGE_REGISTRY_MISSING:{unit['unit_id']}")
            else:
                registry = read_json(registry_path)
                try:
                    validate_registry_integrity(registry)
                except RuntimeContractError as exc:
                    errors.append(f"{exc}:{unit['unit_id']}")
                if registry.get("registry_sha256") != unit.get("knowledge_registry_sha256"):
                    errors.append(f"KNOWLEDGE_REGISTRY_HASH_DRIFT:{unit['unit_id']}")
                if registry.get("candidate_sha256") != unit.get("artifact_sha256"):
                    errors.append(f"KNOWLEDGE_REGISTRY_CANDIDATE_DRIFT:{unit['unit_id']}")
    registry_errors = [item for item in errors if item.startswith("KNOWLEDGE_REGISTRY_")]
    if registry_errors:
        affected_units = sorted({
            item.rsplit(":", 1)[-1]
            for item in registry_errors
            if ":" in item and item.rsplit(":", 1)[-1] in state.get("units", {})
        })
        for unit_id in affected_units:
            state["units"][unit_id]["status"] = "BLOCKED"
            state["units"][unit_id]["next_role"] = None
        failure = {
            "error": registry_errors[0],
            "errors": registry_errors,
            "failure_class": "VALIDATION_KNOWLEDGE_REGISTRY_HARD_BLOCK",
            "blocked": True,
            "recoverable": all(item.startswith("KNOWLEDGE_REGISTRY_MISSING:") for item in registry_errors),
            "unit_ids": affected_units,
            "recovery_command": "apply-registrar-exact-correction",
            "controller_model_calls": 0,
        }
        state["status"] = "BLOCKED"
        state["last_error"] = failure
        record_event(state, "VALIDATION_KNOWLEDGE_REGISTRY_BLOCKED", failure)
        save_state(session, state)
    return {
        "status": "FAIL" if errors else "PASS",
        "errors": errors,
        "summary": state_summary(state),
        "read_only": not bool(registry_errors),
    }


def command_update(args: argparse.Namespace) -> dict[str, Any]:
    session = Path(args.session).resolve()
    state = load_state(session)
    unit_ids = list(state["units"])
    if args.from_unit not in state["units"]:
        raise RuntimeContractError(f"UNKNOWN_UNIT:{args.from_unit}")
    start = unit_ids.index(args.from_unit)
    affected = unit_ids[start:]
    for unit_id in affected:
        unit = state["units"][unit_id]
        if unit.get("artifact_path"):
            artifact_path = Path(unit["artifact_path"])
            stale_path = session / "evidence" / "stale" / f"{unit_id}-{unit['artifact_sha256']}.json"
            stale_path.parent.mkdir(parents=True, exist_ok=True)
            if not stale_path.exists():
                shutil.copyfile(artifact_path, stale_path)
            unit["history"].append(
                {"role": "CONTROL", "decision": "INVALIDATED", "artifact_path": str(stale_path.resolve()), "artifact_sha256": unit["artifact_sha256"], "reason": args.reason}
            )
        unit.update(
            {
                "status": "PENDING",
                "next_role": "CODE_IMPLEMENTER" if state.get("execution_class") == "CODE" else "AUTHOR",
                "request_path": None,
                "artifact_path": None,
                "artifact_sha256": None,
                "gate_path": None,
                "knowledge_registry_path": None,
                "knowledge_registry_sha256": None,
                "code_execution_receipt": None,
                "source_manifest": None,
                "code_failure": None,
                "findings": [],
                "debt": [],
                "rework_count": 0,
            }
        )
    state["assembled"] = None
    state["approval"] = None
    state["handoff"] = None
    state["readable_publication"] = None
    state["status"] = "RUNNING"
    record_event(state, "CHANGE_PLAN_APPLIED", {"from_unit": args.from_unit, "affected_units": affected, "reason": args.reason})
    save_state(session, state)
    return {"status": "RUNNING", "affected_units": affected, "next_action": next_action(state)}


def add_init_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--units", required=True, help="Comma-separated semantic unit IDs")
    parser.add_argument("--role-flow", choices=["author-only", "author-reviewer", "author-reviewer-rework"])
    parser.add_argument("--knowledge-review-flow", choices=["expert-only", "expert-reviewer"])
    parser.add_argument("--max-reworks", type=int)
    parser.add_argument("--knowledge-max-reworks", type=int)
    parser.add_argument("--max-concurrency", type=int, default=3)
    parser.add_argument("--input", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--external-id", action="append", default=[])
    parser.add_argument("--upstream-handoff", action="append", default=[], type=Path)
    parser.add_argument(
        "--scope-map", type=Path,
        help="Required for non-L4 unit kinds; maps each target unit to formal upstream stage/unit identities.",
    )
    parser.add_argument(
        "--source-partition-manifest", type=Path,
        help="Master PRD only: disjoint L4 partitions with explicit source-input membership.",
    )
    parser.add_argument("--object", action="append", default=[], metavar="UNIT_ID=OBJECT_ID")
    parser.add_argument("--mode", choices=["guided", "yolo", "headless"], default="guided")
    parser.add_argument("--execution-mode", choices=["serial", "parallel-code"], default="serial")
    parser.add_argument(
        "--code-execution-contract",
        type=Path,
        help="Required for code/integration stages; binds the isolated Git workspace, path policy, and Runtime verification commands.",
    )
    parser.add_argument(
        "--quality-debt-mode",
        choices=["manual", "auto-accept-after-two-reworks"],
        default="manual",
    )
    parser.add_argument(
        "--completion-policy",
        choices=["strict", "pass-or-debt"],
        help="Terminal policy for debt-eligible content-quality findings; defaults to the stage profile.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ptc", description="Deterministic Product-to-Code v2 controller; it never calls an AI model.")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    add_init_arguments(init)
    run = sub.add_parser("run")
    add_init_arguments(run)
    drive = sub.add_parser("drive")
    drive.add_argument("--session", required=True)
    drive.add_argument("--agent-mode", choices=["codex", "codex-cli", "external"])
    drive.add_argument("--host-executable")
    drive.add_argument("--max-steps", type=int, default=1000)
    drive.add_argument("--adopt-prepared", action="store_true", help="Explicitly claim waiting Requests prepared before the Codex driver, only if no Host attempt exists")
    complete_agent = sub.add_parser("complete-agent")
    complete_agent.add_argument("--session", required=True)
    complete_agent.add_argument("--request-id", required=True)
    complete_agent.add_argument("--response", required=True)
    retry_agent_response = sub.add_parser("retry-agent-response")
    retry_agent_response.add_argument("--session", required=True)
    retry_agent_response.add_argument("--request-id", required=True)
    retry_agent_response.add_argument("--reason", required=True)
    deliver = sub.add_parser("deliver")
    deliver.add_argument("--session", required=True)
    deliver.add_argument("--candidate-sha256", required=True)
    deliver.add_argument("--decision", choices=["PASS", "PASS_WITH_DEBT"], required=True)
    deliver.add_argument("--approver", required=True)
    deliver.add_argument("--comment", default="")
    deliver.add_argument("--publish", action="store_true")
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--session", required=True)
    prepare.add_argument("--unit")
    prepare_batch_parser = sub.add_parser("prepare-batch")
    prepare_batch_parser.add_argument("--session", required=True)
    prepare_batch_parser.add_argument("--limit", type=int)
    prepare_code = sub.add_parser("prepare-code")
    prepare_code.add_argument("--session", required=True)
    prepare_code.add_argument("--unit", required=True)
    prepare_code_batch_parser = sub.add_parser("prepare-code-batch")
    prepare_code_batch_parser.add_argument("--session", required=True)
    prepare_code_batch_parser.add_argument("--limit", type=int)
    accept_code = sub.add_parser("accept-code")
    accept_code.add_argument("--session", required=True)
    accept_code.add_argument("--result", required=True)
    accept = sub.add_parser("accept")
    accept.add_argument("--session", required=True)
    accept.add_argument("--response", required=True)
    rebind_inputs = sub.add_parser("rebind-inputs")
    rebind_inputs.add_argument("--session", required=True)
    rebind_inputs.add_argument("--request-id", required=True)
    rebind_inputs.add_argument("--mapping", required=True)
    rebind_inputs.add_argument("--reason", required=True)
    reissue = sub.add_parser("reissue")
    reissue.add_argument("--session", required=True)
    reissue.add_argument("--request-id", required=True)
    reissue.add_argument("--reason", required=True)
    reissue.add_argument("--after-skill-fix", action="store_true", help="Audited recovery of an explicitly supported, hash-bound Skill contract failure")
    reissue.add_argument(
        "--correction",
        help="Session-local AUTHORIZED_EXACT_RESPONSE_CORRECTION JSON contract",
    )
    fail_request = sub.add_parser("fail-request")
    fail_request.add_argument("--session", required=True)
    fail_request.add_argument("--request-id", required=True)
    fail_request.add_argument("--error", required=True)
    fail_request.add_argument("--evidence", required=True)
    fail_request.add_argument("--provider-error-code", required=True)
    fail_request.add_argument("--recoverable", action="store_true")
    quality_debt = sub.add_parser("set-quality-debt-mode")
    quality_debt.add_argument("--session", required=True)
    quality_debt.add_argument(
        "--mode", choices=["manual", "auto-accept-after-two-reworks"], required=True,
    )
    quality_debt.add_argument("--reason", required=True)
    debt = sub.add_parser("accept-debt")
    debt.add_argument("--session", required=True)
    debt.add_argument("--unit", required=True)
    debt.add_argument("--reason", required=True)
    blocked_debt = sub.add_parser("accept-blocked-debt")
    blocked_debt.add_argument("--session", required=True)
    blocked_debt.add_argument("--unit", required=True)
    blocked_debt.add_argument("--reason", required=True)
    blocked_debt.add_argument("--owner", required=True)
    blocked_debt.add_argument("--closure-condition", required=True)
    blocked_debt.add_argument("--must-close-before", required=True)
    migrate = sub.add_parser("migrate-state")
    migrate.add_argument("--session", required=True)
    migrate.add_argument("--completion-policy", choices=["strict", "pass-or-debt"], required=True)
    migrate.add_argument("--reason", required=True)
    max_reworks = sub.add_parser("set-max-reworks")
    max_reworks.add_argument("--session", required=True)
    max_reworks.add_argument("--max-reworks", type=int, required=True)
    max_reworks.add_argument("--reason", required=True)
    concurrency = sub.add_parser("set-concurrency")
    concurrency.add_argument("--session", required=True)
    concurrency.add_argument("--max-concurrency", type=int, required=True)
    concurrency.add_argument("--reason", required=True)
    knowledge_reworks = sub.add_parser("set-knowledge-max-reworks")
    knowledge_reworks.add_argument("--session", required=True)
    knowledge_reworks.add_argument("--knowledge-max-reworks", type=int, required=True)
    knowledge_reworks.add_argument("--reason", required=True)
    inventory = sub.add_parser("approve-inventory")
    inventory.add_argument("--session", required=True)
    inventory.add_argument("--approver", required=True)
    inventory.add_argument("--comment", default="")
    assemble = sub.add_parser("assemble")
    assemble.add_argument("--session", required=True)
    rebind_registry = sub.add_parser("rebind-knowledge-registry")
    rebind_registry.add_argument("--session", required=True)
    rebind_registry.add_argument("--unit", required=True)
    rebind_registry.add_argument("--reason", required=True)
    approve = sub.add_parser("approve")
    approve.add_argument("--session", required=True)
    approve.add_argument("--decision", choices=["PASS", "PASS_WITH_DEBT", "REJECT"], required=True)
    approve.add_argument("--approver", required=True)
    approve.add_argument("--comment", default="")
    handoff = sub.add_parser("handoff")
    handoff.add_argument("--session", required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("--session", required=True)
    metrics = sub.add_parser("metrics")
    metrics.add_argument("--session", required=True)
    telemetry = sub.add_parser("correct-telemetry")
    telemetry.add_argument("--session", required=True)
    telemetry.add_argument("--request-id", required=True)
    telemetry.add_argument("--invocation", required=True)
    telemetry.add_argument("--host-events", required=True)
    telemetry.add_argument("--duration-evidence", required=True)
    telemetry.add_argument("--reason", required=True)
    status = sub.add_parser("status")
    status.add_argument("--session", required=True)
    resume = sub.add_parser("resume")
    resume.add_argument("--session", required=True)
    validate = sub.add_parser("validate")
    validate.add_argument("--session", required=True)
    update = sub.add_parser("update")
    update.add_argument("--session", required=True)
    update.add_argument("--from-unit", required=True)
    update.add_argument("--reason", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            result = command_init(args)
        elif args.command == "run":
            result = command_init(args, prepare=True)
        elif args.command == "drive":
            result = command_drive(args)
        elif args.command == "complete-agent":
            result = command_complete_agent(args)
        elif args.command == "retry-agent-response":
            result = command_retry_agent_response(args)
        elif args.command == "deliver":
            result = command_deliver(args)
        elif args.command == "prepare":
            result = command_prepare(args)
        elif args.command == "prepare-batch":
            result = command_prepare_batch(args)
        elif args.command == "prepare-code":
            result = command_prepare_code(args)
        elif args.command == "prepare-code-batch":
            result = command_prepare_code_batch(args)
        elif args.command == "accept-code":
            result = command_accept_code(args)
        elif args.command == "accept":
            result = command_accept(args)
        elif args.command == "rebind-inputs":
            result = command_rebind_inputs(args)
        elif args.command == "reissue":
            result = command_reissue(args)
        elif args.command == "fail-request":
            result = command_fail_request(args)
        elif args.command == "set-quality-debt-mode":
            result = command_set_quality_debt_mode(args)
        elif args.command == "accept-debt":
            result = command_accept_debt(args)
        elif args.command == "accept-blocked-debt":
            result = command_accept_blocked_debt(args)
        elif args.command == "migrate-state":
            result = command_migrate_state(args)
        elif args.command == "set-max-reworks":
            result = command_set_max_reworks(args)
        elif args.command == "set-concurrency":
            result = command_set_max_concurrency(args)
        elif args.command == "set-knowledge-max-reworks":
            result = command_set_knowledge_max_reworks(args)
        elif args.command == "approve-inventory":
            result = command_approve_inventory(args)
        elif args.command == "assemble":
            result = command_assemble(args)
        elif args.command == "rebind-knowledge-registry":
            result = command_rebind_knowledge_registry(args)
        elif args.command == "approve":
            result = command_approve(args)
        elif args.command == "handoff":
            result = command_handoff(args)
        elif args.command == "publish":
            result = command_publish(args)
        elif args.command == "metrics":
            result = command_metrics(args)
        elif args.command == "correct-telemetry":
            result = command_correct_telemetry(args)
        elif args.command in {"status", "resume"}:
            result = state_summary(load_state(Path(args.session)))
        elif args.command == "validate":
            result = command_validate(args)
        elif args.command == "update":
            result = command_update(args)
        else:
            raise RuntimeContractError(f"UNKNOWN_COMMAND:{args.command}")
        emit(result)
        return 0
    except (RuntimeContractError, OSError, KeyError, ValueError) as exc:
        emit({"status": "ERROR", "error": str(exc), "controller_model_calls": 0})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
