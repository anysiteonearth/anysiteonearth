"""Observed OpenStreetMap building footprints for 1 km site scenes."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from shapely.geometry import Point, Polygon, box
from shapely.geometry.polygon import orient

from .schemas import BBox
from .sources import OSMSource

METRES_PER_LEVEL = 3.2
DEFAULT_HEIGHT_M = 6.0
MAX_HEIGHT_M = 900.0


@dataclass
class Building:
    osm_id: str
    footprint: Polygon  # local metres: x east, y south, origin at the scene centre
    height_m: float
    height_source: str  # osm_height | osm_levels | assumed_default


@dataclass
class BuildingSet:
    buildings: list[Building] = field(default_factory=list)
    mapped_count: int = 0

    @property
    def omitted_count(self) -> int:
        return self.mapped_count - len(self.buildings)


def building_query(bbox: BBox) -> str:
    return f"""
    [out:json][timeout:40];
    wr["building"]({bbox.south},{bbox.west},{bbox.north},{bbox.east});
    out tags geom;
    """


def positive_number(value: Any) -> float | None:
    text = str(value or "").strip().lower()
    feet = text.endswith(("ft", "'"))
    text = text.removesuffix("ft").removesuffix("'").removesuffix("m").strip()
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number * 0.3048 if feet else number


def building_height(tags: dict[str, str]) -> tuple[float, str]:
    height = positive_number(tags.get("height"))
    if height:
        return min(height, MAX_HEIGHT_M), "osm_height"
    levels = positive_number(tags.get("building:levels"))
    if levels:
        return min(levels * METRES_PER_LEVEL, MAX_HEIGHT_M), "osm_levels"
    return DEFAULT_HEIGHT_M, "assumed_default"


def element_rings(element: dict[str, Any]) -> list[tuple[list[dict[str, float]], list]]:
    """Return (outer ring, holes). Outer rings split across several ways are skipped."""
    if element.get("type") == "way":
        return [(element.get("geometry") or [], [])]
    members = element.get("members") or []
    holes = [item.get("geometry") or [] for item in members if item.get("role") == "inner"]
    return [(item.get("geometry") or [], holes) for item in members
            if item.get("role") in {"outer", ""} and item.get("type") == "way"]


def parse_buildings(payload: dict[str, Any], bbox: BBox, extent: tuple[float, float],
                    limit: int) -> BuildingSet:
    def local(ring: list[dict[str, float]]) -> list[tuple[float, float]]:
        return [((point["lon"] - bbox.west) / (bbox.east - bbox.west) * extent[0] - extent[0] / 2,
                 (bbox.north - point["lat"]) / (bbox.north - bbox.south) * extent[1] - extent[1] / 2)
                for point in ring if point]

    area = box(-extent[0] / 2, -extent[1] / 2, extent[0] / 2, extent[1] / 2)
    found: list[Building] = []
    for element in payload.get("elements", []):
        tags = element.get("tags") or {}
        if tags.get("building", "no") == "no":
            continue
        height, source = building_height(tags)
        for index, (outer, holes) in enumerate(element_rings(element)):
            if len(outer) < 4 or outer[0] != outer[-1]:
                continue
            shape = Polygon(local(outer))
            shape = shape if shape.is_valid else shape.buffer(0)
            for hole in holes:
                if len(hole) >= 4 and hole[0] == hole[-1]:
                    shape = shape.difference(Polygon(local(hole)).buffer(0))
            clipped = shape.intersection(area)
            parts = [part for part in getattr(clipped, "geoms", [clipped])
                     if isinstance(part, Polygon) and part.area >= 4]
            for part_index, part in enumerate(parts):
                suffix = "" if index == part_index == 0 else f":{index}.{part_index}"
                found.append(Building(f"{element['type']}/{element['id']}{suffix}",
                                      orient(part), height, source))
    # When a dense district exceeds the budget, keep the volumes that shape the site.
    found.sort(key=lambda item: (-item.footprint.area * item.height_m, item.osm_id))
    return BuildingSet(found[:limit], len(found))


class OsmBuildingSource:
    name = "OpenStreetMap buildings"

    def __init__(self, osm: OSMSource, limit: int) -> None:
        self.osm, self.limit = osm, limit

    def fetch(self, bbox: BBox, extent: tuple[float, float]) -> BuildingSet:
        payload, _ = self.osm._fetch_payload(building_query(bbox))
        return parse_buildings(payload, bbox, extent, self.limit)


def footprint_samples(shape: Polygon, step: float) -> list[tuple[float, float]]:
    """Regular points inside a footprint; always at least one."""
    west, north, east, south = shape.bounds
    columns = max(1, math.ceil((east - west) / step))
    rows = max(1, math.ceil((south - north) / step))
    points = [(west + (column + .5) * (east - west) / columns,
               north + (row + .5) * (south - north) / rows)
              for row in range(rows) for column in range(columns)]
    inside = [point for point in points if shape.contains(Point(point))]
    if inside:
        return inside
    centre = shape.representative_point()
    return [(centre.x, centre.y)]
