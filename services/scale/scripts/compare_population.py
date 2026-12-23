"""How far GHS-POP and Meta's HRSL disagree about residents near a point: the source of SPREAD.

HRSL does not cover mainland China, so the spread is borrowed from cities elsewhere.
Run with PYTHONPATH=. python scripts/compare_population.py
"""

import math
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import rasterio
from rasterio.windows import from_bounds

from scale.population import GHS_POP_URL, RADII_M

HRSL_URL = ("/vsicurl/https://dataforgood-fb-data.s3.amazonaws.com/hrsl-cogs/hrsl_general/"
            "hrsl_general-latest.vrt")
CITIES = {
    "New York": (40.75, -73.98), "Chicago": (41.88, -87.65), "Hong Kong": (22.32, 114.17),
    "Taipei": (25.04, 121.53), "Seoul": (37.55, 127.0), "Tokyo": (35.69, 139.72),
    "Bangkok": (13.74, 100.53), "Jakarta": (-6.2, 106.82), "Manila": (14.58, 121.0),
    "Delhi": (28.63, 77.22), "Mumbai": (19.05, 72.86), "Dubai": (25.26, 55.31),
    "Istanbul": (41.03, 28.97), "Cairo": (30.05, 31.24), "Lagos": (6.52, 3.37),
    "Paris": (48.86, 2.34), "Berlin": (52.52, 13.4), "Madrid": (40.42, -3.7),
    "Mexico City": (19.43, -99.14), "Sao Paulo": (-23.55, -46.64),
}


def cells(url: str, lat: float, lng: float, reach: float = 7000) -> tuple[np.ndarray, ...]:
    metres = 111_320 * math.cos(math.radians(lat))
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"), rasterio.open(url) as dataset:
        window = from_bounds(lng - reach / metres, lat - reach / 110_540, lng + reach / metres,
                             lat + reach / 110_540, dataset.transform).round_offsets().round_lengths()
        values = np.nan_to_num(dataset.read(1, window=window).astype(float)).clip(0)
        place = dataset.window_transform(window)
    rows, columns = np.mgrid[:values.shape[0], :values.shape[1]]
    return (values, (place.c + (columns + .5) * place.a - lng) * metres,
            (place.f + (rows + .5) * place.e - lat) * 110_540)


def compare(city: str) -> dict[int, np.ndarray]:
    grids = [cells(url, *CITIES[city]) for url in (GHS_POP_URL, HRSL_URL)]
    points = np.random.default_rng(1).uniform(-3800, 3800, (60, 2))
    output = {}
    for radius in RADII_M:
        first, second = (np.array([values[(east - x) ** 2 + (north - y) ** 2 <= radius ** 2].sum()
                                   for x, y in points]) for values, east, north in grids)
        lived_in = np.maximum(first, second) > 200 * (radius / 500) ** 2
        output[radius] = np.log(np.maximum(first, 20) / np.maximum(second, 20))[lived_in]
    return output


if __name__ == "__main__":
    with ThreadPoolExecutor(8) as pool:
        results = dict(zip(CITIES, pool.map(compare, CITIES)))
    for name, result in results.items():
        print(name, {radius: round(float(np.exp(np.median(ratio))), 2) for radius, ratio in result.items()})
    for radius in RADII_M:
        size = np.abs(np.concatenate([result[radius] for result in results.values()]))
        print(f"{radius} m: median x{np.exp(np.median(size)):.2f}, 90% within x{np.exp(np.quantile(size, .9)):.2f}")
