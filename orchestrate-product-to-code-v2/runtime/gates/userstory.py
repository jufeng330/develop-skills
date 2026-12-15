from typing import Any


def validate(artifact: dict[str, Any], profile: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"code": "STORY_TRACE_REQUIRED", "id": item.get("id")}
        for item in artifact.get("semantic_manifest", {}).get("elements", [])
        if item.get("kind") in {"US", "AC"} and not item.get("upstream_ids")
    ]
