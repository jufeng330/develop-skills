from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from runtime.kind_policy import compile_edge_matrix, edge_allowed, kind_from_id, load_kind_catalog


def _edge_id(source: str, target: str) -> str:
    digest = hashlib.sha256(f"{source}\0{target}".encode("utf-8")).hexdigest()[:16].upper()
    return f"EDGE-{digest}"


def _external_registry(external_ids: set[str], external_elements: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for identifier in sorted(external_ids):
        item = external_elements.get(identifier, {})
        projected = {
            "unit_id": item.get("unit_id"),
            "kind": item.get("kind") or kind_from_id(identifier),
            "name": item.get("name"),
            "authority": item.get("authority", []),
            "inherited": True,
        }
        for key in (
            "projects_inherited_id",
            "name_variants",
            "handoff_projection_history",
        ):
            if key in item:
                projected[key] = item[key]
        result[identifier] = projected
    return result


def build_trace(
    artifacts: list[dict[str, Any]],
    external_ids: set[str] | None = None,
    external_elements: dict[str, dict[str, Any]] | None = None,
    kind_catalog: dict[str, Any] | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    external_ids = set(external_ids or set())
    external_elements = external_elements or {}
    if kind_catalog is None:
        kind_catalog = load_kind_catalog(Path(__file__).resolve().parents[1])
    kind_specs = kind_catalog["kinds"]
    edge_matrix = compile_edge_matrix(kind_catalog)
    inherited = _external_registry(external_ids, external_elements)
    registry: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for identifier, item in inherited.items():
        if item["kind"] not in kind_specs:
            errors.append({"code": "TRACE_EXTERNAL_KIND_UNKNOWN", "id": identifier, "kind": item["kind"]})
        elif kind_from_id(identifier) != kind_specs[item["kind"]]["prefix"]:
            errors.append({"code": "TRACE_EXTERNAL_PREFIX_MISMATCH", "id": identifier, "kind": item["kind"]})
    for artifact in artifacts:
        for element in artifact.get("semantic_manifest", {}).get("elements", []):
            element_id = element["id"]
            kind = element.get("kind")
            if element_id in inherited and inherited[element_id].get("kind") != kind:
                errors.append({
                    "code": "TRACE_INHERITED_ID_KIND_CONFLICT",
                    "id": element_id,
                    "inherited_kind": inherited[element_id].get("kind"),
                    "actual_kind": kind,
                })
            if element_id in registry:
                existing = registry[element_id]
                if existing.get("kind") != kind:
                    errors.append({
                        "code": "TRACE_DUPLICATE_ID_CONFLICT",
                        "id": element_id,
                        "existing_kind": existing.get("kind"),
                        "actual_kind": kind,
                        "existing_name": existing.get("name"),
                        "actual_name": element.get("name"),
                    })
                elif existing.get("name") != element.get("name"):
                    variants = existing.setdefault("name_variants", [existing.get("name")])
                    if element.get("name") not in variants:
                        variants.append(element.get("name"))
                    warnings.append({
                        "code": "TRACE_DUPLICATE_ID_NAME_VARIANT",
                        "id": element_id,
                        "kind": kind,
                        "canonical_name": existing.get("name"),
                        "variant_name": element.get("name"),
                        "canonical_unit_id": existing.get("unit_id"),
                        "variant_unit_id": artifact.get("unit_id"),
                    })
            else:
                registry[element_id] = {
                    "unit_id": artifact.get("unit_id"),
                    "kind": kind,
                    "name": element.get("name"),
                    "authority": element.get("authority", []),
                    "inherited": False,
                    "projects_inherited_id": element_id in inherited,
                }
            spec = kind_specs.get(kind)
            if spec is None:
                errors.append({"code": "TRACE_KIND_UNKNOWN", "id": element_id, "kind": kind})
            elif kind_from_id(element_id) != spec["prefix"]:
                errors.append({"code": "TRACE_KIND_PREFIX_MISMATCH", "id": element_id, "kind": kind})
    all_elements = {**inherited, **registry}
    edges: list[dict[str, Any]] = []
    edge_ids: set[str] = set()
    downstream: dict[str, set[str]] = {identifier: set() for identifier in all_elements}
    for artifact in artifacts:
        for element in artifact.get("semantic_manifest", {}).get("elements", []):
            target = element["id"]
            target_kind = element.get("kind")
            spec = kind_specs.get(target_kind)
            for upstream_id in element.get("upstream_ids", []):
                upstream_kind = all_elements.get(upstream_id, {}).get("kind") or kind_from_id(upstream_id)
                if upstream_id == target:
                    errors.append({"code": "TRACE_SELF_REFERENCE", "id": target})
                edge = {
                    "edge_id": _edge_id(upstream_id, target),
                    "from": upstream_id,
                    "from_kind": upstream_kind,
                    "to": target,
                    "to_kind": target_kind,
                }
                if edge["edge_id"] in edge_ids:
                    continue
                edge_ids.add(edge["edge_id"])
                edges.append(edge)
                if upstream_id not in all_elements:
                    errors.append({"code": "TRACE_UPSTREAM_MISSING", "from": upstream_id, "to": target})
                    continue
                downstream.setdefault(upstream_id, set()).add(target_kind)
                if spec is not None and not edge_allowed(
                    edge_matrix, stage, target_kind, upstream_id, upstream_kind,
                    inherited.get(upstream_id), artifact.get("unit_id", ""),
                    source_is_local=upstream_id in registry,
                ):
                    errors.append({
                        "code": "TRACE_EDGE_TYPE_FORBIDDEN",
                        "edge_id": edge["edge_id"],
                        "from": upstream_id,
                        "from_kind": upstream_kind,
                        "to": target,
                        "to_kind": target_kind,
                        "allowed_upstream": spec["allowed_upstream"],
                    })
    for identifier, item in registry.items():
        spec = kind_specs.get(item["kind"], {})
        required = set(spec.get("required_downstream", []))
        if required and not (downstream.get(identifier, set()) & required):
            errors.append({
                "code": "TRACE_REQUIRED_DOWNSTREAM_MISSING",
                "id": identifier,
                "kind": item["kind"],
                "required_downstream": sorted(required),
            })
    reverse = {
        identifier: sorted(edge["to"] for edge in edges if edge["from"] == identifier)
        for identifier in all_elements
    }
    return {
        "schema_version": 2,
        "status": "FAIL" if errors else "PASS",
        "kind_catalog_sha256": kind_catalog["catalog_sha256"],
        "elements": registry,
        "external_elements": inherited,
        "edges": edges,
        "reverse": reverse,
        "external_ids": sorted(external_ids),
        "errors": errors,
        "warnings": warnings,
    }
