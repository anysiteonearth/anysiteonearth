from scale.learning import build_learning_sample, learning_readiness, spatial_split


def road():
    return {
        "type": "Feature", "id": "road:learning",
        "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
        "properties": {
            "source_highway": "track", "grade_mean": 0.04, "grade_max": 0.12,
            "ruggedness": 2.1, "ndvi": 0.51, "ndwi": 0.03, "bare_soil_index": 0.08,
            "wetness_risk": 0.42, "continuity_score": 0.75,
        },
    }


def test_learning_sample_keeps_unanswered_activities_unknown():
    sample = build_learning_sample(road(), {
        "passable_by": ["hiking"], "not_passable_by": ["passenger_car"],
        "observed_at": "2026-08-11T00:00:00Z",
    })
    assert sample is not None
    assert sample["hiking_label"] == "passable"
    assert sample["passenger_car_label"] == "not_passable"
    assert sample["gravel_bike_label"] == "unknown"
    assert sample["review_state"] == "pending_independent_review"


def test_learning_sample_requires_explicit_passability_and_road_features():
    assert build_learning_sample(road(), {"passable_by": [], "not_passable_by": []}) is None
    candidate = road()
    candidate["properties"].pop("source_highway")
    assert build_learning_sample(candidate, {"passable_by": ["hiking"]}) is None


def test_spatial_split_keeps_same_cell_together():
    one = {"coordinates": [[111.811, 27.581], [111.819, 27.589]]}
    two = {"coordinates": [[111.812, 27.582], [111.818, 27.588]]}
    assert spatial_split(one) == spatial_split(two)


def test_learning_readiness_reports_exact_split_and_class_gaps():
    feedbacks = []
    for split, count in (("train", 100), ("validation", 30), ("test", 30)):
        for index in range(count):
            sample = {"split": split, "review_state": "approved"}
            for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
                sample[f"{activity}_label"] = "passable" if index % 2 else "not_passable"
            feedbacks.append({"review_state": "approved", "learning_sample": sample})
    value = learning_readiness(feedbacks)
    assert value["approved_sample_count"] == 160
    assert value["targets"]["hiking"]["ready"] is True
    assert value["targets"]["gravel_bike"]["class_balance_met"] is True
    assert value["overall_splits"]["train"] == {"current": 100, "required": 300, "met": False}
    assert value["production_training_ready"] is False


def test_learning_readiness_does_not_count_repeat_reports_as_new_roads():
    sample = {"target_id": "road:repeat", "split": "train", "review_state": "approved",
              **{f"{activity}_label": "passable" for activity in (
                  "hiking", "gravel_bike", "passenger_car", "four_wheel_drive")}}
    value = learning_readiness([
        {"review_state": "approved", "learning_sample": sample},
        {"review_state": "approved", "learning_sample": dict(sample)},
    ])
    assert value["approved_sample_count"] == 1
