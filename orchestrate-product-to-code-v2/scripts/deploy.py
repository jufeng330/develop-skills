#!/usr/bin/env python3
"""Atomically deploy this v2 skill and verify every deployed file."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.name != ".deployment-manifest.json"
        and not path.name.endswith(".pyc")
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    destination = args.destination.resolve()
    if destination.name != "orchestrate-product-to-code-v2":
        raise SystemExit(f"WRONG_DEPLOYMENT_TARGET:{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_manifest = files(SKILL_ROOT)
    staging = Path(tempfile.mkdtemp(prefix=".orchestrate-product-to-code-v2.", dir=destination.parent))
    backup = destination.parent / f".{destination.name}.previous"
    try:
        shutil.copytree(
            SKILL_ROOT,
            staging,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".deployment-manifest.json"),
        )
        if files(staging) != source_manifest:
            raise RuntimeError("STAGING_MANIFEST_MISMATCH")
        manifest = {
            "schema_version": 1,
            "skill": "orchestrate-product-to-code-v2",
            "source_root": str(SKILL_ROOT),
            "destination_root": str(destination),
            "files": source_manifest,
        }
        (staging / ".deployment-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if backup.exists():
            shutil.rmtree(backup)
        if destination.exists():
            os.replace(destination, backup)
        os.replace(staging, destination)
        if files(destination) != source_manifest:
            raise RuntimeError("DEPLOYED_MANIFEST_MISMATCH")
        if backup.exists():
            shutil.rmtree(backup)
    except Exception:
        if not destination.exists() and backup.exists():
            os.replace(backup, destination)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    print(json.dumps({"status": "PASS", "destination": str(destination), "file_count": len(source_manifest)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
