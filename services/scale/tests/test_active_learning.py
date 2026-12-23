from scale.active_learning import learning_tasks


def road(identifier, lng, score=.5, confidence=.4, wetness=.2, state="observed"):
    return {"type": "Feature", "id": identifier,
            "geometry": {"type": "LineString", "coordinates": [[lng, 27.58], [lng + .001, 27.581]]},
            "properties": {"gravel_bike_score": score, "confidence": confidence,
                           "wetness_risk": wetness, "transport_obstacle_risk": 0,
                           "observation_state": state}}


def test_tasks_prioritize_uncertainty_and_spatial_diversity():
    value = {"layers": {"roads": {"features": [
        road("same-cell-best", 111.801, .5, .2),
        road("same-cell-second", 111.802, .52, .25),
        road("different-cell", 111.851, .55, .35),
        road("certain", 111.901, .95, .9),
    ]}}}
    tasks = learning_tasks(value, "gravel_bike", 2)
    identifiers = [item["id"] for item in tasks["features"]]
    assert identifiers == ["same-cell-best", "different-cell"]
    assert tasks["features"][0]["properties"]["learning_priority"] > .65


def test_tasks_skip_already_human_observed_roads():
    observed = road("done", 111.8, state="human_supported")
    observed["properties"]["human_revision"] = 1
    tasks = learning_tasks({"features": [observed, road("todo", 111.85)]}, "gravel_bike")
    assert [item["id"] for item in tasks["features"]] == ["todo"]


def test_evidence_conflicts_return_to_top_of_sampling_queue():
    conflict = road("conflict", 111.8, score=.9, confidence=.9, state="evidence_conflict")
    conflict["properties"]["human_revision"] = 2
    tasks = learning_tasks({"features": [road("uncertain", 111.85), conflict]}, "gravel_bike")
    assert tasks["features"][0]["id"] == "conflict"
    assert tasks["features"][0]["properties"]["learning_priority"] == .95
    assert "证据" in tasks["features"][0]["properties"]["learning_reasons"][0]
