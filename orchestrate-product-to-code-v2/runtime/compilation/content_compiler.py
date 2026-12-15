from __future__ import annotations

from pathlib import Path
from typing import Any

from runtime.semantic_unit_engine import RuntimeContractError, read_json, sha256_file, sha256_value


ROLE_KEYS = {
    "AUTHOR": "author",
    "REVIEWER": "reviewer",
    "AUTHOR_REWORK": "rework",
    "REVIEWER_REGRESSION": "reviewer",
}


def _read_modules(skill_root: Path, paths: list[str], content_kind: str) -> tuple[str, list[dict[str, Any]]]:
    if not paths:
        raise RuntimeContractError(f"{content_kind.upper()}_MODULES_EMPTY")
    seen: set[Path] = set()
    bodies: list[str] = []
    receipt: list[dict[str, Any]] = []
    for order, relative in enumerate(paths, start=1):
        path = (skill_root / relative).resolve()
        if skill_root.resolve() not in path.parents or not path.is_file():
            raise RuntimeContractError(f"{content_kind.upper()}_MODULE_NOT_FOUND:{relative}")
        if path in seen:
            raise RuntimeContractError(f"{content_kind.upper()}_MODULE_DUPLICATE:{relative}")
        seen.add(path)
        body = path.read_text(encoding="utf-8")
        if not body.strip():
            raise RuntimeContractError(f"{content_kind.upper()}_MODULE_EMPTY:{relative}")
        bodies.append(f"<!-- {content_kind}-module:{relative} -->\n{body.rstrip()}")
        receipt.append(
            {
                "order": order,
                "path": relative,
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
        )
    compiled = "\n\n".join(bodies) + "\n"
    return compiled, receipt


def compile_prompt(skill_root: Path, profile: dict[str, Any], role: str) -> tuple[str, dict[str, Any]]:
    role_key = ROLE_KEYS.get(role)
    modules = profile.get("prompt_modules", {})
    if role_key:
        paths = list(modules.get(role_key, []))
    else:
        role_modules = profile.get("pre_role_modules", {}).get(role)
        if role_modules:
            paths = list(modules.get("pre_role_common", [])) + list(role_modules)
        else:
            prompt = profile.get("pre_role_prompts", {}).get(role)
            paths = list(modules.get("pre_role_common", [])) + ([prompt] if prompt else [])
    contract_relative = profile.get("semantic_requirement_contract_path")
    contract: dict[str, Any] | None = None
    active_requirements: list[dict[str, Any]] = []
    if contract_relative:
        contract_path = (skill_root / contract_relative).resolve()
        if skill_root.resolve() not in contract_path.parents or not contract_path.is_file():
            raise RuntimeContractError("SEMANTIC_REQUIREMENT_CONTRACT_MISSING")
        contract = read_json(contract_path)
        if contract.get("stage") != profile.get("stage"):
            raise RuntimeContractError("SEMANTIC_REQUIREMENT_CONTRACT_STAGE_MISMATCH")
        consumer_roles = contract.get("consumer_roles", [])
        if set(consumer_roles) != set(profile.get("semantic_core_roles", [])):
            raise RuntimeContractError(
                "SEMANTIC_REQUIREMENT_CONSUMER_ROLES_MISMATCH"
            )
        active_requirements = [
            requirement
            for requirement in contract.get("requirements", [])
            if role in requirement.get("prompt_roles", consumer_roles)
        ]
        for requirement in active_requirements:
            for module in requirement.get("prompt_modules", []):
                if module not in paths:
                    paths.append(module)
    elif role in profile.get("semantic_core_roles", []):
        # Backward-compatible fallback for profiles without an executable
        # semantic requirement contract.
        paths.extend(profile.get("semantic_core_modules", []))
    if role_key and profile.get("upstream_semantic_contract_module"):
        paths.append(profile["upstream_semantic_contract_module"])
    compiled, entries = _read_modules(skill_root, paths, "prompt")
    receipt = {
        "schema_version": 1,
        "stage": profile["stage"],
        "role": role,
        "modules": entries,
        "compiled_sha256": sha256_value(compiled),
    }
    if contract_relative and contract is not None:
        module_paths = {item["path"] for item in entries}
        active_ids: list[str] = []
        for requirement in active_requirements:
            missing_modules = sorted(
                set(requirement.get("prompt_modules", [])) - module_paths
            )
            if missing_modules:
                raise RuntimeContractError(
                    "SEMANTIC_REQUIREMENT_PROMPT_MODULE_MISSING:"
                    + str(requirement.get("requirement_id"))
                    + ":"
                    + ",".join(missing_modules)
                )
            active_ids.append(requirement["requirement_id"])
        receipt["semantic_requirement_contract"] = {
            "path": contract_relative,
            "sha256": sha256_file(contract_path),
            "consumer_role": role if role in contract.get("consumer_roles", []) else None,
            "active_requirement_ids": active_ids,
        }
    return compiled, receipt


def compile_template(
    skill_root: Path,
    profile: dict[str, Any],
    *,
    semantic_scope: str = "STAGE",
    role: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compile the template bundle for the semantic scope being authored.

    ``template_modules`` remains the complete stage template denominator used by
    audits and assembly.  A stage may additionally declare
    ``l4_template_modules`` so a unit-scoped model never receives product-wide
    planning templates that can only be completed after all L4 units exist.
    """
    finalizer_role = role in {"MASTER_PRD_FINALIZER", "STAGE_FINALIZER"}
    model_template_roles = profile.get("model_template_roles")
    if (
        role is not None
        and not finalizer_role
        and model_template_roles is not None
        and role not in model_template_roles
    ):
        compiled = ""
        return compiled, {
            "schema_version": 1,
            "stage": profile["stage"],
            "semantic_scope": semantic_scope,
            "role": role,
            "module_set": "none",
            "modules": [],
            "compiled_sha256": sha256_value(compiled),
        }

    if finalizer_role and profile.get("finalizer_template_modules"):
        module_key = "finalizer_template_modules"
    else:
        module_key = (
            "l4_template_modules"
            if semantic_scope == "CURRENT_L4_ONLY" and profile.get("l4_template_modules")
            else "template_modules"
        )
    compiled, entries = _read_modules(skill_root, list(profile.get(module_key, [])), "template")
    return compiled, {
        "schema_version": 1,
        "stage": profile["stage"],
        "semantic_scope": semantic_scope,
        "role": role,
        "module_set": module_key,
        "modules": entries,
        "compiled_sha256": sha256_value(compiled),
    }
