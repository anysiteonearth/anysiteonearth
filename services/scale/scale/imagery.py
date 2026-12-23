"""Replaceable scene imagery. The default is Copernicus Sentinel-2, whose licence allows reuse."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
from io import BytesIO
import re
from typing import Any

import httpx
import numpy as np
from PIL import Image
from pyproj import Transformer
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT

from .schemas import BBox

BUCKET = "https://sentinel-cogs.s3.us-west-2.amazonaws.com"
CLEAR_CLASSES = (4, 5, 6, 7, 11)  # vegetation, bare, water, unclassified, snow
LOOKBACK_MONTHS = 15
COLUMN_LETTERS = ("STUVWXYZ", "ABCDEFGH", "JKLMNPQR")
ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUV"
BAND_LETTERS = "CDEFGHJKLMNPQRSTUVWX"


@dataclass
class SceneImage:
    image: Image.Image  # north up, exactly covering the scene
    provider: str
    licence: str
    attribution: str
    captured_at: str | None
    native_resolution_m: float
    reference: str | None = None
    cloud_free_fraction: float | None = None


def mgrs_squares(lng: float, lat: float) -> list[tuple[int, str, str]]:
    """Return the UTM zone, latitude band and 100 km square used to name Sentinel-2 tiles.

    Close to a zone border the tile may only be published in the neighbouring zone. Near the equator
    that zone's lettered columns can end before they reach the point, and then it has no tile here.
    """
    position = (lng + 180) / 6
    zone = min(60, int(position) + 1)
    if 56 <= lat < 64 and 3 <= lng < 12:
        zone = 32
    share = position % 1
    neighbour = zone - 1 if share < .2 else zone + 1 if share > .8 else None
    squares = (mgrs_square(lng, lat, item) for item in (zone, neighbour) if item and item <= 60)
    return [square for square in squares if square]


def mgrs_square(lng: float, lat: float, zone: int) -> tuple[int, str, str] | None:
    band = BAND_LETTERS[max(0, min(19, int((lat + 80) // 8)))]
    east, north = Transformer.from_crs(4326, (32600 if lat >= 0 else 32700) + zone,
                                       always_xy=True).transform(lng, lat)
    index = int(east // 100_000) - 1
    if not 0 <= index < 8:
        return None
    column = COLUMN_LETTERS[zone % 3][index]
    row = ROW_LETTERS[(int(north // 100_000) + (0 if zone % 2 else 5)) % 20]
    return zone, band, column + row


def recent_months(today: date, count: int) -> list[tuple[int, int]]:
    first = today.year * 12 + today.month - 1
    return [divmod(first - index, 12) for index in range(count)]


def read_window(url: str, bbox: BBox, columns: int, rows: int, nearest: bool = False) -> np.ndarray:
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="3",
                      GDAL_HTTP_TIMEOUT="30"), rasterio.open(url) as dataset:
        with WarpedVRT(dataset, crs="EPSG:4326", width=columns, height=rows,
                       transform=from_bounds(bbox.west, bbox.south, bbox.east, bbox.north, columns, rows),
                       resampling=Resampling.nearest if nearest else Resampling.cubic) as vrt:
            return vrt.read()


class SentinelImagery:
    """Newest almost cloud-free Sentinel-2 L2A true-colour image from the public COG bucket."""

    def __init__(self, timeout_seconds: float) -> None:
        self.client = httpx.Client(timeout=min(timeout_seconds, 25))

    def fetch(self, bbox: BBox, extent: tuple[float, float], today: date | None = None
              ) -> SceneImage | None:
        lng, lat = (bbox.west + bbox.east) / 2, (bbox.south + bbox.north) / 2
        months = recent_months(today or datetime.now(timezone.utc).date(), LOOKBACK_MONTHS)
        for zone, band, square in mgrs_squares(lng, lat):
            found = self._newest_clear(f"sentinel-s2-l2a-cogs/{zone}/{band}/{square}/", months, bbox,
                                       extent)
            if found:
                return found
        return None

    def _newest_clear(self, root: str, months: list[tuple[int, int]], bbox: BBox,
                      extent: tuple[float, float]) -> SceneImage | None:
        columns, rows = (max(16, round(side / 5)) for side in extent)
        for start in range(0, len(months), 3):
            for cloud, captured, folder in self._candidates(root, months[start:start + 3])[:6]:
                name = folder.rstrip("/").rsplit("/", 1)[-1]
                try:
                    classes = read_window(f"{BUCKET}/{folder}SCL.tif", bbox, columns, rows, True)[0]
                    clear = float(np.isin(classes, CLEAR_CLASSES).mean())
                    if clear < .97:
                        continue
                    pixels = read_window(f"{BUCKET}/{folder}TCI.tif", bbox, columns, rows)
                except rasterio.RasterioIOError:
                    continue
                return SceneImage(
                    Image.fromarray(np.moveaxis(pixels[:3], 0, -1).astype("uint8")),
                    "Copernicus Sentinel-2 L2A", "Copernicus Sentinel data terms",
                    f"Contains modified Copernicus Sentinel data {captured[:4]}", captured, 10,
                    name, round(clear, 3))
        return None

    def _candidates(self, root: str, months: list[tuple[int, int]]) -> list[tuple[float, str, str]]:
        """Folders of these months, clearest first."""
        with ThreadPoolExecutor(8) as executor:
            listed = executor.map(lambda item: self._folders(f"{root}{item[0]}/{item[1] + 1}/"), months)
            found = executor.map(self._describe, [folder for group in listed for folder in group])
        return sorted(item for item in found if item and item[0] < 60)

    def _folders(self, prefix: str) -> list[str]:
        response = self.client.get(BUCKET, params={"list-type": "2", "prefix": prefix, "delimiter": "/"})
        response.raise_for_status()
        return [item for item in re.findall(r"<Prefix>([^<]+)</Prefix>", response.text) if item != prefix]

    def _describe(self, folder: str) -> tuple[float, str, str] | None:
        try:
            response = self.client.get(f"{BUCKET}/{folder}{folder.rstrip('/').rsplit('/', 1)[-1]}.json")
            response.raise_for_status()
            values = response.json()["properties"]
            return float(values["eo:cloud_cover"]), values["datetime"][:10], folder
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            return None


class EsriImagery:
    """About 1 m imagery. Enable it only under an Esri agreement that allows storing exports."""

    export = "https://server.arcgisonline.com/arcgis/rest/services/World_Imagery/MapServer/export"
    identify = "https://server.arcgisonline.com/arcgis/rest/services/World_Imagery/MapServer/identify"

    def __init__(self, timeout_seconds: float) -> None:
        self.timeout_seconds = min(timeout_seconds, 25)

    def fetch(self, bbox: BBox, extent: tuple[float, float]) -> SceneImage | None:
        try:
            response = httpx.get(self.url(bbox), timeout=self.timeout_seconds, follow_redirects=True)
            response.raise_for_status()
            image = Image.open(BytesIO(response.content)).convert("RGB")
        except (httpx.HTTPError, OSError):
            return None
        return SceneImage(image, "ESRI World Imagery", "Esri terms; licence held by the operator",
                          "Esri, Maxar, Earthstar Geographics", self._date(bbox), 1)

    def url(self, bbox: BBox) -> str:
        # ArcGIS widens the exported extent when the image and bbox aspect ratios differ, which
        # would shift colours against the terrain, so the pixel size follows the bbox.
        width, height = bbox.east - bbox.west, bbox.north - bbox.south
        longest = max(width, height)
        size = f"{max(1, round(1024 * width / longest))},{max(1, round(1024 * height / longest))}"
        return (f"{self.export}?bbox={bbox.west},{bbox.south},{bbox.east},{bbox.north}"
                f"&size={size}&bboxSR=4326&imageSR=4326&format=jpg&f=image")

    def _date(self, bbox: BBox) -> str | None:
        lng, lat = (bbox.west + bbox.east) / 2, (bbox.south + bbox.north) / 2
        try:
            response = httpx.get(self.identify, timeout=15, params={
                "f": "json", "geometry": f"{lng},{lat}", "geometryType": "esriGeometryPoint",
                "sr": 4326, "layers": "all", "tolerance": 0, "returnGeometry": "false",
                "mapExtent": f"{lng - .005},{lat - .005},{lng + .005},{lat + .005}",
                "imageDisplay": "1024,1024,96"})
            response.raise_for_status()
            return imagery_date(response.json())
        except (httpx.HTTPError, ValueError):
            return None


def imagery_date(payload: dict[str, Any]) -> str | None:
    for result in payload.get("results", []):
        for key, value in (result.get("attributes") or {}).items():
            if "DATE" not in key.upper():
                continue
            try:
                return datetime.strptime(str(value).strip(), "%Y%m%d").date().isoformat()
            except ValueError:
                continue
    return None


def create_imagery(name: str, timeout_seconds: float) -> SentinelImagery | EsriImagery | None:
    providers = {"sentinel2": SentinelImagery, "esri": EsriImagery}
    if name == "none":
        return None
    if name not in providers:
        raise ValueError(f"SCALE_SCENE_IMAGERY must be one of: none, {', '.join(providers)}")
    return providers[name](timeout_seconds)
