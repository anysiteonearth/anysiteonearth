from scale.model_runtime import LearnedRoadModel
import json
import os
import sys
from types import SimpleNamespace


class FakeModel:
    classes_ = ["not_passable", "passable"]

    def __init__(self, probability):
        self.probability = probability

    def predict_proba(self, rows):
        assert len(rows[0]) == 8
        return [[1 - self.probability, self.probability]]


def test_reviewed_model_blends_with_interpretable_baseline():
    runtime = LearnedRoadModel(None)
    runtime.version = "yangshi_field_v2"
    runtime.models = {
        "hiking": FakeModel(.9), "gravel_bike": FakeModel(.8),
        "passenger_car": FakeModel(.2), "four_wheel_drive": FakeModel(.6),
    }
    feature = {"properties": {
        "grade_mean": .02, "grade_max": .08, "ruggedness": 1.2, "ndvi": .5,
        "ndwi": .02, "bare_soil_index": .06, "wetness_risk": .3,
        "continuity_score": .75, "hiking_score": .7, "gravel_bike_score": .6,
        "passenger_car_score": .5, "four_wheel_drive_score": .55,
        "explanations": [],
    }}
    runtime.apply(feature)
    props = feature["properties"]
    assert props["hiking_score"] == .84
    assert props["passenger_car_score"] == .29
    assert props["baseline_scores"]["hiking_score"] == .7
    assert props["model_version"] == "yangshi_field_v2"


def test_runtime_reloads_when_current_symlink_changes_even_with_same_mtime(tmp_path, monkeypatch):
    registry = tmp_path / "models"
    registry.mkdir()
    for version in ("field-v2", "field-v3"):
        candidate = registry / version
        candidate.mkdir()
        manifest = candidate / "manifest.json"
        manifest.write_text(json.dumps({"version": version, "production_eligible": True}),
                            encoding="utf-8")
        os.utime(manifest, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
            (candidate / f"{activity}_label.joblib").write_bytes(b"model")
    monkeypatch.setitem(sys.modules, "joblib", SimpleNamespace(load=lambda _: FakeModel(.8)))
    current = registry / "current"
    current.symlink_to(registry / "field-v3", target_is_directory=True)
    runtime = LearnedRoadModel(current)
    assert runtime.version == "field-v3"
    replacement = registry / ".current.next"
    replacement.symlink_to(registry / "field-v2", target_is_directory=True)
    replacement.replace(current)
    runtime.refresh()
    assert runtime.version == "field-v2"
