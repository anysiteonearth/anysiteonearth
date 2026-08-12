"""Turn reviewed map observations into reproducible model-training rows."""

from __future__ import annotations

import hashlib
import csv
import io
from typing import Any


FEATURES = [
    "grade_mean", "grade_max", "ruggedness", "ndvi", "ndwi", "bare_soil_index",
    "wetness_risk", "continuity_score",
]
ACTIVITIES = ["hiking", "gravel_bike", "passenger_car", "four_wheel_drive"]
SPLIT_MINIMUMS = {"train": 300, "validation": 100, "test": 100}
TARGET_SPLIT_MINIMUMS = {"train": 100, "validation": 30, "test": 30}


def approved_learning_csv(feedbacks: list[dict[str, Any]]) -> str:
    """Serialize only independently approved samples for reproducible training."""
    fields = ["target_id", "observed_at", "split", "geometry_cell", *FEATURES,
              *(f"{activity}_label" for activity in ACTIVITIES)]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for sample in approved_learning_samples(feedbacks):
        writer.writerow(sample)
    return output.getvalue()


def approved_learning_samples(feedbacks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one canonical row per map target so repeat reports cannot inflate gates."""
    samples: dict[str, dict[str, Any]] = {}
    for item in feedbacks:
        sample = item.get("learning_sample")
        if (item.get("review_state") == "approved" and sample
                and sample.get("review_state") == "approved"):
            key = str(sample.get("target_id") or sample.get("geometry_cell") or len(samples))
            samples[key] = sample
    return list(samples.values())


def spatial_split(geometry: dict[str, Any]) -> str:
    """Keep nearby edits in one split to reduce geographic leakage."""
    coordinates = geometry.get("coordinates") or []
    if not coordinates:
        return "train"
    lng = sum(float(point[0]) for point in coordinates) / len(coordinates)
    lat = sum(float(point[1]) for point in coordinates) / len(coordinates)
    cell = f"{lng:.2f}:{lat:.2f}"
    bucket = int(hashlib.sha256(cell.encode()).hexdigest()[:8], 16) % 10
    return "test" if bucket == 0 else "validation" if bucket == 1 else "train"


def build_learning_sample(target: dict[str, Any], feedback: dict[str, Any]) -> dict[str, Any] | None:
    """Build a pending-review label without treating omitted answers as negatives."""
    properties = target.get("properties", {})
    if "source_highway" not in properties or feedback.get("exists") is False:
        return None
    passable = set(feedback.get("passable_by") or [])
    blocked = set(feedback.get("not_passable_by") or [])
    if passable & blocked or not (passable or blocked):
        return None
    geometry = feedback.get("correction_geometry") or target.get("geometry") or {}
    sample = {
        "target_id": str(target.get("id")),
        "observed_at": str(feedback.get("observed_at")),
        "split": spatial_split(geometry),
        "review_state": "pending_independent_review",
        "geometry_cell": spatial_cell(geometry),
    }
    for feature in FEATURES:
        sample[feature] = properties.get(feature)
    for activity in ACTIVITIES:
        sample[f"{activity}_label"] = (
            "passable" if activity in passable else "not_passable" if activity in blocked else "unknown"
        )
    return sample


def spatial_cell(geometry: dict[str, Any]) -> str:
    coordinates = geometry.get("coordinates") or []
    if not coordinates:
        return "unknown"
    lng = sum(float(point[0]) for point in coordinates) / len(coordinates)
    lat = sum(float(point[1]) for point in coordinates) / len(coordinates)
    return f"{lng:.2f}:{lat:.2f}"


def learning_readiness(feedbacks: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize reviewed-label gaps using the exact training release gates."""
    samples = approved_learning_samples(feedbacks)
    split_counts = {split: sum(sample.get("split") == split for sample in samples)
                    for split in SPLIT_MINIMUMS}
    overall = {split: {"current": split_counts[split], "required": required,
                       "met": split_counts[split] >= required}
               for split, required in SPLIT_MINIMUMS.items()}
    targets = {}
    for activity in ACTIVITIES:
        label = f"{activity}_label"
        counts = {split: sum(sample.get("split") == split and sample.get(label) in {
            "passable", "not_passable"} for sample in samples) for split in TARGET_SPLIT_MINIMUMS}
        classes = {split: {value: sum(sample.get("split") == split and sample.get(label) == value
                                      for sample in samples)
                           for value in ("passable", "not_passable")}
                   for split in TARGET_SPLIT_MINIMUMS}
        split_status = {split: {"current": counts[split], "required": required,
                                "met": counts[split] >= required}
                        for split, required in TARGET_SPLIT_MINIMUMS.items()}
        class_balance_met = all(classes[split]["passable"] > 0
                                and classes[split]["not_passable"] > 0
                                for split in ("train", "test"))
        targets[activity] = {"splits": split_status, "classes": classes,
                             "class_balance_met": class_balance_met,
                             "ready": all(item["met"] for item in split_status.values())
                                      and class_balance_met}
    return {"approved_sample_count": len(samples), "overall_splits": overall,
            "targets": targets, "production_training_ready":
                all(item["met"] for item in overall.values())
                and all(item["ready"] for item in targets.values()),
            "frozen_test_macro_f1_required": 0.70}
