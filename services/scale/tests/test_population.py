import json
from uuid import uuid4

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from scale.population import PopulationSource
from scale.schemas import BBox
from scale.sources import SourceError
from test_scene import scene_request, stub_compiler

SITE = BBox(west=10.0, south=50.0, east=10.01, north=50.01)


def raster(path, values):
    with rasterio.open(path, "w", driver="GTiff", height=400, width=400, count=1, dtype="float64",
                       crs="EPSG:4326", nodata=-200, transform=from_origin(9.8, 50.2, .001, .001)) as dataset:
        dataset.write(values, 1)
    return str(path)


def test_cells_keep_their_place_and_reach_past_the_scene(tmp_path):
    values = np.zeros((400, 400))
    values[195, 205] = 42  # centre 10.0055 E, 50.0045 N
    grid = PopulationSource(raster(tmp_path / "p.tif", values)).fetch(SITE)
    row, column = divmod(grid.counts.index(42), grid.columns)
    assert grid.west + (column + .5) * grid.step_deg == pytest.approx(10.0055)
    assert grid.north - (row + .5) * grid.step_deg == pytest.approx(50.0045)
    assert grid.rows * grid.step_deg * 110_540 >= 7500
    assert sum(grid.counts) == 42


def test_no_data_is_not_reported_as_nobody(tmp_path):
    source = PopulationSource(raster(tmp_path / "p.tif", np.full((400, 400), -200.)))
    with pytest.raises(SourceError) as caught:
        source.fetch(SITE)
    assert caught.value.code == "POPULATION_NO_RECORDS" and not caught.value.retryable
    with pytest.raises(SourceError) as caught:
        PopulationSource(str(tmp_path / "absent.tif")).fetch(SITE)
    assert caught.value.retryable


@pytest.mark.parametrize("gap", ["cell", "edge"])
def test_a_partial_gap_is_not_counted_as_empty(tmp_path, gap):
    values = np.full((400, 400), 5.)
    if gap == "cell":
        values[195, 205] = -200
    site = SITE if gap == "cell" else BBox(west=10.19, south=50.0, east=10.199, north=50.01)
    with pytest.raises(SourceError) as caught:
        PopulationSource(raster(tmp_path / "p.tif", values)).fetch(site)
    assert caught.value.code == "POPULATION_NO_RECORDS"


@pytest.mark.parametrize(("retryable", "state"), [(True, "unavailable"), (False, "no_records")])
def test_a_scene_survives_without_population(tmp_path, retryable, state):
    class Broken:
        def fetch(self, _bbox):
            raise SourceError("POPULATION_X", "down", retryable=retryable)

    compiler, scene_id = stub_compiler(tmp_path), uuid4()
    compiler.population = Broken()
    manifest = compiler.compile(scene_id, scene_request(), lambda *_: None)["manifest"]
    assert next(item for item in manifest["sources"] if item["name"] == "GHS-POP R2023A")["state"] == state
    assert json.loads((tmp_path / str(scene_id) / "site.json").read_text())["population"] is None
