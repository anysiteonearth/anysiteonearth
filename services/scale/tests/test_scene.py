from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from scale.population import PopulationGrid
from scale.api import app, get_repository, settings
import httpx
from PIL import Image
import math
import pytest
import respx

from scale.buildings import building_height, parse_buildings
from scale.config import Settings
from scale.imagery import SceneImage
from scale.scene import (
    SceneError, SiteSceneCompiler, apply_operations, read_gaussian_ply, rewrite_gaussian_ply,
    sample_grid,
)
from scale.schemas import SceneCreate
from scale.sources import OSMSource, SourceError
from scale.storage import MemoryRepository
from scale.terrain import Terrain


def scene_request():
    return SceneCreate.model_validate({
        "bbox": {"west": 111.8209, "south": 27.5915, "east": 111.8311, "north": 27.6005},
        "seed": 42, "season": "summer", "quality": "draft",
    })


class StubTerrain:
    def __init__(self, observed=1.0, horizon=(0.0,) * 72):
        self.observed, self.skyline = observed, horizon

    def fetch(self, bbox, extent, buildings, grid, size):
        if not self.observed:
            return None
        return Terrain([100.0 + index % 17 for index in range(size * size)], size, self.observed,
                       "Copernicus DEM GLO-30", .2, 1.5)

    def horizon(self, bbox, ground_m):
        return list(self.skyline) if self.skyline else None


class StubImagery:
    def fetch(self, bbox, extent):
        return SceneImage(Image.new("RGB", (200, 200), (60, 100, 45)), "Copernicus Sentinel-2 L2A",
                          "terms", "credit", "2026-03-14", 10, "S2A_TEST", 1.0)


class StubBuildings:
    def __init__(self, payload=None, error=None, limit=1500):
        self.payload, self.error, self.limit = payload or {"elements": []}, error, limit

    def fetch(self, bbox, extent):
        if self.error:
            raise self.error
        return parse_buildings(self.payload, bbox, extent, self.limit)


class StubProfile:
    def classify(self, request, imagery):
        return {"terrain": "hilly_rural", "building_count": 8,
                "vegetation_clusters": 20, "provider": "test"}


class StubContext:
    def fetch(self, bbox, extent):
        return {"layers": {"roads": [], "places": [], "transit": [], "water": []},
                "states": {name: "no_records" for name in ("roads", "places", "transit", "water")},
                "release": "test", "warnings": [], "place_total": 0}


class StubPopulation:
    def fetch(self, _bbox):
        return PopulationGrid(110, 30, .001, 1, 2, [3.5, 4])


def stub_compiler(tmp_path):
    compiler = SiteSceneCompiler(Settings(scene_asset_dir=tmp_path, cache_dir=tmp_path))
    compiler.terrain = StubTerrain()
    compiler.imagery = StubImagery()
    compiler.buildings = StubBuildings()
    compiler.context = StubContext()
    compiler.population = StubPopulation()
    compiler.profile_provider = StubProfile()
    return compiler


def test_scene_compiler_writes_real_gaussian_ply(tmp_path):
    compiler = stub_compiler(tmp_path)
    scene_id = uuid4()
    stages = []
    result = compiler.compile(scene_id, scene_request(), lambda stage, value: stages.append((stage, value)))
    manifest = result["manifest"]
    ply = tmp_path / str(scene_id) / "scene.ply"
    assert ply.read_bytes().startswith(b"ply\nformat binary_little_endian 1.0\n")
    assert len(read_gaussian_ply(ply)) == manifest["gaussian"]["count"]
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
    start, end = next(item for item in previous["gaussian"]["groups"]
                      if item["id"] == target["id"])["range"]
    assert set(read_gaussian_ply(destination)[start:end, 9]) == {-20}


def test_ascii_scenes_from_earlier_versions_can_still_be_revised(tmp_path):
    path = tmp_path / "old.ply"
    row = [1, 2, 3, 0, 1, 0, 0, 0, 0, 4, 0, 0, 0, 1, 0, 0, 0]
    path.write_text("ply\nformat ascii 1.0\nelement vertex 1\nend_header\n"
                    + " ".join(map(str, row)) + "\n")
    assert read_gaussian_ply(path).tolist() == [row]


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


def test_scene_assets_are_compressed_when_accepted(tmp_path, monkeypatch):
    repository = MemoryRepository()
    monkeypatch.setattr(settings, "scene_asset_dir", tmp_path)
    app.dependency_overrides[get_repository] = lambda: repository
    try:
        with TestClient(app) as client:
            created = client.post("/v1/scenes", json=scene_request().model_dump(mode="json")).json()
            scene_id = created["scene_id"]
            stub_compiler(tmp_path).compile(scene_id=UUID(scene_id), request=scene_request(),
                                            progress=lambda *_: None)
            stored = (tmp_path / scene_id / "scene.ply").read_bytes()
            url = f"/v1/scenes/{scene_id}/assets/scene.ply?view_token={created['view_token']}"

            packed = client.get(url, headers={"Accept-Encoding": "gzip, br",
                                              "Origin": settings.allowed_origins[0]})
            assert packed.headers["content-encoding"] == "gzip"
            assert int(packed.headers["content-length"]) < len(stored) / 2
            assert packed.content == stored
            assert "accept-encoding" in packed.headers["vary"].lower()
            assert packed.headers["access-control-allow-origin"] == settings.allowed_origins[0]

            for header in ("identity", "br, gzip;q=0"):
                plain = client.get(url, headers={"Accept-Encoding": header})
                assert "content-encoding" not in plain.headers
                assert plain.content == stored
    finally:
        app.dependency_overrides.clear()


def way(west, south, east, north, osm_id=1, **tags):
    corners = [(west, south), (east, south), (east, north), (west, north), (west, south)]
    return {"type": "way", "id": osm_id, "tags": {"building": "yes", **tags},
            "geometry": [{"lon": lon, "lat": lat} for lon, lat in corners]}


def compile_with(tmp_path, elements=None, error=None, limit=1500):
    compiler = stub_compiler(tmp_path)
    compiler.buildings = StubBuildings({"elements": elements or []}, error, limit)
    return compiler.compile(uuid4(), scene_request(), lambda *_: None)["manifest"]


def ply_rows(tmp_path, manifest):
    return read_gaussian_ply(tmp_path / manifest["scene_id"] / "scene.ply")


def source(manifest, name):
    return next(item for item in manifest["sources"] if item["name"] == name)


def test_mapped_building_is_placed_at_its_real_position(tmp_path):
    # North-east quarter of the site: x is positive, z (south) is negative.
    manifest = compile_with(tmp_path, [way(111.8280, 27.5980, 111.8282, 27.5981, height="30 m")])
    building = next(item for item in manifest["objects"] if item["kind"] == "building")
    assert building["id"] == "building:osm:way/1"
    assert building["height_m"] == 30
    assert building["provenance"]["state"] == "observed"
    assert building["provenance"]["height"] == "osm_height"
    group = next(item for item in manifest["gaussian"]["groups"] if item["id"] == building["id"])
    rows = ply_rows(tmp_path, manifest)[slice(*group["range"])]
    width, depth = manifest["extent_m"]["width"], manifest["extent_m"]["height"]
    expected_x = (111.8281 - 111.8260) / (111.8311 - 111.8209) * width
    expected_z = (27.5960 - 27.59805) / (27.6005 - 27.5915) * depth
    assert (min(r[0] for r in rows) + max(r[0] for r in rows)) / 2 == pytest.approx(expected_x, abs=.5)
    assert (min(r[2] for r in rows) + max(r[2] for r in rows)) / 2 == pytest.approx(expected_z, abs=.5)
    assert max(r[1] for r in rows) - building["transform"]["position"][1] == pytest.approx(30, abs=.1)


def test_only_priors_are_hidden_and_mapped_sites_get_no_random_buildings(tmp_path):
    manifest = compile_with(tmp_path, [way(111.8280, 27.5980, 111.8282, 27.5981)])
    assert [item["id"] for item in manifest["objects"] if item["kind"] == "building"] == [
        "building:osm:way/1"]
    rows = ply_rows(tmp_path, manifest)
    for group in manifest["gaussian"]["groups"]:
        observed = group["provenance"] == "observed"
        assert group["visible"] is observed
        assert {row[9] for row in rows[slice(*group["range"])]} == ({4.0} if observed else {-20.0})


def test_missing_records_and_failed_source_are_distinguished(tmp_path):
    empty = compile_with(tmp_path)
    failed = compile_with(tmp_path, error=SourceError("OSM_UNAVAILABLE", "mirrors failed"))
    assert source(empty, "OpenStreetMap buildings")["state"] == "no_records"
    assert source(failed, "OpenStreetMap buildings")["state"] == "unavailable"
    assert [item["code"] for item in failed["warnings"]] == ["OSM_UNAVAILABLE"]
    for manifest in (empty, failed):
        assert not any(item["visible"] for item in manifest["objects"])


def test_dem_failure_is_retryable_and_partial_coverage_is_reported(tmp_path):
    compiler = stub_compiler(tmp_path)
    compiler.terrain = StubTerrain(observed=0)
    with pytest.raises(SceneError) as caught:
        compiler.compile(uuid4(), scene_request(), lambda *_: None)
    assert (caught.value.code, caught.value.retryable) == ("DEM_UNAVAILABLE", True)

    compiler.terrain = StubTerrain(observed=.75, horizon=None)
    manifest = compiler.compile(uuid4(), scene_request(), lambda *_: None)["manifest"]
    assert manifest["gaussian"]["groups"][0]["provenance"] == "partially_observed"
    assert manifest["elevation"]["observed_fraction"] == .75
    assert [item["code"] for item in manifest["warnings"]] == [
        "DEM_PARTIAL_COVERAGE", "HORIZON_UNAVAILABLE"]


def test_imagery_is_credited_and_its_absence_is_not_fatal(tmp_path):
    compiler = stub_compiler(tmp_path)
    manifest = compiler.compile(uuid4(), scene_request(), lambda *_: None)["manifest"]
    record = source(manifest, "Copernicus Sentinel-2 L2A")
    assert (record["captured_at"], record["attribution"]) == ("2026-03-14", "credit")
    assert (tmp_path / manifest["scene_id"] / "imagery.png").exists()

    def broken(*_):
        raise httpx.ConnectError("down")

    compiler.imagery.fetch = broken
    manifest = compiler.compile(uuid4(), scene_request(), lambda *_: None)["manifest"]
    assert source(manifest, "Satellite imagery")["state"] == "unavailable"
    assert not (tmp_path / manifest["scene_id"] / "imagery.png").exists()


def test_grid_uses_bilinear_height():
    assert sample_grid([0, 10, 0, 10], 2, (100, 100), 0, 0) == pytest.approx(5)


def test_inferred_layer_can_be_shown_and_hidden_again(tmp_path):
    previous = compile_with(tmp_path)
    ids = [item["id"] for item in previous["objects"]]
    folder = tmp_path / previous["scene_id"]
    first = next(item for item in previous["gaussian"]["groups"] if item["id"] == ids[0])
    opacity = []
    for revision, visible in ((1, True), (2, False), (3, True)):
        operation = {"type": "set_visibility", "target_ids": ids, "payload": {"visible": visible}}
        current = apply_operations(previous, [operation], revision)
        name = previous["gaussian"]["asset"].rsplit("/", 1)[-1]
        rewrite_gaussian_ply(folder / name, folder / f"scene-r{revision}.ply", previous, current,
                             [operation])
        opacity.append(read_gaussian_ply(folder / f"scene-r{revision}.ply")[first["range"][0], 9])
        previous = current
    assert opacity == [4, -20, 4]


def test_rotating_a_building_keeps_walls_aligned_with_their_edges(tmp_path):
    previous = compile_with(tmp_path, [way(111.8258, 27.5959, 111.8262, 27.5961)])
    target = next(item for item in previous["objects"] if item["kind"] == "building")
    transform = {**target["transform"], "rotation": [0, 30, 0]}
    operation = {"type": "transform_group", "target_ids": [target["id"]], "payload": transform}
    current = apply_operations(previous, [operation], 1)
    folder = tmp_path / previous["scene_id"]
    rewrite_gaussian_ply(folder / "scene.ply", folder / "r1.ply", previous, current, [operation])
    group = next(item for item in previous["gaussian"]["groups"] if item["id"] == target["id"])
    start = group["range"][0]
    first, second = read_gaussian_ply(folder / "r1.ply")[start:start + 2]
    edge = math.atan2(second[2] - first[2], second[0] - first[0])
    turn = 2 * math.atan2(first[15], first[13])
    assert math.sin(edge + turn) == pytest.approx(0, abs=1e-4)


def test_footprint_parsing_clips_ranks_and_reads_heights():
    bbox = scene_request().bbox
    courtyard = {"type": "relation", "id": 9, "tags": {"building": "yes"}, "members": [
        {"type": "way", "role": "outer", "geometry": way(111.8250, 27.5950, 111.8270, 27.5970)["geometry"]},
        {"type": "way", "role": "inner", "geometry": way(111.8255, 27.5955, 111.8265, 27.5965)["geometry"]}]}
    elements = [way(111.8200, 27.5950, 111.8219, 27.5960, 1), way(111.8280, 27.5980, 111.8281, 27.5981, 2),
                way(111.8290, 27.5980, 111.8291, 27.5981, 3, building="no"), courtyard]
    result = parse_buildings({"elements": elements}, bbox, (1000, 1000), 2)
    assert (result.mapped_count, result.omitted_count) == (3, 1)
    assert result.buildings[0].osm_id == "osm:relation/9"
    assert len(result.buildings[0].footprint.interiors) == 1
    assert result.buildings[1].footprint.bounds[0] == pytest.approx(-500)
    assert building_height({"height": "100 ft"})[::3] == (pytest.approx(30.48), "osm_height")
    assert building_height({"building:levels": "10"}) == (32, 28, 42, "osm_levels")
    assert building_height({"height": "tall"})[3] == "missing"


@respx.mock
def test_overpass_timeout_reported_as_success_is_not_treated_as_empty(tmp_path):
    respx.post("https://overpass.test/").mock(return_value=httpx.Response(200, json={
        "elements": [], "remark": "runtime error: Query timed out"}))
    with pytest.raises(SourceError):
        OSMSource(["https://overpass.test/"], 1, 10, tmp_path, 0)._fetch_payload("query")
    assert not list(tmp_path.glob("*.json"))


def test_readiness_reports_database_failure():
    class Broken(MemoryRepository):
        def check(self):
            raise httpx.ConnectError("no route")

    with TestClient(app) as client:
        app.dependency_overrides[get_repository] = MemoryRepository
        assert client.get("/readyz").status_code == 200
        app.dependency_overrides[get_repository] = Broken
        response = client.get("/readyz")
        assert response.status_code == 503
        assert "no route" not in response.text
        assert client.get("/healthz").status_code == 200
    app.dependency_overrides.clear()


def test_heights_under_a_metre_keep_their_range_in_order():
    for tags, measured_by in (({"height": "0.5"}, "osm_height"), ({"height": "2ft"}, "osm_height"),
                              ({"height": 0.9}, "lidar"), ({"height": 0.2}, "ml_height")):
        height, low, high, _ = building_height(tags, measured_by)
        assert 0 < low <= height <= high
