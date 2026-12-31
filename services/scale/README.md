# Scale v1.3

Scale scores known rural roads and discovers evidence-labelled field-edge,
riparian and forest-gap corridors using OSM, Sentinel-2, ESA WorldCover and
Copernicus DEM. It also proposes 8–25 km verified and exploratory scenic routes.
The Yangshi pilot remains a 10 m landscape analysis: candidates are always
`inferred_unverified` until GPS or human evidence supports them.

v1.2 also fuses Sentinel-1 RTC wetness time series, ERA5-Land/GPM antecedent
rainfall, GLO-30 hydrology derivatives and OSM access/obstacle tags. GPS traces
can verify roads, candidate corridors and loops; raw traces remain private by
default and results expose aggregate evidence only.

Optional source settings:

```env
SCALE_SENTINEL1_COLLECTION=sentinel-1-rtc
SCALE_ERA5_URL=https://archive-api.open-meteo.com/v1/archive
# Optional normalized/authenticated GPM gateway; empty means ERA5-Land only.
SCALE_GPM_URL=
SCALE_WEATHER_CACHE_TTL_HOURS=24
```

Weather values are regional evidence, not segment-scale measurements.

## Local run

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[test]'
SCALE_EMBEDDED_WORKER=true uvicorn scale.api:app --reload
```

The default in-memory repository is for development only. Production requires:

```bash
SCALE_DATABASE_URL=postgresql://... \
python -m scale.worker
```

Apply all files in `scale/migrations/` in numeric order before starting the API
and worker. In K3s, API and worker should use the internal PostgREST service to
avoid sending large GeoJSON layers through the public gateway.

## Yangshi request

```bash
curl -X POST http://localhost:8000/v1/analyses \
  -H 'content-type: application/json' \
  -d '{
    "bbox": {"west":111.705,"south":27.489,"east":111.947,"north":27.705},
    "activities":["hiking","gravel_bike","passenger_car","four_wheel_drive"],
    "products":["road_scores","candidate_corridors","scenic_loops"],
    "candidate_mode":"exploratory",
    "route_preferences":{"activities":["hiking","gravel_bike"],"min_distance_km":8,
      "max_distance_km":25,"max_slope":0.35,"allow_inferred":true},
    "time_window":{"start":"2026-01-01","end":"2026-07-20"}
  }'
```

Vector layers are available at
`/v1/analyses/{id}/layers/{roads|candidate_corridors|scenic_loops|places|contours|landcover}`.
Raster tiles use `/v1/analyses/{id}/tiles/{seasonal_spectral|satellite|landcover|terrain}/{season}/{z}/{x}/{y}.png`.

## Route digital twins

Scale compiles a completed 8–25 km scenic route into a durable asynchronous
trip twin. The backend samples Copernicus DEM, nearby OSM roads and semantic
layers, simulates wetness/drainage and atmosphere over trip time, then renders
separate aerial and follow-camera H.264 previews. The scene manifest preserves
field-level provenance so directly observed, inferred and simulated values stay
distinguishable.

```bash
curl -X POST http://localhost:8000/v1/twins \
  -H 'content-type: application/json' \
  -d '{"analysis_id":"ANALYSIS_UUID","route_id":"ROUTE_ID","scenario":"after_rain","camera_modes":["aerial","follow"],"export_1080p":true}'
```

Poll `/v1/twins/{id}`, fetch its manifest from `/v1/twins/{id}/result`, and
stream generated MP4 files through `/v1/twins/{id}/assets/{asset_name}`. API and
worker must share `SCALE_TWIN_ASSET_DIR`; the K3s manifest mounts the existing
cache PVC in both deployments. Apply `006_trip_twins.sql` before rollout.
Private GeoJSON LineString or GPX traces are submitted through `/v1/gps-traces`;
two independent supporting observers are required for `verified`.

## Gaussian site scenes

`POST /v1/scenes` creates a private, asynchronous 1×1 km `SiteScene`. The response
contains a view token for share links and a separate edit token that is returned only
once. The compiler writes a genuine 3DGS PLY with stable Gaussian group ranges, which
`/studio` renders with the self-hosted SuperSplat Viewer. It keeps two layers apart:

- **Observed, visible by default.** Building footprints come from Overture Maps
  (OpenStreetMap plus gap-filling datasets), read directly from its public bucket;
  Overpass is the fallback. Missing heights are estimated as an interval, see
  `scale/heights.py`. Relief is the bare ground derived from Copernicus GLO-30 or AWS
  Terrarium (about 30 m native). Colour comes from the newest clear Sentinel-2 image
  (10 m). At most `SCALE_SCENE_MAX_BUILDINGS` (1500) are drawn.
- **Inferred, hidden by default.** Regional-prior vegetation, plus random buildings only
  where no source returned any. Toggle it with a `set_visibility` operation.

`SCALE_SCENE_IMAGERY` selects `sentinel2` (default), `esri` or `none`. Use `esri` only under
an agreement that allows storing exported imagery.

`assets/site.json` holds the same site for analysis in the browser: terrain, horizon,
buildings with height intervals, roads, transit, places and water in scene metres (x east,
z south). `assets/imagery.png` covers exactly the scene.

A `set_site_plan` operation saves the analyst's focus point, corrected heights, massing
schemes, notes and field checks (`scale/plan.py`). `GET /v1/scenes/{id}/exports/{format}`
returns `geojson`, `glb` or `dxf` with those corrections; add `scheme=ID` to include one
scheme.

Overture deletes old releases. When the shipped `scale/data/overture_index.json` expires,
the worker indexes the newest release itself, which reads about 400 MB of file footers for
buildings once. Run `scripts/build_overture_index.py` monthly to avoid that.

Missing data is reported, not filled in: `no_records` and `unavailable` are different
building states, a scene without any elevation fails with the retryable
`DEM_UNAVAILABLE`, and an unknown imagery date is `null`. See `sources` and `warnings`
in the manifest.

`GET /readyz` returns 503 when the database is unreachable; `/healthz` stays a plain
liveness check. Point the readiness probe at `/readyz` once this version is deployed.

Poll `GET /v1/scenes/{id}?view_token=...`, then fetch
`GET /v1/scenes/{id}/result?view_token=...`. Save object transforms, visibility and
appearance changes through `POST /v1/scenes/{id}/revisions` with the
`X-Scene-Edit-Token` header. Each save produces an immutable manifest and revised PLY.

Set `SCALE_SCENE_ASSET_DIR` to durable shared storage. `SCALE_SCENE_GPU_ENABLED=false`
is the safe default: AI ROI editing and uploaded capture reconstruction return an
explicit capability error until deployment-specific GPU and object-storage adapters
are configured; they never return simulated success.

Source limitations and acquisition failures are returned in result metadata;
the engine never substitutes generated imagery or invented spectral values.

## Residents around a site

Scenes read about 7.5 km of the European Commission's GHS-POP R2023A grid (2020, 3 arc-seconds,
CC BY 4.0) into `site.json`. It counts residents only: it says nothing about workers, shoppers or
footfall, and it tends to place too many people in office districts. `spread` is the factor by which
the count may be off, taken from its disagreement with Meta's HRSL grid in 20 cities
(`scripts/compare_population.py`). Mainland China is not in HRSL, so the spread there is an assumption.
