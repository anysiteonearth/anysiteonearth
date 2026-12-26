"""Residents around a site from the European Commission's GHS-POP grid.

The grid spreads census counts over built volume, so it describes where people live,
not who works, shops or passes there.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import rasterio
from rasterio.errors import RasterioError
from rasterio.windows import Window, from_bounds

from .schemas import BBox
from .sources import SourceError

GHS_POP_URL = ("/vsicurl/https://jrc-ghsl.s3.amazonaws.com/ghs-pop/r2023a/4326/3asec/2020/"
               "GHS_POP_E2020_GLOBE_R2023A_4326_3ss_V1_0.tif")
RADII_M = (500, 1000, 3000)
# 90th percentile disagreement with Meta's HRSL grid at 60 random points in each of 20 cities
# (scripts/compare_population.py). Both start from census counts, so the true error can be larger.
SPREAD = {500: 2.0, 1000: 1.7, 3000: 1.6}
SCENE_MARGIN_M = 750  # the focus can move anywhere in the scene


@dataclass(frozen=True)
class PopulationGrid:
    west: float
    north: float
    step_deg: float
    rows: int
    columns: int
    counts: list[float]

    def record(self) -> dict[str, Any]:
        return {"epoch": 2020, "west": self.west, "north": self.north, "step_deg": self.step_deg,
                "rows": self.rows, "columns": self.columns, "counts": self.counts,
                "spread_basis": "disagreement with HRSL in 20 cities outside mainland China",
                "spread": {str(radius): SPREAD[radius] for radius in RADII_M}}


class PopulationSource:
    name = "GHS-POP R2023A"

    def __init__(self, url: str = GHS_POP_URL) -> None:
        self.url = url

    def fetch(self, bbox: BBox) -> PopulationGrid:
        lng, lat = (bbox.west + bbox.east) / 2, (bbox.south + bbox.north) / 2
        reach = RADII_M[-1] + SCENE_MARGIN_M
        half_lat = reach / 110_540
        half_lng = reach / (111_320 * max(math.cos(math.radians(lat)), .05))
        try:
            with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY="3",
                              GDAL_HTTP_TIMEOUT="30"), rasterio.open(self.url) as dataset:
                window = from_bounds(lng - half_lng, lat - half_lat, lng + half_lng, lat + half_lat,
                                     dataset.transform)
                window = Window(math.floor(window.col_off), math.floor(window.row_off),
                                math.ceil(window.width) + 1, math.ceil(window.height) + 1)
                cells = dataset.read(1, window=window, masked=True, boundless=True)
                origin = dataset.window_transform(window)
        except (RasterioError, ValueError) as error:
            raise SourceError("POPULATION_UNAVAILABLE", "The population grid could not be read") from error
        values = np.ma.masked_less(np.ma.masked_invalid(cells), 0)
        # The published grid has a value everywhere, sea included, so a gap means the window left it
        # (beside the antimeridian). Counting that part as empty would understate the residents.
        if np.ma.getmaskarray(values).any():
            raise SourceError("POPULATION_NO_RECORDS", "The population grid has no data here", retryable=False)
        return PopulationGrid(west=origin.c, north=origin.f, step_deg=origin.a,
                              rows=values.shape[0], columns=values.shape[1],
                              counts=[round(float(value), 1) for value in values.data.ravel()])
