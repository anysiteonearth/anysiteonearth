"""Roads, transit, places and water around a site, and the compact file the workbench analyses."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from shapely.geometry import LineString, Point, Polygon, shape
from shapely import transform

from .buildings import Building, projector, scene_area
from .overture import OvertureSource
from .population import PopulationGrid
from .schemas import BBox
from .sources import SourceError

ROAD_CLASSES = {"motorway", "trunk", "primary", "secondary", "tertiary", "residential",
                "living_street", "unclassified", "service", "pedestrian", "footway", "steps",
                "path", "cycleway", "track"}
TRANSIT_CLASSES = {"bus_stop", "bus_station", "subway_station", "railway_station", "railway_halt",
                   "ferry_terminal", "tram_stop", "airport"}
WATER_SKIP = {"ocean"}
MIN_PLACE_CONFIDENCE = .5
MAX_PLACES = 2500
# First matching word wins, so specific words come before general ones.
PLACE_GROUPS = (
    ("transport", ("train_station", "bus_station", "transit", "airport", "ferry")),
    ("parking", ("parking", "gas_station", "charging")),
    ("lodging", ("hotel", "hostel", "motel", "resort", "lodging", "accommodation")),
    ("cafe", ("coffee", "cafe", "tea_room", "bakery", "beverage", "dessert")),
    ("food", ("restaurant", "food", "eatery", "bar", "pub", "bistro", "diner")),
    ("health", ("hospital", "clinic", "pharmacy", "doctor", "dentist", "dental", "health", "medical",
                "care_facility")),
    ("education", ("school", "college", "university", "education", "kindergarten", "library")),
    ("finance", ("bank", "atm", "credit_union", "insurance", "financial")),
    ("leisure", ("park", "museum", "theat", "cinema", "gym", "fitness", "sport", "venue", "arcade",
                 "attraction", "historic", "arts", "gallery", "club")),
    ("retail", ("shop", "store", "mall", "market", "retail", "dealer", "boutique")),
    ("office", ("office", "business", "corporate", "government", "professional", "company", "service")),
)


def place_group(category: str | None) -> str:
    text = (category or "").lower()
    return next((name for name, words in PLACE_GROUPS if any(word in text for word in words)), "other")


def primary_name(row: dict[str, Any]) -> str | None:
    return (row.get("names") or {}).get("primary")


def updated(row: dict[str, Any]) -> str | None:
    times = [item["update_time"][:10] for item in row.get("sources") or [] if item.get("update_time")]
    return times[0] if times else None


def flat(points: Any) -> list[float]:
    """Interleaved x, z in decimetre precision keeps the file small."""
    return [round(value, 1) for point in points for value in point[:2]]


class SiteContextSource:
    def __init__(self, overture: OvertureSource) -> None:
        self.overture = overture

    def fetch(self, bbox: BBox, extent: tuple[float, float]) -> dict[str, Any]:
        """Return every layer with its own state, so one failed layer never empties the others."""
        local, area = projector(bbox, extent), scene_area(extent)

        def clip(row: dict[str, Any]) -> list[Any]:
            geometry = transform(shape(row["geometry"]),
                                 lambda points: [local(lon, lat) for lon, lat in points])
            if not geometry.is_valid:
                geometry = geometry.buffer(0)
            clipped = geometry.intersection(area)
            return [part for part in getattr(clipped, "geoms", [clipped]) if not part.is_empty]

        readers = {"roads": (self._roads, "segment", ["id", "subtype", "class", "names", "sources"]),
                   "places": (self._places, "place",
                              ["id", "names", "basic_category", "confidence", "sources"]),
                   "transit": (self._transit, "infrastructure",
                               ["id", "subtype", "class", "names", "sources"]),
                   "water": (self._water, "water", ["id", "subtype", "class", "names", "sources"])}
        def read(name: str) -> tuple[list[dict[str, Any]], str, str | None]:
            reader, kind, columns = readers[name]
            try:
                rows, release = self.overture.fetch(kind, bbox, columns)
                found = [item for row in rows for item in reader(row, clip)]
                return found, "observed" if found else "no_records", release
            except SourceError:
                return [], "unavailable", None

        output: dict[str, Any] = {"layers": {}, "states": {}, "release": None, "warnings": []}
        with ThreadPoolExecutor(len(readers)) as executor:
            results = dict(zip(readers, executor.map(read, readers)))
        for name, (found, state, release) in results.items():
            output["layers"][name], output["states"][name] = found, state
            output["release"] = output["release"] or release
            if state == "unavailable":
                output["warnings"].append({"code": f"{name.upper()}_UNAVAILABLE", "retryable": True,
                                           "message": f"The {name} layer could not be read"})
        places = output["layers"]["places"]
        output["place_total"] = len(places)
        if len(places) > MAX_PLACES:
            # Offices dominate dense districts, so they give way to visitor-facing places first.
            places.sort(key=lambda item: (item["group"] in {"office", "other"}, -item["confidence"]))
            output["layers"]["places"] = places[:MAX_PLACES]
            output["warnings"].append({"code": "PLACE_LIMIT", "retryable": False,
                "message": f"{len(places) - MAX_PLACES} places were omitted, offices first"})
        return output

    @staticmethod
    def _roads(row: dict[str, Any], clip: Any) -> list[dict[str, Any]]:
        if row.get("subtype") != "road" or row.get("class") not in ROAD_CLASSES:
            return []
        return [{"id": row["id"], "class": row["class"], "name": primary_name(row),
                 "line": flat(part.simplify(.5).coords), "updated_at": updated(row)}
                for part in clip(row) if isinstance(part, LineString) and part.length > 2]

    @staticmethod
    def _places(row: dict[str, Any], clip: Any) -> list[dict[str, Any]]:
        if (row.get("confidence") or 0) < MIN_PLACE_CONFIDENCE:
            return []
        return [{"id": row["id"], "name": primary_name(row), "category": row.get("basic_category"),
                 "group": place_group(row.get("basic_category")), "at": flat([(part.x, part.y)]),
                 "confidence": round(row["confidence"], 2), "updated_at": updated(row)}
                for part in clip(row) if isinstance(part, Point)]

    @staticmethod
    def _transit(row: dict[str, Any], clip: Any) -> list[dict[str, Any]]:
        if row.get("class") not in TRANSIT_CLASSES:
            return []
        parts = clip(row)[:1]
        return [{"id": row["id"], "class": row["class"], "name": primary_name(row),
                 "at": flat([part.centroid.coords[0]]), "updated_at": updated(row)} for part in parts]

    @staticmethod
    def _water(row: dict[str, Any], clip: Any) -> list[dict[str, Any]]:
        if row.get("subtype") in WATER_SKIP:
            return []
        output = []
        for part in clip(row):
            base = {"id": row["id"], "class": row.get("class"), "name": primary_name(row),
                    "updated_at": updated(row)}
            if isinstance(part, Polygon) and part.area > 20:
                output.append({**base, "ring": flat(part.simplify(1).exterior.coords)})
            elif isinstance(part, LineString) and part.length > 5:
                output.append({**base, "line": flat(part.simplify(1).coords)})
        return output


def building_record(item: Building) -> dict[str, Any]:
    return {"id": item.osm_id, "ring": flat(item.footprint.exterior.coords[:-1]),
            **({"holes": [flat(hole.coords[:-1]) for hole in item.footprint.interiors]}
               if item.footprint.interiors else {}),
            "h": round(item.height_m, 1), "lo": round(item.height_low, 1),
            "hi": round(item.height_high, 1), "basis": item.height_source, "name": item.name,
            "use": item.use, "dataset": item.dataset, "updated_at": item.updated_at}


def site_document(manifest: dict[str, Any], buildings: list[Building],
                  context: dict[str, Any], population: PopulationGrid | None = None) -> dict[str, Any]:
    """Everything the browser needs to draw and analyse the site: scene metres, x east, z south."""
    elevation = manifest["elevation"]
    return {
        "type": "SiteModel", "version": "site_model_1", "scene_id": manifest["scene_id"],
        "generated_at": manifest["generated_at"], "extent": manifest["extent"],
        "extent_m": manifest["extent_m"], "origin": manifest["origin"],
        "terrain": {"size": elevation["grid_size"], "values_m": elevation["values_m"],
                    "built_fraction": elevation["built_fraction"],
                    "horizon_deg": elevation["horizon_deg"]},
        "buildings": [building_record(item) for item in buildings],
        **context["layers"], "states": context["states"],
        "place_total": context["place_total"],
        "population": population.record() if population else None,
        "sources": manifest["sources"], "warnings": manifest["warnings"],
    }
