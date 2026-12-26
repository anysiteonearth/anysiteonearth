"""Observed building footprints for 1 km site scenes, from Overture Maps or OpenStreetMap."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Callable

from shapely import transform
from shapely.geometry import Point, Polygon, box, shape
from shapely.geometry.polygon import orient

from .schemas import BBox
from .overture import OvertureSource
from .sources import OSMSource, SourceError

METRES_PER_LEVEL = 3.2
LEVEL_HEIGHT_RANGE_M = (2.8, 4.2)
MAX_HEIGHT_M = 900.0


@dataclass
class Building:
    osm_id: str
    footprint: Polygon  # local metres: x east, y south, origin at the scene centre
    height_m: float
    # osm_height | osm_levels | lidar | ml_height, or missing until heights.py estimates it:
    # estimated_neighbours | estimated_area | assumed_low_rise
    height_source: str
    height_low: float = 0
    height_high: float = 0
    name: str | None = None
    use: str | None = None
    dataset: str = "OpenStreetMap"
    updated_at: str | None = None


@dataclass
class BuildingSet:
    buildings: list[Building] = field(default_factory=list)
    mapped_count: int = 0
    source_name: str = "OpenStreetMap buildings"
    release: str | None = None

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


def building_height(tags: dict[str, Any], measured_by: str = "osm_height"
                    ) -> tuple[float, float, float, str]:
    """Return (height, low, high, source). Intervals on recorded heights are engineering margins."""
    height = positive_number(tags.get("height"))
    if height and height <= MAX_HEIGHT_M:
        margin = max(1.0, height * {"lidar": .02, "ml_height": .3}.get(measured_by, .1))
        return height, min(height, max(1.0, height - margin)), height + margin, measured_by
    levels = positive_number(tags.get("building:levels"))
    if levels and levels * METRES_PER_LEVEL <= MAX_HEIGHT_M:
        low, high = (levels * value for value in LEVEL_HEIGHT_RANGE_M)
        return levels * METRES_PER_LEVEL, low, high, "osm_levels"
    return 0, 0, 0, "missing"


def element_rings(element: dict[str, Any]) -> list[tuple[list[dict[str, float]], list]]:
    """Return (outer ring, holes). Outer rings split across several ways are skipped."""
    if element.get("type") == "way":
        return [(element.get("geometry") or [], [])]
    members = element.get("members") or []
    holes = [item.get("geometry") or [] for item in members if item.get("role") == "inner"]
    return [(item.get("geometry") or [], holes) for item in members
            if item.get("role") in {"outer", ""} and item.get("type") == "way"]


def ranked(found: list[Building], limit: int, **details: Any) -> BuildingSet:
    # When a dense district exceeds the budget, keep the volumes that shape the site.
    found.sort(key=lambda item: (-item.footprint.area * max(item.height_m, 6), item.osm_id))
    return BuildingSet(found[:limit], len(found), **details)


def clipped_parts(outline: Any, area: Polygon) -> list[Polygon]:
    clipped = (outline if outline.is_valid else outline.buffer(0)).intersection(area)
    return [orient(part) for part in getattr(clipped, "geoms", [clipped])
            if isinstance(part, Polygon) and part.area >= 4]


def projector(bbox: BBox, extent: tuple[float, float]) -> Callable[[float, float], tuple[float, float]]:
    """Map WGS84 to scene metres: x east, z south, origin at the centre."""
    return lambda lon, lat: (
        (lon - bbox.west) / (bbox.east - bbox.west) * extent[0] - extent[0] / 2,
        (bbox.north - lat) / (bbox.north - bbox.south) * extent[1] - extent[1] / 2)


def scene_area(extent: tuple[float, float]) -> Polygon:
    return box(-extent[0] / 2, -extent[1] / 2, extent[0] / 2, extent[1] / 2)


def parse_buildings(payload: dict[str, Any], bbox: BBox, extent: tuple[float, float],
                    limit: int) -> BuildingSet:
    local, area = projector(bbox, extent), scene_area(extent)

    def ring_points(ring: list[dict[str, float]]) -> list[tuple[float, float]]:
        return [local(point["lon"], point["lat"]) for point in ring if point]

    found: list[Building] = []
    for element in payload.get("elements", []):
        tags = element.get("tags") or {}
        if tags.get("building", "no") == "no":
            continue
        height, low, high, source = building_height(tags)
        use = tags["building"] if tags["building"] != "yes" else None
        for index, (outer, holes) in enumerate(element_rings(element)):
            if len(outer) < 4 or outer[0] != outer[-1]:
                continue
            outline = Polygon(ring_points(outer)).buffer(0)
            for hole in holes:
                if len(hole) >= 4 and hole[0] == hole[-1]:
                    outline = outline.difference(Polygon(ring_points(hole)).buffer(0))
            for part_index, part in enumerate(clipped_parts(outline, area)):
                suffix = "" if index == part_index == 0 else f":{index}.{part_index}"
                found.append(Building(f"osm:{element['type']}/{element['id']}{suffix}", part, height,
                                      source, low, high, tags.get("name"), use))
    return ranked(found, limit)


OSM_TYPES = {"n": "node", "w": "way", "r": "relation"}


def overture_id(row: dict[str, Any], source: dict[str, Any]) -> str:
    """Keep the OpenStreetMap id when there is one, so users can open and correct the record."""
    record = str(source.get("record_id") or "")
    if source.get("dataset") == "OpenStreetMap" and record[:1] in OSM_TYPES:
        return f"osm:{OSM_TYPES[record[0]]}/{record[1:].split('@')[0]}"
    return f"overture:{row['id']}"


def height_dataset(sources: list[dict[str, Any]]) -> str:
    dataset = next((item["dataset"] for item in sources
                    if "height" in str(item.get("property") or "")), sources[0]["dataset"])
    if "lidar" in dataset.lower():
        return "lidar"
    return "osm_height" if dataset == "OpenStreetMap" else "ml_height"


def parse_overture(rows: list[dict[str, Any]], bbox: BBox, extent: tuple[float, float], limit: int,
                   release: str) -> BuildingSet:
    local, area = projector(bbox, extent), scene_area(extent)
    found: list[Building] = []
    for row in rows:
        if row.get("is_underground"):
            continue
        sources = row.get("sources") or [{"dataset": "unknown"}]
        height, low, high, source = building_height(
            {"height": row.get("height"), "building:levels": row.get("num_floors")},
            height_dataset(sources))
        geometry = transform(shape(row["geometry"]),
                             lambda points: [local(lon, lat) for lon, lat in points])
        for index, part in enumerate(clipped_parts(geometry, area)):
            found.append(Building(
                overture_id(row, sources[0]) + (f":{index}" if index else ""), part, height, source,
                low, high, (row.get("names") or {}).get("primary"),
                row.get("class") or row.get("subtype"), sources[0]["dataset"],
                (sources[0].get("update_time") or "")[:10] or None))
    return ranked(found, limit, source_name="Overture Maps buildings", release=release)


class BuildingSource:
    """Overture first; the public Overpass servers remain as a fallback."""

    columns = ["id", "height", "num_floors", "names", "class", "subtype", "sources", "is_underground"]

    def __init__(self, overture: OvertureSource, osm: OSMSource, limit: int) -> None:
        self.overture, self.osm, self.limit = overture, osm, limit

    def fetch(self, bbox: BBox, extent: tuple[float, float]) -> BuildingSet:
        try:
            rows, release = self.overture.fetch("building", bbox, self.columns)
            return parse_overture(rows, bbox, extent, self.limit, release)
        except SourceError:
            payload, _ = self.osm._fetch_payload(building_query(bbox))
            return parse_buildings(payload, bbox, extent, self.limit)


def footprint_samples(footprint: Polygon, step: float) -> list[tuple[float, float]]:
    """Regular points inside a footprint; always at least one."""
    west, north, east, south = footprint.bounds
    columns = max(1, math.ceil((east - west) / step))
    rows = max(1, math.ceil((south - north) / step))
    points = [(west + (column + .5) * (east - west) / columns,
               north + (row + .5) * (south - north) / rows)
              for row in range(rows) for column in range(columns)]
    inside = [point for point in points if footprint.contains(Point(point))]
    if inside:
        return inside
    centre = footprint.representative_point()
    return [(centre.x, centre.y)]
