from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from runtime.code_spec_card import compile_l4_code_spec_card, render_playwright_contract_spec
from runtime.gate_engine import run_artifact_gate, validate_schema, validate_schema_file
from runtime.semantic_unit_engine import (
    RuntimeContractError,
    atomic_write_json,
    available_agent_slots,
    get_unit,
    load_profile,
    read_json,
    record_event,
    refresh_stage_status,
    sha256_file,
    sha256_value,
    utc_now,
)


CODE_STAGES = {"spring-cloud-code", "web-frontend-code", "fullstack-integration"}
REQUIRED_COMMAND_KINDS = {
    "spring-cloud-code": {"BUILD", "TEST", "STATIC", "SECURITY", "MIGRATION"},
    "web-frontend-code": {"BUILD", "TEST", "STATIC", "SECURITY"},
    "fullstack-integration": {"INTEGRATION", "TEST"},
}
FRONTEND_TECHNOLOGY_PROFILE = "VUE3_TYPESCRIPT_VITE_VITEST_PLAYWRIGHT"
FRONTEND_REQUIRED_PACKAGES = {
    "dependencies": {"vue"},
    "devDependencies": {
        "typescript", "vite", "vitest", "@playwright/test", "@vitejs/plugin-vue", "vue-tsc",
    },
}
FRONTEND_REQUIRED_SCRIPTS = {
    "build": "vite build",
    "typecheck": "vue-tsc",
    "test:unit": "vitest run",
    "test:e2e": "playwright test",
    "security:check": "scripts/security-check.mjs",
}
FRONTEND_FORBIDDEN_COMPONENT_PACKAGES = {
    "antd", "@ant-design/vue", "element-plus", "vuetify", "primevue", "naive-ui",
}


def is_code_stage(stage: str) -> bool:
    return stage in CODE_STAGES


def _run(argv: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeContractError(f"CODE_EXECUTION_PROCESS_FAILED:{argv[0]}:{exc}") from exc


def _git(project_root: Path, *args: str) -> str:
    result = _run(["git", *args], project_root)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeContractError(f"CODE_WORKTREE_GIT_FAILED:{detail}")
    return result.stdout.decode("utf-8", errors="strict").rstrip("\r\n")


def _safe_relative_path(raw: str) -> str:
    path = PurePosixPath(raw.replace("\\", "/"))
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise RuntimeContractError(f"CODE_PATH_INVALID:{raw}")
    return path.as_posix()


def _matches_root(path: str, root: str) -> bool:
    normalized_root = _safe_relative_path(root).rstrip("/")
    return path == normalized_root or path.startswith(normalized_root + "/")


def _contract_record(skill_root: Path, path: Path, stage: str) -> dict[str, Any]:
    resolved = path.resolve()
    errors = validate_schema_file(
        read_json(resolved),
        skill_root / "schemas/execution/code-execution-contract.schema.json",
    )
    if errors:
        raise RuntimeContractError("CODE_EXECUTION_CONTRACT_SCHEMA_INVALID:" + "|".join(errors))
    contract = read_json(resolved)
    if contract["stage"] != stage:
        raise RuntimeContractError(f"CODE_EXECUTION_CONTRACT_STAGE_MISMATCH:{contract['stage']}:{stage}")
    project_root = Path(contract["project_root"]).resolve()
    if not project_root.is_dir():
        raise RuntimeContractError(f"CODE_PROJECT_ROOT_NOT_DIRECTORY:{project_root}")
    roots = [_safe_relative_path(item) for item in contract["allowed_write_roots"]]
    protected = [_safe_relative_path(item) for item in contract["protected_paths"]]
    if any(_matches_root(root, item) or _matches_root(item, root) for root in roots for item in protected):
        raise RuntimeContractError("CODE_ALLOWED_AND_PROTECTED_PATH_OVERLAP")
    command_ids = [item["command_id"] for item in contract["commands"]]
    if len(command_ids) != len(set(command_ids)):
        raise RuntimeContractError("CODE_COMMAND_ID_DUPLICATE")
    kinds = {item["kind"] for item in contract["commands"]}
    missing = sorted(REQUIRED_COMMAND_KINDS[stage] - kinds)
    if missing:
        raise RuntimeContractError("CODE_REQUIRED_COMMAND_KINDS_MISSING:" + ",".join(missing))
    technology_baseline = contract.get("technology_baseline")
    if stage == "web-frontend-code":
        if not isinstance(technology_baseline, dict):
            raise RuntimeContractError("CODE_FRONTEND_TECHNOLOGY_BASELINE_REQUIRED")
        package_root = _safe_relative_path(technology_baseline["package_root"])
        if package_root not in roots:
            raise RuntimeContractError("CODE_FRONTEND_PACKAGE_ROOT_MUST_EQUAL_ALLOWED_ROOT")
        required_argv = {
            ("npm", "ci"),
            ("npm", "run", "build"),
            ("npm", "run", "typecheck"),
            ("npm", "run", "test:unit"),
            ("npm", "run", "test:e2e"),
            ("npm", "run", "security:check"),
        }
        actual_argv = {tuple(item["argv"]) for item in contract["commands"]}
        missing_argv = sorted(" ".join(item) for item in required_argv - actual_argv)
        if missing_argv:
            raise RuntimeContractError(
                "CODE_FRONTEND_REQUIRED_COMMAND_MISSING:" + ",".join(missing_argv)
            )
    elif technology_baseline is not None:
        raise RuntimeContractError("CODE_FRONTEND_TECHNOLOGY_BASELINE_STAGE_MISMATCH")
    backend_baseline = contract.get("backend_technology_baseline")
    if backend_baseline is not None and stage != "spring-cloud-code":
        raise RuntimeContractError("CODE_BACKEND_TECHNOLOGY_BASELINE_STAGE_MISMATCH")
    for command in contract["commands"]:
        cwd = (project_root / command["cwd"]).resolve()
        try:
            cwd.relative_to(project_root)
        except ValueError as exc:
            raise RuntimeContractError(f"CODE_COMMAND_CWD_OUTSIDE_PROJECT:{command['command_id']}") from exc
        if not cwd.is_dir():
            raise RuntimeContractError(f"CODE_COMMAND_CWD_NOT_DIRECTORY:{command['command_id']}")
    record = {
        "path": str(resolved),
        "sha256": sha256_file(resolved),
        "value_sha256": sha256_value(contract),
        "project_root": str(project_root),
        "base_commit": contract["base_commit"],
        "executor_mode": contract["executor_mode"],
        "network_policy": contract["network_policy"],
    }
    if technology_baseline is not None:
        record["technology_profile"] = technology_baseline["profile"]
        record["technology_baseline_sha256"] = sha256_value(technology_baseline)
    if backend_baseline is not None:
        record["backend_technology_profile"] = backend_baseline["profile"]
        record["backend_technology_baseline_sha256"] = sha256_value(backend_baseline)
    return record


def bind_code_execution_contract(
    skill_root: Path, path: Path | None, stage: str, allow_untrusted_fixture: bool = False,
) -> dict[str, Any] | None:
    if not is_code_stage(stage):
        if path is not None:
            raise RuntimeContractError("CODE_EXECUTION_CONTRACT_CODE_STAGE_ONLY")
        return None
    if path is None:
        if allow_untrusted_fixture:
            return {"fixture_waiver": True}
        raise RuntimeContractError("CODE_EXECUTION_CONTRACT_REQUIRED")
    return _contract_record(skill_root, path, stage)


def _load_bound_contract(skill_root: Path, state: dict[str, Any]) -> dict[str, Any]:
    record = state.get("code_execution_contract")
    if not isinstance(record, dict) or record.get("fixture_waiver"):
        raise RuntimeContractError("TRUSTED_CODE_EXECUTOR_REQUIRED")
    path = Path(record.get("path", ""))
    if not path.is_file() or sha256_file(path) != record.get("sha256"):
        raise RuntimeContractError("CODE_EXECUTION_CONTRACT_HASH_DRIFT")
    current = _contract_record(skill_root, path, state["stage"])
    if current != record:
        raise RuntimeContractError("CODE_EXECUTION_CONTRACT_RECORD_DRIFT")
    return read_json(path)


def _verify_workspace_base(contract: dict[str, Any], require_clean: bool) -> Path:
    project_root = Path(contract["project_root"]).resolve()
    repository_root = Path(_git(project_root, "rev-parse", "--show-toplevel")).resolve()
    if repository_root != project_root:
        raise RuntimeContractError(f"CODE_PROJECT_ROOT_MUST_BE_GIT_ROOT:{repository_root}")
    head = _git(project_root, "rev-parse", "HEAD")
    if head != contract["base_commit"]:
        raise RuntimeContractError(f"CODE_BASE_COMMIT_MISMATCH:{head}:{contract['base_commit']}")
    if require_clean and _git(project_root, "status", "--porcelain", "--untracked-files=all"):
        raise RuntimeContractError("CODE_WORKTREE_NOT_CLEAN")
    return project_root


def _verify_existing_changes_are_allowed(project_root: Path, contract: dict[str, Any]) -> None:
    for path in _git_changes(project_root):
        if not any(_matches_root(path, root) for root in contract["allowed_write_roots"]):
            raise RuntimeContractError(f"CODE_PATH_OUTSIDE_ALLOWLIST:{path}")
        if any(_matches_root(path, root) for root in contract["protected_paths"]):
            raise RuntimeContractError(f"CODE_PROTECTED_PATH_CHANGED:{path}")


def _frontend_technology_baseline_errors(
    project_root: Path, contract: dict[str, Any]
) -> list[str]:
    """Validate real Vue/TypeScript tooling before any project-defined command runs."""
    if contract.get("stage") != "web-frontend-code":
        return []
    baseline = contract.get("technology_baseline", {})
    if baseline.get("profile") != FRONTEND_TECHNOLOGY_PROFILE:
        return ["TECHNOLOGY_PROFILE_MISMATCH"]
    package_root = (project_root / baseline.get("package_root", "")).resolve()
    try:
        package_root.relative_to(project_root)
    except ValueError:
        return ["TECHNOLOGY_PACKAGE_ROOT_ESCAPES_PROJECT"]
    errors: list[str] = []

    def load_object(path: Path, code: str) -> dict[str, Any]:
        if not path.is_file() or path.is_symlink():
            errors.append(code + "_MISSING")
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            errors.append(code + "_INVALID")
            return {}
        if not isinstance(value, dict):
            errors.append(code + "_INVALID")
            return {}
        return value

    package = load_object(package_root / "package.json", "PACKAGE_JSON")
    lock = load_object(package_root / "package-lock.json", "PACKAGE_LOCK")
    for section, required in FRONTEND_REQUIRED_PACKAGES.items():
        declared = package.get(section, {})
        if not isinstance(declared, dict):
            errors.append(f"PACKAGE_{section.upper()}_INVALID")
            declared = {}
        for name in sorted(required - set(declared)):
            errors.append(f"PACKAGE_REQUIRED_MISSING:{section}:{name}")
    declared_all = set(package.get("dependencies", {})) | set(package.get("devDependencies", {}))
    approved_libraries = {
        str(name).strip()
        for name in baseline.get("approved_component_libraries", [])
        if isinstance(name, str) and name.strip()
    }
    forbidden_libraries = FRONTEND_FORBIDDEN_COMPONENT_PACKAGES - approved_libraries
    for name in sorted(declared_all & forbidden_libraries):
        errors.append(f"UNAPPROVED_COMPONENT_LIBRARY:{name}")
    vue_spec = str(package.get("dependencies", {}).get("vue", ""))
    if not re.search(r"(?:^|[^0-9])3(?:\.|$)", vue_spec):
        errors.append("VUE_MAJOR_NOT_3")

    scripts = package.get("scripts", {})
    if not isinstance(scripts, dict):
        errors.append("PACKAGE_SCRIPTS_INVALID")
        scripts = {}
    for name, required_text in FRONTEND_REQUIRED_SCRIPTS.items():
        script = " ".join(str(scripts.get(name, "")).lower().split())
        if required_text.lower() not in script:
            errors.append(f"SCRIPT_REQUIRED_TOOL_MISSING:{name}:{required_text}")
        if "node --test" in script or "check-syntax" in script:
            errors.append(f"SCRIPT_SUBSTITUTE_FORBIDDEN:{name}")

    lock_packages = lock.get("packages", {})
    if not isinstance(lock_packages, dict):
        errors.append("PACKAGE_LOCK_PACKAGES_INVALID")
        lock_packages = {}
    for name in sorted(FRONTEND_REQUIRED_PACKAGES["dependencies"] | FRONTEND_REQUIRED_PACKAGES["devDependencies"]):
        if f"node_modules/{name}" not in lock_packages:
            errors.append(f"PACKAGE_LOCK_REQUIRED_MISSING:{name}")
    locked_vue = lock_packages.get("node_modules/vue", {})
    if not re.match(r"^3(?:\.|$)", str(locked_vue.get("version", ""))):
        errors.append("PACKAGE_LOCK_VUE_MAJOR_NOT_3")

    required_paths = (
        "tsconfig.json", "vite.config.ts", "playwright.config.ts", "src/main.ts",
        "scripts/security-check.mjs",
    )
    for relative in required_paths:
        target = package_root / relative
        if not target.is_file() or target.is_symlink():
            errors.append(f"TECHNOLOGY_FILE_MISSING:{relative}")
    vue_files = sorted(package_root.glob("src/**/*.vue"))
    unit_files = sorted(package_root.glob("tests/unit/**/*.spec.ts")) + sorted(
        package_root.glob("tests/unit/**/*.test.ts")
    )
    e2e_files = sorted(package_root.glob("tests/e2e/**/*.spec.ts")) + sorted(
        package_root.glob("tests/e2e/**/*.test.ts")
    )
    if not vue_files:
        errors.append("VUE_SOURCE_MISSING")
    elif not any('lang="ts"' in path.read_text(encoding="utf-8", errors="replace") for path in vue_files):
        errors.append("VUE_TYPESCRIPT_SOURCE_MISSING")
    if any(package_root.glob("src/**/*.js")) or any(package_root.glob("src/**/*.mjs")):
        errors.append("JAVASCRIPT_APPLICATION_SOURCE_FORBIDDEN")
    if not unit_files:
        errors.append("VITEST_TYPESCRIPT_TEST_MISSING")
    elif not any("vitest" in path.read_text(encoding="utf-8", errors="replace") for path in unit_files):
        errors.append("VITEST_IMPORT_MISSING")
    if not e2e_files:
        errors.append("PLAYWRIGHT_TYPESCRIPT_TEST_MISSING")
    elif not any(
        "@playwright/test" in (content := path.read_text(encoding="utf-8", errors="replace"))
        and re.search(r"\bpage\s*\.", content)
        for path in e2e_files
    ):
        errors.append("PLAYWRIGHT_BROWSER_ASSERTION_MISSING")
    vite_config = package_root / "vite.config.ts"
    if vite_config.is_file() and "@vitejs/plugin-vue" not in vite_config.read_text(
        encoding="utf-8", errors="replace"
    ):
        errors.append("VITE_VUE_PLUGIN_MISSING")
    main_ts = package_root / "src/main.ts"
    if main_ts.is_file():
        main_content = main_ts.read_text(encoding="utf-8", errors="replace")
        if "createApp" not in main_content or "vue" not in main_content:
            errors.append("VUE_BOOTSTRAP_MISSING")
    return sorted(set(errors))


def _backend_technology_baseline_errors(
    project_root: Path, contract: dict[str, Any]
) -> list[str]:
    """Validate Spring Cloud + Nacos + MyBatis-Plus + Flyway baseline when configured."""
    if contract.get("stage") != "spring-cloud-code":
        return []
    baseline = contract.get("backend_technology_baseline")
    if not isinstance(baseline, dict):
        return []
    service_root = (project_root / baseline.get("service_root", ".")).resolve()
    try:
        service_root.relative_to(project_root)
    except ValueError:
        return ["BACKEND_SERVICE_ROOT_ESCAPES_PROJECT"]
    errors: list[str] = []
    pom_candidates = [service_root / "pom.xml"]
    if (project_root / "pom.xml") not in pom_candidates:
        pom_candidates.append(project_root / "pom.xml")
    pom_texts = [
        p.read_text(encoding="utf-8", errors="replace")
        for p in pom_candidates if p.is_file() and not p.is_symlink()
    ]
    if not pom_texts:
        return ["BACKEND_POM_XML_MISSING"]
    combined_pom = "\n".join(pom_texts)
    combined_pom_lower = combined_pom.lower()
    if "17" not in combined_pom:
        errors.append("BACKEND_JAVA_17_MISSING")
    if "spring-boot" not in combined_pom_lower:
        errors.append("BACKEND_SPRING_BOOT_MISSING")
    if "spring-cloud" not in combined_pom_lower:
        errors.append("BACKEND_SPRING_CLOUD_MISSING")
    if "nacos" not in combined_pom_lower:
        errors.append("BACKEND_NACOS_DEPENDENCY_MISSING")
    if "spring-boot-starter-actuator" not in combined_pom_lower:
        errors.append("BACKEND_ACTUATOR_DEPENDENCY_MISSING")
    impl_mode = baseline.get("implementation_mode", "REAL_IMPLEMENTATION")
    if impl_mode == "REAL_IMPLEMENTATION":
        if "mybatis-plus" not in combined_pom_lower:
            errors.append("BACKEND_MYBATIS_PLUS_DEPENDENCY_MISSING")
        if "flyway" not in combined_pom_lower:
            errors.append("BACKEND_FLYWAY_DEPENDENCY_MISSING")
        sql_files = list(service_root.glob("src/main/resources/db/migration/**/*.sql"))
        if not sql_files:
            errors.append("BACKEND_FLYWAY_MIGRATION_SQL_MISSING")
    cfg_files = [
        p for pat in (
            "src/main/resources/application.yml",
            "src/main/resources/application.yaml",
            "src/main/resources/bootstrap.yml",
            "src/main/resources/bootstrap.yaml",
        )
        for p in [service_root / pat]
        if p.is_file() and not p.is_symlink()
    ]
    if not cfg_files:
        errors.append("BACKEND_APPLICATION_CONFIG_MISSING")
    else:
        cfg_text = "\n".join(p.read_text(encoding="utf-8", errors="replace").lower() for p in cfg_files)
        if "nacos" not in cfg_text:
            errors.append("BACKEND_NACOS_CONFIG_MISSING")
        if "health" not in cfg_text:
            errors.append("BACKEND_ACTUATOR_HEALTH_CONFIG_MISSING")
    return sorted(set(errors))


def _accepted_workspace_baseline(
    state: dict[str, Any], project_root: Path, contract: dict[str, Any]
) -> list[dict[str, Any]]:
    """Verify that a shared worktree contains exactly previously accepted code."""
    accepted = [
        unit for unit in state.get("units", {}).values()
        if unit.get("status") in {"PASS", "PASS_WITH_DEBT"}
    ]
    if not accepted:
        if _git_changes(project_root):
            raise RuntimeContractError("CODE_WORKTREE_NOT_CLEAN")
        return []
    expected: dict[str, dict[str, Any]] = {}
    baseline: list[dict[str, Any]] = []
    for unit in accepted:
        record = unit.get("source_manifest")
        if not isinstance(record, dict):
            raise RuntimeContractError(
                f"CODE_ACCEPTED_BASELINE_MANIFEST_MISSING:{unit.get('unit_id')}"
            )
        manifest_path = Path(record.get("path", ""))
        if not manifest_path.is_file() or sha256_file(manifest_path) != record.get("sha256"):
            raise RuntimeContractError(
                f"CODE_ACCEPTED_BASELINE_MANIFEST_DRIFT:{unit.get('unit_id')}"
            )
        manifest = read_json(manifest_path)
        if (
            manifest.get("unit_id") != unit.get("unit_id")
            or manifest.get("project_root") != str(project_root)
            or manifest.get("base_commit") != contract["base_commit"]
        ):
            raise RuntimeContractError(
                f"CODE_ACCEPTED_BASELINE_IDENTITY_MISMATCH:{unit.get('unit_id')}"
            )
        for item in manifest.get("changed_files", []):
            prior = expected.get(item["path"])
            if prior is not None and prior != item:
                raise RuntimeContractError(f"CODE_ACCEPTED_BASELINE_CONFLICT:{item['path']}")
            expected[item["path"]] = item
        baseline.append({
            "unit_id": unit["unit_id"],
            "source_manifest_sha256": record["sha256"],
            "changed_files": manifest.get("changed_files", []),
        })
    actual = _git_changes(project_root)
    if set(actual) != set(expected):
        raise RuntimeContractError(
            "CODE_ACCEPTED_BASELINE_FILE_SET_MISMATCH:"
            + json.dumps({"actual": sorted(actual), "expected": sorted(expected)}, sort_keys=True)
        )
    for path, item in expected.items():
        if actual[path] != item.get("operation"):
            raise RuntimeContractError(f"CODE_ACCEPTED_BASELINE_OPERATION_DRIFT:{path}")
        target = (project_root / path).resolve()
        if item.get("operation") == "DELETE":
            if target.exists():
                raise RuntimeContractError(f"CODE_ACCEPTED_BASELINE_DELETE_DRIFT:{path}")
        elif not target.is_file() or target.is_symlink() or sha256_file(target) != item.get("sha256"):
            raise RuntimeContractError(f"CODE_ACCEPTED_BASELINE_HASH_DRIFT:{path}")
    return baseline


def _upstream_projection(state: dict[str, Any], unit_id: str) -> list[dict[str, Any]]:
    scope_map = state.get("scope_map")
    handoffs = state.get("upstream_handoffs", [])
    if not isinstance(handoffs, list):
        raise RuntimeContractError("CODE_UPSTREAM_HANDOFFS_INVALID")
    if not scope_map:
        if handoffs:
            raise RuntimeContractError("CODE_SCOPE_MAP_REQUIRED")
        return []
    mappings = scope_map.get("mappings") if isinstance(scope_map, dict) else None
    if not isinstance(mappings, list):
        raise RuntimeContractError("CODE_SCOPE_MAP_MAPPINGS_INVALID")

    known_targets = set(state.get("units", {}))
    seen_targets: set[str] = set()
    selected_mapping: dict[str, Any] | None = None
    for mapping in mappings:
        if not isinstance(mapping, dict) or not isinstance(mapping.get("target_unit_id"), str):
            raise RuntimeContractError("CODE_SCOPE_MAP_MAPPING_INVALID")
        target = mapping["target_unit_id"]
        if target not in known_targets:
            raise RuntimeContractError(f"CODE_SCOPE_MAP_TARGET_UNKNOWN:{target}")
        if target in seen_targets:
            raise RuntimeContractError(f"CODE_SCOPE_MAP_TARGET_DUPLICATE:{target}")
        seen_targets.add(target)
        if target == unit_id:
            selected_mapping = mapping
    if selected_mapping is None:
        raise RuntimeContractError(f"CODE_SCOPE_MAP_TARGET_MISSING:{unit_id}")

    handoff_stages: list[str] = []
    for handoff in handoffs:
        stage = handoff.get("stage") if isinstance(handoff, dict) else None
        if not isinstance(stage, str) or not stage:
            raise RuntimeContractError("CODE_UPSTREAM_HANDOFF_STAGE_INVALID")
        if stage in handoff_stages:
            raise RuntimeContractError(f"CODE_UPSTREAM_HANDOFF_STAGE_DUPLICATE:{stage}")
        handoff_stages.append(stage)

    upstream = selected_mapping.get("upstream")
    if not isinstance(upstream, list) or not upstream:
        raise RuntimeContractError(f"CODE_SCOPE_MAP_UPSTREAM_REQUIRED:{unit_id}")
    selected_by_stage: dict[str, list[str]] = {}
    seen_identities: set[tuple[str, str]] = set()
    for item in upstream:
        if not isinstance(item, dict):
            raise RuntimeContractError(f"CODE_SCOPE_MAP_UPSTREAM_INVALID:{unit_id}")
        stage = item.get("stage")
        upstream_unit = item.get("unit_id")
        if not isinstance(stage, str) or not stage or not isinstance(upstream_unit, str) or not upstream_unit:
            raise RuntimeContractError(f"CODE_SCOPE_MAP_UPSTREAM_INVALID:{unit_id}")
        if stage not in handoff_stages:
            raise RuntimeContractError(f"CODE_SCOPE_MAP_UPSTREAM_STAGE_UNKNOWN:{unit_id}:{stage}")
        identity = (stage, upstream_unit)
        if identity in seen_identities:
            raise RuntimeContractError(
                f"CODE_SCOPE_MAP_UPSTREAM_DUPLICATE:{unit_id}:{stage}:{upstream_unit}"
            )
        seen_identities.add(identity)
        selected_by_stage.setdefault(stage, []).append(upstream_unit)

    result = []
    for handoff in handoffs:
        stage = handoff["stage"]
        selected_units = selected_by_stage.get(stage, [])
        if not selected_units:
            raise RuntimeContractError(f"CODE_SCOPE_MAP_STAGE_MISSING:{unit_id}:{stage}")
        result.append({
            "stage": stage,
            "path": handoff.get("path"),
            "sha256": handoff.get("sha256"),
            "selected_unit_ids": selected_units,
        })
    return result


def _upstream_context(state: dict[str, Any], unit_id: str) -> list[dict[str, Any]]:
    # Reuse the same hash-bound, scope-map filtered projection as semantic
    # AUTHOR requests.  Code agents receive the current unit only, never a
    # wholesale upstream handoff or original source corpus.
    from runtime.role_runner import _verified_upstream_unit_artifacts

    return _verified_upstream_unit_artifacts(state, unit_id, "AUTHOR")


def _result_schema(
    skill_root: Path, state: dict[str, Any], unit_id: str,
    upstream_context: list[dict[str, Any]],
) -> dict[str, Any]:
    from runtime.role_runner import _author_artifact_schema

    scoped_ids = {
        item.get("id")
        for context in upstream_context
        for item in context.get("artifact", {}).get("semantic_manifest", {}).get("elements", [])
        if isinstance(item.get("id"), str)
    }
    if not scoped_ids and state.get("semantic_handoff_waiver"):
        scoped_ids = set(state.get("external_ids", []))
    artifact_schema = _author_artifact_schema(
        skill_root, load_profile(skill_root, state["stage"]), unit_id, scoped_ids
    )
    # Runtime, not the implementation Agent, owns these assertions.
    for field in ("execution_evidence", "build_exit_code", "test_exit_code", "contract_diff"):
        artifact_schema.get("properties", {}).pop(field, None)
        if field in artifact_schema.get("required", []):
            artifact_schema["required"].remove(field)
    schema = read_json(skill_root / "schemas/execution/code-task-result.schema.json")
    schema["properties"]["artifact"] = artifact_schema
    return schema


def prepare_code_task(
    skill_root: Path, session_dir: Path, state: dict[str, Any], unit_id: str,
) -> dict[str, Any]:
    if not is_code_stage(state.get("stage", "")):
        raise RuntimeContractError("PREPARE_CODE_REQUIRES_CODE_STAGE")
    if available_agent_slots(state) < 1:
        raise RuntimeContractError("CONCURRENCY_WINDOW_FULL")
    if state.get("missing_inputs"):
        raise RuntimeContractError("REQUIRED_INPUTS_MISSING:" + ",".join(state["missing_inputs"]))
    if state.get("missing_semantic_handoffs"):
        raise RuntimeContractError(
            "REQUIRED_SEMANTIC_HANDOFFS_MISSING:" + ",".join(state["missing_semantic_handoffs"])
        )
    if state.get("missing_inherited_kinds"):
        raise RuntimeContractError("INHERITED_KINDS_MISSING:" + ",".join(state["missing_inherited_kinds"]))
    unit = get_unit(state, unit_id)
    if unit.get("status") not in {"PENDING", "REWORK_PENDING"}:
        raise RuntimeContractError(f"CODE_UNIT_NOT_PREPARABLE:{unit_id}:{unit.get('status')}")
    if any(
        item.get("status") == "WAITING_FOR_AGENT" and item.get("unit_id") != unit_id
        for item in state.get("units", {}).values()
    ):
        raise RuntimeContractError("CODE_WORKSPACE_ALREADY_CLAIMED")
    contract = _load_bound_contract(skill_root, state)
    project_root = _verify_workspace_base(contract, require_clean=False)
    if unit.get("status") == "REWORK_PENDING":
        _verify_existing_changes_are_allowed(project_root, contract)
        accepted_baseline = []
    else:
        accepted_baseline = _accepted_workspace_baseline(state, project_root, contract)
    attempt = int(unit.get("attempt", 0)) + 1
    request_id = f"CREQ-{uuid.uuid4().hex.upper()}"
    upstream_context = _upstream_context(state, unit_id)
    result_schema = _result_schema(skill_root, state, unit_id, upstream_context)
    from runtime.host_schema import build_host_response_contract

    host_result_schema, host_schema_projection = build_host_response_contract(result_schema)
    technology_baseline = contract.get("technology_baseline")
    spec_card = compile_l4_code_spec_card(skill_root, state["stage"], unit_id, upstream_context)
    spec_dir = session_dir / "requests" / "spec-cards" / unit_id
    spec_card_path = spec_dir / "code-spec-card.json"
    atomic_write_json(spec_card_path, spec_card)
    playwright_contract_path: Path | None = None
    if state["stage"] == "web-frontend-code":
        playwright_contract_path = spec_dir / "playwright-contract.spec.ts"
        playwright_contract_path.parent.mkdir(parents=True, exist_ok=True)
        playwright_contract_path.write_text(
            render_playwright_contract_spec(spec_card), encoding="utf-8"
        )
    request = {
        "schema_version": 1,
        "request_id": request_id,
        "stage": state["stage"],
        "unit_id": unit_id,
        "attempt": attempt,
        "execution_class": "CODE",
        "model_interaction_budget": 1,
        "contract_sha256": state["code_execution_contract"]["sha256"],
        "technology_baseline": technology_baseline,
        "technology_baseline_sha256": (
            sha256_value(technology_baseline) if technology_baseline is not None else None
        ),
        "backend_technology_baseline": contract.get("backend_technology_baseline"),
        "l4_code_spec_card": spec_card,
        "code_spec_card_path": str(spec_card_path.resolve()),
        "playwright_contract_path": (
            str(playwright_contract_path.resolve()) if playwright_contract_path is not None else None
        ),
        "tool_policy": {
            "filesystem": "ALLOWLISTED_WORKTREE",
            "shell": "FORBIDDEN",
            "network": contract["network_policy"],
            "automatic_retry": False,
        },
        "implementation_contract": {
            "objective": "Implement exactly this scoped unit in the bound project worktree.",
            "context_rule": "Use only upstream_context as product/design authority; repository files may be inspected only to implement that scope.",
            "technology_rule": "Implement the exact hash-bound technology_baseline when present; do not substitute frameworks, languages, build tools, test runners, browser tests, or component libraries.",
            "edit_rule": "Modify only allowed_write_roots and never modify protected_paths.",
            "verification_rule": "Do not claim build or test success; Runtime executes every frozen verification command after submission.",
            "result_rule": "Return one strict Host envelope conforming to host_result_schema; its response value must conform to result_schema after deterministic null removal and declare the complete Git changeset with SHA-256 values.",
            "retry_rule": "Do not retry or broaden scope automatically. A Runtime failure creates a separately authorized bounded repair attempt.",
        },
        "workspace": {
            "project_root": str(project_root),
            "base_commit": contract["base_commit"],
            "require_clean_worktree": not accepted_baseline and unit.get("status") == "PENDING",
            "allowed_write_roots": contract["allowed_write_roots"],
            "protected_paths": contract["protected_paths"],
        },
        "accepted_workspace_baseline": accepted_baseline,
        "verification_commands": contract["commands"],
        "upstream_handoffs": _upstream_projection(state, unit_id),
        "upstream_context": upstream_context,
        "scope_map": state.get("scope_map"),
        "required_kinds": load_profile(skill_root, state["stage"])["required_kinds"],
        "previous_failure": unit.get("code_failure"),
        "result_schema": result_schema,
        "host_result_schema": host_result_schema,
        "host_schema_projection": host_schema_projection,
    }
    request_path = session_dir / "requests" / f"{request_id}.json"
    atomic_write_json(request_path, request)
    request_sha = sha256_file(request_path)
    unit.update({
        "status": "WAITING_FOR_AGENT",
        "next_role": "CODE_IMPLEMENTER",
        "attempt": attempt,
        "request_path": str(request_path.resolve()),
        "code_request_sha256": request_sha,
    })
    record_event(state, "CODE_TASK_REQUEST_READY", {
        "request_id": request_id,
        "unit_id": unit_id,
        "request_path": str(request_path.resolve()),
        "request_sha256": request_sha,
        "base_commit": contract["base_commit"],
    })
    refresh_stage_status(state)
    return {
        "status": "WAITING_FOR_AGENT",
        "request_id": request_id,
        "unit_id": unit_id,
        "request_path": str(request_path.resolve()),
        "request_sha256": request_sha,
        "executor_mode": contract["executor_mode"],
    }


def prepare_code_batch(
    skill_root: Path, session_dir: Path, state: dict[str, Any], limit: int | None = None,
) -> dict[str, Any]:
    # A contract binds one Git worktree.  Parallelism is safe across backend and
    # frontend sessions, not between tasks sharing the same mutable worktree.
    capacity = min(1, available_agent_slots(state))
    if limit is not None:
        if limit < 1:
            raise RuntimeContractError("PREPARE_CODE_BATCH_LIMIT_INVALID")
        capacity = min(capacity, limit)
    ready = [
        unit_id for unit_id, unit in state["units"].items()
        if unit.get("status") in {"PENDING", "REWORK_PENDING"}
    ][:capacity]
    if not ready:
        raise RuntimeContractError("NO_CODE_TASK_READY")
    requests = [prepare_code_task(skill_root, session_dir, state, unit_id) for unit_id in ready]
    return {"status": "WAITING_FOR_AGENT", "requests": requests, "count": len(requests)}


def _git_changes(project_root: Path) -> dict[str, str]:
    raw = _git(project_root, "status", "--porcelain", "--untracked-files=all")
    result: dict[str, str] = {}
    for line in raw.splitlines():
        if len(line) < 4:
            raise RuntimeContractError("CODE_GIT_STATUS_UNPARSABLE")
        status = line[:2]
        raw_path = line[3:]
        if " -> " in raw_path:
            raise RuntimeContractError("CODE_RENAME_NOT_SUPPORTED")
        path = _safe_relative_path(raw_path)
        operation = "DELETE" if "D" in status else "ADD" if "?" in status or "A" in status else "MODIFY"
        result[path] = operation
    return result


def _validate_changed_files(
    project_root: Path, contract: dict[str, Any], result: dict[str, Any],
) -> list[dict[str, Any]]:
    actual = _git_changes(project_root)
    declared = {item["path"]: item for item in result["changed_files"]}
    if len(declared) != len(result["changed_files"]):
        raise RuntimeContractError("CODE_CHANGED_FILE_DUPLICATE")
    if set(actual) != set(declared):
        raise RuntimeContractError(
            "CODE_CHANGED_FILE_SET_MISMATCH:"
            + json.dumps({"actual": sorted(actual), "declared": sorted(declared)}, sort_keys=True)
        )
    if not actual and contract["stage"] != "fullstack-integration":
        raise RuntimeContractError("CODE_CHANGED_FILE_SET_EMPTY")
    verified: list[dict[str, Any]] = []
    for path, operation in sorted(actual.items()):
        if not any(_matches_root(path, root) for root in contract["allowed_write_roots"]):
            raise RuntimeContractError(f"CODE_PATH_OUTSIDE_ALLOWLIST:{path}")
        if any(_matches_root(path, root) for root in contract["protected_paths"]):
            raise RuntimeContractError(f"CODE_PROTECTED_PATH_CHANGED:{path}")
        item = declared[path]
        if item["operation"] != operation:
            raise RuntimeContractError(f"CODE_FILE_OPERATION_MISMATCH:{path}")
        target = (project_root / path).resolve()
        try:
            target.relative_to(project_root)
        except ValueError as exc:
            raise RuntimeContractError(f"CODE_PATH_ESCAPES_PROJECT:{path}") from exc
        if operation == "DELETE":
            if target.exists() or item.get("sha256") is not None:
                raise RuntimeContractError(f"CODE_DELETE_EVIDENCE_INVALID:{path}")
            digest = None
        else:
            if not target.is_file() or target.is_symlink():
                raise RuntimeContractError(f"CODE_CHANGED_FILE_NOT_REGULAR:{path}")
            digest = sha256_file(target)
            if digest != item.get("sha256"):
                raise RuntimeContractError(f"CODE_CHANGED_FILE_HASH_MISMATCH:{path}")
        verified.append({"path": path, "operation": operation, "sha256": digest})
    return verified


def _write_log(path: Path, content: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return sha256_file(path)


def _run_verification_commands(
    session_dir: Path, unit_id: str, project_root: Path, contract: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    receipts: list[dict[str, Any]] = []
    failed: list[str] = []
    evidence_dir = session_dir / "evidence" / "code-execution" / unit_id
    safe_environment_names = {
        "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "MAVEN_OPTS", "NODE_OPTIONS",
    }
    safe_environment_names.update(contract.get("environment_allowlist", []))
    environment = {
        name: os.environ[name] for name in safe_environment_names if name in os.environ
    }
    environment.update({"CI": "true", "PTC_NETWORK_POLICY": contract["network_policy"]})
    for command in contract["commands"]:
        cwd = (project_root / command["cwd"]).resolve()
        started_at = utc_now()
        timed_out = False
        try:
            completed = subprocess.run(
                command["argv"], cwd=cwd, env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False, timeout=command["timeout_seconds"], shell=False,
            )
            exit_code = completed.returncode
            stdout = completed.stdout
            stderr = completed.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            stdout = exc.stdout or b""
            stderr = exc.stderr or b""
        except OSError as exc:
            exit_code = 127
            stdout = b""
            stderr = str(exc).encode("utf-8", errors="replace")
        stdout_path = evidence_dir / f"{command['command_id']}.stdout.log"
        stderr_path = evidence_dir / f"{command['command_id']}.stderr.log"
        receipt = {
            "schema_version": 1,
            "command_id": command["command_id"],
            "kind": command["kind"],
            "argv": command["argv"],
            "cwd": str(cwd),
            "started_at": started_at,
            "finished_at": utc_now(),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "status": "PASS" if exit_code == 0 else "FAIL",
            "stdout_path": str(stdout_path.resolve()),
            "stdout_sha256": _write_log(stdout_path, stdout),
            "stderr_path": str(stderr_path.resolve()),
            "stderr_sha256": _write_log(stderr_path, stderr),
        }
        receipts.append(receipt)
        if exit_code != 0:
            failed.append(command["command_id"])
    return receipts, failed


def _mark_code_failure(
    state: dict[str, Any], unit: dict[str, Any], code: str, detail: Any,
) -> dict[str, Any]:
    failure = {"code": code, "detail": detail, "at": utc_now()}
    unit["code_failure"] = failure
    if int(unit.get("rework_count", 0)) < int(state.get("code_max_repairs", 0)):
        unit["rework_count"] = int(unit.get("rework_count", 0)) + 1
        unit["status"] = "REWORK_PENDING"
        unit["next_role"] = "CODE_REPAIR"
        status = "REWORK_REQUIRED"
    else:
        unit["status"] = "BLOCKED"
        unit["next_role"] = None
        status = "BLOCKED"
    record_event(state, "CODE_TASK_VERIFICATION_FAILED", {
        "unit_id": unit["unit_id"], "status": status, **failure,
    })
    refresh_stage_status(state)
    return {"status": status, "unit_id": unit["unit_id"], "failure": failure}


def _mark_code_hard_block(
    state: dict[str, Any], unit: dict[str, Any], code: str, detail: Any,
) -> dict[str, Any]:
    failure = {"code": code, "detail": detail, "at": utc_now()}
    unit.update({"status": "BLOCKED", "next_role": None, "code_failure": failure})
    record_event(state, "CODE_TASK_HARD_BLOCKED", {
        "unit_id": unit["unit_id"], **failure,
    })
    refresh_stage_status(state)
    return {"status": "BLOCKED", "unit_id": unit["unit_id"], "failure": failure}


def accept_code_result(
    skill_root: Path, session_dir: Path, state: dict[str, Any], result_path: Path,
) -> dict[str, Any]:
    if not is_code_stage(state.get("stage", "")):
        raise RuntimeContractError("ACCEPT_CODE_REQUIRES_CODE_STAGE")
    contract = _load_bound_contract(skill_root, state)
    result_path = result_path.resolve()
    result = read_json(result_path)
    errors = validate_schema_file(
        result, skill_root / "schemas/execution/code-task-result.schema.json"
    )
    if errors:
        raise RuntimeContractError("CODE_TASK_RESULT_SCHEMA_INVALID:" + "|".join(errors))
    upstream_context = _upstream_context(state, result["unit_id"])
    result_schema = _result_schema(skill_root, state, result["unit_id"], upstream_context)
    errors = validate_schema(result, result_schema, skill_root / "schemas/semantic")
    if errors:
        raise RuntimeContractError("CODE_TASK_RESULT_SCHEMA_INVALID:" + "|".join(errors))
    unit = get_unit(state, result["unit_id"])
    if unit.get("status") != "WAITING_FOR_AGENT":
        raise RuntimeContractError(f"CODE_UNIT_NOT_WAITING:{result['unit_id']}")
    request_path = Path(unit.get("request_path") or "")
    request = read_json(request_path)
    if result["request_id"] != request.get("request_id"):
        raise RuntimeContractError("CODE_TASK_REQUEST_ID_MISMATCH")
    if result["stage"] != state["stage"] or result["unit_id"] != unit["unit_id"]:
        raise RuntimeContractError("CODE_TASK_IDENTITY_MISMATCH")
    if sha256_file(request_path) != result["request_sha256"] or result["request_sha256"] != unit.get("code_request_sha256"):
        raise RuntimeContractError("CODE_TASK_REQUEST_HASH_MISMATCH")
    if result["contract_sha256"] != state["code_execution_contract"]["sha256"]:
        raise RuntimeContractError("CODE_TASK_CONTRACT_HASH_MISMATCH")
    project_root = Path(contract["project_root"]).resolve()
    if _git(project_root, "rev-parse", "HEAD") != contract["base_commit"]:
        raise RuntimeContractError("CODE_BASE_COMMIT_CHANGED_DURING_IMPLEMENTATION")
    try:
        changed_files = _validate_changed_files(project_root, contract, result)
    except RuntimeContractError as exc:
        return _mark_code_hard_block(state, unit, "CODE_CHANGESET_REJECTED", str(exc))
    technology_errors = _frontend_technology_baseline_errors(project_root, contract)
    technology_errors.extend(_backend_technology_baseline_errors(project_root, contract))
    if technology_errors:
        return _mark_code_failure(
            state, unit, "CODE_TECHNOLOGY_BASELINE_FAILED", technology_errors
        )
    commands, failed_commands = _run_verification_commands(
        session_dir, unit["unit_id"], project_root, contract
    )
    try:
        post_command_files = _validate_changed_files(project_root, contract, result)
    except RuntimeContractError as exc:
        return _mark_code_hard_block(
            state, unit, "CODE_VERIFICATION_COMMAND_MUTATED_SOURCE", str(exc)
        )
    if post_command_files != changed_files:
        return _mark_code_hard_block(
            state, unit, "CODE_VERIFICATION_COMMAND_MUTATED_SOURCE", {
                "before": changed_files, "after": post_command_files,
            }
        )
    source_manifest = {
        "schema_version": 1,
        "stage": state["stage"],
        "unit_id": unit["unit_id"],
        "project_root": str(project_root),
        "base_commit": contract["base_commit"],
        "changed_files": changed_files,
    }
    source_manifest["manifest_sha256"] = sha256_value(source_manifest)
    evidence_dir = session_dir / "evidence" / "code-execution" / unit["unit_id"]
    manifest_path = evidence_dir / "source-manifest.json"
    atomic_write_json(manifest_path, source_manifest)
    receipt = {
        "schema_version": 1,
        "status": "FAIL" if failed_commands else "PASS",
        "authority": "PTC_RUNTIME_COMMAND_EXECUTION",
        "stage": state["stage"],
        "unit_id": unit["unit_id"],
        "request_id": result["request_id"],
        "request_sha256": result["request_sha256"],
        "contract_sha256": result["contract_sha256"],
        "technology_baseline_sha256": state["code_execution_contract"].get(
            "technology_baseline_sha256"
        ),
        "project_root": str(project_root),
        "base_commit": contract["base_commit"],
        "source_manifest_path": str(manifest_path.resolve()),
        "source_manifest_sha256": sha256_file(manifest_path),
        "commands": commands,
        "failed_command_ids": failed_commands,
        "verified_at": utc_now(),
    }
    receipt_path = evidence_dir / "execution-receipt.json"
    atomic_write_json(receipt_path, receipt)
    receipt_sha = sha256_file(receipt_path)
    if failed_commands:
        unit["code_execution_receipt"] = {
            "path": str(receipt_path.resolve()), "sha256": receipt_sha,
        }
        return _mark_code_failure(state, unit, "CODE_COMMAND_FAILED", failed_commands)
    artifact = result["artifact"]
    artifact["execution_evidence"] = {
        "status": "VERIFIED",
        "authority": "PTC_RUNTIME_COMMAND_EXECUTION",
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": receipt_sha,
        "source_manifest_path": str(manifest_path.resolve()),
        "source_manifest_sha256": sha256_file(manifest_path),
        "code_spec_card_path": request.get("code_spec_card_path"),
        "playwright_contract_path": request.get("playwright_contract_path"),
        "project_root": str(project_root),
        "base_commit": contract["base_commit"],
    }
    if state["stage"] in {"spring-cloud-code", "web-frontend-code"}:
        artifact["build_exit_code"] = 0
    else:
        artifact["test_exit_code"] = 0
        artifact["contract_diff"] = []
    external_ids = set(state.get("external_ids", [])) | set(state.get("external_elements", {}))
    gate = run_artifact_gate(
        skill_root, session_dir, load_profile(skill_root, state["stage"]), unit["unit_id"],
        artifact, external_ids=external_ids,
        external_elements=state.get("external_elements", {}),
    )
    if gate["status"] != "PASS":
        return _mark_code_failure(state, unit, "CODE_ARTIFACT_GATE_FAILED", gate["errors"])
    artifact_path = session_dir / "artifacts" / f"{unit['unit_id']}.json"
    atomic_write_json(artifact_path, artifact)
    unit.update({
        "status": "PASS",
        "next_role": None,
        "artifact_path": str(artifact_path.resolve()),
        "artifact_sha256": sha256_value(artifact),
        "gate_path": gate["path"],
        "request_path": str(request_path.resolve()),
        "response_path": str(result_path),
        "code_failure": None,
        "code_execution_receipt": {"path": str(receipt_path.resolve()), "sha256": receipt_sha},
        "source_manifest": {"path": str(manifest_path.resolve()), "sha256": sha256_file(manifest_path)},
    })
    unit.setdefault("history", []).append({
        "role": "CODE_IMPLEMENTER",
        "decision": "ACCEPTED",
        "request_id": result["request_id"],
        "response_path": str(result_path),
        "response_sha256": sha256_file(result_path),
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": receipt_sha,
    })
    record_event(state, "CODE_TASK_ACCEPTED", {
        "unit_id": unit["unit_id"], "request_id": result["request_id"],
        "receipt_path": str(receipt_path.resolve()), "receipt_sha256": receipt_sha,
    })
    refresh_stage_status(state)
    return {
        "status": "PASS",
        "unit_id": unit["unit_id"],
        "artifact_path": str(artifact_path.resolve()),
        "execution_receipt_path": str(receipt_path.resolve()),
        "execution_receipt_sha256": receipt_sha,
    }


def verify_code_evidence_binding(
    skill_root: Path, state: dict[str, Any], unit: dict[str, Any]
) -> dict[str, Any]:
    """Revalidate accepted evidence against the live worktree before delivery."""
    contract = _load_bound_contract(skill_root, state)
    project_root = _verify_workspace_base(contract, require_clean=False)
    receipt_record = unit.get("code_execution_receipt")
    manifest_record = unit.get("source_manifest")
    if not isinstance(receipt_record, dict) or not isinstance(manifest_record, dict):
        raise RuntimeContractError(f"CODE_EXECUTION_EVIDENCE_MISSING:{unit['unit_id']}")
    for label, record in (("receipt", receipt_record), ("source_manifest", manifest_record)):
        target = Path(record.get("path", ""))
        if not target.is_file() or sha256_file(target) != record.get("sha256"):
            raise RuntimeContractError(
                f"CODE_EXECUTION_EVIDENCE_HASH_DRIFT:{unit['unit_id']}:{label}"
            )
    receipt = read_json(Path(receipt_record["path"]))
    manifest = read_json(Path(manifest_record["path"]))
    if receipt.get("status") != "PASS" or receipt.get("authority") != "PTC_RUNTIME_COMMAND_EXECUTION":
        raise RuntimeContractError(f"CODE_EXECUTION_RECEIPT_NOT_PASSING:{unit['unit_id']}")
    if receipt.get("source_manifest_sha256") != manifest_record["sha256"]:
        raise RuntimeContractError(f"CODE_SOURCE_MANIFEST_RECEIPT_MISMATCH:{unit['unit_id']}")
    for command in receipt.get("commands", []):
        if command.get("status") != "PASS" or command.get("exit_code") != 0:
            raise RuntimeContractError(f"CODE_COMMAND_RECEIPT_NOT_PASSING:{unit['unit_id']}")
        for stream in ("stdout", "stderr"):
            log_path = Path(command.get(f"{stream}_path", ""))
            if not log_path.is_file() or sha256_file(log_path) != command.get(f"{stream}_sha256"):
                raise RuntimeContractError(
                    f"CODE_COMMAND_LOG_HASH_DRIFT:{unit['unit_id']}:{command.get('command_id')}:{stream}"
                )
    if manifest.get("stage") != state["stage"] or manifest.get("unit_id") != unit["unit_id"]:
        raise RuntimeContractError(f"CODE_SOURCE_MANIFEST_IDENTITY_MISMATCH:{unit['unit_id']}")
    actual = _git_changes(project_root)
    expected = {item["path"]: item["operation"] for item in manifest.get("changed_files", [])}
    if any(actual.get(path) != operation for path, operation in expected.items()):
        raise RuntimeContractError(f"CODE_SOURCE_WORKTREE_DRIFT:{unit['unit_id']}")
    for item in manifest.get("changed_files", []):
        target = project_root / item["path"]
        if item["operation"] == "DELETE":
            if target.exists() or item.get("sha256") is not None:
                raise RuntimeContractError(f"CODE_SOURCE_DELETE_DRIFT:{item['path']}")
        elif not target.is_file() or target.is_symlink() or sha256_file(target) != item.get("sha256"):
            raise RuntimeContractError(f"CODE_SOURCE_FILE_HASH_DRIFT:{item['path']}")
    return {
        "unit_id": unit["unit_id"],
        "source_root": str(project_root),
        "source_manifest_path": manifest_record["path"],
        "source_manifest_sha256": manifest_record["sha256"],
        "execution_receipt_path": receipt_record["path"],
        "execution_receipt_sha256": receipt_record["sha256"],
    }


def verify_code_workspace_aggregate(
    skill_root: Path, state: dict[str, Any]
) -> dict[str, Any]:
    """Require the live worktree to equal the conflict-free union of accepted manifests."""
    contract = _load_bound_contract(skill_root, state)
    project_root = _verify_workspace_base(contract, require_clean=False)
    baseline = _accepted_workspace_baseline(state, project_root, contract)
    return {
        "project_root": str(project_root),
        "accepted_units": [item["unit_id"] for item in baseline],
        "changed_file_count": len(_git_changes(project_root)),
    }
