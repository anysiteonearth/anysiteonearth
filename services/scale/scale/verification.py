from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from typing import Any

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, shape
from shapely.ops import transform


TO_METRIC = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True).transform


def match_trace(trace_geometry: dict[str, Any], target_geometry: dict[str, Any]) -> tuple[float, float]:
    trace = transform(TO_METRIC, shape(trace_geometry))
    target = transform(TO_METRIC, shape(target_geometry))
    if not isinstance(trace, LineString) or not isinstance(target, LineString):
        raise ValueError("GPS matching requires LineString geometries")
    sample_count = max(2, min(200, int(trace.length / 10) + 1))
    distances = [target.distance(trace.interpolate(index / (sample_count - 1), normalized=True))
                 for index in range(sample_count)]
    covered = target.intersection(trace.buffer(20)).length
    return float(np.mean(distances)), min(1.0, covered / max(target.length, 1))


def verification_state(mean_distance_m: float, coverage: float, supporting_traces: int) -> str:
    if mean_distance_m > 20 or coverage < 0.60:
        return "unmatched"
    return "verified" if supporting_traces >= 2 else "gps_supported"


def independent_support_count(traces: list[dict[str, Any]]) -> int:
    """Count named observers; all anonymous traces collectively count at most once."""
    named_observers = set()
    has_anonymous_support = False
    for trace in traces:
        if trace.get("mean_distance_m") is None or float(trace["mean_distance_m"]) > 20:
            continue
        if float(trace.get("coverage", 0)) < 0.60:
            continue
        observer = trace.get("observer_id")
        if observer and str(observer).strip():
            named_observers.add(str(observer).strip().casefold())
        else:
            has_anonymous_support = True
    return max(len(named_observers), int(has_anonymous_support))


def find_target(result: dict[str, Any], target_type: str, target_id: str) -> dict[str, Any] | None:
    layer = layer_for_target(target_type)
    return next((feature for feature in result.get("layers", {}).get(layer, {}).get("features", [])
                 if str(feature.get("id")) == target_id), None)


def layer_for_target(target_type: str) -> str:
    return {"road_segment": "roads", "candidate_corridor": "candidate_corridors",
            "scenic_loop": "scenic_loops"}[target_type]


def gps_evidence_summary(traces: list[dict[str, Any]]) -> dict[str, Any]:
    matched = [trace for trace in traces if trace.get("mean_distance_m") is not None
               and float(trace["mean_distance_m"]) <= 20 and float(trace.get("coverage", 0)) >= 0.60]
    dates = sorted(normalize_observed_at(trace["observed_at"])
                   for trace in matched if trace.get("observed_at"))
    return {
        "source": "private GPS trace aggregation",
        "supporting_trace_count": len(matched),
        "independent_support_count": independent_support_count(matched),
        "mean_distance_m": round(float(np.mean([float(trace["mean_distance_m"])
                                                 for trace in matched])), 2) if matched else None,
        "mean_coverage": round(float(np.mean([float(trace["coverage"])
                                               for trace in matched])), 3) if matched else 0,
        "first_observed_at": dates[0] if dates else None,
        "last_observed_at": dates[-1] if dates else None,
        "privacy": "aggregate_only; raw traces remain private by default",
    }


def normalize_observed_at(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).isoformat()
    except ValueError:
        return text


def recalculate_target(result: dict[str, Any], target_type: str, target_id: str,
                       traces: list[dict[str, Any]]) -> str:
    target = find_target(result, target_type, target_id)
    if target is None:
        raise ValueError("verification target does not exist in this analysis")
    support_count = independent_support_count(traces)
    fallback_state = "observed" if target_type == "road_segment" else "inferred_unverified"
    gps_state = "verified" if support_count >= 2 else "gps_supported" if support_count else fallback_state
    human_state = target["properties"].get("human_verification_state")
    if human_state == "verified":
        state = "verified"
    elif human_state == "rejected":
        state = "evidence_conflict" if support_count else "rejected"
    elif human_state == "human_disputed":
        state = "evidence_conflict" if support_count else "human_disputed"
    elif human_state == "human_supported":
        state = "verified" if support_count >= 2 else "human_supported"
    elif human_state == "evidence_conflict":
        state = "evidence_conflict"
    else:
        state = gps_state
    target["properties"]["verification_state"] = state
    target["properties"]["observation_state"] = state if human_state else (
        "verified" if state == "verified" else "observed" if target_type == "road_segment"
        else "inferred_unverified")
    target["properties"]["navigable"] = (
        state not in {"rejected", "evidence_conflict"}
        and (target_type == "road_segment" or state == "verified")
    )
    target["properties"]["gps_support_count"] = support_count
    target["properties"]["gps_evidence_summary"] = gps_evidence_summary(traces)
    target["properties"].setdefault(
        "inference_confidence", float(target["properties"].get("confidence", 0.25))
    )
    base = float(target["properties"]["inference_confidence"])
    confidence = min(0.95, base + support_count * 0.16)
    if state == "verified":
        confidence = max(0.9, confidence)
    elif state == "rejected":
        confidence = 0
    elif state == "evidence_conflict":
        confidence = min(0.35, confidence)
    elif state == "human_supported":
        confidence = max(0.72, confidence)
    target["properties"]["confidence"] = round(confidence, 3)
    evidence = [item for item in target["properties"].get("evidence", [])
                if item.get("source") != "private GPS trace aggregation"]
    if support_count:
        summary = target["properties"]["gps_evidence_summary"]
        evidence.append({"source": summary["source"], "observed_at": summary["last_observed_at"],
                         "native_resolution_m": None, "license": "private user contribution",
                         "quality": min(0.95, 0.55 + 0.18 * support_count)})
    target["properties"]["evidence"] = evidence
    return state


def apply_human_feedback(target: dict[str, Any], feedback: dict[str, Any],
                         feedback_id: str) -> tuple[int, str]:
    """Apply an auditable human correction without overwriting model provenance."""
    properties = target.setdefault("properties", {})
    is_public = feedback.get("visibility", "private") == "public"
    revision = int(properties.get("human_revision", 0)) + 1
    review_state = str(feedback.get("evidence_review_state") or feedback.get("review_state") or "pending")
    corrected = feedback.get("correction_geometry")
    if corrected:
        properties.setdefault("model_geometry", target.get("geometry"))
        target["geometry"] = corrected

    exists = feedback.get("exists")
    if exists is False:
        state = "rejected" if review_state == "approved" else "human_disputed"
        properties["verification_state"] = state
        properties["observation_state"] = state
        if review_state == "approved":
            properties["navigable"] = False
            properties["confidence"] = 0
    elif (exists is True or corrected or feedback.get("surface_class")
          or feedback.get("passable_by") or feedback.get("not_passable_by")):
        state = "verified" if review_state == "approved" else "human_supported"
        properties["verification_state"] = state
        properties["observation_state"] = state
        properties["navigable"] = bool(properties.get("source_highway")) or state == "verified"
        floor = 0.9 if state == "verified" else 0.72
        properties["confidence"] = max(floor, float(properties.get("confidence", 0)))
    else:
        state = str(properties.get("verification_state") or properties.get("observation_state") or "observed")

    if feedback.get("surface_class"):
        properties["surface_class"] = feedback["surface_class"]
    if feedback.get("passable_by"):
        properties["human_passable_by"] = feedback["passable_by"]
    if feedback.get("not_passable_by"):
        properties["human_not_passable_by"] = feedback["not_passable_by"]
    if feedback.get("obstacle") is not None:
        properties["human_obstacle"] = (feedback["obstacle"] or None) if is_public else (
            "private field obstacle reported" if feedback["obstacle"] else None)

    observation = {
        "feedback_id": feedback_id,
        "revision": revision,
        "observed_at": str(feedback.get("observed_at")),
        "visibility": feedback.get("visibility", "private"),
        "exists": exists,
        "surface_class": feedback.get("surface_class"),
        "passable_by": feedback.get("passable_by", []),
        "not_passable_by": feedback.get("not_passable_by", []),
        "obstacle": feedback.get("obstacle") if is_public else None,
        "obstacle_recorded": bool(feedback.get("obstacle")),
        "note": feedback.get("note") if is_public else None,
        "evidence_urls": feedback.get("evidence_urls", []) if is_public else [],
        "field_location": feedback.get("field_location") if is_public else None,
        "location_accuracy_m": feedback.get("location_accuracy_m") if is_public else None,
        "location_recorded": bool(feedback.get("field_location")),
        "geometry_corrected": bool(corrected),
        "review_state": review_state,
        "reviewed_by": feedback.get("reviewed_by") if review_state != "pending" else None,
        "privacy": "public contribution" if is_public else "aggregate_only; raw details remain private",
    }
    properties.setdefault("human_observations", []).append(observation)
    properties["human_revision"] = revision
    evidence = [item for item in properties.get("evidence", [])
                if item.get("feedback_id") != feedback_id]
    evidence.append({
        "source": "human field observation",
        "observed_at": str(feedback.get("observed_at")),
        "native_resolution_m": None,
        "license": f"{feedback.get('visibility', 'private')} user contribution",
        "quality": (0.9 if corrected or exists is not None else 0.75) if review_state == "approved"
                   else 0.55,
        "feedback_id": feedback_id,
        "review_state": review_state,
    })
    properties["evidence"] = evidence
    return revision, state


def rebuild_target_from_feedback(target: dict[str, Any], feedbacks: list[dict[str, Any]]) -> tuple[int, str]:
    """Replay reviewed evidence from an immutable model snapshot.

    Approved evidence is canonical. Pending evidence is provisional only while no
    approved observation exists; rejected evidence never mutates the world state.
    """
    baseline = next((item.get("baseline_target_snapshot") for item in feedbacks
                     if item.get("baseline_target_snapshot")), None)
    if baseline is None:
        baseline = deepcopy(target)
    target.clear()
    target.update(deepcopy(baseline))
    approved = [item for item in feedbacks if item.get("review_state") == "approved"]
    pending = [item for item in feedbacks if item.get("review_state") == "pending"]
    rejected = [item for item in feedbacks if item.get("review_state") == "rejected"]
    active = approved if approved else pending
    revision, state = 0, str(target.get("properties", {}).get(
        "verification_state") or target.get("properties", {}).get("observation_state") or "observed")
    for item in active:
        payload = {**item, "evidence_review_state": item.get("review_state", "pending")}
        revision, state = apply_human_feedback(target, payload, str(item["feedback_id"]))
    properties = target.setdefault("properties", {})
    conflict_count = sum(feedback_conflicts_with_target(target, item) for item in pending) if approved else 0
    if conflict_count:
        state = "evidence_conflict"
        properties["verification_state"] = state
        properties["observation_state"] = state
        properties["navigable"] = False
        properties["confidence"] = min(0.35, float(properties.get("confidence", 0.35)))
    properties["evidence_ledger_summary"] = {
        "approved_count": len(approved), "pending_count": len(pending),
        "rejected_count": len(rejected), "conflict_count": conflict_count,
        "canonical_source": "approved_human_evidence"
        if approved else "pending_human_evidence" if pending else "model",
    }
    properties["human_verification_state"] = state if active else None
    properties["pending_evidence_count"] = len(pending)
    properties["rejected_evidence_count"] = len(rejected)
    return revision, state


def feedback_conflicts_with_target(target: dict[str, Any], feedback: dict[str, Any]) -> int:
    properties = target.get("properties", {})
    if (feedback.get("exists") is False and properties.get("verification_state") in {
        "verified", "evidence_conflict",
    }):
        return 1
    supports_existence = (feedback.get("exists") is True or feedback.get("correction_geometry")
                          or feedback.get("surface_class") or feedback.get("passable_by")
                          or feedback.get("not_passable_by"))
    if supports_existence and properties.get("human_verification_state") == "rejected":
        return 1
    surface = feedback.get("surface_class")
    if surface and properties.get("surface_class") not in (None, "unknown", surface):
        return 1
    if set(feedback.get("not_passable_by") or []) & set(properties.get("human_passable_by") or []):
        return 1
    if set(feedback.get("passable_by") or []) & set(properties.get("human_not_passable_by") or []):
        return 1
    corrected = feedback.get("correction_geometry")
    if corrected and corrected != target.get("geometry"):
        return 1
    return 0
