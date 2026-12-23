from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
import json
import math
from pathlib import Path
import random
from typing import Any, Callable
from uuid import UUID

import httpx
import numpy as np
from PIL import Image
from shapely.geometry import Point
from shapely.strtree import STRtree

from .buildings import Building, BuildingSet, BuildingSource, footprint_samples
from .config import Settings
from .context import SiteContextSource, site_document
from .heights import estimate_heights
from .imagery import SceneImage, create_imagery
from .population import PopulationSource
from .overture import OvertureSource
from .schemas import SceneCreate
from .sources import OSMSource, SourceError
from .terrain import TerrainSource


SH_C0 = 0.28209479177387814
VISIBLE_OPACITY_LOGIT = 4.0
HIDDEN_OPACITY_LOGIT = -20.0
# Colour follows the imagery grid; relief stays interpolated from the ~30 m DEM.
SURFACE_SPACING_M = {"draft": 10.0, "standard": 5.0}


class SceneError(RuntimeError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.retryable = code, retryable


class SiteSceneCompiler:
    """Compile an editable Gaussian scene that keeps observation and inference apart.

    Terrain and OpenStreetMap buildings form the observed layer. Regional priors only
    populate the inferred layer, which is written to the asset but hidden by default.
    """

    version = "site_scene_0.3"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.terrain = TerrainSource(TerrariumDemSource(settings.request_timeout_seconds))
        self.imagery = create_imagery(settings.scene_imagery, settings.request_timeout_seconds)
        self.overture = OvertureSource(settings.cache_dir / "overture", settings.request_timeout_seconds)
        self.buildings = BuildingSource(self.overture, OSMSource(
            settings.overpass_endpoints, settings.request_timeout_seconds, settings.max_segments,
            settings.cache_dir / "osm", settings.overpass_retries,
            settings.overpass_cache_ttl_hours), settings.scene_max_buildings)
        self.context = SiteContextSource(self.overture)
        self.population = PopulationSource()
        self.profile_provider = RegionProfileProvider(settings)
        settings.scene_asset_dir.mkdir(parents=True, exist_ok=True)

    def _imagery(self, request: SceneCreate, extent: tuple[float, float]) -> SceneImage | None:
        try:
            return self.imagery.fetch(request.bbox, extent) if self.imagery else None
        except (httpx.HTTPError, OSError):
            return None

    def compile(self, scene_id: UUID, request: SceneCreate,
                progress: Callable[[str, int], None]) -> dict[str, Any]:
        progress("acquiring_buildings", 15)
        warnings: list[dict[str, Any]] = []
        extent = local_extent_m(request)
        try:
            mapped = self.buildings.fetch(request.bbox, extent)
            building_state = "observed" if mapped.buildings else "no_records"
        except SourceError as error:
            mapped, building_state = BuildingSet(), "unavailable"
            warnings.append({"code": error.code, "message": str(error), "retryable": error.retryable})
        heights = estimate_heights(mapped.buildings, extent[0] * extent[1])
        if mapped.omitted_count:
            warnings.append({"code": "BUILDING_LIMIT", "retryable": False,
                "message": f"{mapped.omitted_count} smaller buildings were omitted"})

        progress("sampling_ground_terrain", 26)
        grid_size = 33 if request.quality.value == "draft" else 49
        points, center = geographic_grid(request, grid_size)
        terrain = self.terrain.fetch(request.bbox, extent, mapped.buildings, points, grid_size)
        if terrain is None:
            raise SceneError("DEM_UNAVAILABLE", "No elevation samples are available for this site", True)
        elevations, observed_fraction = terrain.values, terrain.observed_fraction
        terrain_state = "observed" if observed_fraction == 1 else "partially_observed"
        if observed_fraction < 1:
            warnings.append({"code": "DEM_PARTIAL_COVERAGE", "retryable": True,
                "message": f"{1 - observed_fraction:.0%} of elevation samples were missing "
                           "and copied from the nearest valid sample"})
        terrain.horizon_deg = self.terrain.horizon(
            request.bbox, sample_grid(elevations, grid_size, extent, 0, 0) + min(elevations))
        if terrain.horizon_deg is None:
            warnings.append({"code": "HORIZON_UNAVAILABLE", "retryable": True,
                "message": "Hills beyond the scene could not be read, so sunlight may be overestimated"})

        progress("reading_surroundings", 32)
        context = self.context.fetch(request.bbox, extent)
        warnings += context["warnings"]
        population = None
        population_state = "observed"
        try:
            population = self.population.fetch(request.bbox)
        except SourceError as error:
            population_state = "unavailable" if error.retryable else "no_records"
            if error.retryable:
                warnings.append({"code": error.code, "message": str(error), "retryable": True})

        progress("classifying_regional_archetype", 38)
        rng = random.Random(request.seed)
        gaussians: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []

        bbox = request.bbox.model_dump()
        spacing = SURFACE_SPACING_M[request.quality.value]
        columns, rows = (max(2, round(side / spacing) + 1) for side in extent)
        imagery = self._imagery(request, extent)
        satellite_colors = list(imagery.image.resize(
            (columns, rows), Image.Resampling.BOX).getdata()) if imagery else None
        if not imagery:
            warnings.append({"code": "IMAGERY_UNAVAILABLE", "retryable": True,
                "message": "Satellite imagery is unavailable; terrain uses a seasonal placeholder colour"})
        profile = self.profile_provider.classify(request, imagery)

        progress("compiling_gaussian_terrain", 48)
        terrain_splats(gaussians, elevations, grid_size, extent, request.season, columns, rows,
                       satellite_colors)
        groups.append(group("terrain", "terrain", 0, len(gaussians), terrain_state,
                            terrain.confidence))

        progress("placing_semantic_splats", 63)
        objects: list[dict[str, Any]] = []

        def add_object(object_id: str, kind: str, start: int, position: tuple[float, float, float],
                       provenance: dict[str, Any], **details: Any) -> None:
            visible = provenance["state"] == "observed"
            for item in gaussians[start:]:
                item["visible"] = visible
            groups.append(group(object_id, kind, start, len(gaussians), provenance["state"],
                                provenance["confidence"], visible))
            objects.append({
                "id": object_id, "kind": kind, "group_id": object_id,
                "transform": {"position": [round(value, 2) for value in position],
                              "rotation": [0, 0, 0], "scale": [1, 1, 1]},
                "visible": visible, "provenance": provenance, **details,
            })

        for building in mapped.buildings:
            start = len(gaussians)
            position = mapped_building_splats(gaussians, building, elevations, grid_size, extent)
            estimated = building.height_source.startswith(("estimated", "assumed"))
            add_object(f"building:{building.osm_id}", "building", start, position, {
                "geometry": "mapped_footprint", "height": building.height_source,
                "appearance": "generated", "state": "observed",
                "confidence": .5 if estimated else .8, "dataset": building.dataset,
                "updated_at": building.updated_at,
            }, height_m=round(building.height_m, 1), name=building.name,
                height_range_m=[round(building.height_low, 1), round(building.height_high, 1)])

        # Regional priors never stand in for observations: they stay hidden until asked for.
        prior_buildings = 0 if mapped.buildings else max(4, min(40, int(profile.get("building_count", 12))))
        vegetation_count = max(12, min(120, int(profile.get("vegetation_clusters", 34))))
        footprints = [building.footprint for building in mapped.buildings]
        index_tree = STRtree(footprints)
        for index in range(prior_buildings + vegetation_count):
            x = rng.uniform(-extent[0] * .44, extent[0] * .44)
            z = rng.uniform(-extent[1] * .44, extent[1] * .44)
            if len(index_tree.query(Point(x, z), predicate="intersects")):
                continue
            y = sample_grid(elevations, grid_size, extent, x, z)
            kind = "building" if index < prior_buildings else "vegetation"
            kind_index = index if kind == "building" else index - prior_buildings
            start = len(gaussians)
            if kind == "building":
                building_splats(gaussians, x, y, z, rng)
            else:
                tree_splats(gaussians, x, y, z, rng, request.season)
            add_object(f"{kind}:{kind_index}", kind, start, (x, y, z), {
                "geometry": "regional_prior", "appearance": "generated",
                "state": "inferred", "confidence": .42})

        progress("encoding_gaussian_assets", 78)
        asset_dir = self.settings.scene_asset_dir / str(scene_id)
        asset_dir.mkdir(parents=True, exist_ok=True)
        ply_path = asset_dir / "scene.ply"
        write_gaussian_ply(ply_path, gaussians)
        if imagery:
            imagery.image.save(asset_dir / "imagery.png", optimize=True)

        manifest = {
            "type": "SiteScene", "version": self.version, "scene_id": str(scene_id),
            "revision": 0, "crs": "LOCAL_ENU", "source_crs": "EPSG:4326",
            "origin": {"lng": center[0], "lat": center[1], "elevation_m": min(elevations)},
            "extent": bbox, "extent_m": {"width": round(extent[0], 2), "height": round(extent[1], 2)},
            "seed": request.seed, "season": request.season, "archetype": request.archetype,
            "region_profile": profile,
            "elevation": {"observed_fraction": round(observed_fraction, 4),
                          "min_m": round(min(elevations), 2), "max_m": round(max(elevations), 2),
                          "grid_size": grid_size, "values_m": [round(value, 2) for value in elevations],
                          "surface": "ground_estimate", "built_fraction": round(terrain.built_fraction, 3),
                          "lowered_mean_m": round(terrain.lowered_mean_m, 2),
                          "horizon_deg": terrain.horizon_deg},
            "gaussian": {
                "primary_visual": True, "format": "3dgs-ply", "asset": f"/v1/scenes/{scene_id}/assets/scene.ply",
                "count": len(gaussians), "groups": groups,
                "standards": ["KHR_gaussian_splatting", "SPZ-ready"],
            },
            "proxy_geometry": {"terrain": "height_grid", "collision": True,
                               "measurement": "approximate_from_observed_dem"},
            "objects": objects,
            "environment": {"season": request.season, "weather": "clear", "time_of_day": 15},
            "sources": [
                {"name": terrain.source, "state": terrain_state, "native_resolution_m": 30,
                 "quality": terrain.confidence, "observed_fraction": round(observed_fraction, 4),
                 "captured_at": None, "license": "open, attribution required"},
                imagery_record(imagery, scene_id, spacing),
                {"name": mapped.source_name, "state": building_state,
                 "license": "ODbL 1.0", "mapped_count": mapped.mapped_count,
                 "shown_count": len(mapped.buildings), "captured_at": None,
                 "release": mapped.release, "heights": heights},
                *({"name": f"Overture Maps {name}", "state": state, "release": context["release"],
                   "license": "CDLA-Permissive 2.0 / Apache 2.0" if name == "places" else "ODbL 1.0",
                   "shown_count": len(context["layers"][name]), "captured_at": None}
                  for name, state in context["states"].items()),
                {"name": PopulationSource.name, "state": population_state, "license": "CC BY 4.0",
                 "attribution": "European Commission, Joint Research Centre",
                 "captured_at": None, "reference_year": 2020, "native_resolution_m": 90},
                {"name": "south_china_rural_v1", "state": "inferred",
                 "quality": .42, "visible_by_default": False},
            ],
            "warnings": warnings,
            "capabilities": {"manual_gaussian_edit": True,
                             "ai_gaussian_edit": self.settings.scene_gpu_enabled,
                             "capture_reconstruction": self.settings.scene_gpu_enabled},
            "operations": [], "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        (asset_dir / "site.json").write_text(
            json.dumps(site_document(manifest, mapped.buildings, context, population), ensure_ascii=False,
                       separators=(",", ":")), encoding="utf-8")
        (asset_dir / "scene.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        progress("scene_ready", 96)
        return {"manifest": manifest, "assets": {
            **({"imagery": f"/v1/scenes/{scene_id}/assets/imagery.png"} if imagery else {}),
            "scene": f"/v1/scenes/{scene_id}/assets/scene.json",
            "site": f"/v1/scenes/{scene_id}/assets/site.json",
            "gaussian": f"/v1/scenes/{scene_id}/assets/scene.ply",
        }}


def imagery_record(imagery: SceneImage | None, scene_id: UUID, spacing: float) -> dict[str, Any]:
    if imagery is None:
        return {"name": "Satellite imagery", "state": "unavailable", "captured_at": None}
    return {"name": imagery.provider, "state": "observed_satellite", "license": imagery.licence,
            "attribution": imagery.attribution, "captured_at": imagery.captured_at,
            "native_resolution_m": imagery.native_resolution_m, "display_resolution_m": spacing,
            "reference": imagery.reference, "cloud_free_fraction": imagery.cloud_free_fraction,
            "asset": f"/v1/scenes/{scene_id}/assets/imagery.png"}


class TerrariumDemSource:
    name = "AWS Terrain Tiles (Terrarium DEM)"

    def __init__(self, timeout_seconds: float, zoom: int = 13) -> None:
        self.timeout_seconds, self.zoom = timeout_seconds, zoom

    def elevation_profile(self, _bbox: Any,
                          points: list[tuple[float, float]]) -> list[float | None]:
        positions = [self._pixel(lat, lng) for lng, lat in points]
        tiles: dict[tuple[int, int], Image.Image | None] = {}
        for tx, ty, _, _ in positions:
            key = (tx, ty)
            if key in tiles:
                continue
            try:
                url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{self.zoom}/{tx}/{ty}.png"
                response = httpx.get(url, timeout=min(self.timeout_seconds, 25), follow_redirects=True)
                response.raise_for_status()
                tiles[key] = Image.open(BytesIO(response.content)).convert("RGB")
            except Exception:
                tiles[key] = None
        output: list[float | None] = []
        for tx, ty, px, py in positions:
            tile = tiles[(tx, ty)]
            if tile is None:
                output.append(None)
                continue
            red, green, blue = tile.getpixel((px, py))
            output.append(float(red * 256 + green + blue / 256 - 32768))
        return output

    def _pixel(self, lat: float, lng: float) -> tuple[int, int, int, int]:
        n = 2 ** self.zoom
        world_x = (lng + 180) / 360 * n
        phi = math.radians(max(-85.05112878, min(85.05112878, lat)))
        world_y = (1 - math.asinh(math.tan(phi)) / math.pi) / 2 * n
        tx, ty = math.floor(world_x), math.floor(world_y)
        px = max(0, min(255, math.floor((world_x - tx) * 256)))
        py = max(0, min(255, math.floor((world_y - ty) * 256)))
        return tx, ty, px, py


class RegionProfileProvider:
    """OpenAI-compatible vision adapter with a deterministic regional fallback."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def classify(self, request: SceneCreate, imagery: SceneImage | None) -> dict[str, Any]:
        fallback = {"terrain": "hilly_rural", "settlement": "dispersed_village",
                    "building_style": "south_china_masonry", "vegetation": "subtropical_mixed",
                    "building_count": 12, "vegetation_clusters": 34,
                    "provider": "deterministic_archetype", "confidence": .42}
        if not (imagery and self.settings.scene_generation_base_url and
                self.settings.scene_generation_api_key and self.settings.scene_generation_model):
            return fallback
        buffer = BytesIO()
        imagery.image.convert("RGB").save(buffer, "JPEG", quality=88)
        image_url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        endpoint = self.settings.scene_generation_base_url.rstrip("/") + "/chat/completions"
        prompt = (
            "Classify this one-square-kilometre satellite image for a constrained geographic "
            "scene generator. Return only JSON with terrain, settlement, building_style, "
            "vegetation, building_count (4-40), vegetation_clusters (12-120), confidence (0-1). "
            "Do not invent exact observed objects; these values are regional priors."
        )
        try:
            response = httpx.post(endpoint, timeout=45, headers={
                "Authorization": f"Bearer {self.settings.scene_generation_api_key}",
                "Content-Type": "application/json"}, json={
                    "model": self.settings.scene_generation_model,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ]}], "temperature": 0,
                })
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            return {**fallback, **{key: parsed[key] for key in fallback if key in parsed},
                    "provider": self.settings.scene_generation_model}
        except Exception:
            return fallback


def apply_operations(manifest: dict[str, Any], operations: list[dict[str, Any]], revision: int) -> dict[str, Any]:
    output = deepcopy(manifest)
    by_id = {item["id"]: item for item in output.get("objects", [])}
    for operation in operations:
        kind, payload = operation["type"], operation.get("payload", {})
        targets = [by_id[item] for item in operation.get("target_ids", []) if item in by_id]
        if kind == "transform_group":
            for item in targets:
                item["transform"].update({key: payload[key] for key in ("position", "rotation", "scale")
                                           if key in payload})
        elif kind in {"set_visibility", "delete_selection"}:
            visible = bool(payload.get("visible", False)) if kind == "set_visibility" else False
            for item in targets:
                item["visible"] = visible
        elif kind == "set_splat_properties":
            for item in targets:
                item.setdefault("appearance", {}).update(payload)
        elif kind == "set_environment":
            output.setdefault("environment", {}).update(payload)
        elif kind == "set_site_plan":
            output["plan"] = payload
        elif kind == "replace_archetype":
            output["archetype"] = str(payload.get("archetype", output.get("archetype")))
    output["revision"] = revision
    # A plan replaces the previous one; its history lives in the scene revisions.
    output.setdefault("operations", []).extend(
        item for item in operations if item["type"] != "set_site_plan")
    return output


def rewrite_gaussian_ply(source: Path, destination: Path, previous: dict[str, Any],
                         current: dict[str, Any], operations: list[dict[str, Any]]) -> None:
    """Apply group edits to a 3DGS PLY without retraining the scene."""
    rows = read_gaussian_ply(source)
    ranges = {item["id"]: item["range"] for item in previous["gaussian"]["groups"]}
    before = {item["id"]: item for item in previous.get("objects", [])}
    after = {item["id"]: item for item in current.get("objects", [])}
    touched: set[str] = set()
    for operation in operations:
        touched.update(operation.get("target_ids", []))
    for object_id in touched:
        if object_id not in ranges or object_id not in before or object_id not in after:
            continue
        start, end = ranges[object_id]
        old_transform, new_transform = before[object_id]["transform"], after[object_id]["transform"]
        old_position, new_position = old_transform["position"], new_transform["position"]
        old_scale, new_scale = old_transform["scale"], new_transform["scale"]
        ratio = [new_scale[index] / max(old_scale[index], .0001) for index in range(3)]
        yaw = math.radians(new_transform["rotation"][1] - old_transform["rotation"][1])
        cosine, sine = math.cos(yaw), math.sin(yaw)
        for row in rows[start:end]:
            local_x = (row[0] - old_position[0]) * ratio[0]
            local_y = (row[1] - old_position[1]) * ratio[1]
            local_z = (row[2] - old_position[2]) * ratio[2]
            row[0] = local_x * cosine - local_z * sine + new_position[0]
            row[1] = local_y + new_position[1]
            row[2] = local_x * sine + local_z * cosine + new_position[2]
            for index in range(3):
                row[10 + index] += math.log(max(ratio[index], .0001))
            if abs(yaw) > 1e-8:
                # Positions above turn x towards +z, which is a negative turn about y.
                row[13:17] = quaternion_multiply((math.cos(yaw / 2), 0, -math.sin(yaw / 2), 0),
                                                 tuple(row[13:17]))
            appearance = after[object_id].get("appearance", {})
            if not after[object_id].get("visible", True):
                row[9] = HIDDEN_OPACITY_LOGIT
            elif "opacity" in appearance:
                opacity = min(.9999, max(.0001, float(appearance["opacity"])))
                row[9] = math.log(opacity / (1 - opacity))
            else:
                row[9] = VISIBLE_OPACITY_LOGIT
    save_ply_rows(destination, rows)
    current["gaussian"]["asset"] = f"/v1/scenes/{current['scene_id']}/assets/{destination.name}"


def quaternion_multiply(left: tuple[float, float, float, float],
                        right: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    lw, lx, ly, lz = left
    rw, rx, ry, rz = right
    return (lw * rw - lx * rx - ly * ry - lz * rz,
            lw * rx + lx * rw + ly * rz - lz * ry,
            lw * ry - lx * rz + ly * rw + lz * rx,
            lw * rz + lx * ry - ly * rx + lz * rw)


def geographic_grid(request: SceneCreate, size: int) -> tuple[list[tuple[float, float]], tuple[float, float]]:
    bbox = request.bbox
    points = [(bbox.west + col / (size - 1) * (bbox.east - bbox.west),
               bbox.north - row / (size - 1) * (bbox.north - bbox.south))
              for row in range(size) for col in range(size)]
    return points, ((bbox.west + bbox.east) / 2, (bbox.south + bbox.north) / 2)


def local_extent_m(request: SceneCreate) -> tuple[float, float]:
    bbox = request.bbox
    lat = (bbox.south + bbox.north) / 2
    return ((bbox.east - bbox.west) * 111_320 * math.cos(math.radians(lat)),
            (bbox.north - bbox.south) * 110_540)


def sample_grid(values: list[float], size: int, extent: tuple[float, float], x: float, z: float) -> float:
    """Bilinear height above the lowest sample."""
    column = max(0.0, min(size - 1.0, (x / extent[0] + .5) * (size - 1)))
    row = max(0.0, min(size - 1.0, (z / extent[1] + .5) * (size - 1)))
    left, above = min(int(column), size - 2), min(int(row), size - 2)
    u, v = column - left, row - above
    base = above * size + left
    upper = values[base] * (1 - u) + values[base + 1] * u
    lower = values[base + size] * (1 - u) + values[base + size + 1] * u
    return upper * (1 - v) + lower * v - min(values)


def terrain_splats(output: list[dict[str, Any]], elevations: list[float], size: int,
                   extent: tuple[float, float], season: str, columns: int, rows: int,
                   satellite_colors: list[tuple[int, int, int]] | None = None) -> None:
    base = min(elevations)
    relative = [value - base for value in elevations]
    colors = {"winter": (105, 125, 82), "spring": (72, 135, 58),
              "summer": (49, 112, 48), "autumn": (119, 112, 55)}
    scale = (extent[0] / columns * .72, .6, extent[1] / rows * .72)
    for row in range(rows):
        for column in range(columns):
            x = (column / (columns - 1) - .5) * extent[0]
            z = (row / (rows - 1) - .5) * extent[1]
            color = satellite_colors[row * columns + column] if satellite_colors else colors[season]
            output.append(splat(x, sample_grid(relative, size, extent, x, z), z, color, scale))


def mapped_building_splats(output: list[dict[str, Any]], building: Building, elevations: list[float],
                           size: int, extent: tuple[float, float]) -> tuple[float, float, float]:
    """Trace the mapped footprint with oriented wall and roof splats; return its anchor."""
    shape, height = building.footprint, building.height_m
    centre = shape.representative_point()
    ground = min(sample_grid(elevations, size, extent, x, z) for x, z in shape.exterior.coords)
    wall, roof = (188, 184, 176), (142, 138, 132)
    step = max(3.0, math.sqrt(shape.area) / 4)
    layers = max(1, min(8, math.ceil(height / 12)))
    for ring in (shape.exterior, *shape.interiors):
        points = list(ring.coords)
        for (x1, z1), (x2, z2) in zip(points, points[1:]):
            length = math.hypot(x2 - x1, z2 - z1)
            if length < .5:
                continue
            pieces = max(1, math.ceil(length / max(step, 6)))
            yaw = -math.atan2(z2 - z1, x2 - x1)
            for piece in range(pieces):
                along = (piece + .5) / pieces
                for layer in range(layers):
                    output.append(splat(x1 + (x2 - x1) * along, ground + height * (layer + .5) / layers,
                                        z1 + (z2 - z1) * along, wall,
                                        (length / pieces * .55, height / layers * .5, .15), yaw))
    for x, z in footprint_samples(shape, step):
        output.append(splat(x, ground + height, z, roof, (step * .55, .2, step * .55)))
    return centre.x, ground, centre.y


def tree_splats(output: list[dict[str, Any]], x: float, y: float, z: float,
                rng: random.Random, season: str) -> None:
    height = rng.uniform(7, 15)
    green = (45, 104, 42) if season != "autumn" else (122, 105, 38)
    output.append(splat(x, y + height * .3, z, (92, 67, 43), (.65, height * .32, .65)))
    for _ in range(8):
        output.append(splat(x + rng.uniform(-2.3, 2.3), y + rng.uniform(height * .48, height),
                            z + rng.uniform(-2.3, 2.3), green, (2.4, 2.2, 2.4)))


def building_splats(output: list[dict[str, Any]], x: float, y: float, z: float, rng: random.Random) -> None:
    width, depth, height = rng.uniform(7, 14), rng.uniform(6, 11), rng.uniform(5, 10)
    wall, roof = (174, 160, 137), (91, 65, 55)
    for dx, dz in ((-width / 3, -depth / 3), (width / 3, -depth / 3),
                   (-width / 3, depth / 3), (width / 3, depth / 3)):
        output.append(splat(x + dx, y + height * .45, z + dz, wall,
                            (width / 2.6, height / 2.2, depth / 2.6)))
    output.append(splat(x, y + height, z, roof, (width * .62, 1.0, depth * .62)))


def splat(x: float, y: float, z: float, color: tuple[int, int, int],
          scale: tuple[float, float, float], yaw: float = 0) -> dict[str, Any]:
    return {"position": (x, y, z), "color": color, "scale": scale, "yaw": yaw}


def group(group_id: str, kind: str, start: int, end: int, state: str, confidence: float,
          visible: bool = True) -> dict[str, Any]:
    return {"id": group_id, "kind": kind, "range": [start, end],
            "provenance": state, "confidence": confidence, "visible": visible}


PLY_PROPERTIES = ("x", "y", "z", "nx", "ny", "nz", "f_dc_0", "f_dc_1", "f_dc_2",
                  "opacity", "scale_0", "scale_1", "scale_2", "rot_0", "rot_1", "rot_2", "rot_3")


def save_ply_rows(path: Path, rows: np.ndarray) -> None:
    # SuperSplat only loads binary little-endian PLY files.
    header = ["ply", "format binary_little_endian 1.0", f"element vertex {len(rows)}",
              *(f"property float {name}" for name in PLY_PROPERTIES), "end_header", ""]
    path.write_bytes("\n".join(header).encode("ascii") + rows.astype("<f4").tobytes())


def read_gaussian_ply(path: Path) -> np.ndarray:
    """Read binary scenes and the ASCII files written before site_scene_0.2."""
    header, body = path.read_bytes().split(b"end_header\n", 1)
    if b"format ascii" in header:
        values = np.array(body.split(), dtype=np.float64)
    else:
        values = np.frombuffer(body, dtype="<f4").astype(np.float64)
    return values.reshape(-1, len(PLY_PROPERTIES))


def write_gaussian_ply(path: Path, gaussians: list[dict[str, Any]]) -> None:
    rows = []
    for item in gaussians:
        x, y, z = item["position"]
        dc = [((value / 255) - .5) / SH_C0 for value in item["color"]]
        yaw = item.get("yaw", 0) / 2
        opacity = VISIBLE_OPACITY_LOGIT if item.get("visible", True) else HIDDEN_OPACITY_LOGIT
        rows.append((x, y, z, 0, 1, 0, *dc, opacity,
                     *(math.log(max(value, .01)) for value in item["scale"]),
                     math.cos(yaw), 0, math.sin(yaw), 0))
    save_ply_rows(path, np.array(rows))
