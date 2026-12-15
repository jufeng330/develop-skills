from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_model_input_projection_contract(skill_root: Path) -> dict[str, Any]:
    path = skill_root / "contracts/model-input-projection.json"
    return json.loads(path.read_text(encoding="utf-8"))


def top_level_omissions(skill_root: Path, role: str) -> tuple[str, ...]:
    contract = load_model_input_projection_contract(skill_root)
    fields = list(contract["base_top_level_omissions"])
    if role != "SOURCE_ANALYST":
        fields.extend(contract["non_source_top_level_omissions"])
    fields.extend(contract["role_top_level_omissions"].get(role, []))
    return tuple(dict.fromkeys(fields))


def nested_omission_pointers(
    skill_root: Path, stage: str, role: str, *, finalizer_artifact_count: int = 0
) -> tuple[str, ...]:
    contract = load_model_input_projection_contract(skill_root)
    pointers: list[str] = []
    if stage != "master-prd" and role in contract["downstream_semantic_roles"]:
        pointers.extend(contract["downstream_knowledge_omissions"])
    if role in contract["finalizer_roles"]:
        pointers.extend(contract["finalizer_context_omissions"])
        for index in range(finalizer_artifact_count):
            pointers.extend(
                f"/stage_context/artifacts/{index}/artifact/{field}"
                for field in contract["finalizer_artifact_field_omissions"]
            )
    return tuple(pointers)


def _records_with_identifier(value: Any, identifier_key: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if isinstance(value, dict):
        if isinstance(value.get(identifier_key), str):
            records.append(json.loads(json.dumps(value)))
        for child in value.values():
            records.extend(_records_with_identifier(child, identifier_key))
    elif isinstance(value, list):
        for child in value:
            records.extend(_records_with_identifier(child, identifier_key))
    return records


def compact_master_author_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Build the single semantic working set needed by a Master L4 Author.

    The complete knowledge context and Registrar response remain in the immutable
    Runtime Request.  This packet removes the duplicate full Expert wrapper while
    retaining its recommendations, the frozen object model, source facts and the
    three-lens disposition needed for semantic authoring.
    """
    contract = load_model_input_projection_contract(skill_root)
    if (
        request.get("stage") != "master-prd"
        or request.get("role") not in contract["master_author_evidence_packet_roles"]
    ):
        return None
    knowledge = request.get("knowledge_context")
    if not isinstance(knowledge, dict):
        return None
    assertions = [
        assertion
        for artifact in request.get("stage_artifacts", [])
        if isinstance(artifact, dict)
        for assertion in artifact.get("projection", {}).get("assertions", [])
        if isinstance(assertion, dict)
    ]
    candidates = _records_with_identifier(knowledge.get("expert_contracts", []), "candidate_id")
    seen_candidates: set[str] = set()
    compact_candidates: list[dict[str, Any]] = []
    allowed_candidate_fields = (
        "candidate_id", "category", "subject_ids", "target_ids", "recommendation",
        "basis_fact_ids", "normative_ids", "disposition", "risk", "reversible", "rationale",
    )
    for candidate in candidates:
        candidate_id = candidate["candidate_id"]
        if candidate_id in seen_candidates:
            continue
        seen_candidates.add(candidate_id)
        compact_candidates.append({
            key: json.loads(json.dumps(candidate[key]))
            for key in allowed_candidate_fields if key in candidate
        })
    obligations = [
        json.loads(json.dumps(obligation))
        for standard in knowledge.get("standards", [])
        if isinstance(standard, dict)
        and standard.get("status") == "CURRENT"
        and standard.get("applicability") == "APPLICABLE"
        for obligation in standard.get("obligations", [])
        if isinstance(obligation, dict)
    ]
    compact_assertions = [{
        key: json.loads(json.dumps(assertion[key]))
        for key in (
            "assertion_id", "lens", "source_ids", "subject_ids", "target_kinds",
            "disposition", "rationale",
        )
        if key in assertion
    } for assertion in assertions]
    frozen = knowledge.get("frozen_author_baseline", {})
    return {
        "author_evidence_packet": {
            "unit_id": request.get("unit_id"),
            "facts": json.loads(json.dumps(knowledge.get("facts", []))),
            "external_object_refs": json.loads(json.dumps(knowledge.get("external_object_refs", []))),
            "source_relationships": json.loads(json.dumps(knowledge.get("source_relationships", []))),
            "source_goals": json.loads(json.dumps(knowledge.get("source_goals", []))),
            "source_semantics": json.loads(json.dumps(knowledge.get("source_semantics", []))),
            "applicable_normative_obligations": obligations,
            "active_expert_recommendations": compact_candidates,
            "knowledge_assertions": compact_assertions,
        },
        "frozen_models": json.loads(json.dumps(frozen.get("models", {}))),
    }


_AUDIT_ITEM_KEYS = {
    "approval_status", "definition_status", "extensions", "authority", "source_ids", "contract_version",
}
_ATTR_AUDIT_KEYS = _AUDIT_ITEM_KEYS | {"expert_candidate", "source_contract"}
_SPINE_SECTIONS_BY_STAGE: dict[str, set[str] | None] = {
    "detailed-requirements": None,
    "webui": {"role", "lifecycle", "rule", "process"},
    "technical-design": {"behavior", "lifecycle", "rule", "exception_recovery", "role"},
    "spring-cloud-code": {"behavior", "lifecycle", "rule", "exception_recovery", "role"},
    "web-frontend-code": {"behavior", "lifecycle", "rule", "exception_recovery", "role"},
    "fullstack-integration": {"behavior", "lifecycle", "rule", "exception_recovery", "role"},
    "operations-manual": {"role", "process", "exception_recovery", "lifecycle"},
}


def _strip_empty(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            sub = _strip_empty(item)
            if sub not in (None, "", [], {}):
                cleaned[key] = sub
        return cleaned
    if isinstance(value, list):
        return [_strip_empty(item) for item in value]
    return value


def _compact_object_model(obj_model: Any) -> Any:
    if not isinstance(obj_model, dict):
        return json.loads(json.dumps(obj_model))
    objects: list[dict[str, Any]] = []
    for obj in obj_model.get("objects", []):
        if not isinstance(obj, dict):
            continue
        compact_obj = {k: json.loads(json.dumps(v)) for k, v in obj.items() if k not in _AUDIT_ITEM_KEYS}
        if isinstance(compact_obj.get("aggregate_role"), dict):
            compact_obj["aggregate_role"] = compact_obj["aggregate_role"].get("name") or compact_obj["aggregate_role"]
        if isinstance(compact_obj.get("classification"), dict):
            cls = compact_obj["classification"]
            compact_obj["classification"] = cls.get("kind") or cls.get("category") or cls
        if isinstance(compact_obj.get("attributes"), list):
            compact_attrs: list[dict[str, Any]] = []
            for attr in compact_obj["attributes"]:
                if not isinstance(attr, dict):
                    continue
                ca = {k: json.loads(json.dumps(v)) for k, v in attr.items() if k not in _ATTR_AUDIT_KEYS}
                if isinstance(ca.get("semantic_type"), dict):
                    st = ca["semantic_type"]
                    base = st.get("base_type") or st.get("type")
                    if isinstance(base, str) and base:
                        ca["semantic_type"] = base
                compact_attrs.append(_strip_empty(ca))
            compact_obj["attributes"] = compact_attrs
        objects.append(_strip_empty(compact_obj))
    rels = [
        _strip_empty({k: json.loads(json.dumps(v)) for k, v in item.items() if k not in _AUDIT_ITEM_KEYS})
        for item in obj_model.get("relationships", []) if isinstance(item, dict)
    ]
    aggs = [
        _strip_empty({k: json.loads(json.dumps(v)) for k, v in item.items() if k not in _AUDIT_ITEM_KEYS})
        for item in obj_model.get("aggregates", []) if isinstance(item, dict)
    ]
    return _strip_empty({"objects": objects, "relationships": rels, "aggregates": aggs})


def _compact_goal_model(goal_model: Any) -> Any:
    if not isinstance(goal_model, dict):
        return json.loads(json.dumps(goal_model))
    out: dict[str, Any] = {}
    for key, value in goal_model.items():
        if key in {"contract_version", "semantic_principle"}:
            continue
        if isinstance(value, list):
            out[key] = [
                _strip_empty({k: json.loads(json.dumps(v)) for k, v in item.items() if k not in _AUDIT_ITEM_KEYS})
                if isinstance(item, dict) else json.loads(json.dumps(item))
                for item in value
            ]
        else:
            out[key] = _strip_empty(json.loads(json.dumps(value)))
    return _strip_empty(out)


def _compact_business_semantic_model(bmodel: Any, keep_sections: set[str] | None = None) -> Any:
    if not isinstance(bmodel, dict):
        return json.loads(json.dumps(bmodel))
    out: dict[str, Any] = {}
    for key, value in bmodel.items():
        if key in {"contract_version", "semantic_principle"}:
            continue
        if keep_sections is not None and key not in keep_sections:
            continue
        if isinstance(value, dict):
            sub: dict[str, Any] = {}
            for skey, svalue in value.items():
                if skey == "applicability":
                    if isinstance(svalue, dict) and svalue.get("status") == "NOT_APPLICABLE":
                        sub[skey] = "NOT_APPLICABLE"
                    continue
                if isinstance(svalue, list):
                    cleaned_list = [
                        _strip_empty({k: json.loads(json.dumps(v)) for k, v in item.items() if k not in _AUDIT_ITEM_KEYS})
                        if isinstance(item, dict) else json.loads(json.dumps(item))
                        for item in svalue
                    ]
                    if cleaned_list:
                        sub[skey] = cleaned_list
                else:
                    cleaned_val = _strip_empty(json.loads(json.dumps(svalue)))
                    if cleaned_val not in (None, "", [], {}):
                        sub[skey] = cleaned_val
            if sub:
                out[key] = sub
    return out


def _compact_semantic_manifest(manifest: Any) -> Any:
    if not isinstance(manifest, dict):
        return json.loads(json.dumps(manifest))
    compacted: dict[str, Any] = {}
    if isinstance(manifest.get("elements"), list):
        compacted["elements"] = [
            {
                k: json.loads(json.dumps(v))
                for k, v in el.items()
                if k != "knowledge_links" and v not in (None, "", [])
            }
            if isinstance(el, dict) else json.loads(json.dumps(el))
            for el in manifest["elements"]
        ]
    if isinstance(manifest.get("kind_applicability"), list):
        not_applicable = [
            {"kind": item.get("kind"), "status": item.get("status")}
            for item in manifest["kind_applicability"]
            if isinstance(item, dict) and item.get("status") == "NOT_APPLICABLE"
        ]
        if not_applicable:
            compacted["kind_applicability"] = not_applicable
    return compacted


def compact_upstream_context_entries(stage: str, upstream: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact upstream artifacts while keeping every business ID, model, and rule intact."""
    present_stages = {item.get("stage") for item in upstream if isinstance(item, dict)}
    packet: list[dict[str, Any]] = []
    for context in upstream:
        if not isinstance(context, dict) or not isinstance(context.get("artifact"), dict):
            continue
        entry_stage = context.get("stage")
        raw_artifact = context["artifact"]
        payload: dict[str, Any] = {}
        if entry_stage == "master-prd":
            has_structured_spine = all(
                isinstance(raw_artifact.get(name), dict) and bool(raw_artifact.get(name))
                for name in ("object_model", "goal_model", "business_semantic_model")
            )
            if isinstance(raw_artifact.get("object_model"), dict):
                payload["object_model"] = _compact_object_model(raw_artifact["object_model"])
            if isinstance(raw_artifact.get("goal_model"), dict):
                payload["goal_model"] = _compact_goal_model(raw_artifact["goal_model"])
            if isinstance(raw_artifact.get("business_semantic_model"), dict):
                payload["business_semantic_model"] = _compact_business_semantic_model(
                    raw_artifact["business_semantic_model"]
                )
            if isinstance(raw_artifact.get("semantic_manifest"), dict):
                payload["semantic_manifest"] = _compact_semantic_manifest(raw_artifact["semantic_manifest"])
            for key, value in raw_artifact.items():
                if key in {"unit_id", "sections", "object_model", "goal_model", "business_semantic_model", "semantic_manifest"}:
                    continue
                if key == "document" and has_structured_spine:
                    continue
                payload[key] = json.loads(json.dumps(value))
        elif entry_stage == "master-prd-semantic-spine":
            keep_sections = _SPINE_SECTIONS_BY_STAGE.get(stage)
            if isinstance(raw_artifact.get("object_model"), dict):
                payload["object_model"] = _compact_object_model(raw_artifact["object_model"])
            if stage == "detailed-requirements" and isinstance(raw_artifact.get("goal_model"), dict):
                payload["goal_model"] = _compact_goal_model(raw_artifact["goal_model"])
            if isinstance(raw_artifact.get("business_semantic_model"), dict):
                payload["business_semantic_model"] = _compact_business_semantic_model(
                    raw_artifact["business_semantic_model"], keep_sections=keep_sections
                )
            for key, value in raw_artifact.items():
                if key in {"unit_id", "sections", "semantic_manifest", "object_model", "goal_model", "business_semantic_model"}:
                    continue
                payload[key] = json.loads(json.dumps(value))
        else:
            drop_doc = (
                stage == "webui" and entry_stage == "userstory" and "detailed-requirements" in present_stages
            ) or (
                stage == "operations-manual" and entry_stage == "technical-design" and "webui" in present_stages
            )
            for key, value in raw_artifact.items():
                if key in {"unit_id", "sections"}:
                    continue
                if key == "document" and drop_doc:
                    continue
                if key == "semantic_manifest" and isinstance(value, dict):
                    payload[key] = _compact_semantic_manifest(value)
                else:
                    payload[key] = json.loads(json.dumps(value))
        entry_record = {
            "stage": entry_stage,
            "unit_id": context.get("unit_id"),
            "projection_mode": context.get("projection_mode"),
            "semantic_payload": payload,
        }
        if isinstance(context.get("stage_summary_excerpts"), dict) and context["stage_summary_excerpts"]:
            entry_record["stage_summary_excerpts"] = json.loads(json.dumps(context["stage_summary_excerpts"]))
        packet.append(entry_record)
    return packet


def compact_downstream_author_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Remove Handoff audit wrappers and redundant prose/metadata while preserving every semantic field."""
    contract = load_model_input_projection_contract(skill_root)
    if (
        request.get("stage") == "master-prd"
        or request.get("role") not in contract["downstream_author_semantic_packet_roles"]
    ):
        return None
    upstream = request.get("upstream_context")
    if not isinstance(upstream, list) or not upstream:
        return None
    packet = compact_upstream_context_entries(str(request.get("stage", "")), upstream)
    if not packet:
        return None
    return {"upstream_semantic_packet": packet}


def compact_downstream_parent_registry(request: dict[str, Any]) -> dict[str, Any] | None:
    """Strip wrapper hashes and bulky candidate metadata from downstream parent_registry."""
    if request.get("stage") == "master-prd" or request.get("role") != "AUTHOR":
        return None
    knowledge = request.get("knowledge_context")
    if not isinstance(knowledge, dict):
        return None
    parent = knowledge.get("parent_registry")
    if not isinstance(parent, dict) or not parent:
        return None
    allowed_rec_keys = (
        "candidate_id", "category", "subject_ids", "target_ids",
        "recommendation", "disposition", "basis_fact_ids",
    )
    recs = [
        {
            k: json.loads(json.dumps(item[k]))
            for k in allowed_rec_keys if item.get(k) not in (None, "", [])
        }
        for item in parent.get("knowledge_recommendations", [])
        if isinstance(item, dict)
    ]
    return {
        "stage": parent.get("stage"),
        "unit_id": parent.get("unit_id"),
        "status": parent.get("status"),
        "open_items": json.loads(json.dumps(parent.get("open_items", []))),
        "knowledge_recommendations": recs,
        "normative_projections": json.loads(json.dumps(parent.get("normative_projections", []))),
    }


def compact_author_binding_contract(request: dict[str, Any]) -> dict[str, Any] | None:
    """Expose the frozen ID and three-lens obligations without the full schema.

    This is a projection of the already compiled Response Schema and Registrar
    plan.  It makes no semantic choice and cannot expand the legal ID set.
    """
    if request.get("role") != "AUTHOR":
        return None
    restored = (
        request.get("host_schema_projection", {})
        .get("transport_projection", {})
        .get("restored_artifact_fields", [])
    )
    synthesize_manifest = "semantic_manifest" in restored
    allowed: dict[str, list[str]] = {}
    if not synthesize_manifest:
        schema = request.get("response_schema", {})
        variants = (
            schema.get("properties", {}).get("artifact", {}).get("properties", {})
            .get("semantic_manifest", {}).get("properties", {})
            .get("elements", {}).get("items", {}).get("anyOf", [])
        )
        for variant in variants:
            properties = variant.get("properties", {})
            kind = properties.get("kind", {}).get("const")
            upstream = properties.get("upstream_ids", {}).get("items", {})
            choices = upstream.get("anyOf", [upstream])
            if isinstance(kind, str):
                allowed[kind] = sorted({
                    identifier for choice in choices
                    for identifier in choice.get("enum", [])
                    if isinstance(identifier, str)
                })
    assertions = [
        assertion
        for artifact in request.get("stage_artifacts", [])
        if isinstance(artifact, dict) and artifact.get("role") == "KNOWLEDGE_REGISTRAR"
        for assertion in artifact.get("projection", {}).get("assertions", [])
        if isinstance(assertion, dict)
        and assertion.get("disposition") in {"APPLIED", "INHERITED"}
    ]
    return {
        "author_binding_contract": {
            "unit_id": request.get("unit_id"),
            **({"allowed_existing_upstream_ids_by_kind": allowed} if not synthesize_manifest else {}),
            "required_knowledge_projections": [
                {
                    "assertion_id": assertion["assertion_id"],
                    "lens": assertion["lens"],
                    "source_ids": assertion["source_ids"],
                    "target_kinds": assertion["target_kinds"],
                }
                for assertion in assertions
            ],
        }
    }


def _extract_h2_excerpt(document: str, heading: str, max_chars: int = 500) -> str:
    marker = f"## {heading}\n"
    if marker not in document:
        return ""
    tail = document.split(marker, 1)[1].split("\n## ", 1)[0].strip()
    if len(tail) <= max_chars:
        return tail
    return tail[:max_chars].rstrip() + "..."


def compact_master_finalizer_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Replace full L4 Markdown texts with compact L4 summary cards for Finalizer."""
    contract = load_model_input_projection_contract(skill_root)
    if request.get("role") not in contract.get("master_finalizer_summary_packet_roles", []):
        return None
    stage_context = request.get("stage_context")
    if not isinstance(stage_context, dict):
        return None
    cards: list[dict[str, Any]] = []
    for entry in stage_context.get("artifacts", []):
        if not isinstance(entry, dict):
            continue
        artifact = entry.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        unit_id = entry.get("unit_id") or artifact.get("unit_id")
        doc = str(artifact.get("document", ""))
        obj_model = artifact.get("object_model", {})
        goal_model = artifact.get("goal_model", {})
        bmodel = artifact.get("business_semantic_model", {})
        elements = artifact.get("semantic_manifest", {}).get("elements", [])
        l4_el = next((el for el in elements if el.get("kind") == "L4"), None)
        l4_name = (
            l4_el.get("name") if isinstance(l4_el, dict)
            else (obj_model.get("objects", [{}])[0].get("name") if obj_model.get("objects") else unit_id)
        )
        cards.append({
            "unit_id": unit_id,
            "l4_name": l4_name,
            "artifact_sha256": entry.get("artifact_sha256"),
            "debt": json.loads(json.dumps(entry.get("debt", []))),
            "positioning_summary": _extract_h2_excerpt(doc, "功能定位与业务边界", 500),
            "goals": [
                {k: item.get(k) for k in ("goal_id", "name", "problem", "desired_change")}
                for item in goal_model.get("goals", []) if isinstance(item, dict)
            ],
            "outcomes": [
                {k: item.get(k) for k in ("outcome_id", "name", "success_condition")}
                for item in goal_model.get("outcomes", []) if isinstance(item, dict)
            ],
            "signals": [
                {k: item.get(k) for k in ("signal_id", "name", "target")}
                for item in goal_model.get("signals", []) if isinstance(item, dict)
            ],
            "objects": [
                {
                    "object_id": item.get("object_id"),
                    "name": item.get("name"),
                    "definition": item.get("definition"),
                    "attribute_count": len(item.get("attributes", [])),
                    "attribute_names": [a.get("name") for a in item.get("attributes", []) if isinstance(a, dict)],
                    "value_domain_ids": [d.get("domain_id") for d in item.get("value_domains", []) if isinstance(d, dict)],
                }
                for item in obj_model.get("objects", []) if isinstance(item, dict)
            ],
            "relationships": [
                {k: item.get(k) for k in ("relationship_id", "name", "source_object_id", "target_object_id")}
                for item in obj_model.get("relationships", []) if isinstance(item, dict)
            ],
            "capabilities": [
                {k: item.get(k) for k in ("capability_id", "name", "purpose", "l5_ids")}
                for item in bmodel.get("capability", {}).get("capabilities", []) if isinstance(item, dict)
            ],
            "roles": [
                {k: item.get(k) for k in ("role_id", "name")}
                for item in bmodel.get("role", {}).get("roles", []) if isinstance(item, dict)
            ],
            "processes": [
                {k: item.get(k) for k in ("process_id", "name", "objective")}
                for item in bmodel.get("process", {}).get("processes", []) if isinstance(item, dict)
            ],
            "rules": [
                {k: item.get(k) for k in ("rule_id", "name")}
                for item in bmodel.get("rule", {}).get("rules", []) if isinstance(item, dict)
            ],
            "l5_items": [
                {"id": el.get("id"), "name": el.get("name")}
                for el in elements if isinstance(el, dict) and el.get("kind") == "L5"
            ],
            "risks": [
                {"id": el.get("id"), "name": el.get("name")}
                for el in elements if isinstance(el, dict) and el.get("kind") == "RISK"
            ],
            "roles_and_io_summary": _extract_h2_excerpt(doc, "角色、触发与输入输出", 300),
            "open_items_summary": _extract_h2_excerpt(doc, "风险与开放项", 300),
        })
    terms_seen: dict[str, str] = {}
    nobl_ids: set[str] = set()
    for entry in stage_context.get("artifacts", []):
        if not isinstance(entry, dict):
            continue
        artifact = entry.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        for el in artifact.get("semantic_manifest", {}).get("elements", []):
            if not isinstance(el, dict):
                continue
            if el.get("kind") == "TERM" and isinstance(el.get("id"), str):
                terms_seen.setdefault(el["id"], str(el.get("name", "")))
            klinks = el.get("knowledge_links", {})
            if isinstance(klinks, dict):
                for nid in klinks.get("normative_obligation_ids", []):
                    if isinstance(nid, str) and nid:
                        nobl_ids.add(nid)
    return {
        "master_finalizer_summary_packet": {
            "stage": stage_context.get("stage", "master-prd"),
            "projection_mode": "MASTER_FINALIZER_L4_SUMMARY_CARDS_V1",
            "stage_debt": json.loads(json.dumps(stage_context.get("stage_debt", []))),
            "terms": [{"id": k, "name": v} for k, v in sorted(terms_seen.items())],
            "normative_obligation_ids": sorted(nobl_ids),
            "l4_summary_cards": cards,
        }
    }


def _extract_all_h2_excerpts(document: str, max_chars: int = 320) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    if not document.strip():
        return excerpts
    parts = ("\n" + document.strip()).split("\n## ")
    for part in parts[1:]:
        heading, _, body = part.partition("\n")
        title = heading.strip()
        text = body.strip()
        if not title or not text:
            continue
        excerpts[title] = text if len(text) <= max_chars else text[:max_chars].rstrip() + "..."
    return excerpts


def compact_stage_finalizer_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Replace full downstream unit Markdown texts with structured unit summary cards."""
    contract = load_model_input_projection_contract(skill_root)
    if request.get("role") not in contract.get("stage_finalizer_summary_packet_roles", []):
        return None
    stage_context = request.get("stage_context")
    if not isinstance(stage_context, dict):
        return None
    cards: list[dict[str, Any]] = []
    for entry in stage_context.get("artifacts", []):
        if not isinstance(entry, dict):
            continue
        artifact = entry.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        unit_id = entry.get("unit_id") or artifact.get("unit_id")
        debt_summary = [
            {
                key: d[key]
                for key in ("debt_id", "code", "category", "severity", "summary", "rationale")
                if d.get(key) not in (None, "")
            }
            for d in entry.get("debt", []) if isinstance(d, dict)
        ]
        inventory: dict[str, list[dict[str, Any]]] = {}
        for element in artifact.get("semantic_manifest", {}).get("elements", []):
            if not isinstance(element, dict):
                continue
            kind = element.get("kind") or "UNKNOWN"
            inventory.setdefault(kind, []).append({"id": element.get("id"), "name": element.get("name")})
        cards.append({
            "unit_id": unit_id,
            "artifact_sha256": entry.get("artifact_sha256"),
            "debt_summary": debt_summary,
            "section_excerpts": _extract_all_h2_excerpts(str(artifact.get("document", "")), 320),
            "element_inventory_by_kind": inventory,
        })
    return {
        "stage_finalizer_summary_packet": {
            "stage": stage_context.get("stage"),
            "projection_mode": "STAGE_FINALIZER_UNIT_SUMMARY_CARDS_V1",
            "stage_debt": json.loads(json.dumps(stage_context.get("stage_debt", []))),
            "unit_summary_cards": cards,
        }
    }


def _collect_prefixed_strings(value: Any, prefix: str) -> set[str]:
    identifiers: set[str] = set()
    if isinstance(value, dict):
        for child in value.values():
            identifiers.update(_collect_prefixed_strings(child, prefix))
    elif isinstance(value, list):
        for child in value:
            identifiers.update(_collect_prefixed_strings(child, prefix))
    elif isinstance(value, str) and value.startswith(prefix):
        identifiers.add(value)
    return identifiers


def _pointer_tokens(pointer: str) -> list[str]:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError(f"MODEL_PROJECTION_POINTER_INVALID:{pointer}")
    return [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]


def _value_at_pointer(value: Any, pointer: str) -> tuple[bool, Any]:
    current = value
    for token in _pointer_tokens(pointer):
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and token.isdigit() and int(token) < len(current):
            current = current[int(token)]
        else:
            return False, None
    return True, json.loads(json.dumps(current))


def _target_fragment(artifact: dict[str, Any], pointer: str) -> dict[str, Any]:
    source_pointer = pointer
    while source_pointer:
        exists, value = _value_at_pointer(artifact, source_pointer)
        if exists:
            return {
                "target_pointer": pointer,
                "source_pointer": source_pointer,
                "target_exists": source_pointer == pointer,
                "value": value,
            }
        source_pointer = source_pointer.rsplit("/", 1)[0]
    raise ValueError(f"MODEL_PROJECTION_TARGET_PARENT_NOT_FOUND:{pointer}")


def _evidence_index_for_value(request: dict[str, Any], value: Any) -> dict[str, Any]:
    knowledge = request.get("knowledge_context") or {}
    referenced_facts = _collect_prefixed_strings(value, "FACT-")
    referenced_experts = _collect_prefixed_strings(value, "REX-")
    referenced_obligations = _collect_prefixed_strings(value, "NOBL-")
    facts = [
        json.loads(json.dumps(item)) for item in knowledge.get("facts", [])
        if isinstance(item, dict) and item.get("fact_id") in referenced_facts
    ]
    expert_records = _records_with_identifier(knowledge.get("expert_contracts", []), "candidate_id")
    allowed_expert_keys = (
        "candidate_id", "category", "subject_ids", "target_ids",
        "recommendation", "disposition", "basis_fact_ids",
    )
    experts = [
        {k: json.loads(json.dumps(item[k])) for k in allowed_expert_keys if item.get(k) not in (None, "", [])}
        for item in expert_records if item.get("candidate_id") in referenced_experts
    ]
    obligations = [
        item for item in _records_with_identifier(knowledge.get("standards", []), "obligation_id")
        if item.get("obligation_id") in referenced_obligations
    ]
    upstream_ids = {
        item for item in _collect_prefixed_strings(value, "")
        if item not in referenced_facts | referenced_experts | referenced_obligations
    }
    upstream_elements: list[dict[str, Any]] = []
    seen_upstream: set[str] = set()
    allowed_upstream_keys = ("id", "kind", "name", "upstream_ids")
    for context in request.get("upstream_context", []):
        if not isinstance(context, dict):
            continue
        for element in context.get("artifact", {}).get("semantic_manifest", {}).get("elements", []):
            if not isinstance(element, dict):
                continue
            identifier = element.get("id")
            if identifier in upstream_ids and identifier not in seen_upstream:
                upstream_elements.append({
                    k: json.loads(json.dumps(element[k]))
                    for k in allowed_upstream_keys if element.get(k) not in (None, "", [])
                })
                seen_upstream.add(identifier)
    return {
        "referenced_facts": facts,
        "referenced_expert_recommendations": experts,
        "referenced_normative_obligations": obligations,
        "referenced_upstream_elements": upstream_elements,
        "unresolved_evidence_ids": sorted(
            (referenced_facts - {item.get("fact_id") for item in facts})
            | (referenced_experts - {item.get("candidate_id") for item in experts})
            | (referenced_obligations - {item.get("obligation_id") for item in obligations})
        ),
    }


def compact_reviewer_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Project a Candidate and only the evidence it actually references."""
    contract = load_model_input_projection_contract(skill_root)
    if request.get("role") not in contract["reviewer_evidence_index_roles"]:
        return None
    candidate = request.get("current_artifact")
    if not isinstance(candidate, dict):
        return None
    knowledge = request.get("knowledge_context") or {}
    referenced_facts = _collect_prefixed_strings(candidate, "FACT-")
    referenced_experts = _collect_prefixed_strings(candidate, "REX-")
    referenced_obligations = _collect_prefixed_strings(candidate, "NOBL-")
    upstream_ids = {
        upstream_id
        for element in candidate.get("semantic_manifest", {}).get("elements", [])
        if isinstance(element, dict)
        for upstream_id in element.get("upstream_ids", [])
        if isinstance(upstream_id, str)
        and not upstream_id.startswith(("FACT-", "REX-", "NOBL-"))
    }
    facts = [
        json.loads(json.dumps(item)) for item in knowledge.get("facts", [])
        if isinstance(item, dict) and item.get("fact_id") in referenced_facts
    ]
    expert_records = _records_with_identifier(knowledge.get("expert_contracts", []), "candidate_id")
    allowed_expert_keys = (
        "candidate_id", "category", "subject_ids", "target_ids",
        "recommendation", "disposition", "basis_fact_ids",
    )
    experts = [
        {k: json.loads(json.dumps(item[k])) for k in allowed_expert_keys if item.get(k) not in (None, "", [])}
        for item in expert_records if item.get("candidate_id") in referenced_experts
    ]
    obligations = [
        item for item in _records_with_identifier(knowledge.get("standards", []), "obligation_id")
        if item.get("obligation_id") in referenced_obligations
    ]
    upstream_elements: list[dict[str, Any]] = []
    seen_upstream: set[str] = set()
    allowed_upstream_keys = ("id", "kind", "name", "upstream_ids")
    for context in request.get("upstream_context", []):
        if not isinstance(context, dict):
            continue
        for element in context.get("artifact", {}).get("semantic_manifest", {}).get("elements", []):
            if not isinstance(element, dict):
                continue
            identifier = element.get("id")
            if identifier in upstream_ids and identifier not in seen_upstream:
                upstream_elements.append({
                    k: json.loads(json.dumps(element[k]))
                    for k in allowed_upstream_keys if element.get(k) not in (None, "", [])
                })
                seen_upstream.add(identifier)
    review_candidate = json.loads(json.dumps(candidate))
    review_candidate.pop("unit_id", None)
    review_candidate.pop("sections", None)
    return {
        "review_candidate": review_candidate,
        "evidence_index": {
            "referenced_facts": facts,
            "referenced_expert_recommendations": experts,
            "referenced_normative_obligations": obligations,
            "referenced_upstream_elements": upstream_elements,
            "unresolved_evidence_ids": sorted(
                (referenced_facts - {item.get("fact_id") for item in facts})
                | (referenced_experts - {item.get("candidate_id") for item in experts})
                | (referenced_obligations - {item.get("obligation_id") for item in obligations})
                | (upstream_ids - seen_upstream)
            ),
        },
    }


def compact_rework_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Build a repair-only packet from open Findings and exact Candidate fragments."""
    contract = load_model_input_projection_contract(skill_root)
    if request.get("role") not in contract["rework_repair_bundle_roles"]:
        return None
    candidate = request.get("current_artifact")
    if not isinstance(candidate, dict):
        return None
    findings = [
        json.loads(json.dumps(item)) for item in request.get("findings", [])
        if isinstance(item, dict) and item.get("status", "OPEN") in {"OPEN", "PARTIAL"}
    ]
    pointers = list(dict.fromkeys(
        pointer for finding in findings for pointer in finding.get("json_pointers", [])
    ))
    fragments = [_target_fragment(candidate, pointer) for pointer in pointers]
    stable_ids = {
        stable_id for finding in findings for stable_id in finding.get("stable_ids", [])
        if isinstance(stable_id, str)
    }
    target_reference_records = [
        record for record in _records_with_identifier(candidate, "id")
        if record.get("id") in stable_ids
    ]
    evidence_subject = {
        "findings": findings,
        "target_fragments": fragments,
        "target_reference_records": target_reference_records,
    }
    return {
        "repair_bundle": {
            "unit_id": request.get("unit_id"),
            "findings": findings,
            "target_fragments": fragments,
            "evidence_index": _evidence_index_for_value(request, evidence_subject),
            "patch_contract": {
                "operations": ["add", "replace", "remove"],
                "allowed_root_pointers": pointers,
                "required_finding_ids": [item.get("finding_id") for item in findings],
            },
        }
    }


def compact_regression_context(
    skill_root: Path, request: dict[str, Any]
) -> dict[str, Any] | None:
    """Build a regression packet from original Findings and the accepted patch delta."""
    contract = load_model_input_projection_contract(skill_root)
    if request.get("role") not in contract["regression_diff_bundle_roles"]:
        return None
    candidate = request.get("current_artifact")
    receipt_wrapper = request.get("rework_receipt")
    if not isinstance(candidate, dict) or not isinstance(receipt_wrapper, dict):
        return None
    receipt = receipt_wrapper.get("receipt")
    if not isinstance(receipt, dict):
        return None
    findings = [
        json.loads(json.dumps(item)) for item in request.get("findings", [])
        if isinstance(item, dict)
    ]
    pointers = list(dict.fromkeys(
        pointer for finding in findings for pointer in finding.get("json_pointers", [])
    ))
    fragments = [_target_fragment(candidate, pointer) for pointer in pointers]
    evidence_subject = {"findings": findings, "repaired_fragments": fragments}
    return {
        "regression_bundle": {
            "unit_id": request.get("unit_id"),
            "findings": findings,
            "repaired_fragments": fragments,
            "patch_application": {
                "before_sha256": receipt.get("before_sha256"),
                "after_sha256": receipt.get("after_sha256"),
                "operations": json.loads(json.dumps(receipt.get("operations", []))),
            },
            "evidence_index": _evidence_index_for_value(request, evidence_subject),
            "decision_scope": {
                "allowed_finding_ids": [item.get("finding_id") for item in findings],
                "must_check_unaffected_regressions": True,
            },
        }
    }
