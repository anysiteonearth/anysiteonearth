from uuid import UUID, uuid4

import pytest

from scale.field_missions import build_field_mission, feedback_from_mission_feature


def source_result():
    return {"layers": {"roads": {"type": "FeatureCollection", "features": [{
        "type": "Feature", "id": "road:1",
        "geometry": {"type": "LineString", "coordinates": [[111.8, 27.5], [111.81, 27.51]]},
        "properties": {"gravel_bike_score": .5, "confidence": .2, "wetness_risk": .6,
                       "transport_obstacle_risk": 0, "observation_state": "observed"},
    }]}}}


def test_mission_ids_are_valid_and_unfilled_tasks_are_skipped():
    analysis_id = uuid4()
    mission = build_field_mission(source_result(), analysis_id, "gravel_bike")
    assert mission["metadata"]["schema"] == "scale_field_mission_v1"
    assert mission["metadata"]["source_model_version"] == "unknown"
    UUID(mission["metadata"]["mission_id"])
    feature = mission["features"][0]
    UUID(feature["properties"]["field_client_event_id"])
    assert feature["properties"]["field_base_revision"] == 0
    assert feedback_from_mission_feature(
        feature, analysis_id, mission["metadata"]["mission_id"]) is None


def test_completed_mission_rejects_ambiguous_activity_answers():
    analysis_id = uuid4()
    mission = build_field_mission(source_result(), analysis_id, "gravel_bike")
    feature = mission["features"][0]
    feature["properties"].update({
        "field_observed": True, "field_observer_id": "collector-a",
        "field_gravel_bike": "maybe",
    })
    with pytest.raises(ValueError, match="must be unknown"):
        feedback_from_mission_feature(feature, analysis_id, mission["metadata"]["mission_id"])
