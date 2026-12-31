import math
from pathlib import Path

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import respx
from shapely.geometry import Polygon, box
import shapely

from scale import overture
from scale.buildings import Building, BuildingSource, parse_overture
from scale.heights import RURAL_PRIOR_M, area_estimate, estimate_heights
from scale.overture import OvertureSource
from scale.schemas import BBox
from scale.sources import SourceError

SITE = BBox(west=10.0, south=50.0, east=10.01, north=50.01)
RELEASE = "2026-12-16.0"


def parquet_bytes(tmp_path):
    """Two row groups far apart, so only one may be read for the site."""
    shapes = [box(10.001, 50.001, 10.002, 50.002), box(10.02, 50.001, 10.03, 50.002), box(80, 1, 81, 2)]
    table = pa.table({
        "id": ["inside", "beside", "far"],
        "geometry": [shapely.to_wkb(item) for item in shapes],
        "bbox": [dict(zip(("xmin", "ymin", "xmax", "ymax"), item.bounds)) for item in shapes],
        "height": [30.0, None, 5.0], "num_floors": [None, 3, None],
        "sources": [[{"property": "", "dataset": "OpenStreetMap", "record_id": "w7@3",
                      "update_time": "2026-01-02T00:00:00Z"}]] * 3})
    path = tmp_path / "part.parquet"
    pq.write_table(table, path, row_group_size=2)
    return path.read_bytes()


def serve(content, seen):
    def reply(request):
        if "Range" not in request.headers:
            return httpx.Response(200, text=f"<Prefix>release/{RELEASE}/</Prefix>")
        start, stop = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
        seen.append((start, stop))
        return httpx.Response(206, content=content[start:stop + 1])
    return reply


@respx.mock
def test_site_query_reads_only_matching_features(tmp_path, monkeypatch):
    content, seen = parquet_bytes(tmp_path), []
    respx.get(url__startswith=overture.BUCKET).mock(side_effect=serve(content, seen))
    source = OvertureSource(tmp_path / "cache")
    monkeypatch.setattr(source, "index", lambda kind, release: [
        ["near", len(content), 9, 49, 11, 51], ["elsewhere", len(content), 80, 1, 81, 2]])
    rows, release = source.fetch("building", SITE, ["id", "height", "not_in_schema"])
    assert (release, [row["id"] for row in rows]) == (RELEASE, ["inside"])
    requests = len(seen)
    assert source.fetch("building", SITE, ["id", "height", "not_in_schema"])[0] == rows
    assert len(seen) == requests  # the second answer comes from the cache


@respx.mock
def test_unreachable_bucket_is_a_source_error(tmp_path):
    respx.get(url__startswith=overture.BUCKET).mock(side_effect=httpx.ConnectError("blocked"))
    with pytest.raises(SourceError) as caught:
        OvertureSource(tmp_path).fetch("building", SITE, ["id"])
    assert caught.value.code == "OVERTURE_UNAVAILABLE"


def test_expired_release_falls_back_to_the_newest_one(tmp_path, monkeypatch):
    source = OvertureSource(tmp_path)
    monkeypatch.setattr(source, "releases", lambda: ["2099-01-01.0", "2099-02-01.0"])
    monkeypatch.setattr(source, "build_index", lambda kind, release: [[f"{release}/{kind}", 1, 0, 0, 1, 1]])
    assert source.release() == "2099-02-01.0"
    assert source.index("place", source.release()) == [["2099-02-01.0/place", 1, 0, 0, 1, 1]]
    assert (tmp_path / "index-2099-02-01.0-place.json").exists()


def test_buildings_fall_back_to_overpass(tmp_path):
    class Down:
        def fetch(self, *_):
            raise SourceError("OVERTURE_UNAVAILABLE", "down")

    class Osm:
        def _fetch_payload(self, query):
            ring = [(10.004, 50.004), (10.005, 50.004), (10.005, 50.005), (10.004, 50.004)]
            return {"elements": [{"type": "way", "id": 1, "tags": {"building": "yes"},
                                  "geometry": [{"lon": x, "lat": y} for x, y in ring]}]}, False

    found = BuildingSource(Down(), Osm(), 10).fetch(SITE, (700, 1100))
    assert (found.source_name, found.buildings[0].osm_id) == ("OpenStreetMap buildings", "osm:way/1")


def test_overture_rows_keep_source_record_and_height_origin():
    def row(identifier, sources, **values):
        return {"id": identifier, "sources": sources,
                "geometry": shapely.geometry.mapping(box(10.004, 50.004, 10.005, 50.005)), **values}

    osm = {"property": "", "dataset": "OpenStreetMap", "record_id": "w7@3", "update_time": "2026-01-02T0"}
    rows = [row("a", [osm, {"property": "/properties/height", "dataset": "USGS Lidar"}], height=50.0),
            row("b", [{"property": "", "dataset": "Microsoft ML Buildings"}], height=10.0),
            row("c", [osm], num_floors=5), row("d", [osm], is_underground=True)]
    found = {item.height_source: item for item in parse_overture(rows, SITE, (700, 1100), 10, RELEASE).buildings}
    assert set(found) == {"lidar", "ml_height", "osm_levels"}
    assert (found["lidar"].osm_id, found["lidar"].updated_at) == ("osm:way/7", "2026-01-02")
    assert found["ml_height"].osm_id == "overture:b"
    assert found["lidar"].height_high - found["lidar"].height_low < 3
    assert (found["osm_levels"].height_low, found["osm_levels"].height_high) == (14, 21)


def square(x, side=20, height=0.0):
    known = height > 0
    return Building(str(x), Polygon([(x, 0), (x + side, 0), (x + side, side), (x, side)]), height,
                    "osm_height" if known else "missing", height, height)


def test_missing_heights_become_intervals_and_follow_neighbours():
    alone = square(0)
    estimate_heights([alone], 1000)
    assert alone.height_source == "estimated_area"
    assert alone.height_m == pytest.approx(area_estimate(400)[1])
    assert alone.height_low < alone.height_m < alone.height_high

    tall = square(0)
    summary = estimate_heights([tall, *(square(30 * index, height=90) for index in range(1, 9))], 9000)
    assert tall.height_source == "estimated_neighbours"
    assert tall.height_m > alone.height_m * 1.5
    assert (summary["known"], summary["estimated"]) == (8, 1)

    distant = square(0)
    estimate_heights([distant, square(1000, height=90)], 2000)
    assert distant.height_source == "estimated_area"


def test_sparse_sites_use_the_low_rise_prior():
    house = square(0, 10)
    summary = estimate_heights([house], 1_000_000)
    assert (house.height_low, house.height_m, house.height_high) == RURAL_PRIOR_M
    assert (house.height_source, summary["interval"]) == ("assumed_low_rise", "assumed")


def test_packaged_index_covers_every_theme():
    index = overture.json.loads(Path(overture.PACKAGED_INDEX).read_text())
    assert set(index["files"]) == set(overture.THEMES)
    for rows in index["files"].values():
        assert all(len(row) == 6 and math.isfinite(sum(row[1:])) and row[2] < row[4] for row in rows)
