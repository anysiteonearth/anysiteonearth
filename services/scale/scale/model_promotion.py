"""Validate and atomically promote a trained model candidate."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path


TARGETS = ["hiking", "gravel_bike", "passenger_car", "four_wheel_drive"]
BASELINE_VERSION = "baseline_rules_v1.1"
VERSION_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,79}")


def validate_version(version: str) -> str:
    if not VERSION_PATTERN.fullmatch(version):
        raise ValueError("Model version contains unsupported characters")
    return version


def inspect_candidate(registry: Path, version: str) -> dict:
    validate_version(version)
    registry = registry.resolve()
    candidate = (registry / version).resolve()
    if candidate.parent != registry:
        raise ValueError("Model version must be a direct child of the registry")
    manifest_path = candidate / "manifest.json"
    if not candidate.is_dir() or not manifest_path.is_file():
        raise ValueError(f"Model version is incomplete: {candidate}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != version or not manifest.get("production_eligible"):
        raise ValueError("Manifest version or production eligibility gate failed")
    missing = [name for name in TARGETS if not (candidate / f"{name}_label.joblib").is_file()]
    if missing:
        raise ValueError(f"Model files are missing: {missing}")
    return manifest


def active_version(registry: Path) -> str | None:
    current = registry / "current"
    try:
        return str(json.loads((current / "manifest.json").read_text(encoding="utf-8"))["version"])
    except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError):
        return None


def list_candidates(registry: Path) -> list[dict]:
    active = active_version(registry)
    values = [{"version": BASELINE_VERSION, "active": active is None,
               "kind": "interpretable_baseline", "metrics": {}}]
    if not registry.is_dir():
        return values
    for candidate in registry.iterdir():
        if not candidate.is_dir() or candidate.name.startswith(".") or candidate.name == "current":
            continue
        try:
            manifest = inspect_candidate(registry, candidate.name)
        except ValueError:
            continue
        values.append({**manifest, "active": manifest.get("version") == active})
    return sorted(values, key=lambda item: str(item.get("trained_at", "")), reverse=True)


def inspect_activation_target(registry: Path, version: str) -> dict:
    if version == BASELINE_VERSION:
        return {"version": version, "production_eligible": True, "metrics": {},
                "kind": "interpretable_baseline"}
    return inspect_candidate(registry, version)


def activate(registry: Path, version: str) -> dict:
    if version == BASELINE_VERSION:
        manifest = inspect_activation_target(registry, version)
        (registry / "current").unlink(missing_ok=True)
        return manifest
    return promote(registry, version)


def promote(registry: Path, version: str) -> dict:
    registry.mkdir(parents=True, exist_ok=True)
    manifest = inspect_candidate(registry, version)
    registry = registry.resolve()
    candidate = (registry / version).resolve()
    temporary = registry / ".current.next"
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(candidate, target_is_directory=True)
    os.replace(temporary, registry / "current")
    return manifest
