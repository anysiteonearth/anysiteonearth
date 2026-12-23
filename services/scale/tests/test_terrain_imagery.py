from datetime import date

import httpx
import numpy as np
import pytest
import rasterio
import respx
from shapely.geometry import box

from scale import imagery
from scale.buildings import Building
from scale.imagery import EsriImagery, SentinelImagery, create_imagery, imagery_date, mgrs_squares
from scale.schemas import BBox
from scale.terrain import TerrainSource, fill_missing, gaussian, lower_built_cells

SITE = BBox(west=121.4685, south=31.2259, east=121.4789, north=31.2349)
GRID = [(0.0, 0.0)] * 49


class Terrarium:
    def __init__(self, values):
        self.values = values

    def elevation_profile(self, bbox, points):
        return self.values


def test_filter_removes_a_tower_and_keeps_a_slope():
    slope = np.add.outer(np.arange(30.0), np.zeros(30))
    built = np.zeros((30, 30), bool)
    built[12:16, 12:16] = True
    surface = slope + 40 * built
    ground = lower_built_cells(surface, built)
    assert np.abs(ground - slope).max() < 4
    assert (ground[~built] == surface[~built]).all()
    assert gaussian(slope, 1)[15, 15] == pytest.approx(15)


def test_source_prefers_terrarium_only_when_lower_and_smoother():
    tower = [Building("a", box(-100, -100, 100, 100), 50, "osm_height")]

    def pick(terrarium, copernicus):
        source = TerrainSource(Terrarium(terrarium), lambda bbox, columns, rows: copernicus(columns, rows))
        return source.fetch(SITE, (1000, 1000), tower, GRID, 7)

    noisy = lambda columns, rows: np.tile(np.linspace(20, 150, columns), (rows, 1))
    assert pick([15.0] * 49, noisy).source.startswith("AWS")
    flat = lambda columns, rows: np.full((rows, columns), 5.0)
    assert pick(list(np.linspace(-30, 20, 49)), flat).source.startswith("Copernicus")
    sea = lambda columns, rows: np.full((rows, columns), np.nan)
    assert pick([15.0] * 49, sea).source.startswith("AWS")
    assert pick([None] * 49, sea) is None


def test_partial_elevation_is_filled_from_the_nearest_sample():
    values, observed = fill_missing(np.array([[10, np.nan], [np.nan, 40]]))
    assert observed == .5
    assert set(values.ravel()) == {10, 40}


def test_horizon_points_clockwise_from_north():
    def ridge_in_the_east(bbox, columns, rows):
        surface = np.zeros((rows, columns))
        surface[:, int(columns * .75):] = 1000  # 5 km east of the centre
        return surface

    horizon = TerrainSource(None, ridge_in_the_east).horizon(SITE, 0)
    assert horizon[18] == pytest.approx(np.degrees(np.arctan(1000 / 5000)), abs=.4)
    assert horizon[0] == horizon[54] == 0


def test_mgrs_names_match_published_tiles():
    assert mgrs_squares(121.4737, 31.2304)[0] == (51, "R", "UQ")
    assert mgrs_squares(-73.9840, 40.7549)[0] == (18, "T", "WL")
    assert mgrs_squares(151.2093, -33.8688)[0] == (56, "H", "LH")
    assert (49, "Q", "HE") in mgrs_squares(114.0550, 22.5410)


@pytest.mark.parametrize(("lng", "lat", "tile"), [
    (-77.043, -12.046, (18, "L", "TM")), (120.984, 14.5995, (51, "P", "TS")),
    (36.817, -1.286, (37, "M", "BU"))])
def test_a_neighbouring_zone_without_a_column_is_skipped(lng, lat, tile):
    # Lima, Manila and Nairobi lie beyond the last lettered column of the zone to their west.
    assert mgrs_squares(lng, lat) == [tile]


def test_every_place_has_a_tile_name():
    for lat in range(-83, 84, 7):
        for step in range(720):
            squares = mgrs_squares(-180 + step / 2 + .05, lat + .5)
            assert squares and all(len(square) == 2 for _, _, square in squares)


@respx.mock
def test_newest_clear_scene_is_used(monkeypatch):
    clouds = {"S2A_51RUQ_20261130_0_L2A": 70, "S2B_51RUQ_20261120_0_L2A": 20, "S2C_51RUQ_20261103_0_L2A": 5}

    def reply(request):
        path = request.url.path
        if path.endswith(".json"):
            name = path.rsplit("/", 1)[-1].removesuffix(".json")
            day = name.split("_")[2]
            return httpx.Response(200, json={"properties": {"eo:cloud_cover": clouds[name],
                "datetime": f"{day[:4]}-{day[4:6]}-{day[6:]}T02:00:00Z"}})
        prefix = request.url.params["prefix"]
        found = clouds if prefix.endswith("/2026/11/") else {}
        return httpx.Response(200, text=f"<Prefix>{prefix}</Prefix>" + "".join(
            f"<Prefix>{prefix}{name}/</Prefix>" for name in found))

    def window(url, bbox, columns, rows, nearest=False):
        if "20261103" in url and nearest:
            return np.full((1, rows, columns), 9)  # clear tile, but cloud over the site
        return np.full((1 if nearest else 3, rows, columns), 4)

    respx.get(url__startswith=imagery.BUCKET).mock(side_effect=reply)
    monkeypatch.setattr(imagery, "read_window", window)
    found = SentinelImagery(5).fetch(SITE, (1000, 1000), date(2026, 12, 1))
    assert (found.captured_at, found.image.size) == ("2026-11-20", (200, 200))
    assert found.attribution == "Contains modified Copernicus Sentinel data 2026"


def test_window_covers_exactly_the_site(tmp_path):
    path = tmp_path / "tile.tif"
    pixels = np.zeros((1, 100, 100), "uint8")
    pixels[:, :, 50:] = 200
    with rasterio.open(path, "w", driver="GTiff", width=100, height=100, count=1, dtype="uint8",
                       crs="EPSG:4326", transform=rasterio.transform.from_bounds(0, 0, 1, 1, 100, 100)) as f:
        f.write(pixels)
    window = imagery.read_window(str(path), BBox(west=.4, south=.4, east=.6, north=.6), 20, 20, True)
    assert (window[0, :, :9] == 0).all() and (window[0, :, 11:] == 200).all()


def test_provider_choice_and_esri_helpers():
    assert isinstance(create_imagery("sentinel2", 5), SentinelImagery)
    assert create_imagery("none", 5) is None
    with pytest.raises(ValueError):
        create_imagery("bing", 5)
    assert "size=1024,512" in EsriImagery(5).url(BBox(west=0, south=0, east=.02, north=.01))
    assert imagery_date({"results": [{"attributes": {"DATE (YYYYMMDD)": "20240307"}}]}) == "2024-03-07"
    assert imagery_date({"results": [{"attributes": {"DATE (YYYYMMDD)": "Null"}}]}) is None
