from datetime import date
import json
from uuid import UUID

from fastapi.testclient import TestClient

from scale.api import app, get_repository, settings
from scale.schemas import AnalysisCreate
from scale.storage import MemoryRepository


def request_body():
    return {
        "bbox": {"west": 111.80, "south": 27.56, "east": 111.86, "north": 27.63},
        "activities": ["hiking", "gravel_bike"],
        "time_window": {"start": "2026-01-01", "end": date.today().isoformat()},
    }


def test_analysis_lifecycle_contract():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    with TestClient(app) as client:
        created = client.post("/v1/analyses", json=request_body())
        assert created.status_code == 202
        analysis_id = created.json()["analysis_id"]
        status = client.get(f"/v1/analyses/{analysis_id}")
        assert status.status_code == 200
        assert status.json()["status"] == "queued"
        pending = client.get(f"/v1/analyses/{analysis_id}/result")
        assert pending.status_code == 409
    app.dependency_overrides.clear()


def test_models_describe_limitations():
    with TestClient(app) as client:
        models = client.get("/v1/models")
    assert models.status_code == 200
    assert models.json()[0]["version"] == "scale_v1.2"
    assert models.json()[0]["limitations"]


def test_trip_twin_lifecycle_requires_completed_analysis():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    body = {
        "analysis_id": str(analysis["analysis_id"]),
        "route_geometry": {"type": "LineString", "coordinates": [
            [111.78, 27.59], [111.825, 27.61], [111.87, 27.59]]},
        "scenario": "mist", "camera_modes": ["aerial", "follow"],
    }
    with TestClient(app) as client:
        pending = client.post("/v1/twins", json=body)
        assert pending.status_code == 409
        repository.update_analysis(analysis["analysis_id"], status="completed", result={})
        accepted = client.post("/v1/twins", json=body)
        assert accepted.status_code == 202
        twin_id = accepted.json()["twin_id"]
        status = client.get(f"/v1/twins/{twin_id}")
        assert status.status_code == 200
        assert status.json()["status"] == "queued"
        assert status.json()["result"] is None
    app.dependency_overrides.clear()


def test_gps_verification_requires_two_named_independent_observers():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    geometry = {"type": "LineString", "coordinates": [[111.82, 27.59], [111.825, 27.59]]}
    candidate = {"type": "Feature", "id": "candidate:gps", "geometry": geometry,
                 "properties": {"confidence": .4, "verification_state": "inferred_unverified",
                                "observation_state": "inferred_unverified", "navigable": False,
                                "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {
        "candidate_corridors": {"type": "FeatureCollection", "features": [candidate]},
    })
    base = {"analysis_id": str(analysis["analysis_id"]), "target_type": "candidate_corridor",
            "target_id": "candidate:gps", "geometry": geometry, "visibility": "private"}
    shifted = {"type": "LineString", "coordinates": [[111.82001, 27.59001],
                                                        [111.82501, 27.59001]]}
    with TestClient(app) as client:
        first = client.post("/v1/gps-traces", json=base)
        second = client.post("/v1/gps-traces", json=base | {"geometry": shifted})
        named_one = client.post("/v1/gps-traces", json=base | {"observer_id": "collector-a"})
        named_two = client.post("/v1/gps-traces", json=base | {
            "geometry": shifted, "observer_id": "collector-b"})
    assert first.json()["verification_state"] == "gps_supported"
    assert second.json()["verification_state"] == "gps_supported"
    assert named_one.json()["verification_state"] == "gps_supported"
    assert named_two.json()["verification_state"] == "verified"
    updated = repository.get_layer(analysis["analysis_id"], "candidate_corridors")["features"][0]
    assert updated["properties"]["gps_support_count"] == 2
    app.dependency_overrides.clear()


def test_human_feedback_revises_geometry_and_result_layer():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {
        "type": "Feature", "id": "road:1",
        "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
        "properties": {"source_highway": "track", "confidence": 0.65, "observation_state": "observed",
                       "navigable": True, "surface_class": "unknown", "evidence": []},
    }
    roads = {"type": "FeatureCollection", "features": [road]}
    repository.update_analysis(analysis["analysis_id"], status="completed",
                               result={"type": "FeatureCollection", "features": [road], "metadata": {}})
    repository.save_layers(analysis["analysis_id"], {"roads": roads})
    corrected = [[111.811, 27.581], [111.819, 27.592], [111.823, 27.596]]
    with TestClient(app) as client:
        response = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:1", "exists": True, "surface_class": "gravel",
            "passable_by": ["hiking", "gravel_bike"], "obstacle": "张先生家门口的私锁",
            "note": "现场步行复核",
            "field_location": {"type": "Point", "coordinates": [111.817, 27.588]},
            "location_accuracy_m": 8.5,
            "correction_geometry": {"type": "LineString", "coordinates": corrected},
        })
        assert response.status_code == 202
        assert response.json()["revision"] == 1
        assert response.json()["verification_state"] == "human_supported"
        assert response.json()["learning_state"] == "pending_independent_review"
        result_value = client.get(f"/v1/analyses/{analysis['analysis_id']}/result").json()
    updated = result_value["features"][0]
    assert updated["geometry"]["coordinates"] == corrected
    assert updated["properties"]["model_geometry"] == road["geometry"]
    assert updated["properties"]["surface_class"] == "gravel"
    assert updated["properties"]["human_passable_by"] == ["hiking", "gravel_bike"]
    assert updated["properties"]["human_observations"][0]["note"] is None
    assert updated["properties"]["human_observations"][0]["obstacle"] is None
    assert updated["properties"]["human_observations"][0]["obstacle_recorded"] is True
    assert updated["properties"]["human_obstacle"] == "private field obstacle reported"
    assert updated["properties"]["human_observations"][0]["privacy"].startswith("aggregate_only")
    assert updated["properties"]["human_observations"][0]["field_location"] is None
    assert updated["properties"]["human_observations"][0]["location_recorded"] is True
    saved_feedback = next(iter(repository.feedback.values()))
    assert saved_feedback["field_location"]["coordinates"] == [111.817, 27.588]
    assert saved_feedback["obstacle"] == "张先生家门口的私锁"
    assert saved_feedback["learning_sample"]["hiking_label"] == "passable"
    assert saved_feedback["learning_sample"]["passenger_car_label"] == "unknown"
    assert saved_feedback["learning_sample"]["review_state"] == "pending_independent_review"
    app.dependency_overrides.clear()


def test_feedback_rejects_invalid_corrected_geometry():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    with TestClient(app) as client:
        response = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_id": "road:1",
            "correction_geometry": {"type": "Point", "coordinates": [111.8, 27.5]},
        })
    assert response.status_code == 422
    app.dependency_overrides.clear()


def test_rejected_evidence_rolls_map_back_to_model_snapshot(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    original = [[111.81, 27.58], [111.82, 27.59]]
    corrected = [[111.811, 27.581], [111.823, 27.596]]
    road = {"type": "Feature", "id": "road:rollback",
            "geometry": {"type": "LineString", "coordinates": original},
            "properties": {"source_highway": "track", "surface_class": "unknown",
                           "confidence": .6, "observation_state": "observed",
                           "navigable": True, "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]},
    })
    with TestClient(app) as client:
        submitted = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:rollback", "exists": True, "surface_class": "gravel",
            "correction_geometry": {"type": "LineString", "coordinates": corrected},
        })
        provisional = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
        reviewed = client.post(f"/v1/evidence/reviews/{submitted.json()['feedback_id']}",
                               headers={"X-Scale-Review-Token": "review-secret"},
                               json={"decision": "reject", "reviewer_id": "reviewer-a"})
    assert provisional["geometry"]["coordinates"] == corrected
    assert provisional["properties"]["verification_state"] == "human_supported"
    assert reviewed.status_code == 200
    restored = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
    assert restored["geometry"]["coordinates"] == original
    assert restored["properties"]["surface_class"] == "unknown"
    assert restored["properties"]["evidence_ledger_summary"] == {
        "approved_count": 0, "pending_count": 0, "rejected_count": 1,
        "conflict_count": 0, "canonical_source": "model",
    }
    app.dependency_overrides.clear()


def test_target_history_is_publicly_auditable_and_private_by_construction(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {"type": "Feature", "id": "road:history",
            "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
            "properties": {"source_highway": "track", "surface_class": "unknown",
                           "model_version": "scale_v1.2", "confidence": .6,
                           "observation_state": "observed", "navigable": True, "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]},
    })
    with TestClient(app) as client:
        submitted = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:history", "exists": True, "surface_class": "gravel",
            "obstacle": "李先生家的私人大门", "note": "电话 13800000000",
            "evidence_urls": ["https://private.example/photo"],
            "field_location": {"type": "Point", "coordinates": [111.815123, 27.585456]},
            "location_accuracy_m": 5,
        })
        history = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/targets/road_segment/road:history/history")
        before = history.json()["world_revision"]
        client.post(f"/v1/evidence/reviews/{submitted.json()['feedback_id']}",
                    headers={"X-Scale-Review-Token": "review-secret"},
                    json={"decision": "reject", "reviewer_id": "reviewer-a"})
        after = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/targets/road_segment/road:history/history")
    assert history.status_code == 200
    serialized = json.dumps(history.json(), ensure_ascii=False)
    assert history.json()["events"][1]["location_recorded"] is True
    assert history.json()["events"][1]["obstacle_recorded"] is True
    for private in ("李先生", "13800000000", "private.example", "111.815123", "27.585456"):
        assert private not in serialized
    assert after.json()["world_revision"] != before
    assert after.json()["events"][1]["state"] == "rejected"
    app.dependency_overrides.clear()


def test_approved_evidence_is_canonical_while_new_conflict_waits(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {"type": "Feature", "id": "road:canonical",
            "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
            "properties": {"source_highway": "track", "surface_class": "unknown",
                           "confidence": .6, "observation_state": "observed",
                           "navigable": True, "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]},
    })
    headers = {"X-Scale-Review-Token": "review-secret"}
    with TestClient(app) as client:
        first = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:canonical", "exists": True, "surface_class": "gravel",
        }).json()
        assert client.post(f"/v1/evidence/reviews/{first['feedback_id']}", headers=headers,
                           json={"decision": "approve", "reviewer_id": "reviewer-a"}).status_code == 200
        second = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:canonical", "exists": False, "note": "road removed",
        })
    canonical = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
    assert second.status_code == 202
    assert canonical["properties"]["surface_class"] == "gravel"
    assert canonical["properties"]["verification_state"] == "evidence_conflict"
    assert canonical["properties"]["navigable"] is False
    assert canonical["properties"]["pending_evidence_count"] == 1
    assert canonical["properties"]["evidence_ledger_summary"]["conflict_count"] == 1
    with TestClient(app) as client:
        unsafe = client.post(f"/v1/evidence/reviews/{second.json()['feedback_id']}", headers=headers,
                             json={"decision": "approve", "reviewer_id": "reviewer-b"})
        assert unsafe.status_code == 409
        assert unsafe.json()["code"] == "EVIDENCE_CONFLICT_REQUIRES_ADJUDICATION"
        safe = client.post(f"/v1/evidence/conflicts/{second.json()['feedback_id']}", headers=headers,
                           json={"decision": "keep_canonical", "reviewer_id": "reviewer-b",
                                 "note": "existing surveyed road remains authoritative"})
    assert safe.status_code == 200
    resolved = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
    assert resolved["properties"]["verification_state"] == "verified"
    assert resolved["properties"]["evidence_ledger_summary"]["conflict_count"] == 0
    with TestClient(app) as client:
        third = client.post("/v1/feedback", json={
            "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment",
            "target_id": "road:canonical", "exists": False, "note": "demolition independently confirmed",
        }).json()
        replacement = client.post(f"/v1/evidence/conflicts/{third['feedback_id']}", headers=headers,
                                  json={"decision": "accept_new", "reviewer_id": "senior-reviewer",
                                        "note": "new dated field evidence supersedes the older survey"})
    assert replacement.status_code == 200
    replaced = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
    assert replaced["properties"]["verification_state"] == "rejected"
    assert replaced["properties"]["navigable"] is False
    assert repository.get_feedback(UUID(first["feedback_id"]))["review_state"] == "rejected"
    assert repository.get_feedback(UUID(third["feedback_id"]))["review_state"] == "approved"
    app.dependency_overrides.clear()


def test_learning_tasks_endpoint_returns_ranked_unobserved_roads():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    roads = {"type": "FeatureCollection", "features": [{
        "type": "Feature", "id": "road:needs-field-check",
        "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
        "properties": {"gravel_bike_score": .51, "confidence": .2, "wetness_risk": .7,
                       "transport_obstacle_risk": .1, "observation_state": "observed"},
    }, {
        "type": "Feature", "id": "road:already-checked",
        "geometry": {"type": "LineString", "coordinates": [[111.84, 27.60], [111.85, 27.61]]},
        "properties": {"gravel_bike_score": .5, "confidence": .2, "wetness_risk": .7,
                       "transport_obstacle_risk": .1, "observation_state": "human_supported",
                       "human_revision": 1},
    }]}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {"roads": roads})
    with TestClient(app) as client:
        response = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/learning-tasks?activity=gravel_bike&limit=10")
        invalid = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/learning-tasks?activity=hovercraft")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["features"]] == ["road:needs-field-check"]
    assert response.json()["metadata"]["strategy"].startswith("uncertainty_risk_disagreement")
    assert invalid.status_code == 422
    app.dependency_overrides.clear()


def test_field_mission_round_trip_is_offline_safe_and_idempotent(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {
        "type": "Feature", "id": "road:offline-check",
        "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
        "properties": {"source_highway": "track", "surface_class": "unknown",
                       "gravel_bike_score": .5, "confidence": .2, "wetness_risk": .7,
                       "transport_obstacle_risk": .1, "observation_state": "observed",
                       "evidence": [], "explanations": []},
    }
    repository.update_analysis(analysis["analysis_id"], status="completed", result={
        "metadata": {"model_version": "yangshi-field-v2", "processing_version": "scale-1.6"}})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]},
    })
    with TestClient(app) as client:
        exported = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/field-mission.geojson?activity=gravel_bike")
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("application/geo+json")
        mission = exported.json()
        assert mission["metadata"]["source_model_version"] == "yangshi-field-v2"
        fields = mission["features"][0]["properties"]
        fields.update({
            "field_observed": True, "field_observer_id": "collector-a",
            "field_exists": True, "field_surface_class": "gravel",
            "field_gravel_bike": "passable", "field_location_lon": 111.815,
            "field_location_lat": 27.585, "field_location_accuracy_m": 7,
            "field_observed_at": "2026-08-11T08:00:00+08:00",
        })
        first = client.post("/v1/field-missions/import", json=mission)
        repeated = client.post("/v1/field-missions/import", json=mission)
        feedback_id = first.json()["results"][0]["feedback_id"]
        self_review = client.post(f"/v1/learning/reviews/{feedback_id}",
                                  headers={"X-Scale-Review-Token": "review-secret"},
                                  json={"decision": "approve", "reviewer_id": "collector-a"})
        independent_review = client.post(f"/v1/learning/reviews/{feedback_id}",
                                         headers={"X-Scale-Review-Token": "review-secret"},
                                         json={"decision": "approve", "reviewer_id": "reviewer-b"})
    assert first.status_code == 200
    assert first.json()["accepted_count"] == 1
    assert first.json()["results"][0]["mission_stale"] is False
    assert repeated.status_code == 200
    assert repeated.json()["duplicate_count"] == 1
    assert self_review.status_code == 409
    assert self_review.json()["code"] == "REVIEWER_NOT_INDEPENDENT"
    assert independent_review.status_code == 200
    assert len(repository.feedback) == 1
    saved = next(iter(repository.feedback.values()))
    assert saved["observer_id"] == "collector-a"
    assert saved["source_model_version"] == "yangshi-field-v2"
    assert saved["mission_stale"] is False
    assert saved["field_location"]["coordinates"] == [111.815, 27.585]
    assert saved["learning_sample"]["gravel_bike_label"] == "passable"
    updated = repository.get_layer(analysis["analysis_id"], "roads")["features"][0]
    assert updated["properties"]["surface_class"] == "gravel"
    assert updated["properties"]["human_observations"][0]["field_location"] is None
    app.dependency_overrides.clear()


def test_offline_mission_marks_revision_drift_without_discarding_observation():
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {"type": "Feature", "id": "road:stale-mission",
            "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
            "properties": {"source_highway": "track", "gravel_bike_score": .5,
                           "confidence": .2, "wetness_risk": .7,
                           "transport_obstacle_risk": .1, "observation_state": "observed",
                           "human_revision": 0, "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={
        "metadata": {"model_version": "field-v2", "processing_version": "scale-1.6"}})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]}})
    with TestClient(app) as client:
        mission = client.get(
            f"/v1/analyses/{analysis['analysis_id']}/field-mission.geojson").json()
        mission["features"][0]["properties"].update({
            "field_observed": True, "field_observer_id": "collector-a",
            "field_observed_at": "2026-08-12T08:00:00+08:00",
            "field_gravel_bike": "passable",
        })
        changed = dict(road)
        changed["properties"] = dict(road["properties"], human_revision=1)
        repository.save_layers(analysis["analysis_id"], {
            "roads": {"type": "FeatureCollection", "features": [changed]}})
        imported = client.post("/v1/field-missions/import", json=mission)
    assert imported.status_code == 200
    assert imported.json()["accepted_count"] == 1
    assert imported.json()["results"][0]["mission_stale"] is True
    assert next(iter(repository.feedback.values()))["mission_stale"] is True
    app.dependency_overrides.clear()


def test_learning_review_requires_token_and_exports_only_approved(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    analysis = repository.create_analysis(AnalysisCreate.model_validate(request_body()))
    road = {"type": "Feature", "id": "road:review",
            "geometry": {"type": "LineString", "coordinates": [[111.81, 27.58], [111.82, 27.59]]},
            "properties": {"source_highway": "track", "surface_class": "unknown",
                           "confidence": .5, "observation_state": "observed", "evidence": []}}
    repository.update_analysis(analysis["analysis_id"], status="completed", result={})
    repository.save_layers(analysis["analysis_id"], {
        "roads": {"type": "FeatureCollection", "features": [road]},
    })
    sample = {
        "target_id": "road:review", "observed_at": "2026-08-11T00:00:00Z",
        "split": "train", "geometry_cell": "111.81:27.58",
        "grade_mean": 0.03, "grade_max": 0.1, "ruggedness": 2,
        "ndvi": 0.5, "ndwi": 0.02, "bare_soil_index": 0.08,
        "wetness_risk": 0.4, "continuity_score": 0.75,
        "hiking_label": "passable", "gravel_bike_label": "passable",
        "passenger_car_label": "unknown", "four_wheel_drive_label": "unknown",
        "review_state": "pending_independent_review",
    }
    feedback_id = repository.save_feedback({
        "analysis_id": str(analysis["analysis_id"]), "target_type": "road_segment", "target_id": "road:review",
        "observed_at": sample["observed_at"], "surface_class": "gravel",
        "passable_by": ["hiking", "gravel_bike"], "not_passable_by": [],
        "note": "review this", "evidence_urls": [], "learning_sample": sample,
        "visibility": "private", "exists": True,
    })
    headers = {"X-Scale-Review-Token": "review-secret"}
    with TestClient(app) as client:
        assert client.get("/v1/learning/review-queue").status_code == 401
        queue = client.get("/v1/learning/review-queue", headers=headers)
        assert queue.status_code == 200
        assert queue.json()["items"][0]["feedback_id"] == str(feedback_id)
        empty_export = client.get("/v1/learning/labels.csv", headers=headers)
        assert "road:review" not in empty_export.text
        reviewed = client.post(f"/v1/learning/reviews/{feedback_id}", headers=headers,
                               json={"decision": "approve", "reviewer_id": "reviewer-2"})
        assert reviewed.status_code == 200
        assert reviewed.json()["review_state"] == "approved"
        conflict = client.post(f"/v1/learning/reviews/{feedback_id}", headers=headers,
                               json={"decision": "reject", "reviewer_id": "reviewer-3"})
        assert conflict.status_code == 409
        exported = client.get("/v1/learning/labels.csv", headers=headers)
        assert exported.status_code == 200
        assert "road:review" in exported.text
        assert "pending_independent_review" not in exported.text
        readiness = client.get("/v1/learning/readiness", headers=headers)
        assert readiness.status_code == 200
        assert readiness.json()["approved_sample_count"] == 1
        assert readiness.json()["production_training_ready"] is False
    app.dependency_overrides.clear()


def test_training_job_refuses_unready_labels(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    with TestClient(app) as client:
        unauthorized = client.post("/v1/learning/training-jobs",
            json={"version": "yangshi-field-v2", "requested_by": "reviewer-2"})
        response = client.post("/v1/learning/training-jobs",
            headers={"X-Scale-Review-Token": "review-secret"},
            json={"version": "yangshi-field-v2", "requested_by": "reviewer-2"})
    assert unauthorized.status_code == 401
    assert response.status_code == 409
    assert response.json()["code"] == "TRAINING_DATA_NOT_READY"
    app.dependency_overrides.clear()


def test_training_job_history_survives_review_console_reload(monkeypatch):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    created = repository.create_training_job("yangshi-history-v2", "reviewer-2")
    headers = {"X-Scale-Review-Token": "review-secret"}
    with TestClient(app) as client:
        assert client.get("/v1/learning/training-jobs").status_code == 401
        response = client.get("/v1/learning/training-jobs?limit=1", headers=headers)
    assert response.status_code == 200
    assert response.json()[0]["training_job_id"] == str(created["training_job_id"])
    assert response.json()[0]["version"] == "yangshi-history-v2"
    app.dependency_overrides.clear()


def test_model_activation_is_protected_and_queued_with_reason(monkeypatch, tmp_path):
    repository = MemoryRepository()
    app.dependency_overrides[get_repository] = lambda: repository
    monkeypatch.setattr(settings, "learning_review_token", "review-secret")
    registry = tmp_path / "models"
    monkeypatch.setattr(settings, "learning_model_registry", registry)
    candidate = registry / "yangshi-safe-v2"
    candidate.mkdir(parents=True)
    for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
        (candidate / f"{activity}_label.joblib").write_bytes(b"model")
    (candidate / "manifest.json").write_text(json.dumps({
        "version": "yangshi-safe-v2", "production_eligible": True,
        "trained_at": "2026-08-12T00:00:00Z",
        "training_data_sha256": "abc", "metrics": {"hiking_label": .82},
    }), encoding="utf-8")
    headers = {"X-Scale-Review-Token": "review-secret"}
    body = {"requested_by": "reviewer-2", "reason": "field regression confirmed"}
    with TestClient(app) as client:
        assert client.get("/v1/learning/models").status_code == 401
        models = client.get("/v1/learning/models", headers=headers)
        activation = client.post("/v1/learning/models/yangshi-safe-v2/activate",
                                 headers=headers, json=body)
    assert models.status_code == 200
    assert models.json()[0]["version"] == "yangshi-safe-v2"
    assert activation.status_code == 202
    assert activation.json()["operation"] == "activate"
    assert activation.json()["reason"] == body["reason"]
    app.dependency_overrides.clear()
