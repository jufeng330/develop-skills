from __future__ import annotations

import copy
from typing import Any

from runtime.semantic_unit_engine import RuntimeContractError, sha256_value


REQUEST_ARTIFACT_PREFIX = "/current_artifact"
FORBIDDEN_REQUEST_PREFIXES = ("/inputs", "/stage_artifacts")
def _escape_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _field_tokens(field: str) -> list[str]:
    if field == "$record":
        return []
    raw = field[1:] if field.startswith("/") else field
    if not raw:
        raise RuntimeContractError("FINDING_TARGET_FIELD_INVALID")
    return [part.replace("~1", "/").replace("~0", "~") for part in raw.split("/")]


def _record_matches_target(record: dict[str, Any], target_id: str) -> bool:
    for key, value in record.items():
        if not isinstance(value, str):
            continue
        if key == "id" or (key.endswith("_id") and key not in {"unit_id", "request_id", "role_instance_id"}):
            if value == target_id:
                return True
    return False


def _record_paths(value: Any, target_id: str, pointer: str = "") -> list[str]:
    matches: list[str] = []
    if isinstance(value, dict):
        if _record_matches_target(value, target_id):
            matches.append(pointer)
        for key, child in value.items():
            child_pointer = f"{pointer}/{_escape_pointer_token(str(key))}"
            matches.extend(_record_paths(child, target_id, child_pointer))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            matches.extend(_record_paths(child, target_id, f"{pointer}/{index}"))
    return matches


def _pointer_value(document: Any, pointer: str) -> tuple[bool, Any]:
    current = document
    for token in _tokens(pointer):
        if isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                return False, None
        elif isinstance(current, dict) and token in current:
            current = current[token]
        else:
            return False, None
    return True, current


def resolve_target_coordinate(artifact: dict[str, Any], coordinate: dict[str, str]) -> str:
    """Resolve a stable semantic coordinate to an Artifact-root RFC 6901 pointer."""
    target_id = coordinate.get("target_id", "")
    field = coordinate.get("field", "")
    if not target_id or not field:
        raise RuntimeContractError("FINDING_TARGET_COORDINATE_INVALID")
    record_paths = _record_paths(artifact, target_id)
    if not record_paths:
        raise RuntimeContractError(f"FINDING_TARGET_ID_NOT_FOUND:{target_id}")

    # The manifest is the canonical cross-stage address book.  Prefer it when
    # the same stable object is also projected into a richer stage model.
    manifest_prefix = "/semantic_manifest/elements/"
    manifest_paths = [item for item in record_paths if item.startswith(manifest_prefix)]
    ordered_paths = manifest_paths + [item for item in record_paths if item not in manifest_paths]
    suffix = "".join(f"/{_escape_pointer_token(token)}" for token in _field_tokens(field))

    existing: list[str] = []
    addable: list[str] = []
    for base in ordered_paths:
        pointer = f"{base}{suffix}"
        exists, _ = _pointer_value(artifact, pointer)
        if exists:
            existing.append(pointer)
            continue
        if suffix:
            parent_pointer = pointer.rsplit("/", 1)[0]
            parent_exists, parent = _pointer_value(artifact, parent_pointer)
            if parent_exists and isinstance(parent, (dict, list)):
                addable.append(pointer)
    candidates = existing or addable
    if not candidates:
        raise RuntimeContractError(f"FINDING_TARGET_FIELD_NOT_FOUND:{target_id}:{field}")
    return candidates[0]


def canonicalize_artifact_pointer(pointer: str) -> tuple[str, bool]:
    """Map the one supported Request wrapper coordinate to Artifact-root RFC 6901."""
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise RuntimeContractError(f"JSON_POINTER_INVALID:{pointer}")
    if pointer == REQUEST_ARTIFACT_PREFIX:
        raise RuntimeContractError("ROOT_PATCH_FORBIDDEN")
    if pointer.startswith(f"{REQUEST_ARTIFACT_PREFIX}/"):
        return pointer[len(REQUEST_ARTIFACT_PREFIX) :], True
    if any(pointer == prefix or pointer.startswith(f"{prefix}/") for prefix in FORBIDDEN_REQUEST_PREFIXES):
        raise RuntimeContractError(f"ARTIFACT_POINTER_NAMESPACE_INVALID:{pointer}")
    return pointer, False


def canonicalize_findings(
    findings: list[dict[str, Any]],
    artifact: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    normalized = copy.deepcopy(findings)
    changes: list[dict[str, str]] = []
    for finding in normalized:
        pointers: list[str] = []
        for pointer in finding.get("json_pointers", []):
            canonical, changed = canonicalize_artifact_pointer(pointer)
            if canonical not in pointers:
                pointers.append(canonical)
            if changed:
                changes.append(
                    {
                        "finding_id": finding.get("finding_id", ""),
                        "reported": pointer,
                        "canonical": canonical,
                    }
                )
        coordinates = finding.get("target_coordinates", [])
        if coordinates and artifact is None:
            raise RuntimeContractError("FINDING_TARGET_ARTIFACT_REQUIRED")
        for coordinate in coordinates:
            canonical = resolve_target_coordinate(artifact or {}, coordinate)
            if canonical not in pointers:
                pointers.append(canonical)
            changes.append(
                {
                    "finding_id": finding.get("finding_id", ""),
                    "reported": f"{coordinate.get('target_id', '')}:{coordinate.get('field', '')}",
                    "canonical": canonical,
                }
            )
        if not pointers:
            raise RuntimeContractError(
                f"FINDING_TARGET_REQUIRED:{finding.get('finding_id', '')}"
            )
        finding["json_pointers"] = pointers
    return normalized, changes


def canonicalize_patches(patches: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    normalized = copy.deepcopy(patches)
    changes: list[dict[str, str]] = []
    for patch in normalized:
        pointer = patch.get("path", "")
        canonical, changed = canonicalize_artifact_pointer(pointer)
        patch["path"] = canonical
        if changed:
            changes.append({"reported": pointer, "canonical": canonical})
    return normalized, changes


def _tokens(pointer: str) -> list[str]:
    if not pointer.startswith("/"):
        raise RuntimeContractError(f"JSON_POINTER_INVALID:{pointer}")
    return [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]


def _allowed(pointer: str, allowed_pointers: set[str]) -> bool:
    return any(pointer == item or pointer.startswith(f"{item}/") for item in allowed_pointers)


def _overlap(first: str, second: str) -> bool:
    return first == second or first.startswith(f"{second}/") or second.startswith(f"{first}/")


def _patches_overlap(first: dict[str, Any], second: dict[str, Any]) -> bool:
    first_path = first.get("path", "")
    second_path = second.get("path", "")
    if (
        first_path == second_path
        and first_path.endswith("/-")
        and first.get("operation") == "add"
        and second.get("operation") == "add"
    ):
        return False
    return _overlap(first_path, second_path)


def _parent(document: Any, pointer: str) -> tuple[Any, str]:
    tokens = _tokens(pointer)
    if not tokens or tokens == [""]:
        raise RuntimeContractError("ROOT_PATCH_FORBIDDEN")
    current = document
    for token in tokens[:-1]:
        if isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError) as exc:
                raise RuntimeContractError(f"PATCH_PATH_NOT_FOUND:{pointer}") from exc
        elif isinstance(current, dict) and token in current:
            current = current[token]
        else:
            raise RuntimeContractError(f"PATCH_PATH_NOT_FOUND:{pointer}")
    return current, tokens[-1]


def apply_patches(
    artifact: dict[str, Any],
    findings: list[dict[str, Any]],
    patches: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    open_findings = {
        item["finding_id"]: item
        for item in findings
        if item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    }
    if not patches:
        raise RuntimeContractError("REWORK_PATCH_REQUIRED")
    for index, first in enumerate(patches):
        for second in patches[index + 1 :]:
            if _patches_overlap(first, second):
                raise RuntimeContractError(
                    f"PATCH_PATHS_OVERLAP:{first.get('path', '')}:{second.get('path', '')}"
                )
    candidate = copy.deepcopy(artifact)
    operations: list[dict[str, Any]] = []
    deferred_descendant_coverage: list[tuple[str, str, set[str]]] = []
    for patch in patches:
        finding_ids = patch.get("finding_ids", [])
        if not finding_ids or any(item not in open_findings for item in finding_ids):
            raise RuntimeContractError("PATCH_FINDING_NOT_OPEN")
        pointer = patch.get("path", "")
        for finding_id in finding_ids:
            finding_pointers = set(open_findings[finding_id].get("json_pointers", []))
            if not _allowed(pointer, finding_pointers):
                descendant_pointers = {
                    item for item in finding_pointers
                    if item.startswith(f"{pointer}/")
                }
                parent_authorized = any(
                    other_id != finding_id
                    and _allowed(
                        pointer,
                        set(open_findings[other_id].get("json_pointers", [])),
                    )
                    for other_id in finding_ids
                )
                if not descendant_pointers or not parent_authorized:
                    raise RuntimeContractError(
                        f"PATCH_FINDING_PATH_MISMATCH:{finding_id}:{pointer}"
                    )
                deferred_descendant_coverage.append(
                    (finding_id, pointer, descendant_pointers)
                )
        parent, key = _parent(candidate, pointer)
        operation = patch.get("operation")
        if operation in {"add", "replace"} and "value" not in patch:
            raise RuntimeContractError(f"PATCH_VALUE_REQUIRED:{pointer}")
        if operation == "remove" and "value" in patch:
            raise RuntimeContractError(f"PATCH_REMOVE_VALUE_FORBIDDEN:{pointer}")
        before_exists = False
        before_value: Any = None
        if isinstance(parent, list):
            if key == "-":
                if operation != "add":
                    raise RuntimeContractError(f"PATCH_LIST_APPEND_REQUIRES_ADD:{pointer}")
                parent.append(copy.deepcopy(patch.get("value")))
            else:
                try:
                    index = int(key)
                except ValueError as exc:
                    raise RuntimeContractError(f"PATCH_LIST_INDEX_INVALID:{pointer}") from exc
                if operation == "add" and index == len(parent):
                    parent.append(copy.deepcopy(patch.get("value")))
                elif 0 <= index < len(parent):
                    before_exists = True
                    before_value = copy.deepcopy(parent[index])
                    if operation == "remove":
                        parent.pop(index)
                    elif operation == "replace":
                        parent[index] = copy.deepcopy(patch.get("value"))
                    elif operation == "add":
                        parent.insert(index, copy.deepcopy(patch.get("value")))
                    else:
                        raise RuntimeContractError(f"PATCH_OPERATION_INVALID:{operation}")
                else:
                    raise RuntimeContractError(f"PATCH_PATH_NOT_FOUND:{pointer}")
        elif isinstance(parent, dict):
            before_exists = key in parent
            before_value = copy.deepcopy(parent.get(key))
            if operation == "remove":
                if not before_exists:
                    raise RuntimeContractError(f"PATCH_PATH_NOT_FOUND:{pointer}")
                del parent[key]
            elif operation == "replace":
                if not before_exists:
                    raise RuntimeContractError(f"PATCH_PATH_NOT_FOUND:{pointer}")
                parent[key] = copy.deepcopy(patch.get("value"))
            elif operation == "add":
                parent[key] = copy.deepcopy(patch.get("value"))
            else:
                raise RuntimeContractError(f"PATCH_OPERATION_INVALID:{operation}")
        else:
            raise RuntimeContractError(f"PATCH_PARENT_INVALID:{pointer}")
        operations.append(
            {
                "operation": operation,
                "path": pointer,
                "finding_ids": finding_ids,
                "before_exists": before_exists,
                "before_sha256": sha256_value(before_value) if before_exists else None,
            }
        )
    for finding_id, patch_pointer, allowed_pointers in deferred_descendant_coverage:
        changed = False
        for allowed_pointer in allowed_pointers:
            before_exists, before = _pointer_value(artifact, allowed_pointer)
            after_exists, after = _pointer_value(candidate, allowed_pointer)
            if before_exists != after_exists or before != after:
                changed = True
                break
        if not changed:
            raise RuntimeContractError(
                f"PATCH_FINDING_DESCENDANT_NOT_CHANGED:{finding_id}:{patch_pointer}"
            )
    receipt = {
        "schema_version": 1,
        "status": "APPLIED",
        "before_sha256": sha256_value(artifact),
        "after_sha256": sha256_value(candidate),
        "operations": operations,
    }
    return candidate, receipt
