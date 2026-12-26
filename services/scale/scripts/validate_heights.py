"""Score height estimates city by city; each city uses a model fitted on the others (extra: ml)."""

from concurrent.futures import ThreadPoolExecutor
import math
from pathlib import Path
import sys

import numpy as np
from scipy.spatial import cKDTree
from sklearn.linear_model import QuantileRegressor

from scale.buildings import parse_overture
from scale.heights import NEIGHBOUR_COUNT, NEIGHBOUR_RADIUS_M, SHRINKAGE
from scale.overture import OvertureSource
from scale.schemas import BBox

CITIES = {
    "shanghai": (31.2304, 121.4837), "shenzhen": (22.5410, 114.0550), "beijing": (39.9150, 116.4500),
    "guangzhou": (23.1200, 113.3250), "hongkong": (22.2850, 114.1550), "tokyo": (35.6750, 139.7400),
    "manhattan": (40.7549, -73.9840), "berlin": (52.5200, 13.4050), "chicago": (41.8830, -87.6350),
    "singapore": (1.2830, 103.8500), "chengdu": (30.6550, 104.0800), "lyon": (45.7600, 4.8500),
    "osaka": (34.6900, 135.5000),
}
source = OvertureSource(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/overture"))


def load(site):
    lat, lng = site
    dy, dx = 1.5 / 110.54, 1.5 / (111.32 * math.cos(math.radians(lat)))
    bbox = BBox(west=lng - dx, south=lat - dy, east=lng + dx, north=lat + dy)
    rows, release = source.fetch("building", bbox, ["id", "height", "num_floors", "sources"])
    found = parse_overture(rows, bbox, (3000, 3000), 100_000, release).buildings
    return np.array([(b.height_m, b.footprint.area, b.footprint.centroid.x, b.footprint.centroid.y)
                     for b in found if b.height_source != "missing" and b.footprint.area >= 20])


def fit(sets, rng):
    data = np.vstack([s[rng.choice(len(s), min(len(s), 250), replace=False)] for s in sets])
    return [QuantileRegressor(quantile=q, alpha=0).fit(np.log(data[:, 1:2]), np.log(data[:, 0]))
            for q in (.1, .5, .9)]


with ThreadPoolExecutor(6) as executor:
    cities = dict(zip(CITIES, executor.map(load, CITIES.values())))
rng, scores = np.random.default_rng(0), []
for city, data in cities.items():
    model = fit([value for key, value in cities.items() if key != city], rng)
    low, mid, high = (item.predict(np.log(data[:, 1:2])) for item in model)
    truth = np.log(data[:, 0])
    distance, near = cKDTree(data[:, 2:]).query(data[:, 2:], k=NEIGHBOUR_COUNT + 1)
    use = distance[:, 1:] < NEIGHBOUR_RADIUS_M
    shift = ((truth - mid)[near[:, 1:]] * use).sum(1) / (use.sum(1) + SHRINKAGE)
    row = [np.abs(truth - math.log(6)).mean()]
    for move in (0, shift):
        row += [np.abs(truth - mid - move).mean(),
                ((truth >= low + move) & (truth <= high + move)).mean()]
    scores.append(row)
    print(f"{city:10} n={len(data):6} 6m={row[0]:.2f} area={row[1]:.2f}/{row[2]:.2f} "
          f"neighbours={row[3]:.2f}/{row[4]:.2f}")
print("mean", np.mean(scores, 0).round(2))
print("coefficients", [(round(m.coef_[0], 4), round(m.intercept_, 4)) for m in fit(cities.values(), rng)])
