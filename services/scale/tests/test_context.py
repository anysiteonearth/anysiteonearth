import json
from uuid import uuid4

import shapely
from shapely.geometry import LineString, Point, box

from scale.context import SiteContextSource, place_group
from scale.schemas import BBox
from scale.sources import SourceError
from test_scene import StubBuildings, scene_request, stub_compiler, way

SITE = BBox(west=10.0, south=50.0, east=10.01, north=50.01)
OSM = [{"property": "", "dataset": "OpenStreetMap", "update_time": "2026-05-01T00:00:00Z"}]


def row(geometry, **values):
    return {"id": "x", "geometry": shapely.geometry.mapping(geometry), "sources": OSM, **values}


class Overture:
    def __init__(self, broken=()):
        self.broken = broken

    def fetch(self, kind, bbox, columns):
        if kind in self.broken:
            raise SourceError("OVERTURE_UNAVAILABLE", "down")
        return {
            "segment": [
                row(LineString([(9.99, 50.005), (10.02, 50.005)]), subtype="road", **{"class": "primary"},
                    names={"primary": "Main"}),
                row(LineString([(10.0, 50.0), (10.01, 50.01)]), subtype="rail", **{"class": "subway"})],
            "place": [
                row(Point(10.005, 50.005), basic_category="coffee_shop", confidence=.9),
                row(Point(10.005, 50.005), basic_category="hotel", confidence=.2),
                row(Point(10.5, 50.5), basic_category="hotel", confidence=.9)],
            "infrastructure": [
                row(Point(10.0025, 50.0075), subtype="transit", **{"class": "bus_stop"}),
                row(Point(10.0025, 50.0075), subtype="barrier", **{"class": "fence"})],
            "water": [
                row(box(9.9, 49.9, 10.002, 50.1), subtype="river", **{"class": "river"}),
                row(box(9, 49, 11, 51), subtype="ocean", **{"class": "ocean"})],
        }[kind], "2026-12-16.0"


def test_layers_are_clipped_filtered_and_dated():
    found = SiteContextSource(Overture()).fetch(SITE, (700, 1100))
    layers = found["layers"]
    assert [item["name"] for item in layers["roads"]] == ["Main"]
    assert layers["roads"][0]["line"] == [-350, 0, 350, 0]
    assert layers["roads"][0]["updated_at"] == "2026-05-01"
    assert [item["group"] for item in layers["places"]] == ["cafe"]
    assert layers["transit"][0]["at"] == [-175, -275]
    assert len(layers["water"]) == 1 and max(layers["water"][0]["ring"][::2]) == -210
    assert set(found["states"].values()) == {"observed"}


def test_one_failed_layer_does_not_hide_the_others():
    found = SiteContextSource(Overture(broken=("place",))).fetch(SITE, (700, 1100))
    assert (found["states"]["places"], found["states"]["roads"]) == ("unavailable", "observed")
    assert [item["code"] for item in found["warnings"]] == ["PLACES_UNAVAILABLE"]


def test_dense_districts_keep_visitor_facing_places(monkeypatch):
    monkeypatch.setattr("scale.context.MAX_PLACES", 2)
    overture = Overture()
    overture.fetch = lambda kind, *_: ([row(Point(10.005, 50.005), basic_category=name, confidence=score)
        for name, score in (("corporate_office", .99), ("hotel", .6), ("cafe", .7))]
        if kind == "place" else [], "r")
    found = SiteContextSource(overture).fetch(SITE, (700, 1100))
    assert [item["group"] for item in found["layers"]["places"]] == ["cafe", "lodging"]
    assert (found["place_total"], found["warnings"][0]["code"]) == (3, "PLACE_LIMIT")


def test_place_groups():
    assert [place_group(name) for name in ("fast_food_restaurant", "shopping_mall", "park", None,
                                           "outpatient_care_facility", "parking")] == [
        "food", "retail", "leisure", "other", "health", "parking"]


def test_site_file_carries_heights_terrain_and_sources(tmp_path):
    compiler = stub_compiler(tmp_path)
    compiler.buildings = StubBuildings({"elements": [
        way(111.8280, 27.5980, 111.8282, 27.5981, 1, height="30"), way(111.8250, 27.5980, 111.8252, 27.5981, 2)]})
    manifest = compiler.compile(uuid4(), scene_request(), lambda *_: None)["manifest"]
    site = json.loads((tmp_path / manifest["scene_id"] / "site.json").read_text())
    known, estimated = sorted(site["buildings"], key=lambda item: item["basis"], reverse=True)
    assert (known["h"], known["lo"], known["hi"], len(known["ring"])) == (30, 27, 33, 8)
    assert estimated["basis"] == "assumed_low_rise" and estimated["lo"] < estimated["hi"]
    assert len(site["terrain"]["values_m"]) == site["terrain"]["size"] ** 2
    assert site["sources"] == manifest["sources"]
