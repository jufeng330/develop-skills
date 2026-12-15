from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


FORBIDDEN_SYNTHETIC_TOKENS = (
    "syntheticMetadata",
    "evidenceGapCategories",
    "openH1Refs",
    "draftStatus",
    "CONDITIONAL_STUB",
    "UPSTREAM_STUB",
    "(本期受限)",
)

_SOURCE_EXTENSIONS = {
    ".java", ".kt", ".xml", ".yml", ".yaml", ".sql",
    ".vue", ".ts", ".tsx", ".js", ".jsx",
}
_FRONTEND_EXTENSIONS = {".vue", ".ts", ".tsx", ".js", ".jsx"}
_AXIOS_PATTERN = re.compile(
    r"""(?:import\s+[^;\n]*\bfrom\s+['"]axios['"]|import\s+['"]axios['"]|require\(\s*['"]axios['"]\s*\))"""
)
_VUE_TEMPLATE_PATTERN = re.compile(r"<template\b[^>]*>([\s\S]*?)</template>", re.IGNORECASE)
_VUE_INTERNAL_LEAK_PATTERN = re.compile(r"(?:\(L4-[A-Z0-9-]+|\bSYN-[A-Z0-9-]+)")
_GIS_CODE_SIGNALS = (
    "leaflet", "openlayers", "ol/", "mapbox", "amap", "mapcontainer",
    "gis-map", "leaflet-container", "ol-viewport", "<canvas", "<svg",
)
_MOCK_TIMEOUT_PATTERN = re.compile(
    r"setTimeout\s*\([\s\S]{0,200}?(?:ElMessage\.success|toast\.success|提交成功|保存成功)",
    re.IGNORECASE,
)
_DOMAIN_FORBIDDEN_IMPORTS = (
    "org.springframework.web.",
    "org.springframework.stereotype.Controller",
    "com.baomidou.mybatisplus.",
    "jakarta.persistence.",
    "javax.persistence.",
)
_CONTROLLER_UNTYPED_DTO_PATTERN = re.compile(
    r"\b(?:Map\s*<\s*String\s*,\s*Object\s*>|JSONObject\b)"
)
_TODO_STUB_PATTERN = re.compile(r"//\s*(?:TODO|FIXME)\b|throw\s+new\s+UnsupportedOperationException\b")


def find_synthetic_token_errors(artifact: dict[str, Any], error_code: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    document = str(artifact.get("document", ""))
    for token in FORBIDDEN_SYNTHETIC_TOKENS:
        if token in document:
            errors.append({"code": error_code, "token": token, "location": "document"})
    for item in artifact.get("semantic_manifest", {}).get("elements", []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        for token in FORBIDDEN_SYNTHETIC_TOKENS:
            if token in name:
                errors.append({"code": error_code, "token": token, "id": item.get("id")})
    return errors


def audit_changed_code_sources(
    artifact: dict[str, Any],
    *,
    forbid_axios: bool = False,
    check_vue_internal_leaks: bool = False,
) -> list[dict[str, Any]]:
    evidence = artifact.get("execution_evidence")
    if not isinstance(evidence, dict):
        return []
    manifest_raw = evidence.get("source_manifest_path")
    root_raw = evidence.get("project_root")
    if not isinstance(manifest_raw, str) or not isinstance(root_raw, str):
        return []
    manifest_path = Path(manifest_raw)
    project_root = Path(root_raw)
    if not manifest_path.is_file() or not project_root.is_dir():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    errors: list[dict[str, Any]] = []
    for entry in manifest.get("changed_files", []):
        rel_path = entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
        if not isinstance(rel_path, str):
            continue
        target = (project_root / rel_path).resolve()
        if not target.is_file() or target.suffix.lower() not in _SOURCE_EXTENSIONS:
            continue
        try:
            content = target.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for token in FORBIDDEN_SYNTHETIC_TOKENS:
            if token in content:
                errors.append({
                    "code": "CODE_FORBIDDEN_SYNTHETIC_METADATA",
                    "path": rel_path,
                    "token": token,
                })
        if forbid_axios and target.suffix.lower() in _FRONTEND_EXTENSIONS:
            if _AXIOS_PATTERN.search(content):
                errors.append({"code": "FRONTEND_AXIOS_FORBIDDEN", "path": rel_path})
        if check_vue_internal_leaks and target.suffix.lower() == ".vue":
            for match in _VUE_TEMPLATE_PATTERN.finditer(content):
                leak = _VUE_INTERNAL_LEAK_PATTERN.search(match.group(1))
                if leak:
                    errors.append({
                        "code": "FRONTEND_INTERNAL_CODE_LEAK",
                        "path": rel_path,
                        "token": leak.group(0),
                    })
                    break
    return errors


def audit_code_against_spec_card(artifact: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    """Deterministic static contract checks against the compiled L4 code spec card and Spring Cloud DDD rules."""
    evidence = artifact.get("execution_evidence")
    if not isinstance(evidence, dict):
        return []
    manifest_raw = evidence.get("source_manifest_path")
    root_raw = evidence.get("project_root")
    if not isinstance(manifest_raw, str) or not isinstance(root_raw, str):
        return []
    manifest_path = Path(manifest_raw)
    project_root = Path(root_raw)
    if not manifest_path.is_file() or not project_root.is_dir():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    spec_card: dict[str, Any] = {}
    spec_card_raw = evidence.get("code_spec_card_path")
    if isinstance(spec_card_raw, str) and Path(spec_card_raw).is_file():
        try:
            loaded = json.loads(Path(spec_card_raw).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                spec_card = loaded
        except (OSError, json.JSONDecodeError):
            spec_card = {}

    changed_sources: list[tuple[str, str]] = []
    for entry in manifest.get("changed_files", []):
        rel_path = entry.get("path") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
        if not isinstance(rel_path, str):
            continue
        target = (project_root / rel_path).resolve()
        if not target.is_file() or target.suffix.lower() not in _SOURCE_EXTENSIONS:
            continue
        try:
            changed_sources.append((rel_path, target.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue

    errors: list[dict[str, Any]] = []
    if stage == "web-frontend-code":
        fe_sources = [
            (p, c) for p, c in changed_sources
            if Path(p).suffix.lower() in _FRONTEND_EXTENSIONS and "/tests/" not in f"/{p}"
        ]
        if fe_sources:
            combined_fe = "\n".join(c for _, c in fe_sources)
            combined_fe_lower = combined_fe.lower()
            for rel_path, content in fe_sources:
                if _MOCK_TIMEOUT_PATTERN.search(content):
                    errors.append({"code": "FRONTEND_MOCK_TIMEOUT_FORBIDDEN", "path": rel_path})
            if spec_card.get("page_archetype") == "GIS_MAP":
                if not any(sig in combined_fe_lower for sig in _GIS_CODE_SIGNALS):
                    errors.append({
                        "code": "FRONTEND_GIS_COMPONENT_REQUIRED",
                        "unit_id": spec_card.get("unit_id"),
                    })
            req_fields = [
                f for f in spec_card.get("entity_contract", {}).get("required_field_names", [])
                if isinstance(f, str) and len(f.strip()) >= 2
            ]
            if len(req_fields) >= 3:
                matched = sum(1 for f in req_fields if f in combined_fe)
                min_required = max(2, int(len(req_fields) * 0.5))
                if matched < min_required:
                    errors.append({
                        "code": "FRONTEND_ENTITY_FIELDS_MISSING",
                        "matched": matched,
                        "required_min": min_required,
                        "total_declared": len(req_fields),
                    })
    elif stage == "spring-cloud-code":
        for rel_path, content in changed_sources:
            norm = "/" + rel_path.replace("\\", "/")
            if not norm.endswith(".java") or "/src/test/" in norm:
                continue
            if "/domain/" in norm:
                for forbidden_imp in _DOMAIN_FORBIDDEN_IMPORTS:
                    if forbidden_imp in content:
                        errors.append({
                            "code": "BACKEND_DOMAIN_FRAMEWORK_LEAK",
                            "path": rel_path,
                            "token": forbidden_imp,
                        })
                        break
            if "/controller/" in norm and _CONTROLLER_UNTYPED_DTO_PATTERN.search(content):
                errors.append({
                    "code": "BACKEND_CONTROLLER_UNTYPED_DTO",
                    "path": rel_path,
                })
            if _TODO_STUB_PATTERN.search(content):
                errors.append({
                    "code": "BACKEND_STUB_IMPLEMENTATION_FORBIDDEN",
                    "path": rel_path,
                })
    return errors
