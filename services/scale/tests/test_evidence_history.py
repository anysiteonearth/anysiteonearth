import json

from scale.evidence_history import public_target_history


def target():
    return {"type": "Feature", "id": "road:1",
            "geometry": {"type": "LineString", "coordinates": [[111.8, 27.5], [111.81, 27.51]]},
            "properties": {"model_version": "scale_v1.2", "verification_state": "verified",
                           "evidence_ledger_summary": {"approved_count": 1, "pending_count": 0,
                                                       "rejected_count": 0, "conflict_count": 0,
                                                       "canonical_source": "approved_human_evidence"}}}


def feedback(note="private person name", reviewer="internal-reviewer"):
    return {"feedback_id": "feedback:1", "review_state": "approved",
            "observed_at": "2026-08-11T00:00:00Z", "exists": True,
            "surface_class": "gravel", "passable_by": ["gravel_bike"],
            "not_passable_by": [], "field_location": {"type": "Point",
                                                        "coordinates": [123.456789, 21.234567]},
            "location_accuracy_m": 4, "obstacle": "private gate owner",
            "note": note, "evidence_urls": ["https://private.example/photo"],
            "observer_id": "collector-secret", "reviewed_by": reviewer,
            "learning_sample": {"target_id": "road:1"}}


def test_public_history_exposes_audit_facts_not_private_evidence():
    trace = {"trace_id": "trace:1", "geometry": {"type": "LineString", "coordinates": [
        [123.456789, 21.234567], [123.456790, 21.234568]]},
             "mean_distance_m": 5, "coverage": .9, "observer_id": "gps-secret",
             "observed_at": "2026-08-11T01:00:00Z"}
    value = public_target_history(target(), [feedback()], [trace])
    serialized = json.dumps(value)
    assert value["world_revision"].startswith("sha256:")
    assert value["events"][1]["location_recorded"] is True
    assert value["events"][1]["attachment_count"] == 1
    assert value["events"][2]["independent_support_count"] == 1
    for private in ("private person name", "private gate owner", "private.example",
                    "collector-secret", "gps-secret", "123.456789"):
        assert private not in serialized


def test_world_revision_ignores_private_annotation_but_tracks_review_state():
    first = public_target_history(target(), [feedback()], [])
    private_change = public_target_history(target(), [feedback("different note", "other reviewer")], [])
    rejected = feedback()
    rejected["review_state"] = "rejected"
    state_change = public_target_history(target(), [rejected], [])
    assert first["world_revision"] == private_change["world_revision"]
    assert first["world_revision"] != state_change["world_revision"]
