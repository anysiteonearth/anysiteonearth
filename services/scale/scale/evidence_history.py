"""Privacy-preserving target history and deterministic world revision identifiers."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .verification import gps_evidence_summary


def public_target_history(target: dict[str, Any], feedbacks: list[dict[str, Any]],
                          traces: list[dict[str, Any]]) -> dict[str, Any]:
    properties = target.get("properties", {})
    events: list[dict[str, Any]] = [{
        "kind": "model",
        "event_id": f"model:{target.get('id')}",
        "observed_at": None,
        "state": "model_baseline",
        "source": properties.get("model_version") or "rule_and_remote_sensing_baseline",
        "geometry_corrected": False,
    }]
    for item in feedbacks:
        adjudications = item.get("adjudication_history") or []
        last_decision = adjudications[-1].get("decision") if adjudications else None
        state = "superseded" if last_decision == "superseded" else item.get("review_state")
        events.append({
            "kind": "human_observation",
            "event_id": str(item.get("feedback_id")),
            "observed_at": str(item.get("observed_at")) if item.get("observed_at") else None,
            "state": state,
            "source": "offline_field_mission" if item.get("mission_id") else "map_editor",
            "source_model_version": item.get("source_model_version"),
            "mission_stale": bool(item.get("mission_stale")),
            "exists": item.get("exists"),
            "surface_class": item.get("surface_class"),
            "passable_by": item.get("passable_by") or [],
            "not_passable_by": item.get("not_passable_by") or [],
            "geometry_corrected": bool(item.get("correction_geometry")),
            "location_recorded": bool(item.get("field_location")),
            "location_accuracy_recorded": item.get("location_accuracy_m") is not None,
            "obstacle_recorded": bool(item.get("obstacle")),
            "attachment_count": len(item.get("evidence_urls") or []),
            "learning_eligible": bool(item.get("learning_sample")),
            "independently_reviewed": item.get("review_state") in {"approved", "rejected"},
        })
    gps_summary = gps_evidence_summary(traces)
    if traces:
        events.append({
            "kind": "gps_aggregate",
            "event_id": "gps:aggregate",
            "observed_at": gps_summary["last_observed_at"],
            "state": properties.get("verification_state"),
            "source": gps_summary["source"],
            "supporting_trace_count": gps_summary["supporting_trace_count"],
            "independent_support_count": gps_summary["independent_support_count"],
            "mean_distance_m": gps_summary["mean_distance_m"],
            "mean_coverage": gps_summary["mean_coverage"],
            "privacy": gps_summary["privacy"],
        })
    baseline = next((item.get("baseline_target_snapshot") for item in feedbacks
                     if item.get("baseline_target_snapshot")), target)
    revision_material = {
        "target_id": str(target.get("id")),
        "model_version": properties.get("model_version"),
        "model_target_hash": hashlib.sha256(json.dumps(
            baseline, sort_keys=True, separators=(",", ":"), default=str
        ).encode()).hexdigest(),
        "feedback": [{
            "id": str(item.get("feedback_id")), "state": item.get("review_state"),
            "payload_hash": _payload_hash(item),
        } for item in feedbacks],
        "gps": [_payload_hash(trace) for trace in traces],
    }
    revision = hashlib.sha256(json.dumps(
        revision_material, sort_keys=True, separators=(",", ":"), default=str
    ).encode()).hexdigest()
    return {
        "target_id": str(target.get("id")),
        "world_revision": f"sha256:{revision}",
        "ledger_version": "evidence_ledger_v1",
        "verification_state": properties.get("verification_state")
        or properties.get("observation_state"),
        "canonical_source": properties.get("evidence_ledger_summary", {}).get(
            "canonical_source", "model"),
        "summary": properties.get("evidence_ledger_summary") or {
            "approved_count": 0, "pending_count": 0, "rejected_count": 0,
            "conflict_count": 0, "canonical_source": "model",
        },
        "events": events,
    }


def _payload_hash(value: dict[str, Any]) -> str:
    private_material = {key: value.get(key) for key in (
        "feedback_id", "trace_id", "id", "observed_at", "review_state", "exists",
        "surface_class", "passable_by", "not_passable_by", "obstacle",
        "correction_geometry", "geometry", "mean_distance_m", "coverage",
        "verification_state", "revoked_at",
        "mission_id", "source_model_version", "mission_stale", "field_base_revision",
    )}
    return hashlib.sha256(json.dumps(
        private_material, sort_keys=True, separators=(",", ":"), default=str
    ).encode()).hexdigest()
