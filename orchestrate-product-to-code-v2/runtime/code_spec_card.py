from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


_GIS_SIGNALS = (
    "gis", "地图", "空间", "图层", "postgis", "cgcs2000", "epsg:4490",
    "geojson", "wkt", "多边形", "标绘", "点位分布", "一张图", "leaflet", "openlayers",
)
_TOPOLOGY_SIGNALS = ("拓扑", "topology", "管网连通", "节点关系图", "编解码流水")
_DASHBOARD_SIGNALS = ("态势大屏", "监测大屏", "综合驾驶舱", "dashboard")
_AI_SIGNALS = ("算法", "ai", "预测", "耦合研判", "智能预警", "模型推理", "异常识别")
_IOT_SIGNALS = ("传感器", "遥测", "物联", "iot", "探测器", "液位", "压力监测", "浓度监测")
_VIDEO_SIGNALS = ("视频", "监控摄像头", "nvr", "gb28181", "rtsp", "抓拍", "回放", "云台")
_DATA_SIGNALS = ("数仓", "数据仓库", "宽表", "多维统计", "跨领域汇总", "ods", "dwd", "dws", "ads")


def load_service_topology(skill_root: Path) -> dict[str, Any]:
    path = skill_root / "contracts/architecture/spring-cloud-service-topology.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def unit_id_to_slug(unit_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", str(unit_id).strip().lower()).strip("-")
    return slug or "l4-unit"


def _detect_page_archetype(corpus_lower: str) -> str:
    if any(sig in corpus_lower for sig in _GIS_SIGNALS):
        return "GIS_MAP"
    if any(sig in corpus_lower for sig in _TOPOLOGY_SIGNALS):
        return "TOPOLOGY"
    if any(sig in corpus_lower for sig in _DASHBOARD_SIGNALS):
        return "DASHBOARD"
    return "STANDARD_CRUD"


def _detect_required_capability_hubs(corpus_lower: str, page_archetype: str) -> list[dict[str, str]]:
    hubs: list[dict[str, str]] = []
    if any(sig in corpus_lower for sig in _AI_SIGNALS):
        hubs.append({
            "service_id": "ai-center-service",
            "mode": "REAL_IMPLEMENTATION",
            "client_api": "lifeline-clients/ai-center-api",
            "rule": "CALL-BOUNDARY-AI",
        })
    if any(sig in corpus_lower for sig in _IOT_SIGNALS):
        hubs.append({
            "service_id": "iot-center-service",
            "mode": "PROXY_ADAPTER",
            "client_api": "lifeline-clients/iot-center-api",
            "rule": "CALL-BOUNDARY-IOT",
        })
    if any(sig in corpus_lower for sig in _VIDEO_SIGNALS):
        hubs.append({
            "service_id": "video-center-service",
            "mode": "PROXY_ADAPTER",
            "client_api": "lifeline-clients/video-center-api",
            "rule": "CALL-BOUNDARY-VIDEO",
        })
    if any(sig in corpus_lower for sig in _DATA_SIGNALS):
        hubs.append({
            "service_id": "data-center-service",
            "mode": "PROXY_ADAPTER",
            "client_api": "lifeline-clients/data-center-api",
            "rule": "CALL-BOUNDARY-DATA",
        })
    if page_archetype == "GIS_MAP":
        hubs.append({
            "service_id": "spatial-catalog-service",
            "mode": "REAL_IMPLEMENTATION",
            "client_api": "lifeline-clients/spatial-catalog-api",
            "rule": "SPATIAL-CGCS2000",
        })
    return hubs


def _extract_entities(upstream_context: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entities: list[dict[str, Any]] = []
    seen_obj_ids: set[str] = set()
    for ctx in upstream_context:
        if not isinstance(ctx, dict):
            continue
        artifact = ctx.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        obj_model = artifact.get("object_model", {})
        if not isinstance(obj_model, dict):
            continue
        for obj in obj_model.get("objects", []):
            if not isinstance(obj, dict):
                continue
            oid = str(obj.get("object_id") or obj.get("name") or "").strip()
            if not oid or oid in seen_obj_ids:
                continue
            seen_obj_ids.add(oid)
            fields: list[dict[str, Any]] = []
            for attr in obj.get("attributes", []):
                if not isinstance(attr, dict):
                    continue
                st = attr.get("semantic_type")
                if isinstance(st, dict):
                    st = st.get("base_type") or st.get("type") or "STRING"
                field_entry: dict[str, Any] = {
                    "field_id": attr.get("attribute_id") or attr.get("id") or "",
                    "name": str(attr.get("name") or "").strip(),
                    "type": str(st or "STRING"),
                }
                if attr.get("required") is not None:
                    field_entry["required"] = bool(attr.get("required"))
                if attr.get("value_domain_id"):
                    field_entry["value_domain_id"] = attr["value_domain_id"]
                if field_entry["name"]:
                    fields.append(field_entry)
            entities.append({
                "object_id": oid,
                "name": str(obj.get("name") or oid),
                "fields": fields,
            })
    return entities


def _collect_manifest_by_kind(upstream_context: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    by_kind: dict[str, list[dict[str, str]]] = {}
    seen: set[tuple[str, str]] = set()
    for ctx in upstream_context:
        if not isinstance(ctx, dict):
            continue
        artifact = ctx.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        manifest = artifact.get("semantic_manifest", {})
        if not isinstance(manifest, dict):
            continue
        for el in manifest.get("elements", []):
            if not isinstance(el, dict):
                continue
            kind = str(el.get("kind") or "").strip()
            eid = str(el.get("id") or "").strip()
            name = str(el.get("name") or "").strip()
            if not kind or not eid or (kind, eid) in seen:
                continue
            seen.add((kind, eid))
            by_kind.setdefault(kind, []).append({"id": eid, "name": name})
    return by_kind


def compile_l4_code_spec_card(
    skill_root: Path,
    stage: str,
    unit_id: str,
    upstream_context: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically compile a compact, machine-readable L4 implementation contract card.

    This prevents lightweight models (e.g. Flash) from drifting across 200KB+ prose documents
    or copying unrelated templates from other L4 pages in multi-L4 repositories.
    """
    slug = unit_id_to_slug(unit_id)
    by_kind = _collect_manifest_by_kind(upstream_context)
    entities = _extract_entities(upstream_context)

    corpus_parts: list[str] = []
    for ctx in upstream_context:
        if not isinstance(ctx, dict):
            continue
        artifact = ctx.get("artifact", {})
        if not isinstance(artifact, dict):
            continue
        doc = artifact.get("document")
        if isinstance(doc, str) and doc:
            corpus_parts.append(doc[:12000])
        for el in artifact.get("semantic_manifest", {}).get("elements", []):
            if isinstance(el, dict) and el.get("name"):
                corpus_parts.append(str(el["name"]))
    corpus_lower = "\n".join(corpus_parts).lower()

    page_archetype = _detect_page_archetype(corpus_lower)
    required_hubs = _detect_required_capability_hubs(corpus_lower, page_archetype)

    # Fallback field list from FIELD elements if object_model was not projected
    field_elements = by_kind.get("FIELD", [])
    required_field_names: list[str] = []
    for ent in entities:
        for f in ent.get("fields", []):
            if f["name"] and f["name"] not in required_field_names:
                required_field_names.append(f["name"])
    for fel in field_elements:
        if fel["name"] and fel["name"] not in required_field_names:
            required_field_names.append(fel["name"])

    topology = load_service_topology(skill_root)
    tech = topology.get("technology_baseline", {})
    isolation = topology.get("l4_plugin_isolation", {})

    plugin_root = (
        f"src/modules/{slug}"
        if stage == "web-frontend-code"
        else f"modules/{slug}"
    )

    card: dict[str, Any] = {
        "schema_version": 1,
        "card_type": "L4_CODE_SPEC_CARD_V1",
        "stage": stage,
        "unit_id": unit_id,
        "l4_slug": slug,
        "plugin_module_root": plugin_root,
        "page_archetype": page_archetype,
        "entity_contract": {
            "objects": entities,
            "required_field_names": required_field_names[:40],
        },
        "api_contract": {
            "apis": by_kind.get("API", []),
            "errors": by_kind.get("ERR", []),
            "rules": by_kind.get("RULE", []),
        },
        "action_contract": {
            "pages": by_kind.get("PAGE", []),
            "controls": by_kind.get("CONTROL", []),
            "buttons": by_kind.get("BUTTON", []),
            "actions": by_kind.get("ACT", []),
        },
        "required_capability_hubs": required_hubs,
        "isolation_rules": {
            "exclusive_module_root": plugin_root,
            "forbid_cross_l4_template_copy": True,
            "forbid_global_shell_mutation": stage == "web-frontend-code",
            "frontend_route_autodiscovery": isolation.get(
                "frontend_route_autodiscovery",
                "import.meta.glob('../modules/*/route.ts', { eager: true })",
            ),
            "guidance": (
                "Implement strictly from this L4 card and scoped upstream_semantic_packet. "
                "Never copy entity fields, forms, or CRUD templates from other L4 pages in the repository."
            ),
        },
    }

    if stage in {"spring-cloud-code", "fullstack-integration"} and topology:
        card["backend_architecture_binding"] = {
            "architecture_id": topology.get("architecture_id"),
            "java_version": tech.get("java_version", "17"),
            "spring_boot_version": tech.get("spring_boot_version", "3.2.0"),
            "spring_cloud_version": tech.get("spring_cloud_version", "2023.0.0"),
            "registry_and_config": tech.get("registry_and_config", "Nacos (Spring Cloud Alibaba)"),
            "orm": tech.get("orm", "MyBatis-Plus"),
            "migration": tech.get("migration", "Flyway"),
            "database": tech.get("database", "PostgreSQL 17 + PostGIS 3.5"),
            "spatial_crs": tech.get("spatial_crs", "CGCS2000 (EPSG:4490)"),
            "ddd_layers": ["interfaces", "application", "domain", "infrastructure"],
            "mandatory_call_boundaries": [
                {
                    "rule_id": item.get("rule_id"),
                    "target": item.get("required_target_service"),
                    "client": item.get("required_client_module"),
                }
                for item in topology.get("mandatory_call_boundaries", [])
                if isinstance(item, dict)
            ],
            "proxy_only_services": [
                svc.get("service_id")
                for svc in topology.get("services", [])
                if isinstance(svc, dict) and svc.get("implementation_mode") == "PROXY_ADAPTER"
            ],
        }

    return card


def render_playwright_contract_spec(spec_card: dict[str, Any]) -> str:
    """Render an independent black-box Playwright E2E verification spec from an L4 spec card."""
    unit_id = spec_card.get("unit_id", "L4-UNIT")
    slug = spec_card.get("l4_slug", unit_id_to_slug(unit_id))
    archetype = spec_card.get("page_archetype", "STANDARD_CRUD")
    fields = spec_card.get("entity_contract", {}).get("required_field_names", [])[:6]
    fields_json = json.dumps(fields, ensure_ascii=False)
    gis_check = ""
    if archetype == "GIS_MAP":
        gis_check = """
  test('renders interactive GIS map container with non-zero geometry', async ({ page }) => {
    await page.goto(ROUTE_PATH);
    const mapEl = page.locator('.leaflet-container, .ol-viewport, [data-testid="gis-map"], canvas').first();
    await expect(mapEl).toBeVisible();
    const box = await mapEl.boundingBox();
    expect(box && box.width > 200 && box.height > 200).toBeTruthy();
  });
"""
    return f"""import {{ test, expect }} from '@playwright/test';

// Auto-generated independent black-box contract test for {unit_id} ({archetype}).
// Runtime owns this contract test; implementation Agents must satisfy it without weakening assertions.
const ROUTE_PATH = process.env.PTC_L4_ROUTE || '/modules/{slug}';
const EXPECTED_FIELDS: string[] = {fields_json};

test.describe('{unit_id} Contract Verification', () => {{
  test('mounts cleanly with zero console/page errors and zero internal code leaks', async ({{ page }}) => {{
    const errors: string[] = [];
    page.on('console', (msg) => {{ if (msg.type() === 'error') errors.push(msg.text()); }});
    page.on('pageerror', (err) => errors.push(String(err)));
    await page.goto(ROUTE_PATH);
    await page.waitForLoadState('networkidle');
    expect(errors).toEqual([]);
    const bodyText = await page.locator('body').innerText();
    expect(bodyText).not.toMatch(/\\(L4-[A-Z0-9-]+|SYN-[A-Z0-9-]+|CONDITIONAL_STUB|syntheticMetadata/);
    for (const fieldLabel of EXPECTED_FIELDS) {{
      if (fieldLabel.length >= 2) {{
        await expect(page.locator('body')).toContainText(fieldLabel);
      }}
    }}
  }});

  test('filter and reset actions trigger real query lifecycle', async ({{ page }}) => {{
    await page.goto(ROUTE_PATH);
    const searchBtn = page.getByRole('button', {{ name: /查询|搜索|筛选/ }}).first();
    if (await searchBtn.count() > 0) {{
      const [req] = await Promise.all([
        page.waitForRequest((r) => r.url().includes('/api/') && r.method() === 'GET'),
        searchBtn.click(),
      ]);
      expect(req.url()).toContain('/api/');
    }}
    const resetBtn = page.getByRole('button', {{ name: /重置/ }}).first();
    if (await resetBtn.count() > 0) {{
      await resetBtn.click();
    }}
  }});

  test('create dialog opens with domain form controls', async ({{ page }}) => {{
    await page.goto(ROUTE_PATH);
    const createBtn = page.getByRole('button', {{ name: /新增|新建|创建|登记/ }}).first();
    if (await createBtn.count() > 0) {{
      await createBtn.click();
      const dialog = page.locator('.el-dialog, [role="dialog"]').first();
      await expect(dialog).toBeVisible();
    }}
  }});{gis_check}
}});
"""
