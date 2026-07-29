from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from scale.api import app, get_repository, settings
from scale.config import Settings
from scale.scene import SiteSceneCompiler, apply_operations, rewrite_gaussian_ply
from scale.schemas import SceneCreate
from scale.storage import MemoryRepository


def scene_request():
    return SceneCreate.model_validate({
        "bbox": {"west": 111.8209, "south": 27.5915, "east": 111.8311, "north": 27.6005},
        "seed": 42, "season": "summer", "quality": "draft",
    })


class StubDem:
    def elevation_profile(self, bbox, points):
        return [100 + index % 17 for index, _ in enumerate(points)]


class StubSatellite:
    def sample(self, url, size):
        return [(60, 100, 45)] * (size * size)


class StubProfile:
    def classify(self, request, satellite_url):
        return {"terrain": "hilly_rural", "building_count": 8,
                "vegetation_clusters": 20, "provider": "test"}


def stub_compiler(tmp_path):
    compiler = SiteSceneCompiler(Settings(scene_asset_dir=tmp_path, cache_dir=tmp_path))
    compiler.dem = StubDem()
    compiler.satellite = StubSatellite()
    compiler.profile_provider = StubProfile()
    return compiler


def test_scene_compiler_writes_real_gaussian_ply(tmp_path):
    compiler = stub_compiler(tmp_path)
    scene_id = uuid4()
    stages = []
    result = compiler.compile(scene_id, scene_request(), lambda stage, value: stages.append((stage, value)))
    manifest = result["manifest"]
    ply = tmp_path / str(scene_id) / "scene.ply"
    assert ply.read_text().startswith("ply\nformat ascii 1.0")
    assert manifest["gaussian"]["primary_visual"] is True
    assert manifest["gaussian"]["count"] > 1000
    assert manifest["elevation"]["min_m"] == 100
    assert stages[-1] == ("scene_ready", 96)


def test_gaussian_revision_moves_and_hides_selected_group(tmp_path):
    compiler = stub_compiler(tmp_path)
    scene_id = uuid4()
    result = compiler.compile(scene_id, scene_request(), lambda *_: None)
    previous = result["manifest"]
    target = previous["objects"][0]
    operation = {"type": "set_visibility", "target_ids": [target["id"]], "payload": {"visible": False}}
    current = apply_operations(previous, [operation], 1)
    destination = tmp_path / str(scene_id) / "scene-r1.ply"
    rewrite_gaussian_ply(tmp_path / str(scene_id) / "scene.ply", destination,
                         previous, current, [operation])
    assert current["revision"] == 1
    assert current["objects"][0]["visible"] is False
    assert " -20 " in destination.read_text()


def test_scene_api_tokens_and_revision(tmp_path, monkeypatch):
    repository = MemoryRepository()
    monkeypatch.setattr(settings, "scene_asset_dir", tmp_path)
    app.dependency_overrides[get_repository] = lambda: repository
    with TestClient(app) as client:
        created = client.post("/v1/scenes", json=scene_request().model_dump(mode="json"))
        assert created.status_code == 202
        credentials = created.json()
        scene_id = credentials["scene_id"]
        assert client.get(f"/v1/scenes/{scene_id}?view_token=not-a-valid-token").status_code == 403

        compiler = stub_compiler(tmp_path)
        result = compiler.compile(scene_id=__import__("uuid").UUID(scene_id), request=scene_request(),
                                  progress=lambda *_: None)
        repository.update_scene(__import__("uuid").UUID(scene_id), status="completed", progress=100,
                                stage="completed", result=result)
        status = client.get(f"/v1/scenes/{scene_id}?view_token={credentials['view_token']}")
        assert status.status_code == 200
        operation = {"type": "set_visibility",
                     "target_ids": [result["manifest"]["objects"][0]["id"]],
                     "payload": {"visible": False}}
        revised = client.post(f"/v1/scenes/{scene_id}/revisions", json={
            "base_revision": 0, "operations": [operation]},
            headers={"X-Scene-Edit-Token": credentials["edit_token"]})
        assert revised.status_code == 200
        assert revised.json()["revision"] == 1
        conflict = client.post(f"/v1/scenes/{scene_id}/revisions", json={
            "base_revision": 0, "operations": [operation]},
            headers={"X-Scene-Edit-Token": credentials["edit_token"]})
        assert conflict.status_code == 409
    app.dependency_overrides.clear()
