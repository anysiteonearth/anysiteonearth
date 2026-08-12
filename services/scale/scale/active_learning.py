"""Rank geographically diverse road observations for efficient field collection."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


ACTIVITY_SCORES = {
    "hiking": "hiking_score", "gravel_bike": "gravel_bike_score",
    "passenger_car": "passenger_car_score", "four_wheel_drive": "four_wheel_drive_score",
}


def learning_tasks(result: dict[str, Any], activity: str, limit: int = 50) -> dict[str, Any]:
    score_key = ACTIVITY_SCORES[activity]
    roads = result.get("layers", {}).get("roads", {}).get("features", result.get("features", []))
    ranked = []
    for feature in roads:
        props = feature.get("properties", {})
        state = props.get("observation_state")
        if (props.get("human_revision") and state != "evidence_conflict") or state in {
            "human_supported", "verified", "rejected",
        }:
            continue
        score = float(props.get(score_key, 0.5))
        confidence = float(props.get("confidence", 0.5))
        decision_uncertainty = 1 - min(1.0, abs(score - 0.5) * 2)
        evidence_gap = 1 - confidence
        risk = max(float(props.get("wetness_risk", 0)),
                   float(props.get("transport_obstacle_risk", 0)))
        learned = props.get("learned_passability", {}).get(activity)
        baseline = props.get("baseline_scores", {}).get(score_key)
        disagreement = abs(float(learned) - float(baseline)) if (
            learned is not None and baseline is not None) else 0
        priority = round(min(1.0, decision_uncertainty * .4 + evidence_gap * .3
                             + risk * .15 + disagreement * .15), 3)
        reasons = []
        if decision_uncertainty >= .6:
            reasons.append("通行评分接近决策边界")
        if evidence_gap >= .45:
            reasons.append("模型证据置信度较低")
        if risk >= .55:
            reasons.append("湿润或障碍风险较高")
        if disagreement >= .25:
            reasons.append("学习模型与规则基线分歧较大")
        if state == "evidence_conflict":
            priority = max(priority, .95)
            reasons.insert(0, "已批准证据与新现场报告冲突")
        item = deepcopy(feature)
        item["properties"]["learning_priority"] = priority
        item["properties"]["learning_reasons"] = reasons or ["补充空间覆盖"]
        item["properties"]["learning_activity"] = activity
        ranked.append((priority, geometry_cell(feature.get("geometry", {})), item))
    ranked.sort(key=lambda value: (-value[0], str(value[2].get("id"))))
    selected, deferred, cells = [], [], set()
    for _, cell, feature in ranked:
        if cell not in cells:
            selected.append(feature); cells.add(cell)
        else:
            deferred.append(feature)
        if len(selected) == limit:
            break
    if len(selected) < limit:
        selected.extend(deferred[:limit - len(selected)])
    return {"type": "FeatureCollection", "features": selected, "metadata": {
        "activity": activity, "strategy": "uncertainty_risk_disagreement_spatial_diversity_v1",
        "eligible_count": len(ranked), "selected_count": len(selected),
    }}


def geometry_cell(geometry: dict[str, Any]) -> str:
    coordinates = geometry.get("coordinates") or []
    if not coordinates:
        return "unknown"
    lng = sum(float(point[0]) for point in coordinates) / len(coordinates)
    lat = sum(float(point[1]) for point in coordinates) / len(coordinates)
    return f"{lng:.2f}:{lat:.2f}"
