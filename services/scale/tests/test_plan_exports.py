import json
import struct
from uuid import UUID

from fastapi.testclient import TestClient
import numpy as np
import pytest

from scale.api import app, get_repository, settings
from scale.exports import SiteExport
from scale.plan import SitePlan
from scale.storage import MemoryRepository
from test_scene import StubBuildings, scene_request, stub_compiler, way

TOWER = "osm:way/1"
PLAN = {"name": "候选 A", "focus": {"x": 10, "z": -20},
        "heights": {TOWER: {"height_m": 45, "basis": "counted_floors", "note": "14 层"}},
        "schemes": [{"id": "s1", "name": "方案一", "masses": [
            {"id": "m1", "x": 0, "z": 0, "width_m": 40, "depth_m": 20, "height_m": 60, "rotation_deg": 30}]}],
        "notes": [{"id": "n1", "x": 5, "z": 5, "text": "入口被围挡"}],
        "checks": {"height:osm:way/1": {"done": True, "finding": "14 层"}}}


@pytest.fixture
def scene(tmp_path, monkeypatch):
    repository = MemoryRepository()
    monkeypatch.setattr(settings, "scene_asset_dir", tmp_path)
    app.dependency_overrides[get_repository] = lambda: repository
    with TestClient(app) as client:
        created = client.post("/v1/scenes", json=scene_request().model_dump(mode="json")).json()
        compiler = stub_compiler(tmp_path)
        compiler.buildings = StubBuildings({"elements": [
            way(111.8280, 27.5980, 111.8282, 27.5981, 1), way(111.8250, 27.5980, 111.8252, 27.5981, 2)]})
        scene_id = UUID(created["scene_id"])
        repository.update_scene(scene_id, status="completed", stage="completed", progress=100,
                                result=compiler.compile(scene_id, scene_request(), lambda *_: None))
        yield client, created, tmp_path / created["scene_id"]
    app.dependency_overrides.clear()


def save(client, created, payload, revision=0):
    return client.post(f"/v1/scenes/{created['scene_id']}/revisions",
        json={"base_revision": revision, "operations": [{"type": "set_site_plan", "payload": payload}]},
        headers={"X-Scene-Edit-Token": created["edit_token"]})


def test_plan_is_saved_replaced_and_does_not_copy_the_point_cloud(scene):
    client, created, folder = scene
    first = save(client, created, PLAN).json()
    assert first["manifest"]["plan"]["heights"][TOWER]["height_m"] == 45
    assert not (folder / "scene-r1.ply").exists()
    second = save(client, created, {**PLAN, "notes": []}, 1).json()["manifest"]
    assert (second["plan"]["notes"], second["operations"], second["revision"]) == ([], [], 2)
    assert save(client, created, PLAN, 1).status_code == 409


@pytest.mark.parametrize("change", [
    {"heights": {TOWER: {"height_m": -3, "basis": "guess"}}}, {"focus": {"x": 9000, "z": 0}},
    {"unknown": 1}, {"notes": [{"id": "n", "x": 0, "z": 0, "text": ""}]}])
def test_invalid_plans_are_rejected(scene, change):
    client, created, _ = scene
    response = save(client, created, {**PLAN, **change})
    assert (response.status_code, response.json()["code"]) == (422, "VALIDATION_ERROR")


def test_geojson_export_uses_corrections_and_real_coordinates(scene):
    client, created, _ = scene
    save(client, created, PLAN)
    url = f"/v1/scenes/{created['scene_id']}/exports/geojson"
    document = client.get(url, params={"view_token": created["view_token"], "scheme": "s1"}).json()
    by_id = {item["properties"].get("id"): item for item in document["features"]}
    tower = by_id[TOWER]["properties"]
    assert (tower["height_m"], tower["height_basis"]) == (45, "user_counted_floors")
    ring = np.array(by_id[TOWER]["geometry"]["coordinates"][0])
    assert ring[:, 0].min() == pytest.approx(111.8280, abs=2e-6)
    assert ring[:, 1].max() == pytest.approx(27.5981, abs=2e-6)
    assert by_id["m1"]["properties"]["scheme"] == "方案一"
    assert by_id["n1"]["geometry"]["type"] == "Point"
    plain = client.get(url, params={"view_token": created["view_token"]}).json()
    assert "m1" not in {item["properties"].get("id") for item in plain["features"]}
    assert client.get(url, params={"view_token": "x" * 20}).status_code == 403
    assert client.get(url, params={"view_token": created["view_token"], "scheme": "no"}).status_code == 404


def test_model_exports_are_closed_solids_with_true_size(scene):
    client, created, folder = scene
    export = SiteExport(json.loads((folder / "site.json").read_text()), SitePlan.model_validate(PLAN), "s1")
    scheme = export.meshes()["scheme"].astype(float)
    volume = np.einsum("ij,ij->i", scheme[:, 0], np.cross(scheme[:, 1], scheme[:, 2])).sum() / 6
    assert volume == pytest.approx(40 * 20 * 60, rel=1e-3)  # positive only when faces point outwards
    terrain = export.meshes()["terrain"]
    assert (np.cross(terrain[:, 1] - terrain[:, 0], terrain[:, 2] - terrain[:, 0])[:, 1] > 0).all()

    content = client.get(f"/v1/scenes/{created['scene_id']}/exports/glb",
                         params={"view_token": created["view_token"]}).content
    magic, version, length = struct.unpack("<4sII", content[:12])
    assert (magic, version, length) == (b"glTF", 2, len(content))
    size = struct.unpack("<I", content[12:16])[0]
    assert {item["name"] for item in json.loads(content[20:20 + size])["nodes"]} == {"terrain", "estimated"}

    lines = export.dxf().decode().split("\r\n")
    assert lines[-3:] == ["0", "EOF", ""]
    assert lines.count("SCHEME") == 6 and "BUILDING_CORRECTED" in lines


def test_export_sources_round_trip():
    sources = [{"name": "合成地形", "license": "Demo-1.0", "attribution": "© Demo\r\n" + "测" * 100},
               {"name": "Synthetic imagery", "state": "unavailable"}]
    site = {"extent_m": {"width": 100, "height": 100},
            "extent": {"west": 0, "south": 0, "east": .001, "north": .001},
            "terrain": {"size": 2, "values_m": [0, 1, 2, 3]}, "sources": sources,
            "buildings": [], "roads": [], "water": [], "places": [], "transit": []}
    export = SiteExport(site, SitePlan())
    assert json.loads(export.geojson())["sources"] == sources

    glb = export.glb()
    size, kind = struct.unpack_from("<I4s", glb, 12)
    assert kind == b"JSON" and size % 4 == 0
    assert json.loads(glb[20:20 + size])["extras"]["sources"] == sources

    lines = export.dxf().decode("ascii").split("\r\n")
    comments = [value for code, value in zip(lines[::2], lines[1::2])
                if code == "999" and value.startswith("sources:")]
    assert len(comments) > 1 and all(len(value) <= 255 for value in comments)
    assert json.loads("".join(value.removeprefix("sources:") for value in comments)) == sources
