"""Bare-ground terrain for a 1 km site, plus the horizon seen from its centre.

Open global elevation models record the top of buildings. Drawing building volumes on such a
surface lifts them twice, so cells near mapped buildings are lowered towards their surroundings.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.windows import from_bounds
from shapely import STRtree, points

from .buildings import Building
from .schemas import BBox

COPERNICUS = "https://copernicus-dem-30m.s3.amazonaws.com"
BUILDING_REACH_M = 25.0
FILTER_SIGMA_CELLS, FILTER_PASSES = 3.0, 40
CELL_M = 27.0
HORIZON_AZIMUTHS = 72
EARTH_RADIUS_M = 6_371_000


@dataclass
class Terrain:
    values: list[float]  # row-major, north-west first
    size: int
    observed_fraction: float
    source: str
    built_fraction: float
    lowered_mean_m: float
    horizon_deg: list[float] | None = None

    @property
    def confidence(self) -> float:
        # With almost no open ground left, the filter has nothing to anchor to.
        return round((.45 if self.built_fraction > .9 else .7) * self.observed_fraction, 2)


def copernicus_url(lat: int, lng: int) -> str:
    name = (f"Copernicus_DSM_COG_10_{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00_"
            f"{'E' if lng >= 0 else 'W'}{abs(lng):03d}_00_DEM")
    return f"{COPERNICUS}/{name}/{name}.tif"


def read_copernicus(bbox: BBox, columns: int, rows: int) -> np.ndarray:
    """Read the surface model across tile borders; missing tiles (open sea) stay NaN."""
    output = np.full((rows, columns), np.nan)
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="3",
                      GDAL_HTTP_TIMEOUT="30"):
        for lat in range(math.floor(bbox.south), math.floor(bbox.north) + 1):
            for lng in range(math.floor(bbox.west), math.floor(bbox.east) + 1):
                try:
                    with rasterio.open(copernicus_url(lat, lng)) as dataset:
                        window = from_bounds(bbox.west, bbox.south, bbox.east, bbox.north,
                                             dataset.transform)
                        block = dataset.read(1, window=window, boundless=True, fill_value=-9999,
                                             out_shape=(rows, columns),
                                             resampling=Resampling.bilinear).astype(float)
                except rasterio.RasterioIOError:
                    continue
                valid = np.isnan(output) & (block > -500)
                output[valid] = block[valid]
    return output


def gaussian(values: np.ndarray, sigma: float) -> np.ndarray:
    radius = math.ceil(sigma * 3)
    kernel = np.exp(-.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    kernel /= kernel.sum()
    padded = np.pad(values, radius, mode="edge")
    padded = np.apply_along_axis(np.convolve, 0, padded, kernel, "valid")
    return np.apply_along_axis(np.convolve, 1, padded, kernel, "valid")


def lower_built_cells(surface: np.ndarray, built: np.ndarray) -> np.ndarray:
    """Pull built cells down to the smoothed surface around them; open ground never moves."""
    ground = surface.copy()
    for _ in range(FILTER_PASSES if built.any() else 0):
        ground = np.where(built, np.minimum(ground, gaussian(ground, FILTER_SIGMA_CELLS)), ground)
    return ground


def built_cells(buildings: list[Building], extent: tuple[float, float], size: int) -> np.ndarray:
    axis = np.linspace(-.5, .5, size)
    x, z = np.meshgrid(axis * extent[0], axis * extent[1])
    built = np.zeros(size * size, bool)
    if buildings:
        hits = STRtree([item.footprint for item in buildings]).query(
            points(x.ravel(), z.ravel()), predicate="dwithin", distance=BUILDING_REACH_M)
        built[hits[0]] = True
    return built.reshape(size, size)


def fill_missing(values: np.ndarray) -> tuple[np.ndarray, float]:
    known = np.isfinite(values)
    if not known.any():
        return values, 0.0
    if known.all():
        return values, 1.0
    rows, columns = np.nonzero(known)
    output = values.copy()
    for row, column in zip(*np.nonzero(~known)):
        output[row, column] = values[rows, columns][
            np.argmin((rows - row) ** 2 + (columns - column) ** 2)]
    return output, float(known.mean())


class TerrainSource:
    """Choose between two open models after removing buildings from both.

    Terrarium holds bare-earth survey data in some countries (Manhattan: 12-23 m, while Copernicus
    reads 20-153 m) and noisy surface data in others (Shanghai: -4 to 61 m against 1-13 m).
    Leftover buildings only push a surface up, so Terrarium wins only where it is clearly lower and
    also smoother before filtering.
    """

    def __init__(self, terrarium: Any,
                 copernicus: Callable[[BBox, int, int], np.ndarray] = read_copernicus) -> None:
        self.terrarium, self.copernicus = terrarium, copernicus

    def fetch(self, bbox: BBox, extent: tuple[float, float], buildings: list[Building],
              grid: list[tuple[float, float]], size: int) -> Terrain | None:
        native = max(8, round(max(extent) / CELL_M))
        built = built_cells(buildings, extent, native)
        step = np.linspace(0, size - 1, native).round().astype(int)
        terrarium = np.array([np.nan if value is None else value for value in
                              self.terrarium.elevation_profile(bbox, grid)], float).reshape(size, size)
        candidates = []
        for name, values in (("Copernicus DEM GLO-30", self.copernicus(bbox, native, native)),
                             ("AWS Terrain Tiles (Terrarium DEM)", terrarium[np.ix_(step, step)])):
            surface, observed = fill_missing(values)
            if observed:
                ground = lower_built_cells(surface, built)
                spread = float(np.subtract(*np.percentile(surface, (95, 5))))
                candidates.append((name, ground, observed, float((surface - ground).mean()), spread))
        if not candidates:
            return None
        best = candidates[0]
        if (len(candidates) > 1 and candidates[1][4] < best[4]
                and np.median(candidates[1][1]) < np.median(best[1]) - 3):
            best = candidates[1]
        name, ground, observed, lowered, _ = best
        return Terrain(resample(ground, size).ravel().tolist(), size, observed, name,
                       float(built.mean()), lowered)

    def horizon(self, bbox: BBox, ground_m: float, reach_m: float = 10_000) -> list[float] | None:
        """Elevation angle of the skyline beyond the scene, clockwise from north."""
        lat, lng = (bbox.south + bbox.north) / 2, (bbox.west + bbox.east) / 2
        dy, dx = reach_m / 110_540, reach_m / (111_320 * math.cos(math.radians(lat)))
        if abs(lat) + dy > 85 or lng - dx < -180 or lng + dx > 180:
            return None
        cells = 334  # about 60 m
        surface = self.copernicus(BBox(west=lng - dx, south=lat - dy, east=lng + dx, north=lat + dy),
                                  cells, cells)
        if not np.isfinite(surface).any():
            return None
        distance = np.arange(750, reach_m, 60)
        drop = distance ** 2 / (2 * EARTH_RADIUS_M) * .87
        output = []
        for index in range(HORIZON_AZIMUTHS):
            azimuth = math.radians(index * 360 / HORIZON_AZIMUTHS)
            columns = ((math.sin(azimuth) * distance / reach_m + 1) / 2 * (cells - 1)).round().astype(int)
            rows = ((1 - math.cos(azimuth) * distance / reach_m) / 2 * (cells - 1)).round().astype(int)
            rise = np.nan_to_num(surface[rows, columns], nan=ground_m) - ground_m - drop
            output.append(round(max(0.0, math.degrees(math.atan((rise / distance).max()))), 2))
        return output


def resample(values: np.ndarray, size: int) -> np.ndarray:
    """Bilinear resize of a grid whose outer samples sit on the scene border."""
    source = values.shape[0]
    axis = np.linspace(0, source - 1, size)
    low = np.minimum(axis.astype(int), source - 2)
    share = axis - low
    rows = values[low] * (1 - share)[:, None] + values[low + 1] * share[:, None]
    return rows[:, low] * (1 - share) + rows[:, low + 1] * share
