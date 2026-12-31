"""Estimate missing building heights as an interval, never as a single invented number.

Coefficients are log-log quantile regressions of height on footprint area. They were fitted on
buildings with a recorded height or storey count in 13 city centres (3 x 3 km each, Overture
2026-12-16). Each city was scored with a model fitted on the other twelve:

    method                      mean absolute log error   share inside the 10-90 % interval
    fixed 6 m                   1.36                       -
    footprint area only         0.72                       0.78 (Beijing hutongs only 0.23)
    area + nearby known heights 0.51                       0.90

The neighbour score hides one building at a time, so sites with few recorded heights behave more
like the area-only row. Reproduce with scripts/validate_heights.py.

Buildings with a recorded height are not a random sample, and no rural site was available, so
sparse sites use a wider hand-set low-rise prior instead of the urban model.
"""

from __future__ import annotations

import math

from shapely import STRtree

from .buildings import Building

QUANTILES = {"low": (.2283, .4035), "mid": (.3095, 1.1845), "high": (.5733, .7261)}
MAX_ESTIMATE_M = 120.0
NEIGHBOUR_RADIUS_M = 300.0
NEIGHBOUR_COUNT = 12
SHRINKAGE = 5
SPARSE_COVERAGE = .08
RURAL_PRIOR_M = (3.0, 6.0, 12.0)


def area_estimate(area: float) -> tuple[float, float, float]:
    low, mid, high = (math.exp(slope * math.log(max(area, 20)) + intercept)
                      for slope, intercept in QUANTILES.values())
    return low, mid, high


def estimate_heights(buildings: list[Building], site_area_m2: float) -> dict[str, object]:
    """Fill `height_m` and its interval in place; return a summary for the manifest."""
    known = [item for item in buildings if item.height_source != "missing"]
    missing = [item for item in buildings if item.height_source == "missing"]
    coverage = sum(item.footprint.area for item in buildings) / site_area_m2
    urban = coverage >= SPARSE_COVERAGE
    tree = STRtree([item.footprint.centroid for item in known])
    residuals = [math.log(item.height_m / area_estimate(item.footprint.area)[1]) for item in known]
    for item in missing:
        low, mid, high = area_estimate(item.footprint.area) if urban else RURAL_PRIOR_M
        source = "estimated_area" if urban else "assumed_low_rise"
        if urban and known:
            centre = item.footprint.centroid
            near = sorted(tree.query(centre, predicate="dwithin", distance=NEIGHBOUR_RADIUS_M),
                          key=lambda index: known[index].footprint.centroid.distance(centre)
                          )[:NEIGHBOUR_COUNT]
            if near:
                shift = math.exp(sum(residuals[index] for index in near) / (len(near) + SHRINKAGE))
                low, mid, high = low * shift, mid * shift, high * shift
                source = "estimated_neighbours"
        high = min(high, MAX_ESTIMATE_M)
        mid = min(mid, high)
        item.height_m, item.height_low, item.height_high = mid, min(low, mid), high
        item.height_source = source
    return {"known": len(known), "estimated": len(missing),
            "method": "area_and_neighbours" if urban else "low_rise_prior",
            "interval": "10-90%" if urban else "assumed", "built_coverage": round(coverage, 4)}
