"""Deterministic, resumable semantic-stage driver.

Python never performs a semantic model interaction. An external executable or a
Codex Agent consumes each immutable Request and returns a formal Response.
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from runtime.semantic_unit_engine import (
    RuntimeContractError, atomic_write_json, load_state, read_json, sha256_file,
)


def _waiting(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item for item in [*state.get("stage_roles", []), *state.get("units", {}).values()]
        if item.get("status") == "WAITING_FOR_AGENT" and item.get("request_path")
    ]


def _host_argv(host: Path, request: Path, response: Path) -> list[str]:
    prefix = [sys.executable, str(host)] if host.suffix == ".py" else [str(host)]
    return [*prefix, "--request", str(request), "--response", str(response)]


def _codex_receipt(journal: dict[str, Any], journal_path: Path) -> dict[str, Any]:
    return {
        "request_id": journal["request_id"],
        "request_path": journal["request_path"],
        "request_sha256": journal["request_sha256"],
        "response_path": journal["response_path"],
        "role": journal["role"],
        "role_instance_id": journal["role_instance_id"],
        "unit_id": journal["unit_id"],
        "journal_path": str(journal_path),
    }


def drive_codex_session(
    session: Path,
    action_fn: Callable[[dict[str, Any]], dict[str, Any]],
    prepare_fn: Callable[[], dict[str, Any]],
    assemble_fn: Callable[[], dict[str, Any]],
    *,
    max_steps: int = 1000,
    adopt_prepared: bool = False,
) -> dict[str, Any]:
    """Prepare a frontier and return immutable Codex dispatch receipts.

    A receipt is a claim, not proof that a model call started. On resume it is
    reported as pending and never issued a second time automatically.
    """
    session = session.resolve()
    if max_steps < 1:
        raise RuntimeContractError("DRIVER_MAX_STEPS_MUST_BE_POSITIVE")
    control = session / "control" / "stage-driver"
    control.mkdir(parents=True, exist_ok=True)
    with (control / "drive.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeContractError("DRIVER_ALREADY_RUNNING") from exc
        batches = 0
        for _ in range(max_steps):
            state = load_state(session)
            if state.get("stage") in {"spring-cloud-code", "web-frontend-code", "fullstack-integration"}:
                raise RuntimeContractError("DRIVER_SEMANTIC_STAGES_ONLY_USE_CODE_HOST_FLOW")
            action = action_fn(state)
            if action["command"] in {"approve", "approve-inventory", "inspect", "none", "handoff"}:
                return {
                    "status": "BOUNDARY", "boundary": action,
                    "dispatched": 0, "accepted": 0, "batches": batches,
                    "controller_model_calls": 0,
                }
            if action["command"] == "assemble":
                assemble_fn()
                continue
            newly_prepared: set[str] = set()
            if action["command"] in {"prepare", "prepare-batch"}:
                prepared = prepare_fn()
                newly_prepared = {item["request_id"] for item in prepared.get("requests", [])}
                if newly_prepared:
                    batches += 1
                elif prepared.get("deterministic_settlements"):
                    continue
            pending = _waiting(load_state(session))
            if not pending:
                raise RuntimeContractError(f"DRIVER_NO_WAITING_REQUEST:{action['command']}")
            dispatched: list[dict[str, Any]] = []
            waiting: list[dict[str, Any]] = []
            externally_owned: list[dict[str, str]] = []
            for target in pending:
                request_path = Path(target["request_path"]).resolve()
                request = read_json(request_path)
                request_id = request["request_id"]
                journal_path = control / f"{request_id}.json"
                request_hash = sha256_file(request_path)
                if journal_path.is_file():
                    journal = read_json(journal_path)
                    if journal.get("request_path") != str(request_path) or journal.get("request_sha256") != request_hash:
                        raise RuntimeContractError(f"DRIVER_REQUEST_ID_COLLISION:{request_id}")
                    if journal.get("mode") != "codex":
                        raise RuntimeContractError(f"DRIVER_MODE_OR_STATUS_CONFLICT:{request_id}")
                    if journal.get("status") in {"RESPONSE_SUBMITTED", "RESPONSE_REJECTED"}:
                        return {
                            "status": "CALLBACK_RECOVERY_REQUIRED" if journal["status"] == "RESPONSE_SUBMITTED" else "RESPONSE_REJECTED",
                            "boundary": _codex_receipt(journal, journal_path),
                            "error": journal.get("error"),
                            "dispatched": 0, "accepted": 0, "batches": batches,
                            "controller_model_calls": 0,
                        }
                    if journal.get("status") != "CODEX_PENDING":
                        raise RuntimeContractError(f"DRIVER_MODE_OR_STATUS_CONFLICT:{request_id}")
                    waiting.append(_codex_receipt(journal, journal_path))
                    continue
                if request_id not in newly_prepared and not adopt_prepared:
                    externally_owned.append({"request_id": request_id, "request_path": str(request_path)})
                    continue
                if request_id not in newly_prepared and (
                    (session / "evidence" / "host-attempt-ledger" / f"{request_id}.json").exists()
                    or (control / f"{request_id}.response.json").exists()
                ):
                    externally_owned.append({"request_id": request_id, "request_path": str(request_path)})
                    continue
                journal = {
                    "schema_version": 1, "mode": "codex", "status": "CODEX_PENDING",
                    "protocol": "HOST_ATTESTED_V1",
                    "request_id": request_id, "request_path": str(request_path),
                    "request_sha256": request_hash,
                    "response_path": str(control / f"{request_id}.response.json"),
                    "role": request["role"], "role_instance_id": request["role_instance_id"],
                    "unit_id": request["unit_id"],
                }
                atomic_write_json(journal_path, journal)
                dispatched.append(_codex_receipt(journal, journal_path))
            if dispatched:
                return {
                    "status": "AGENT_DISPATCH_REQUIRED", "requests": dispatched,
                    "pending": waiting + externally_owned,
                    "dispatched": len(dispatched), "accepted": 0, "batches": batches,
                    "controller_model_calls": 0,
                }
            return {
                "status": "WAITING_FOR_AGENT", "pending": waiting + externally_owned,
                "dispatched": 0, "accepted": 0, "batches": batches,
                "controller_model_calls": 0,
            }
        return {
            "status": "STEP_LIMIT", "boundary": action_fn(load_state(session)),
            "dispatched": 0, "accepted": 0, "batches": batches,
            "controller_model_calls": 0,
        }


def complete_codex_agent(
    session: Path,
    request_id: str,
    response_path: Path,
    accept_fn: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    """Accept one claimed Codex Response through the ordinary Runtime gate."""
    session = session.resolve()
    control = session / "control" / "stage-driver"
    if not request_id.startswith("REQ-") or not request_id[4:].replace("-", "").isalnum():
        raise RuntimeContractError("CODEX_CALLBACK_REQUEST_ID_INVALID")
    with (control / "drive.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeContractError("DRIVER_ALREADY_RUNNING") from exc
        journal_path = control / f"{request_id}.json"
        if not journal_path.is_file():
            raise RuntimeContractError(f"CODEX_CALLBACK_NOT_CLAIMED:{request_id}")
        journal = read_json(journal_path)
        if journal.get("mode") != "codex" or journal.get("request_id") != request_id:
            raise RuntimeContractError(f"CODEX_CALLBACK_CLAIM_INVALID:{request_id}")
        request_path = Path(journal["request_path"])
        if not request_path.is_file() or sha256_file(request_path) != journal["request_sha256"]:
            raise RuntimeContractError(f"CODEX_CALLBACK_REQUEST_HASH_DRIFT:{request_id}")
        response_path = response_path.resolve()
        if response_path != Path(journal["response_path"]).resolve():
            raise RuntimeContractError(f"CODEX_CALLBACK_RESPONSE_PATH_MISMATCH:{request_id}")
        if not response_path.is_file():
            raise RuntimeContractError(f"CODEX_CALLBACK_RESPONSE_MISSING:{request_id}")
        response_hash = sha256_file(response_path)
        request = read_json(request_path)
        response = read_json(response_path)
        for key in ("request_id", "role_instance_id", "role"):
            if response.get(key) != request.get(key):
                raise RuntimeContractError(f"CODEX_CALLBACK_IDENTITY_MISMATCH:{key}")
        if journal.get("protocol") == "HOST_ATTESTED_V1":
            attempt_path = session / "evidence" / "host-attempt-ledger" / f"{request_id}.json"
            if not attempt_path.is_file():
                raise RuntimeContractError(f"CODEX_CALLBACK_HOST_ATTESTATION_MISSING:{request_id}")
            attempt = read_json(attempt_path)
            if (
                attempt.get("status") != "UNWRAPPED"
                or attempt.get("request_id") != request_id
                or attempt.get("request_sha256") != journal["request_sha256"]
                or attempt.get("output_path") != str(response_path)
                or attempt.get("output_sha256") != response_hash
            ):
                raise RuntimeContractError(f"CODEX_CALLBACK_HOST_ATTESTATION_INVALID:{request_id}")
            envelope_value = attempt.get("provider_envelope_path")
            if not isinstance(envelope_value, str) or not envelope_value.strip():
                raise RuntimeContractError(
                    f"CODEX_CALLBACK_HOST_ENVELOPE_MISSING:{request_id}"
                )
            envelope_path = Path(envelope_value).resolve()
            if not envelope_path.is_file():
                # A malformed/mutated ledger path is different from a changed
                # envelope.  Keep the evidence precise so recovery can retire
                # the request instead of attempting to repair an old attempt.
                raise RuntimeContractError(
                    f"CODEX_CALLBACK_HOST_ENVELOPE_MISSING:{request_id}"
                )
            expected_envelope_sha = attempt.get("provider_envelope_sha256")
            if not isinstance(expected_envelope_sha, str) or not expected_envelope_sha:
                raise RuntimeContractError(
                    f"CODEX_CALLBACK_HOST_ENVELOPE_ATTESTATION_INVALID:{request_id}"
                )
            if sha256_file(envelope_path) != expected_envelope_sha:
                raise RuntimeContractError(
                    f"CODEX_CALLBACK_HOST_ENVELOPE_DRIFT:{request_id}"
                )
        if journal["status"] == "ACCEPTED":
            if journal.get("response_sha256") != response_hash:
                raise RuntimeContractError(f"CODEX_CALLBACK_RESPONSE_HASH_DRIFT:{request_id}")
            return {"status": "ALREADY_ACCEPTED", "request_id": request_id, "controller_model_calls": 0}
        if journal["status"] == "RESPONSE_SUBMITTED":
            if journal.get("response_sha256") != response_hash:
                raise RuntimeContractError(f"CODEX_CALLBACK_RESPONSE_HASH_DRIFT:{request_id}")
            state = load_state(session)
            if any(
                event.get("type") in {"STAGE_ROLE_ACCEPTED", "AGENT_RESPONSE_ACCEPTED"}
                and event.get("payload", {}).get("request_id") == request_id
                for event in state.get("events", [])
            ):
                journal["status"] = "ACCEPTED"
                atomic_write_json(journal_path, journal)
                return {"status": "ALREADY_ACCEPTED", "request_id": request_id, "controller_model_calls": 0}
        elif journal["status"] != "CODEX_PENDING":
            raise RuntimeContractError(f"CODEX_CALLBACK_STATUS_INVALID:{request_id}:{journal['status']}")
        if not any(
            item.get("request_path") == str(request_path)
            for item in _waiting(load_state(session))
        ):
            raise RuntimeContractError(f"CODEX_CALLBACK_REQUEST_NOT_WAITING:{request_id}")
        journal["status"] = "RESPONSE_SUBMITTED"
        journal["response_sha256"] = response_hash
        atomic_write_json(journal_path, journal)
        try:
            accepted = accept_fn(response_path)
        except Exception as exc:
            journal["status"] = "RESPONSE_REJECTED"
            journal["error"] = str(exc)
            atomic_write_json(journal_path, journal)
            raise
        journal["status"] = "ACCEPTED"
        atomic_write_json(journal_path, journal)
        return {
            "status": "ACCEPTED", "request_id": request_id,
            "response_sha256": response_hash,
            "next_action": accepted.get("next_action"),
            "controller_model_calls": 0,
        }


def drive_session(
    session: Path,
    host_executable: Path,
    action_fn: Callable[[dict[str, Any]], dict[str, Any]],
    prepare_fn: Callable[[], dict[str, Any]],
    accept_fn: Callable[[Path], dict[str, Any]],
    assemble_fn: Callable[[], dict[str, Any]],
    *,
    max_steps: int = 1000,
) -> dict[str, Any]:
    session = session.resolve()
    host_executable = host_executable.resolve()
    if not host_executable.is_file():
        raise RuntimeContractError(f"DRIVER_HOST_NOT_FOUND:{host_executable}")
    if max_steps < 1:
        raise RuntimeContractError("DRIVER_MAX_STEPS_MUST_BE_POSITIVE")
    control = session / "control" / "stage-driver"
    control.mkdir(parents=True, exist_ok=True)
    lock_path = control / "drive.lock"
    accepted = dispatched = batches = 0
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeContractError("DRIVER_ALREADY_RUNNING") from exc
        for _ in range(max_steps):
            state = load_state(session)
            action = action_fn(state)
            if state.get("stage") in {"spring-cloud-code", "web-frontend-code", "fullstack-integration"}:
                raise RuntimeContractError("DRIVER_SEMANTIC_STAGES_ONLY_USE_CODE_HOST_FLOW")
            if action["command"] in {"approve", "approve-inventory", "inspect", "none"}:
                return {
                    "status": "BOUNDARY", "boundary": action,
                    "dispatched": dispatched, "accepted": accepted, "batches": batches,
                    "controller_model_calls": 0,
                }
            if action["command"] == "assemble":
                assemble_fn()
                continue
            if action["command"] == "handoff":
                # Approval and formal delivery are an explicit, hash-bound transaction.
                return {
                    "status": "BOUNDARY", "boundary": action,
                    "dispatched": dispatched, "accepted": accepted, "batches": batches,
                    "controller_model_calls": 0,
                }
            newly_prepared: set[str] = set()
            if action["command"] in {"prepare", "prepare-batch"}:
                prepared = prepare_fn()
                newly_prepared = {item["request_id"] for item in prepared.get("requests", [])}
                if prepared.get("requests"):
                    batches += 1
                elif prepared.get("deterministic_settlements"):
                    continue
            state = load_state(session)
            pending = _waiting(state)
            if not pending:
                raise RuntimeContractError(f"DRIVER_NO_WAITING_REQUEST:{action['command']}")
            to_dispatch: list[tuple[Path, Path, Path]] = []
            externally_owned: list[dict[str, str]] = []
            host_failures: list[dict[str, str]] = []
            host_waiting: dict[str, str] | None = None
            for target in pending:
                request_path = Path(target["request_path"]).resolve()
                request = read_json(request_path)
                request_id = request["request_id"]
                journal_path = control / f"{request_id}.json"
                response_path = control / f"{request_id}.response.json"
                request_hash = sha256_file(request_path)
                if journal_path.is_file():
                    journal = read_json(journal_path)
                    if journal.get("request_sha256") != request_hash or journal.get("request_path") != str(request_path):
                        raise RuntimeContractError(f"DRIVER_REQUEST_ID_COLLISION:{request_id}")
                else:
                    # A Request prepared outside this driver may already be in flight.
                    if response_path.is_file():
                        raise RuntimeContractError(f"DRIVER_UNCLAIMED_RESPONSE:{request_id}")
                    if request_id not in newly_prepared:
                        externally_owned.append({"request_id": request_id, "request_path": str(request_path)})
                        continue
                    journal = {
                        "schema_version": 1, "request_id": request_id,
                        "request_path": str(request_path), "request_sha256": request_hash,
                        "response_path": str(response_path), "status": "DISPATCHED",
                    }
                    # Persist before launch: a crash can strand work, never duplicate a model call.
                    atomic_write_json(journal_path, journal)
                    to_dispatch.append((request_path, response_path, journal_path))
            if to_dispatch:
                with ThreadPoolExecutor(max_workers=len(to_dispatch)) as pool:
                    futures = {
                        pool.submit(
                            subprocess.run, _host_argv(host_executable, request, response),
                            capture_output=True, text=True, check=False,
                        ): (request, response, journal_path)
                        for request, response, journal_path in to_dispatch
                    }
                    for future in as_completed(futures):
                        request, response, journal_path = futures[future]
                        result = future.result()
                        journal = read_json(journal_path)
                        if result.returncode or not response.is_file():
                            journal["status"] = "HOST_FAILED"
                            journal["host_exit_code"] = result.returncode
                            journal["host_stderr_tail"] = result.stderr[-2000:]
                        else:
                            journal["status"] = "RESPONSE_READY"
                            journal["response_sha256"] = sha256_file(response)
                        atomic_write_json(journal_path, journal)
                        dispatched += 1
            for target in pending:
                request = read_json(Path(target["request_path"]))
                journal_path = control / f"{request['request_id']}.json"
                if not journal_path.is_file():
                    continue
                journal = read_json(journal_path)
                response_path = Path(journal["response_path"])
                if journal["status"] == "HOST_FAILED":
                    host_failures.append({"request_id": request["request_id"], "journal_path": str(journal_path)})
                    continue
                if not response_path.is_file():
                    host_waiting = host_waiting or {"request_id": request["request_id"], "journal_path": str(journal_path)}
                    continue
                if journal.get("response_sha256") and journal["response_sha256"] != sha256_file(response_path):
                    raise RuntimeContractError(f"DRIVER_RESPONSE_HASH_DRIFT:{request['request_id']}")
                accept_fn(response_path)
                journal["status"] = "ACCEPTED"
                journal["response_sha256"] = sha256_file(response_path)
                atomic_write_json(journal_path, journal)
                accepted += 1
            if host_failures or host_waiting:
                return {
                    "status": "HOST_FAILED" if host_failures else "WAITING_FOR_EXTERNAL_HOST",
                    "boundary": host_failures[0] if host_failures else host_waiting,
                    "host_failures": host_failures,
                    "dispatched": dispatched, "accepted": accepted, "batches": batches,
                    "controller_model_calls": 0,
                }
            if externally_owned:
                return {
                    "status": "WAITING_FOR_EXTERNAL_HOST", "boundary": externally_owned[0],
                    "dispatched": dispatched, "accepted": accepted, "batches": batches,
                    "controller_model_calls": 0,
                }
        return {
            "status": "STEP_LIMIT", "boundary": action_fn(load_state(session)),
            "dispatched": dispatched, "accepted": accepted, "batches": batches,
            "controller_model_calls": 0,
        }
