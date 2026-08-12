import json
from datetime import timedelta

from scale.config import Settings
from scale.storage import MemoryRepository
from scale.storage import now
from scale.worker import process_training


def approved_feedbacks():
    values = []
    for split, count in (("train", 300), ("validation", 100), ("test", 100)):
        for index in range(count):
            label = "passable" if index % 2 else "not_passable"
            sample = {"target_id": f"{split}:{index}", "observed_at": "2026-08-12T00:00:00Z",
                      "split": split, "geometry_cell": f"cell:{split}:{index}",
                      "grade_mean": .02, "grade_max": .08, "ruggedness": 2,
                      "ndvi": .5, "ndwi": .1, "bare_soil_index": .2,
                      "wetness_risk": .3, "continuity_score": .8,
                      "review_state": "approved"}
            for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
                sample[f"{activity}_label"] = label
            values.append({"review_state": "approved", "learning_sample": sample})
    return values


def test_training_worker_exports_validates_and_atomically_promotes(tmp_path, monkeypatch):
    repository = MemoryRepository()
    for index, feedback in enumerate(approved_feedbacks()):
        repository.feedback[index] = feedback
    job = repository.create_training_job("yangshi-field-v2", "reviewer-2")

    def fake_train(labels, output, version, progress):
        assert labels.read_text(encoding="utf-8").count("\n") == 501
        progress("evaluating_frozen_test", 82)
        for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
            (output / f"{activity}_label.joblib").write_bytes(b"model")
        manifest = {"version": version, "production_eligible": True,
                    "metrics": {"hiking_label": .91, "production_eligible": True}}
        (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr("scale.worker.train", fake_train)
    app_settings = Settings(learning_model_registry=tmp_path / "models")
    assert process_training(repository, app_settings)
    completed = repository.get_training_job(job["training_job_id"])
    assert completed["status"] == "completed"
    assert completed["metrics"]["hiking_label"] == .91
    assert (tmp_path / "models/current").resolve().name == "yangshi-field-v2"


def test_training_worker_keeps_production_pointer_on_failed_gate(tmp_path):
    repository = MemoryRepository()
    repository.create_training_job("unready-v2", "reviewer-2")
    assert process_training(repository, Settings(learning_model_registry=tmp_path / "models"))
    failed = next(iter(repository.training_jobs.values()))
    assert failed["status"] == "failed"
    assert not (tmp_path / "models/current").exists()


def test_training_failure_never_exposes_partial_candidate(tmp_path, monkeypatch):
    repository = MemoryRepository()
    for index, feedback in enumerate(approved_feedbacks()):
        repository.feedback[index] = feedback
    job = repository.create_training_job("broken-v2", "reviewer-2")

    def broken_train(labels, output, version, progress):
        (output / "hiking_label.joblib").write_bytes(b"partial")
        raise SystemExit("simulated trainer crash")

    monkeypatch.setattr("scale.worker.train", broken_train)
    registry = tmp_path / "models"
    assert process_training(repository, Settings(learning_model_registry=registry))
    assert repository.get_training_job(job["training_job_id"])["status"] == "failed"
    assert not (registry / "broken-v2").exists()
    assert not (registry / "current").exists()
    assert list(registry.glob(".training-*"))


def test_reclaimed_job_promotes_complete_candidate_without_retraining(tmp_path, monkeypatch):
    repository = MemoryRepository()
    for index, feedback in enumerate(approved_feedbacks()):
        repository.feedback[index] = feedback
    job = repository.create_training_job("recovered-v2", "reviewer-2")
    registry = tmp_path / "models"
    candidate = registry / "recovered-v2"
    candidate.mkdir(parents=True)
    for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
        (candidate / f"{activity}_label.joblib").write_bytes(b"model")
    manifest = {"version": "recovered-v2", "production_eligible": True,
                "metrics": {"hiking_label": .88, "production_eligible": True}}
    (candidate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    repository.training_jobs[job["training_job_id"]].update(
        status="processing", updated_at=now() - timedelta(minutes=31))
    monkeypatch.setattr("scale.worker.train", lambda *args: (_ for _ in ()).throw(
        AssertionError("a recovered complete candidate must not retrain")))

    assert process_training(repository, Settings(learning_model_registry=registry))
    state = repository.get_training_job(job["training_job_id"])
    assert state["status"] == "completed"
    assert (registry / "current").resolve() == candidate.resolve()


def test_activation_job_rolls_back_to_prior_eligible_candidate(tmp_path):
    repository = MemoryRepository()
    registry = tmp_path / "models"
    for version, score in (("field-v2", .81), ("field-v3", .87)):
        candidate = registry / version
        candidate.mkdir(parents=True)
        for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
            (candidate / f"{activity}_label.joblib").write_bytes(b"model")
        (candidate / "manifest.json").write_text(json.dumps({
            "version": version, "production_eligible": True,
            "metrics": {"hiking_label": score, "production_eligible": True},
        }), encoding="utf-8")
    (registry / "current").symlink_to(registry / "field-v3", target_is_directory=True)
    job = repository.create_model_activation(
        "field-v2", "reviewer-2", "field regression confirmed")

    assert process_training(repository, Settings(learning_model_registry=registry))
    state = repository.get_training_job(job["training_job_id"])
    assert state["status"] == "completed"
    assert state["operation"] == "activate"
    assert state["previous_version"] == "field-v3"
    assert state["reason"] == "field regression confirmed"
    assert (registry / "current").resolve() == (registry / "field-v2").resolve()


def test_activation_can_fall_back_to_interpretable_baseline(tmp_path):
    repository = MemoryRepository()
    registry = tmp_path / "models"
    learned = registry / "field-v3"
    learned.mkdir(parents=True)
    (learned / "manifest.json").write_text(json.dumps({
        "version": "field-v3", "production_eligible": True, "metrics": {}}),
        encoding="utf-8")
    for activity in ("hiking", "gravel_bike", "passenger_car", "four_wheel_drive"):
        (learned / f"{activity}_label.joblib").write_bytes(b"model")
    (registry / "current").symlink_to(learned, target_is_directory=True)
    job = repository.create_model_activation(
        "baseline_rules_v1.1", "reviewer-2", "all learned candidates are unsafe")

    assert process_training(repository, Settings(learning_model_registry=registry))
    state = repository.get_training_job(job["training_job_id"])
    assert state["status"] == "completed"
    assert state["previous_version"] == "field-v3"
    assert not (registry / "current").exists()
    restore = repository.create_model_activation(
        "field-v3", "reviewer-2", "baseline fallback drill completed")
    assert process_training(repository, Settings(learning_model_registry=registry))
    assert repository.get_training_job(restore["training_job_id"])["status"] == "completed"
    assert repository.get_training_job(restore["training_job_id"])["previous_version"] == (
        "baseline_rules_v1.1")
