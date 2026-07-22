from __future__ import annotations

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
from PIL import Image

from .config import Settings
from .schemas import SceneCreate
from .sources import SourceError


SH_C0 = 0.28209479177387814


class SceneError(RuntimeError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.retryable = code, retryable


class SiteSceneCompiler:
    """Compile a deterministic, editable Gaussian-first geographic scene.

    The first production slice creates genuine 3DGS PLY assets from observed DEM and
    deterministic regional priors. GPU providers can replace or refine these grouped
    splats later without changing the manifest contract.
    """

    version = "site_scene_0.1"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # PNG Terrarium decoding avoids GDAL remote-COG crashes observed on macOS/Python 3.13.
        # The existing Scale analysis pipeline continues to use Copernicus GLO-30 on Linux.
        self.dem = TerrariumDemSource(settings.request_timeout_seconds)
        self.satellite = SatelliteSampler(settings.request_timeout_seconds)
        self.profile_provider = RegionProfileProvider(settings)
        settings.scene_asset_dir.mkdir(parents=True, exist_ok=True)

    def compile(self, scene_id: UUID, request: SceneCreate,
                progress: Callable[[str, int], None]) -> dict[str, Any]:
        progress("sampling_observed_dem", 15)
        grid_size = 33 if request.quality.value == "draft" else 49
        points, center = geographic_grid(request, grid_size)
        try:
            values = self.dem.elevation_profile(request.bbox, points)
        except SourceError:
            values = [None] * len(points)
        elevations, dem_observed = fill_grid(values)

        progress("classifying_regional_archetype", 34)
        rng = random.Random(request.seed)
        extent = local_extent_m(request)
        gaussians: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []

        bbox = request.bbox.model_dump()
        satellite_url = (
            "https://server.arcgisonline.com/arcgis/rest/services/World_Imagery/MapServer/export"
            f"?bbox={bbox['west']},{bbox['south']},{bbox['east']},{bbox['north']}"
            "&size=1024,1024&bboxSR=4326&imageSR=4326&format=jpg&f=image"
        )
        satellite_colors = self.satellite.sample(satellite_url, grid_size)
        profile = self.profile_provider.classify(request, satellite_url)

        progress("compiling_gaussian_terrain", 48)
        start = len(gaussians)
        terrain_splats(gaussians, elevations, grid_size, extent, request.season, rng,
                       satellite_colors)
        groups.append(group("terrain", "terrain", start, len(gaussians),
                            "observed" if dem_observed else "simulated", 0.82 if dem_observed else 0.2))

        progress("placing_semantic_splats", 63)
        objects = []
        building_count = max(4, min(40, int(profile.get("building_count", 12))))
        vegetation_count = max(12, min(120, int(profile.get("vegetation_clusters", 34))))
        for index in range(building_count + vegetation_count):
            x = rng.uniform(-extent[0] * .44, extent[0] * .44)
            z = rng.uniform(-extent[1] * .44, extent[1] * .44)
            y = sample_grid(elevations, grid_size, extent, x, z)
            kind = "building" if index < building_count else "vegetation"
            kind_index = index if kind == "building" else index - building_count
            object_id = f"{kind}:{kind_index}"
            start = len(gaussians)
            if kind == "building":
                building_splats(gaussians, x, y, z, rng)
            else:
                tree_splats(gaussians, x, y, z, rng, request.season)
            groups.append(group(object_id, kind, start, len(gaussians), "inferred", .42))
            objects.append({
                "id": object_id, "kind": kind, "group_id": object_id,
                "transform": {"position": [round(x, 2), round(y, 2), round(z, 2)],
                              "rotation": [0, 0, 0], "scale": [1, 1, 1]},
                "visible": True,
                "provenance": {"geometry": "regional_prior", "appearance": "generated",
                               "state": "inferred", "confidence": .42},
            })

        progress("encoding_gaussian_assets", 78)
        asset_dir = self.settings.scene_asset_dir / str(scene_id)
        asset_dir.mkdir(parents=True, exist_ok=True)
        ply_path = asset_dir / "scene.ply"
        write_gaussian_ply(ply_path, gaussians)

        manifest = {
            "type": "SiteScene", "version": self.version, "scene_id": str(scene_id),
            "revision": 0, "crs": "LOCAL_ENU", "source_crs": "EPSG:4326",
            "origin": {"lng": center[0], "lat": center[1], "elevation_m": min(elevations)},
            "extent": bbox, "extent_m": {"width": round(extent[0], 2), "height": round(extent[1], 2)},
            "seed": request.seed, "season": request.season, "archetype": request.archetype,
            "region_profile": profile,
            "elevation": {"min_m": round(min(elevations), 2), "max_m": round(max(elevations), 2),
                          "grid_size": grid_size, "values_m": [round(value, 2) for value in elevations]},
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
                {"name": getattr(self.dem, "name", "Digital elevation model"),
                 "state": "observed" if dem_observed else "unavailable",
                 "native_resolution_m": 30, "quality": .82 if dem_observed else 0},
                {"name": "ESRI World Imagery",
                 "state": "observed_satellite" if satellite_colors else "unavailable",
                 "url": satellite_url},
                {"name": "south_china_rural_v1", "state": "simulated_visualization", "quality": .42},
            ],
            "capabilities": {"manual_gaussian_edit": True,
                             "ai_gaussian_edit": self.settings.scene_gpu_enabled,
                             "capture_reconstruction": self.settings.scene_gpu_enabled},
            "operations": [], "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        (asset_dir / "scene.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        progress("scene_ready", 96)
        return {"manifest": manifest, "assets": {
            "scene": f"/v1/scenes/{scene_id}/assets/scene.json",
            "gaussian": f"/v1/scenes/{scene_id}/assets/scene.ply",
        }}


class SatelliteSampler:
    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds

    def sample(self, url: str, size: int) -> list[tuple[int, int, int]] | None:
        try:
            response = httpx.get(url, timeout=min(self.timeout_seconds, 25), follow_redirects=True)
            response.raise_for_status()
            image = Image.open(BytesIO(response.content)).convert("RGB").resize((size, size))
            return list(image.getdata())
        except Exception:
            return None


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

    def classify(self, request: SceneCreate, satellite_url: str) -> dict[str, Any]:
        fallback = {"terrain": "hilly_rural", "settlement": "dispersed_village",
                    "building_style": "south_china_masonry", "vegetation": "subtropical_mixed",
                    "building_count": 12, "vegetation_clusters": 34,
                    "provider": "deterministic_archetype", "confidence": .42}
        if not (self.settings.scene_generation_base_url and
                self.settings.scene_generation_api_key and self.settings.scene_generation_model):
            return fallback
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
                        {"type": "image_url", "image_url": {"url": satellite_url}},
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
        elif kind == "replace_archetype":
            output["archetype"] = str(payload.get("archetype", output.get("archetype")))
    output["revision"] = revision
    output.setdefault("operations", []).extend(operations)
    return output


def rewrite_gaussian_ply(source: Path, destination: Path, previous: dict[str, Any],
                         current: dict[str, Any], operations: list[dict[str, Any]]) -> None:
    """Apply group edits to an ASCII 3DGS PLY without retraining the scene."""
    lines = source.read_text(encoding="ascii").splitlines()
    header_end = lines.index("end_header") + 1
    rows = [line.split() for line in lines[header_end:]]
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
            local_x = (float(row[0]) - old_position[0]) * ratio[0]
            local_y = (float(row[1]) - old_position[1]) * ratio[1]
            local_z = (float(row[2]) - old_position[2]) * ratio[2]
            row[0] = f"{local_x * cosine - local_z * sine + new_position[0]:.7g}"
            row[1] = f"{local_y + new_position[1]:.7g}"
            row[2] = f"{local_x * sine + local_z * cosine + new_position[2]:.7g}"
            for index in range(3):
                row[10 + index] = f"{float(row[10 + index]) + math.log(max(ratio[index], .0001)):.7g}"
            if abs(yaw) > 1e-8:
                old_quaternion = tuple(float(row[index]) for index in range(13, 17))
                rotated = quaternion_multiply((math.cos(yaw / 2), 0, math.sin(yaw / 2), 0),
                                              old_quaternion)
                row[13:17] = [f"{value:.7g}" for value in rotated]
            if not after[object_id].get("visible", True):
                row[9] = "-20"
            appearance = after[object_id].get("appearance", {})
            if "opacity" in appearance:
                opacity = min(.9999, max(.0001, float(appearance["opacity"])))
                row[9] = f"{math.log(opacity / (1 - opacity)):.7g}"
    destination.write_text("\n".join(lines[:header_end] + [" ".join(row) for row in rows]) + "\n",
                           encoding="ascii")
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


def fill_grid(values: list[float | None]) -> tuple[list[float], bool]:
    known = [float(value) for value in values if value is not None and math.isfinite(value)]
    if not known:
        return [0.0] * len(values), False
    fallback = sorted(known)[len(known) // 2]
    return [float(value) if value is not None and math.isfinite(value) else fallback for value in values], True


def sample_grid(values: list[float], size: int, extent: tuple[float, float], x: float, z: float) -> float:
    col = max(0, min(size - 1, round((x / extent[0] + .5) * (size - 1))))
    row = max(0, min(size - 1, round((z / extent[1] + .5) * (size - 1))))
    return values[row * size + col] - min(values)


def terrain_splats(output: list[dict[str, Any]], elevations: list[float], size: int,
                    extent: tuple[float, float], season: str, rng: random.Random,
                    satellite_colors: list[tuple[int, int, int]] | None = None) -> None:
    base = min(elevations)
    colors = {"winter": (105, 125, 82), "spring": (72, 135, 58),
              "summer": (49, 112, 48), "autumn": (119, 112, 55)}
    for row in range(size):
        for col in range(size):
            x = (col / (size - 1) - .5) * extent[0]
            z = (row / (size - 1) - .5) * extent[1]
            y = elevations[row * size + col] - base
            source_color = satellite_colors[row * size + col] if satellite_colors else colors[season]
            color = tuple(max(0, min(255, channel + rng.randint(-4, 4))) for channel in source_color)
            output.append(splat(x, y, z, color, (extent[0] / size * .72, 1.4, extent[1] / size * .72)))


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
          scale: tuple[float, float, float]) -> dict[str, Any]:
    return {"position": (x, y, z), "color": color, "scale": scale}


def group(group_id: str, kind: str, start: int, end: int, state: str, confidence: float) -> dict[str, Any]:
    return {"id": group_id, "kind": kind, "range": [start, end],
            "provenance": state, "confidence": confidence, "visible": True}


def write_gaussian_ply(path: Path, gaussians: list[dict[str, Any]]) -> None:
    properties = ["x", "y", "z", "nx", "ny", "nz", "f_dc_0", "f_dc_1", "f_dc_2",
                  "opacity", "scale_0", "scale_1", "scale_2", "rot_0", "rot_1", "rot_2", "rot_3"]
    header = ["ply", "format ascii 1.0", f"element vertex {len(gaussians)}"]
    header.extend(f"property float {name}" for name in properties)
    header.append("end_header")
    rows = []
    for item in gaussians:
        x, y, z = item["position"]
        r, g, b = item["color"]
        sx, sy, sz = item["scale"]
        dc = [((value / 255) - .5) / SH_C0 for value in (r, g, b)]
        rows.append(" ".join(f"{value:.7g}" for value in (
            x, y, z, 0, 1, 0, *dc, 4.0, math.log(max(sx, .01)), math.log(max(sy, .01)),
            math.log(max(sz, .01)), 1, 0, 0, 0)))
    path.write_text("\n".join(header + rows) + "\n", encoding="ascii")
